# Sysbox on AKS: two-day evaluation candidate

**Evaluation only.** This is opt-in and confined to one new, dedicated Ubuntu pool
(`sbxeval` by default; set `SYSBOX_EVAL_POOL` to choose another name).
It does not change the `infra` chart, the k0s/Embedded Cluster
Sysbox path or the runc AKS baseline. Do not enable `infra` `sysbox.enabled` on
the same cluster, because both define the RuntimeClass `sysbox-runc`.

## Why this exists

On AKS 1.35 (Ubuntu 24.04, containerd 2.x), the node's
`/etc/containerd/config.toml` uses the split CRI plugin
`io.containerd.cri.v1.runtime`. One fresh node (containerd 2.3.7) declared
`version = 2` with that layout and no `io.containerd.grpc.v1.cri` text at all;
the earlier regression used `version = 3`. The upstream `sysbox-deploy-k8s`
installers v0.7.1-0 and v0.7.2-0 write the runtime under
`io.containerd.grpc.v1.cri`, so the handler never registers
([nestybox/sysbox#997](https://github.com/nestybox/sysbox/issues/997)). Moving
the entries by hand and restarting containerd fixed one node, but every new or
autoscaled node failed again. The k0s path in `charts/infra` depends on k0s's
`containerd.d` drop-in watcher, which AKS does not have, so it cannot be reused
here.

## Design

| Piece | Role | Privilege |
| --- | --- | --- |
| `create-sysbox-eval-pool.sh` | New **fixed-capacity** pool (autoscaler off). Every node joins with an eval label and the persistent dedicated taint, and **without** the readiness label | Azure (operator) |
| `verify-sysbox-eval-autoscale.sh` | **Read-only** check of an existing pool before and during autoscaled use (see "Autoscaling") | read-only `az`/`kubectl` |
| `values-sysbox-eval-coldstart.yaml` | Opt-in Helm overlay that raises the sandbox startup budgets (see "Cold launch") | Helm (operator) |
| `node-gate.sh preflight` (init) | Refuses unless the node is in the pool named by the `sysbox-aks-eval-target` ConfigMap (never `platform`/`sandbox`), has the eval label, runs Ubuntu 24.04 with containerd 2.x and carries the dedicated taint. Nothing privileged starts before it passes | API token; unprivileged |
| `stage` (init) | Copies digest-pinned Sysbox v0.7.2-0 artifacts and the helper scripts to host tmpfs | privileged; no token |
| `installer` → `install-sysbox-aks.sh` on host | Checks host identity and prerequisites, runs `plan` (refusing unknown state before any host change), installs Sysbox, `apply`, restarts containerd, waits for registration and rolls back if it does not appear | privileged + hostPID; no token |
| `reconcile_containerd.py` | One managed TOML block under `io.containerd.cri.v1.runtime`, appended without changing the declared `version` (2 or 3) or other tables. It mirrors runc's `SystemdCgroup`, validates the result, and replaces the file atomically. It can remove its own block exactly | host root |
| `node-gate.sh gate` (registrar) | Sets the readiness label `node-restriction.kubernetes.io/openhands-sysbox-runtime=verified` together with a **bootID receipt** annotation, in one PATCH. It does so only while all of these hold: the host evidence is from this boot and fresh, `Node.status.runtimeHandlers` lists `sysbox-runc` with `userNamespaces: true`, the node is not cordoned, and this pass renewed the node's heartbeat Lease. Otherwise it removes both. It reports Ready only from a fresh read of the node, so a rejected or ineffective PATCH never yields Ready | `get`/`patch` nodes; Leases in its namespace. The policies allow only that label (value `verified`) and that receipt on its own node, require the receipt to equal the node's current bootID and the node to be schedulable, and allow writes only to its own node's Lease |
| `node-gate.sh expire` (expiry, Deployment) | Runs **off** the eval nodes. Every 5s it removes the label and receipt from any eval node whose receipt is missing, differs from the node's bootID, or whose heartbeat Lease is missing, from another boot, or expired | `get`/`list`/`patch` nodes, read Leases. The policy allows only *removing* the label and receipt, on eval nodes |

### Scheduling gate

The gate is the readiness label, which a fresh node never has:

- The `sysbox-runc` RuntimeClass requires it in `scheduling.nodeSelector`, and
  so does `values-sysbox-eval.yaml`'s `RUNTIME_NODE_SELECTOR`.
- A new node cannot carry it at registration. The NodeRestriction admission
  plugin forbids kubelets from setting `node-restriction.kubernetes.io/`
  labels, and the pool helper never configures it on the pool.
- Only the registrar sets it, and only after verification. This avoids any
  AKS-managed taint, so AKS's admission webhook is not involved.

Why the label must be kept fresh: the scheduler cannot see runtime health.
RuntimeClass `scheduling` only adds a node selector and tolerations to the pod
when it is admitted. No scheduler predicate reads `Node.status.runtimeHandlers`,
the bootID or host state. So the label is the only gate the stock scheduler
honours, and a stale label is a stale scheduling decision.

What a stale label can and cannot do: a sandbox placed on such a node still
runs only through the `sysbox-runc` handler named by its RuntimeClass.
containerd refuses an unknown handler rather than falling back to runc, so
the outcome is a failed or delayed start (`CreateContainerError` / sandbox
creation errors), or a start under Sysbox that has not been re-verified in
that boot. It is never a runc container. Treat it as an availability and
verification gap, not an isolation bypass.

Observed on a disposable cluster: after an isolated reboot of a single eval
node, the first changed bootID already came with `Ready=True`, the
user-namespace handler reported, and the **old** label still present. Neither
the installer nor the registrar had started in the new boot. Ready and
`runtimeHandlers` alone therefore cannot establish fresh verification.

Fail-closed behaviour:

- **Host evidence is boot-scoped and fresh.** The installer writes `verified`
  as `boot_id=<host boot> checked=<epoch> ...`. It rewrites the file
  atomically on every healthy pass (30s) and deletes it on any drift in
  services, CRI registration or config bytes. `/run` is tmpfs, so a reboot
  also clears it. The registrar accepts it only if its `boot_id` equals both
  the host's and the node's `status.nodeInfo.bootID`, and `checked` is at most
  90s old.
- **The label carries a receipt.** Admission requires the readiness label and
  `openhands.dev/sysbox-verified-boot-id` to be set and removed together. The
  receipt must equal the node's current bootID, and the node must not be
  cordoned.
- **Heartbeat.** While verified, the registrar renews the Lease
  `sysbox-gate-<node>` (60s duration, carrying the same receipt, owned by the
  Node) *before* it labels. Admission ties each registrar to its own node's
  Lease.
- **Independent expiry.** `sysbox-aks-gate-expiry` reads nodes, then Leases,
  every 5s. It removes the label and receipt when the receipt is missing or
  differs from the node's bootID (a reboot; no clock involved), or when the
  Lease is missing, from another boot or expired (registrar gone or stuck).
  Each removal is a JSON patch whose first operation tests the receipt it read,
  so a gate re-verified in between is kept. Its node affinity keeps it off eval
  nodes, so a reboot there cannot stop it. Its admission policy allows only
  removal.
- Every condition must hold on a fresh read before the registrar is Ready.
  Every API call has a 10s deadline and uses an explicit in-cluster kubeconfig,
  written mode 0600 to the pod's private `/tmp`. It holds TLS to
  `KUBERNETES_SERVICE_HOST:PORT` (or `kubernetes.default.svc`), the projected
  CA, and `tokenFile` pointing at the projected token, so the token is never in
  env, argv or the file. kubectl's implicit in-cluster detection was observed
  falling back to `http://localhost:8080` in these pods.
- An expiry pass counts as healthy only if every stale gate it found was
  removed, or a fresh read confirms the gate is now valid or gone (a
  compare-and-swap race). A failed list, an unparseable reply, or a stale gate
  still in place after a removal attempt (for example a persistent policy
  denial) leaves the pass time unrefreshed, so the probes fail.
  Heartbeat-based removals re-read the node and Lease just before patching.
  This narrows a same-boot renewal race but does not eliminate it; the
  registrar relabels within 15s if it loses.
- Running pods are not evicted by any of this.

**Residual windows** (fail-closed in each, but not zero):

- **Unexpected reboot.** The label stays until the earlier of two events,
  plus up to one expiry pass (5s) and its bounded API calls:
  - kubelet reports the new bootID (immediate removal, no clock)
  - the Lease expires (last renewal + 60s)

  A reboot shorter than the node-monitor grace period may never show
  `NotReady`, so the scheduler can bind a pending sandbox to the node in
  this window. The scheduler's informer also adds its watch latency after
  the removal. kubelet's own admission re-checks the pod's node selector
  against the node's current labels, so a pod that reaches kubelet after the
  removal should be rejected (`NodeAffinity`). Live item 3 measures this.
- **Expiry unavailable** (its pod restarting or its node drained): the
  label stays until the registrar starts in the new boot. The registrar finds
  no fresh `verified` and removes the label. The expiry's readiness and
  liveness probes require a complete pass within 60s, so this shows as an
  unready Deployment.
- **Clock skew** between the registrar's node and the expiry's node shifts
  Lease expiry by the skew. The bootID check does not depend on clocks.
- **Handoff race.** A pod the scheduler bound just before a removal is not
  recalled. It goes through kubelet admission as above.

**Controlled maintenance** (avoids the reboot window):

```bash
kubectl cordon <node>   # registrar removes label + receipt within 15s; never relabels while cordoned
until [ -z "$(kubectl get node <node> -o jsonpath='{.metadata.labels.node-restriction\.kubernetes\.io/openhands-sysbox-runtime}')" ]; do sleep 5; done
# move or stop sandboxes on the node, reboot or service it, wait for Ready, then:
kubectl uncordon <node> # relabelled only after fresh verification in the new boot
```

AKS node image upgrades cordon and drain nodes themselves, so they follow the
same path.

**Autoscaling is unchanged:** a new node joins without the label or receipt.
The registrar verifies it, renews the Lease and labels it. The expiry keeps a
matching, fresh gate. The cluster autoscaler still builds its node template
from the seeded, labelled node (see "Autoscaling").

The prerequisite check is the chart's distro-neutral
`charts/infra/files/check-sysbox-host.sh`, loaded unchanged into the ConfigMap.

### Host state contract

- **Supported shape:** `version` declared explicitly as `2` or `3`, a runc
  runtime under `io.containerd.cri.v1.runtime` with a boolean `SystemdCgroup`,
  and no `io.containerd.grpc.v1.cri` text anywhere in the file or its imports.
- **Refused before any host change:**
  - Host: not Ubuntu 24.04, or containerd other than 2.x.
  - True legacy layout (`grpc.v1.cri` only) or a mixed layout (both plugins).
  - Missing or ambiguous layout: version absent, quoted or not 2/3; split
    plugin or runc runtime absent; relative imports.
  - Any `sysbox` text outside the managed block. The upstream `grpc.v1.cri`
    entries mean the node is replaced, never repaired.
  - Malformed or duplicate markers, or content after the block.
  - A candidate that changes the version or any table other than `sysbox-runc`.
  - A candidate whose `containerd config dump` does not show `sysbox-runc`
    under `io.containerd.cri.v1.runtime`. This is containerd's own reading,
    after it migrates a `version = 2` file.

  A refused pod retries with backoff and does not modify the host.
- **Idempotent:** a repeat run gives byte-identical output. Containerd restarts
  only when the file changed or the live CRI lacks the handler.
- **Atomic:** a temporary file in `/etc/containerd` with the original mode and
  owner, fsync, `rename`, then fsync of the directory.
- **Retained:** `/var/lib/openhands-sysbox-aks/` holds the first-seen
  `original-config.toml`, `candidate-dump.toml`, the `effective-config.toml`
  and `effective-dump.toml` after verification, and `history.jsonl` with
  sha256 values. Copy these off the node before deleting
  it if they are needed as evidence.
- **Bounded failure and rollback:** a rollback starts if
  `systemctl restart containerd` fails or hangs past `RESTART_TIMEOUT_SECONDS`
  (120), or if the handler does not appear in `crictl info` within
  `REGISTER_TIMEOUT_SECONDS` (120). Every `crictl` call has its own 15s
  deadline inside an outer timeout. Before `apply`, the installer records the
  bytes a rollback must restore (`expected-restored-config.toml`): the current
  file without the managed block, which also covers a block left by an earlier
  run. It also records the exact bytes `apply` will write
  (`expected-applied-config.toml`). After `apply` it decides from the bytes,
  not only the exit code:
  - an error with the original bytes still in place is a plain refusal (no
    write; the pod retries)
  - an error with exactly the candidate bytes (for example a failed directory
    fsync after the atomic replace) is a proved partial application, and it is
    rolled back
  - any other bytes (a concurrent edit or corruption) are left in place.
    `FAILED` is written and containerd is not restarted.

  The rollback then runs three separately checked stages:
  1. **restore:** `remove`, but only if the file holds exactly the candidate
     bytes. An unreadable file or unknown bytes are recorded and never
     overwritten. Afterwards the file's sha256 must equal the expected one.
     Restart and probe are still attempted, within bounds.
  2. **restart:** `reset-failed` (a partial restart can leave the unit failed
     or start-limited), then a bounded `systemctl restart containerd`
  3. **probe:** within `ROLLBACK_PROBE_TIMEOUT_SECONDS` (120), containerd and
     kubelet are active, and the live CRI reports `RuntimeReady` and
     `NetworkReady`, has runc and no longer has `sysbox-runc`

  `FAILED` records `cause`, each stage's outcome, and the expected and actual
  sha256. It says `result=recovered` (exit 1) only if all three stages passed.
  Otherwise it says `result=unrecovered` (exit 2, `ROLLBACK INCOMPLETE` in the
  log), and the node should be replaced. Either way later runs refuse, so a
  node cannot restart in a loop. Sysbox binaries and units remain but are
  inert. A clean revert means deleting the node.
- **Drift:** the installer checks again every 30s. On failure it clears
  `verified`, and the registrar removes the readiness label. It never
  reapplies automatically.
- **Optional package install:** `INSTALL_MISSING_HOST_PACKAGES=true` installs only
  `rsync fuse3`, and only when the shared check reports them missing.

## Sequence

Use the dedicated `KUBECONFIG` from the AKS install. Start with the runc
baseline from `.agents/skills/aks-install.md`.

Leave existing pools alone, including the unused clean `sandbox` pool. The
helper never edits a pool. It refuses:

- an existing pool name, and the reserved names `platform` and `sandbox`
- any eval-labelled node outside `SYSBOX_EVAL_HELD_POOLS`
- any node in a held pool that carries the readiness label

It fails if another node's labels or taints change while it runs, if the new
pool is autoscaled, or if a new node already has the readiness label.

**Earlier eval pool (persistent gate taint):** keep it held while you test. Pass
its name in `SYSBOX_EVAL_HELD_POOLS` and never remove its pool-configured
taint. The new DaemonSet does not tolerate that taint and the new preflight
refuses that pool, so the pool gets no new registrar and never receives the
readiness label. Its pinned diagnostic pod is unaffected. Once the new pool
passes acceptance, delete the diagnostic pod and then the old eval pool.

```bash
export SYSBOX_EVAL_POOL=sbxeval2       # a NEW pool name; never sandbox/platform
export SYSBOX_EVAL_HELD_POOLS="<earlier-eval-pool>"   # empty if there is none
export SYSBOX_EVAL_NODE_COUNT=1        # fixed capacity
kubectl get nodes -L kubernetes.azure.com/agentpool,openhands.dev/sysbox-eval,node-restriction.kubernetes.io/openhands-sysbox-runtime   # baseline
./aks-install/sysbox-eval/create-sysbox-eval-pool.sh
kubectl get runtimeclass sysbox-runc   # must be NotFound before the first apply
kubectl create namespace openhands-sysbox-eval --dry-run=client -o yaml | kubectl apply -f -
kubectl -n openhands-sysbox-eval create configmap sysbox-aks-eval-target \
  --from-literal=pool="$SYSBOX_EVAL_POOL" --dry-run=client -o yaml | kubectl apply -f -
kubectl -n openhands-sysbox-eval create configmap sysbox-aks-eval-scripts \
  --from-file=aks-install/sysbox-eval/install-sysbox-aks.sh \
  --from-file=aks-install/sysbox-eval/reconcile_containerd.py \
  --from-file=aks-install/sysbox-eval/node-gate.sh \
  --from-file=charts/infra/files/check-sysbox-host.sh \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f aks-install/sysbox-eval/installer.yaml
kubectl -n openhands-sysbox-eval rollout status ds/sysbox-aks-eval --timeout=15m
# No eval pod may run outside the eval pool; the baseline nodes stay untouched.
kubectl -n openhands-sysbox-eval get pods -o wide
kubectl get nodes -L kubernetes.azure.com/agentpool,openhands.dev/sysbox-eval,node-restriction.kubernetes.io/openhands-sysbox-runtime
```

The DaemonSet selects only nodes with the eval label, and its preflight
refuses unless the node's `kubernetes.azure.com/agentpool` matches the target
ConfigMap. Nodes in `sandbox` never get a privileged pod.

After changing a script, re-create the ConfigMap and run
`kubectl -n openhands-sysbox-eval rollout restart ds/sysbox-aks-eval`.

## Readiness and acceptance

**Readiness** is all of these, on each eval-pool node:

```bash
kubectl get node -l openhands.dev/sysbox-eval=true \
  -L node-restriction.kubernetes.io/openhands-sysbox-runtime \
  -o custom-columns=NAME:.metadata.name,HANDLERS:.status.runtimeHandlers[*].name
kubectl get node <node> -o jsonpath='{.status.runtimeHandlers[?(@.name=="sysbox-runc")].features}'
kubectl -n openhands-sysbox-eval get pods -o wide   # installer and node-gate both Ready
kubectl -n openhands-sysbox-eval logs <pod> -c node-gate | grep -E 'REJECTED|CRITICAL' && echo 'NOT READY'
```

The readiness label must be `verified`, and `sysbox-runc` must show
`userNamespaces: true`. The production scheduling gate is that label, and only
the verified registrar sets it. A pod reporting `Ready` is not enough.

**Acceptance (independent of OpenHands):**

```bash
kubectl apply -f aks-install/sysbox-eval/sysbox-docker-build-smoke.yaml
kubectl -n openhands-runtimes wait pod/sysbox-docker-build-smoke \
  --for=jsonpath='{.status.phase}'=Succeeded --timeout=15m
kubectl -n openhands-runtimes logs sysbox-docker-build-smoke | grep SYSBOX_DOCKER_BUILD_PASS
kubectl -n openhands-runtimes delete pod sysbox-docker-build-smoke
```

The smoke pod runs with `runtimeClassName: sysbox-runc`, `hostUsers: false` and
no privileges. It must show a non-identity `uid_map` and `sysboxfs` mounts,
start dockerd, and complete a `docker build` and `docker run`.

**Day one:** a *fresh* node in the eval pool reaches readiness and passes the smoke
test with no manual host edits. Then apply `values-sysbox-eval.yaml` after the
baseline values with `helm upgrade`, and confirm a conversation sandbox lands in the eval pool with `runtimeClassName: sysbox-runc` and `hostUsers: false`. Remove
the overlay to return to runc.

**Ordinary scheduling:** with no tolerations beyond the dedicated taint, the
smoke pod must land on a labelled node through the RuntimeClass alone. Then
remove the label from a node by hand (`kubectl label node <node>
node-restriction.kubernetes.io/openhands-sysbox-runtime-`), and confirm a
second smoke pod stays Pending until the registrar puts the label back.

**Stretch:** a second fixed node (`SYSBOX_EVAL_NODE_COUNT=2` on a new pool),
and workspace volumes (rerun the `../README.md` storage checks with the runtime
class set).

### Telling a false Ready apart

| Symptom | What it means | Check |
| --- | --- | --- |
| Node `Ready` but no readiness label | Node joined; runtime not verified | `installer` logs (`REFUSED`/`FAILED`), `crictl info` on host |
| Handler registered, label absent, `node-gate` not Ready | Label PATCH rejected | `node-gate` logs `label patch REJECTED`; check the policy and AKS admission |
| Label present, `node-gate` logs `CRITICAL` | Removing the label was rejected while unverified (fail-open) | Remove the label by hand; stop sandboxes on that node |
| `installer` Ready, `node-gate` not | Host verified; kubelet has not reported the handler | `.status.runtimeHandlers`; kubelet may need a restart (live item 4) |
| Sandbox pod `Ready` in the eval pool | Not proof of Sysbox | Pod spec `runtimeClassName`; `sysboxfs` in `/proc/self/mountinfo`; `uid_map` not `0 0 4294967295` |
| `docker` works inside sandbox | Not proof unless the daemon is local and unprivileged | Smoke pod: no hostPath, no `privileged`, local `dockerd` |
| Pod fails `CreateContainerError: no runtime for "sysbox-runc"` | Placed in a residual window (for example during an unexpected reboot) or a stale registration; never a runc fallback | Compare the pod's bind time with the node's bootID change and the expiry log; outside a window, file a defect |
| Label removed, expiry logs `expired gate on <node>: boot-changed` | The node rebooted; the old label was cleared | Expected; the registrar relabels after fresh verification |
| `sysbox-aks-gate-expiry` not Ready | No healthy pass in 60s: API access, an unparseable reply, or a stale gate it could not remove | Its logs (`cannot list ...`, `cannot evaluate gates`, `UNRESOLVED: ...`); until fixed, only the registrar clears stale labels |

## Autoscaling (existing pool, seeded, bounded)

The pool is still **created** with fixed capacity, and the creation script
still refuses an autoscaled result. Autoscaling is an operator step on that
existing pool, taken only once it is seeded: at least one node is Ready and
verified. The scheduling gate is unchanged. A sandbox still needs the readiness
label, which only the registrar sets after verifying the node.

### What has been observed

| Condition | Result |
| --- | --- |
| Autoscaler **newly enabled** on a pool with one verified node; the pending pod was the Docker build smoke pod | `NotTriggerScaleUp`; no node was added. |
| **Steady state** with the autoscaler enabled (min 1, one verified node); the pending pod was the real OpenHands runtime pod for an unchanged initial conversation request | Native `TriggeredScaleUp` for that exact pod (matched by UID), 1→2 on the existing VMSS. Events and pod readback show no other pod caused it. The launch completed at about 276s with the cold-start overlay applied (see "Cold launch"). |
| **Concurrent workload with Sysbox 0.7.2** on a seeded pool under CPU pressure | Two OpenHands runtime pods triggered native scale-up from one worker to two. Both conversations and one manually dispatched automation completed and returned their workspace markers. A conversation, the automation, and the Docker build/run and Compose checks ran on the new worker. |

The two runs differ in two ways: how long the autoscaler had been enabled, and
which pod was pending. Which difference decided the outcome has not been
isolated. Both pools had a verified seed node. This candidate does **not**
claim:

- scale-up from zero nodes (min-count is never below 1)
- that every cluster-autoscaler configuration, version or profile behaves this
  way
- a time bound for "steady state"; use the verification below instead of a
  fixed wait.

The max-count is the hard bound on cost and is the operator's choice. The tested
example is min 1, max 2.

### Enable (bounded) and verify

```bash
export SYSBOX_EVAL_POOL=<eval pool>   # created by create-sysbox-eval-pool.sh, SYSBOX_EVAL_NODE_COUNT=1
# 1. Seeded: the gate has verified the first node.
kubectl get nodes -l "kubernetes.azure.com/agentpool=$SYSBOX_EVAL_POOL" \
  -L node-restriction.kubernetes.io/openhands-sysbox-runtime
# 2. Operator-owned Azure change: min 1, finite max (tested: 1-2).
az aks nodepool update --subscription "$SUBSCRIPTION" --resource-group "$RESOURCE_GROUP" \
  --cluster-name "$CLUSTER" --name "$SYSBOX_EVAL_POOL" \
  --enable-cluster-autoscaler --min-count 1 --max-count 2
# 3. Read-only check; it changes nothing and exits non-zero on any mismatch.
#    Needs bash, python3 (stdlib only), jq >= 1.6, az and kubectl; runs on Linux
#    and macOS without GNU coreutils. az is bounded by AZ_TIMEOUT_SECONDS
#    (default 60), kubectl by --request-timeout=30s.
./aks-install/sysbox-eval/verify-sysbox-eval-autoscale.sh
# 4. With the seeded node full, start one sandbox. Then, for its pod:
SANDBOX_POD=<runtime pod> ./aks-install/sysbox-eval/verify-sysbox-eval-autoscale.sh
```

The verification checks:

- the pool is User/Ubuntu, autoscaling is on with `min >= 1` and a finite
  `max > min`, and
  the pool's eval label and dedicated taint are configured
- the readiness label is **not** pool-configured
- the `sysbox-runc` RuntimeClass still requires `verified`
- every labelled node has `sysbox-runc` registered with user namespaces
- at least one Ready verified node exists.

With `SANDBOX_POD` it also prints that pod's `TriggeredScaleUp` /
`NotTriggerScaleUp` / scheduling events, selected by pod UID.

Expected for step 4: `TriggeredScaleUp`, then a new node that is Ready, then
labelled. The sandbox is scheduled there and the conversation leaves
`WAITING_FOR_SANDBOX` within the cold-start budgets, as observed (about 276s).
On `NotTriggerScaleUp`, stop: the configuration differs from the verified one.

**Rollback** (gate and installer unaffected):

```bash
az aks nodepool update --subscription "$SUBSCRIPTION" --resource-group "$RESOURCE_GROUP" \
  --cluster-name "$CLUSTER" --name "$SYSBOX_EVAL_POOL" --disable-cluster-autoscaler
# After stopping sandboxes on the extra nodes, return to the seeded size:
az aks nodepool scale --subscription "$SUBSCRIPTION" --resource-group "$RESOURCE_GROUP" \
  --cluster-name "$CLUSTER" --name "$SYSBOX_EVAL_POOL" --node-count 1
```

Not used: node auto-provisioning (not supported with Calico, which this cluster
uses) and `nodeInitializationTaints` (preview only, and it covers every pool).
Do not put the gate in persistent `--node-taints`, because AKS's admission
webhook rejects removing a taint configured on the pool (candidate v2).

## Cold launch

A new node adds provisioning, the Sysbox install and verification, and the image
pull to the first launch. The first cold start reached `ERROR` at +121s, just
past the 120s defaults.

| Setting | Baseline | Env binding | Owner |
| --- | --- | --- | --- |
| `RemoteSandboxServiceInjector.start_sandbox_timeout` | 120 | `OH_SANDBOX_START_SANDBOX_TIMEOUT` with `OH_SANDBOX_KIND=RemoteSandboxServiceInjector` | OpenHands app server |
| `LiveStatusAppConversationServiceInjector.sandbox_startup_timeout` | 120 | `OH_APP_CONVERSATION_SANDBOX_STARTUP_TIMEOUT` with `OH_APP_CONVERSATION_KIND=LiveStatusAppConversationServiceInjector` | OpenHands app server |
| runtime-api `STARTUP_GRACE_PERIOD` | 120 | `runtime-api.env.STARTUP_GRACE_PERIOD` | runtime-api |
| `SANDBOX_REMOTE_RUNTIME_API_TIMEOUT` | 60 (`charts/openhands/values.yaml`) | unchanged | not a startup budget |

The bindings were confirmed against the running images (app 1.105.0,
runtime-api 0.20.0):

- `config_from_env()` was run in a read-only subprocess. The `*_KIND`
  selectors and both timeouts took effect, and the baseline API URL and key
  were preserved.
- A Helm dry run showed `SANDBOX_API_KEY` and `SANDBOX_REMOTE_RUNTIME_API_URL`
  render before the `$(...)` references to them.

No app patch is needed.

**Observed with the overlay applied on the live chart:** the unchanged initial
request on a cold-scaled node (1→2, above) launched its sandbox at about 276s,
inside 600/630/660. There was no launch retry. The first turn ran normally:
`pwd`, `uname` and the workspace tools. A later follow-up message in the same
sandbox confirmed a marker file; that was a follow-up, not a launch retry.

`values-sysbox-eval-coldstart.yaml` sets 600 (grace) < 630 (sandbox start) <
660 (conversation startup), so each outer timer outlasts the inner one.
Selecting a `*_KIND` replaces that injector's settings as a whole, so the
overlay binds the API key and URL to the existing env; it holds no secret.

```bash
helm upgrade <release> <chart> --reuse-values \
  -f aks-install/sysbox-eval/values-sysbox-eval.yaml \
  -f aks-install/sysbox-eval/values-sysbox-eval-coldstart.yaml --dry-run=server
# inspect, then run again without --dry-run
```

Rollback: upgrade without the overlay. With `--reuse-values`, the keys the
overlay added are kept, so set the six `env` keys and
`runtime-api.env.STARTUP_GRACE_PERIOD` back explicitly, or reinstall from the
baseline values files.

## Requires live validation (on the evaluation AKS cluster)

1. AKS lets the registrar's identity set and remove a
   `node-restriction.kubernetes.io/` label, with no AKS webhook denial, and
   kubelet cannot set it (try `--labels` on a throwaway pool, or check the
   NodeRestriction denial in kubelet logs).
2. Pod-bound tokens carry `authentication.kubernetes.io/node-name` (otherwise
   the policy denies every patch and the gate stays closed). Confirm that the
   policy denies a patch to another node, to another label, or setting the
   value to anything but `verified`.
3. Reboot an eval node without cordoning it. Record:
   - when the new bootID first appears, and whether `Ready=True` comes with it
   - when the expiry logs `boot-changed` and the label and receipt are gone
   - whether any pod was bound in between, and kubelet's admission result
     for it
   - when the registrar relabels with the new receipt.

   Then repeat with the controlled-maintenance steps: the label must be gone
   before the reboot.
   Also check that:
   - with the expiry Deployment scaled to 0 and the registrar container
     stopped, the Lease expires and, once the expiry is back, the label is
     removed
   - the policies deny the registrar a receipt that is not the current
     bootID, a label on a cordoned node, and another node's Lease
   - the expiry is denied anything but removal
   - deleting a node garbage-collects its Lease
   - the seeded 1→2 scale-up still happens with the expiry running.
4. Kubelet updates `Node.status.runtimeHandlers` after a containerd restart
   without a kubelet restart (seen with v2).
5. `containerd config dump` on 2.3.7 with the `version = 2` split layout reports
   `sysbox-runc` under `io.containerd.cri.v1.runtime`; compare
   `candidate-dump.toml` with `effective-dump.toml` (seen with v2).
6. Ordinary scheduling through the RuntimeClass, as in acceptance above. The
   diagnostic pod so far was pinned to a node, so this is not yet proven.
7. Node image upgrade and reimage: the config resets, the label is removed,
   and the installer reapplies on the fresh OS.
8. Pin image digests after the first pull.
9. Repeat step 4 of "Enable (bounded) and verify" after a scale-down back to
   one node, to confirm the scale-up is repeatable rather than a one-off.
   Record the timestamps for scale-up, node Ready, label set, pod scheduled
   and agent ready.

## Teardown

1. Stop any Sysbox sandboxes, and remove `values-sysbox-eval.yaml` and
   `values-sysbox-eval-coldstart.yaml` from the Helm upgrade (see the overlay
   rollback note).
2. `kubectl delete -f aks-install/sysbox-eval/installer.yaml`, plus both
   ConfigMaps. This deletes the RuntimeClass and stops the registrar.
3. Remove the readiness labels and receipts left behind, so no gate stays
   open (deleting `installer.yaml` also removes the expiry Deployment):

   ```bash
   kubectl label node -l openhands.dev/sysbox-eval node-restriction.kubernetes.io/openhands-sysbox-runtime-
   kubectl annotate node -l openhands.dev/sysbox-eval openhands.dev/sysbox-verified-boot-id-
   ```

4. Delete only the eval pools: `$SYSBOX_EVAL_POOL` and any held pool.

Deleting the DaemonSet does not revert nodes; deleting the pool does.
