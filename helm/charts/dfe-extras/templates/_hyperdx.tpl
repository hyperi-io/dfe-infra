{{/*
The engine's JWKS endpoint, which oidc-proxy mode verifies every token against.

An explicit dfeAuth.engineJwksUrl wins, for an engine outside the cluster. Otherwise
it is derived from the engine's service, defaulting to this release's namespace so a
co-deployed engine needs no configuration at all. https once the engine serves TLS.
*/}}
{{- define "hyperdx.engineJwksUrl" -}}
{{- with .Values.dfeAuth.engineJwksUrl -}}
{{ . }}
{{- else -}}
{{- $ns := .Values.dfeAuth.engineNamespace | default .Release.Namespace -}}
{{- $scheme := ternary "https" "http" (eq (include "dfe-extras.inClusterTls" (dict "ctx" . "hop" "engine")) "true") -}}
{{- printf "%s://%s.%s.svc.cluster.local:%v/.well-known/jwks.json" $scheme .Values.dfeAuth.engineService $ns .Values.dfeAuth.enginePort -}}
{{- end -}}
{{- end -}}

{{/*
hyperdx.inClusterCa -- "true" when Node trusts the in-cluster CA from the <fullname>-tls Secret: the engine's JWKS or
the fork's own API is on TLS.
*/}}
{{- define "hyperdx.inClusterCa" -}}
{{- if or (include "dfe-extras.inClusterTls" (dict "ctx" . "hop" "engine")) (include "dfe-extras.inClusterTls" (dict "ctx" . "hop" "hyperdx")) -}}true{{- end -}}
{{- end -}}

{{/*
hyperdx.clickhouseCa -- "true" when a ClickHouse CA is mounted for Node to
trust, empty otherwise.

dfe-common.clickhouseTls decides TLS, so the CA is mounted exactly when the
engine hands out an https connection.
*/}}
{{- define "hyperdx.clickhouseCa" -}}
{{- if include "dfe-common.clickhouseTls" (dict "clickhouse" .Values.clickhouse "side" "client") -}}
{{- $ca := .Values.clickhouse.tls.ca | default dict -}}
{{- if or $ca.secretName $ca.configMapName -}}true{{- end -}}
{{- end -}}
{{- end -}}

{{/*
hyperdx.env -- the hyperdx container's env entries. It sets no
OTEL_EXPORTER_OTLP_ENDPOINT, which the thin chart's env sets from telemetry.mode,
no CLICKHOUSE_PORT or CLICKHOUSE_DB, which HyperDX never reads (CLICKHOUSE_HOST
carries the port), and no DEFAULT_CONNECTIONS or DEFAULT_SOURCES, because
dfe-engine serves each team its own connection. For the same reason it sets no
CLICKHOUSE_USER or CLICKHOUSE_PASSWORD: nothing the image runs reads them.
dfe-hyperdx-env carries the literal entries. The secret references and
MONGO_URI, which the kubelet expands, stay in the thin chart's env.
*/}}
{{- define "hyperdx.env" -}}
{{- $clickhouseCa := include "hyperdx.clickhouseCa" . }}
            # Off unless a deployer opts in with usageStats.enabled. Upstream defaults it on, reporting team, user and source
            # counts and hostnames to a third party (docs/observability/README.md).
            - name: USAGE_STATS_ENABLED
              value: {{ .Values.usageStats.enabled | default false | quote }}
            # A URL: HyperDX refuses webhooks aimed at this host:port only when the value parses as one, and a bare host name registers no refusal at all.
            # It names the port the server listens on, so a TLS server's 8443 is refused rather than its closed 8123.
            {{- $clickhouseTls := eq (include "dfe-common.clickhouseTls" (dict "clickhouse" .Values.clickhouse "side" "client")) "true" }}
            - name: CLICKHOUSE_HOST
              value: {{ printf "%s://%s:%v" (ternary "https" "http" $clickhouseTls) .Values.clickhouse.host (ternary .Values.clickhouse.tls.port .Values.clickhouse.port $clickhouseTls) | quote }}
            {{- if $clickhouseCa }}
            {{- if and (include "hyperdx.inClusterCa" .) (dig "issuerRef" "name" "" .Values.clickhouse.tls) (ne (dig "issuerRef" "name" "" .Values.clickhouse.tls) (dig "issuerRef" "name" "" (.Values.inClusterTls | default dict))) }}
            {{- fail "clickhouse.tls.issuerRef and inClusterTls.issuerRef name different CAs, and Node trusts one extra CA file -- give both the same issuer" }}
            {{- end }}
            # Added to Node's bundled roots, not in place of them, for every
            # process in the image: the ClickHouse client and proxy verify 8443.
            - name: NODE_EXTRA_CA_CERTS
              value: {{ printf "/etc/dfe/clickhouse-ca/%s" (.Values.clickhouse.tls.ca.dataKey | default "ca.crt") | quote }}
            {{- else if include "hyperdx.inClusterCa" . }}
            # The in-cluster CA, beside Node's bundled roots, for the engine's https JWKS.
            - name: NODE_EXTRA_CA_CERTS
              value: {{ printf "%s/ca.crt" (include "dfe-extras.tlsMountPath" .) | quote }}
            {{- end }}
            {{- if .Values.mongodb.passwordSecretName }}
            # Declared before MONGO_URI: kubelet $(VAR) expansion reads only earlier env. Referenced only when the deploy
            # projects the secret, since an absent one leaves the pod in CreateContainerConfigError.
            - name: MONGO_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: {{ .Values.mongodb.passwordSecretName }}
                  key: {{ .Values.mongodb.passwordSecretKey | default "password" }}
            {{- end }}
            - name: MONGO_URI
              value: {{ .Values.mongodb.uri | quote }}
            # Unset, the image signs sessions with a key published in upstream's source.
            - name: EXPRESS_SESSION_SECRET
              valueFrom:
                secretKeyRef:
                  name: {{ .Values.sessionSecret.name }}
                  key: {{ .Values.sessionSecret.key }}
            # Unset, the image stores third-party tokens in plain text.
            - name: TOKEN_ENCRYPTION_KEY
              valueFrom:
                secretKeyRef:
                  name: {{ .Values.tokenEncryption.name }}
                  key: {{ .Values.tokenEncryption.key }}
            {{- if .Values.dashboards.enabled }}
            # Setting the directory is what starts the provisioner: entry.prod.sh
            # launches the provision-dashboards task only when it is present.
            - name: DASHBOARD_PROVISIONER_DIR
              value: {{ .Values.dashboards.mountPath | quote }}
            {{- if .Values.dashboards.allTeams }}
            - name: DASHBOARD_PROVISIONER_ALL_TEAMS
              value: "true"
            {{- end }}
            {{- if .Values.dashboards.requireRefs }}
            - name: DASHBOARD_PROVISIONER_REQUIRE_REFS
              value: "true"
            {{- end }}
            {{- end }}
            {{- if .Values.dfeAuth.enabled }}
            - name: DFE_AUTH_MODE
              value: {{ .Values.dfeAuth.mode | quote }}
            {{- if eq .Values.dfeAuth.mode "oidc-proxy" }}
            # Required in this mode: the fork throws without it and the middleware
            # turns that into a silent fall-through, so every request 401s.
            - name: DFE_ENGINE_JWKS_URL
              value: {{ include "hyperdx.engineJwksUrl" . | quote }}
            {{- with .Values.dfeAuth.engineIssuer }}
            - name: DFE_ENGINE_ISSUER
              value: {{ . | quote }}
            {{- end }}
            {{- else }}
            # header-dev only; oidc-proxy ignores these entirely.
            - name: DFE_AUTH_HEADER_EMAIL
              value: {{ .Values.dfeAuth.headerEmail | quote }}
            - name: DFE_AUTH_HEADER_GROUPS
              value: {{ .Values.dfeAuth.headerGroups | quote }}
            {{- end }}
            - name: DFE_AUTH_DEFAULT_TEAM
              value: {{ .Values.dfeAuth.defaultTeam | quote }}
            {{- end }}
            {{- if .Values.localAuthPages.enabled }}
            # Opt-in local login/register pages until the deployment's OIDC
            # wiring lands; read per request, so no image rebuild.
            - name: DFE_LOCAL_AUTH_PAGES
              value: "true"
            {{- end }}
            {{- $tls := eq (include "dfe-extras.inClusterTls" (dict "ctx" . "hop" "hyperdx")) "true" }}
            {{- range $probe := list "startupProbe" "livenessProbe" "readinessProbe" }}
            {{- $scheme := dig "httpGet" "scheme" "HTTP" (get $.Values $probe | default dict) }}
            {{- if ne $scheme (ternary "HTTPS" "HTTP" $tls) }}
            {{- fail (printf "dfe-hyperdx: %s dials %s, and inClusterTls (enabled, hyperdx, the CA) makes the port %s -- set %s.httpGet.scheme to match in the deploy repo's apps/dfe-hyperdx values" $probe $scheme (ternary "HTTPS" "HTTP" $tls) $probe) }}
            {{- end }}
            {{- end }}
            {{- if $tls }}
            # One pair serves the app's 8080 and the API's 8000. HyperDX reads it again every 30 seconds.
            - name: HYPERDX_TLS_CERT_PATH
              value: {{ printf "%s/tls.crt" (include "dfe-extras.tlsMountPath" .) | quote }}
            - name: HYPERDX_TLS_KEY_PATH
              value: {{ printf "%s/tls.key" (include "dfe-extras.tlsMountPath" .) | quote }}
            - name: HYPERDX_TLS_PROFILE
              value: {{ include "dfe-extras.tlsProfile" . | quote }}
            {{- end }}
            # Post-login redirects and the session cookie anchor on this URL;
            # the image's localhost default breaks both behind the gateway.
            - name: FRONTEND_URL
              {{- /* No domain means no derived URL: "https://hyperdx." would anchor redirects and the session cookie on a host that does not resolve, and the image's own localhost default is closer to right in that deployment. */}}
              value: {{ .Values.frontendUrl | default (empty .Values.domain | ternary "" (printf "https://%s.%s" (coalesce .Values.hyperdxHostname (dig "hyperdx" "hyperdx" (.Values.hostnames | default dict))) .Values.domain)) | quote }}
            # Link-back origin so the embedded HyperDX opens created rules in the
            # DFE UI; needed when dfe-ui and HyperDX are on separate subdomains.
            # next-runtime-env reads it per request, so no image rebuild.
            - name: NEXT_PUBLIC_DFE_UI_BASE_URL
              value: {{ .Values.dfeUiBaseUrl | default (empty .Values.domain | ternary "" (printf "https://%s.%s" (coalesce .Values.dfeHostname (dig "dfe" "dfe" (.Values.hostnames | default dict))) .Values.domain)) | quote }}
{{- end -}}
