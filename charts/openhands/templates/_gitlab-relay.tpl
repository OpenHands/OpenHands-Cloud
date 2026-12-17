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

{{/*
Listener settings the relay launcher reads (server/gitlab_relay/__main__.py),
rendered once from chart wiring by openhands.gitlabRelay.listenerEnv. The
container port, probes, Service targetPort and NetworkPolicy ports all follow
openhands.gitlabRelay.port and the mounted TLS Secret, so
openhands.gitlabRelay.validate rejects these names in .Values.env while the
relay is enabled instead of letting a shared override drift from them.
*/}}
{{- define "openhands.gitlabRelay.listenerEnvNames" -}}
{{- list "GITLAB_RELAY_LISTEN_HOST" "GITLAB_RELAY_LISTEN_PORT" "GITLAB_RELAY_TLS_CERT_FILE" "GITLAB_RELAY_TLS_KEY_FILE" | toYaml -}}
{{- end -}}

{{/* Mount path of the relay's TLS Secret (tls.crt, tls.key). */}}
{{- define "openhands.gitlabRelay.tlsDir" -}}
/etc/openhands/gitlab-relay-tls
{{- end -}}

{{/* The relay listener env, from chart wiring only. */}}
{{- define "openhands.gitlabRelay.listenerEnv" -}}
{{- $tlsDir := include "openhands.gitlabRelay.tlsDir" . -}}
- name: GITLAB_RELAY_LISTEN_HOST
  value: "0.0.0.0"
- name: GITLAB_RELAY_LISTEN_PORT
  value: {{ include "openhands.gitlabRelay.port" . | quote }}
- name: GITLAB_RELAY_TLS_CERT_FILE
  value: {{ printf "%s/tls.crt" $tlsDir | quote }}
- name: GITLAB_RELAY_TLS_KEY_FILE
  value: {{ printf "%s/tls.key" $tlsDir | quote }}
{{- end -}}

{{/*
An organization ID accepted in global.gitlabRelay.enforcedOrgIds: the canonical
8-4-4-4-12 hexadecimal UUID form (either letter case, as the app parses it into
a UUID), or exactly "*" for every organization. The app treats any entry it
cannot parse as "every organization", so the chart refuses such entries rather
than silently widening enforcement.
*/}}
{{- define "openhands.gitlabRelay.orgIdPattern" -}}
^(\*|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$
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
{{- range $key := list "GITHUB_BROKER_ENABLED" "GITHUB_BROKER_ORG_IDS" "GITHUB_INTERACTIVE_BROKER_ENABLED" "GITHUB_INTERACTIVE_BROKER_ORG_IDS" "GITHUB_INTERACTIVE_BROKER_APP_ID" "GITHUB_INTERACTIVE_BROKER_PROVIDER_ID" -}}
{{- $_ := set $keep $key true -}}
{{- end -}}
{{- range $relay.inheritedEnv -}}
{{- $_ := set $keep (toString .) true -}}
{{- end -}}
{{- $listener := include "openhands.gitlabRelay.listenerEnvNames" . | fromYamlArray -}}
{{- $out := list -}}
{{- range $entry := include "openhands.env" . | fromYamlArray -}}
{{- $name := toString (get $entry "name") -}}
{{- if and (or (hasKey $keep $name) (hasPrefix "GITLAB_RELAY_" $name)) (not (has $name $listener)) -}}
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
{{- $githubBroker := false -}}
{{- range $key := list "GITHUB_BROKER_ENABLED" "GITHUB_INTERACTIVE_BROKER_ENABLED" -}}
{{- $entry := get $appEnv $key | default dict -}}
{{- if and (not (hasKey $entry "valueFrom")) (has (lower (toString (get $entry "value"))) (list "true" "1")) -}}
{{- $githubBroker = true -}}
{{- end -}}
{{- end -}}
{{- if not (or .Values.gitlab.enabled $githubBroker) -}}
{{- fail "global.gitlabRelay.enabled requires GitLab or an enabled GitHub broker." -}}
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
{{- /* Listener host, port and TLS files come from chart wiring only, so the
       probes, Service and NetworkPolicies cannot drift from them. */ -}}
{{- $siteEnv := .Values.env | default dict -}}
{{- range $key := list "GIT_EGRESS_PROXY_URL" "GIT_EGRESS_PROXY_CA_BUNDLE" -}}
{{- if hasKey $appEnv $key -}}
{{- fail (printf "%s is configured on the app. Configure the Git egress proxy only through global.gitlabRelay.gitEgressProxy." $key) -}}
{{- end -}}
{{- end -}}
{{- $gitEgressProxy := $relay.gitEgressProxy | default dict -}}
{{- if and $gitEgressProxy.existingCASecret (not $gitEgressProxy.url) -}}
{{- fail "global.gitlabRelay.gitEgressProxy.existingCASecret requires global.gitlabRelay.gitEgressProxy.url." -}}
{{- end -}}
{{- if and $gitEgressProxy.url (not (regexMatch "^http://([a-zA-Z0-9.-]+|\\[[a-fA-F0-9:]+\\]):[0-9]{1,5}/?$" $gitEgressProxy.url)) -}}
{{- fail "global.gitlabRelay.gitEgressProxy.url must be an HTTP CONNECT endpoint with an explicit port and no credentials, path, query, or fragment." -}}
{{- end -}}
{{- range $key := include "openhands.gitlabRelay.listenerEnvNames" . | fromYamlArray -}}
{{- if hasKey $siteEnv $key -}}
{{- fail (printf "env.%s is set, but the chart owns the GitLab relay listener settings (GITLAB_RELAY_LISTEN_HOST, GITLAB_RELAY_LISTEN_PORT, GITLAB_RELAY_TLS_CERT_FILE, GITLAB_RELAY_TLS_KEY_FILE) and keeps them in step with the container port, probes, Service and NetworkPolicies. Remove it from env; the certificate and key come from global.gitlabRelay.tls.existingSecret." $key) -}}
{{- end -}}
{{- end -}}
{{- $orgIdPattern := include "openhands.gitlabRelay.orgIdPattern" . -}}
{{- range $relay.enforcedOrgIds -}}
{{- if or (not (kindIs "string" .)) (not (regexMatch $orgIdPattern .)) -}}
{{- fail (printf "global.gitlabRelay.enforcedOrgIds entry %q is not an organization UUID in canonical form (xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx) or \"*\" for every organization." (toString .)) -}}
{{- end -}}
{{- end -}}
{{- /* The app reads the enforcement list only from GITLAB_RELAY_ENFORCED_ORG_IDS,
       and an env entry of that name would replace the validated list. */ -}}
{{- if hasKey $siteEnv "GITLAB_RELAY_ENFORCED_ORG_IDS" -}}
{{- fail "env.GITLAB_RELAY_ENFORCED_ORG_IDS is set, which would replace the validated global.gitlabRelay.enforcedOrgIds. Remove it from env and list the organization UUIDs (or \"*\") in global.gitlabRelay.enforcedOrgIds." -}}
{{- end -}}
{{- if hasKey $siteEnv "GITLAB_RELAY_BASE_URL" -}}
{{- fail "env.GITLAB_RELAY_BASE_URL is set, which would override the validated global.gitlabRelay.baseUrl for the app while runtime-api warm-sandbox NO_PROXY still derives from global.gitlabRelay.baseUrl only. Remove it from env and set the relay URL in global.gitlabRelay.baseUrl." -}}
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
{{- /* The CA the server applies: the app's deduplicated
       GITLAB_RELAY_SANDBOX_CA_FILE ($appEnv above), so an
       env.GITLAB_RELAY_SANDBOX_CA_FILE override is what gets checked. */ -}}
{{- $caEntry := get $appEnv "GITLAB_RELAY_SANDBOX_CA_FILE" | default dict -}}
{{- $caFile := toString (get $caEntry "value" | default "") -}}
{{- if or (hasKey $caEntry "valueFrom") (not (regexMatch "^/[^[:space:][:cntrl:]]+$" $caFile)) -}}
{{- fail "global.gitlabRelay.enabled requires global.gitlabRelay.sandboxCAFile (or env.GITLAB_RELAY_SANDBOX_CA_FILE, which overrides it) to be a literal absolute path, inside sandboxes, of the mounted CA bundle file holding the relay certificate's issuing CA (for example /etc/openhands/ca-bundle/ca-bundle.crt). Git applies it to the relay URL only." -}}
{{- end -}}
{{- /* Git lets GIT_SSL_CAINFO override every http.<url>.sslCAInfo. Compare the
       values sandboxes actually get: the app's rendered OH_AGENT_SERVER_ENV
       (env.OH_AGENT_SERVER_ENV < global.agentServerEnv < agentServerEnv, so a
       shadowed value is ignored) and the warm-runtime env, which runtime-api
       mirrors from global.agentServerEnv even where agentServerEnv shadows it
       for the app. The same path as the server CA is an operator override:
       git then uses that bundle for every remote. */ -}}
{{- $appSandboxCA := "" -}}
{{- with (get (get $appEnv "OH_AGENT_SERVER_ENV" | default dict) "value") -}}
{{- $appSandboxCA = toString (get (mustFromJson (toString .)) "GIT_SSL_CAINFO" | default "") -}}
{{- end -}}
{{- $warmSandboxCA := toString (dig "agentServerEnv" "GIT_SSL_CAINFO" "" (.Values.global | default dict)) -}}
{{- range $source, $value := dict "the app's effective sandbox env" $appSandboxCA "the warm-runtime env from global.agentServerEnv" $warmSandboxCA -}}
{{- if and $value (ne $value $caFile) -}}
{{- fail (printf "GIT_SSL_CAINFO in %s is %q and would override the relay CA %q (the effective GITLAB_RELAY_SANDBOX_CA_FILE), which git applies to the relay URL only. To migrate, remove GIT_SSL_CAINFO from agentServerEnv, global.agentServerEnv and env.OH_AGENT_SERVER_ENV and keep the path in global.gitlabRelay.sandboxCAFile. To make every sandbox remote use that bundle (an operator override), set GIT_SSL_CAINFO to the same path." $source $value $caFile) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
