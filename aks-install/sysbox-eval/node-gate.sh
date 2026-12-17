#!/usr/bin/env bash
# AKS Sysbox node checks. Runs unprivileged with a projected API token. The
# ValidatingAdmissionPolicies in installer.yaml confine what each identity may
# change.
#
# The readiness label is the scheduling gate: the sysbox-runc RuntimeClass
# and the runtime-api node selector require it. The key uses the
# node-restriction.kubernetes.io/ prefix, which the NodeRestriction admission
# plugin forbids kubelets from setting. A fresh node therefore always starts
# without it, and a pool must never be configured with it.
#
# The label is always paired with a receipt annotation (RECEIPT_KEY) holding
# the bootID it was verified in. Admission requires the receipt to equal the
# node's bootID when the label is set. After a reboot, kubelet can report
# Ready and the handler again before either eval container starts (observed),
# so a mismatched receipt is the signal that the label is stale.
#
#   preflight  (init container) refuse unless this node is in the dedicated
#              Ubuntu 24.04 / containerd 2.x evaluation pool. Nothing privileged
#              runs before this passes.
#   gate       (registrar, on each eval node) label the node only while ALL hold:
#              the host's verified file is fresh (checked within
#              VERIFIED_MAX_AGE_SECONDS) and from this boot (its boot_id
#              equals the host's and the node's bootID), kubelet reports
#              sysbox-runc with user namespaces, the node is not cordoned, and
#              this pass renewed the node's heartbeat Lease. Otherwise remove
#              the label and receipt. Ready only from a fresh read where every
#              condition holds; a rejected or ineffective PATCH never yields Ready.
#   expire     (independent remover; never on an eval node) remove the label
#              and receipt from eval nodes whose receipt is missing, differs
#              from the node's bootID, or whose Lease is missing, from another
#              boot or expired. Each removal is a JSON patch that first tests
#              the receipt it read, so a receipt renewed in between is kept.
#              A pass counts as healthy only if every stale gate it found was
#              removed or is confirmed valid or gone on a fresh read.
#   bootstrap  (opt-in, bootstrap-capacity.yaml; never on an eval node) seed
#              an EMPTY eval pool. The readiness label is dynamic, so the
#              cluster autoscaler cannot scale a zero-node pool for a pod that
#              requires it (observed: a real sandbox pending > 4 min, 0 nodes).
#              It CAN scale for a plain runc pod that selects the pool's
#              durable labels and tolerates its taint (observed 0->1). So, while
#              a sysbox-runc pod in SANDBOX_NAMESPACE is Unschedulable AND the
#              installer DaemonSet schedules on no node (desiredNumberScheduled
#              0: no eval node exists at all, verified or not), it keeps ONE
#              such pause pod, with a fixed name, in CAPACITY_NAMESPACE. It
#              deletes it once a node is verified (DaemonSet numberReady >= 1),
#              when demand is gone, or after BOOTSTRAP_TTL_SECONDS. It never
#              touches nodes, labels or sandbox pods; once seeded, the
#              autoscaler scales out as before. Demand is bounded so a pod the
#              pool can never fit cannot cycle the pool forever: only pods
#              created within BOOTSTRAP_DEMAND_MAX_AGE_SECONDS count, and each
#              pod (by UID) can trigger at most BOOTSTRAP_MAX_SEEDS_PER_POD
#              reservations (in memory; a restart resets it, the age bound
#              does not). Every delete carries a UID precondition. The
#              reservation itself is in the API, so a restart or a second
#              replica converges on the same single pod.
set -euo pipefail
HANDLER=sysbox-runc
READY_VALUE=verified
EVAL_LABEL=openhands.dev/sysbox-eval
RECEIPT_KEY="${RECEIPT_KEY:-openhands.dev/sysbox-verified-boot-id}"
LEASE_LABEL=sysbox-aks-gate-lease
LEASE_DURATION_SECONDS="${LEASE_DURATION_SECONDS:-60}"
VERIFIED_MAX_AGE_SECONDS="${VERIFIED_MAX_AGE_SECONDS:-90}"
VERIFIED="${HOST_RUN_DIR:-/host-run}/verified"
HOST_BOOT_ID_FILE="${HOST_BOOT_ID_FILE:-/proc/sys/kernel/random/boot_id}"
READY="${GATE_READY_FILE:-/tmp/gate-ready}"

SA_DIR="${SA_DIR:-/var/run/secrets/kubernetes.io/serviceaccount}"
KCFG="${GATE_KUBECONFIG:-/tmp/gate-kubeconfig}"

# Explicit in-cluster kubeconfig. kubectl's implicit in-cluster detection was
# observed falling back to http://localhost:8080 in these pods. This file holds
# only references: TLS to the API service, the projected CA, and the projected
# token by path (tokenFile), so rotation keeps working and the token never
# appears in the environment, in argv or in the file. It is written mode 0600
# to the pod's private /tmp emptyDir.
write_kubeconfig() {
  local host="${KUBERNETES_SERVICE_HOST:-}" port="${KUBERNETES_SERVICE_PORT:-443}" server tmp
  [[ "$SA_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || { echo "REFUSED: unsafe SA_DIR" >&2; exit 1; }
  [ -r "$SA_DIR/token" ] && [ -r "$SA_DIR/ca.crt" ] \
    || { echo "REFUSED: projected token or CA missing in $SA_DIR" >&2; exit 1; }
  if [ -n "$host" ]; then
    [[ "$host" =~ ^[A-Za-z0-9.:-]+$ ]] && [[ "$port" =~ ^[0-9]{1,5}$ ]] \
      || { echo "REFUSED: unexpected KUBERNETES_SERVICE_HOST/PORT" >&2; exit 1; }
    [[ "$host" == *:* ]] && host="[$host]"  # IPv6
    server="https://$host:$port"
  else
    server="https://kubernetes.default.svc"
  fi
  tmp="$(umask 077 && mktemp "$KCFG.XXXXXX")"
  printf '%s\n' "apiVersion: v1" "kind: Config" "clusters:" "- name: in-cluster" "  cluster:" \
    "    server: \"$server\"" "    certificate-authority: \"$SA_DIR/ca.crt\"" "users:" \
    "- name: service-account" "  user:" "    tokenFile: \"$SA_DIR/token\"" "contexts:" "- name: in-cluster" \
    "  context:" "    cluster: in-cluster" "    user: service-account" "current-context: in-cluster" > "$tmp"
  mv -f "$tmp" "$KCFG"
}
k() { kubectl --kubeconfig="$KCFG" --request-timeout="${KUBECTL_TIMEOUT:-10s}" "$@"; }
node_json() { k get node "$NODE_NAME" -o json; }
# JSON Pointer escaping for label and annotation keys.
ptr() { local s="${1//\~/~0}"; echo "${s//\//~1}"; }

preflight() {
  local n
  case "$EXPECTED_POOL" in
    platform|sandbox) echo "REFUSED: '$EXPECTED_POOL' is a baseline pool, not an evaluation pool" >&2; exit 1 ;;
  esac
  n="$(node_json)"
  if ! jq -e --arg pool "$EXPECTED_POOL" --arg dk "$DEDICATED_TAINT_KEY" '
      .metadata.labels["kubernetes.azure.com/agentpool"] == $pool
      and .metadata.labels["openhands.dev/sysbox-eval"] == "true"
      and ((.metadata.labels["kubernetes.azure.com/os-sku"] // "") | startswith("Ubuntu"))
      and (.status.nodeInfo.osImage | startswith("Ubuntu 24.04"))
      and (.status.nodeInfo.containerRuntimeVersion | startswith("containerd://2."))
      and ([.spec.taints[]? | select(.key == $dk and .effect == "NoSchedule")] | length == 1)
    ' <<<"$n" >/dev/null; then
    echo "REFUSED: $NODE_NAME is not a dedicated Sysbox evaluation node" >&2
    jq '{pool: .metadata.labels["kubernetes.azure.com/agentpool"], osSku: .metadata.labels["kubernetes.azure.com/os-sku"],
         evalLabel: .metadata.labels["openhands.dev/sysbox-eval"], osImage: .status.nodeInfo.osImage,
         runtime: .status.nodeInfo.containerRuntimeVersion, taintKeys: [.spec.taints[]?.key]}' <<<"$n" >&2
    exit 1
  fi
  echo "preflight ok: $NODE_NAME in pool $EXPECTED_POOL"
}

boot_of() { jq -r '.status.nodeInfo.bootID // ""' <<<"$1"; }
registered() {
  jq -e --arg h "$HANDLER" \
    '[.status.runtimeHandlers[]? | select(.name == $h and .features.userNamespaces == true)] | length == 1' \
    <<<"$1" >/dev/null
}
cordoned() { jq -e '.spec.unschedulable == true' <<<"$1" >/dev/null; }
# Label set AND receipt equal to the node's current bootID.
labeled() {
  jq -e --arg k "$READY_LABEL_KEY" --arg v "$READY_VALUE" --arg r "$RECEIPT_KEY" '
    .metadata.labels[$k] == $v and (.metadata.annotations[$r] // "") != ""
    and .metadata.annotations[$r] == .status.nodeInfo.bootID' <<<"$1" >/dev/null
}
present() {
  jq -e --arg k "$READY_LABEL_KEY" --arg r "$RECEIPT_KEY" \
    '((.metadata.labels // {}) | has($k)) or ((.metadata.annotations // {}) | has($r))' <<<"$1" >/dev/null
}
field() { local w; for w in $2; do case "$w" in "$1="*) echo "${w#*=}"; return 0 ;; esac; done; }

# Host evidence from this boot, re-checked recently by the installer.
host_fresh() {
  local v boot checked now host_boot node_boot
  [ -f "$VERIFIED" ] || return 1
  v="$(cat "$VERIFIED" 2>/dev/null)" || return 1
  boot="$(field boot_id "$v")"; checked="$(field checked "$v")"
  host_boot="$(cat "$HOST_BOOT_ID_FILE" 2>/dev/null)" || return 1
  node_boot="$(boot_of "$1")"
  [ -n "$boot" ] && [ "$boot" = "$host_boot" ] && [ "$boot" = "$node_boot" ] || return 1
  [[ "$checked" =~ ^[0-9]+$ ]] || return 1
  now="$(date +%s)"
  [ $((now - checked)) -le "$VERIFIED_MAX_AGE_SECONDS" ] && [ "$checked" -le $((now + 5)) ]
}
verified_on() { host_fresh "$1" && registered "$1" && ! cordoned "$1"; }

# One server-side apply renews the heartbeat and binds it to this boot.
renew_lease() {
  local boot uid now
  boot="$(boot_of "$1")"; uid="$(jq -r .metadata.uid <<<"$1")"
  now="$(date -u +%Y-%m-%dT%H:%M:%S.000000Z)"
  jq -n --arg name "sysbox-gate-$NODE_NAME" --arg ns "$LEASE_NAMESPACE" --arg node "$NODE_NAME" --arg uid "$uid" \
    --arg r "$RECEIPT_KEY" --arg boot "$boot" --arg now "$now" --arg lbl "$LEASE_LABEL" \
    --argjson dur "$LEASE_DURATION_SECONDS" '{
      apiVersion: "coordination.k8s.io/v1", kind: "Lease",
      metadata: {name: $name, namespace: $ns, labels: {"app.kubernetes.io/name": $lbl},
                 annotations: {($r): $boot},
                 ownerReferences: [{apiVersion: "v1", kind: "Node", name: $node, uid: $uid}]},
      spec: {holderIdentity: $node, leaseDurationSeconds: $dur, renewTime: $now}}' \
    | k apply --server-side --field-manager=sysbox-node-gate --force-conflicts -f - >/dev/null
}

# Apply one node change; report a rejection on stderr. The caller re-reads the
# node before deciding readiness, so a PATCH's exit status is never trusted
# on its own.
patch_node() {
  local what="$1" body="$2" out
  if out="$(k patch node "$NODE_NAME" --type merge -p "$body" 2>&1)"; then
    echo "gate patch accepted: $what"
  else
    echo "gate patch REJECTED ($what): $out" >&2
  fi
}
open_gate() {
  patch_node "set $READY_LABEL_KEY with receipt $(boot_of "$1")" "$(jq -cn --arg k "$READY_LABEL_KEY" \
    --arg v "$READY_VALUE" --arg r "$RECEIPT_KEY" --arg b "$(boot_of "$1")" \
    '{metadata: {labels: {($k): $v}, annotations: {($r): $b}}}')"
}
close_gate() {
  patch_node "remove $READY_LABEL_KEY and receipt" "$(jq -cn --arg k "$READY_LABEL_KEY" --arg r "$RECEIPT_KEY" \
    '{metadata: {labels: {($k): null}, annotations: {($r): null}}}')"
}

gate_once() {
  local n renewed=false
  if ! n="$(node_json)"; then rm -f "$READY"; echo "cannot read node; not ready" >&2; return; fi
  if verified_on "$n"; then
    # Heartbeat first: the remover never sees this label without a live Lease.
    if renew_lease "$n"; then
      renewed=true
      labeled "$n" || open_gate "$n"
    else
      rm -f "$READY"; echo "heartbeat renewal failed; not opening the gate" >&2
    fi
  else
    rm -f "$READY"
    if present "$n"; then close_gate; fi
  fi
  # Ready only from a fresh read where every condition holds.
  if $renewed && n="$(node_json)" && verified_on "$n" && labeled "$n"; then
    : > "$READY"
  else
    rm -f "$READY"
    if [ -n "${n:-}" ] && ! verified_on "$n" && present "$n"; then
      echo "CRITICAL: $NODE_NAME is unverified but still carries $READY_LABEL_KEY or its receipt; remove them manually" >&2
    fi
  fi
}

# Lines "node reason receipt" for every labelled eval node that must lose it.
# Nodes are read before Leases: the registrar renews its Lease before it
# labels, so any label in the node list already has its Lease.
stale_gates() {
  local nodes="$1" leases="$2"
  jq -r --argjson leases "$leases" --arg k "$READY_LABEL_KEY" --arg r "$RECEIPT_KEY" \
      --argjson now "$(date +%s)" '
    ($leases.items | map({key: (.spec.holderIdentity // ""), value: .}) | from_entries) as $L
    | .items[] | select((.metadata.labels // {}) | has($k))
    | (.metadata.annotations[$r] // "") as $rcpt | $L[.metadata.name] as $l
    | (if $rcpt == "" then "no-receipt"
       elif $rcpt != (.status.nodeInfo.bootID // "") then "boot-changed"
       elif $l == null then "no-heartbeat"
       elif ($l.metadata.annotations[$r] // "") != $rcpt then "heartbeat-from-another-boot"
       elif ($l.spec.renewTime // "") == "" then "no-heartbeat"
       elif (($l.spec.renewTime | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601)
             + ($l.spec.leaseDurationSeconds // 0)) < $now then "heartbeat-expired"
       else empty end) as $why
    | "\(.metadata.name) \($why) \(if $rcpt == "" then "-" else $rcpt end)"' <<<"$nodes"
}

# Fresh "node reason receipt" for one node, empty if its gate is now valid or
# gone (including a deleted node). Nonzero only if it cannot be read or evaluated.
recheck() {
  local node leases
  node="$(k get node "$1" -o json --ignore-not-found)" || return 1
  [ -n "$node" ] || return 0
  leases="$(k -n "$LEASE_NAMESPACE" get leases -l "app.kubernetes.io/name=$LEASE_LABEL" -o json)" || return 1
  stale_gates "$(jq -c '{items: [.]}' <<<"$node")" "$leases"
}

removal_ops() {  # receipt or "-"
  if [ "$1" = - ]; then
    jq -cn --arg l "/metadata/labels/$(ptr "$READY_LABEL_KEY")" --arg v "$READY_VALUE" \
      '[{op: "test", path: $l, value: $v}, {op: "remove", path: $l}]'
  else
    jq -cn --arg l "/metadata/labels/$(ptr "$READY_LABEL_KEY")" \
      --arg a "/metadata/annotations/$(ptr "$RECEIPT_KEY")" --arg rc "$1" \
      '[{op: "test", path: $a, value: $rc}, {op: "remove", path: $l}, {op: "remove", path: $a}]'
  fi
}

# Nonzero (so the pass is not recorded as healthy) when the lists cannot be
# read or evaluated, or a stale gate is confirmed still in place after a
# removal attempt (for example a persistent policy denial). A removal that
# loses a compare-and-swap race to a fresh, valid gate is normal.
expire_once() {
  local nodes leases stale line name why rcpt ops failed=0
  nodes="$(k get nodes -l "$EVAL_LABEL=true" -o json)" || { echo "cannot list nodes" >&2; return 1; }
  leases="$(k -n "$LEASE_NAMESPACE" get leases -l "app.kubernetes.io/name=$LEASE_LABEL" -o json)" \
    || { echo "cannot list leases" >&2; return 1; }
  stale="$(stale_gates "$nodes" "$leases")" || { echo "cannot evaluate gates" >&2; return 1; }
  # fd 3, so no command in the loop can consume the list.
  while read -r -u 3 name why rcpt; do
    [ -n "$name" ] || continue
    case "$why" in
      no-heartbeat|heartbeat-expired|heartbeat-from-another-boot)
        # The receipt test does not cover a same-boot Lease renewal, so re-read
        # just before removing. This narrows that race; it does not close it.
        if ! line="$(recheck "$name")"; then echo "cannot recheck $name" >&2; failed=1; continue; fi
        if [ -z "$line" ]; then echo "gate on $name renewed or removed before expiry; kept"; continue; fi
        read -r name why rcpt <<<"$line" ;;
    esac
    ops="$(removal_ops "$rcpt")"
    if k patch node "$name" --type json -p "$ops" >/dev/null 2>&1; then
      echo "expired gate on $name: $why"
      continue
    fi
    if ! line="$(recheck "$name")"; then
      echo "UNRESOLVED: removal on $name ($why) failed and the node cannot be re-read" >&2; failed=1
    elif [ -n "$line" ]; then
      echo "UNRESOLVED: stale gate on $name ($why) is still in place; the removal was denied or failed" >&2; failed=1
    else
      echo "gate on $name changed concurrently and is now valid or gone; kept"
    fi
  done 3<<<"$stale"
  return "$failed"
}

loop() {
  local i=0
  while true; do
    "$1"
    i=$((i + 1))
    if [ -n "${GATE_MAX_ITERATIONS:-}" ] && [ "$i" -ge "$GATE_MAX_ITERATIONS" ]; then return 0; fi
    sleep "$2"
  done
}
expire_pass() {
  # Health: the time of the last complete pass, for the probes.
  if expire_once; then date +%s > "$READY"; fi
}

# --- bootstrap --------------------------------------------------------------
RESERVATION_NAME=sysbox-capacity-bootstrap
RESERVATION_LABEL=openhands.dev/sysbox-capacity-reservation
declare -A SEEDS=()  # demand pod UID -> reservations created while it was pending

# Sandbox pods that want Sysbox and that the scheduler has given up on for
# now, one "uid age_seconds" line each. Read-only; the pods are never
# modified. A pod without a UID or a readable creationTimestamp is reported
# with age -1 (never fresh).
demand_pods() {  # pods_json now
  jq -r --argjson now "$2" '.items[] | select(.spec.runtimeClassName == "sysbox-runc")
       | select((.spec.nodeName // "") == "" and .metadata.deletionTimestamp == null)
       | select(any(.status.conditions[]?; .type == "PodScheduled" and .status == "False"
                    and .reason == "Unschedulable"))
       | ((.metadata.uid // "") | if . == "" then "-" else . end) + " " +
         ((try ($now - (.metadata.creationTimestamp | fromdateiso8601)) catch (-1)) | tostring)' <<<"$1"
}

reservation_json() {
  jq -cn --arg name "$RESERVATION_NAME" --arg ns "$CAPACITY_NAMESPACE" --arg lbl "$RESERVATION_LABEL" \
    --arg pool "$EXPECTED_POOL" --arg image "$BOOTSTRAP_IMAGE" --arg taint "$DEDICATED_TAINT_KEY" '{
    apiVersion: "v1", kind: "Pod",
    metadata: {name: $name, namespace: $ns,
               labels: {($lbl): "true", "app.kubernetes.io/name": "sysbox-capacity-reservation"},
               annotations: {"cluster-autoscaler.kubernetes.io/safe-to-evict": "true"}},
    spec: {
      automountServiceAccountToken: false, enableServiceLinks: false, terminationGracePeriodSeconds: 0,
      nodeSelector: {($taint): "true", "kubernetes.azure.com/agentpool": $pool},
      tolerations: [{key: $taint, operator: "Equal", value: "true", effect: "NoSchedule"}],
      securityContext: {runAsNonRoot: true, runAsUser: 65535, runAsGroup: 65535,
                        seccompProfile: {type: "RuntimeDefault"}},
      containers: [{name: "pause", image: $image,
                    resources: {requests: {cpu: "10m", memory: "16Mi"}, limits: {cpu: "10m", memory: "16Mi"}},
                    securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true,
                                      capabilities: {drop: ["ALL"]}}}]}}'
}

# The pod named RESERVATION_NAME in CAPACITY_NAMESPACE, or empty if there is
# none. Read with list (the only read verb this identity has there).
named_reservation() {
  local out
  out="$(k -n "$CAPACITY_NAMESPACE" get pods --field-selector "metadata.name=$RESERVATION_NAME" -o json)" || return 1
  jq -ce --arg n "$RESERVATION_NAME" '[.items[] | select(.metadata.name == $n)] | if length == 0 then {} else .[0] end' \
    <<<"$out" || return 1
}
# Ownership fingerprint, independent of pool, image and toleration details:
# what every reservation this bootstrap has ever created looks like, and what
# no workload would. Only a pod with it may be deleted when it is not exactly
# the current managed shape (a reservation left by an earlier configuration,
# or under a stray name). Anything else is foreign and is never touched.
is_reservation_shaped() {
  jq -e --arg lbl "$RESERVATION_LABEL" --arg taint "$DEDICATED_TAINT_KEY" '
    (.metadata.labels[$lbl] // "") == "true"
    and (.metadata.labels["app.kubernetes.io/name"] // "") == "sysbox-capacity-reservation"
    and ((.metadata.ownerReferences // []) | length == 0)
    and ((.spec.runtimeClassName // "") == "")
    and .spec.automountServiceAccountToken == false
    and ((.spec.nodeSelector // {})[$taint] // "") == "true"
    and ((.spec.containers // []) | length == 1 and .[0].name == "pause"
         and ((.[0].image // "") | test("^([a-z0-9.-]+(:[0-9]+)?/)?([a-z0-9._-]+/)*pause(:[A-Za-z0-9._-]+)?(@sha256:[0-9a-f]{64})?$")))
    and all(.spec.tolerations[]?; ((.key // "") | IN($taint, "node.kubernetes.io/not-ready",
        "node.kubernetes.io/unreachable", "node.kubernetes.io/memory-pressure")))
    and ((.spec.initContainers // []) | length == 0)
    and ((.spec.ephemeralContainers // []) | length == 0)
    and ((.spec.volumes // []) | length == 0)
  ' <<<"$1" >/dev/null
}
# True only for a pod with the managed label and exactly the managed shape:
# selector, the dedicated toleration (plus those Kubernetes adds itself, as
# the reservation policy allows), the pinned image as its only container, and
# no runtime class. Anything else
# under the fixed name is foreign or from another configuration.
is_managed() {
  local want="$1" have="$2"
  is_reservation_shaped "$have" || return 1
  jq -e --argjson w "$want" --arg lbl "$RESERVATION_LABEL" '
    (.metadata.labels[$lbl] // "") == "true"
    and (.spec.nodeSelector // {}) == $w.spec.nodeSelector
    and ((.spec.runtimeClassName // "") == "")
    and ((.spec.containers // []) | length == 1 and .[0].image == $w.spec.containers[0].image)
    and ((.spec.initContainers // []) | length == 0)
    and any(.spec.tolerations[]?; . == $w.spec.tolerations[0])
    and all(.spec.tolerations[]?; . == $w.spec.tolerations[0]
        or (((.key // "") | IN("node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable"))
            and .effect == "NoExecute")
        or (.key == "node.kubernetes.io/memory-pressure" and .operator == "Exists"
            and .effect == "NoSchedule" and (.value // "") == ""))
  ' <<<"$have" >/dev/null
}

# Start-up. With no reservation, check the exact pod, as this identity,
# through every admission stage (policies, Pod Security, quota, webhooks) in
# a server dry run that stores nothing; a rejection is printed in full and
# stops the bootstrap. A reservation that already exists (a restart while it
# was live) was admitted when it was created: if it is exactly the managed
# one, carry on and let the loop keep or clean it up. A pod with that name in
# any other shape is never adopted or deleted; refuse.
admission_check() {
  local out want existing
  want="$(reservation_json)"
  existing="$(named_reservation)" || { echo "REFUSED: cannot read $CAPACITY_NAMESPACE/$RESERVATION_NAME" >&2; exit 1; }
  if [ "$existing" != "{}" ]; then
    if is_managed "$want" "$existing"; then
      echo "existing managed reservation $CAPACITY_NAMESPACE/$RESERVATION_NAME found at start; resuming reconciliation"
      return 0
    fi
    if ! is_reservation_shaped "$existing"; then
      echo "REFUSED: $CAPACITY_NAMESPACE/$RESERVATION_NAME exists but is not a reservation this bootstrap created" \
        "(foreign shape or owner); it was not changed. Inspect and delete it by hand." >&2
      exit 1
    fi
    # Ours, from an earlier pool, image or shape (or already being deleted):
    # delete exactly that object (UID precondition), wait for the name to be
    # free, then check the current shape in a dry run like a fresh start.
    if jq -e '.metadata.deletionTimestamp == null' <<<"$existing" >/dev/null; then
      delete_reservation "$RESERVATION_NAME" "$(jq -r '.metadata.uid // ""' <<<"$existing")" \
        "old-shape reservation from an earlier configuration; replacing" || exit 1
    fi
    wait_name_free || { echo "REFUSED: $CAPACITY_NAMESPACE/$RESERVATION_NAME still exists after deletion; retrying on restart" >&2; exit 1; }
  fi
  if out="$(k create --dry-run=server -o name -f - <<<"$want" 2>&1)"; then
    echo "reservation admission ok (server dry run): $out"
  else
    echo "REFUSED: the API server rejected the reservation in a server dry run; nothing was created:" >&2
    echo "$out" >&2
    exit 1
  fi
}

create_reservation() {
  local out want existing
  want="$(reservation_json)"
  if out="$(k create -o name -f - <<<"$want" 2>&1)"; then
    echo "created reservation $CAPACITY_NAMESPACE/$RESERVATION_NAME (zero eval nodes, pending Sysbox demand)"
  elif grep -q AlreadyExists <<<"$out"; then
    # Someone created it between our list and our create. Healthy only if it
    # is our managed reservation (a concurrent replica); never adopt another.
    if existing="$(named_reservation)" && [ "$existing" != "{}" ] && is_managed "$want" "$existing"; then
      echo "reservation already exists (concurrent replica or restart); kept"
    else
      echo "NAME COLLISION: $CAPACITY_NAMESPACE/$RESERVATION_NAME exists and is not the managed reservation; not adopted" >&2
      return 1
    fi
  else
    echo "reservation create FAILED; response: $out" >&2
    return 1
  fi
}

# Delete exactly the object that was read: the API refuses (409) if the name
# now belongs to a different pod. Gone already counts as deleted.
delete_reservation() {  # name uid reason
  local out
  [[ "$2" =~ ^[0-9a-f-]{8,64}$ ]] || { echo "cannot delete $CAPACITY_NAMESPACE/$1 ($3): no valid UID was read; left unchanged" >&2; return 1; }
  if out="$(k delete --raw "/api/v1/namespaces/$CAPACITY_NAMESPACE/pods/$1" -f - 2>&1 >/dev/null \
        <<<"{\"kind\":\"DeleteOptions\",\"apiVersion\":\"v1\",\"preconditions\":{\"uid\":\"$2\"}}")"; then
    echo "deleted reservation $CAPACITY_NAMESPACE/$1 uid=$2: $3"
  elif grep -qi 'NotFound\|not found' <<<"$out"; then
    echo "reservation $CAPACITY_NAMESPACE/$1 uid=$2 already gone ($3)"
  else
    echo "cannot delete reservation $CAPACITY_NAMESPACE/$1 uid=$2 ($3); response: $out" >&2
    return 1
  fi
}
wait_name_free() {
  local i existing
  for i in $(seq 1 "${BOOTSTRAP_DELETE_WAIT_SECONDS:-30}"); do
    existing="$(named_reservation)" || return 1
    [ "$existing" != "{}" ] || return 0
    sleep 1
  done
  return 1
}

bootstrap_once() {
  local pods ds res list demand desired ready name uid age phase deleting live=0 failed=0 now named collision=0
  local dlist fresh=() stale=0 eligible=0 u a item shaped
  # Read everything first; on any read error act on nothing.
  pods="$(k -n "$SANDBOX_NAMESPACE" get pods --field-selector=status.phase=Pending -o json)" \
    || { echo "cannot list pods in $SANDBOX_NAMESPACE" >&2; return 1; }
  ds="$(k -n "$INSTALLER_NAMESPACE" get daemonset "$INSTALLER_DAEMONSET" -o json)" \
    || { echo "cannot read daemonset $INSTALLER_NAMESPACE/$INSTALLER_DAEMONSET" >&2; return 1; }
  res="$(k -n "$CAPACITY_NAMESPACE" get pods -l "$RESERVATION_LABEL=true" -o json)" \
    || { echo "cannot list reservations in $CAPACITY_NAMESPACE" >&2; return 1; }
  now="$(date +%s)"
  dlist="$(demand_pods "$pods" "$now")" && desired="$(jq -e '.status.desiredNumberScheduled // 0' <<<"$ds")" \
    && ready="$(jq -e '.status.numberReady // 0' <<<"$ds")" \
    || { echo "cannot evaluate demand or installer status" >&2; return 1; }
  list="$(jq -r '.items[] | "\(.metadata.name) \(.metadata.uid // "-") \(.metadata.creationTimestamp | fromdateiso8601) \(.status.phase // "Pending") \(.metadata.deletionTimestamp != null)"' <<<"$res")" \
    || { echo "cannot evaluate reservations" >&2; return 1; }
  # Fresh demand only; each pod has a bounded number of reservations.
  while read -r u a; do
    [ -n "$u" ] || continue
    if [ "$u" != - ] && [ "$a" -ge 0 ] && [ "$a" -le "$BOOTSTRAP_DEMAND_MAX_AGE_SECONDS" ]; then
      fresh+=("$u")
      [ "${SEEDS[$u]:-0}" -ge "$BOOTSTRAP_MAX_SEEDS_PER_POD" ] || eligible=$((eligible + 1))
    else
      stale=$((stale + 1))
    fi
  done <<<"$dlist"
  demand=${#fresh[@]}
  for u in "${!SEEDS[@]}"; do  # forget pods that are no longer pending
    [[ " ${fresh[*]} " == *" $u "* ]] || unset "SEEDS[$u]"
  done
  named="$(jq -c --arg n "$RESERVATION_NAME" '[.items[] | select(.metadata.name == $n)][0] // {}' <<<"$res")" \
    || { echo "cannot evaluate reservations" >&2; return 1; }
  if [ "$named" != "{}" ] && ! is_managed "$(reservation_json)" "$named"; then collision=1; fi
  # fd 3, so no command in the loop can consume the list.
  while read -r -u 3 name uid age phase deleting; do
    [ -n "$name" ] || continue
    [ "$deleting" = false ] || continue
    if [ "$name" != "$RESERVATION_NAME" ] || [ "$collision" = 1 ]; then
      # Not exactly the managed reservation. Delete it only if it carries the
      # ownership fingerprint (an old-shape or stray reservation of ours).
      item="$(jq -c --arg n "$name" '[.items[] | select(.metadata.name == $n)][0]' <<<"$res")"
      if is_reservation_shaped "$item"; then
        if [ "$name" = "$RESERVATION_NAME" ]; then
          delete_reservation "$name" "$uid" "old-shape reservation from an earlier configuration; replacing" || failed=1
        else
          delete_reservation "$name" "$uid" "not the managed name" || failed=1
        fi
      else
        echo "NAME COLLISION: $CAPACITY_NAMESPACE/$name carries the reservation label but is not a reservation this bootstrap created; left unchanged" >&2
        failed=1
      fi
    elif [ "$phase" = Succeeded ] || [ "$phase" = Failed ]; then delete_reservation "$name" "$uid" "phase $phase" || failed=1
    elif [ "$ready" -ge 1 ]; then delete_reservation "$name" "$uid" "a verified eval node exists; the autoscaler takes over" || failed=1
    elif [ "$demand" -eq 0 ]; then delete_reservation "$name" "$uid" "no pending Sysbox demand within ${BOOTSTRAP_DEMAND_MAX_AGE_SECONDS}s" || failed=1
    elif [ $((now - age)) -gt "$BOOTSTRAP_TTL_SECONDS" ]; then delete_reservation "$name" "$uid" "older than ${BOOTSTRAP_TTL_SECONDS}s (abandoned or scale-up stuck)" || failed=1
    else live=1
    fi
  done 3<<<"$list"
  # A reservation being deleted this pass is not replaced until the next pass.
  if [ "$live" -eq 0 ] && [ "$demand" -ge 1 ] && [ "$desired" -eq 0 ] && [ "$ready" -eq 0 ] \
      && ! jq -e '.items | length > 0' <<<"$res" >/dev/null; then
    if [ "$eligible" -eq 0 ]; then
      echo "not seeding: every pending Sysbox pod already had $BOOTSTRAP_MAX_SEEDS_PER_POD reservation(s); a new pod will be seeded again"
    elif create_reservation; then
      for u in "${fresh[@]}"; do SEEDS[$u]=$(( ${SEEDS[$u]:-0} + 1 )); done
    else
      failed=1
    fi
  fi
  echo "bootstrap pass: demand=$demand stale=$stale exhausted=$((demand - eligible)) installer_desired=$desired installer_ready=$ready reservation=$live"
  return "$failed"
}
bootstrap_pass() {
  if bootstrap_once; then date +%s > "$READY"; fi
}

case "${1:-}" in preflight|gate|expire|bootstrap) write_kubeconfig ;; esac
case "${1:-}" in
  preflight) : "${NODE_NAME:?}" "${EXPECTED_POOL:?}" "${DEDICATED_TAINT_KEY:?}"; preflight ;;
  gate) : "${NODE_NAME:?}" "${READY_LABEL_KEY:?}" "${LEASE_NAMESPACE:?}"; loop gate_once "${GATE_INTERVAL_SECONDS:-15}" ;;
  expire) : "${READY_LABEL_KEY:?}" "${LEASE_NAMESPACE:?}"; loop expire_pass "${EXPIRE_INTERVAL_SECONDS:-5}" ;;
  bootstrap)
    : "${EXPECTED_POOL:?}" "${DEDICATED_TAINT_KEY:?}" "${SANDBOX_NAMESPACE:?}" "${CAPACITY_NAMESPACE:?}"
    : "${INSTALLER_NAMESPACE:?}" "${INSTALLER_DAEMONSET:?}" "${BOOTSTRAP_IMAGE:?}"
    BOOTSTRAP_TTL_SECONDS="${BOOTSTRAP_TTL_SECONDS:-900}"
    BOOTSTRAP_DEMAND_MAX_AGE_SECONDS="${BOOTSTRAP_DEMAND_MAX_AGE_SECONDS:-1800}"
    BOOTSTRAP_MAX_SEEDS_PER_POD="${BOOTSTRAP_MAX_SEEDS_PER_POD:-2}"
    [[ "$EXPECTED_POOL" =~ ^[a-z][a-z0-9]{0,11}$ ]] || { echo "REFUSED: invalid pool name" >&2; exit 1; }
    case "$EXPECTED_POOL" in platform|sandbox) echo "REFUSED: '$EXPECTED_POOL' is a baseline pool" >&2; exit 1 ;; esac
    [[ "$BOOTSTRAP_TTL_SECONDS" =~ ^[1-9][0-9]{1,4}$ ]] || { echo "REFUSED: BOOTSTRAP_TTL_SECONDS must be 10-99999" >&2; exit 1; }
    [[ "$BOOTSTRAP_DEMAND_MAX_AGE_SECONDS" =~ ^[1-9][0-9]{1,5}$ ]] \
      || { echo "REFUSED: BOOTSTRAP_DEMAND_MAX_AGE_SECONDS must be 10-999999" >&2; exit 1; }
    [[ "$BOOTSTRAP_MAX_SEEDS_PER_POD" =~ ^[1-9]$ ]] || { echo "REFUSED: BOOTSTRAP_MAX_SEEDS_PER_POD must be 1-9" >&2; exit 1; }
    [ "$CAPACITY_NAMESPACE" != "$SANDBOX_NAMESPACE" ] || { echo "REFUSED: reservations need their own namespace" >&2; exit 1; }
    admission_check
    loop bootstrap_pass "${BOOTSTRAP_INTERVAL_SECONDS:-10}" ;;
  *) echo "usage: $0 preflight|gate|expire|bootstrap" >&2; exit 2 ;;
esac
