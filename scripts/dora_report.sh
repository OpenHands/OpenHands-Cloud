#!/usr/bin/env bash
# Report one Replicated deploy to Datadog DORA Metrics.
#
#   DD_API_KEY=... DD_APP_KEY=... DORA_ENV=replicated-unstable RESULT=success \
#   DEPLOYMENT_ID=gha-replicated-unstable-123-1 STARTED_AT=<unix s> \
#   COMMIT_SHA=<sha> REPOSITORY_URL=https://github.com/OpenHands/OpenHands-Cloud \
#   VERSION=<kots cursor> scripts/dora_report.sh
#
# Every deploy becomes a DORA deployment. A failed deploy is marked a change
# failure. A successful deploy whose previous deploy to the same environment was
# a change failure is linked to it as the rollforward remediation.
set -euo pipefail

: "${DD_API_KEY:?}" "${DD_APP_KEY:?}" "${DORA_ENV:?}" "${RESULT:?}" "${DEPLOYMENT_ID:?}"
: "${STARTED_AT:?}" "${COMMIT_SHA:?}" "${REPOSITORY_URL:?}" "${VERSION:?}"
SERVICE="${SERVICE:-openhands}"
API="${DD_API_URL:-https://api.us5.datadoghq.com}"
FINISHED_AT="${FINISHED_AT:-$(date +%s)}"
# Datadog indexes a new deployment asynchronously, so an update right after the
# create can 404 for a short while.
PATCH_ATTEMPTS="${PATCH_ATTEMPTS:-12}"
PATCH_INTERVAL="${PATCH_INTERVAL:-10}"

dd() {
  curl -sS --max-time 30 -o /dev/stderr -w '%{http_code}' \
    -H "DD-API-KEY: $DD_API_KEY" -H "DD-APPLICATION-KEY: $DD_APP_KEY" \
    -H 'Content-Type: application/json' "$@"
}

patch_deployment() {
  local id="$1" attributes="$2" body code
  body=$(jq -n --arg id "$id" --argjson a "$attributes" \
    '{data: {id: $id, type: "dora_deployment_patch_request", attributes: $a}}')
  for _ in $(seq "$PATCH_ATTEMPTS"); do
    code=$(dd -X PATCH "$API/api/v2/dora/deployments/$id" -d "$body")
    case "$code" in
      2??) return 0 ;;
      404) sleep "$PATCH_INTERVAL" ;;
      *) echo "::warning::DORA update of $id returned HTTP $code"; return 1 ;;
    esac
  done
  echo "::warning::DORA deployment $id was not found after $PATCH_ATTEMPTS attempts"
  return 1
}

create_body=$(jq -n \
  --arg id "$DEPLOYMENT_ID" --arg service "$SERVICE" --arg env "$DORA_ENV" \
  --arg version "$VERSION" --arg sha "$COMMIT_SHA" --arg repo "$REPOSITORY_URL" \
  --argjson started "$STARTED_AT" --argjson finished "$FINISHED_AT" \
  '{data: {attributes: {id: $id, service: $service, env: $env, version: $version,
    started_at: $started, finished_at: $finished,
    git: {commit_sha: $sha, repository_url: $repo}}}}')
code=$(dd -X POST "$API/api/v2/dora/deployment" -d "$create_body")
case "$code" in
  2??) echo "Recorded DORA deployment $DEPLOYMENT_ID ($RESULT)" ;;
  *) echo "::warning::DORA create returned HTTP $code"; exit 1 ;;
esac

if [ "$RESULT" != "success" ]; then
  patch_deployment "$DEPLOYMENT_ID" '{"change_failure": true}'
  echo "Marked $DEPLOYMENT_ID as a change failure"
  exit 0
fi

list_body=$(jq -n \
  --arg from "$(date -u -d "@$((FINISHED_AT - 30 * 86400))" +%Y-%m-%dT%H:%M:%SZ)" \
  --arg to "$(date -u -d "@$FINISHED_AT" +%Y-%m-%dT%H:%M:%SZ)" \
  --arg q "service:$SERVICE env:$DORA_ENV" \
  '{data: {type: "dora_deployments_list_request", attributes: {from: $from, to: $to, query: $q, limit: 100}}}')
list=$(curl -sS --max-time 30 -X POST "$API/api/v2/dora/deployments" \
  -H "DD-API-KEY: $DD_API_KEY" -H "DD-APPLICATION-KEY: $DD_APP_KEY" \
  -H 'Content-Type: application/json' -d "$list_body")
previous=$(jq -c --arg id "$DEPLOYMENT_ID" \
  '[.data[]? | select(.id != $id)] | sort_by(.attributes.started_at) | last // empty' <<<"$list")
if [ -n "$previous" ] && [ "$(jq -r '.attributes.change_failure' <<<"$previous")" = "true" ]; then
  failed_id=$(jq -r '.id' <<<"$previous")
  patch_deployment "$failed_id" "$(jq -n --arg id "$DEPLOYMENT_ID" \
    '{change_failure: true, remediation: {id: $id, type: "rollforward"}}')"
  echo "Linked $failed_id to $DEPLOYMENT_ID as its remediation"
fi
