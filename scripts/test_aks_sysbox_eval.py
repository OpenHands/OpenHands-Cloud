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
        "options": {"BinaryName": "/usr/bin/sysbox-runc", "SystemdCgroup": True},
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
      BinaryName = "/usr/bin/sysbox-runc"
      SystemdCgroup = true
"""


@pytest.mark.parametrize("dump, ok", [
    (DUMP_OK, True),
    (DUMP_OK.replace("runtimes.sysbox-runc", "runtimes.other"), False),
    (DUMP_OK.replace('BinaryName = "/usr/bin/sysbox-runc"', 'BinaryName = "/usr/bin/runc"'), False),
    (DUMP_OK.replace("      SystemdCgroup = true\n", "      SystemdCgroup = false\n", 1), False),
    (DUMP_OK.replace("io.containerd.cri.v1.runtime", "io.containerd.grpc.v1.cri"), False),
    ("not toml = [", False),
], ids=["registered", "absent", "wrong-binary", "cgroup-mismatch", "legacy-only", "invalid"])
def test_effective_config_dump_check(dump, ok):
    assert rc.verify_dump(dump)[0] is ok
    assert run_cli("verify-dump", stdin=dump).returncode == (0 if ok else 1)


@pytest.mark.parametrize("info, ok", [
    ({"config": {"containerd": {"runtimes": {"sysbox-runc": {"options": {"BinaryName": "/usr/bin/sysbox-runc"}}}}},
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
cfg = open(os.environ["FAKE_CONFIG"]).read() if os.path.exists(os.environ["FAKE_CONFIG"]) else ""
ready = os.environ.get("FAKE_PROBE") != "not-ready"
info = {"config": {"containerd": {"runtimes": {"runc": {}}}},
        "status": {"conditions": [{"type": "RuntimeReady", "status": True},
                                  {"type": "NetworkReady", "status": ready}]}}
if "# BEGIN openhands-sysbox-aks-eval" in cfg or os.environ.get("FAKE_PROBE") == "stale-handler":
    info["config"]["containerd"]["runtimes"]["sysbox-runc"] = {
        "options": {"BinaryName": "/usr/bin/sysbox-runc"}}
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
    esac
  fi
  if [ "$1" = remove ] && [ "${FAKE_REMOVE:-}" = fail ]; then echo "ERROR: injected" >&2; return 1; fi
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
                 kubelet="up", apply=None):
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
    harness = f"""set -euo pipefail
STAGE="{EVAL}"; CONFIG="{cfg}"; STATE_DIR="{state}"; FAILED="{state}/FAILED"
REGISTER_TIMEOUT_SECONDS=1; RESTART_TIMEOUT_SECONDS=2; ROLLBACK_PROBE_TIMEOUT_SECONDS=1; POLL_SECONDS=0.1
log() {{ echo "==> $*"; }}
refuse() {{ echo "REFUSED: $*" >&2; exit 3; }}
{FAKE_RECONCILE}
{section}
echo REACHED_END
"""
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(tmp_path),
           "FAKE_CONFIG": str(cfg), "FAKE_REGISTERS": "1" if registers else "0", "FAKE_RESTART": restart,
           "FAKE_REMOVE": remove or "", "FAKE_PROBE": probe or "", "FAKE_KUBELET": kubelet,
           "FAKE_APPLY": apply or ""}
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
    assert rc.main(["apply", "--config", str(cfg), "--state-dir", str(tmp_path / "state")]) == rc.EXIT_ERROR
    assert cfg.read_text() == rc.plan(AKS_V3)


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
