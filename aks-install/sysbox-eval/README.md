# Opt-in Sysbox Support on AKS

Enable Sysbox on Azure Kubernetes Service (AKS) to build and run containers
with Docker and Docker Compose in OpenHands sandboxes. Install Sysbox on one
new, dedicated Ubuntu 24.04 pool. The default pool name is `sbxeval`. Set
`SYSBOX_EVAL_POOL` to choose another name.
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
| `sysbox-runc-guard.sh` → `/usr/local/sbin/openhands-sysbox-runc-guard` | containerd's `BinaryName` for `sysbox-runc`. Refuses `create`/`run`/`restore`/`start` (and anything it cannot classify) before `/usr/bin/sysbox-runc` runs, unless `/run/openhands-sysbox-aks/verified` is root-owned, not group/other writable, names the current boot, and has exactly one `checked` epoch at most 90s old and at most 5s ahead (the registrar's bound; the installer rewrites it every 30s). A missing, malformed or expired `checked` counts as unverified. Passes `features`, `--version`, `state`, `delete`, `kill` and other existing-container operations through, so registration and cleanup never deadlock | host root; installed by the installer, never by the API |
| `openhands-sysbox-eval-bind-gate` (policy) | Denies a `pods/binding` in `openhands-runtimes` to an eval node unless that Node, as the API server reads it, has the readiness label, a receipt equal to its current bootID, and is schedulable. The same check applies to a pod CREATE there that sets `spec.nodeName` directly with `runtimeClassName: sysbox-runc` (direct assignment skips the scheduler and pods/binding). Pods of other runtime classes, pods placed by the scheduler (including a `kubernetes.io/hostname` nodeSelector, checked at bind), other namespaces and other pools are not evaluated against eval nodes | grants nothing; a `ValidatingAdmissionPolicy` with each eval Node as a param |
| `bootstrap-capacity.yaml` (**opt-in**) | Zero-node seed: one runc pause pod that selects the pool's durable labels, only while Sysbox demand is pending and no eval node exists (see "Scale from zero") | `list` pods in `openhands-runtimes`; `get` the installer DaemonSet; `list`/`create`/`delete` pods in `openhands-sysbox-capacity` only. No Node access |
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

- **Unexpected reboot.** Three separate outcomes, by layer (see "After a
  reboot: binding held, start blocked, CNI"). The label stays until the
  earlier of two events,
  plus up to one expiry pass (5s) and its bounded API calls:
  - kubelet reports the new bootID (immediate removal, no clock)
  - the Lease expires (last renewal + 60s)

  A reboot shorter than the node-monitor grace period may never show
  `NotReady`, so the scheduler can bind a pending sandbox to the node in
  this window. The scheduler's informer also adds its watch latency after
  the removal. kubelet's own admission re-checks the pod's node selector
  against the node's current labels, so a pod that reaches kubelet after the
  removal should be rejected (`NodeAffinity`). Live item 3 measures this.
  The bind gate holds binds once the API server has the new bootID. The
  runtime guard blocks the start of anything bound before that.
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

### After a reboot: binding held, start blocked, CNI

A live run with the exported candidate bound an ordinary Sysbox pod within
the first observed second of a new boot. The Node still showed the old label
and a receipt that no longer matched its bootID, and kubelet then logged a
transient `FailedCreatePodSandBox` because Azure CNI's IPAM service was not
yet accepting connections. Each of the three layers below covers a different
part of that window. None of them prevents the CNI error, and the runtime
guard alone does not prevent an early bind.

| Outcome | Layer | When it applies | How to see it |
| --- | --- | --- | --- |
| **Binding held** | `openhands-sysbox-eval-bind-gate` (API server) | The Node already reports the new bootID (or lacks the label or receipt, or is cordoned). The scheduler's bind is denied and the pod stays Pending, unbound | Pod `spec.nodeName` empty; scheduler event `FailedScheduling`/`Binding rejected` with `binding held: Sysbox eval node <n> is not verified for its current boot`. A pod created with `spec.nodeName` already set is refused at create instead (`direct node assignment held: ...`) and never exists |
| **Start blocked** | runtime guard (node) | The pod was bound before the API server saw the new bootID, or the receipt was deleted (drift, installer restart), or its `checked` epoch went stale because the installer stopped refreshing it (hung, killed or SIGSTOPped) for more than 90s. Every `create`/`start` fails until the installer re-verifies this boot | `FailedCreatePodSandBox` / `CreateContainerError` containing `openhands-sysbox-runc-guard: refusing 'create'`; kubelet retries with backoff and the pod starts after verification |
| **Residual CNI failure** | none | A pod already bound reaches kubelet before Azure CNI is ready. CNI setup runs before the runtime is called, so the guard never sees it | `FailedCreatePodSandBox` naming the CNI/IPAM plugin, not the guard; kubelet retries |

Both new layers fail closed. The bind gate uses `failurePolicy: Fail`, so an
API-server evaluation error also holds binds in `openhands-runtimes` to any
node, not only eval nodes, until it clears. With the pool at zero there is no
param, and binds are allowed (`parameterNotFoundAction: Allow`). The policy
now also matches pod CREATE in `openhands-runtimes`, so the same evaluation
error would also refuse new sandbox pods there until it clears.

**Guard install and migration.** The installer checks that the directory
chain `/usr/local/sbin` (and `/run/openhands-sysbox-aks` for the receipt) is
made of real, root-owned directories that group and other cannot write,
*before* writing anything. It never re-owns or re-permissions a directory to
pass that check: an unexpected state is refused and left as found, and the
node stays unverified. The guard is written to a unique temp file in the same
directory, compared with the staged copy and renamed into place; a failed
install removes the temp file. A node carrying the earlier managed block
(`BinaryName = "/usr/bin/sysbox-runc"`) is migrated by an ordinary apply. That
restarts containerd once; running containers keep their shims. Any other
content between the markers is refused. If registration fails after the
migration, the rollback removes the Sysbox block entirely (runc and every
unrelated table preserved, bytes verified) and records `FAILED`, as for a
first install.

**Rollback of the guard to the previous candidate:** load the previous
`sysbox-aks-eval-scripts` ConfigMap (it has no guard) and restart the
DaemonSet. Its reconciler rewrites the block back to `/usr/bin/sysbox-runc`
and restarts containerd once. The guard file stays on disk, unused. Removing
the bind gate is `kubectl delete validatingadmissionpolicybinding/openhands-sysbox-eval-bind-gate
validatingadmissionpolicy/openhands-sysbox-eval-bind-gate`.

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
  at once when `apply` changed the file. When the file was already correct,
  the installer re-probes the live CRI for up to `UNCHANGED_PROBE_SECONDS`
  (15) and restarts containerd only if the handler is still missing, so a
  slow or transiently failing `crictl info` does not restart a healthy
  containerd. A restart that still does not register the handler rolls back
  as below.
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
  - an error with exactly the candidate bytes is a proved partial
    application, and it is rolled back. `reconcile_containerd.py` reports a
    directory fsync failure after the atomic replace as its own exit code (4:
    replaced and live, not certified durable), and the cause in `FAILED` says
    so; any other error after the write keeps exit 1. containerd has not
    been restarted at this point, so it never loaded the candidate
  - any other bytes (a concurrent edit or corruption) are left in place.
    `FAILED` is written and containerd is not restarted.

  The rollback then runs three separately checked stages:
  1. **restore:** `remove`, but only if the file holds exactly the candidate
     bytes. An unreadable file or unknown bytes are recorded and never
     overwritten. Afterwards the file's sha256 must equal the expected one.
     Restart and probe are still attempted, within bounds.
  2. **restart:** `reset-failed` (a partial restart can leave the unit failed
     or start-limited), then a bounded `systemctl restart containerd`. When
     apply failed before any restart (containerd never loaded the
     candidate), the restart is skipped if the live CRI already proves the
     restored state within `UNCHANGED_PROBE_SECONDS` (`restart=skipped:candidate-never-loaded`);
     if it does not (for example an earlier block is still loaded), the
     restart runs as usual. If the restore itself failed in that case,
     containerd is not restarted at all, so it cannot load the candidate
     bytes still on disk (`restart=skipped:restore-failed-and-candidate-never-loaded`)
  3. **probe:** within `ROLLBACK_PROBE_TIMEOUT_SECONDS` (120), containerd and
     kubelet are active, and the live CRI reports `RuntimeReady` and
     `NetworkReady`, has runc and no longer has `sysbox-runc`

  `FAILED` records `cause`, each stage's outcome, and the expected and actual
  sha256. It says `result=recovered` (exit 1) only if all three stages passed.
  If the restored bytes are correct and live but the directory fsync after
  `remove` failed, it says `restore=ok-not-durable:dir-fsync-failed` and
  `result=recovered-not-durable` (exit 2, `ROLLBACK NOT DURABLE`): the node
  is healthy now, but a crash could bring back the candidate, so replace it.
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
  --from-file=aks-install/sysbox-eval/sysbox-runc-guard.sh \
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

**Verify the install:** wait for a fresh node in the Sysbox pool to reach
readiness and pass the smoke test. Then apply `values-sysbox-eval.yaml` after the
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

## Scale from zero (opt-in bootstrap)

**Optional scale from zero.** Without `bootstrap-capacity.yaml` nothing below
exists, and the seeded autoscaling path above is unchanged.

**The gap:** the `sysbox-runc` RuntimeClass selects the dynamic readiness
label. No node template carries it, so with zero eval nodes the cluster
autoscaler never scales the pool for a sandbox. Observed: a real sandbox
pending for more than four minutes, with zero workers and a node-selector
mismatch. A plain runc pod that selects only the pool's durable labels and
tolerates its dedicated taint does trigger the native 0→1 (observed). After
that, the conversation and the Docker/Compose checks passed on the verified
worker.

**What the bootstrap does** (`node-gate.sh bootstrap`, one replica, never on
an eval node), every 10s:

- **Demand:** sandbox pods in `openhands-runtimes` that have
  `runtimeClassName: sysbox-runc`, no node, no deletion timestamp,
  `PodScheduled=False/Unschedulable`, and were created within
  `BOOTSTRAP_DEMAND_MAX_AGE_SECONDS` (default 1800). Older pods, or pods
  without a UID or creation time, are counted as `stale` and never cause a
  reservation. Read only; sandbox pods are never changed or adopted.
- **Per-pod bound:** each pending pod (by UID) can cause at most
  `BOOTSTRAP_MAX_SEEDS_PER_POD` (default 2) reservations: one retry after a
  TTL expiry or a scale-down. A pod that the pool can never fit therefore
  cannot cycle the pool from zero forever; the log says `not seeding: ...`
  and `exhausted=<n>`. A new sandbox pod (a new UID) gets its own budget. The
  count is in memory, so a bootstrap restart resets it; the age bound still
  applies.
- **Pool state, without Node access:** the installer DaemonSet's
  `desiredNumberScheduled` (0 means no eval node exists at all, verified or
  not) and `numberReady` (at least 1 means a node is verified and labelled).
- **Create** exactly one pod, `openhands-sysbox-capacity/sysbox-capacity-bootstrap`,
  only when demand ≥ 1, `desiredNumberScheduled` is 0 and no reservation
  exists. It runs the runc pause image, selects
  `openhands.dev/sysbox-eval=true` and `kubernetes.azure.com/agentpool=<pool>`,
  and tolerates the dedicated taint. It never selects, sets or fakes the
  readiness label. A rebooting or unverified node therefore never causes
  extra demand.
- **Keep** it while the new node installs and verifies.
- **Delete** it when a node is verified (`numberReady ≥ 1`; the autoscaler
  takes over from the seeded pool), when demand is gone, after
  `BOOTSTRAP_TTL_SECONDS` (default 900; an abandoned or stuck scale-up), or
  when it has failed. Labelled pods under other names are removed only if
  they carry the reservation fingerprint (below). A reservation being deleted
  is not replaced in the same pass. Every delete is a DELETE with a UID
  precondition for the object that was read (`kubectl delete --raw ... -f -`),
  so a pod that replaced it under the same name is never deleted (HTTP 409,
  logged, pass unhealthy). Nothing is deleted without a UID.

**Start-up and restarts:**

- **No reservation exists:** the exact pod is checked first in a server dry
  run as this identity, through policies, Pod Security, quota and webhooks.
  A rejection is printed in full (the HTTP 422 body names the policy rule)
  and the bootstrap exits.
- **Its own reservation exists** (a restart while it was live): it is
  recognised by its label and exact managed shape, including the tolerations
  Kubernetes adds itself. The loop then resumes and cleans it up normally.
- **An old-shape reservation of its own holds the name** (created with
  another pool, another pause image or another selector, for example before
  a configuration change): it is deleted by UID, the bootstrap waits up to
  30s for the name to be free, then runs the server dry run as on a fresh
  start. In the loop, the same pod is deleted by UID and replaced on a later
  pass. "Its own" means the fingerprint every reservation has carried: the
  reservation label and `app.kubernetes.io/name=sysbox-capacity-reservation`,
  no owner references, no runtime class, `automountServiceAccountToken: false`,
  no volumes, the eval-label selector, one container named `pause` running a
  `pause` image, and only the dedicated and Kubernetes-added tolerations.
- **Any other pod holds the name** (unlabelled, owned, another image,
  another runtime, mounted token, volumes, other tolerations): the bootstrap
  refuses and exits, leaving the pod unchanged. A create that races with
  such a pod, or a foreign labelled pod under another name, is reported as
  `NAME COLLISION` and the pass is unhealthy. Resolve it by hand.

**Limits** (each one enforced outside the reconciler as well):

| Limit | Where |
| --- | --- |
| One reservation (name fixed; quota `pods: 2` allows one terminating), 10m CPU / 16Mi | `ResourceQuota sysbox-capacity-bound`, policy name rule |
| runc only, scheduler-placed, only the eval label and agent pool, no affinity | `openhands-sysbox-capacity-reservation` policy |
| Tolerations: the dedicated taint, plus exactly `not-ready`/`unreachable` `NoExecute` and `memory-pressure` `Exists`/`NoSchedule` (Kubernetes adds these itself; the last was seen in a live admin server dry run) | same policy |
| One container, the pinned pause image `mcr.microsoft.com/oss/kubernetes/pause:3.6` (change it in both the policy and `BOOTSTRAP_IMAGE`) | same policy |
| Non-root, no privilege escalation, `RuntimeDefault` seccomp, no host access | Pod Security `restricted` on the namespace |
| Nodes created | the pool's own `max-count`; the bootstrap only adds demand while there are zero eval nodes |
| Scale-from-zero cycles caused by one pod | `BOOTSTRAP_MAX_SEEDS_PER_POD` (2, in memory) and `BOOTSTRAP_DEMAND_MAX_AGE_SECONDS` (1800, from the API) |

Each denial names its rule, so a denied create (HTTP 422) can be
diagnosed from the bootstrap log alone.

**Enable:**

```bash
kubectl get ns openhands-runtimes                     # must exist (the demand Role lives there)
kubectl apply -f aks-install/sysbox-eval/bootstrap-capacity.yaml   # after installer.yaml
kubectl -n openhands-sysbox-eval rollout status deploy/sysbox-capacity-bootstrap --timeout=5m
kubectl -n openhands-sysbox-eval logs deploy/sysbox-capacity-bootstrap | head -3   # "admission ok (server dry run)"
az aks nodepool update --subscription "$SUBSCRIPTION" --resource-group "$RESOURCE_GROUP" \
  --cluster-name "$CLUSTER" --name "$SYSBOX_EVAL_POOL" \
  --enable-cluster-autoscaler --min-count 0 --max-count 2   # operator-owned; finite max
SYSBOX_EVAL_BOOTSTRAP=1 ./aks-install/sysbox-eval/verify-sysbox-eval-autoscale.sh
```

With `SYSBOX_EVAL_BOOTSTRAP=1` the read-only verifier accepts `min-count 0`
and an unseeded pool, but requires the bootstrap Deployment to be available
and the reservation policy present. Without it, the verifier's checks are
unchanged.

**Rollback:** set the pool back to `--min-count 1` (or fixed capacity), then
`kubectl delete -f aks-install/sysbox-eval/bootstrap-capacity.yaml`. Deleting
the namespace removes any reservation. The installer, gate, bind gate and
runtime guard are unaffected.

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

### Live test plan for the runtime guard, bind gate and bootstrap

Record UTC timestamps for every step. Use pod UIDs to match events.

1. **Admission of the reservation (identity and shape).** Apply the
   bootstrap with no demand and no reservation. Its first log line must be
   `reservation admission ok (server dry run)`. That dry run is made by the
   bootstrap's own service account, with the exact pod, so it covers the
   policy, Pod Security, the quota and any webhooks. Expect no pods in
   `openhands-sysbox-capacity`. On a denial, keep the full logged body (it
   names the policy rule), and do not widen the policy beyond the shape it
   names.
2. **Fresh worker verification.** On a new node: the installer log shows
   `installing runtime guard` and `sysbox-runc registered`. On the host
   (`kubectl debug node/<n> -it --image=<debug image> -- chroot /host`):
   - `stat -c '%U %G %a' /usr/local/sbin/openhands-sysbox-runc-guard` gives
     `root root 755`
   - `containerd config dump | grep -A3 'runtimes.sysbox-runc.options'` shows
     the guard as `BinaryName`
   - `cat /run/openhands-sysbox-aks/verified` matches
     `cat /proc/sys/kernel/random/boot_id`, and its `checked` is within 30s
     of `date +%s` (re-run it: the value advances about every 30s)
   - on a re-run of the installer pod (`kubectl -n openhands-sysbox-eval
     delete pod <installer pod on n>`), the log has no `restarting containerd`
     line unless it also names `config unchanged but sysbox-runc not
     registered within 15s`

   Then run the smoke pod (acceptance above).
3. **Real zero-node conversation.** Pool at 0 nodes, `min-count 0`, bootstrap
   applied. Start one unchanged initial conversation with the cold-start
   overlay. Record:
   - the sandbox pod `Unschedulable`
   - `created reservation` in the bootstrap log, and the reservation pod's
     `TriggeredScaleUp` (by UID)
   - node Ready, the installer verified, the label and receipt set
   - `deleted reservation ... a verified eval node exists`
   - the sandbox scheduled on the new node, and the agent ready

   The conversation must leave `WAITING_FOR_SANDBOX` within 600/630/660. In
   the same sandbox, run the Docker build/run and a two-service
   `docker compose up` check.
4. **Bootstrap restart while its reservation is live.** During step 3,
   after `created reservation` and before the node verifies, run
   `kubectl -n openhands-sysbox-eval rollout restart deploy/sysbox-capacity-bootstrap`.
   The new pod must log `existing managed reservation ... resuming
   reconciliation`, must not crash-loop, and must still delete the
   reservation once the node is verified.
5. **Restart while a workload tries to start.** With a verified node and a
   pending smoke pod pinned by the RuntimeClass, reboot the node without
   cordoning (`az vmss restart` on that instance, or `sudo systemctl reboot`
   from the host). For each pod, report which of the three outcomes it saw:
   - **binding held:** a bind-gate denial in its events, with `nodeName`
     empty
   - **start blocked:** guard refusals in `FailedCreatePodSandBox`
   - **residual CNI:** CNI/IPAM errors, distinct from the above

   Also record the first new bootID, when the expiry logged `boot-changed`,
   when the installer re-verified, and when the pod started.
6. **Recovery.** After step 5, without manual action:
   - the guard allows starts again once `verified` names the new boot
   - the registrar relabels with the new receipt
   - the pending pod starts and the smoke test passes
   - the bootstrap creates nothing, because `desiredNumberScheduled` stayed ≥ 1
7. **Guard drift closes the gate.** On a verified node, `chmod 0775
   /usr/local/sbin/openhands-sysbox-runc-guard` from the host. Within 30s the
   installer deletes `verified`, the gate closes and new starts are refused.
   Restore with `rollout restart ds/sysbox-aks-eval`, and confirm the node
   re-verifies.
8. **Stale verification closes the guard.** On a verified node with no
   pending eval pods, from the host run
   `pkill -STOP -f install-sysbox-aks.sh` and record the time. Within about
   90s of the last `checked` value the registrar removes the label and
   receipt, and on the host
   `/usr/local/sbin/openhands-sysbox-runc-guard --root /tmp/guard-probe create --bundle /nonexistent probe`
   prints `openhands-sysbox-runc-guard: refusing 'create'` (before 90s it
   reaches sysbox-runc, which fails on the missing bundle instead). Running
   containers are unaffected. Then `pkill -CONT -f install-sysbox-aks.sh`;
   within 30s `checked` is current again, the probe reaches sysbox-runc
   again, and the node relabels.
9. **Direct node assignment is held.** Write a pod manifest for
   `openhands-runtimes` with `runtimeClassName: sysbox-runc` and
   `spec.nodeName: <eval node>` (the smoke pod with `nodeName` added). Check
   it with `kubectl create --dry-run=server -f <file>`, which stores nothing:
   - after `kubectl cordon <node>` (the registrar removes the label within
     15s), it is denied with `direct node assignment held: Sysbox eval node
     <node> is not verified for its current boot`
   - the same manifest with `runtimeClassName` removed, or in another
     namespace, is admitted
   - after `kubectl uncordon <node>` and relabelling, it is admitted.
10. **Per-pod reservation bound.** With the pool at 0 and the bootstrap
   applied (for this test, `BOOTSTRAP_TTL_SECONDS=120` on the Deployment),
   create one Sysbox pod the pool can never fit (for example a CPU request
   larger than the VM size). Expect at most two `created reservation` lines
   for it, then `not seeding: every pending Sysbox pod already had 2
   reservation(s)` and `exhausted=1`. Delete it; a new, fitting pod is
   seeded normally. Restore the TTL afterwards.
11. **Scale-in and cleanup.** Stop all sandboxes and let the pool return to
   0. Confirm that no reservation remains and the bootstrap stays Ready.

### Offline tests and CI

`scripts/test_aks_sysbox_eval.py` covers these scripts and policies offline.
The `test-scripts` workflow runs it twice:

- `test-scripts` (unprivileged): every test, including the admission-policy
  (CEL) cases, which fail rather than skip if `cel-python` is missing
  (`AKS_SYSBOX_EVAL_REQUIRE_CEL=1`). The root-only cases skip here: the
  root-owned guard install, the receipt chown and the ownership refusals.
- `aks-sysbox-eval-root`: only this file, as root, with `cel-python`. It
  fails if any of its tests is skipped.

Locally, as root and as an unprivileged user:

```bash
uv run --python 3.12 --with pytest --with PyYAML --with cel-python python -m pytest scripts/test_aks_sysbox_eval.py -q -rs
```

## Teardown

1. If the opt-in bootstrap is installed, set the pool back to `--min-count 1`
   (or disable the autoscaler) and
   `kubectl delete -f aks-install/sysbox-eval/bootstrap-capacity.yaml`.
2. Stop any Sysbox sandboxes, and remove `values-sysbox-eval.yaml` and
   `values-sysbox-eval-coldstart.yaml` from the Helm upgrade (see the overlay
   rollback note).
3. `kubectl delete -f aks-install/sysbox-eval/installer.yaml`, plus both
   ConfigMaps. This deletes the RuntimeClass, the bind gate and the registrar.
4. Remove the readiness labels and receipts left behind, so no gate stays
   open (deleting `installer.yaml` also removes the expiry Deployment):

   ```bash
   kubectl label node -l openhands.dev/sysbox-eval node-restriction.kubernetes.io/openhands-sysbox-runtime-
   kubectl annotate node -l openhands.dev/sysbox-eval openhands.dev/sysbox-verified-boot-id-
   ```

5. Delete only the eval pools: `$SYSBOX_EVAL_POOL` and any held pool.

Deleting the DaemonSet does not revert nodes (the managed block and the guard
stay on disk); deleting the pool does.
