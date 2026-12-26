{{/*
dfe-common.inClusterTls -- "true" when hop (dict "ctx" . "hop" "grpc" | "otlp" | "engine" | "hyperdx") runs TLS, empty otherwise.

On when inClusterTls.enabled, the hop's own switch, and a CA to sign with: inClusterTls.issuerRef, or the internal
CA (clickhouse.tls.internalCA.present, true in every DFE deploy). docs/threat-model.md#in-cluster-transport.
*/}}
{{- define "dfe-common.inClusterTls" -}}
{{- $values := .ctx.Values -}}
{{- $tls := $values.inClusterTls | default dict -}}
{{- $ca := or (dig "issuerRef" "name" "" $tls) (eq (toString (dig "tls" "internalCA" "present" false ($values.clickhouse | default dict))) "true") -}}
{{- if and $ca (eq (toString $tls.enabled) "true") (eq (toString (get $tls .hop)) "true") -}}true{{- end -}}
{{- end }}

{{/*
dfe-common.tlsIssuer -- the issuer every in-cluster cert is requested from: inClusterTls.issuerRef, else the internal CA.
*/}}
{{- define "dfe-common.tlsIssuer" -}}
{{- $tls := .Values.inClusterTls | default dict -}}
{{- $name := dig "issuerRef" "name" "" $tls | default (dig "tls" "internalCA" "issuerName" "dfe-internal-ca" (.Values.clickhouse | default dict)) -}}
name: {{ $name }}
kind: {{ dig "issuerRef" "kind" "ClusterIssuer" $tls }}
group: cert-manager.io
{{- end }}
