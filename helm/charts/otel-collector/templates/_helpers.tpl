{{/*
otel-collector.daemonsetContainerName -- the daemonset's container name. The
filelog exclude in configmap.yaml is built from it, because kubelet builds the
pod log path from the container name.
*/}}
{{- define "otel-collector.daemonsetContainerName" -}}
otel-collector
{{- end -}}

{{/*
otel-collector.ingressTokenDir -- where the ingress token Secret is mounted. The
extension's filename and the Deployment's mount both derive from it.
*/}}
{{- define "otel-collector.ingressTokenDir" -}}
/etc/otel-ingress
{{- end -}}

{{/*
otel-collector.clickhouseInClusterTLS -- "true" when the in-cluster ClickHouse
serves its native protocol over TLS, by the server side of
dfe-common.clickhouseTls. An external server stays on its own settings.
*/}}
{{- define "otel-collector.clickhouseInClusterTLS" -}}
{{- include "dfe-common.clickhouseTls" (dict "clickhouse" (.Values.clickhouse | default dict) "side" "server") -}}
{{- end -}}

{{/*
otel-collector.clickhouseNativePort -- the native port the collector dials: the
TLS port when the in-cluster server serves it, else clickhouse.nativePort.
*/}}
{{- define "otel-collector.clickhouseNativePort" -}}
{{- if include "otel-collector.clickhouseInClusterTLS" . -}}
{{- dig "tls" "nativePort" 9440 (.Values.clickhouse | default dict) -}}
{{- else -}}
{{- .Values.clickhouse.nativePort -}}
{{- end -}}
{{- end -}}

{{/*
otel-collector.clickhouseSecure -- "true" when the collector dials ClickHouse over
TLS: an in-cluster server serving it, or an external one clickhouse.tls.enabled
says speaks it. The server certificate is always verified, so a clickhouse.tls.verify
key fails the render: a private CA goes in clickhouse.tls.ca.
*/}}
{{- define "otel-collector.clickhouseSecure" -}}
{{- $ch := .Values.clickhouse | default dict -}}
{{- if hasKey (dig "tls" dict $ch) "verify" -}}
{{- fail "clickhouse.tls.verify is removed: the ClickHouse server certificate is always verified. Delete the key and set clickhouse.tls.ca to the CA that signed the server certificate" -}}
{{- end -}}
{{- $external := eq (toString (dig "mode" "" $ch)) "external" -}}
{{- if or (include "otel-collector.clickhouseInClusterTLS" .) (and $external (eq (toString (dig "tls" "enabled" false $ch)) "true")) -}}true{{- end -}}
{{- end -}}

{{/*
otel-collector.clickhouseQuery -- the query string the exporter and the sql_query
receiver append to the native address: secure=true when the server speaks TLS.
*/}}
{{- define "otel-collector.clickhouseQuery" -}}
{{- if include "otel-collector.clickhouseSecure" . -}}
?secure=true
{{- end -}}
{{- end -}}

{{/*
otel-collector.clickhouseCADir -- where the CA that signed ClickHouse's certificate
is mounted. SSL_CERT_DIR points at it, because the sql_query driver reads the
process's trust store.
*/}}
{{- define "otel-collector.clickhouseCADir" -}}
/etc/dfe-clickhouse-ca
{{- end -}}

{{/*
otel-collector.clickhouseCAKind -- "secret" when the in-cluster server's CA copy
is mounted, "configmap" when the deployment names a CA bundle of its own for an
external server, "" when the system roots are enough.
*/}}
{{- define "otel-collector.clickhouseCAKind" -}}
{{- $ca := dig "tls" "ca" dict (.Values.clickhouse | default dict) -}}
{{- if and (include "otel-collector.clickhouseInClusterTLS" .) $ca.secretName -}}secret
{{- else if and (include "otel-collector.clickhouseSecure" .) $ca.configMapName -}}configmap
{{- end -}}
{{- end -}}

{{/*
otel-collector.clickhouseUser / clickhouseSecret -- the collector's own
ClickHouse user and the Secret its password is in: exporters.clickhouse when
set, else clickhouse.serviceUsers.otelWriter. The admin account is refused.
*/}}
{{- define "otel-collector.clickhouseUser" -}}
{{- $user := .Values.exporters.clickhouse.username | default (dig "serviceUsers" "otelWriter" "user" "" .Values.clickhouse) -}}
{{- if not $user -}}
{{- fail "the collector has no ClickHouse user: set clickhouse.serviceUsers.otelWriter.user" -}}
{{- end -}}
{{- if eq $user (toString (dig "user" "" .Values.clickhouse)) -}}
{{- fail (printf "the collector's ClickHouse user is %q, the admin account dfe-engine alone holds -- it writes as clickhouse.serviceUsers.otelWriter" $user) -}}
{{- end -}}
{{- $user -}}
{{- end -}}

{{- define "otel-collector.clickhouseSecret" -}}
{{- $secret := .Values.exporters.clickhouse.passwordSecretName | default (dig "serviceUsers" "otelWriter" "passwordSecretName" "" .Values.clickhouse) -}}
{{- if not $secret -}}
{{- fail "the collector has no ClickHouse password Secret: set clickhouse.serviceUsers.otelWriter.passwordSecretName" -}}
{{- end -}}
{{- if eq $secret (toString (dig "passwordSecretName" "" .Values.clickhouse)) -}}
{{- fail (printf "the collector's ClickHouse password is %q, the admin Secret dfe-engine alone reads -- it writes as clickhouse.serviceUsers.otelWriter" $secret) -}}
{{- end -}}
{{- $secret -}}
{{- end -}}

{{/*
otel-collector.waitForEngine -- dfe-common.waitForEngine, rendered only while the
gateway connects to ClickHouse. The engine runs in the app namespace, not this
one. See docs/clickhouse-identity.md.
*/}}
{{- define "otel-collector.waitForEngine" -}}
{{- if or .Values.exporters.clickhouse.enabled .Values.clusterTelemetry.clickhouse.enabled }}
{{- $wait := deepCopy (.Values.waitForEngine | default dict) -}}
{{- $_ := set $wait "namespace" ($wait.namespace | default .Values.appNamespace | default (include "dfe-common.namespace" .)) -}}
{{- $values := merge (dict "waitForEngine" $wait) (omit .Values "waitForEngine") -}}
{{- include "dfe-common.waitForEngine" (dict "Values" $values "Chart" .Chart "Release" .Release "Template" .Template) -}}
{{- end }}
{{- end -}}

{{/*
otel-collector.kedaPort -- the gateway's plain OTLP/HTTP port for KEDA's metrics, which argocd/appsets/layer1-addons.yaml names too.
KEDA installs before the internal CA exists and sends scaler figures and no records.
*/}}
{{- define "otel-collector.kedaPort" -}}
4321
{{- end -}}

{{/*
otel-collector.validateKedaPort -- fail the render when another of the gateway's ports is KEDA's.
*/}}
{{- define "otel-collector.validateKedaPort" -}}
{{- $keda := include "otel-collector.kedaPort" . -}}
{{- $service := .Values.gateway.service -}}
{{- $ports := dict "gateway.service.grpcPort" $service.grpcPort "gateway.service.httpPort" $service.httpPort "gateway.service.prometheusPort" $service.prometheusPort "healthCheckPort" .Values.healthCheckPort -}}
{{- if .Values.otel.ingress.enabled -}}
{{- $_ := set $ports "otel.ingress.port" .Values.otel.ingress.port -}}
{{- end -}}
{{- range $key, $port := $ports -}}
{{- if eq (toString (int $port)) $keda -}}
{{- fail (printf "otel-collector: %s is %s, the port the gateway keeps for KEDA's metrics (otel-collector.kedaPort), so choose another" $key $keda) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
otel-collector.validateIngress -- the otel.ingress render guards. The messages
match the gateway chart's (helm/edge/gateway _routes.tpl) word for word.
*/}}
{{- define "otel-collector.validateIngress" -}}
{{- $ingress := .Values.otel.ingress -}}
{{- if not (kindIs "bool" $ingress.enabled) -}}
{{- fail (printf "otel.ingress.enabled is %v (a %s), not a bool -- a quoted \"false\" is a non-empty string and truthy, so it would publish OTLP ingest. Write true or false unquoted" $ingress.enabled (kindOf $ingress.enabled)) -}}
{{- end -}}
{{- if and $ingress.enabled (not $ingress.auth.remoteKey) -}}
{{- fail "otel.ingress.enabled is true and otel.ingress.auth.remoteKey is empty -- OTLP ingest from outside the cluster admits only a bearer token, and this key names where the deployment's secret store holds it. Store the token (property token) at a path such as <project>/<env>/otel/ingress and set otel.ingress.auth.remoteKey to it in the deploy repo's infra/common.yaml. There is no unauthenticated mode" -}}
{{- end -}}
{{- end -}}

{{/*
otel-collector.validatePriorityClass -- the API server refuses a created class
named system-* or valued above 1,000,000,000.
*/}}
{{- define "otel-collector.validatePriorityClass" -}}
{{- $pc := .Values.daemonset.priorityClass -}}
{{- if $pc.create -}}
{{- if not $pc.name -}}
{{- fail "daemonset.priorityClass.create is true and daemonset.priorityClass.name is empty -- name the class to create, or set create false" -}}
{{- end -}}
{{- if hasPrefix "system-" (toString $pc.name) -}}
{{- fail (printf "daemonset.priorityClass.name is %q -- the system- prefix is reserved for the cluster's own classes and the API server refuses to create one. Name a class of your own, or set daemonset.priorityClass.create false to use an existing one" (toString $pc.name)) -}}
{{- end -}}
{{- if or (le (int64 $pc.value) 0) (gt (int64 $pc.value) 1000000000) -}}
{{- fail (printf "daemonset.priorityClass.value is %v -- above 0 to outrank a pod that names no class, and at most 1000000000, the ceiling on a user-defined class" $pc.value) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
otel-collector.kafkaProvider -- the managed broker kafka.external.provider names,
or "" for a broker the stack deploys. Every managed provider speaks SASL_SSL.
*/}}
{{- define "otel-collector.kafkaProvider" -}}
{{- if eq (toString .Values.kafka.mode) "external" -}}
{{- dig "provider" "" (.Values.kafka.external | default dict) -}}
{{- end -}}
{{- end }}

{{/*
otel-collector.kafkaMechanism -- the SASL mechanism the kafka_metrics receiver
dials with: the explicit value, else the one the provider table derives for the
managed broker, else SCRAM-SHA-512 (the shipped broker's).
*/}}
{{- define "otel-collector.kafkaMechanism" -}}
{{- $provider := include "otel-collector.kafkaProvider" . -}}
{{- if .Values.clusterTelemetry.kafka.sasl.mechanism -}}
{{- .Values.clusterTelemetry.kafka.sasl.mechanism -}}
{{- else if $provider -}}
{{- include "dfe-common.kafkaSaslMechanism" $provider -}}
{{- else -}}
SCRAM-SHA-512
{{- end -}}
{{- end }}

{{/*
otel-collector.kafkaTLS -- "true" when kafka_metrics must dial TLS: asked for
explicitly, or the broker is a managed provider. Renders "" otherwise.
*/}}
{{- define "otel-collector.kafkaTLS" -}}
{{- if or .Values.clusterTelemetry.kafka.tls.enabled (include "otel-collector.kafkaProvider" .) (include "otel-collector.kafkaTlsListener" .) -}}
true
{{- end -}}
{{- end }}

{{/*
otel-collector.kafkaTlsListener -- "true" when kafka_metrics dials the in-cluster
broker's kafka.tls listener and verifies it against kafka.tls.caSecretName, the
rule dfe-extras.kafkaListener applies to the apps. Renders "" otherwise.
*/}}
{{- define "otel-collector.kafkaTlsListener" -}}
{{- $kafka := .Values.kafka | default dict -}}
{{- if and .Values.clusterTelemetry.kafka.enabled (dig "tls" "bootstrapServers" "" $kafka) (ne (toString $kafka.mode) "external") -}}
true
{{- end -}}
{{- end }}

{{/*
otel-collector.kafkaBrokers -- the bootstrap list kafka_metrics dials: the TLS
listener where kafkaTlsListener holds, else kafka.bootstrapServers.
*/}}
{{- define "otel-collector.kafkaBrokers" -}}
{{- if include "otel-collector.kafkaTlsListener" . -}}
{{- .Values.kafka.tls.bootstrapServers -}}
{{- else -}}
{{- .Values.kafka.bootstrapServers -}}
{{- end -}}
{{- end }}

{{/* The mount the kafka_metrics receiver reads the broker CA from. */}}
{{- define "otel-collector.kafkaCADir" -}}
/etc/dfe-kafka-ca
{{- end }}

{{/*
otel-collector.validateProviderLogs -- the providerLogs render guards. A flavour
that names a source it cannot read fails the render.
*/}}
{{- define "otel-collector.validateProviderLogs" -}}
{{- $pl := .Values.clusterTelemetry.providerLogs -}}
{{- if not (has $pl.flavour (list "none" "aws" "azure" "gcp" "rancher")) -}}
{{- fail (printf "clusterTelemetry.providerLogs.flavour is %q -- one of none, aws, azure, gcp, rancher" (toString $pl.flavour)) -}}
{{- end -}}
{{- if eq $pl.flavour "aws" -}}
{{- if not $pl.aws.region -}}
{{- fail "clusterTelemetry.providerLogs.flavour is aws and aws.region is empty -- the receiver cannot pick a region for itself" -}}
{{- end -}}
{{- if not (or $pl.aws.eksAuditLogGroup $pl.aws.cloudTrailLogGroup) -}}
{{- fail "clusterTelemetry.providerLogs.flavour is aws and no log group is named -- set aws.eksAuditLogGroup and/or aws.cloudTrailLogGroup (the cloud root outputs both)" -}}
{{- end -}}
{{- end -}}
{{- if and (eq $pl.flavour "azure") (not $pl.azure.connectionSecretName) -}}
{{- fail "clusterTelemetry.providerLogs.flavour is azure and azure.connectionSecretName is empty -- name the Secret holding the Event Hub connection string" -}}
{{- end -}}
{{- if and (eq $pl.flavour "gcp") (not $pl.gcp.subscription) -}}
{{- fail "clusterTelemetry.providerLogs.flavour is gcp and gcp.subscription is empty -- name the Pub/Sub subscription as projects/<project>/subscriptions/<name>" -}}
{{- end -}}
{{- if and (eq $pl.flavour "rancher") (not $pl.rancher.auditLogPath) -}}
{{- fail "clusterTelemetry.providerLogs.flavour is rancher and rancher.auditLogPath is empty -- name the kube-apiserver audit log file" -}}
{{- end -}}
{{- end -}}

{{/* The provider-logs workloads' ServiceAccount, separate so a cloud role bound to it reaches nothing else. */}}
{{- define "otel-collector.providerLogsServiceAccount" -}}
{{- printf "%s-provider-logs" (include "dfe-common.fullname" .) -}}
{{- end -}}

{{/* The gnmic workload's ServiceAccount, separate from the shared account the cluster-wide read role binds to. */}}
{{- define "otel-collector.gnmicServiceAccount" -}}
{{- printf "%s-gnmic" (include "dfe-common.fullname" .) -}}
{{- end -}}

{{/* otel-collector.validateGnmic -- gnmic exits with no target, so an enabled block with none fails the render. */}}
{{- define "otel-collector.validateGnmic" -}}
{{- if and .Values.gnmic.enabled (empty .Values.gnmic.targets) -}}
{{- fail "gnmic.enabled is true and gnmic.targets is empty -- gnmic exits with no device to subscribe to, so name at least one" -}}
{{- end -}}
{{- end -}}

{{/*
otel-collector.otlpTls -- "true" when the gateway serves OTLP over TLS, on 4317 and 4318.
*/}}
{{- define "otel-collector.otlpTls" -}}
{{- include "dfe-common.inClusterTls" (dict "ctx" . "hop" "otlp") -}}
{{- end }}

{{/*
otel-collector.hyperdxTls -- "true" when the dfe-services job scrapes dfe-hyperdx over HTTPS.
*/}}
{{- define "otel-collector.hyperdxTls" -}}
{{- if .Values.clusterTelemetry.dfeServices.enabled -}}
{{- include "dfe-common.inClusterTls" (dict "ctx" . "hop" "hyperdx") -}}
{{- end -}}
{{- end }}

{{/*
otel-collector.gatewayTls -- "true" when the gateway mounts its certificate: to serve OTLP, or for the CA it scrapes with.
*/}}
{{- define "otel-collector.gatewayTls" -}}
{{- if or (include "otel-collector.otlpTls" .) (include "otel-collector.hyperdxTls" .) -}}true{{- end -}}
{{- end }}

{{/*
otel-collector.otlpTlsDir -- where the gateway mounts its certificate, and each agent the CA it verifies it with.
*/}}
{{- define "otel-collector.otlpTlsDir" -}}
/etc/otel-tls
{{- end }}

{{/*
otel-collector.gatewayServerTls -- the tls block of each in-cluster OTLP receiver, 4317 and 4318.
*/}}
{{- define "otel-collector.gatewayServerTls" -}}
tls:
  cert_file: {{ include "otel-collector.otlpTlsDir" . }}/tls.crt
  key_file: {{ include "otel-collector.otlpTlsDir" . }}/tls.key
  min_version: "1.3"
  # A renewed certificate is served without a restart.
  reload_interval: 5m
{{- end }}

{{/*
otel-collector.gatewayClientTls -- the tls block of an exporter that dials the gateway on 4317.
*/}}
{{- define "otel-collector.gatewayClientTls" -}}
tls:
  {{- if include "otel-collector.otlpTls" . }}
  ca_file: {{ include "otel-collector.otlpTlsDir" . }}/ca.crt
  min_version: "1.3"
  {{- else }}
  insecure: true
  {{- end }}
{{- end }}

{{/*
otel-collector.gatewayCaVolume, otel-collector.gatewayCaMount -- the CA alone, for an agent that dials the gateway.
Required, so the pod waits for cert-manager.
*/}}
{{- define "otel-collector.gatewayCaVolume" -}}
{{- if include "otel-collector.otlpTls" . -}}
- name: gateway-ca
  secret:
    secretName: {{ include "dfe-common.fullname" . }}-gateway-tls
    defaultMode: 0440
    items:
      - key: ca.crt
        path: ca.crt
{{- end -}}
{{- end }}
{{- define "otel-collector.gatewayCaMount" -}}
{{- if include "otel-collector.otlpTls" . -}}
- name: gateway-ca
  mountPath: {{ include "otel-collector.otlpTlsDir" . }}
  readOnly: true
{{- end -}}
{{- end }}
