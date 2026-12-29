"""AKS Sysbox evaluation helper: containerd 2.x TOML reconciliation and wiring.

All fixtures are synthetic; none is copied from a node.
- AKS_V3: version 3 split-CRI layout (CRI runtimes under
  io.containerd.cri.v1.runtime); the first regression.
- AKS_V2_SPLIT: the combination read back from a fresh AKS 1.35.8 / Ubuntu
  24.04.5 / containerd 2.3.7-4 worker. It declares version 2 but uses the same
  split io.containerd.cri.v1.runtime plugin, with no io.containerd.grpc.v1.cri
  text.
- UPSTREAM_MISMATCH: what sysbox-deploy-k8s v0.7.1-0 adds (nestybox/sysbox#997).
"""

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "aks-install/sysbox-eval"
SPEC = importlib.util.spec_from_file_location("reconcile_containerd", EVAL / "reconcile_containerd.py")
rc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rc)

READY_LABEL = "node-restriction.kubernetes.io/openhands-sysbox-runtime"
DEDICATED_TAINT = "openhands.dev/sysbox-eval"
# Candidate v2's gate; AKS's admission webhook refuses to remove a pool-configured taint.
OLD_GATE_TAINT = "startup-taint.cluster-autoscaler.kubernetes.io/sysbox-runtime"

AKS_V3 = """version = 3
oom_score = -999

[plugins."io.containerd.cri.v1.images"]
  [plugins."io.containerd.cri.v1.images".pinned_images]
    sandbox = "mcr.microsoft.com/oss/v2/kubernetes/pause:3.6"
  [plugins."io.containerd.cri.v1.images".registry]
    config_path = "/etc/containerd/certs.d"

[plugins."io.containerd.cri.v1.runtime"]
  enable_cdi = true
  [plugins."io.containerd.cri.v1.runtime".containerd]
    default_runtime_name = "runc"
    [plugins."io.containerd.cri.v1.runtime".containerd.runtimes.runc]
      runtime_type = "io.containerd.runc.v2"
      [plugins."io.containerd.cri.v1.runtime".containerd.runtimes.runc.options]
        BinaryName = "/usr/bin/runc"
        SystemdCgroup = true
    [plugins."io.containerd.cri.v1.runtime".containerd.runtimes.untrusted]
      runtime_type = "io.containerd.runc.v2"
      [plugins."io.containerd.cri.v1.runtime".containerd.runtimes.untrusted.options]
        BinaryName = "/usr/bin/runc"
  [plugins."io.containerd.cri.v1.runtime".cni]
    bin_dir = "/opt/cni/bin"
    conf_dir = "/etc/cni/net.d"

[metrics]
  address = "0.0.0.0:10257"
"""

AKS_V2_SPLIT = AKS_V3.replace("version = 3\n", "version = 2\n", 1)
SPLIT_SHAPES = pytest.mark.parametrize("original", [AKS_V3, AKS_V2_SPLIT], ids=["v3-split", "v2-split"])

# True legacy layout: containerd 1.x-style CRI plugin only.
LEGACY_V2 = """version = 2
[plugins."io.containerd.grpc.v1.cri".containerd]
  default_runtime_name = "runc"
  [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc]
    runtime_type = "io.containerd.runc.v2"
    [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc.options]
      SystemdCgroup = true
"""

UPSTREAM_MISMATCH = AKS_V3 + """
[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.sysbox-runc]
  runtime_type = "io.containerd.runc.v2"
[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.sysbox-runc.options]
  BinaryName = "/usr/bin/sysbox-runc"
  SystemdCgroup = true
"""


def runtimes(text, plugin=rc.PLUGIN):
    return tomllib.loads(text)["plugins"].get(plugin, {}).get("containerd", {}).get("runtimes", {})


@SPLIT_SHAPES
def test_registers_under_split_plugin_and_preserves_version(original):
    new = rc.plan(original)
    assert new.startswith(original)
    assert runtimes(new)["sysbox-runc"] == {
        "runtime_type": "io.containerd.runc.v2",
        "pod_annotations": ["nestybox.sysbox-runtime"],
        "options": {"BinaryName": "/usr/local/sbin/openhands-sysbox-runc-guard", "SystemdCgroup": True},
    }
    assert "io.containerd.grpc.v1.cri" not in new
    assert tomllib.loads(new)["version"] == tomllib.loads(original)["version"]
    without = tomllib.loads(new)
    del without["plugins"][rc.PLUGIN]["containerd"]["runtimes"]["sysbox-runc"]
    assert without == tomllib.loads(original)


def test_observed_v2_split_shape_is_supported():
    assert tomllib.loads(AKS_V2_SPLIT)["version"] == 2
    assert rc.plan(AKS_V2_SPLIT).startswith("version = 2\n")


@SPLIT_SHAPES
def test_mirrors_runc_cgroup_driver(original):
    cgroupfs = original.replace("SystemdCgroup = true", "SystemdCgroup = false")
    assert runtimes(rc.plan(cgroupfs))["sysbox-runc"]["options"]["SystemdCgroup"] is False


@SPLIT_SHAPES
def test_repeat_reconciliation_is_byte_identical(original):
    once = rc.plan(original)
    assert rc.plan(once) == once
    assert rc.plan(rc.plan(once)) == once


@SPLIT_SHAPES
def test_remove_restores_original_bytes(original):
    for text in (original, original.rstrip("\n")):
        applied = rc.plan(text)
        assert rc.remove(applied) == text
        assert rc.remove(text) == text


@pytest.mark.parametrize("text, reason", [
    (UPSTREAM_MISMATCH, "sysbox#997"),
    (AKS_V2_SPLIT.replace("[metrics]", '[plugins."io.containerd.cri.v1.runtime".containerd.runtimes.sysbox-runc]\n'
     '  runtime_type = "io.containerd.runc.v2"\n[metrics]'), "outside the managed block"),
    (LEGACY_V2, "legacy CRI layout"),
    (AKS_V2_SPLIT + '\n[plugins."io.containerd.grpc.v1.cri"]\n  enable_selinux = false\n', "mixed CRI layout"),
    (AKS_V2_SPLIT + "# io.containerd.grpc.v1.cri was here\n", "mixed CRI layout"),
    (AKS_V3.replace("version = 3\n", ""), "must be declared explicitly"),
    (AKS_V3.replace("version = 3\n", 'version = "2"\n'), "must be declared explicitly"),
    (AKS_V3.replace("version = 3\n", "version = 1\n"), "must be declared explicitly"),
    ('version = 2\n[plugins."io.containerd.internal.v1.opt"]\n  path = "/opt/containerd"\n', "plugin is missing"),
    (AKS_V2_SPLIT.replace("runtimes.runc]", "runtimes.crun]").replace("runtimes.runc.options]", "runtimes.crun.options]"),
     "no runc runtime"),
    (AKS_V2_SPLIT.replace("        SystemdCgroup = true\n", ""), "SystemdCgroup"),
    ('imports = ["conf.d/*.toml"]\n' + AKS_V2_SPLIT, "relative or invalid import"),
    (rc.plan(AKS_V3) + "# appended later\n", "added after"),
    (rc.plan(AKS_V2_SPLIT) + rc.render_block(True), "expected one managed block"),
    ("version = 2\n[plugins]\nx = [\n", "not valid TOML"),
], ids=["upstream-997", "unmanaged-sysbox", "true-legacy", "mixed", "legacy-string", "no-version",
        "quoted-version", "version-1", "no-split-plugin", "no-runc", "no-systemd-cgroup",
        "relative-import", "content-after-block", "duplicate-block", "invalid-toml"])
def test_unknown_legacy_mixed_or_ambiguous_state_is_refused(text, reason):
    with pytest.raises(rc.Refused, match=reason.replace(".", r"\.")):
        rc.plan(text)


def test_candidate_that_would_not_merge_is_refused():
    # Runtimes as an inline table cannot be extended by an appended table header.
    inline = (
        'version = 3\n[plugins."io.containerd.cri.v1.runtime".containerd]\n'
        'runtimes = { runc = { runtime_type = "io.containerd.runc.v2", options = { SystemdCgroup = true } } }\n'
    )
    assert runtimes(inline)["runc"]["options"]["SystemdCgroup"] is True
    with pytest.raises(rc.Refused, match="candidate containerd config is not valid TOML"):
        rc.plan(inline)


@pytest.mark.parametrize("content", ["# sysbox-runc from an earlier installer\n",
                                     '[plugins."io.containerd.grpc.v1.cri"]\n'])
def test_imported_sysbox_or_legacy_config_is_refused(tmp_path_factory, content):
    # Not tmp_path: its name comes from this test and contains "sysbox", which
    # would trip the in-file guard before the imported-content guard runs.
    imports = tmp_path_factory.mktemp("imports")
    assert "sysbox" not in str(imports).lower()
    (imports / "conf.d").mkdir()
    (imports / "conf.d/old.toml").write_text(content)
    text = f'imports = ["{imports}/conf.d/*.toml"]\n' + AKS_V2_SPLIT
    with pytest.raises(rc.Refused, match="imported"):
        rc.plan(text)


def run_cli(*args, stdin=None):
    return subprocess.run([sys.executable, "-I", str(EVAL / "reconcile_containerd.py"), *args],
                          input=stdin, capture_output=True, text=True)


@SPLIT_SHAPES
def test_cli_apply_is_atomic_idempotent_and_retains_state(tmp_path, original):
    AKS_V3 = original  # noqa: N806 - keeps assertions below shape-agnostic
    cfg, state = tmp_path / "config.toml", tmp_path / "state"
    cfg.write_text(AKS_V3)
    cfg.chmod(0o640)
    args = ("--config", str(cfg), "--state-dir", str(state))
    assert run_cli("plan", *args).returncode == 10
    assert cfg.read_text() == AKS_V3
    assert run_cli("apply", *args).returncode == 10
    applied = cfg.read_text()
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o640
    assert (state / "original-config.toml").read_text() == AKS_V3
    assert run_cli("apply", *args).returncode == 0
    assert cfg.read_text() == applied
    assert run_cli("remove", *args).returncode == 10
    assert cfg.read_text() == AKS_V3
    history = [json.loads(l) for l in (state / "history.jsonl").read_text().splitlines()]
    assert [h["action"] for h in history] == ["apply", "remove"]
    assert not [p for p in os.listdir(tmp_path) if p.startswith(".config.toml.openhands-")]


def test_cli_refusal_leaves_host_config_untouched(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(UPSTREAM_MISMATCH)
    result = run_cli("apply", "--config", str(cfg), "--state-dir", str(tmp_path / "state"))
    assert result.returncode == 3
    assert "REFUSED" in result.stderr and "sysbox#997" in result.stderr
    assert cfg.read_text() == UPSTREAM_MISMATCH
    assert not (tmp_path / "state").exists()


def test_cli_render_never_touches_the_live_config(tmp_path):
    cfg, out = tmp_path / "config.toml", tmp_path / "candidate.toml"
    cfg.write_text(AKS_V2_SPLIT)
    assert run_cli("render", "--config", str(cfg), "--out", str(out)).returncode == 10
    assert cfg.read_text() == AKS_V2_SPLIT
    assert out.read_text() == rc.plan(AKS_V2_SPLIT)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    same = run_cli("render", "--config", str(cfg), "--out", str(cfg))
    assert same.returncode == 3 and cfg.read_text() == AKS_V2_SPLIT


# Shaped like `containerd config dump` (always version 3, with defaults added).
DUMP_OK = """version = 3
[plugins."io.containerd.cri.v1.runtime".containerd]
  default_runtime_name = "runc"
  [plugins."io.containerd.cri.v1.runtime".containerd.runtimes.runc]
    runtime_type = "io.containerd.runc.v2"
    privileged_without_host_devices = false
    [plugins."io.containerd.cri.v1.runtime".containerd.runtimes.runc.options]
      BinaryName = "/usr/bin/runc"
      SystemdCgroup = true
  [plugins."io.containerd.cri.v1.runtime".containerd.runtimes.sysbox-runc]
    runtime_type = "io.containerd.runc.v2"
    runtime_path = ""
    pod_annotations = ["nestybox.sysbox-runtime"]
    [plugins."io.containerd.cri.v1.runtime".containerd.runtimes.sysbox-runc.options]
      BinaryName = "/usr/local/sbin/openhands-sysbox-runc-guard"
      SystemdCgroup = true
"""


@pytest.mark.parametrize("dump, ok", [
    (DUMP_OK, True),
    (DUMP_OK.replace("runtimes.sysbox-runc", "runtimes.other"), False),
    (DUMP_OK.replace(f'BinaryName = "{rc.GUARD_BINARY}"', 'BinaryName = "/usr/bin/runc"'), False),
    (DUMP_OK.replace(f'BinaryName = "{rc.GUARD_BINARY}"', 'BinaryName = "/usr/bin/sysbox-runc"'), False),
    (DUMP_OK.replace("      SystemdCgroup = true\n", "      SystemdCgroup = false\n", 1), False),
    (DUMP_OK.replace("io.containerd.cri.v1.runtime", "io.containerd.grpc.v1.cri"), False),
    ("not toml = [", False),
], ids=["registered", "absent", "wrong-binary", "unguarded-binary", "cgroup-mismatch", "legacy-only", "invalid"])
def test_effective_config_dump_check(dump, ok):
    assert rc.verify_dump(dump)[0] is ok
    assert run_cli("verify-dump", stdin=dump).returncode == (0 if ok else 1)


@pytest.mark.parametrize("info, ok", [
    ({"config": {"containerd": {"runtimes": {"sysbox-runc": {"options": {"BinaryName": "/usr/local/sbin/openhands-sysbox-runc-guard"}}}}},
      "runtimeHandlers": [{"name": "sysbox-runc", "features": {"userNamespaces": True}}]}, True),
    ({"config": {"containerd": {"runtimes": {"sysbox-runc": {}}}},
      "status": {"runtimeHandlers": [{"name": "sysbox-runc", "features": {"user_namespaces": True}}]}}, True),
    ({"config": {"containerd": {"runtimes": {"runc": {}}}}}, False),
    ({"config": {"containerd": {"runtimes": {"sysbox-runc": {"options": {"BinaryName": "/usr/bin/runc"}}}}},
      "runtimeHandlers": [{"name": "sysbox-runc", "features": {"userNamespaces": True}}]}, False),
    ({"config": {"containerd": {"runtimes": {"sysbox-runc": {}}}},
      "runtimeHandlers": [{"name": "sysbox-runc", "features": {}}]}, False),
    ({"config": {"containerd": {"runtimes": {"sysbox-runc": {}}}}}, False),
])
def test_live_registration_check(info, ok):
    assert rc.verify_cri(info)[0] is ok
    assert run_cli("verify-cri", stdin=json.dumps(info)).returncode == (0 if ok else 1)


def manifests():
    """installer.yaml by kind; where a kind repeats, the registrar's own object."""
    out = {}
    for d in yaml.safe_load_all((EVAL / "installer.yaml").read_text()):
        if d["kind"] not in out or d["metadata"]["name"] in ("sysbox-aks-node-gate", "openhands-sysbox-eval-node-gate"):
            out[d["kind"]] = d
    return out


def test_installer_is_confined_to_the_dedicated_pool():
    pod = manifests()["DaemonSet"]["spec"]["template"]["spec"]
    assert pod["nodeSelector"]["openhands.dev/sysbox-eval"] == "true"
    assert {t["key"] for t in pod["tolerations"]} == {DEDICATED_TAINT}  # not the held v2 pool's taint
    assert all(t.get("key") for t in pod["tolerations"])  # no blanket toleration
    env = {e["name"]: e for e in pod["initContainers"][0]["env"]}
    assert env["READY_LABEL_KEY"]["value"] == READY_LABEL and env["DEDICATED_TAINT_KEY"]["value"] == DEDICATED_TAINT
    assert env["EXPECTED_POOL"]["valueFrom"]["configMapKeyRef"] == {"name": "sysbox-aks-eval-target", "key": "pool"}


def test_pool_is_new_fixed_capacity_and_never_a_baseline_pool():
    pool = (EVAL / "create-sysbox-eval-pool.sh").read_text()
    assert 'pool="${SYSBOX_EVAL_POOL:-sbxeval}"' in pool and '--name "$pool"' in pool
    assert "platform|sandbox) die" in pool
    assert "az aks nodepool show" in pool and "already exists" in pool
    assert "nodepool update" not in pool and "nodepool delete" not in pool
    assert "--enable-cluster-autoscaler" not in pool and "enableAutoScaling" in pool
    assert '--node-taints "openhands.dev/sysbox-eval=true:NoSchedule"' in pool
    assert OLD_GATE_TAINT not in pool and READY_LABEL not in pool.split("--labels", 1)[1].split("\n", 1)[0]
    assert "platform|sandbox) echo \"REFUSED" in (EVAL / "node-gate.sh").read_text()


def test_only_unprivileged_containers_hold_the_api_token():
    pod = manifests()["DaemonSet"]["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    for c in pod["initContainers"] + pod["containers"]:
        has_token = any(m["name"] == "gate-token" for m in c.get("volumeMounts", []))
        privileged = c.get("securityContext", {}).get("privileged", False)
        assert not (has_token and privileged), c["name"]


def test_readiness_label_gate_contract_is_consistent():
    docs = manifests()
    policy = docs["ValidatingAdmissionPolicy"]["spec"]
    exprs = " ".join(v["expression"] for v in policy["validations"])
    assert f"'{READY_LABEL}'" in {v["name"]: v["expression"] for v in policy["variables"]}["key"]
    assert policy["failurePolicy"] == "Fail"
    assert "authentication.kubernetes.io/node-name" in exprs and "'verified'" in exprs
    # Every annotation other than the receipt must stay unchanged.
    assert "object.spec.taints" in exprs and "variables.oldAnnotations[k] == variables.newAnnotations[k]" in exprs
    rtc = docs["RuntimeClass"]
    assert rtc["handler"] == "sysbox-runc"
    assert rtc["scheduling"]["nodeSelector"] == {"openhands.dev/sysbox-eval": "true", READY_LABEL: "verified"}
    assert [t["key"] for t in rtc["scheduling"]["tolerations"]] == [DEDICATED_TAINT]
    values = yaml.safe_load((EVAL / "values-sysbox-eval.yaml").read_text())["runtime-api"]["env"]
    assert json.loads(values["RUNTIME_NODE_SELECTOR"]) == rtc["scheduling"]["nodeSelector"]
    assert [t["key"] for t in json.loads(values["RUNTIME_TOLERATIONS"])] == [DEDICATED_TAINT]
    assert OLD_GATE_TAINT not in (EVAL / "installer.yaml").read_text()


RECEIPT = "openhands.dev/sysbox-verified-boot-id"
BOOT, OLD_BOOT = "boot-2222", "boot-1111"

# A small API stand-in: nodes and Leases in JSON files, with merge patches,
# JSON patches (including "test"), server-side apply of Leases and lists.
FAKE_KUBECTL = r'''#!{python}
import json, os, sys
d = os.environ["FAKE_DIR"]
kcfg = [a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--kubeconfig=")]
if len(kcfg) != 1 or not os.path.isfile(kcfg[0]):  # every call must use the explicit config
    print("no explicit kubeconfig; would fall back to localhost:8080", file=sys.stderr); sys.exit(3)
args = [a for a in sys.argv[1:] if not a.startswith(("--request-timeout", "--kubeconfig="))]
with open(os.path.join(d, "calls.log"), "a") as log:
    log.write(" ".join(args) + "\n")
load = lambda n: json.load(open(os.path.join(d, n)))
save = lambda n, v: json.dump(v, open(os.path.join(d, n), "w"))
nodes, leases = load("nodes.json"), load("leases.json")
mode = os.environ.get("FAKE_PATCH_MODE", "accept")
if os.environ.get("FAKE_API") == "down":
    print("connection refused", file=sys.stderr); sys.exit(1)
if args[:2] == ["get", "node"]:
    if args[2] not in nodes:
        if "--ignore-not-found" in args:
            sys.exit(0)
        print("nodes not found", file=sys.stderr); sys.exit(1)
    print(json.dumps(nodes[args[2]])); sys.exit(0)
if args[:2] == ["get", "nodes"]:
    print(json.dumps({"items": [n for n in nodes.values()
                                if n["metadata"]["labels"].get("openhands.dev/sysbox-eval") == "true"]})); sys.exit(0)
if args[2:4] == ["get", "leases"]:
    if os.environ.get("FAKE_LEASE_LIST") == "garbage":
        print("<html>proxy error</html>"); sys.exit(0)
    count_file = os.path.join(d, "lease-lists")
    count = int(open(count_file).read()) + 1 if os.path.exists(count_file) else 1
    open(count_file, "w").write(str(count))
    if os.environ.get("FAKE_LEASE_RENEWED_AFTER_FIRST_LIST") and count > 1:
        import time
        for l in leases.values():  # the registrar renewed in the same boot
            l["spec"]["renewTime"] = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime())
        save("leases.json", leases)
    print(json.dumps({"items": list(leases.values())})); sys.exit(0)
if args[0] == "apply":
    if os.environ.get("FAKE_LEASE_MODE") == "reject":
        print("leases is forbidden", file=sys.stderr); sys.exit(1)
    lease = json.load(sys.stdin)
    leases[lease["metadata"]["name"]] = lease; save("leases.json", leases); sys.exit(0)
if args[:2] == ["patch", "node"]:
    name, kind, body = args[2], args[args.index("--type") + 1], json.loads(args[args.index("-p") + 1])
    if mode == "reject":
        print('admission webhook "aks-node-validating-webhook" denied the request', file=sys.stderr); sys.exit(1)
    race = os.environ.get("FAKE_RACE")
    if kind == "json" and race and not os.path.exists(os.path.join(d, "raced")):
        open(os.path.join(d, "raced"), "w").close()
        if race == "delete":
            del nodes[name]; save("nodes.json", nodes)
            print("nodes not found", file=sys.stderr); sys.exit(1)
        new_boot = "boot-3333"
        nodes[name]["metadata"]["annotations"][os.environ["FAKE_RECEIPT_KEY"]] = new_boot
        if race == "reverify":  # rebooted again and the registrar re-verified first
            import time
            nodes[name]["status"]["nodeInfo"]["bootID"] = new_boot
            leases["sysbox-gate-" + name] = {
                "metadata": {"name": "sysbox-gate-" + name, "annotations": {os.environ["FAKE_RECEIPT_KEY"]: new_boot}},
                "spec": {"holderIdentity": name, "leaseDurationSeconds": 60,
                         "renewTime": time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime())}}
            save("leases.json", leases)
        save("nodes.json", nodes)
    if name not in nodes:
        print("nodes not found", file=sys.stderr); sys.exit(1)
    node = nodes[name]
    if kind == "merge":
        for section in ("labels", "annotations"):
            target = node["metadata"].setdefault(section, {})
            for k, v in body["metadata"].get(section, {}).items():
                if v is None:
                    target.pop(k, None)
                else:
                    target[k] = v
    else:
        def walk(path):
            parts = [p.replace("~1", "/").replace("~0", "~") for p in path.split("/")[1:]]
            obj = node
            for p in parts[:-1]:
                obj = obj.get(p, {})
            return obj, parts[-1]
        for op in body:
            obj, key = walk(op["path"])
            if op["op"] == "test" and obj.get(key) != op["value"]:
                print("the server rejected our request: testing value failed", file=sys.stderr); sys.exit(1)
            if op["op"] == "remove" and key not in obj:
                print("the server rejected our request: path not found", file=sys.stderr); sys.exit(1)
        for op in body:
            obj, key = walk(op["path"])
            if op["op"] == "remove":
                del obj[key]
    if mode == "accept":
        save("nodes.json", nodes)
    sys.exit(0)  # "noop": reports success but nothing changes
sys.exit(2)
'''


def eval_node(name="aks-eval-0", *, boot=BOOT, labeled=False, receipt=None, userns=True, cordoned=False):
    labels = {"openhands.dev/sysbox-eval": "true", **({READY_LABEL: "verified"} if labeled else {})}
    annotations = {RECEIPT: receipt} if receipt else {}
    node = {"metadata": {"name": name, "uid": f"uid-{name}", "labels": labels, "annotations": annotations},
            "spec": {"taints": [{"key": DEDICATED_TAINT, "value": "true", "effect": "NoSchedule"}]},
            "status": {"nodeInfo": {"bootID": boot},
                       "conditions": [{"type": "Ready", "status": "True"}],
                       "runtimeHandlers": [{"name": "sysbox-runc", "features": {"userNamespaces": userns}}]}}
    if cordoned:
        node["spec"]["unschedulable"] = True
    return node


def lease_for(node, *, boot=BOOT, age=0, duration=60):
    from datetime import datetime, timezone
    renew = datetime.fromtimestamp(time.time() - age, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    return {"metadata": {"name": f"sysbox-gate-{node}", "annotations": {RECEIPT: boot},
                         "labels": {"app.kubernetes.io/name": "sysbox-aks-gate-lease"}},
            "spec": {"holderIdentity": node, "leaseDurationSeconds": duration, "renewTime": renew}}


def fake_api(tmp_path, nodes, leases=()):
    if not shutil.which("jq"):
        pytest.skip("jq is required to run node-gate.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "kubectl").write_text(FAKE_KUBECTL.replace("{python}", sys.executable))
    (bin_dir / "kubectl").chmod(0o755)
    sa = tmp_path / "sa"
    sa.mkdir(exist_ok=True)
    (sa / "token").write_text("SECRET-TOKEN-VALUE")
    (sa / "ca.crt").write_text("-----BEGIN CERTIFICATE-----\n")
    (tmp_path / "nodes.json").write_text(json.dumps({n["metadata"]["name"]: n for n in nodes}))
    (tmp_path / "leases.json").write_text(json.dumps({l["metadata"]["name"]: l for l in leases}))
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path),
            "FAKE_RECEIPT_KEY": RECEIPT, "SA_DIR": str(sa), "GATE_KUBECONFIG": str(tmp_path / "kubeconfig"),
            "KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443",
            "READY_LABEL_KEY": READY_LABEL, "LEASE_NAMESPACE": "openhands-sysbox-eval", "GATE_MAX_ITERATIONS": "1"}


def api_state(tmp_path):
    calls = (tmp_path / "calls.log").read_text().splitlines() if (tmp_path / "calls.log").exists() else []
    return (json.loads((tmp_path / "nodes.json").read_text()), json.loads((tmp_path / "leases.json").read_text()),
            calls)


def run_gate(tmp_path, *, verified=True, userns=True, labeled=False, receipt=None, mode="accept",
             stale_ready=False, file_boot=BOOT, host_boot=BOOT, node_boot=BOOT, checked_age=5,
             cordoned=False, lease_mode="accept"):
    host_run = tmp_path / "host-run"
    host_run.mkdir()
    node = eval_node(boot=node_boot, labeled=labeled, receipt=receipt, userns=userns, cordoned=cordoned)
    env = fake_api(tmp_path, [node])
    if verified:
        (host_run / "verified").write_text(
            f"boot_id={file_boot} checked={int(time.time()) - checked_age} sysbox=0.7.1 config_sha256=x\n")
    (tmp_path / "boot_id").write_text(host_boot + "\n")
    ready = tmp_path / "gate-ready"
    if stale_ready:
        ready.write_text("")
    env.update({"NODE_NAME": "aks-eval-0", "HOST_RUN_DIR": str(host_run), "GATE_READY_FILE": str(ready),
                "HOST_BOOT_ID_FILE": str(tmp_path / "boot_id"), "FAKE_PATCH_MODE": mode,
                "FAKE_LEASE_MODE": lease_mode})
    result = subprocess.run(["/bin/bash", str(EVAL / "node-gate.sh"), "gate"], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    nodes, leases, calls = api_state(tmp_path)
    node = nodes["aks-eval-0"]["metadata"]
    patches = [c for c in calls if c.startswith("patch node")]
    return ready.exists(), patches, node, leases, calls, result.stderr


def test_gate_labels_with_a_boot_receipt_after_renewing_the_heartbeat(tmp_path):
    ready, patches, node, leases, calls, _ = run_gate(tmp_path)
    assert ready and node["labels"][READY_LABEL] == "verified" and node["annotations"][RECEIPT] == BOOT
    assert len(patches) == 1  # label and receipt in one patch
    assert calls.index(next(c for c in calls if c.startswith("apply"))) < calls.index(patches[0])
    lease = leases["sysbox-gate-aks-eval-0"]
    assert lease["spec"]["holderIdentity"] == "aks-eval-0" and lease["metadata"]["annotations"][RECEIPT] == BOOT
    assert lease["metadata"]["ownerReferences"] == [
        {"apiVersion": "v1", "kind": "Node", "name": "aks-eval-0", "uid": "uid-aks-eval-0"}]
    assert lease["spec"]["leaseDurationSeconds"] == 60


@pytest.mark.parametrize("stale_ready", [False, True])
def test_rejected_label_patch_never_reports_ready(tmp_path, stale_ready):
    ready, patches, node, _, _, stderr = run_gate(tmp_path, mode="reject", stale_ready=stale_ready)
    assert not ready and READY_LABEL not in node["labels"]
    assert len(patches) == 1 and "REJECTED" in stderr and "denied the request" in stderr


def test_patch_that_reports_success_without_effect_is_not_ready(tmp_path):
    ready, patches, node, _, _, _ = run_gate(tmp_path, mode="noop")
    assert not ready and READY_LABEL not in node["labels"] and len(patches) == 1


@pytest.mark.parametrize("kwargs", [
    {"verified": False},
    {"userns": False},
    {"file_boot": OLD_BOOT},                       # evidence from the previous boot
    {"host_boot": OLD_BOOT},                       # host and node disagree
    {"node_boot": OLD_BOOT, "receipt": OLD_BOOT},  # kubelet has not reported the new boot yet
    {"checked_age": 600},                          # the installer stopped re-checking
    {"cordoned": True},                            # maintenance: never labelled while cordoned
], ids=["host-unverified", "no-userns", "evidence-from-old-boot", "host-boot-mismatch",
        "node-boot-mismatch", "stale-evidence", "cordoned"])
def test_unverified_node_loses_label_and_receipt(tmp_path, kwargs):
    kwargs.setdefault("receipt", BOOT)
    ready, patches, node, _, _, _ = run_gate(tmp_path, labeled=True, stale_ready=True, **kwargs)
    assert not ready and READY_LABEL not in node["labels"] and RECEIPT not in node["annotations"]
    assert len(patches) == 1


def test_relabel_in_a_new_boot_replaces_the_old_receipt(tmp_path):
    ready, _, node, _, _, _ = run_gate(tmp_path, labeled=True, receipt=OLD_BOOT)
    assert ready and node["annotations"][RECEIPT] == BOOT


def test_heartbeat_failure_never_opens_the_gate(tmp_path):
    ready, patches, node, _, _, stderr = run_gate(tmp_path, lease_mode="reject")
    assert not ready and patches == [] and READY_LABEL not in node["labels"]
    assert "heartbeat renewal failed" in stderr


def test_rejected_label_removal_is_reported_as_critical(tmp_path):
    ready, _, node, _, _, stderr = run_gate(tmp_path, verified=False, labeled=True, receipt=BOOT,
                                            mode="reject", stale_ready=True)
    assert not ready and node["labels"][READY_LABEL] == "verified"
    assert "CRITICAL" in stderr


def test_unverified_unlabelled_node_is_left_alone(tmp_path):
    ready, patches, node, leases, _, _ = run_gate(tmp_path, verified=False)
    assert not ready and patches == [] and READY_LABEL not in node["labels"] and leases == {}


# --- independent expiry -------------------------------------------------------

def run_expire(tmp_path, nodes, leases, **env_extra):
    env = fake_api(tmp_path, nodes, leases)
    env.update({"GATE_READY_FILE": str(tmp_path / "pass"), **env_extra})
    result = subprocess.run(["/bin/bash", str(EVAL / "node-gate.sh"), "expire"], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    nodes_after, _, calls = api_state(tmp_path)
    return result, nodes_after, calls, (tmp_path / "pass").exists()


def test_expiry_removes_a_label_left_from_the_previous_boot(tmp_path):
    # The observed reboot: new bootID, Ready, userns handler reported, old label
    # and receipt still present, neither eval container started in this boot.
    node = eval_node(boot=BOOT, labeled=True, receipt=OLD_BOOT)
    result, nodes, calls, passed = run_expire(tmp_path, [node], [lease_for("aks-eval-0", boot=OLD_BOOT)])
    meta = nodes["aks-eval-0"]["metadata"]
    assert READY_LABEL not in meta["labels"] and RECEIPT not in meta["annotations"]
    assert "boot-changed" in result.stdout and passed
    (patch,) = [c for c in calls if c.startswith("patch node")]
    ops = json.loads(patch.split(" -p ", 1)[1])
    assert ops[0] == {"op": "test", "path": "/metadata/annotations/openhands.dev~1sysbox-verified-boot-id",
                      "value": OLD_BOOT}
    assert {"op": "remove", "path": "/metadata/labels/node-restriction.kubernetes.io~1openhands-sysbox-runtime"} in ops


@pytest.mark.parametrize("lease, receipt, reason", [
    (None, BOOT, "no-heartbeat"),
    ({"age": 120}, BOOT, "heartbeat-expired"),
    ({"boot": OLD_BOOT}, BOOT, "heartbeat-from-another-boot"),
    ({}, None, "no-receipt"),
], ids=["registrar-gone", "heartbeat-expired", "lease-from-old-boot", "no-receipt"])
def test_expiry_removes_labels_without_a_live_same_boot_heartbeat(tmp_path, lease, receipt, reason):
    node = eval_node(labeled=True, receipt=receipt)
    leases = [] if lease is None else [lease_for("aks-eval-0", **lease)]
    result, nodes, _, _ = run_expire(tmp_path, [node], leases)
    assert READY_LABEL not in nodes["aks-eval-0"]["metadata"]["labels"] and reason in result.stdout


def test_expiry_keeps_fresh_gates_and_ignores_unlabelled_nodes(tmp_path):
    fresh = eval_node("aks-eval-0", labeled=True, receipt=BOOT)
    unlabelled = eval_node("aks-eval-1", boot="boot-x")
    result, nodes, calls, passed = run_expire(tmp_path, [fresh, unlabelled], [lease_for("aks-eval-0", age=20)])
    assert nodes["aks-eval-0"]["metadata"]["labels"][READY_LABEL] == "verified" and passed
    assert not [c for c in calls if c.startswith("patch")]
    assert calls.index(next(c for c in calls if c.startswith("get nodes"))) < \
        calls.index(next(c for c in calls if "get leases" in c))  # nodes first, then Leases


def test_expiry_cas_race_to_a_fresh_valid_gate_is_a_healthy_pass(tmp_path):
    # Between the read and the patch the node rebooted again and the registrar
    # re-verified it: the receipt test fails, a fresh read shows a valid gate.
    node = eval_node(labeled=True, receipt=OLD_BOOT)
    result, nodes, _, passed = run_expire(tmp_path, [node], [], FAKE_RACE="reverify")
    meta = nodes["aks-eval-0"]["metadata"]
    assert meta["labels"][READY_LABEL] == "verified" and meta["annotations"][RECEIPT] == "boot-3333"
    assert "changed concurrently and is now valid or gone; kept" in result.stdout
    assert passed and "UNRESOLVED" not in result.stderr


def test_expiry_cas_race_to_a_still_stale_gate_fails_the_pass(tmp_path):
    node = eval_node(labeled=True, receipt=OLD_BOOT)
    result, nodes, _, passed = run_expire(tmp_path, [node], [], FAKE_RACE="restale")
    assert nodes["aks-eval-0"]["metadata"]["labels"][READY_LABEL] == "verified"
    assert not passed and "UNRESOLVED: stale gate on aks-eval-0 (boot-changed) is still in place" in result.stderr


def test_expiry_treats_a_node_deleted_concurrently_as_resolved(tmp_path):
    node = eval_node(labeled=True, receipt=OLD_BOOT)
    result, nodes, _, passed = run_expire(tmp_path, [node], [], FAKE_RACE="delete")
    assert "aks-eval-0" not in nodes and passed and "UNRESOLVED" not in result.stderr


def test_persistent_policy_denial_fails_health_and_keeps_the_last_pass_time(tmp_path):
    node = eval_node(labeled=True, receipt=OLD_BOOT)
    (tmp_path / "pass").write_text("1000\n")  # an old healthy pass
    result, nodes, _, _ = run_expire(tmp_path, [node], [], FAKE_PATCH_MODE="reject")
    assert nodes["aks-eval-0"]["metadata"]["labels"][READY_LABEL] == "verified"
    assert "UNRESOLVED" in result.stderr
    assert (tmp_path / "pass").read_text() == "1000\n"  # not refreshed, so the probes fail


def test_unparseable_lease_list_fails_the_pass(tmp_path):
    node = eval_node(labeled=True, receipt=OLD_BOOT)
    result, nodes, calls, passed = run_expire(tmp_path, [node], [], FAKE_LEASE_LIST="garbage")
    assert not passed and "cannot evaluate gates" in result.stderr
    assert not [c for c in calls if c.startswith("patch")]
    assert nodes["aks-eval-0"]["metadata"]["labels"][READY_LABEL] == "verified"


def test_expiry_rereads_a_same_boot_heartbeat_before_removing(tmp_path):
    # Expired at the list, renewed by the registrar (same boot, same receipt)
    # before the removal: the short re-read keeps the gate.
    node = eval_node(labeled=True, receipt=BOOT)
    result, nodes, calls, passed = run_expire(tmp_path, [node], [lease_for("aks-eval-0", age=120)],
                                              FAKE_LEASE_RENEWED_AFTER_FIRST_LIST="1")
    assert nodes["aks-eval-0"]["metadata"]["labels"][READY_LABEL] == "verified" and passed
    assert "renewed or removed before expiry; kept" in result.stdout
    assert not [c for c in calls if c.startswith("patch")]
    assert [c for c in calls if c.startswith("get node aks-eval-0")]  # the re-read happened


def test_expiry_pass_is_unhealthy_when_the_api_is_unreachable(tmp_path):
    node = eval_node(labeled=True, receipt=OLD_BOOT)
    result, nodes, _, passed = run_expire(tmp_path, [node], [], FAKE_API="down")
    assert not passed and "cannot list nodes" in result.stderr


def test_explicit_in_cluster_kubeconfig_holds_references_only(tmp_path):
    node = eval_node(labeled=True, receipt=BOOT)
    result, _, calls, passed = run_expire(tmp_path, [node], [lease_for("aks-eval-0")])
    assert passed and calls  # the fake refuses any call without --kubeconfig=
    kcfg = tmp_path / "kubeconfig"
    cfg = yaml.safe_load(kcfg.read_text())
    sa = tmp_path / "sa"
    assert cfg["clusters"][0]["cluster"] == {"server": "https://10.0.0.1:443",
                                             "certificate-authority": f"{sa}/ca.crt"}
    assert cfg["users"][0]["user"] == {"tokenFile": f"{sa}/token"}  # rotation-safe, by path
    assert cfg["current-context"] == "in-cluster"
    assert "SECRET-TOKEN-VALUE" not in kcfg.read_text()
    assert stat.S_IMODE(kcfg.stat().st_mode) == 0o600
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("kubeconfig.")]  # no temp left behind
    script = (EVAL / "node-gate.sh").read_text()
    assert 'k() { kubectl --kubeconfig="$KCFG" --request-timeout=' in script
    assert script.count("kubectl ") == 1  # every call goes through k()


@pytest.mark.parametrize("host, port, server", [
    ("fd00::1", "443", "https://[fd00::1]:443"),
    (None, None, "https://kubernetes.default.svc"),
], ids=["ipv6", "service-dns-fallback"])
def test_kubeconfig_server_forms(tmp_path, host, port, server):
    env = fake_api(tmp_path, [eval_node()], [])
    for key, value in (("KUBERNETES_SERVICE_HOST", host), ("KUBERNETES_SERVICE_PORT", port)):
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    env["GATE_READY_FILE"] = str(tmp_path / "pass")
    result = subprocess.run(["/bin/bash", str(EVAL / "node-gate.sh"), "expire"], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert yaml.safe_load((tmp_path / "kubeconfig").read_text())["clusters"][0]["cluster"]["server"] == server


@pytest.mark.parametrize("change, message", [
    ({"KUBERNETES_SERVICE_HOST": 'evil"\n  insecure-skip-tls-verify: true'}, "unexpected KUBERNETES_SERVICE_HOST"),
    ({"KUBERNETES_SERVICE_PORT": "443x"}, "unexpected KUBERNETES_SERVICE_HOST/PORT"),
    ({"SA_DIR": "/nonexistent"}, "projected token or CA missing"),
], ids=["injected-host", "bad-port", "no-token"])
def test_kubeconfig_refuses_unsafe_inputs(tmp_path, change, message):
    env = fake_api(tmp_path, [eval_node()], [])
    env.update(change)
    result = subprocess.run(["/bin/bash", str(EVAL / "node-gate.sh"), "expire"], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 1 and message in result.stderr
    assert not (tmp_path / "kubeconfig").exists() and not (tmp_path / "calls.log").exists()


def test_every_gate_role_has_a_private_tmp_and_the_standard_projection():
    docs = list(yaml.safe_load_all((EVAL / "installer.yaml").read_text()))
    pods = [d["spec"]["template"]["spec"] for d in docs if d["kind"] in ("DaemonSet", "Deployment")]
    roles = {}
    for pod in pods:
        volumes = {v["name"]: v for v in pod["volumes"]}
        for c in pod.get("initContainers", []) + pod["containers"]:
            if "/scripts/node-gate.sh" not in c.get("command", []):
                continue
            mounts = {m["mountPath"]: m for m in c["volumeMounts"]}
            roles[c["command"][-1]] = c
            assert "emptyDir" in volumes[mounts["/tmp"]["name"]] and not mounts["/tmp"].get("readOnly")
            sa = volumes[mounts["/var/run/secrets/kubernetes.io/serviceaccount"]["name"]]["projected"]["sources"]
            paths = {s["serviceAccountToken"]["path"] for s in sa if "serviceAccountToken" in s}
            paths |= {i["path"] for s in sa if "configMap" in s for i in s["configMap"]["items"]}
            assert {"token", "ca.crt"} <= paths
            assert not [e for e in c.get("env", []) if "TOKEN" in e["name"].upper()]
    assert set(roles) == {"preflight", "gate", "expire"}


def test_gate_contract_in_manifests():
    docs = list(yaml.safe_load_all((EVAL / "installer.yaml").read_text()))
    by = {(d["kind"], d["metadata"]["name"]): d for d in docs}
    vap = {d["metadata"]["name"]: " ".join(" ".join(v["expression"].split()) for v in d["spec"]["validations"])
           for d in docs if d["kind"] == "ValidatingAdmissionPolicy"}
    gate = vap["openhands-sysbox-eval-node-gate"]
    assert "variables.newAnnotations[variables.receipt] == object.status.nodeInfo.bootID" in gate
    assert "(variables.key in variables.newLabels) == (variables.receipt in variables.newAnnotations)" in gate
    assert "!(has(object.spec.unschedulable) && object.spec.unschedulable)" in gate
    expiry = vap["openhands-sysbox-eval-gate-expiry"]
    assert "!(variables.key in variables.newLabels)" in expiry and "!(variables.receipt in variables.newAnnotations)" in expiry
    assert "variables.oldLabels['openhands.dev/sysbox-eval'] == 'true'" in expiry
    lease = vap["openhands-sysbox-eval-gate-lease"]
    assert "object.metadata.name == 'sysbox-gate-' + request.userInfo.extra['authentication.kubernetes.io/node-name'][0]" in lease
    for name in ("openhands-sysbox-eval-node-gate", "openhands-sysbox-eval-gate-expiry",
                 "openhands-sysbox-eval-gate-lease"):
        assert by[("ValidatingAdmissionPolicy", name)]["spec"]["failurePolicy"] == "Fail"
        assert by[("ValidatingAdmissionPolicyBinding", name)]["spec"]["validationActions"] == ["Deny"]
    # Least privilege: no delete, no create on nodes, Leases only in the eval namespace.
    assert by[("ClusterRole", "openhands-sysbox-eval-gate-expiry")]["rules"] == [
        {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list", "patch"]}]
    assert by[("Role", "sysbox-aks-gate-expiry-leases")]["rules"][0]["verbs"] == ["get", "list"]
    assert by[("Role", "sysbox-aks-node-gate-lease")]["rules"][0]["verbs"] == ["get", "create", "patch"]
    assert not [r for d in docs if d["kind"] in ("Role", "ClusterRole") for r in d["rules"] if "delete" in r["verbs"]]
    # The remover never runs on an eval node and holds no host access.
    dep = by[("Deployment", "sysbox-aks-gate-expiry")]["spec"]
    pod = dep["template"]["spec"]
    term = pod["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
    assert {"key": "openhands.dev/sysbox-eval", "operator": "DoesNotExist"} in term[0]["matchExpressions"]
    assert not pod.get("hostPID") and not pod.get("tolerations")
    assert not [v for v in pod["volumes"] if "hostPath" in v] and pod["automountServiceAccountToken"] is False
    (c,) = pod["containers"]
    assert c["command"] == ["/bin/bash", "/scripts/node-gate.sh", "expire"]
    assert c["securityContext"]["allowPrivilegeEscalation"] is False and "privileged" not in c["securityContext"]
    assert dep["replicas"] == 1 and "livenessProbe" in c
    # The RuntimeClass gate itself is unchanged.
    rtc = by[("RuntimeClass", "sysbox-runc")]
    assert rtc["scheduling"]["nodeSelector"] == {"openhands.dev/sysbox-eval": "true", READY_LABEL: "verified"}


def test_installer_writes_fresh_boot_scoped_evidence():
    script = (EVAL / "install-sysbox-aks.sh").read_text()
    assert "printf 'boot_id=%s checked=%s" in script and "/proc/sys/kernel/random/boot_id" in script
    assert 'mv -f "$VERIFIED.tmp" "$VERIFIED"' in script  # atomic
    loop = script[script.index("while sleep"):]
    assert "write_verified" in loop and '[ "$(config_sha)" = "$sha" ]' in script


def test_smoke_runs_unprivileged_under_sysbox_with_user_namespace():
    pod = yaml.safe_load((EVAL / "sysbox-docker-build-smoke.yaml").read_text())["spec"]
    assert pod["runtimeClassName"] == "sysbox-runc" and pod["hostUsers"] is False
    assert not pod["containers"][0].get("securityContext", {}).get("privileged")
    assert "volumes" not in pod


def test_baseline_aks_install_and_chart_stay_runc():
    base = (ROOT / "aks-install/values.yaml.tmpl").read_text()
    assert 'RUNTIME_CLASS: ""' in base
    aks_script = (EVAL / "install-sysbox-aks.sh").read_text()
    assert "containerd.d" not in aks_script and "k0s_managed" not in aks_script


def test_installer_readiness_probe_reads_the_host_path_from_the_host_mount_namespace():
    # v3 probed /host-run/verified, which an exec probe in this container never
    # sees: probes join the main process's mount namespace, and that process
    # (nsenter) is in the host's. The registrar keeps its /host-run mount.
    pod = manifests()["DaemonSet"]["spec"]["template"]["spec"]
    containers = {c["name"]: c for c in pod["containers"]}
    installer, gate = containers["installer"], containers["node-gate"]
    run_dir = next(v["hostPath"]["path"] for v in pod["volumes"] if v["name"] == "host-run")
    assert 'RUN_DIR=/run/openhands-sysbox-aks\n' in (EVAL / "install-sysbox-aks.sh").read_text()
    assert run_dir == "/run/openhands-sysbox-aks"
    assert installer["readinessProbe"]["exec"]["command"] == [
        "nsenter", "--target", "1", "--mount", "--", "test", "-f", f"{run_dir}/verified"]
    assert "host-run" not in {m["name"] for m in installer.get("volumeMounts", [])}
    assert {"name": "host-run", "mountPath": "/host-run", "readOnly": True} in gate["volumeMounts"]
    assert gate["readinessProbe"]["exec"]["command"] == ["test", "-f", "/tmp/gate-ready"]


REGISTER_SECTION = ("# --- register the runtime; bounded wait; roll back on failure",
                    "# --- retain the effective host config")

FAKE_SYSTEMCTL = """#!{python}
import os, sys, time
T, args = os.environ["FAKE_DIR"], sys.argv[1:]
with open(T + "/calls.log", "a") as log:
    log.write("systemctl " + " ".join(args) + "\\n")
down = T + "/containerd-down"
if args[0] == "restart":
    count_file = T + "/restarts"
    n = int(open(count_file).read()) if os.path.exists(count_file) else 0
    open(count_file, "w").write(str(n + 1))
    mode = os.environ.get("FAKE_RESTART", "ok")
    if mode == "hang":
        open(down, "w").close()
        time.sleep(60)
    if n == 0 and mode == "delete-config":
        os.remove(os.environ["FAKE_CONFIG"])  # the file vanishes during the failed restart
        sys.exit(1)
    if n == 0 and mode == "edit-config":
        open(os.environ["FAKE_CONFIG"], "a").write("# concurrent operator edit\\n")
        sys.exit(1)
    if mode == "fail-all" or (mode == "fail-first" and n == 0):
        open(down, "w").close()  # a failed restart leaves containerd down
        sys.exit(1)
    if os.path.exists(down):
        os.remove(down)
    # containerd reads its config only when it starts: snapshot what it loaded.
    cfg = os.environ["FAKE_CONFIG"]
    open(T + "/loaded.toml", "w").write(open(cfg).read() if os.path.exists(cfg) else "")
    sys.exit(0)
if args[0] == "is-active":
    unit = args[-1]
    if unit == "containerd":
        sys.exit(1 if os.path.exists(down) else 0)
    if unit == "kubelet":
        sys.exit(1 if os.environ.get("FAKE_KUBELET") == "down" else 0)
sys.exit(0)
"""

# The fake CRI reports whatever the live config bytes would give: with the
# managed block, sysbox-runc (registered only if FAKE_REGISTERS=1); without it,
# a plain runc CRI. A probe can only pass once the real bytes are restored.
FAKE_CRICTL = """#!{python}
import json, os, sys
T = os.environ["FAKE_DIR"]
with open(T + "/calls.log", "a") as log:
    log.write("crictl " + " ".join(sys.argv[1:]) + "\\n")
if os.path.exists(T + "/containerd-down"):
    sys.exit(1)
fail_first = os.environ.get("FAKE_CRI_FAIL_FIRST") or "0"  # transient CRI errors, then normal
if fail_first == "until-restart" and not os.path.exists(T + "/restarts"):
    sys.exit(1)  # this containerd only answers once it has been restarted
fail_first = int(fail_first) if fail_first.isdigit() else 0
if fail_first:
    n = int(open(T + "/cri-calls").read()) if os.path.exists(T + "/cri-calls") else 0
    open(T + "/cri-calls", "w").write(str(n + 1))
    if n < fail_first:
        sys.exit(1)
loaded = T + "/loaded.toml"  # the config the running containerd loaded, not the bytes on disk now
cfg = open(loaded).read() if os.path.exists(loaded) else ""
ready = os.environ.get("FAKE_PROBE") != "not-ready"
info = {"config": {"containerd": {"runtimes": {"runc": {}}}},
        "status": {"conditions": [{"type": "RuntimeReady", "status": True},
                                  {"type": "NetworkReady", "status": ready}]}}
if "# BEGIN openhands-sysbox-aks-eval" in cfg or os.environ.get("FAKE_PROBE") == "stale-handler":
    import re  # report the BinaryName the live bytes actually configure
    block = cfg.split("# BEGIN openhands-sysbox-aks-eval", 1)[-1]
    m = re.search(r'BinaryName = "([^"]+)"', block)
    info["config"]["containerd"]["runtimes"]["sysbox-runc"] = {
        "options": {"BinaryName": m.group(1) if m else "/usr/local/sbin/openhands-sysbox-runc-guard"}}
    info["runtimeHandlers"] = [{"name": "sysbox-runc", "features": {
        "userNamespaces": os.environ.get("FAKE_REGISTERS") == "1"}}]
print(json.dumps(info))
"""

# Stands in for reconcile_containerd.py only where a test injects a fault.
FAKE_RECONCILE = """reconcile() {
  local real=(python3 -I "$STAGE/reconcile_containerd.py" --config "$CONFIG" --state-dir "$STATE_DIR")
  if [ "$1" = apply ] && [ -n "${FAKE_APPLY:-}" ]; then
    case "$FAKE_APPLY" in
      error-no-write) echo "ERROR: injected before replace" >&2; return 1 ;;
      error-after-write) "${real[@]}" apply; echo "ERROR: injected directory fsync failure" >&2; return 1 ;;
      error-unknown-bytes) printf 'garbage\\n' > "$CONFIG"; return 1 ;;
      success-wrong-bytes) "${real[@]}" apply; printf '# drift\\n' >> "$CONFIG"; return 10 ;;
      not-durable) "${real[@]}" apply; echo "ERROR: injected directory fsync failure" >&2; return 4 ;;
    esac
  fi
  if [ "$1" = remove ] && [ "${FAKE_REMOVE:-}" = fail ]; then echo "ERROR: injected" >&2; return 1; fi
  if [ "$1" = remove ] && [ "${FAKE_REMOVE:-}" = not-durable ]; then
    "${real[@]}" remove; [ $? -eq 10 ] || return 1
    echo "ERROR: injected directory fsync failure" >&2; return 4
  fi
  if [ "$1" = remove ] && [ "${FAKE_REMOVE:-}" = wrong-bytes ]; then
    python3 -I "$STAGE/reconcile_containerd.py" --config "$CONFIG" --state-dir "$STATE_DIR" remove
    [ $? -eq 10 ] || return 1
    printf '# drift\\n' >> "$CONFIG"; return 10
  fi
  python3 -I "$STAGE/reconcile_containerd.py" --config "$CONFIG" --state-dir "$STATE_DIR" "$@"
}
RECONCILE=(reconcile)
"""


def run_register(tmp_path, *, config=AKS_V3, registers=False, restart="ok", remove=None, probe=None,
                 kubelet="up", apply=None, cri_fail_first=0, unchanged_probe=1):
    for tool in ("timeout", "sha256sum"):
        if not shutil.which(tool):
            pytest.skip(f"{tool} (GNU coreutils, as on the Ubuntu host) is required")
    script = (EVAL / "install-sysbox-aks.sh").read_text()
    start = script.index(REGISTER_SECTION[0])
    section = script[start:script.index(REGISTER_SECTION[1], start)]
    bin_dir, state = tmp_path / "bin", tmp_path / "state"
    bin_dir.mkdir(); state.mkdir()
    for name, body in (("systemctl", FAKE_SYSTEMCTL), ("crictl", FAKE_CRICTL)):
        (bin_dir / name).write_text(body.replace("{python}", sys.executable))
        (bin_dir / name).chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)
    cfg = tmp_path / "config.toml"
    cfg.write_text(config)
    (tmp_path / "loaded.toml").write_text(config)  # containerd is running on the pre-apply bytes
    harness = f"""set -euo pipefail
STAGE="{EVAL}"; CONFIG="{cfg}"; STATE_DIR="{state}"; FAILED="{state}/FAILED"
REGISTER_TIMEOUT_SECONDS=1; RESTART_TIMEOUT_SECONDS=2; ROLLBACK_PROBE_TIMEOUT_SECONDS=1; POLL_SECONDS=0.1
UNCHANGED_PROBE_SECONDS={unchanged_probe}
log() {{ echo "==> $*"; }}
refuse() {{ echo "REFUSED: $*" >&2; exit 3; }}
{FAKE_RECONCILE}
{section}
echo REACHED_END
"""
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path),
           "FAKE_CONFIG": str(cfg), "FAKE_REGISTERS": "1" if registers else "0", "FAKE_RESTART": restart,
           "FAKE_REMOVE": remove or "", "FAKE_PROBE": probe or "", "FAKE_KUBELET": kubelet,
           "FAKE_APPLY": apply or "", "FAKE_CRI_FAIL_FIRST": str(cri_fail_first)}
    started = time.monotonic()
    result = subprocess.run(["/bin/bash", "-c", harness], capture_output=True, text=True, timeout=60, env=env)
    elapsed = time.monotonic() - started
    calls = (tmp_path / "calls.log").read_text().splitlines() if (tmp_path / "calls.log").exists() else []
    failed = (state / "FAILED").read_text() if (state / "FAILED").exists() else None
    return result, calls, failed, (cfg.read_text() if cfg.exists() else None), elapsed


def failed_fields(text):
    return dict(f.split("=", 1) for f in text.split() if "=" in f and not f.startswith('"'))


@pytest.mark.parametrize("restart, cause", [
    ("fail-first", "containerd restart failed"),
    ("ok", "sysbox-runc not registered within 1s"),
], ids=["restart-fails", "never-registers"])
def test_rollback_restores_real_bytes_and_proves_recovery(tmp_path, restart, cause):
    result, calls, failed, config, _ = run_register(tmp_path, restart=restart)
    assert result.returncode == 1 and "REACHED_END" not in result.stdout
    assert config == AKS_V3  # the real file is back to the original bytes
    f = failed_fields(failed)
    assert f["result"] == "recovered" and f["restore"] == f["restart"] == f["probe"] == "ok"
    assert f["expected_sha256"] == f["actual_sha256"] == rc._sha(AKS_V3)
    assert f'cause="{cause}"' in failed
    assert "rollback complete" in result.stdout
    # reset-failed before the rollback restart, and the probe read the live CRI after it.
    i = calls.index("systemctl reset-failed containerd")
    assert calls[i + 1] == "systemctl restart containerd"
    assert any(c.startswith("crictl ") and "--timeout 15s info" in c for c in calls[i + 2:])


def test_rollback_after_an_existing_managed_block_restores_the_base(tmp_path):
    # A block left by an earlier run: apply reports no change, the handler is
    # not registered, so the restart path runs and must roll back to the base.
    result, _, failed, config, _ = run_register(tmp_path, config=rc.plan(AKS_V3))
    assert result.returncode == 1
    assert config == AKS_V3 and failed_fields(failed)["result"] == "recovered"
    assert (tmp_path / "state" / "expected-restored-config.toml").read_text() == AKS_V3


@pytest.mark.parametrize("kwargs, stage, value", [
    ({"remove": "fail"}, "restore", "failed:remove-exit-1"),
    ({"remove": "wrong-bytes"}, "restore", "failed:config-sha256-mismatch"),
    ({"restart": "fail-all"}, "restart", "failed:restart"),
    ({"probe": "not-ready"}, "probe", "failed:not-healthy-within-1s"),
    ({"probe": "stale-handler"}, "probe", "failed:not-healthy-within-1s"),
    ({"kubelet": "down"}, "probe", "failed:not-healthy-within-1s"),
], ids=["remove-fails", "wrong-bytes", "rollback-restart-fails", "cri-not-ready", "handler-still-live",
        "kubelet-down"])
def test_incomplete_rollback_is_never_reported_as_recovered(tmp_path, kwargs, stage, value):
    result, _, failed, config, _ = run_register(tmp_path, **kwargs)
    assert result.returncode == 2 and "REACHED_END" not in result.stdout
    f = failed_fields(failed)
    assert f["result"] == "unrecovered" and f[stage] == value
    assert "result=recovered" not in failed and "block removed" not in failed
    assert "rollback complete" not in result.stdout and "ROLLBACK INCOMPLETE" in result.stderr
    if kwargs.get("remove") == "fail":
        assert "# BEGIN openhands-sysbox-aks-eval" in config  # nothing claims otherwise
        assert f["actual_sha256"] != f["expected_sha256"]
    if kwargs.get("remove") == "wrong-bytes":
        assert config == AKS_V3 + "# drift\n" and f["actual_sha256"] != f["expected_sha256"]


def test_unreadable_config_is_recorded_and_recovery_still_attempted(tmp_path):
    # Under set -euo pipefail a failing hash must not abort before FAILED is written.
    result, calls, failed, config, _ = run_register(tmp_path, restart="delete-config")
    assert config is None and result.returncode == 2
    f = failed_fields(failed)
    assert f["restore"] == "failed:config-unreadable" and f["actual_sha256"] == "unreadable"
    assert f["result"] == "unrecovered" and f["restart"] == "ok"  # recovery was still attempted
    assert calls.count("systemctl restart containerd") == 2
    assert any(c.startswith("crictl ") for c in calls[calls.index("systemctl reset-failed containerd"):])


def test_concurrent_edit_is_left_in_place_not_overwritten(tmp_path):
    result, calls, failed, config, _ = run_register(tmp_path, restart="edit-config")
    assert result.returncode == 2
    assert config == rc.plan(AKS_V3) + "# concurrent operator edit\n"  # untouched by rollback
    f = failed_fields(failed)
    assert f["restore"] == "failed:unknown-config-bytes-left-in-place" and f["result"] == "unrecovered"


def test_apply_error_after_the_write_is_rolled_back_with_proof(tmp_path):
    result, _, failed, config, _ = run_register(tmp_path, apply="error-after-write")
    assert result.returncode == 1 and config == AKS_V3
    f = failed_fields(failed)
    assert f["result"] == "recovered" and 'cause="apply exit 1 after writing the managed block"' in failed


def test_apply_error_without_a_write_is_a_plain_refusal(tmp_path):
    result, calls, failed, config, _ = run_register(tmp_path, apply="error-no-write")
    assert result.returncode == 3 and "apply failed without writing (exit 1)" in result.stderr
    assert failed is None and config == AKS_V3
    assert not [c for c in calls if c.startswith("systemctl restart")]


@pytest.mark.parametrize("apply, rcode", [("error-unknown-bytes", 1), ("success-wrong-bytes", 10)])
def test_unaccounted_bytes_after_apply_are_never_overwritten(tmp_path, apply, rcode):
    result, calls, failed, config, _ = run_register(tmp_path, apply=apply)
    assert result.returncode == 2 and "APPLY UNACCOUNTED" in result.stderr
    assert config == ("garbage\n" if apply == "error-unknown-bytes" else rc.plan(AKS_V3) + "# drift\n")
    f = failed_fields(failed)
    assert f["result"] == "unrecovered" and f["restore"] == "not-attempted:unknown-config-bytes-left-in-place"
    assert f'cause="apply exit {rcode} left unknown config bytes"' in failed
    assert not [c for c in calls if c.startswith("systemctl restart")]  # containerd not restarted on it


def test_directory_fsync_failure_reports_an_error_after_the_bytes_landed(tmp_path, monkeypatch):
    # The real failure mode the installer must tell apart from a no-write refusal.
    cfg = tmp_path / "config.toml"
    cfg.write_text(AKS_V3)
    real_fsync, calls = os.fsync, []

    def fsync(fd):
        calls.append(fd)
        if len(calls) == 2:  # the file fsync passed; the directory fsync fails
            raise OSError(5, "injected EIO")
        return real_fsync(fd)

    monkeypatch.setattr(rc.os, "fsync", fsync)
    # A distinct exit: the bytes were replaced (live) but not certified durable.
    assert rc.main(["apply", "--config", str(cfg), "--state-dir", str(tmp_path / "state")]) == rc.EXIT_NOT_DURABLE
    assert cfg.read_text() == rc.plan(AKS_V3)
    assert rc.EXIT_NOT_DURABLE not in (rc.EXIT_UNCHANGED, rc.EXIT_CHANGED, rc.EXIT_REFUSED, rc.EXIT_ERROR)


def test_file_fsync_failure_before_the_replace_is_a_plain_error_with_the_original_in_place(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(AKS_V3)

    def fsync(fd):
        raise OSError(5, "injected EIO")

    monkeypatch.setattr(rc.os, "fsync", fsync)
    assert rc.main(["apply", "--config", str(cfg), "--state-dir", str(tmp_path / "state")]) == rc.EXIT_ERROR
    assert cfg.read_text() == AKS_V3
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".config.toml.openhands-")]


@pytest.mark.parametrize("apply, cause", [
    ("error-after-write", "apply exit 1 after writing the managed block"),
    ("not-durable", "its directory fsync failed (exit 4)"),
], ids=["error-after-write", "replaced-not-durable"])
def test_apply_failure_before_any_restart_rolls_back_without_restarting_containerd(tmp_path, apply, cause):
    # containerd was never restarted on the candidate, so it is still running
    # the pre-apply config: the live CRI proves the restored state; no restart.
    result, calls, failed, config, _ = run_register(tmp_path, apply=apply)
    assert result.returncode == 1 and config == AKS_V3
    f = failed_fields(failed)
    assert f["result"] == "recovered" and f["restore"] == "ok" and f["probe"] == "ok"
    assert f["restart"] == "skipped:candidate-never-loaded"
    assert cause in failed
    assert not [c for c in calls if c.startswith("systemctl restart")]
    assert any(c.startswith("crictl ") and "--timeout 15s info" in c for c in calls)


def test_apply_failure_restarts_when_the_running_config_is_not_the_restored_state(tmp_path):
    # An earlier unguarded block is loaded; apply migrates it and then fails.
    # The live CRI still shows sysbox-runc, so a restart is required to load
    # the restored base, and it is proved afterwards.
    result, calls, failed, config, _ = run_register(tmp_path, config=OLD_BLOCK_V3, apply="error-after-write")
    assert result.returncode == 1 and config == AKS_V3
    f = failed_fields(failed)
    assert f["result"] == "recovered" and f["restart"] == "ok" and f["probe"] == "ok"
    assert calls.count("systemctl restart containerd") == 1


def test_apply_failure_never_restarts_containerd_onto_unrestored_candidate_bytes(tmp_path):
    result, calls, failed, config, _ = run_register(tmp_path, apply="error-after-write", remove="fail")
    assert result.returncode == 2 and config == rc.plan(AKS_V3)
    f = failed_fields(failed)
    assert f["restore"] == "failed:remove-exit-1" and f["result"] == "unrecovered"
    assert f["restart"] == "skipped:restore-failed-and-candidate-never-loaded"
    assert not [c for c in calls if c.startswith("systemctl restart")]


@pytest.mark.parametrize("kwargs, restart", [
    ({"apply": "not-durable"}, "skipped:candidate-never-loaded"),
    ({}, "ok"),
], ids=["apply-not-durable", "never-registers"])
def test_rollback_with_a_non_durable_restore_is_never_reported_as_recovered(tmp_path, kwargs, restart):
    result, calls, failed, config, _ = run_register(tmp_path, remove="not-durable", **kwargs)
    assert result.returncode == 2 and config == AKS_V3  # the restored bytes are live
    f = failed_fields(failed)
    assert f["restore"] == "ok-not-durable:dir-fsync-failed" and f["restart"] == restart
    assert f["result"] == "recovered-not-durable" and f["probe"] == "ok"
    assert f["expected_sha256"] == f["actual_sha256"]
    assert "ROLLBACK NOT DURABLE" in result.stderr and "rollback complete" not in result.stdout


def test_hung_restarts_are_bounded(tmp_path):
    result, _, failed, _, elapsed = run_register(tmp_path, restart="hang")
    assert result.returncode == 2 and elapsed < 20
    f = failed_fields(failed)
    assert f["restart"] == "failed:restart" and f["result"] == "unrecovered"
    assert 'cause="containerd restart failed"' in failed


def test_successful_registration_skips_rollback(tmp_path):
    result, calls, failed, config, _ = run_register(tmp_path, registers=True)
    assert result.returncode == 0 and "REACHED_END" in result.stdout
    assert failed is None and config == rc.plan(AKS_V3)
    assert "systemctl reset-failed containerd" not in calls


def test_unchanged_config_rides_out_a_transient_cri_failure_without_restarting(tmp_path):
    # The block is already in place (apply exit 0) and containerd has it
    # loaded; the first CRI probes fail transiently. Re-probing within the
    # short bound must succeed without restarting a healthy containerd.
    result, calls, failed, config, _ = run_register(tmp_path, config=rc.plan(AKS_V3), registers=True,
                                                     cri_fail_first=3, unchanged_probe=5)
    assert result.returncode == 0 and "REACHED_END" in result.stdout, result.stderr
    assert failed is None and config == rc.plan(AKS_V3)
    assert "systemctl restart containerd" not in calls
    assert sum(c.startswith("crictl ") for c in calls) >= 4  # 3 failures, then the passing probe


def test_unchanged_config_already_registered_is_not_restarted(tmp_path):
    result, calls, failed, _, _ = run_register(tmp_path, config=rc.plan(AKS_V3), registers=True)
    assert result.returncode == 0 and failed is None
    assert "systemctl restart containerd" not in calls


def test_unchanged_config_persistently_unregistered_restarts_after_the_bound_then_rolls_back(tmp_path):
    result, calls, failed, config, elapsed = run_register(tmp_path, config=rc.plan(AKS_V3), unchanged_probe=1)
    assert result.returncode == 1 and "REACHED_END" not in result.stdout
    i = calls.index("systemctl restart containerd")
    assert any(c.startswith("crictl ") for c in calls[:i])  # probed before the restart
    assert "config unchanged but sysbox-runc not registered within 1s" in result.stdout
    assert config == AKS_V3 and failed_fields(failed)["result"] == "recovered"
    assert 'cause="sysbox-runc not registered within 1s"' in failed


def test_unchanged_config_recovers_by_restart_when_reprobing_is_not_enough(tmp_path):
    # Probes fail for the whole bound; the restart then fixes it and the
    # post-restart wait succeeds: no rollback, block kept.
    result, calls, failed, config, _ = run_register(tmp_path, config=rc.plan(AKS_V3), registers=True,
                                                     cri_fail_first="until-restart", unchanged_probe=1)
    assert result.returncode == 0 and "REACHED_END" in result.stdout, result.stderr
    assert failed is None and config == rc.plan(AKS_V3)
    i = calls.index("systemctl restart containerd")
    assert sum(c.startswith("crictl ") for c in calls[:i]) >= 2  # re-probed before restarting
    assert calls.count("systemctl restart containerd") == 1


def test_changed_config_restarts_immediately_without_the_unchanged_probe(tmp_path):
    result, calls, failed, config, elapsed = run_register(tmp_path, registers=True, unchanged_probe=30)
    assert result.returncode == 0 and failed is None and config == rc.plan(AKS_V3)
    i = calls.index("systemctl restart containerd")
    assert not any(c.startswith("crictl ") for c in calls[:i])
    assert elapsed < 20  # did not wait out the 30s unchanged-config bound


def test_installer_bounds_the_unchanged_config_probe():
    script = (EVAL / "install-sysbox-aks.sh").read_text()
    assert 'UNCHANGED_PROBE_SECONDS="${UNCHANGED_PROBE_SECONDS:-15}"' in script
    assert 'wait_registered "$UNCHANGED_PROBE_SECONDS"' in script


def test_restored_cri_check():
    healthy = {"config": {"containerd": {"runtimes": {"runc": {}}}},
               "status": {"conditions": [{"type": "RuntimeReady", "status": True},
                                         {"type": "NetworkReady", "status": True}]}}
    assert rc.verify_cri_restored(healthy)[0]
    stale = json.loads(json.dumps(healthy))
    stale["config"]["containerd"]["runtimes"]["sysbox-runc"] = {}
    no_runc = json.loads(json.dumps(healthy))
    no_runc["config"]["containerd"]["runtimes"] = {}
    not_ready = json.loads(json.dumps(healthy))
    not_ready["status"]["conditions"][0]["status"] = False
    for bad in (stale, no_runc, not_ready, {}):
        assert not rc.verify_cri_restored(bad)[0]
    assert run_cli("verify-cri-restored", stdin=json.dumps(healthy)).returncode == 0
    assert run_cli("verify-cri-restored", stdin="").returncode == 1  # crictl printed nothing


def test_cli_render_base_writes_the_rollback_target_only(tmp_path):
    cfg, out = tmp_path / "config.toml", tmp_path / "base.toml"
    cfg.write_text(rc.plan(AKS_V3))
    assert run_cli("render-base", "--config", str(cfg), "--out", str(out)).returncode == 10
    assert out.read_text() == AKS_V3 and cfg.read_text() == rc.plan(AKS_V3)
    assert run_cli("render-base", "--config", str(cfg), "--out", str(cfg)).returncode == 3


def test_coldstart_overlay_binds_verified_names_and_ordered_budgets():
    values = yaml.safe_load((EVAL / "values-sysbox-eval-coldstart.yaml").read_text())
    assert set(values) == {"env", "runtime-api"}
    env = values["env"]
    assert env == {
        "OH_SANDBOX_KIND": "RemoteSandboxServiceInjector",
        "OH_SANDBOX_API_KEY": "$(SANDBOX_API_KEY)",
        "OH_SANDBOX_API_URL": "$(SANDBOX_REMOTE_RUNTIME_API_URL)",
        "OH_SANDBOX_START_SANDBOX_TIMEOUT": "630",
        "OH_APP_CONVERSATION_KIND": "LiveStatusAppConversationServiceInjector",
        "OH_APP_CONVERSATION_SANDBOX_STARTUP_TIMEOUT": "660",
    }
    assert values["runtime-api"] == {"env": {"STARTUP_GRACE_PERIOD": "600"}}
    grace = int(values["runtime-api"]["env"]["STARTUP_GRACE_PERIOD"])
    assert grace < int(env["OH_SANDBOX_START_SANDBOX_TIMEOUT"]) < int(env["OH_APP_CONVERSATION_SANDBOX_STARTUP_TIMEOUT"])
    chart_env = (ROOT / "charts/openhands/templates/_env.yaml").read_text()
    for ref in ("SANDBOX_API_KEY", "SANDBOX_REMOTE_RUNTIME_API_URL"):
        assert f"- name: {ref}\n" in chart_env  # $(...) targets the chart defines
    base = yaml.safe_load((EVAL / "values-sysbox-eval.yaml").read_text())
    assert "env" not in base and "STARTUP_GRACE_PERIOD" not in base["runtime-api"]["env"]


# --- read-only verification of an existing autoscaled pool --------------------

VERIFY = EVAL / "verify-sysbox-eval-autoscale.sh"
FAKE_CLI = """#!{python}
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(" ".join([os.path.basename(sys.argv[0])] + sys.argv[1:]) + "\\n")
fx = json.load(open(os.environ["FAKE_FIXTURE"]))
args = sys.argv[1:]
if os.path.basename(sys.argv[0]) == "az":
    if fx.get("az_hang"):  # hang with a child, like the az wrapper running python
        import subprocess, time
        child = subprocess.Popen(["sleep", "60"])
        open(os.environ["FAKE_LOG"] + ".child", "w").write(str(child.pid))
        time.sleep(60)
    print(json.dumps(fx["agentpool"]))
elif "runtimeclass" in args:
    print(json.dumps(fx["runtimeclass"]))
elif "nodes" in args:
    print(json.dumps({"items": fx["nodes"]}))
elif "events" in args:
    print(json.dumps({"items": fx["events"]}))
elif "pod" in args:
    print(json.dumps(fx["pod"]))
elif "deployment" in args:
    print(json.dumps(fx["deployment"]))
elif "validatingadmissionpolicy" in args:
    if not fx.get("vap"):
        sys.exit("not found")
    print("validatingadmissionpolicy/openhands-sysbox-capacity-reservation")
else:
    sys.exit("unexpected call")
"""


def _verified_node(name, *, labelled=True, handler=True, ready=True):
    return {"metadata": {"name": name, "labels": {"openhands.dev/sysbox-eval": "true",
                                                  **({READY_LABEL: "verified"} if labelled else {})}},
            "status": {"conditions": [{"type": "Ready", "status": str(ready)}],
                       "runtimeHandlers": [{"name": "sysbox-runc", "features": {"userNamespaces": handler}}]}}


def _fixture(**over):
    fx = {
        "agentpool": {"mode": "User", "osSku": "Ubuntu", "enableAutoScaling": True, "minCount": 1, "maxCount": 2,
                      "nodeLabels": {"openhands.dev/sysbox-eval": "true"},
                      "nodeTaints": ["openhands.dev/sysbox-eval=true:NoSchedule"]},
        "runtimeclass": {"handler": "sysbox-runc", "scheduling": {"nodeSelector": {
            "openhands.dev/sysbox-eval": "true", READY_LABEL: "verified"}}},
        "nodes": [_verified_node("aks-sbxeval-0")],
        "pod": {"metadata": {"uid": "u-123"}, "spec": {"runtimeClassName": "sysbox-runc"}},
        "events": [{"lastTimestamp": "2026-12-04T00:00:00Z", "reason": "TriggeredScaleUp",
                    "message": "pod triggered scale-up: [{aks-sbxeval-vmss 1->2 (max: 2)}]"}],
    }
    for key, value in over.items():
        if key in fx["agentpool"] or key in ("minCount", "maxCount", "nodeLabels", "nodeTaints"):
            fx["agentpool"][key] = value
        else:
            fx[key] = value
    return fx


def run_verify(tmp_path, fixture, **env_extra):
    if not shutil.which("jq"):
        pytest.skip("jq is required to run verify-sysbox-eval-autoscale.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in ("az", "kubectl"):
        (bin_dir / tool).write_text(FAKE_CLI.replace("{python}", sys.executable))
        (bin_dir / tool).chmod(0o755)
    for gnu_only in ("timeout", "gtimeout"):  # as on macOS: absent, so any use fails
        (bin_dir / gnu_only).write_text("#!/bin/sh\nexit 127\n")
        (bin_dir / gnu_only).chmod(0o755)
    (tmp_path / "fx.json").write_text(json.dumps(fixture))
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_FIXTURE": str(tmp_path / "fx.json"),
           "FAKE_LOG": str(tmp_path / "calls.log"), "SUBSCRIPTION": "s", "RESOURCE_GROUP": "g", "CLUSTER": "c",
           "KUBECONFIG": "/dev/null", "SYSBOX_EVAL_POOL": "sbxeval", **env_extra}
    result = subprocess.run(["/bin/bash", str(VERIFY)], env=env, capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "calls.log").read_text().splitlines() if (tmp_path / "calls.log").exists() else []
    return result, calls


def test_verify_accepts_the_seeded_bounded_shape_and_is_read_only(tmp_path):
    result, calls = run_verify(tmp_path, _fixture(), SANDBOX_POD="runtime-abc")
    assert result.returncode == 0, result.stderr
    assert "TriggeredScaleUp" in result.stdout and "uid=u-123" in result.stdout
    assert "involvedObject.uid=u-123" in " ".join(calls)
    for call in calls:
        words = call.split()
        if words[0] == "az":
            assert words[1:4] == ["aks", "nodepool", "show"], call
        else:
            assert {"get"} & set(words) and not {"apply", "patch", "label", "delete", "create", "annotate",
                                                  "taint", "cordon", "drain", "scale", "edit"} & set(words), call


@pytest.mark.parametrize("fixture, reason", [
    (_fixture(enableAutoScaling=False), "autoscaler is not enabled"),
    (_fixture(minCount=0), "minCount >= 1"),
    (_fixture(maxCount=1), "finite maxCount > minCount"),
    (_fixture(maxCount=None), "finite maxCount > minCount"),
    (_fixture(osSku="AzureLinux"), "osSku Ubuntu"),
    (_fixture(nodeTaints=[]), "lacks taint"),
    (_fixture(nodeLabels={"openhands.dev/sysbox-eval": "true", READY_LABEL: "verified"}), "gate would be open"),
    (_fixture(runtimeclass={"handler": "sysbox-runc", "scheduling": {"nodeSelector": {
        "openhands.dev/sysbox-eval": "true"}}}), "gate selector is not intact"),
    (_fixture(nodes=[_verified_node("n0", handler=False)]), "without a registered handler"),
    (_fixture(nodes=[_verified_node("n0", labelled=False)]), "no Ready verified node"),
    (_fixture(nodes=[_verified_node("n0", ready=False)]), "no Ready verified node"),
], ids=["autoscaler-off", "min-zero", "max-not-above-min", "max-unset", "not-ubuntu", "no-taint",
        "readiness-pool-label", "gate-removed", "stale-label", "unseeded", "seed-not-ready"])
def test_verify_fails_closed_outside_the_verified_shape(tmp_path, fixture, reason):
    result, _ = run_verify(tmp_path, fixture)
    assert result.returncode == 1 and reason in result.stderr, result.stderr
    assert "nothing was changed" in result.stderr


def test_verify_sets_no_arbitrary_max_cap(tmp_path):
    result, _ = run_verify(tmp_path, _fixture(minCount=2, maxCount=12))
    assert result.returncode == 0, result.stderr


def test_verify_bounds_az_without_gnu_timeout(tmp_path):
    verify = VERIFY.read_text()
    assert "timeout 60" not in verify and "gtimeout" not in verify
    assert 'bounded "$az_timeout" az aks nodepool show --subscription "$SUBSCRIPTION"' in verify
    fixture = _fixture()
    fixture["az_hang"] = True
    started = time.monotonic()
    result, calls = run_verify(tmp_path, fixture, AZ_TIMEOUT_SECONDS="2")
    assert result.returncode == 124 and "timed out after 2s: az" in result.stderr, result.stderr
    assert time.monotonic() - started < 30
    assert [c.split()[0] for c in calls] == ["az"]  # nothing ran after the timed-out call
    child = int((tmp_path / "calls.log.child").read_text())
    for _ in range(50):  # the whole process group was killed, not just the wrapper
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("az child process survived the timeout")


@pytest.mark.parametrize("value", ["0", "abc", "-1"])
def test_verify_refuses_an_invalid_az_timeout(tmp_path, value):
    result, calls = run_verify(tmp_path, _fixture(), AZ_TIMEOUT_SECONDS=value)
    assert result.returncode == 2 and calls == []


@pytest.mark.parametrize("pool", ["platform", "sandbox", "Bad-Name"])
def test_verify_refuses_baseline_or_invalid_pool_names(tmp_path, pool):
    result, calls = run_verify(tmp_path, _fixture(), SYSBOX_EVAL_POOL=pool)
    assert result.returncode == 2 and calls == []


def test_autoscaling_docs_stay_within_the_evidence():
    readme = (EVAL / "README.md").read_text()
    section = readme.split("## Autoscaling (existing pool, seeded, bounded)", 1)[1].split("\n## ", 1)[0]
    assert "NotTriggerScaleUp" in section and "TriggeredScaleUp" in section and "1→2" in section
    # The negative run also had a verified seed; it differed in CAS age and pending pod.
    assert "pool with one verified node; the pending pod was the Docker build smoke pod" in section
    assert "<= 5" not in section and "at most 5" not in section
    assert "scale-up from zero nodes" in section and "every cluster-autoscaler configuration" in section
    assert "--min-count 1 --max-count 2" in section and "--disable-cluster-autoscaler" in section
    # The creation path stays fixed-capacity; the bridge/prepull are not part of this path.
    pool = (EVAL / "create-sysbox-eval-pool.sh").read_text()
    assert "--enable-cluster-autoscaler" not in pool
    assert not any((EVAL / f).exists() for f in ("demand_bridge.py", "demand-bridge.yaml",
                                                  "agent-image-prepull.yaml.tmpl"))


# ---------------------------------------------------------------------------
# Reboot guard, part 1: the node-local runtime guard (sysbox-runc-guard.sh).
# ---------------------------------------------------------------------------
GUARD = EVAL / "sysbox-runc-guard.sh"
SH = shutil.which("dash") or "/bin/sh"  # Ubuntu's /bin/sh is dash


# The shipped guard trusts only uid 0 for the receipt and its directory.
GUARD_TRUSTED_UID_LINE = '    [ "$1" = 0 ] || return 1\n'


def make_guard(tmp_path, *, receipt="boot-now", receipt_mode=0o644, dir_mode=0o755, owner=0,
               symlink=False, trusted_uid=None, checked="fresh"):
    """A copy of the shipped guard with its paths pointed into tmp_path.

    Test-local owner adaptation: the copy trusts `trusted_uid` (default: the
    uid running the tests) instead of 0, so the positive and mode/symlink
    paths are exercised as root and as an unprivileged CI user alike. Only
    this one line changes, and only in the copy; the shipped file is checked
    to trust uid 0 alone (test_guard_is_posix_sh_and_never_reads_its_paths_from_the_environment).
    """
    run = tmp_path / "run"
    run.mkdir()
    os.chmod(run, dir_mode)
    (tmp_path / "boot_id").write_text("boot-now\n")
    real = tmp_path / "real-sysbox-runc"
    real.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "' + str(tmp_path) + '/real.args"\necho REAL_RAN\n')
    real.chmod(0o755)
    script = GUARD.read_text()
    for old, new in (("REAL=/usr/bin/sysbox-runc", f"REAL={real}"),
                     ("RECEIPT=/run/openhands-sysbox-aks/verified", f"RECEIPT={run}/verified"),
                     ("BOOT_ID=/proc/sys/kernel/random/boot_id", f"BOOT_ID={tmp_path}/boot_id")):
        assert script.count(old) == 1
        script = script.replace(old, new)
    trusted_uid = os.geteuid() if trusted_uid is None else trusted_uid
    assert script.count(GUARD_TRUSTED_UID_LINE) == 1
    script = script.replace(GUARD_TRUSTED_UID_LINE, f'    [ "$1" = {int(trusted_uid)} ] || return 1\n')
    guard = tmp_path / "guard"
    guard.write_text(script)
    guard.chmod(0o755)
    if receipt is not None:
        target = tmp_path / "elsewhere" if symlink else run / "verified"
        if checked == "fresh":
            checked_field = f" checked={int(time.time())}"
        elif isinstance(checked, int):
            checked_field = f" checked={int(time.time()) + checked}"  # offset from now
        else:
            checked_field = checked  # raw text, or "" for no field
        target.write_text(f"boot_id={receipt}{checked_field} sysbox=0.7.2 config_sha256=x\n")
        target.chmod(receipt_mode)
        if owner:
            os.chown(target, owner, owner)
        if symlink:
            (run / "verified").symlink_to(target)
    return guard


def run_guard(tmp_path, guard, *args):
    result = subprocess.run([SH, str(guard), *args], capture_output=True, text=True, timeout=20)
    ran = (tmp_path / "real.args").exists()
    forwarded = (tmp_path / "real.args").read_text().splitlines() if ran else None
    return result, ran, forwarded


SHIM_CREATE = ["--root", "/run/containerd/runc/k8s.io/abc", "--log", "LOGFILE", "--log-format", "json",
               "--systemd-cgroup", "create", "--bundle", "/run/containerd/io.containerd.runtime.v2.task/k8s.io/abc",
               "--pid-file", "/run/x/init.pid", "abc"]


@pytest.mark.parametrize("op", ["create", "run", "restore", "start"])
@pytest.mark.parametrize("state", ["missing", "previous-boot", "empty-boot"])
def test_guard_refuses_workload_starts_before_verification_without_running_sysbox(tmp_path, op, state):
    receipt = {"missing": None, "previous-boot": "boot-before", "empty-boot": ""}[state]
    guard = make_guard(tmp_path, receipt=receipt)
    log = tmp_path / "runc.log"
    args = [a.replace("LOGFILE", str(log)) for a in SHIM_CREATE]
    args[args.index("create")] = op
    result, ran, _ = run_guard(tmp_path, guard, *args)
    assert result.returncode == 1 and not ran, result
    assert f"refusing '{op}'" in result.stderr and "not verified for the current boot" in result.stderr
    entry = json.loads(log.read_text().splitlines()[-1])  # the shim reads errors back from --log
    assert entry["level"] == "error" and f"refusing '{op}'" in entry["msg"]


@pytest.mark.parametrize("args", [
    ["--version"], ["-v"], ["features"], ["--root", "/r", "state", "abc"], ["--root", "/r", "delete", "--force", "abc"],
    ["--root", "/r", "kill", "abc", "9"], ["--root", "/r", "--log", "/l", "--log-format", "json", "ps", "abc"],
    ["--root", "/r", "events", "--stats", "abc"], ["--root", "/r", "exec", "--process", "/p.json", "abc"],
    ["list"], ["--root", "/r", "pause", "abc"], ["--root", "/r", "resume", "abc"],
], ids=lambda a: "-".join(x for x in a if not x.startswith("/"))[:40])
def test_guard_passes_discovery_state_and_cleanup_through_while_unverified(tmp_path, args):
    guard = make_guard(tmp_path, receipt=None)
    result, ran, forwarded = run_guard(tmp_path, guard, *args)
    assert result.returncode == 0 and ran and forwarded == args, result.stderr


def test_guard_execs_sysbox_with_identical_arguments_once_verified_for_this_boot(tmp_path):
    guard = make_guard(tmp_path)
    args = [a.replace("LOGFILE", str(tmp_path / "l")) for a in SHIM_CREATE] + ["arg with space", ""]
    result, ran, forwarded = run_guard(tmp_path, guard, *args)
    assert result.returncode == 0 and "REAL_RAN" in result.stdout and forwarded == args


STALE_CHECKED = {
    "expired": -91, "long-expired": -86400, "future": 60, "missing": "", "empty": " checked=",
    "non-numeric": " checked=abc", "trailing-junk": " checked=1700000000x", "negative": " checked=-5",
    "leading-zero": " checked=01700000000", "zero": " checked=0", "too-long": " checked=1234567890123",
    "duplicate": "DUP", "arith-injection": " checked=now-1",
}


@pytest.mark.parametrize("state", list(STALE_CHECKED))
def test_guard_refuses_starts_when_same_boot_verification_is_not_fresh(tmp_path, state):
    checked = STALE_CHECKED[state]
    if checked == "DUP":  # a fresh value alongside an expired one is still not trusted
        now = int(time.time())
        checked = f" checked={now - 1000} checked={now}"
    guard = make_guard(tmp_path, checked=checked)
    result, ran, _ = run_guard(tmp_path, guard, *[a.replace("LOGFILE", "/dev/null") for a in SHIM_CREATE])
    assert result.returncode == 1 and not ran, result
    assert "refusing 'create'" in result.stderr


@pytest.mark.parametrize("offset", [-80, -1, 0, 3], ids=["80s-old", "1s-old", "now", "3s-ahead"])
def test_guard_accepts_fresh_same_boot_verification_within_the_registrar_bound(tmp_path, offset):
    guard = make_guard(tmp_path, checked=offset)
    result, ran, _ = run_guard(tmp_path, guard, *[a.replace("LOGFILE", "/dev/null") for a in SHIM_CREATE])
    assert result.returncode == 0 and ran, result.stderr


@pytest.mark.parametrize("args", [["features"], ["--root", "/r", "delete", "--force", "abc"],
                                  ["--root", "/r", "kill", "abc", "9"], ["--root", "/r", "state", "abc"]],
                         ids=["features", "delete", "kill", "state"])
def test_guard_still_passes_discovery_and_cleanup_through_when_verification_expired(tmp_path, args):
    guard = make_guard(tmp_path, checked=-3600)
    result, ran, forwarded = run_guard(tmp_path, guard, *args)
    assert result.returncode == 0 and ran and forwarded == args, result.stderr


def test_guard_freshness_bound_matches_the_registrar_and_writer():
    guard, gate = GUARD.read_text(), (EVAL / "node-gate.sh").read_text()
    installer = (EVAL / "install-sysbox-aks.sh").read_text()
    assert "MAX_AGE=90\n" in guard and "MAX_SKEW=5\n" in guard and "${MAX_AGE:-" not in guard
    assert 'VERIFIED_MAX_AGE_SECONDS="${VERIFIED_MAX_AGE_SECONDS:-90}"' in gate
    assert '"$checked" -le $((now + 5))' in gate
    # The writer refreshes well inside the bound (three chances per window).
    assert 'sleep "${VERIFY_INTERVAL_SECONDS:-30}"' in installer


@pytest.mark.parametrize("kwargs", [
    {"receipt_mode": 0o664}, {"receipt_mode": 0o646}, {"dir_mode": 0o775}, {"dir_mode": 0o1777},
    {"owner": 65534}, {"symlink": True},
], ids=["group-writable", "other-writable", "dir-group-writable", "dir-world-writable", "not-root-owned",
        "symlink"])
def test_guard_trusts_only_a_protected_root_owned_receipt(tmp_path, kwargs):
    if "owner" in kwargs and os.geteuid() != 0:
        pytest.skip("chown to another uid needs root, as on the host")
    guard = make_guard(tmp_path, **kwargs)
    result, ran, _ = run_guard(tmp_path, guard, *[a.replace("LOGFILE", "/dev/null") for a in SHIM_CREATE])
    assert result.returncode == 1 and not ran


def test_guard_refuses_a_receipt_owned_by_any_uid_but_the_trusted_one(tmp_path):
    # Runs as root and unprivileged: the files belong to the test's uid, and
    # the guard copy trusts a different one (0 when unprivileged, as shipped).
    other = 0 if os.geteuid() != 0 else 4242
    guard = make_guard(tmp_path, trusted_uid=other)
    result, ran, _ = run_guard(tmp_path, guard, *[a.replace("LOGFILE", "/dev/null") for a in SHIM_CREATE])
    assert result.returncode == 1 and not ran and "refusing 'create'" in result.stderr


@pytest.mark.parametrize("args", [
    ["--root", "/r", "checkpoint", "abc"], ["--root"], ["--unknown-flag", "value", "create", "abc"],
    ["--systemd-cgroup", "frobnicate"],
], ids=["unlisted-op", "flag-without-op-value", "unknown-flag-with-value", "unknown-op"])
def test_guard_fails_closed_on_operations_it_cannot_classify(tmp_path, args):
    guard = make_guard(tmp_path, receipt=None)
    result, ran, _ = run_guard(tmp_path, guard, *args)
    # "--root" alone has no operation and is passed through like --version.
    if args == ["--root"]:
        assert ran
    else:
        assert result.returncode == 1 and not ran


def test_guard_is_posix_sh_and_never_reads_its_paths_from_the_environment():
    text = GUARD.read_text()
    assert text.startswith("#!/bin/sh\n")
    assert subprocess.run([SH, "-n", str(GUARD)]).returncode == 0
    for const in ("REAL=/usr/bin/sysbox-runc\n", "RECEIPT=/run/openhands-sysbox-aks/verified\n",
                  "BOOT_ID=/proc/sys/kernel/random/boot_id\n"):
        assert const in text
    assert "${REAL:-" not in text and "${RECEIPT:-" not in text
    # Only uid 0 is trusted; the test-only owner adaptation never ships.
    assert text.count(GUARD_TRUSTED_UID_LINE) == 1 and text.count('[ "$1" = ') == 1
    # The refusal happens before the only exec of the real runtime on that path.
    assert text.index('refuse "${sub}"') > text.index("exec \"$REAL\" \"$@\"")
    assert text.count('exec "$REAL" "$@"') == 2


# ---------------------------------------------------------------------------
# Reboot guard, part 2: BinaryName migration in the managed block.
# ---------------------------------------------------------------------------
OLD_BLOCK_V3 = AKS_V3 + rc.render_block(True, rc.RUNTIME_BINARY)


@SPLIT_SHAPES
def test_managed_block_points_containerd_at_the_guard(original):
    opts = runtimes(rc.plan(original))["sysbox-runc"]["options"]
    assert opts["BinaryName"] == rc.GUARD_BINARY == "/usr/local/sbin/openhands-sysbox-runc-guard"


def test_earlier_unguarded_block_migrates_idempotently_and_removes_exactly(tmp_path):
    assert runtimes(OLD_BLOCK_V3)["sysbox-runc"]["options"]["BinaryName"] == "/usr/bin/sysbox-runc"
    migrated = rc.plan(OLD_BLOCK_V3)
    assert migrated == rc.plan(AKS_V3) and migrated.startswith(AKS_V3)
    assert rc.plan(migrated) == migrated
    assert rc.remove(OLD_BLOCK_V3) == AKS_V3 and rc.remove(migrated) == AKS_V3
    cfg = tmp_path / "config.toml"
    cfg.write_text(OLD_BLOCK_V3)
    state = tmp_path / "state"
    assert run_cli("plan", "--config", str(cfg), "--state-dir", str(state)).returncode == 10
    assert run_cli("apply", "--config", str(cfg), "--state-dir", str(state)).returncode == 10
    assert cfg.read_text() == migrated
    assert run_cli("apply", "--config", str(cfg), "--state-dir", str(state)).returncode == 0


@pytest.mark.parametrize("edit", [
    lambda t: t.replace(f'BinaryName = "{rc.GUARD_BINARY}"', 'BinaryName = "/tmp/other-runtime"'),
    lambda t: t.replace("  SystemdCgroup = true\n# END", '  SystemdCgroup = true\n  Root = "/x"\n# END'),
    lambda t: t.replace('pod_annotations = ["nestybox.sysbox-runtime"]', 'pod_annotations = ["*"]'),
], ids=["foreign-binary", "extra-option", "changed-annotations"])
def test_edited_managed_block_is_refused_not_replaced(tmp_path, edit):
    text = edit(rc.plan(AKS_V3))
    with pytest.raises(rc.Refused, match="managed block was edited or is unknown"):
        rc.plan(text)
    with pytest.raises(rc.Refused):
        rc.remove(text)
    cfg = tmp_path / "config.toml"
    cfg.write_text(text)
    assert run_cli("apply", "--config", str(cfg), "--state-dir", str(tmp_path / "s")).returncode == 3
    assert cfg.read_text() == text


def test_live_cri_with_the_unguarded_binary_is_not_registered():
    info = {"config": {"containerd": {"runtimes": {"sysbox-runc": {"options": {"BinaryName": rc.RUNTIME_BINARY}}}}},
            "runtimeHandlers": [{"name": "sysbox-runc", "features": {"userNamespaces": True}}]}
    assert rc.verify_cri(info)[0] is False


def test_registration_migrates_a_node_with_the_earlier_block(tmp_path):
    result, calls, failed, config, _ = run_register(tmp_path, config=OLD_BLOCK_V3, registers=True)
    assert result.returncode == 0 and "REACHED_END" in result.stdout, result.stderr
    assert failed is None and config == rc.plan(AKS_V3)
    assert "systemctl restart containerd" in calls  # the new BinaryName needs a reload


def test_failed_migration_rolls_back_to_the_base_preserving_runc(tmp_path):
    result, _, failed, config, _ = run_register(tmp_path, config=OLD_BLOCK_V3, registers=False)
    assert result.returncode == 1 and config == AKS_V3
    assert failed_fields(failed)["result"] == "recovered"
    assert runtimes(config)["runc"]["options"]["BinaryName"] == "/usr/bin/runc"


GUARD_SECTION = ("# --- runtime guard: must be in place", "# --- register the runtime")


def path_helpers(script):
    """secure_dir/secure_chain exactly as the installer defines them."""
    start = script.index("secure_dir() {")
    return script[start:script.index("# The runtime guard trusts `verified`", start)]


def run_guard_install(tmp_path, *, src=None, prepare=None):
    if os.geteuid() != 0:
        pytest.skip("installs root-owned files, as on the host")
    script = (EVAL / "install-sysbox-aks.sh").read_text()
    start = script.index(GUARD_SECTION[0])
    section = script[start:script.index(GUARD_SECTION[1], start)]
    sbin = tmp_path / "sbin"
    guard = sbin / "openhands-sysbox-runc-guard"
    if prepare:
        prepare(sbin, guard)
    harness = f"""set -euo pipefail
GUARD="{guard}"; GUARD_SRC="{src or GUARD}"; STAGE="{EVAL}"
log() {{ echo "==> $*"; }}
refuse() {{ echo "REFUSED: $*" >&2; exit 3; }}
TRUST_TOP="{tmp_path}"
{path_helpers(script)}
{section}
echo GUARD_OK
"""
    result = subprocess.run(["/bin/bash", "-c", harness], capture_output=True, text=True, timeout=30)
    return result, guard


def test_installer_places_the_guard_root_owned_and_byte_identical(tmp_path):
    result, guard = run_guard_install(tmp_path)
    assert result.returncode == 0 and "GUARD_OK" in result.stdout and "installing runtime guard" in result.stdout
    st = guard.stat()
    assert (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (0, 0, 0o755)
    assert guard.read_bytes() == GUARD.read_bytes()
    # Idempotent: an intact guard is not rewritten.
    result2, _ = run_guard_install(tmp_path)
    assert result2.returncode == 0 and "installing runtime guard" not in result2.stdout


@pytest.mark.parametrize("tamper", ["content", "mode", "owner"])
def test_installer_replaces_a_tampered_guard(tmp_path, tamper):
    def prepare(sbin, guard):
        sbin.mkdir(mode=0o755)
        guard.write_bytes(GUARD.read_bytes() + (b"# changed\n" if tamper == "content" else b""))
        guard.chmod(0o777 if tamper == "mode" else 0o755)
        if tamper == "owner":
            os.chown(guard, 65534, 65534)
    result, guard = run_guard_install(tmp_path, prepare=prepare)
    assert result.returncode == 0 and "installing runtime guard" in result.stdout
    st = guard.stat()
    assert (st.st_uid, stat.S_IMODE(st.st_mode)) == (0, 0o755) and guard.read_bytes() == GUARD.read_bytes()


def test_installer_refuses_a_guard_directory_others_can_write(tmp_path):
    def prepare(sbin, guard):
        sbin.mkdir()
        sbin.chmod(0o777)
    result, guard = run_guard_install(tmp_path, prepare=prepare)
    assert result.returncode == 3 and "runtime guard not written" in result.stderr
    assert list(guard.parent.iterdir()) == [] and stat.S_IMODE(guard.parent.stat().st_mode) == 0o777


def test_installer_refuses_without_a_staged_guard(tmp_path):
    result, _ = run_guard_install(tmp_path, src=tmp_path / "missing.sh")
    assert result.returncode == 3 and "staged runtime guard missing" in result.stderr


def test_guard_is_staged_installed_before_apply_and_part_of_health():
    script = (EVAL / "install-sysbox-aks.sh").read_text()
    assert script.index(GUARD_SECTION[0]) < script.index('"${RECONCILE[@]}" apply')
    assert "&& guard_intact && registered" in script  # drift in the guard closes the gate
    assert script.index("rm -f \"$VERIFIED\"") < script.index(". /etc/os-release")  # every run starts unverified
    assert "umask 022" in script
    # RUN_DIR is checked, never re-owned or re-permissioned to pass a check.
    assert 'chown root:root "$RUN_DIR"' not in script and 'chmod go-w "$RUN_DIR"' not in script
    assert script.index('secure_chain "$RUN_DIR"') < script.index('rm -f "$VERIFIED"')
    stage = manifests()["DaemonSet"]["spec"]["template"]["spec"]["initContainers"][1]["args"][0]
    assert "sysbox-runc-guard.sh" in stage
    assert "--from-file=aks-install/sysbox-eval/sysbox-runc-guard.sh" in (EVAL / "README.md").read_text()


# ---------------------------------------------------------------------------
# CEL: evaluate the admission policies offline (cel-python).
# ---------------------------------------------------------------------------
def vap_failures(policy, *, obj=None, old=None, params=None, operation="CREATE", sub_resource=None):
    if os.environ.get("AKS_SYSBOX_EVAL_REQUIRE_CEL") == "1":  # CI: a missing evaluator is a failure, not a skip
        import celpy
    else:
        celpy = pytest.importorskip("celpy", reason="cel-python evaluates the admission policies offline")
    env = celpy.Environment()
    # A top-level request may omit subResource completely (observed on AKS for
    # Pod CREATE), so the key is left out unless a test passes one.
    request = {"operation": operation}
    if sub_resource is not None:
        request["subResource"] = sub_resource
    act = {"object": celpy.json_to_cel(obj), "oldObject": celpy.json_to_cel(old),
           "params": celpy.json_to_cel(params), "request": celpy.json_to_cel(request)}
    variables = {}
    for v in policy["spec"].get("variables", []):
        act["variables"] = celpy.celtypes.MapType(variables)
        variables[celpy.celtypes.StringType(v["name"])] = env.program(env.compile(v["expression"])).evaluate(act)
    act["variables"] = celpy.celtypes.MapType(variables)
    failures = []
    for val in policy["spec"]["validations"]:
        out = env.program(env.compile(val["expression"])).evaluate(act)
        if not isinstance(out, celpy.celtypes.BoolType):
            raise AssertionError(f"evaluation error in {val['expression']!r}: {out!r}")
        if not out:
            if "messageExpression" in val:  # evaluated as the API server does; an error is a test failure
                msg = env.program(env.compile(val["messageExpression"])).evaluate(act)
                if not isinstance(msg, str):  # StringType is a str subclass; an error is not
                    raise AssertionError(f"evaluation error in {val['messageExpression']!r}: {msg!r}")
                failures.append(str(msg))
            else:
                failures.append(val["message"])
    return failures


def docs_of(name):
    return {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all((EVAL / name).read_text())}


def bind_allowed(target, eval_nodes):
    """paramRef.selector: the policy runs once per eval Node; any denial denies."""
    policy = docs_of("installer.yaml")[("ValidatingAdmissionPolicy", "openhands-sysbox-eval-bind-gate")]
    binding = {"apiVersion": "v1", "kind": "Binding", "metadata": {"name": "runtime-x", "namespace": "openhands-runtimes"},
               "target": {"apiVersion": "v1", "kind": "Node", "name": target}}
    return not [f for n in eval_nodes for f in vap_failures(policy, obj=binding, params=n, sub_resource="binding")]


def direct_pod(node_name=None, runtime_class="sysbox-runc", node_selector=None, namespace="openhands-runtimes"):
    spec = {"containers": [{"name": "c", "image": "x"}]}
    if runtime_class is not None:
        spec["runtimeClassName"] = runtime_class
    if node_name is not None:
        spec["nodeName"] = node_name
    if node_selector:
        spec["nodeSelector"] = node_selector
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "runtime-y", "namespace": namespace},
            "spec": spec}


def create_failures(pod, eval_nodes, sub_resource=None):
    policy = docs_of("installer.yaml")[("ValidatingAdmissionPolicy", "openhands-sysbox-eval-bind-gate")]
    return [f for n in eval_nodes for f in vap_failures(policy, obj=pod, params=n, sub_resource=sub_resource)]


# Top-level Pod CREATE as seen on AKS (no subResource key at all) and with an
# explicit empty one; both must evaluate cleanly (no CEL error).
POD_SUBRESOURCE = pytest.mark.parametrize("sub_resource", [None, ""], ids=["subresource-omitted", "subresource-empty"])


@POD_SUBRESOURCE
def test_bind_gate_direct_pod_create_denies_explicitly_whether_or_not_subresource_is_present(sub_resource):
    stale = eval_node("eval-b", boot="boot-after-reboot", labeled=True, receipt=BOOT)
    cordoned = eval_node("eval-e", labeled=True, receipt=BOOT, cordoned=True)
    fresh = eval_node("eval-a", labeled=True, receipt=BOOT)
    for held in ("eval-b", "eval-e"):
        failures = create_failures(direct_pod(held), [fresh, stale, cordoned], sub_resource)
        assert failures and all(f.startswith("direct node assignment held: Sysbox eval node " + held) for f in failures)
    assert not create_failures(direct_pod("eval-a"), [fresh, stale, cordoned], sub_resource)


@POD_SUBRESOURCE
@pytest.mark.parametrize("pod", [
    direct_pod("eval-e", runtime_class=None),
    direct_pod("eval-e", runtime_class="runc"),
    direct_pod(None),
    direct_pod(None, node_selector={"kubernetes.io/hostname": "eval-e"}),
    direct_pod("aks-platform-0"),
], ids=["no-runtime-class-with-node", "runc-with-node", "scheduler-placed", "hostname-selector", "other-pool-node"])
def test_bind_gate_direct_pod_create_allows_runc_and_scheduler_placed_pods_without_subresource(pod, sub_resource):
    cordoned = eval_node("eval-e", labeled=True, receipt=BOOT, cordoned=True)
    assert not create_failures(pod, [cordoned], sub_resource)


def test_bind_gate_reads_subresource_only_behind_has():
    policy = docs_of("installer.yaml")[("ValidatingAdmissionPolicy", "openhands-sysbox-eval-bind-gate")]["spec"]
    text = json.dumps(policy)
    assert text.count("request.subResource") == 2  # the has() test and the guarded comparison
    assert "has(request.subResource) && request.subResource == 'binding'" in text


def test_bind_gate_holds_direct_node_assignment_of_sysbox_pods_to_unverified_eval_nodes():
    fresh = eval_node("eval-a", labeled=True, receipt=BOOT)
    stale = eval_node("eval-b", boot="boot-after-reboot", labeled=True, receipt=BOOT)
    unlabeled = eval_node("eval-c")
    cordoned = eval_node("eval-e", labeled=True, receipt=BOOT, cordoned=True)
    pool = [fresh, stale, unlabeled, cordoned]
    assert not create_failures(direct_pod("eval-a"), pool)
    for held in ("eval-b", "eval-c", "eval-e"):
        failures = create_failures(direct_pod(held), pool)
        assert failures, held
        assert all("direct node assignment held" in f for f in failures)
    # With no eval node there is no param at all: allowed (parameterNotFoundAction).
    assert not create_failures(direct_pod("eval-b"), [])


@pytest.mark.parametrize("pod", [
    direct_pod("eval-b", runtime_class=None),
    direct_pod("eval-b", runtime_class="runc"),
    direct_pod("eval-b", runtime_class="kata"),
    direct_pod("aks-platform-0"),
    direct_pod(None, node_selector={"kubernetes.io/hostname": "eval-b"}),
    direct_pod(None),
], ids=["no-runtime-class", "runc", "other-runtime-class", "other-pool-node", "hostname-selector", "unassigned"])
def test_bind_gate_direct_assignment_leaves_other_runtimes_nodes_and_scheduled_pods_alone(pod):
    stale = eval_node("eval-b", boot="boot-after-reboot", labeled=True, receipt=BOOT)
    assert not create_failures(pod, [stale])


def test_bind_gate_hostname_selector_pod_is_still_held_at_bind_time():
    # The conventional path: admitted at create, then the scheduler's bind is checked.
    stale = eval_node("eval-b", boot="boot-after-reboot", labeled=True, receipt=BOOT)
    assert not create_failures(direct_pod(None, node_selector={"kubernetes.io/hostname": "eval-b"}), [stale])
    assert not bind_allowed("eval-b", [stale])


def test_bind_gate_holds_binds_to_stale_or_unverified_eval_nodes():
    fresh = eval_node("eval-a", labeled=True, receipt=BOOT)
    stale = eval_node("eval-b", boot="boot-after-reboot", labeled=True, receipt=BOOT)
    unlabeled = eval_node("eval-c")
    no_receipt = eval_node("eval-d", labeled=True)
    cordoned = eval_node("eval-e", labeled=True, receipt=BOOT, cordoned=True)
    pool = [fresh, stale, unlabeled, no_receipt, cordoned]
    assert bind_allowed("eval-a", pool)
    for held in ("eval-b", "eval-c", "eval-d", "eval-e"):
        assert not bind_allowed(held, pool), held
    # Another pool's node is never judged by an eval node (each param passes).
    assert bind_allowed("aks-platform-0", pool)
    # A stale eval node does not block binds to a fresh one.
    assert bind_allowed("eval-a", [stale, fresh])
    # Pool at zero: no params; parameterNotFoundAction Allow.
    assert bind_allowed("aks-platform-0", [])


def test_bind_gate_scope_is_the_sandbox_namespace_and_the_binding_subresource():
    docs = docs_of("installer.yaml")
    policy = docs[("ValidatingAdmissionPolicy", "openhands-sysbox-eval-bind-gate")]["spec"]
    binding = docs[("ValidatingAdmissionPolicyBinding", "openhands-sysbox-eval-bind-gate")]["spec"]
    assert policy["paramKind"] == {"apiVersion": "v1", "kind": "Node"} and policy["failurePolicy"] == "Fail"
    assert policy["matchConstraints"]["resourceRules"] == [
        {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods", "pods/binding"]}]
    assert policy["matchConstraints"]["namespaceSelector"] == {"matchExpressions": [
        {"key": "kubernetes.io/metadata.name", "operator": "In", "values": ["openhands-runtimes"]}]}
    assert binding["paramRef"] == {"selector": {"matchLabels": {"openhands.dev/sysbox-eval": "true"}},
                                   "parameterNotFoundAction": "Allow"}
    assert binding["validationActions"] == ["Deny"]
    # It grants nothing: no identity gains any permission from it.
    assert not [d for d in docs.values() if d["kind"] in ("Role", "ClusterRole")
                and "binding" in json.dumps(d.get("rules", []))]


# ---------------------------------------------------------------------------
# Zero-node bootstrap (node-gate.sh bootstrap, bootstrap-capacity.yaml).
# ---------------------------------------------------------------------------
FAKE_KUBECTL_BOOTSTRAP = r'''#!{python}
import json, os, sys, time
d = os.environ["FAKE_DIR"]
raw = sys.argv[1:]
if not any(a.startswith("--kubeconfig=") for a in raw):
    sys.exit("no explicit kubeconfig")
args = [a for a in raw if not a.startswith(("--kubeconfig=", "--request-timeout="))]
ns = None
if "-n" in args:
    i = args.index("-n"); ns = args[i + 1]; del args[i:i + 2]
def load(n): return json.load(open(os.path.join(d, n)))
def save(n, v): json.dump(v, open(os.path.join(d, n), "w"))
stdin = sys.stdin.read() if "-f" in args else ""
open(os.path.join(d, "calls.log"), "a").write(f"{ns} " + " ".join(args) + "\n")
fail = os.environ.get("FAKE_FAIL", "")
if args[:2] == ["get", "pods"] and ns == "openhands-runtimes":
    if fail == "demand": print("pods is forbidden", file=sys.stderr); sys.exit(1)
    items = load("sandbox.json")
    n = int(open(os.path.join(d, "demand-lists")).read()) if os.path.exists(os.path.join(d, "demand-lists")) else 0
    open(os.path.join(d, "demand-lists"), "w").write(str(n + 1))
    late = os.environ.get("FAKE_NEW_POD_AFTER")  # a new sandbox pod (new UID) appears after this many lists
    if late and n >= int(late):
        items = items + [json.loads(os.environ["FAKE_NEW_POD"])]
    print(json.dumps({"items": items})); sys.exit(0)
if args[:2] == ["get", "daemonset"]:
    if fail == "ds": print('daemonsets.apps "sysbox-aks-eval" not found', file=sys.stderr); sys.exit(1)
    print(json.dumps(load("ds.json"))); sys.exit(0)
if args[:2] == ["get", "pods"] and ns == "openhands-sysbox-capacity":
    if fail == "list": print("garbage{"); sys.exit(0)
    if fail == "vanish" and "-l" in args:  # each reservation is gone by the next pass (TTL, eviction)
        save("res.json", {})
    items = list(load("res.json").values())
    if "-l" in args:  # label selector key=value, as the API applies it
        key, value = args[args.index("-l") + 1].split("=", 1)
        items = [p for p in items if p["metadata"].get("labels", {}).get(key) == value]
    if "--field-selector" in args:
        field, value = args[args.index("--field-selector") + 1].split("=", 1)
        assert field == "metadata.name"
        items = [p for p in items if p["metadata"]["name"] == value]
    print(json.dumps({"items": items})); sys.exit(0)
if args[0] == "create":
    pod = json.loads(stdin)
    dry = "--dry-run=server" in args
    adm = os.environ.get("FAKE_ADMISSION", "accept")
    if adm == "reject" or (adm == "reject-create" and not dry):
        print('The pods "sysbox-capacity-bootstrap" is invalid: : ValidatingAdmissionPolicy '
              "'openhands-sysbox-capacity-reservation' with binding 'openhands-sysbox-capacity-reservation' "
              "denied request: the reservation must select exactly the eval label and its agent pool", file=sys.stderr)
        sys.exit(1)
    name = pod["metadata"]["name"]
    res = load("res.json")
    if name in res:  # a server dry run of an existing name fails exactly like a real create
        print(f'Error from server (AlreadyExists): pods "{name}" already exists', file=sys.stderr); sys.exit(1)
    if dry:
        save("dry.json", pod); print(f"pod/{name}"); sys.exit(0)
    if fail in ("race", "race-foreign"):
        res[name] = json.loads(os.environ["FAKE_RACE_POD"]); save("res.json", res)
        print(f'Error from server (AlreadyExists): pods "{name}" already exists', file=sys.stderr); sys.exit(1)
        print(f'Error from server (AlreadyExists): pods "{name}" already exists', file=sys.stderr); sys.exit(1)
    save("created.json", pod)
    pod = json.loads(json.dumps(pod))
    # Stored as the API server admits it (the tolerations observed live).
    pod["spec"]["tolerations"] = pod["spec"]["tolerations"] + json.loads(os.environ["FAKE_AUTO_TOLERATIONS"])
    pod["metadata"]["creationTimestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    pod["metadata"]["uid"] = "%08x-0000-4000-8000-%012x" % (len(open(os.path.join(d, "calls.log")).read()), int(time.time()))
    pod["status"] = {"phase": "Pending"}
    res[name] = pod; save("res.json", res)
    print(f"pod/{name}"); sys.exit(0)
if args[:2] == ["delete", "--raw"]:
    if fail == "delete": print("pods is forbidden", file=sys.stderr); sys.exit(1)
    parts = args[2].split("/")  # /api/v1/namespaces/<ns>/pods/<name>
    assert parts[:4] == ["", "api", "v1", "namespaces"] and parts[5] == "pods" and len(parts) == 7, args[2]
    assert args[3:] == ["-f", "-"], args
    want = json.loads(stdin)["preconditions"]["uid"]
    res = load("res.json")
    pod = res.get(parts[6])
    if fail == "delete-swaps" and pod is not None:  # replaced by another object after our read
        pod["metadata"]["uid"] = "99999999-0000-4000-8000-000000000000"; save("res.json", res)
    if pod is None:
        print(f'Error from server (NotFound): pods "{parts[6]}" not found', file=sys.stderr); sys.exit(1)
    if pod["metadata"].get("uid") != want:
        print(f'Error from server (Conflict): Operation cannot be fulfilled on pods "{parts[6]}": '
              f'Precondition failed: UID in precondition: {want}, UID in object meta: {pod["metadata"].get("uid")}',
              file=sys.stderr); sys.exit(1)
    res.pop(parts[6]); save("res.json", res); print(json.dumps(pod)); sys.exit(0)
print("unexpected: " + " ".join(args), file=sys.stderr); sys.exit(2)
'''


def iso_ago(seconds):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(time.time() - seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sandbox_pod(name="runtime-a", *, runtime="sysbox-runc", node=None, reason="Unschedulable", deleting=False,
                age=60, uid=None):
    meta = {"name": name, "uid": uid or f"5a5a5a5a-0000-4000-8000-{abs(hash(name)) % 10**12:012d}"}
    if age is not None:
        meta["creationTimestamp"] = iso_ago(age)
    pod = {"metadata": meta, "spec": {"runtimeClassName": runtime} if runtime else {},
           "status": {"phase": "Pending",
                      "conditions": [{"type": "PodScheduled", "status": "False", "reason": reason}]}}
    if node:
        pod["spec"]["nodeName"] = node
    if deleting:
        pod["metadata"]["deletionTimestamp"] = "2026-12-04T00:00:00Z"
    return pod


# The tolerations Kubernetes adds to the reservation, as an admin server dry
# run of the exact object on the evaluation cluster showed: DefaultTolerationSeconds
# (not-ready/unreachable NoExecute 300s) and, for a non-BestEffort pod,
# memory-pressure Exists NoSchedule.
AUTO_TOLERATIONS = [
    {"key": "node.kubernetes.io/not-ready", "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 300},
    {"key": "node.kubernetes.io/unreachable", "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 300},
    {"key": "node.kubernetes.io/memory-pressure", "operator": "Exists", "effect": "NoSchedule"},
]
DEDICATED_TOLERATION = {"key": DEDICATED_TAINT, "operator": "Equal", "value": "true", "effect": "NoSchedule"}


def managed_spec(pool="sbxeval", image="mcr.microsoft.com/oss/kubernetes/pause:3.6"):
    return {"nodeSelector": {"openhands.dev/sysbox-eval": "true", "kubernetes.azure.com/agentpool": pool},
            "tolerations": [DEDICATED_TOLERATION, *AUTO_TOLERATIONS], "automountServiceAccountToken": False,
            "containers": [{"name": "pause", "image": image}], "nodeName": "aks-sbxeval-0"}


RESERVATION_LABELS = {"openhands.dev/sysbox-capacity-reservation": "true",
                      "app.kubernetes.io/name": "sysbox-capacity-reservation"}


def reservation(name="sysbox-capacity-bootstrap", *, age=30, phase="Pending", deleting=False, spec=None,
                labelled=True, labels=None, uid="11111111-2222-4333-8444-555555555555"):
    created = iso_ago(age)
    if labels is None:
        labels = dict(RESERVATION_LABELS) if labelled else {"app": "x"}
    pod = {"metadata": {"name": name, "creationTimestamp": created, "uid": uid, "labels": labels},
           "spec": managed_spec() if spec is None else spec, "status": {"phase": phase}}
    if deleting:
        pod["metadata"]["deletionTimestamp"] = created
    return pod


def daemonset(desired=0, ready=0):
    return {"status": {"desiredNumberScheduled": desired, "numberReady": ready}}


def run_bootstrap(tmp_path, *, sandbox=(), ds=None, res=(), iterations=1, **env_extra):
    if not shutil.which("jq"):
        pytest.skip("jq is required to run node-gate.sh")
    env = fake_api(tmp_path, [])
    (tmp_path / "bin" / "kubectl").write_text(FAKE_KUBECTL_BOOTSTRAP.replace("{python}", sys.executable))
    (tmp_path / "sandbox.json").write_text(json.dumps(list(sandbox)))
    (tmp_path / "ds.json").write_text(json.dumps(ds if ds is not None else daemonset()))
    if not (tmp_path / "res.json").exists():
        (tmp_path / "res.json").write_text(json.dumps({r["metadata"]["name"]: r for r in res}))
    (tmp_path / "calls.log").unlink(missing_ok=True)
    ready = tmp_path / "bootstrap-pass"
    ready.unlink(missing_ok=True)
    dep = docs_of("bootstrap-capacity.yaml")[("Deployment", "sysbox-capacity-bootstrap")]
    for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]:
        if "value" in e:
            env[e["name"]] = e["value"]
    env.update({"EXPECTED_POOL": "sbxeval", "GATE_READY_FILE": str(ready), "GATE_MAX_ITERATIONS": str(iterations),
                "BOOTSTRAP_INTERVAL_SECONDS": "0", "FAKE_AUTO_TOLERATIONS": json.dumps(AUTO_TOLERATIONS),
                "FAKE_RACE_POD": json.dumps(reservation()), **env_extra})
    result = subprocess.run(["/bin/bash", str(EVAL / "node-gate.sh"), "bootstrap"], env=env,
                            capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "calls.log").read_text().splitlines() if (tmp_path / "calls.log").exists() else []
    return result, calls, json.loads((tmp_path / "res.json").read_text()), ready.exists()


def assert_sandbox_pods_only_read(calls):
    for call in calls:
        if call.startswith("openhands-runtimes "):
            assert call.split()[1:3] == ["get", "pods"], call
        assert "node" not in call.split()[1:3] and "label" not in call and "patch" not in call, call


def test_bootstrap_seeds_an_empty_pool_with_one_positive_control_reservation(tmp_path):
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod("a"), sandbox_pod("b")])
    assert result.returncode == 0 and healthy, result.stderr
    assert list(res) == ["sysbox-capacity-bootstrap"]
    pod = json.loads((tmp_path / "created.json").read_text())
    spec = pod["spec"]
    assert pod["metadata"]["namespace"] == "openhands-sysbox-capacity"
    assert spec["nodeSelector"] == {"openhands.dev/sysbox-eval": "true", "kubernetes.azure.com/agentpool": "sbxeval"}
    assert READY_LABEL not in json.dumps(pod)  # the dynamic label is never selected, seeded or faked
    assert spec["tolerations"] == [{"key": DEDICATED_TAINT, "operator": "Equal", "value": "true",
                                    "effect": "NoSchedule"}]
    assert "runtimeClassName" not in spec and "nodeName" not in spec and spec["automountServiceAccountToken"] is False
    # The exact pod passed a server dry run before the first real create.
    assert json.loads((tmp_path / "dry.json").read_text()) == {k: v for k, v in pod.items() if k != "status"} | {
        "metadata": {k: v for k, v in pod["metadata"].items() if k != "creationTimestamp"}}
    creates = [c for c in calls if " create " in f" {c} "]
    assert len(creates) == 2 and "--dry-run=server" in creates[0] and "--dry-run=server" not in creates[1]
    assert_sandbox_pods_only_read(calls)


def test_bootstrap_is_idempotent_across_restarts_and_concurrent_replicas(tmp_path):
    run_bootstrap(tmp_path, sandbox=[sandbox_pod()])
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], iterations=3)
    assert result.returncode == 0 and healthy and list(res) == ["sysbox-capacity-bootstrap"]
    assert not [c for c in calls if " create " in f" {c} " and "--dry-run" not in c]
    # Another replica created it between our list and our create: AlreadyExists is success.
    (tmp_path / "res.json").write_text("{}")
    result, _, _, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], FAKE_FAIL="race")
    assert result.returncode == 0 and healthy and "already exists (concurrent replica or restart)" in result.stdout


@pytest.mark.parametrize("pods", [
    [], [sandbox_pod(runtime=None)], [sandbox_pod(node="aks-sbxeval-0")], [sandbox_pod(reason="SchedulerError")],
    [sandbox_pod(deleting=True)],
], ids=["none", "runc-sandbox", "already-bound", "not-unschedulable", "being-deleted"])
def test_bootstrap_creates_nothing_without_pending_sysbox_demand(tmp_path, pods):
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=pods)
    assert result.returncode == 0 and healthy and res == {}


@pytest.mark.parametrize("ds", [daemonset(desired=1), daemonset(desired=2, ready=1)],
                         ids=["unverified-or-rebooting-node", "seeded"])
def test_bootstrap_never_adds_demand_once_any_eval_node_exists(tmp_path, ds):
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], ds=ds)
    assert result.returncode == 0 and healthy and res == {}


def test_bootstrap_keeps_the_reservation_while_the_new_node_verifies(tmp_path):
    result, _, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], ds=daemonset(desired=1),
                                            res=[reservation(age=120)])
    assert result.returncode == 0 and healthy and list(res) == ["sysbox-capacity-bootstrap"]


@pytest.mark.parametrize("kwargs, why", [
    ({"sandbox": [sandbox_pod()], "ds": daemonset(desired=1, ready=1)}, "a verified eval node exists"),
    ({"sandbox": []}, "no pending Sysbox demand"),
    ({"sandbox": [sandbox_pod()], "res": [reservation(age=901)]}, "older than 900s"),
    ({"sandbox": [sandbox_pod()], "res": [reservation(phase="Failed")]}, "phase Failed"),
], ids=["verified", "no-demand", "ttl", "failed"])
def test_bootstrap_cleans_up_its_reservation(tmp_path, kwargs, why):
    kwargs.setdefault("res", [reservation()])
    result, calls, res, healthy = run_bootstrap(tmp_path, **kwargs)
    assert result.returncode == 0 and healthy and why in result.stdout, result.stdout
    assert res == {}  # deleted, and not replaced in the same pass


def test_bootstrap_retries_after_an_abandoned_reservation_expires(tmp_path):
    run_bootstrap(tmp_path, sandbox=[sandbox_pod()], res=[reservation(age=901)])
    result, _, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()])
    assert healthy and list(res) == ["sysbox-capacity-bootstrap"]


def test_bootstrap_removes_reservations_it_does_not_recognise(tmp_path):
    result, _, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()],
                                            res=[reservation("sysbox-capacity-old"), reservation(deleting=True)])
    assert "deleted reservation openhands-sysbox-capacity/sysbox-capacity-old" in result.stdout
    assert list(res) == ["sysbox-capacity-bootstrap"]  # the terminating one is left to finish
    assert "created reservation" not in result.stdout  # nothing new while one is still terminating


@pytest.mark.parametrize("fail", ["demand", "ds", "list"])
def test_bootstrap_acts_on_nothing_when_it_cannot_read_state(tmp_path, fail):
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], FAKE_FAIL=fail,
                                                res=[reservation(age=5000)])
    # An unreadable reservation list already stops the start-up check (exit 1).
    assert result.returncode == (1 if fail == "list" else 0) and not healthy
    assert list(res) == ["sysbox-capacity-bootstrap"]  # not deleted either
    assert not [c for c in calls if (" create " in f" {c} " and "--dry-run" not in c) or " delete " in f" {c} "]


def test_bootstrap_reports_a_failed_delete_as_unhealthy(tmp_path):
    result, _, res, healthy = run_bootstrap(tmp_path, sandbox=[], res=[reservation()], FAKE_FAIL="delete")
    assert not healthy and "cannot delete reservation" in result.stderr


def test_bootstrap_admission_rejection_is_reported_in_full_and_creates_nothing(tmp_path):
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], FAKE_ADMISSION="reject")
    assert result.returncode == 1 and not healthy and res == {}
    assert "rejected the reservation in a server dry run" in result.stderr
    assert "denied request: the reservation must select exactly the eval label" in result.stderr
    # A create that passes the dry run but is then rejected: the body is logged, health not refreshed.
    result, _, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], FAKE_ADMISSION="reject-create")
    assert result.returncode == 0 and not healthy and res == {}
    assert "reservation create FAILED; response: The pods" in result.stderr


@pytest.mark.parametrize("env, msg", [
    ({"EXPECTED_POOL": "platform"}, "baseline pool"), ({"EXPECTED_POOL": "Bad"}, "invalid pool name"),
    ({"CAPACITY_NAMESPACE": "openhands-runtimes"}, "own namespace"), ({"BOOTSTRAP_TTL_SECONDS": "5"}, "10-99999"),
])
def test_bootstrap_refuses_unsafe_configuration(tmp_path, env, msg):
    result, calls, res, _ = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], **env)
    assert result.returncode == 1 and msg in result.stderr and calls == []


def admitted(pod):
    """What the API server would hand the policy: the pod after the standard mutations."""
    out = json.loads(json.dumps(pod))
    out["spec"]["tolerations"] = out["spec"]["tolerations"] + json.loads(json.dumps(AUTO_TOLERATIONS))
    out["spec"].update({"priority": 0, "schedulerName": "default-scheduler", "dnsPolicy": "ClusterFirst",
                        "restartPolicy": "Always", "serviceAccountName": "default", "preemptionPolicy": "PreemptLowerPriority"})
    out["metadata"]["annotations"]["kubernetes.azure.com/injected"] = "x"
    return out


def reservation_policy():
    return docs_of("bootstrap-capacity.yaml")[("ValidatingAdmissionPolicy", "openhands-sysbox-capacity-reservation")]


def test_reservation_policy_admits_the_mutated_reservation(tmp_path):
    run_bootstrap(tmp_path, sandbox=[sandbox_pod()])
    pod = json.loads((tmp_path / "created.json").read_text())
    assert vap_failures(reservation_policy(), obj=admitted(pod)) == []
    assert vap_failures(reservation_policy(), old=pod, operation="DELETE") == []


@pytest.mark.parametrize("mutate, message", [
    (lambda p: p["spec"].update(runtimeClassName="sysbox-runc"), "default runc runtime"),
    (lambda p: p["spec"].update(nodeName="aks-sbxeval-0"), "bypass the scheduler"),
    (lambda p: p["spec"]["nodeSelector"].update({READY_LABEL: "verified"}), "select exactly the eval label"),
    (lambda p: p["spec"]["nodeSelector"].pop("kubernetes.azure.com/agentpool"), "select exactly the eval label"),
    (lambda p: p["spec"].update(affinity={"nodeAffinity": {}}), "select exactly the eval label"),
    (lambda p: p["spec"]["tolerations"].append({"operator": "Exists"}), "tolerate only the dedicated eval taint"),
    (lambda p: p["spec"]["tolerations"].append({"key": "kubernetes.azure.com/scalesetpriority", "operator": "Exists",
                                                "effect": "NoSchedule"}), "tolerate only the dedicated eval taint"),
    (lambda p: p["spec"]["containers"][0].update(image="docker.io/library/busybox"), "exactly one pause container"),
    (lambda p: p["spec"]["containers"].append(dict(p["spec"]["containers"][0], name="x")), "exactly one pause container"),
    (lambda p: p["spec"].update(initContainers=[{"name": "i", "image": "x"}]), "exactly one pause container"),
    (lambda p: p["metadata"].update(name="sysbox-capacity-2"), "named sysbox-capacity-bootstrap"),
    (lambda p: p["metadata"]["labels"].pop("openhands.dev/sysbox-capacity-reservation"), "labelled as its reservation"),
], ids=["sysbox-runtime", "node-name", "readiness-label", "no-pool", "affinity", "blanket-toleration",
        "other-taint", "other-image", "sidecar", "init-container", "second-name", "unlabelled"])
def test_reservation_policy_denies_every_other_shape_with_a_named_rule(tmp_path, mutate, message):
    run_bootstrap(tmp_path, sandbox=[sandbox_pod()])
    pod = admitted(json.loads((tmp_path / "created.json").read_text()))
    mutate(pod)
    failures = vap_failures(reservation_policy(), obj=pod)
    assert len(failures) == 1 and message in failures[0], failures


def test_reservation_policy_never_lets_the_bootstrap_delete_other_pods():
    other = {"metadata": {"name": "something", "labels": {"app": "x"}}, "spec": {}}
    assert vap_failures(reservation_policy(), old=other, operation="DELETE")


def test_bootstrap_manifest_is_least_privilege_and_opt_in():
    docs = docs_of("bootstrap-capacity.yaml")
    roles = {name: d for (kind, name), d in docs.items() if kind in ("Role", "ClusterRole")}
    assert not [k for k in docs if k[0] in ("ClusterRole", "ClusterRoleBinding")]
    assert roles["sysbox-capacity-bootstrap-demand"]["metadata"]["namespace"] == "openhands-runtimes"
    assert roles["sysbox-capacity-bootstrap-demand"]["rules"] == [
        {"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]}]
    assert roles["sysbox-capacity-bootstrap-installer"]["rules"] == [
        {"apiGroups": ["apps"], "resources": ["daemonsets"], "resourceNames": ["sysbox-aks-eval"], "verbs": ["get"]}]
    assert roles["sysbox-capacity-bootstrap-reservations"]["metadata"]["namespace"] == "openhands-sysbox-capacity"
    assert roles["sysbox-capacity-bootstrap-reservations"]["rules"] == [
        {"apiGroups": [""], "resources": ["pods"], "verbs": ["list", "create", "delete"]}]
    assert "nodes" not in json.dumps([r["rules"] for r in roles.values()])
    ns = docs[("Namespace", "openhands-sysbox-capacity")]["metadata"]["labels"]
    assert ns["pod-security.kubernetes.io/enforce"] == "restricted"
    assert docs[("ResourceQuota", "sysbox-capacity-bound")]["spec"]["hard"]["pods"] == "2"
    policy = docs[("ValidatingAdmissionPolicy", "openhands-sysbox-capacity-reservation")]["spec"]
    assert policy["failurePolicy"] == "Fail"
    assert docs[("ValidatingAdmissionPolicyBinding", "openhands-sysbox-capacity-reservation")]["spec"][
        "validationActions"] == ["Deny"]
    pinned = next(v["expression"] for v in policy["variables"] if v["name"] == "image").strip("'")
    pod = docs[("Deployment", "sysbox-capacity-bootstrap")]["spec"]["template"]["spec"]
    env = {e["name"]: e.get("value") for e in pod["containers"][0]["env"]}
    assert env["BOOTSTRAP_IMAGE"] == pinned
    term = pod["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
    assert {"key": "openhands.dev/sysbox-eval", "operator": "DoesNotExist"} in term[0]["matchExpressions"]
    assert not pod.get("tolerations") and not pod.get("hostPID") and pod["automountServiceAccountToken"] is False
    assert not [v for v in pod["volumes"] if "hostPath" in v]
    # installer.yaml alone never creates the bootstrap.
    assert "sysbox-capacity-bootstrap" not in (EVAL / "installer.yaml").read_text()


def test_reservation_meets_pod_security_restricted(tmp_path):
    run_bootstrap(tmp_path, sandbox=[sandbox_pod()])
    spec = json.loads((tmp_path / "created.json").read_text())["spec"]
    (c,) = spec["containers"]
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert c["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}}
    assert not {"hostNetwork", "hostPID", "hostIPC", "volumes"} & set(spec)
    assert c["resources"]["requests"] == c["resources"]["limits"] == {"cpu": "10m", "memory": "16Mi"}


def test_verify_accepts_the_opt_in_zero_node_shape_only_with_the_bootstrap(tmp_path):
    unseeded = _fixture(minCount=0, nodes=[])
    result, _ = run_verify(tmp_path, unseeded)
    assert result.returncode == 1 and "minCount >= 1" in result.stderr
    unseeded["deployment"] = {"status": {"availableReplicas": 1}}
    unseeded["vap"] = True
    result, calls = run_verify(tmp_path, unseeded, SYSBOX_EVAL_BOOTSTRAP="1")
    assert result.returncode == 0 and "opt-in zero-node shape" in result.stdout, result.stderr
    unseeded["deployment"] = {"status": {}}
    result, _ = run_verify(tmp_path, unseeded, SYSBOX_EVAL_BOOTSTRAP="1")
    assert result.returncode == 1 and "bootstrap Deployment sysbox-capacity-bootstrap is not available" in result.stderr
    unseeded["deployment"] = {"status": {"availableReplicas": 1}}
    unseeded["vap"] = False
    result, _ = run_verify(tmp_path, unseeded, SYSBOX_EVAL_BOOTSTRAP="1")
    assert result.returncode == 1 and "reservation policy" in result.stderr
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    result, calls = run_verify(fresh, _fixture(), SYSBOX_EVAL_BOOTSTRAP="maybe")
    assert result.returncode == 2 and calls == []


# --- follow-up: restart with a live reservation, name collisions, admitted tolerations


def test_bootstrap_restart_with_its_live_reservation_resumes_and_cleans_up(tmp_path):
    # The controller restarts while its reservation (as admitted, with the
    # tolerations Kubernetes added) is live. It must not exit on AlreadyExists.
    run_bootstrap(tmp_path, sandbox=[sandbox_pod()])
    stored = json.loads((tmp_path / "res.json").read_text())["sysbox-capacity-bootstrap"]
    assert stored["spec"]["tolerations"][1:] == AUTO_TOLERATIONS
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], ds=daemonset(desired=1))
    assert result.returncode == 0 and healthy, result.stderr
    assert "existing managed reservation" in result.stdout and "resuming reconciliation" in result.stdout
    assert not [c for c in calls if " create " in f" {c} "]  # no dry run against the existing name
    assert list(res) == ["sysbox-capacity-bootstrap"]  # kept while the new node verifies
    # Next restart: the node is verified, so the resumed loop cleans it up.
    result, _, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], ds=daemonset(desired=1, ready=1))
    assert result.returncode == 0 and healthy and res == {}
    assert "a verified eval node exists" in result.stdout


@pytest.mark.parametrize("existing, why", [
    (reservation(labelled=False), "unlabelled"),
    (reservation(labels={"openhands.dev/sysbox-capacity-reservation": "true"}), "no-app-label"),
    (reservation(spec=managed_spec(image="docker.io/library/busybox")), "other-image"),
    (reservation(spec={**managed_spec(), "automountServiceAccountToken": True}), "token-mounted"),
    (reservation(spec={**managed_spec(), "volumes": [{"name": "v", "emptyDir": {}}]}), "volumes"),
    (dict(reservation(), metadata={**reservation()["metadata"],
                                   "ownerReferences": [{"kind": "ReplicaSet", "name": "x", "uid": "u"}]}), "owned"),
    (reservation(spec={**managed_spec(), "runtimeClassName": "sysbox-runc"}), "sysbox"),
    (reservation(spec={**managed_spec(), "tolerations": [DEDICATED_TOLERATION, {"operator": "Exists"}]}),
     "blanket-toleration"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_bootstrap_start_refuses_a_foreign_pod_at_its_name_and_leaves_it(tmp_path, existing, why):
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], res=[existing],
                                                ds=daemonset(desired=1, ready=1))
    assert result.returncode == 1 and not healthy
    assert "exists but is not a reservation this bootstrap created" in result.stderr
    assert res == {"sysbox-capacity-bootstrap": existing}  # neither adopted nor deleted
    assert not [c for c in calls if " create " in f" {c} " or " delete " in f" {c} "]


OLD_SHAPES = {
    "other-pool": managed_spec(pool="otherpool"),
    "newer-pause": managed_spec(image="mcr.microsoft.com/oss/kubernetes/pause:3.9"),
    "extra-selector": {**managed_spec(), "nodeSelector": {**managed_spec()["nodeSelector"], "x": "y"}},
}


@pytest.mark.parametrize("shape", list(OLD_SHAPES))
def test_bootstrap_start_replaces_its_own_old_shape_reservation_by_uid(tmp_path, shape):
    old = reservation(spec=OLD_SHAPES[shape], uid="0ddba11-0000-4000-8000-00000000000a".replace("0ddba11", "0ddba110"))
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], res=[old])
    assert result.returncode == 0 and healthy, result.stderr
    assert "old-shape reservation from an earlier configuration; replacing" in result.stdout
    deletes = [c for c in calls if " delete " in f" {c} "]
    assert deletes == ["None delete --raw /api/v1/namespaces/openhands-sysbox-capacity/pods/sysbox-capacity-bootstrap -f -"]
    assert "reservation admission ok (server dry run)" in result.stdout  # the new shape is checked first
    # Replaced by the current managed shape, a different object.
    new = res["sysbox-capacity-bootstrap"]
    assert new["metadata"]["uid"] != old["metadata"]["uid"]
    assert new["spec"]["nodeSelector"] == managed_spec()["nodeSelector"]
    assert_sandbox_pods_only_read(calls)


def test_bootstrap_loop_replaces_an_old_shape_reservation_that_appears_later(tmp_path):
    # A concurrent older replica creates its own shape after our start-up check.
    old = reservation(spec=OLD_SHAPES["other-pool"], uid="0ddba110-0000-4000-8000-00000000000b")
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], FAKE_FAIL="race",
                                                FAKE_RACE_POD=json.dumps(old), iterations=2)
    assert "NAME COLLISION" in result.stderr  # the create itself never adopts it
    assert "old-shape reservation from an earlier configuration; replacing" in result.stdout
    assert res == {}  # deleted by UID; the next pass may create the current shape


def test_bootstrap_delete_is_refused_when_the_name_now_holds_another_object(tmp_path):
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[], res=[reservation()], FAKE_FAIL="delete-swaps")
    assert not healthy and "Precondition failed: UID in precondition" in result.stderr
    assert list(res) == ["sysbox-capacity-bootstrap"]  # the replacement survives


def test_bootstrap_never_deletes_without_the_uid_it_read(tmp_path):
    pod = reservation()
    del pod["metadata"]["uid"]
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[], res=[pod])
    assert not healthy and "no valid UID was read; left unchanged" in result.stderr
    assert list(res) == ["sysbox-capacity-bootstrap"]
    assert not [c for c in calls if " delete " in f" {c} "]


def test_bootstrap_leaves_a_foreign_labelled_pod_under_another_name(tmp_path):
    foreign = reservation("someone-elses", spec=managed_spec(image="docker.io/library/busybox"))
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], res=[foreign])
    assert not healthy and "NAME COLLISION: openhands-sysbox-capacity/someone-elses" in result.stderr
    assert res == {"someone-elses": foreign}
    assert not [c for c in calls if " delete " in f" {c} "]


@pytest.mark.parametrize("pod, why", [
    (sandbox_pod(age=1801), "older-than-bound"),
    (sandbox_pod(age=None), "no-creation-time"),
    (sandbox_pod(uid="", age=60), "no-uid"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_bootstrap_ignores_stale_or_unidentifiable_demand(tmp_path, pod, why):
    if why == "no-uid":
        pod["metadata"].pop("uid")
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[pod])
    assert result.returncode == 0 and healthy and res == {}
    assert "demand=0 stale=1" in result.stdout
    assert not [c for c in calls if " create " in f" {c} " and "--dry-run" not in c]


def test_bootstrap_stale_only_demand_releases_a_live_reservation(tmp_path):
    result, _, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod(age=5000)], res=[reservation()])
    assert healthy and res == {} and "no pending Sysbox demand within 1800s" in result.stdout


def test_bootstrap_bounds_reservations_per_pending_pod(tmp_path):
    # The reservation vanishes before every pass (TTL, eviction, failed scale-up)
    # and the same pod stays Unschedulable: at most 2 reservations, then none.
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], FAKE_FAIL="vanish", iterations=6)
    creates = [c for c in calls if " create " in f" {c} " and "--dry-run" not in c]
    assert len(creates) == 2, result.stdout
    assert "not seeding: every pending Sysbox pod already had 2 reservation(s)" in result.stdout
    assert "exhausted=1" in result.stdout and healthy
    assert_sandbox_pods_only_read(calls)


def test_bootstrap_a_new_pending_pod_gets_its_own_reservations(tmp_path):
    # Legitimate retries are not lost: a new sandbox pod (new UID) is seeded again.
    late = sandbox_pod("runtime-b", uid="bbbbbbbb-0000-4000-8000-000000000002")
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], FAKE_FAIL="vanish", iterations=7,
                                                FAKE_NEW_POD_AFTER="4", FAKE_NEW_POD=json.dumps(late))
    creates = [c for c in calls if " create " in f" {c} " and "--dry-run" not in c]
    # 2 while only runtime-a is pending, 2 more once runtime-b is, then none.
    assert len(creates) == 4, result.stdout
    assert result.stdout.rstrip().splitlines()[-2].startswith("not seeding")
    assert healthy


@pytest.mark.parametrize("env, msg", [
    ({"BOOTSTRAP_DEMAND_MAX_AGE_SECONDS": "5"}, "BOOTSTRAP_DEMAND_MAX_AGE_SECONDS must be 10-999999"),
    ({"BOOTSTRAP_MAX_SEEDS_PER_POD": "0"}, "BOOTSTRAP_MAX_SEEDS_PER_POD must be 1-9"),
    ({"BOOTSTRAP_MAX_SEEDS_PER_POD": "x"}, "BOOTSTRAP_MAX_SEEDS_PER_POD must be 1-9"),
])
def test_bootstrap_refuses_unsafe_demand_bounds(tmp_path, env, msg):
    result, calls, _, _ = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], **env)
    assert result.returncode == 1 and msg in result.stderr and calls == []


def test_bootstrap_create_race_with_a_foreign_pod_is_a_collision_not_success(tmp_path):
    foreign = reservation(labelled=False)
    result, calls, res, healthy = run_bootstrap(tmp_path, sandbox=[sandbox_pod()], FAKE_FAIL="race-foreign",
                                                FAKE_RACE_POD=json.dumps(foreign))
    assert result.returncode == 0 and not healthy
    assert "NAME COLLISION" in result.stderr and res == {"sysbox-capacity-bootstrap": foreign}
    assert not [c for c in calls if " delete " in f" {c} "]


def test_reservation_policy_admits_the_observed_auto_added_tolerations(tmp_path):
    run_bootstrap(tmp_path, sandbox=[sandbox_pod()])
    pod = json.loads((tmp_path / "created.json").read_text())
    pod["spec"]["tolerations"] = [DEDICATED_TOLERATION, *AUTO_TOLERATIONS]  # the admitted list, verbatim
    assert vap_failures(reservation_policy(), obj=pod) == []


@pytest.mark.parametrize("extra", [
    {"key": "node.kubernetes.io/memory-pressure", "operator": "Exists", "effect": "NoExecute"},
    {"key": "node.kubernetes.io/memory-pressure", "operator": "Equal", "value": "x", "effect": "NoSchedule"},
    {"key": "node.kubernetes.io/disk-pressure", "operator": "Exists", "effect": "NoSchedule"},
    {"key": "node.kubernetes.io/not-ready", "operator": "Exists", "effect": "NoSchedule"},
    {"operator": "Exists", "effect": "NoSchedule"},
], ids=["memory-noexecute", "memory-equal-value", "disk-pressure", "not-ready-noschedule", "keyless"])
def test_reservation_policy_allows_only_the_exact_auto_added_shapes(tmp_path, extra):
    run_bootstrap(tmp_path, sandbox=[sandbox_pod()])
    pod = json.loads((tmp_path / "created.json").read_text())
    pod["spec"]["tolerations"] = [DEDICATED_TOLERATION, *AUTO_TOLERATIONS, extra]
    failures = vap_failures(reservation_policy(), obj=pod)
    assert len(failures) == 1 and "tolerate only the dedicated eval taint" in failures[0]


# --- follow-up: path safety before any write


def secure_dir_mode(path):
    st = os.lstat(path)
    return st.st_uid, stat.S_IMODE(st.st_mode)


@pytest.mark.parametrize("kind", ["group-writable", "world-writable-sticky", "not-root-owned", "symlink"])
def test_installer_refuses_an_insecure_guard_directory_without_touching_it(tmp_path, kind):
    target = tmp_path / "real-sbin"

    def prepare(sbin, guard):
        d = target if kind == "symlink" else sbin
        d.mkdir()
        d.chmod({"group-writable": 0o775, "world-writable-sticky": 0o1777}.get(kind, 0o755))
        if kind == "not-root-owned":
            os.chown(d, 65534, 65534)
        if kind == "symlink":
            sbin.symlink_to(target)
    result, guard = run_guard_install(tmp_path, prepare=prepare)
    before = secure_dir_mode(target if kind == "symlink" else guard.parent)
    assert result.returncode == 3 and "runtime guard not written" in result.stderr, result
    assert "installing runtime guard" not in result.stdout
    d = target if kind == "symlink" else guard.parent
    assert list(d.iterdir()) == []  # no guard, no temp file
    assert secure_dir_mode(d) == before  # not re-owned or re-permissioned
    if kind == "symlink":
        assert (tmp_path / "sbin").is_symlink()


def test_installer_refuses_an_insecure_parent_before_creating_the_guard_directory(tmp_path):
    def prepare(sbin, guard):
        os.chmod(tmp_path, 0o777)
    try:
        result, guard = run_guard_install(tmp_path, prepare=prepare)
        assert result.returncode == 3 and "not creating it" in result.stderr
        assert not guard.parent.exists()
    finally:
        os.chmod(tmp_path, 0o700)


def test_installer_removes_its_temp_file_when_the_install_fails(tmp_path):
    def prepare(sbin, guard):
        sbin.mkdir(mode=0o755)
        guard.mkdir()  # rename onto a directory must fail, never move into it
    result, guard = run_guard_install(tmp_path, prepare=prepare)
    assert result.returncode == 3 and "temp file removed" in result.stderr
    assert sorted(p.name for p in guard.parent.iterdir()) == ["openhands-sysbox-runc-guard"]
    assert guard.is_dir() and list(guard.iterdir()) == []


def test_installer_uses_a_unique_same_directory_temp_file():
    script = (EVAL / "install-sysbox-aks.sh").read_text()
    assert 'mktemp -- "$GUARD_DIR/.openhands-sysbox-runc-guard.XXXXXX"' in script
    assert '"$GUARD.tmp"' not in script and "mv -fT --" in script
    section = script[script.index(GUARD_SECTION[0]):script.index(GUARD_SECTION[1])]
    # The directory check precedes the first write in the section.
    assert section.index('secure_chain "$GUARD_DIR" \\') < section.index("install_guard ||")


def run_path_safety(tmp_path, prepare):
    if os.geteuid() != 0:
        pytest.skip("ownership checks need root, as on the host")
    script = (EVAL / "install-sysbox-aks.sh").read_text()
    start = script.index("# --- path safety")
    section = script[start:script.index("# --- host identity", start)]
    assert section.count("TRUST_TOP=/\n") == 1
    section = section.replace("TRUST_TOP=/\n", f'TRUST_TOP="{tmp_path}"\n')
    run_dir = tmp_path / "run" / "openhands-sysbox-aks"
    (tmp_path / "run").mkdir(mode=0o755)
    prepare(run_dir)
    harness = f"""set -euo pipefail
RUN_DIR="{run_dir}"; STAGE="$RUN_DIR/stage"; VERIFIED="$RUN_DIR/verified"
STATE_DIR="{tmp_path}/state"; FAILED="$STATE_DIR/FAILED"
refuse() {{ echo "REFUSED: $*" >&2; exit 3; }}
{section}
echo PATHS_OK
"""
    return subprocess.run(["/bin/bash", "-c", harness], capture_output=True, text=True, timeout=30), run_dir


def _run_dir(mode=0o755, owner=0, symlink_to=None):
    def prepare(run_dir):
        real = symlink_to(run_dir) if symlink_to else run_dir
        real.mkdir(mode=0o755)
        (real / "stage").mkdir(mode=0o755)
        (real / "verified").write_text("boot_id=old\n")
        os.chmod(real, mode)
        if owner:
            os.chown(real, owner, owner)
        if symlink_to:
            run_dir.symlink_to(real)
    return prepare


def test_receipt_directory_is_checked_and_the_stale_receipt_removed(tmp_path):
    result, run_dir = run_path_safety(tmp_path, _run_dir())
    assert result.returncode == 0 and "PATHS_OK" in result.stdout, result.stderr
    assert not (run_dir / "verified").exists()


@pytest.mark.parametrize("kwargs", [
    {"mode": 0o775}, {"mode": 0o1777}, {"owner": 65534}, {"symlink_to": lambda d: d.parent.parent / "elsewhere"},
], ids=["group-writable", "world-writable", "not-root-owned", "symlink"])
def test_receipt_directory_in_an_unexpected_state_is_refused_and_left_as_found(tmp_path, kwargs):
    result, run_dir = run_path_safety(tmp_path, _run_dir(**kwargs))
    assert result.returncode == 3 and "is a symlink, not root-owned, or writable" in result.stderr
    real = run_dir.resolve()
    assert (real / "verified").exists()  # nothing was written or removed through it
    if "mode" in kwargs:
        assert stat.S_IMODE(real.stat().st_mode) == kwargs["mode"]  # not re-permissioned
    if "owner" in kwargs:
        assert real.stat().st_uid == 65534  # not re-owned
