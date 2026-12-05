{{/*
GitLab HTTPS relay: a dedicated listener, run from the Enterprise image, that
sandboxes reach directly over TLS. It identifies each sandbox by the socket
peer address, so the connection must arrive from the sandbox pod itself: no
ingress, proxy, SNAT or mesh sidecar may sit in between. See
global.gitlabRelay in values.yaml.
*/}}

{{- define "openhands.gitlabRelay.name" -}}
openhands-gitlab-relay
{{- end -}}

{{/* Container port of the TLS listener; the Service exposes it on 443. */}}
{{- define "openhands.gitlabRelay.port" -}}
8443
{{- end -}}

{{/* global.gitlabRelay as YAML, empty map when unset. */}}
{{- define "openhands.gitlabRelay.values" -}}
{{- dig "gitlabRelay" (dict) (.Values.global | default dict) | toYaml -}}
{{- end -}}

{{/*
The relay's env: only the app variables named in global.gitlabRelay.inheritedEnv,
plus every GITLAB_RELAY_* variable and the variables the relay always needs,
which replacing inheritedEnv cannot drop:
- the runtime-api connection for pod identity (SANDBOX_REMOTE_RUNTIME_API_URL,
  SANDBOX_API_KEY);
- RUNTIME and ENABLE_OAUTH_V2_LOGIN, which the relay must share with the app
  (openhands.gitlabRelay.validate checks their effective values).
All of them are taken from the deduplicated app env (openhands.env), so
.Values.env overrides of those names apply here too and no name appears twice.

SANDBOX_API_KEY is a server-side service key. It must reach the relay only as
the app's secretKeyRef (the sandbox-api-key Secret), never as a literal, so the
render fails if an override turned it into a plain value.
*/}}
{{- define "openhands.gitlabRelay.env" -}}
{{- $relay := include "openhands.gitlabRelay.values" . | fromYaml -}}
{{- $keep := dict "SANDBOX_REMOTE_RUNTIME_API_URL" true "SANDBOX_API_KEY" true "RUNTIME" true "ENABLE_OAUTH_V2_LOGIN" true "OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_OAUTH_V2_LOGIN" true -}}
{{- range $relay.inheritedEnv -}}
{{- $_ := set $keep (toString .) true -}}
{{- end -}}
{{- $out := list -}}
{{- range $entry := include "openhands.env" . | fromYamlArray -}}
{{- $name := toString (get $entry "name") -}}
{{- if or (hasKey $keep $name) (hasPrefix "GITLAB_RELAY_" $name) -}}
{{- if and (eq $name "SANDBOX_API_KEY") (not (dig "valueFrom" "secretKeyRef" "name" "" $entry)) -}}
{{- fail "SANDBOX_API_KEY must come from a Secret (the chart's sandbox-api-key secretKeyRef) for the GitLab relay. Remove the plain SANDBOX_API_KEY value from env." -}}
{{- end -}}
{{- $out = append $out $entry -}}
{{- end -}}
{{- end -}}
{{- with $out -}}
{{- toYaml . -}}
{{- end -}}
{{- end -}}

{{/*
Render-time checks for the relay. Each one fails closed with the fix in the
message, so a half-configured relay never reaches the cluster.
*/}}
{{- define "openhands.gitlabRelay.validate" -}}
{{- $relay := include "openhands.gitlabRelay.values" . | fromYaml -}}
{{- if $relay.enabled -}}
{{- $runtimeApi := index .Values "runtime-api" | default dict -}}
{{- if not .Values.enabled -}}
{{- fail "global.gitlabRelay.enabled requires enabled=true: the relay runs from the Enterprise server image this release deploys." -}}
{{- end -}}
{{- if not .Values.gitlab.enabled -}}
{{- fail "global.gitlabRelay.enabled requires gitlab.enabled=true." -}}
{{- end -}}
{{- if not (and $runtimeApi.enabled $runtimeApi.runtimeInSameCluster) -}}
{{- fail "global.gitlabRelay.enabled requires runtime-api.enabled=true and runtime-api.runtimeInSameCluster=true: sandboxes must run in this cluster to reach the relay's ClusterIP Service directly." -}}
{{- end -}}
{{- /*
The relay and the app must agree on RUNTIME and ENABLE_OAUTH_V2_LOGIN. Check the
effective values in the deduplicated app env (the list the relay's env is
filtered from), so .Values.env site overrides are what gets validated.
*/ -}}
{{- $appEnv := dict -}}
{{- range $entry := include "openhands.env" . | fromYamlArray -}}
{{- $_ := set $appEnv (get $entry "name") $entry -}}
{{- end -}}
{{- $runtimeEntry := get $appEnv "RUNTIME" | default dict -}}
{{- if or (hasKey $runtimeEntry "valueFrom") (ne (toString (get $runtimeEntry "value")) "remote") -}}
{{- fail "global.gitlabRelay.enabled requires the app's effective RUNTIME to be the literal value \"remote\". Set env.RUNTIME to \"remote\" or leave the relay disabled." -}}
{{- end -}}
{{- $oauthName := "ENABLE_OAUTH_V2_LOGIN" -}}
{{- if hasKey $appEnv "OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_OAUTH_V2_LOGIN" -}}
{{- $oauthName = "OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_OAUTH_V2_LOGIN" -}}
{{- end -}}
{{- $oauthEntry := get $appEnv $oauthName | default dict -}}
{{- $oauthValue := get $oauthEntry "value" -}}
{{- if or (hasKey $oauthEntry "valueFrom") (not (has (lower (toString $oauthValue)) (list "true" "1"))) -}}
{{- fail (printf "global.gitlabRelay.enabled requires the app's effective %s to be the literal value \"true\" or \"1\". Enable native OAuth and verify sign-in before enabling the relay." $oauthName) -}}
{{- end -}}
{{- if not (dig "podIdentity" "enabled" false $runtimeApi) -}}
{{- fail "global.gitlabRelay.enabled requires runtime-api.podIdentity.enabled=true and a runtime-api image that ships pod identity (openhands.pod-identity/v1), which the relay contract depends on." -}}
{{- end -}}
{{- if not (dig "tls" "existingSecret" "" $relay) -}}
{{- fail "global.gitlabRelay.tls.existingSecret is empty. Create a kubernetes.io/tls Secret in the release namespace whose certificate covers the baseUrl hostname, and set its name here." -}}
{{- end -}}
{{- $name := include "openhands.gitlabRelay.name" . -}}
{{- $baseUrl := toString ($relay.baseUrl | default "") -}}
{{- $expected := printf "https://%s.%s.svc.cluster.local:443/api/git-relay/gitlab" $name .Release.Namespace -}}
{{- $url := urlParse $baseUrl -}}
{{- $hostPattern := printf "^%s\\.%s\\.svc(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$" (regexQuoteMeta $name) (regexQuoteMeta .Release.Namespace) -}}
{{- $portOk := or (eq $url.host $url.hostname) (eq $url.host (printf "%s:443" $url.hostname)) -}}
{{- if not (and (eq $url.scheme "https") (regexMatch $hostPattern (toString $url.hostname)) $portOk (eq $url.path "/api/git-relay/gitlab") (not $url.userinfo) (not $url.query) (not $url.fragment)) -}}
{{- fail (printf "global.gitlabRelay.baseUrl %q must be the relay Service's in-cluster HTTPS URL on port 443 with path /api/git-relay/gitlab, for example %q." $baseUrl $expected) -}}
{{- end -}}
{{- range $relay.enforcedOrgIds -}}
{{- if or (not (kindIs "string" .)) (not (trim .)) (contains "," .) -}}
{{- fail (printf "global.gitlabRelay.enforcedOrgIds entries must be non-empty strings without commas, got %v." .) -}}
{{- end -}}
{{- end -}}
{{- /* The runtime-api service key stays server-side: never in sandbox env. */ -}}
{{- range $source, $env := dict "global.agentServerEnv" (dig "agentServerEnv" (dict) (.Values.global | default dict)) "agentServerEnv" (.Values.agentServerEnv | default dict) -}}
{{- if hasKey $env "SANDBOX_API_KEY" -}}
{{- fail (printf "%s.SANDBOX_API_KEY is set, which would put the runtime-api service key into every sandbox. Remove it: only the web/API and GitLab relay pods receive it, from the sandbox-api-key Secret." $source) -}}
{{- end -}}
{{- end -}}
{{- $selector := $relay.sandboxPodSelector | default dict -}}
{{- if not (or $selector.matchLabels $selector.matchExpressions) -}}
{{- fail "global.gitlabRelay.sandboxPodSelector is empty, which would let every pod in the sandbox namespace reach the relay. Select the sandbox pods (the default matches the runtime_id label)." -}}
{{- end -}}
{{- /* The sandbox must trust the listener certificate's CA. The supported
       path is runtime-api mounting the CA ConfigMap into sandboxes
       (ADDITIONAL_CONFIGMAPS) and git pointing at it (GIT_SSL_CAINFO). */ -}}
{{- if not (dig "env" "ADDITIONAL_CONFIGMAPS" "" $runtimeApi) -}}
{{- fail "global.gitlabRelay.enabled requires runtime-api.env.ADDITIONAL_CONFIGMAPS to mount a CA bundle ConfigMap holding the relay certificate's issuing CA into sandboxes (for example \"openhands-ca-bundle:/etc/openhands/ca-bundle\"). The ConfigMap must exist in the sandbox namespace." -}}
{{- end -}}
{{- $caFile := toString ($relay.sandboxCAFile | default "") -}}
{{- if not (regexMatch "^/[^[:space:][:cntrl:]]+$" $caFile) -}}
{{- fail "global.gitlabRelay.enabled requires global.gitlabRelay.sandboxCAFile: the absolute path, inside sandboxes, of the mounted CA bundle file holding the relay certificate's issuing CA (for example /etc/openhands/ca-bundle/ca-bundle.crt). Git applies it to the relay URL only." -}}
{{- end -}}
{{- /* Git lets GIT_SSL_CAINFO override every http.<url>.sslCAInfo, so a
       sandbox-wide value that differs would silently replace the relay's
       scoped CA. The same path is harmless and left alone. */ -}}
{{- $legacyCA := dict "global.agentServerEnv" (dig "agentServerEnv" "GIT_SSL_CAINFO" "" (.Values.global | default dict)) "agentServerEnv" (dig "GIT_SSL_CAINFO" "" (.Values.agentServerEnv | default dict)) -}}
{{- with (get (.Values.env | default dict) "OH_AGENT_SERVER_ENV") -}}
{{- $_ := set $legacyCA "env.OH_AGENT_SERVER_ENV" (get (mustFromJson (toString .)) "GIT_SSL_CAINFO" | default "") -}}
{{- end -}}
{{- range $source, $value := $legacyCA -}}
{{- if and $value (ne (toString $value) $caFile) -}}
{{- fail (printf "%s.GIT_SSL_CAINFO (%q) applies to every sandbox git remote and would override global.gitlabRelay.sandboxCAFile (%q), which git applies to the relay URL only. To migrate, set global.gitlabRelay.sandboxCAFile to the relay CA bundle path and remove GIT_SSL_CAINFO from %s. If every remote must use one bundle, set both to the same path." $source (toString $value) $caFile $source) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
