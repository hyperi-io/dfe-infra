{{/*
envoy-gateway-config.backendTls -- "true" when route (dict "ctx" $ "key" <route key>) dials its backend over TLS.
routes.<key>.backendTLS true or false wins. Empty follows the backend's in-cluster hop: the engine routes the engine
hop, hyperdx the hyperdx hop, and every other backend stays plain until it serves TLS.
*/}}
{{- define "envoy-gateway-config.backendTls" -}}
{{- $r := index .ctx.Values.routes .key -}}
{{- $set := toString (dig "backendTLS" "" $r) -}}
{{- if eq $set "true" -}}
true
{{- else if eq $set "" -}}
{{- $hops := dict "dfeEngine" "engine" "dfeEngineCli" "engine" "hyperdx" "hyperdx" -}}
{{- with get $hops .key -}}
{{- include "dfe-common.inClusterTls" (dict "ctx" $.ctx "hop" .) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
envoy-gateway-config.backendTlsSettings -- an EnvoyProxy spec's backendTLS block, from tls.backend. Empty curves render nothing.
*/}}
{{- define "envoy-gateway-config.backendTlsSettings" -}}
{{- with dig "backend" "ecdhCurves" list .Values.tls -}}
backendTLS:
  ecdhCurves:
    {{- toYaml . | nindent 4 }}
{{- end }}
{{- end }}
