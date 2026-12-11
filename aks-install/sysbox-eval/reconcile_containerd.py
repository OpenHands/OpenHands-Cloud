#!/usr/bin/env python3
"""Register sysbox-runc in an AKS node's containerd 2.x config (evaluation only).

Runs on the host of a dedicated AKS evaluation node (see README.md). It appends
one marked block to /etc/containerd/config.toml that defines the runtime under
the containerd 2.x CRI runtime plugin (io.containerd.cri.v1.runtime). This is
the plugin the node actually loads. sysbox-deploy-k8s v0.7.1-0 writes the
containerd 1.x plugin instead (io.containerd.grpc.v1.cri; nestybox/sysbox#997).

Supported shape ("split CRI"): `version` explicitly declared as 2 or 3, CRI
runtimes under io.containerd.cri.v1.runtime with a runc runtime, and no
io.containerd.grpc.v1.cri text anywhere. AKS 1.35 nodes have been observed with
both `version = 2` (containerd 2.3.7) and `version = 3` in this shape. The
declared version and every unrelated table are preserved; only one block is
appended. Before the file is replaced, the host script also checks that
`containerd config dump` of the candidate (containerd's own reading of the
config) contains the runtime.

Contract:
  * Refused, nothing written:
    - true legacy (grpc.v1.cri without the split plugin)
    - mixed (both plugins)
    - missing or ambiguous (no or non-integer version, a version other than
      2 or 3, no split plugin, no runc runtime, no runc SystemdCgroup,
      relative imports)
    - any sysbox text outside the managed block
  * The block mirrors the node's runc SystemdCgroup setting, so the cgroup
    driver matches kubelet's.
  * The new file is validated (it must parse, and removing the runtime must
    give back the original tables) and then replaces the old one atomically,
    keeping its mode and owner.
  * `remove` drops exactly the bytes `apply` added. `render-base` writes what
    `remove` would leave, so a rollback can check the restored bytes.
  * `verify-cri-restored` checks a live `crictl info` after a rollback: the
    CRI runtime and network are ready, runc is present and sysbox-runc is gone.
  * BinaryName is the root-owned guard wrapper (sysbox-runc-guard.sh, installed
    as GUARD_BINARY). It refuses to create, run, restore or start a workload
    until the installer has verified Sysbox in the current boot, then execs
    /usr/bin/sysbox-runc. An existing managed block is replaced only if it is
    one this helper wrote: either the current form or the earlier form that
    pointed BinaryName straight at /usr/bin/sysbox-runc. That migration is
    an ordinary apply (exit 10, then a containerd restart). Any other content
    between the markers is refused.
  * Exit codes: 0 no change, 10 changed (or would change, for `plan`),
    3 refused, 1 error.

Standard library only (tomllib needs Python >= 3.11; Ubuntu 24.04 has 3.12).
"""
from __future__ import annotations

import argparse
import copy
import glob
import hashlib
import json
import os
import sys
import tempfile
import time
import tomllib

PLUGIN = "io.containerd.cri.v1.runtime"
LEGACY_PLUGIN = "io.containerd.grpc.v1.cri"
HANDLER = "sysbox-runc"
SUPPORTED_VERSIONS = (2, 3)
# containerd calls the guard; the guard execs the real runtime.
RUNTIME_BINARY = "/usr/bin/sysbox-runc"
GUARD_BINARY = "/usr/local/sbin/openhands-sysbox-runc-guard"
BINARY = GUARD_BINARY
# BinaryName values of managed blocks written by earlier versions of this helper.
KNOWN_BLOCK_BINARIES = (GUARD_BINARY, RUNTIME_BINARY)
BEGIN = "# BEGIN openhands-sysbox-aks-eval (managed block; do not edit)"
END = "# END openhands-sysbox-aks-eval"

EXIT_UNCHANGED, EXIT_CHANGED, EXIT_REFUSED, EXIT_ERROR = 0, 10, 3, 1
# The new bytes replaced the file (they are what a reader sees now), but the
# directory fsync after the rename failed: the replacement is live, not
# certified durable. Distinct from EXIT_ERROR, which never says what is on disk.
EXIT_NOT_DURABLE = 4


class Refused(Exception):
    """The host is in a state this helper does not own or understand."""


class NotDurable(Exception):
    """The atomic replace happened; the directory fsync after it failed."""


def render_block(systemd_cgroup: bool, binary: str = BINARY) -> str:
    return (
        f"\n{BEGIN}\n"
        f'[plugins."{PLUGIN}".containerd.runtimes.{HANDLER}]\n'
        '  runtime_type = "io.containerd.runc.v2"\n'
        '  pod_annotations = ["nestybox.sysbox-runtime"]\n'
        f'[plugins."{PLUGIN}".containerd.runtimes.{HANDLER}.options]\n'
        f'  BinaryName = "{binary}"\n'
        f"  SystemdCgroup = {'true' if systemd_cgroup else 'false'}\n"
        f"{END}\n"
    )


def expected_runtime(systemd_cgroup: bool) -> dict:
    return {
        "runtime_type": "io.containerd.runc.v2",
        "pod_annotations": ["nestybox.sysbox-runtime"],
        "options": {"BinaryName": BINARY, "SystemdCgroup": systemd_cgroup},
    }


def split_managed(text: str) -> tuple[str, str | None]:
    """Return (base, block). Refuse if the markers are not exactly what apply writes."""
    nb, ne = text.count(BEGIN), text.count(END)
    if nb == 0 and ne == 0:
        return text, None
    if nb != 1 or ne != 1:
        raise Refused(f"expected one managed block, found {nb} BEGIN / {ne} END markers")
    start = text.find("\n" + BEGIN)
    if start < 0 or not text.endswith(END + "\n") or start > text.index(END):
        raise Refused("managed block is malformed or content was added after it")
    block = text[start:]
    check_block(block)
    return text[:start], block


def check_block(block: str) -> None:
    """Accept only a block this helper wrote (current or earlier BinaryName)."""
    cfg = _parse(block, "managed block")
    systemd = None
    for binary in KNOWN_BLOCK_BINARIES:
        for value in (True, False):
            if block == render_block(value, binary):
                systemd = value
    if systemd is None:
        names = _runtimes(cfg, PLUGIN).get(HANDLER, {}).get("options", {}).get("BinaryName")
        raise Refused(f"managed block was edited or is unknown (BinaryName {names!r}); refusing to replace it")


def _parse(text: str, what: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise Refused(f"{what} is not valid TOML: {exc}") from None


def _runtimes(cfg: dict, plugin: str) -> dict:
    node = cfg.get("plugins", {}).get(plugin, {})
    node = node.get("containerd", {}) if isinstance(node, dict) else {}
    node = node.get("runtimes", {}) if isinstance(node, dict) else {}
    return node if isinstance(node, dict) else {}


def check_base(base: str, cfg: dict, config_path: str | None = None) -> bool:
    """Validate the unmanaged part of the config; return runc's SystemdCgroup."""
    version = cfg.get("version")
    if type(version) is not int or version not in SUPPORTED_VERSIONS:
        raise Refused(
            f"containerd config version is {version!r}; it must be declared explicitly as 2 or 3 "
            "(missing or other versions are ambiguous)"
        )
    plugins = cfg.get("plugins", {})
    if not isinstance(plugins, dict):
        raise Refused("plugins is not a table; unrecognised containerd layout")
    if LEGACY_PLUGIN in base:
        if any("sysbox" in name for name in _runtimes(cfg, LEGACY_PLUGIN)):
            raise Refused(
                f"sysbox runtime found under {LEGACY_PLUGIN}: this is the sysbox-deploy-k8s v0.7.1-0 "
                "schema mismatch (nestybox/sysbox#997). This helper does not repair it; replace the node"
            )
        if PLUGIN in plugins:
            raise Refused(f"mixed CRI layout: both {LEGACY_PLUGIN} and {PLUGIN} are present")
        raise Refused(f"legacy CRI layout ({LEGACY_PLUGIN}) without {PLUGIN}; only the split layout is supported")
    if "sysbox" in base.lower():
        raise Refused("sysbox configuration exists outside the managed block; refusing to merge with unknown state")
    if not isinstance(plugins.get(PLUGIN), dict):
        raise Refused(f"{PLUGIN} plugin is missing; unrecognised containerd layout")
    imports = cfg.get("imports", [])
    if not isinstance(imports, list):
        raise Refused("imports is not a list; ambiguous containerd layout")
    for pattern in imports:
        if not isinstance(pattern, str) or not os.path.isabs(pattern):
            raise Refused(f"relative or invalid import {pattern!r} is ambiguous; refusing")
        for path in sorted(glob.glob(pattern)):
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            if "sysbox" in text.lower() or LEGACY_PLUGIN in text:
                raise Refused(f"imported containerd config {path} mentions sysbox or {LEGACY_PLUGIN}; refusing mixed state")
    runc = _runtimes(cfg, PLUGIN).get("runc")
    if not isinstance(runc, dict):
        raise Refused(f"no runc runtime under {PLUGIN}; unrecognised containerd layout")
    opts = runc.get("options")
    systemd = opts.get("SystemdCgroup") if isinstance(opts, dict) else None
    if not isinstance(systemd, bool):
        raise Refused("cannot determine runc SystemdCgroup; refusing to guess the cgroup driver")
    return systemd


def _without_handler(cfg: dict) -> dict:
    out = copy.deepcopy(cfg)
    _runtimes(out, PLUGIN).pop(HANDLER, None)
    return out


def plan(text: str, config_path: str | None = None) -> str:
    """Return the desired file content for `text` (refusing unknown state)."""
    base, _ = split_managed(text)
    base_cfg = _parse(base, "existing containerd config")
    systemd = check_base(base, base_cfg, config_path)
    new = base + render_block(systemd)
    new_cfg = _parse(new, "candidate containerd config")
    if _runtimes(new_cfg, PLUGIN).get(HANDLER) != expected_runtime(systemd):
        raise Refused("candidate config does not define the expected sysbox-runc runtime")
    if HANDLER in _runtimes(new_cfg, LEGACY_PLUGIN):
        raise Refused(f"candidate config defines {HANDLER} under {LEGACY_PLUGIN}")
    if _without_handler(new_cfg) != base_cfg or new_cfg.get("version") != base_cfg.get("version"):
        raise Refused("candidate config changes the version or tables other than the sysbox-runc runtime")
    return new


def remove(text: str) -> str:
    base, _ = split_managed(text)
    return base


def verify_dump(text: str) -> tuple[bool, str]:
    """Check `containerd config dump` output, which is containerd's own reading of the config.

    containerd 2.x migrates a version 2 file before dumping it, so this shows
    where the runtime actually lands. Defaults that the dump adds to the
    runtime table are ignored.
    """
    try:
        cfg = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return False, f"config dump is not valid TOML: {exc}"
    if HANDLER in _runtimes(cfg, LEGACY_PLUGIN):
        return False, f"containerd reads {HANDLER} under {LEGACY_PLUGIN}"
    rt = _runtimes(cfg, PLUGIN).get(HANDLER)
    if not isinstance(rt, dict):
        return False, f"containerd does not read {HANDLER} under {PLUGIN}"
    opts = rt.get("options") if isinstance(rt.get("options"), dict) else {}
    runc_opts = _runtimes(cfg, PLUGIN).get("runc", {}).get("options", {})
    checks = {
        "runtime_type": rt.get("runtime_type") == "io.containerd.runc.v2",
        "BinaryName": opts.get("BinaryName") == BINARY,
        "SystemdCgroup matches runc": isinstance(opts.get("SystemdCgroup"), bool)
        and opts.get("SystemdCgroup") == runc_opts.get("SystemdCgroup"),
    }
    failed = [name for name, ok in checks.items() if not ok]
    if failed:
        return False, f"{HANDLER} in config dump has unexpected {', '.join(failed)}"
    return True, f"containerd reads {HANDLER} under {PLUGIN}"


def verify_cri(info: dict) -> tuple[bool, str]:
    """Check `crictl info` output: the live CRI must know the handler, with userns support."""
    runtimes = info.get("config", {}).get("containerd", {}).get("runtimes", {})
    if HANDLER not in runtimes:
        return False, f"{HANDLER} not in live CRI runtimes {sorted(runtimes)}"
    opts = runtimes[HANDLER].get("options") or {}
    if opts.get("BinaryName", BINARY) != BINARY:
        return False, f"{HANDLER} BinaryName is {opts.get('BinaryName')!r}, not {BINARY}"

    def handler_lists(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("runtimeHandlers", "runtime_handlers") and isinstance(value, list):
                    yield value
                else:
                    yield from handler_lists(value)
        elif isinstance(node, list):
            for item in node:
                yield from handler_lists(item)

    for handlers in handler_lists(info):
        for h in handlers:
            if isinstance(h, dict) and h.get("name") == HANDLER:
                feats = h.get("features") or {}
                if feats.get("userNamespaces") or feats.get("user_namespaces"):
                    return True, f"{HANDLER} registered with user namespace support"
                return False, f"{HANDLER} registered without user namespace support: {feats}"
    return False, f"{HANDLER} missing from CRI runtimeHandlers"


def verify_cri_restored(info: dict) -> tuple[bool, str]:
    """Check `crictl info` after a rollback: a healthy CRI with runc and without the handler."""
    runtimes = info.get("config", {}).get("containerd", {}).get("runtimes", {})
    if not isinstance(runtimes, dict) or "runc" not in runtimes:
        return False, "runc missing from live CRI runtimes"
    if HANDLER in runtimes:
        return False, f"{HANDLER} is still in live CRI runtimes"
    conditions = (info.get("status") or {}).get("conditions") or []
    state = {c.get("type"): c.get("status") for c in conditions if isinstance(c, dict)}
    for cond in ("RuntimeReady", "NetworkReady"):
        if state.get(cond) is not True:
            return False, f"CRI condition {cond} is {state.get(cond)!r}, not true"
    return True, "CRI ready with runc and without sysbox-runc"


def _sha(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()


def atomic_write(path: str, data: str) -> None:
    st = os.lstat(path)
    if not os.path.isfile(path) or os.path.islink(path):
        raise Refused(f"{path} is not a regular file")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".config.toml.openhands-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fchmod(fh.fileno(), st.st_mode & 0o7777)
            if os.geteuid() == 0:
                os.fchown(fh.fileno(), st.st_uid, st.st_gid)
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    try:
        dfd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as exc:
        raise NotDurable(f"replaced {path}, but the directory fsync failed: {exc}") from exc


def _record(state_dir: str, action: str, before: str, after: str) -> None:
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    original = os.path.join(state_dir, "original-config.toml")
    if not os.path.exists(original):  # first-seen host config, kept for comparison
        with open(original, "w", encoding="utf-8") as fh:
            fh.write(before)
    with open(os.path.join(state_dir, "history.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"time": int(time.time()), "action": action,
                             "before_sha256": _sha(before), "after_sha256": _sha(after)}) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["plan", "render", "render-base", "apply", "remove", "verify-dump",
                                       "verify-cri", "verify-cri-restored"])
    ap.add_argument("--out", help="render, render-base: write the result here (never the live path)")
    ap.add_argument("--config", default="/etc/containerd/config.toml")
    ap.add_argument("--state-dir", default="/var/lib/openhands-sysbox-aks")
    args = ap.parse_args(argv)
    try:
        if args.action in ("verify-cri", "verify-cri-restored"):
            check = verify_cri if args.action == "verify-cri" else verify_cri_restored
            ok, msg = check(json.load(sys.stdin))
            print(msg)
            return 0 if ok else 1
        if args.action == "verify-dump":
            ok, msg = verify_dump(sys.stdin.read())
            print(msg)
            return 0 if ok else 1
        with open(args.config, encoding="utf-8") as fh:
            current = fh.read()
        desired = remove(current) if args.action in ("remove", "render-base") else plan(current, args.config)
        if args.action in ("render", "render-base"):
            if not args.out or os.path.realpath(args.out) == os.path.realpath(args.config):
                raise Refused("render needs --out pointing somewhere other than the live config")
            fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(desired)
            print(f"render: wrote candidate {args.out}")
            return EXIT_UNCHANGED if desired == current else EXIT_CHANGED
        if desired == current:
            print(f"{args.action}: no change")
            return EXIT_UNCHANGED
        if args.action == "plan":
            print("plan: sysbox-runc block would be written")
            return EXIT_CHANGED
        _record(args.state_dir, args.action, current, desired)
        atomic_write(args.config, desired)
        print(f"{args.action}: wrote {args.config} sha256={_sha(desired)}")
        return EXIT_CHANGED
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except NotDurable as exc:
        print(f"ERROR: {args.action}: {exc}; sha256={_sha(desired)} is live but not certified durable",
              file=sys.stderr)
        return EXIT_NOT_DURABLE
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
