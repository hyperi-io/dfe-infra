{{/*
dfe-loader.clickhouseTls -- "true" when the loader dials ClickHouse over HTTPS,
empty otherwise.

clickhouse-cluster's own rule, so both ends agree: on when tls.enabled AND the
server has a CA to sign with (an issuerRef, or the edge module's internal CA),
or when the server is external and brings its own certificate. Refuses a verify
key: the loader always verifies, and its only ClickHouse TLS setting is the
scheme.
*/}}
{{- define "dfe-loader.clickhouseTls" -}}
{{- $tls := .Values.clickhouse.tls | default dict -}}
{{- $signed := or (eq (toString .Values.clickhouse.mode) "external") (dig "issuerRef" "name" "" $tls) (eq (toString (dig "internalCA" "present" false $tls)) "true") -}}
{{- if and (eq (toString $tls.enabled) "true") $signed -}}
{{- if hasKey $tls "verify" -}}
{{- fail "clickhouse.tls.verify is removed: the ClickHouse server certificate is always verified. Delete the key and set clickhouse.tls.ca to the CA that signed the server certificate" -}}
{{- end -}}
{{- $ca := $tls.ca | default dict -}}
{{- if and $ca.secretName $ca.configMapName -}}
{{- fail "clickhouse.tls.ca takes a secretName or a configMapName, not both" -}}
{{- end -}}
true
{{- end -}}
{{- end }}

{{/*
dfe-loader.clickhouseCaBundle -- "true" when the loader trusts a ClickHouse CA
file beside the system store, empty when the system store verifies the server alone.
*/}}
{{- define "dfe-loader.clickhouseCaBundle" -}}
{{- if include "dfe-loader.clickhouseTls" . -}}
{{- with .Values.clickhouse.tls.ca -}}
{{- if or .secretName .configMapName -}}true{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
dfe-loader.noCa -- "true" when nothing signs in-cluster certificates: no
clickhouse.tls.issuerRef and no internal CA, as with the edge module off.
*/}}
{{- define "dfe-loader.noCa" -}}
{{- $tls := .Values.clickhouse.tls | default dict -}}
{{- if not (or (dig "issuerRef" "name" "" $tls) (eq (toString (dig "internalCA" "present" false $tls)) "true")) -}}true{{- end -}}
{{- end }}

{{/*
dfe-loader.clickhouseHosts -- the one host:port the loader inserts into. The
address also selects the scheme: the loader turns TLS on for port 8443 or 9440,
or a *.clickhouse.cloud host (dfe-loader src/clickhouse/config.rs
host_implies_tls), so any other TLS address fails the render here.
*/}}
{{- define "dfe-loader.clickhouseHosts" -}}
{{- $port := .Values.clickhouse.port -}}
{{- if include "dfe-loader.clickhouseTls" . -}}
{{- $port = .Values.clickhouse.tls.port -}}
{{- if not (or (has (toString $port) (list "8443" "9440")) (contains "clickhouse.cloud" .Values.clickhouse.host)) -}}
{{- fail (printf "clickhouse.tls.port is %v, and dfe-loader turns TLS on only for 8443, 9440 or a clickhouse.cloud host -- it would dial %s in plaintext" $port .Values.clickhouse.host) -}}
{{- end -}}
{{- end -}}
{{- printf "%s:%v" .Values.clickhouse.host $port -}}
{{- end }}

{{/*
dfe-loader.env -- the loader container's env entries the thin chart's own env
does not carry. The thin chart carries the SASL and ClickHouse password
references (the contract's kafka and clickhouse groups), the namespace, the OTLP
identity and endpoint, and the version-check overrides. dfe-loader-env carries
these entries, each only while its condition holds, and the render refuses a
ClickHouse TLS setup the loader cannot dial.
*/}}
{{- define "dfe-loader.env" -}}
{{- $caBundle := include "dfe-loader.clickhouseCaBundle" . }}
{{- if eq (include "dfe-common.transport" .) "direct" }}
            # Receiver to loader over gRPC on the push port; the DLQ's kafka backend goes with the broker.
            - name: DFE_LOADER_TRANSPORT
              value: "grpc"
            - name: DFE_LOADER_GRPC__LISTEN
              value: {{ printf "0.0.0.0:%v" .Values.service.grpcPort | quote }}
            - name: DFE_LOADER_DLQ_MODE
              value: "disabled"
{{- if include "dfe-extras.inClusterTls" (dict "ctx" . "hop" "grpc") }}
{{- $mount := include "dfe-extras.tlsMountPath" . }}
            # scalo's server tls section for the Push listener, on the <fullname>-tls cert.
            {{- with include "dfe-common.tlsProfile" . }}
            - name: DFE_LOADER_GRPC__LISTEN_TLS__PROFILE
              value: {{ . | quote }}
            {{- end }}
            - name: DFE_LOADER_GRPC__LISTEN_TLS__CERT_FILE
              value: {{ printf "%s/tls.crt" $mount | quote }}
            - name: DFE_LOADER_GRPC__LISTEN_TLS__KEY_FILE
              value: {{ printf "%s/tls.key" $mount | quote }}
{{- else }}
            # Plaintext because inClusterTls.grpc is off or has no CA. Production refuses it without this.
            - name: DFE_LOADER_GRPC__ALLOW_INSECURE_TRANSPORT
              value: "true"
{{- end }}
{{- else }}
{{- $listener := include "dfe-extras.kafkaListener" . | fromJson }}
            # A bare KAFKA_BOOTSTRAP_SERVERS matches nothing; DFE_LOADER is the app's prefix.
            - name: DFE_LOADER_KAFKA_BROKERS
              value: {{ $listener.bootstrapServers | quote }}
            {{- if contains "SSL" (upper (toString $listener.securityProtocol)) }}
            # TLS listeners only: the app turns kafka.tls on from an SSL value and ignores any other.
            - name: DFE_LOADER_KAFKA_SECURITY_PROTOCOL
              value: {{ $listener.securityProtocol | quote }}
            {{- else if include "dfe-extras.kafkaPlaintext" . }}
            # Plaintext because the in-cluster listener has no TLS (dfe-extras.kafkaPlaintext). Production refuses it without this.
            - name: DFE_LOADER_KAFKA__ALLOW_INSECURE_TRANSPORT
              value: "true"
            {{- end }}
            {{- $tlsListener := dig "tls" "bootstrapServers" "" .Values.kafka }}
            {{- if and $tlsListener (eq $listener.bootstrapServers $tlsListener) }}
            # Strimzi's cluster CA, trusted alone, through the figment cascade's nested names.
            - name: DFE_LOADER_KAFKA__TLS__TRUST
              value: "bundle"
            - name: DFE_LOADER_KAFKA__TLS__CA_PATHS
              value: "/etc/dfe-kafka-ca/ca.crt"
            {{- end }}
{{- end }}
            # host:port in one string; hosts and protocol move together, and `__` nests protocol in the figment cascade.
            - name: DFE_LOADER_CLICKHOUSE_HOSTS
              value: {{ include "dfe-loader.clickhouseHosts" . | quote }}
            - name: DFE_LOADER_CLICKHOUSE__PROTOCOL
              value: "http"
            - name: DFE_LOADER_CLICKHOUSE_DATABASE
              value: {{ .Values.clickhouse.database | quote }}
            {{- $loader := dig "serviceUsers" "loader" dict .Values.clickhouse }}
            {{- if not $loader.user }}
            {{- fail "clickhouse.serviceUsers.loader.user is empty: dfe-loader connects as its own user, never the admin account" }}
            {{- end }}
            # Its own user, whose password is the Secret the contract's clickhouse group reads.
            - name: DFE_LOADER_CLICKHOUSE_USERNAME
              value: {{ $loader.user | quote }}
{{- if include "dfe-loader.clickhouseTls" . }}
            # scalo's client tls section under clickhouse.tls. Production refuses plaintext off loopback without it.
            - name: DFE_LOADER_CLICKHOUSE__TLS__ENABLED
              value: "true"
            {{- with include "dfe-common.tlsProfile" . }}
            - name: DFE_LOADER_CLICKHOUSE__TLS__PROFILE
              value: {{ . | quote }}
            {{- end }}
{{- if $caBundle }}
            # Trusted beside the system store, which ClickHouse Cloud's public chain still needs.
            - name: DFE_LOADER_CLICKHOUSE__TLS__CA_PATHS
              value: {{ printf "/etc/dfe-clickhouse-ca/%s" (.Values.clickhouse.tls.ca.dataKey | default "ca.crt") | quote }}
{{- end }}
{{- else if and (include "dfe-loader.noCa" .) (ne (toString .Values.clickhouse.mode) "external") }}
            # Plaintext because no internal CA is present. Production refuses it without this.
            - name: DFE_LOADER_CLICKHOUSE__ALLOW_INSECURE_TRANSPORT
              value: "true"
{{- end }}
{{- if (include "dfe-common.transportIsBus" .) }}
            # The per-app topic dfe-engine creates from the dfe-schemas topic set.
            - name: DFE_LOADER_DLQ_TOPIC
              value: {{ .Values.dlq.topic | quote }}
            - name: DFE_LOADER_DLQ_MODE
              value: {{ .Values.dlq.mode | quote }}
{{- end }}
{{- end -}}
