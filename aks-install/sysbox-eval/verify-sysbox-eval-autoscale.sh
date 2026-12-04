#!/usr/bin/env bash
set -euo pipefail

# Evaluation only. READ-ONLY. Checks that an existing Sysbox eval pool is in
# the one autoscaled shape that has been observed to work: a seeded,
# steady-state pool with at least one verified node and a finite max-count.
# The RuntimeClass readiness-label gate must still be intact. It changes
# nothing in Azure or Kubernetes.
#
# Prerequisites (Linux or macOS): bash, python3 (standard library only),
# jq >= 1.6, az logged in to SUBSCRIPTION, and kubectl. GNU coreutils
# `timeout` is not needed. Every call is bounded: az by python3 after
# AZ_TIMEOUT_SECONDS (default 60), kubectl by --request-timeout=30s.
#
# Optionally pass SANDBOX_POD (a pod in SANDBOX_NAMESPACE, default
# openhands-runtimes) to print the autoscaler and scheduler events for that
# pod, keyed by its UID.
#
# This does not prove scale-up from zero nodes, and it does not prove that
# every cluster-autoscaler configuration works (README.md, "Autoscaling").
: "${SUBSCRIPTION:?set SUBSCRIPTION}" "${RESOURCE_GROUP:?set RESOURCE_GROUP}"
: "${CLUSTER:?set CLUSTER}" "${KUBECONFIG:?set KUBECONFIG}" "${SYSBOX_EVAL_POOL:?set SYSBOX_EVAL_POOL}"
pool="$SYSBOX_EVAL_POOL"
ns="${SANDBOX_NAMESPACE:-openhands-runtimes}"
az_timeout="${AZ_TIMEOUT_SECONDS:-60}"
eval_key=openhands.dev/sysbox-eval
ready_key=node-restriction.kubernetes.io/openhands-sysbox-runtime
k=(kubectl --request-timeout=30s)
fails=0
fail() { echo "FAIL: $*" >&2; fails=$((fails + 1)); }
ok() { echo "ok: $*"; }
# Portable time limit: runs the command in its own process group and kills the
# whole group (az is a wrapper around python) on timeout. Exit 124, like timeout(1).
bounded() {
  python3 -I -c '
import os, signal, subprocess, sys
try:
    proc = subprocess.Popen(sys.argv[2:], start_new_session=True)
except OSError as exc:
    sys.stderr.write("cannot run %s: %s\n" % (sys.argv[2], exc))
    sys.exit(127)
try:
    sys.exit(proc.wait(timeout=float(sys.argv[1])))
except subprocess.TimeoutExpired:
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    sys.stderr.write("timed out after %ss: %s\n" % (sys.argv[1], sys.argv[2]))
    sys.exit(124)
' "$@"
}

[[ "$az_timeout" =~ ^[1-9][0-9]{0,3}$ ]] || { echo "REFUSED: AZ_TIMEOUT_SECONDS must be 1-9999" >&2; exit 2; }
command -v python3 >/dev/null || { echo "REFUSED: python3 is required" >&2; exit 2; }
[[ "$pool" =~ ^[a-z][a-z0-9]{0,11}$ ]] || { echo "REFUSED: invalid pool name '$pool'" >&2; exit 2; }
case "$pool" in platform|sandbox) echo "REFUSED: '$pool' is a baseline pool" >&2; exit 2;; esac

ap="$(bounded "$az_timeout" az aks nodepool show --subscription "$SUBSCRIPTION" --resource-group "$RESOURCE_GROUP" \
  --cluster-name "$CLUSTER" --name "$pool" -o json)"
jq -e '.mode == "User" and .osSku == "Ubuntu"' <<<"$ap" >/dev/null \
  && ok "User pool on Ubuntu" || fail "pool must be mode User with osSku Ubuntu"
jq -e '.enableAutoScaling == true' <<<"$ap" >/dev/null \
  && ok "cluster autoscaler enabled" || fail "cluster autoscaler is not enabled on '$pool'"
jq -e '(.minCount | type) == "number" and (.maxCount | type) == "number"
    and .minCount >= 1 and .maxCount > .minCount' <<<"$ap" >/dev/null \
  && ok "bounds min=$(jq -r .minCount <<<"$ap") max=$(jq -r .maxCount <<<"$ap")" \
  || fail "need minCount >= 1 and a finite maxCount > minCount (got $(jq -c '{minCount, maxCount}' <<<"$ap"))"
jq -e --arg k "$eval_key" '(.nodeLabels // {})[$k] == "true"' <<<"$ap" >/dev/null \
  && ok "pool label $eval_key=true" || fail "pool lacks label $eval_key=true"
jq -e --arg k "$ready_key" '(.nodeLabels // {}) | has($k) | not' <<<"$ap" >/dev/null \
  && ok "readiness label is not pool-configured" || fail "pool configures $ready_key; the gate would be open on new nodes"
jq -e --arg t "$eval_key=true:NoSchedule" 'any((.nodeTaints // [])[]; . == $t)' <<<"$ap" >/dev/null \
  && ok "pool taint $eval_key=true:NoSchedule" || fail "pool lacks taint $eval_key=true:NoSchedule"

rc="$("${k[@]}" get runtimeclass sysbox-runc -o json)"
jq -e --arg e "$eval_key" --arg r "$ready_key" '.handler == "sysbox-runc"
    and .scheduling.nodeSelector[$e] == "true" and .scheduling.nodeSelector[$r] == "verified"' <<<"$rc" >/dev/null \
  && ok "RuntimeClass sysbox-runc requires $ready_key=verified" || fail "RuntimeClass sysbox-runc gate selector is not intact"

nodes="$("${k[@]}" get nodes -l "kubernetes.azure.com/agentpool=$pool" -o json)"
# A label without a registered user-namespace handler is an open gate.
stale="$(jq -r --arg r "$ready_key" '.items[] | select(.metadata.labels[$r] == "verified")
    | select(any(.status.runtimeHandlers[]?; .name == "sysbox-runc" and .features.userNamespaces == true) | not)
    | .metadata.name' <<<"$nodes")"
[ -z "$stale" ] && ok "every labelled node registers sysbox-runc with user namespaces" \
  || fail "readiness label without a registered handler on: $stale"
seeded="$(jq -r --arg r "$ready_key" '[.items[] | select(.metadata.labels[$r] == "verified")
    | select(any(.status.conditions[]?; .type == "Ready" and .status == "True"))] | length' <<<"$nodes")"
[ "$seeded" -ge 1 ] && ok "$seeded Ready verified node(s) seed the pool" \
  || fail "no Ready verified node; the observed scale-up needs a seeded steady-state pool"
jq -r --arg r "$ready_key" '.items[] | "  node \(.metadata.name) ready=\(any(.status.conditions[]?;
    .type == "Ready" and .status == "True")) gate=\(.metadata.labels[$r] // "absent")"' <<<"$nodes"

if [ -n "${SANDBOX_POD:-}" ]; then
  pod="$("${k[@]}" -n "$ns" get pod "$SANDBOX_POD" -o json)"
  uid="$(jq -r .metadata.uid <<<"$pod")"
  echo "pod $ns/$SANDBOX_POD uid=$uid runtimeClass=$(jq -r '.spec.runtimeClassName // "none"' <<<"$pod")" \
    "node=$(jq -r '.spec.nodeName // "unbound"' <<<"$pod")"
  "${k[@]}" -n "$ns" get events --field-selector "involvedObject.uid=$uid" -o json \
    | jq -r '.items | sort_by(.lastTimestamp // .eventTime) | .[]
        | select(.reason | IN("TriggeredScaleUp", "NotTriggerScaleUp", "FailedScheduling", "Scheduled", "Pulled", "Started"))
        | "  \(.lastTimestamp // .eventTime) \(.reason) \(.message | .[0:200])"'
fi

if [ "$fails" -ne 0 ]; then
  echo "$fails check(s) failed; nothing was changed" >&2
  exit 1
fi
echo "Pool '$pool' matches the verified autoscaled shape (seeded, min >= 1, finite max, gate intact)."
