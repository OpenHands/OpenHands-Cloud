{{- define "runtime-api.laminarConfigVolume" -}}
- name: runtime-laminar
  configMap:
    name: {{ .Release.Name }}-runtime-laminar
    optional: true
{{- end -}}

{{- define "runtime-api.laminarConfigMount" -}}
- name: runtime-laminar
  mountPath: /etc/openhands/runtime-laminar
  readOnly: true
{{- end -}}
