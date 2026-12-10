{{/*
Effective sandbox namespace for pod identity RBAC, with the same precedence as
K8S_NAMESPACE in _env.yaml: an explicit env.K8S_NAMESPACE wins, otherwise
sandbox_namespace, otherwise the release namespace.

Returns "" when env.K8S_NAMESPACE is present but is not a plain string (for
example a valueFrom map) or is empty, because the namespace cannot be known at
render time. Callers decide whether that is fatal; this helper never fails, so
it is safe to share with _env.yaml later.
*/}}
{{- define "runtime-api.podIdentity.sandboxNamespace" -}}
{{- $env := .Values.env | default dict -}}
{{- if hasKey $env "K8S_NAMESPACE" -}}
{{- $v := get $env "K8S_NAMESPACE" -}}
{{- if kindIs "string" $v -}}
{{- $v -}}
{{- end -}}
{{- else -}}
{{- .Values.sandbox_namespace | default .Release.Namespace -}}
{{- end -}}
{{- end -}}
