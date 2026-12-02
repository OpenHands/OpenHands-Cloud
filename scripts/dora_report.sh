#!/usr/bin/env bash
# Record one successful Replicated deploy as a Datadog DORA deployment.
#
#   DD_API_KEY=... DORA_ENV=replicated-unstable DEPLOYMENT_ID=gha-replicated-unstable-123-1 \
#   STARTED_AT=<unix s> COMMIT_SHA=<sha> \
#   REPOSITORY_URL=https://github.com/OpenHands/OpenHands-Cloud VERSION=<kots cursor> \
#   scripts/dora_report.sh
#
# Change failures and their fixes come from the E2E runs, not from here.
set -euo pipefail

: "${DD_API_KEY:?}" "${DORA_ENV:?}" "${DEPLOYMENT_ID:?}" "${STARTED_AT:?}"
: "${COMMIT_SHA:?}" "${REPOSITORY_URL:?}" "${VERSION:?}"
SERVICE="${SERVICE:-openhands}"
API="${DD_API_URL:-https://api.us5.datadoghq.com}"
FINISHED_AT="${FINISHED_AT:-$(date +%s)}"

body=$(jq -n \
  --arg id "$DEPLOYMENT_ID" --arg service "$SERVICE" --arg env "$DORA_ENV" \
  --arg version "$VERSION" --arg sha "$COMMIT_SHA" --arg repo "$REPOSITORY_URL" \
  --argjson started "$STARTED_AT" --argjson finished "$FINISHED_AT" \
  '{data: {attributes: {id: $id, service: $service, env: $env, version: $version,
    started_at: $started, finished_at: $finished,
    git: {commit_sha: $sha, repository_url: $repo}}}}')
code=$(curl -sS --max-time 30 -o /dev/stderr -w '%{http_code}' -X POST \
  -H "DD-API-KEY: $DD_API_KEY" -H 'Content-Type: application/json' \
  "$API/api/v2/dora/deployment" -d "$body")
case "$code" in
  2??) echo "Recorded DORA deployment $DEPLOYMENT_ID" ;;
  *) echo "::warning::DORA create returned HTTP $code"; exit 1 ;;
esac
