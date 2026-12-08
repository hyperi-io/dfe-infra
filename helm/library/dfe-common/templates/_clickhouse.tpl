{{/*
dfe-common.clickhouseTls -- "true" when ClickHouse runs over TLS, empty otherwise. Takes (dict "clickhouse" <the clickhouse block> "side" "server" or "client").

TLS needs clickhouse.tls.enabled and a signed certificate: an issuerRef or the edge module's internal CA for an in-cluster server, or an external server's own. clickhouse-cluster serves it only in-cluster. Every client dials it for both, and refuses a clickhouse.tls.ca naming both a Secret and a ConfigMap. docs/deploy-tls-trust.md, In-cluster ClickHouse.
*/}}
{{- define "dfe-common.clickhouseTls" -}}
{{- if not (has .side (list "server" "client")) -}}
{{- fail (printf "dfe-common.clickhouseTls: side is server or client, not %q" (toString .side)) -}}
{{- end -}}
{{- $tls := .clickhouse.tls | default dict -}}
{{- $external := eq (toString .clickhouse.mode) "external" -}}
{{- $signed := or (dig "issuerRef" "name" "" $tls) (eq (toString (dig "internalCA" "present" false $tls)) "true") -}}
{{- $on := ternary (and $signed (not $external)) (or $signed $external) (eq .side "server") -}}
{{- if and (eq (toString $tls.enabled) "true") $on -}}
{{- $ca := $tls.ca | default dict -}}
{{- if and (eq .side "client") $ca.secretName $ca.configMapName -}}
{{- fail "clickhouse.tls.ca takes a secretName or a configMapName, not both" -}}
{{- end -}}
true
{{- end -}}
{{- end }}
