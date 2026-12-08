{{/*
envoy-gateway-config.inClusterTls -- "true" when in-cluster hop (dict "ctx" $ "hop" <name>) runs TLS: inClusterTls.enabled,
inClusterTls.<hop>, and a CA to sign with (inClusterTls.issuerRef, or tls.internalCA). dfe-extras applies the same rule.
*/}}
{{- define "envoy-gateway-config.inClusterTls" -}}
{{- $tls := .ctx.Values.inClusterTls | default dict -}}
{{- $ca := or (dig "issuerRef" "name" "" $tls) .ctx.Values.tls.internalCA.enabled -}}
{{- if and (eq (toString $tls.enabled) "true") (eq (toString (get $tls .hop)) "true") $ca -}}true{{- end -}}
{{- end }}

{{/*
envoy-gateway-config.inClusterIssuer -- the issuer in-cluster certs come from: inClusterTls.issuerRef, else the internal CA.
*/}}
{{- define "envoy-gateway-config.inClusterIssuer" -}}
{{- $tls := .Values.inClusterTls | default dict -}}
name: {{ dig "issuerRef" "name" "" $tls | default .Values.tls.internalCA.issuerName }}
kind: {{ dig "issuerRef" "kind" "ClusterIssuer" $tls }}
group: cert-manager.io
{{- end }}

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
{{- include "envoy-gateway-config.inClusterTls" (dict "ctx" $.ctx "hop" .) -}}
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
