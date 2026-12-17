#!/usr/bin/env bash
set -euo pipefail

# Evaluation only. Adds a NEW, fixed-capacity, dedicated Sysbox evaluation pool
# to an existing cluster created by ../create-cluster.sh. Billable. Needs az,
# kubectl and jq. It never updates or deletes an existing pool.
#
# Every node in the pool joins with:
#   label  openhands.dev/sysbox-eval=true             dedicated placement
#   taint  openhands.dev/sysbox-eval=true:NoSchedule  keeps other workloads off
# and WITHOUT the readiness label
# node-restriction.kubernetes.io/openhands-sysbox-runtime=verified. Only the
# node-gate registrar sets that label, after it verifies the runtime. Sandboxes
# require it, so a fresh node cannot receive them.
#
# The pool is created without the cluster autoscaler. Enable it afterwards, on
# the seeded pool, as an operator step, and verify it (README.md,
# "Autoscaling").
#
# Refuses: an invalid name, the baseline names (platform, sandbox), an existing
# pool of that name, or eval-labelled nodes outside SYSBOX_EVAL_HELD_POOLS.
# Nodes in held pools must lack the readiness label.
# Fails if any node outside the new pool changes labels or taints during
# creation, or if the new pool came up autoscaled or with the readiness label.
: "${SUBSCRIPTION:?set SUBSCRIPTION}" "${RESOURCE_GROUP:?set RESOURCE_GROUP}"
: "${CLUSTER:?set CLUSTER}" "${KUBECONFIG:?set KUBECONFIG}"
pool="${SYSBOX_EVAL_POOL:-sbxeval}"
count="${SYSBOX_EVAL_NODE_COUNT:-1}"
held="${SYSBOX_EVAL_HELD_POOLS:-}"
ready_key=node-restriction.kubernetes.io/openhands-sysbox-runtime
az_pool=(--subscription "$SUBSCRIPTION" --resource-group "$RESOURCE_GROUP" --cluster-name "$CLUSTER")

die() { echo "REFUSED: $*" >&2; exit 1; }
[[ "$pool" =~ ^[a-z][a-z0-9]{0,11}$ ]] || die "pool name '$pool' must be 1-12 lowercase letters/digits, starting with a letter"
case "$pool" in platform|sandbox) die "'$pool' is a baseline pool name; choose a new pool";; esac
[[ "$count" =~ ^[1-9]$ ]] || die "SYSBOX_EVAL_NODE_COUNT must be 1-9"
[[ " $held " != *" $pool "* ]] || die "'$pool' cannot also be a held pool"
if az aks nodepool show "${az_pool[@]}" --name "$pool" --query name -o tsv >/dev/null 2>&1; then
  die "pool '$pool' already exists; this script only creates a new pool"
fi
kubectl get nodes -l openhands.dev/sysbox-eval -o json | jq -e --arg held "$held" --arg k "$ready_key" '
    ($held | split(" ") | map(select(length > 0))) as $h
    | all(.items[]; (.metadata.labels["kubernetes.azure.com/agentpool"] as $p | $h | index($p))
                    and (.metadata.labels | has($k) | not))' >/dev/null \
  || die "eval-labelled nodes exist outside SYSBOX_EVAL_HELD_POOLS ('$held') or carry $ready_key"

snapshot() {
  kubectl get nodes -l "kubernetes.azure.com/agentpool!=$pool" -o json \
    | jq -S '[.items[] | {name: .metadata.name, labels: .metadata.labels, taints: (.spec.taints // [])}] | sort_by(.name)'
}
before="$(snapshot)"

az aks nodepool add "${az_pool[@]}" \
  --name "$pool" --mode User --node-count "$count" \
  --node-vm-size "${NODE_VM_SIZE:-Standard_D4s_v3}" \
  --os-sku Ubuntu --node-osdisk-type Managed --node-osdisk-size 64 \
  --labels openhands.dev/sysbox-eval=true \
  --node-taints "openhands.dev/sysbox-eval=true:NoSchedule" \
  --tags purpose=openhands-aks-sysbox-eval

[ "$(az aks nodepool show "${az_pool[@]}" --name "$pool" --query enableAutoScaling -o tsv)" != true ] \
  || die "pool '$pool' has the cluster autoscaler enabled; this path is fixed-capacity only"
other="$(kubectl get nodes -l "openhands.dev/sysbox-eval,kubernetes.azure.com/agentpool!=$pool" -o json \
  | jq -r --arg held "$held" '.items[] | select(.metadata.labels["kubernetes.azure.com/agentpool"] as $p
      | ($held | split(" ") | index($p)) | not) | .metadata.name')"
[ -z "$other" ] || die "evaluation label found outside pool '$pool' and the held pools: $other"
[ -z "$(kubectl get nodes -l "kubernetes.azure.com/agentpool=$pool,$ready_key" -o name)" ] \
  || die "new nodes already carry $ready_key; the gate would be open before verification"
diff <(echo "$before") <(snapshot) >/dev/null \
  || die "labels or taints of nodes outside '$pool' changed while it was created; stop and inspect before installing"
kubectl get nodes -l "kubernetes.azure.com/agentpool=$pool" -o wide
echo "Created fixed-capacity pool '$pool' ($count node(s)). Use the same SYSBOX_EVAL_POOL for the target ConfigMap (README.md)."
