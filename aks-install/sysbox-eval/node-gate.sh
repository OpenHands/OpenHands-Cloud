#!/usr/bin/env bash
# Evaluation only. Runs unprivileged with a projected API token. The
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

case "${1:-}" in preflight|gate|expire) write_kubeconfig ;; esac
case "${1:-}" in
  preflight) : "${NODE_NAME:?}" "${EXPECTED_POOL:?}" "${DEDICATED_TAINT_KEY:?}"; preflight ;;
  gate) : "${NODE_NAME:?}" "${READY_LABEL_KEY:?}" "${LEASE_NAMESPACE:?}"; loop gate_once "${GATE_INTERVAL_SECONDS:-15}" ;;
  expire) : "${READY_LABEL_KEY:?}" "${LEASE_NAMESPACE:?}"; loop expire_pass "${EXPIRE_INTERVAL_SECONDS:-5}" ;;
  *) echo "usage: $0 preflight|gate|expire" >&2; exit 2 ;;
esac
