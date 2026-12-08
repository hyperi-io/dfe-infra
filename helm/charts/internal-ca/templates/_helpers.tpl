{{/* "true" when the root survives a rebuild: internal-ca-persist.yaml renders. The gateway's edgeHsts reads the same keys. */}}
{{- define "internal-ca.persisted" -}}
{{- $ca := .Values.tls.internalCA -}}
{{- if and $ca.enabled $ca.persist.enabled $ca.persist.secretStoreName -}}
true
{{- end -}}
{{- end -}}
