{{/*
dfe-receiver.env -- the receiver container's env entries the thin chart's own env
does not carry. The thin chart carries the SASL secret references (the
contract's kafka group), the namespace, the OTLP identity and endpoint, and the
version-check overrides. There is no DFE_RECEIVER_BIND_ADDRESS: the contract
fixes the http port at 8080, the app's own default bind address.
dfe-receiver-env carries these entries: the record cap always, the rest each only
while its condition holds.
*/}}
{{- define "dfe-receiver.env" -}}
{{- $door := int64 (.Values.maxBodySize | default 0) }}
{{- if le $door 0 }}
{{- fail (printf "maxBodySize must be a positive whole number of bytes, got %v" .Values.maxBodySize) }}
{{- end }}
            # The DFE-wide record cap, decimal so a whole Kafka message fits an 8 MiB broker with its framing.
            - name: DFE_RECEIVER_MAX_BODY_SIZE
              value: {{ $door | quote }}
            {{- range $name, $value := include "dfe-extras.otlpTlsEnv" . | fromYaml }}
            - name: {{ $name }}
              value: {{ $value | quote }}
            {{- end }}
{{- if (include "dfe-common.transportIsBus" .) }}
{{- $listener := include "dfe-extras.kafkaListener" . | fromJson }}
            # A bare KAFKA_BOOTSTRAP_SERVERS is read by nothing; DFE_RECEIVER is the app's prefix.
            - name: DFE_RECEIVER_KAFKA_BROKERS
              value: {{ $listener.bootstrapServers | quote }}
            {{- if contains "SSL" (upper (toString $listener.securityProtocol)) }}
            # TLS listeners only: the app sets kafka.tls.enabled from this, so a plaintext value would turn TLS off.
            - name: DFE_RECEIVER_KAFKA_SECURITY_PROTOCOL
              value: {{ $listener.securityProtocol | quote }}
            {{- end }}
            {{- with .Values.kafka.messageMaxBytes }}
            {{- if lt (int64 .) 8388608 }}
            {{- fail (printf "kafka.messageMaxBytes is %v, below the 8388608 every DFE broker must accept" .) }}
            {{- end }}
            {{- if le (int64 .) $door }}
            {{- fail (printf "kafka.messageMaxBytes is %v, not above the %v-byte record cap, so an admitted record could not land" . $door) }}
            {{- end }}
            {{- end }}
{{- end }}
{{- if eq (include "dfe-common.transport" .) "direct" }}
            {{- $config := mergeOverwrite (deepCopy (.Values.config | default dict)) (deepCopy (.Values.configOverrides | default dict)) }}
            {{- if or (include "dfe-extras.relayReady" .) (eq (toString (dig "wec" "enabled" false $config)) "true") }}
            # The receiver loads no Windows event listener and no relay with the DLQ off, so here it goes to files.
            - name: DFE_RECEIVER_DLQ_ENABLED
              value: "true"
            - name: DFE_RECEIVER_DLQ_MODE
              value: "file_only"
            {{- else }}
            # The DLQ's kafka backend goes with the broker; the receiver's DLQ modes have no "disabled".
            - name: DFE_RECEIVER_DLQ_ENABLED
              value: "false"
            {{- end }}
{{- if include "dfe-common.inClusterTls" (dict "ctx" . "hop" "grpc") }}
            # The in-cluster CA, trusted alone. Set, loader.address is dialled over https.
            - name: DFE_RECEIVER_LOADER__GRPC_TLS__TRUST
              value: "bundle"
            - name: DFE_RECEIVER_LOADER__GRPC_TLS__CA_PATHS
              value: {{ printf "%s/ca.crt" (include "dfe-extras.tlsMountPath" .) | quote }}
{{- end }}
{{- else }}
            # The per-app topic dfe-engine creates from the dfe-schemas topic set.
            - name: DFE_RECEIVER_DLQ_TOPIC
              value: {{ .Values.dlq.topic | quote }}
            - name: DFE_RECEIVER_DLQ_MODE
              value: {{ .Values.dlq.mode | quote }}
{{- end }}
{{- if eq (toString (dig "provider" "" (.Values.secrets | default dict))) "aws" }}
            # The region of the Secrets Manager store each bearer listener's aws: secret_source reads.
            - name: AWS_REGION
              value: {{ required "secrets.region is empty: with secrets.provider aws the receiver cannot read its bearer-token secrets" .Values.secrets.region | quote }}
{{- end }}
{{- end -}}
