{{/*
dfe-engine.appEnv -- APP_ENV from .Values.env, for the sidecars on the engine image. The thin charts take the same
expression from argocd/values/apps/_common.yaml, and test_apps_common.py holds the two equal. scalo runs a process with
no APP_ENV as development, which skips its production-only refusals.
*/}}
{{- define "dfe-engine.appEnv" -}}
{{- $e := lower (trim (toString .Values.env)) -}}
- name: APP_ENV
  value: {{ ternary $e "production" (has $e (list "dev" "development" "local" "test" "ci")) | quote }}
{{- end -}}

{{/*
dfe-engine.clickhouseAuthEnv -- the admin account the engine connects to ClickHouse as, to create every other user.
No other workload takes it: the hunt runner and the keda shim connect as their own users (serviceClickhouseAuthEnv).
Emits nothing when clickhouse.user is unset, which leaves the previous passwordless behaviour intact for a server
that accepts it.
*/}}
{{- define "dfe-engine.clickhouseAuthEnv" -}}
{{- with .Values.clickhouse.user }}
{{- /* DFE_ENGINE_CLICKHOUSE_USERNAME, not _USER: the settings field is `username`
       (ClickHouseSettings) and the loader takes the field name verbatim, so
       _USER is accepted silently and leaves the client on `default`. */}}
- name: DFE_ENGINE_CLICKHOUSE_USERNAME
  value: {{ . | quote }}
{{- end }}
{{- with .Values.clickhouse.passwordSecretName }}
- name: DFE_ENGINE_CLICKHOUSE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ . }}
      key: {{ $.Values.clickhouse.passwordSecretKey | default "password" }}
{{- end }}
{{- end }}

{{/*
dfe-engine.serviceClickhouseAuthEnv -- an app's own ClickHouse user, in place of clickhouseAuthEnv. Takes the
identity (dict "user" "passwordSecretName" "passwordSecretKey"). The password is the Secret the engine adopts for
that user.
*/}}
{{- define "dfe-engine.serviceClickhouseAuthEnv" -}}
- name: DFE_ENGINE_CLICKHOUSE_USERNAME
  value: {{ .user | quote }}
- name: DFE_ENGINE_CLICKHOUSE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .passwordSecretName }}
      key: {{ .passwordSecretKey | default "password" }}
{{- end }}

{{/*
dfe-engine.huntRunnerClickhouseAuthEnv -- the hunt runner's own ClickHouse user.
*/}}
{{- define "dfe-engine.huntRunnerClickhouseAuthEnv" -}}
{{- include "dfe-engine.serviceClickhouseAuthEnv" .Values.huntRunner.clickhouse }}
{{- end }}

{{/*
dfe-engine.clickhousePasswordSecret -- the Secret one app's ClickHouse password
lives in, which both the engine and that app's pod read. Takes (dict "ctx" .
"name" <Secret> "key" <data key> "password" <pinned value, or empty>).

Generated in-cluster by ESO's Password generator with refreshPolicy CreatedOnce, so a sync never changes the value
under the two pods (docs/deployment/README.md, Secrets store). A pinned password renders a plain Secret instead.
*/}}
{{- define "dfe-engine.clickhousePasswordSecret" -}}
{{- if .password }}
apiVersion: v1
kind: Secret
metadata:
  name: {{ .name }}
  labels:
    {{- include "dfe-common.labels" .ctx | nindent 4 }}
  annotations:
    # keep: a reinstall that minted a different password would leave the engine
    # and the app on two values until both rolled.
    helm.sh/resource-policy: keep
type: Opaque
stringData:
  {{ .key }}: {{ .password | quote }}
{{- else }}
apiVersion: generators.external-secrets.io/v1alpha1
kind: Password
metadata:
  name: {{ .name }}-gen
  labels:
    {{- include "dfe-common.labels" .ctx | nindent 4 }}
spec:
  length: 32
  digits: 5
  symbols: 0          # alphanumeric -- the value is a ClickHouse password passed through env
  noUpper: false
  allowRepeat: true
---
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata:
  name: {{ .name }}
  labels:
    {{- include "dfe-common.labels" .ctx | nindent 4 }}
  annotations:
    # The Secret carries ESO's ownerReference, so deleting this ExternalSecret by
    # hand garbage-collects the password with it.
    helm.sh/resource-policy: keep
spec:
  refreshPolicy: CreatedOnce
  refreshInterval: "0"
  target:
    name: {{ .name }}
    creationPolicy: Owner
    template:
      engineVersion: v2
      data:
        {{ .key }}: "{{ `{{ .password }}` }}"
  dataFrom:
    - sourceRef:
        generatorRef:
          apiVersion: generators.external-secrets.io/v1alpha1
          kind: Password
          name: {{ .name }}-gen
{{- end }}
{{- end }}

{{/*
dfe-engine.isDevPosture -- non-empty when `env` is a posture the engine treats as dev: the list its is_dev_posture
uses (dfe-engine #300), compared trimmed and lower-cased.
*/}}
{{- define "dfe-engine.isDevPosture" -}}
{{- if has (lower (trim (toString .Values.env))) (list "dev" "development" "local" "test" "ci") }}true{{ end }}
{{- end -}}

{{/*
dfe-engine.docsEnabled -- api.docsEnabled as "true" or "false", or empty when unset, which leaves the engine to
serve /docs and /redoc on a dev posture only.

Anything else fails the render: the gateway and the links page read the same key (argocd/values/common.yaml) and
must agree with the engine.
*/}}
{{- define "dfe-engine.docsEnabled" -}}
{{- $v := toString .Values.api.docsEnabled -}}
{{- if has $v (list "true" "false") -}}
{{ $v }}
{{- else if not (has $v (list "" "<nil>")) -}}
{{- fail (printf "api.docsEnabled is %q -- it takes true, false or empty (served on a dev posture only), because the engine, the gateway and the links page each read it and must agree" $v) -}}
{{- end -}}
{{- end -}}

{{/*
dfe-engine.optionalBool -- an optional engine switch as "true" or "false", or
empty when unset. Takes (dict "key" <values path> "value" <value>).

The engine reads any word but true, 1 and yes as false, so a typo would turn a
protection off without a word; it fails the render instead.
*/}}
{{- define "dfe-engine.optionalBool" -}}
{{- $v := toString .value -}}
{{- if has $v (list "true" "false") -}}
{{ $v }}
{{- else if not (has $v (list "" "<nil>")) -}}
{{- fail (printf "%s is %q -- it takes true, false or empty for the engine's default" .key $v) -}}
{{- end -}}
{{- end -}}

{{/*
dfe-engine.optionalCount -- an optional whole-number engine setting, or empty
when unset. Takes (dict "key" <values path> "value" <value> "min" <floor>).

A number from a values file arrives as a float64, which renders 1e+06 bare and
the engine cannot parse; one under the engine's own floor stops the engine at
startup, so both fail the render by name instead.
*/}}
{{- define "dfe-engine.optionalCount" -}}
{{- $v := .value -}}
{{- $s := toString $v -}}
{{- if kindIs "float64" $v -}}
{{- if ne $v (float64 (int64 $v)) -}}
{{- fail (printf "%s is %v -- it takes a whole number" .key $v) -}}
{{- end -}}
{{- $s = toString (int64 $v) -}}
{{- end -}}
{{- if not (has $s (list "" "<nil>")) -}}
{{- if not (regexMatch "^[0-9]+$" $s) -}}
{{- fail (printf "%s is %q -- it takes a whole number" .key $s) -}}
{{- end -}}
{{- if lt (atoi $s) (int .min) -}}
{{- fail (printf "%s is %s -- the engine refuses anything under %d" .key $s (int .min)) -}}
{{- end -}}
{{ $s }}
{{- end -}}
{{- end -}}

{{/*
dfe-engine.optionalNumber -- an optional decimal engine setting, or empty when
unset. Takes (dict "key" <values path> "value" <value>). The engine checks the
range at startup; a value that is not a number fails the render by name.
*/}}
{{- define "dfe-engine.optionalNumber" -}}
{{- $s := toString .value -}}
{{- if not (has $s (list "" "<nil>")) -}}
{{- if not (regexMatch "^[0-9]+(\\.[0-9]+)?$" $s) -}}
{{- fail (printf "%s is %q -- it takes a number" .key $s) -}}
{{- end -}}
{{ $s }}
{{- end -}}
{{- end -}}

{{/*
dfe-engine.huntSmoothingEnv -- the hunts.smoothing settings from
huntRunner.smoothing, for the engine and the hunt runner alike: the runner moves
the offsets, and the engine API reads the same switch to report next due.
*/}}
{{- define "dfe-engine.huntSmoothingEnv" -}}
{{- $sm := .Values.huntRunner.smoothing | default dict -}}
{{- if eq (include "dfe-engine.optionalBool" (dict "key" "huntRunner.smoothing.enabled" "value" $sm.enabled)) "true" }}
- name: DFE_ENGINE_HUNTS_SMOOTHING_ENABLED
  value: "true"
{{- end }}
{{- range $pair := list (list "cycleSeconds" "CYCLE_SECONDS") (list "costQuantile" "COST_QUANTILE") (list "maxStepFraction" "MAX_STEP_FRACTION") (list "hysteresis" "HYSTERESIS") (list "weightMemory" "WEIGHT_MEMORY") }}
{{- with (include "dfe-engine.optionalNumber" (dict "key" (printf "huntRunner.smoothing.%s" (index $pair 0)) "value" (get $sm (index $pair 0)))) }}
- name: DFE_ENGINE_HUNTS_SMOOTHING_{{ index $pair 1 }}
  value: {{ . | quote }}
{{- end }}
{{- end }}
{{- range $c := list (list "bucketSeconds" "BUCKET_SECONDS" 1) (list "windowDays" "WINDOW_DAYS" 1) (list "cooldownCycles" "COOLDOWN_CYCLES" 0) (list "memoryCapBytes" "MEMORY_CAP_BYTES" 0) (list "horizonMaxSeconds" "HORIZON_MAX_SECONDS" 1) }}
{{- with (include "dfe-engine.optionalCount" (dict "key" (printf "huntRunner.smoothing.%s" (index $c 0)) "value" (get $sm (index $c 0)) "min" (index $c 2))) }}
- name: DFE_ENGINE_HUNTS_SMOOTHING_{{ index $c 1 }}
  value: {{ . | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
dfe-engine.huntAutodisableEnv -- the hunts.autodisable settings from
huntRunner.autodisable, for the hunt runner only: it stops the hunt, and the
engine pod never reads them. A switch set to false renders "false", because the
engine's default is on.
*/}}
{{- define "dfe-engine.huntAutodisableEnv" -}}
{{- $ad := .Values.huntRunner.autodisable | default dict -}}
{{- with (include "dfe-engine.optionalBool" (dict "key" "huntRunner.autodisable.enabled" "value" $ad.enabled)) }}
- name: DFE_ENGINE_HUNTS_AUTODISABLE_ENABLED
  value: {{ . | quote }}
{{- end }}
{{- range $c := list (list "failures" "FAILURES") (list "windowSeconds" "WINDOW_SECONDS") }}
{{- with (include "dfe-engine.optionalCount" (dict "key" (printf "huntRunner.autodisable.%s" (index $c 0)) "value" (get $ad (index $c 0)) "min" 1)) }}
- name: DFE_ENGINE_HUNTS_AUTODISABLE_{{ index $c 1 }}
  value: {{ . | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
dfe-engine.e2eServer -- non-empty when this deployment runs in the e2e posture.

The posture mounts the engine's unauthenticated /api/e2e routes, whose seed scripts wipe every account, so anything
but a dev posture fails the render. An appset parameter can arrive as a bool or a string, so the value is compared
as text: only true turns it on, and anything but false or empty is refused.
*/}}
{{- define "dfe-engine.e2eServer" -}}
{{- $value := toString .Values.e2eServer -}}
{{- if eq $value "true" -}}
{{- if not (include "dfe-engine.isDevPosture" .) -}}
{{- fail (printf "e2eServer is on and env is %q: the e2e seed routes wipe every account, so they render only on a dev posture (dev, development, local, test, ci)" (toString .Values.env)) -}}
{{- end -}}
true
{{- else if not (has $value (list "false" "" "<nil>")) -}}
{{- fail (printf "e2eServer must be true or false, got %q" $value) -}}
{{- end -}}
{{- end -}}

{{/*
dfe-engine.secretsOnAws -- non-empty when the engine keeps what it mints in AWS
Secrets Manager (secrets.provider aws), which layer2-apps.yaml sets from the
cluster secret's engine_secrets_prefix.

Empty keeps the files on the engine's config mount. Any other provider fails
the render: nothing here wires its address or credentials.
*/}}
{{- define "dfe-engine.secretsOnAws" -}}
{{- $provider := toString (dig "provider" "" (.Values.secrets | default dict)) -}}
{{- if eq $provider "aws" -}}
true
{{- else if not (has $provider (list "" "<nil>")) -}}
{{- fail (printf "secrets.provider is %q -- dfe-extras wires aws, or empty for files on the engine's config mount" $provider) -}}
{{- end -}}
{{- end -}}

{{/*
dfe-engine.secretsStoreEnv -- where the engine's secrets store is, for the engine
and the hunt runner alike: the Secrets Manager region and name prefix on aws, the
file provider's directory otherwise.
*/}}
{{- define "dfe-engine.secretsStoreEnv" -}}
{{- if include "dfe-engine.secretsOnAws" . -}}
{{- $store := .Values.secrets -}}
- name: DFE_ENGINE_SECRETS_PROVIDER
  value: "aws"
- name: DFE_ENGINE_SECRETS_REGION
  value: {{ required "secrets.region is empty: with secrets.provider aws the engine refuses to start without the store's region" $store.region | quote }}
- name: DFE_ENGINE_SECRETS_NAME_PREFIX
  value: {{ required "secrets.namePrefix is empty: with secrets.provider aws the engine refuses to start without the prefix its role writes under" $store.namePrefix | quote }}
{{- else -}}
# Under the writable config mount: the default ./.secrets is the root-owned
# /app WORKDIR, where minting the JWT signing key crashes the engine.
- name: DFE_ENGINE_SECRETS_PATH
  value: {{ .Values.config.mountPath }}/.secrets
{{- end -}}
{{- end -}}

{{/*
dfe-engine.mirrorSecret -- an empty Opaque Secret the engine mirrors keys into, and the Role and RoleBinding granting
the engine's account get and update on that one Secret. Takes (dict "ctx" . "name" <Secret name>).

Rendered with no data: the engine owns every key, writing it through scalo's kubernetes provider with the
resourceVersion it read. Argo applies it server-side naming no data, and layer2-apps.yaml ignores its /data, so a
sync never takes a key back.
*/}}
{{- define "dfe-engine.mirrorSecret" -}}
{{- $ctx := .ctx -}}
apiVersion: v1
kind: Secret
metadata:
  name: {{ .name }}
  labels:
    {{- include "dfe-common.labels" $ctx | nindent 4 }}
type: Opaque
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: {{ .name }}-writer
  labels:
    {{- include "dfe-common.labels" $ctx | nindent 4 }}
rules:
  # resourceNames holds the engine to this one Secret: no list, watch or create,
  # and no other Secret in the namespace.
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: [{{ .name | quote }}]
    verbs: ["get", "update"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: {{ .name }}-writer
  labels:
    {{- include "dfe-common.labels" $ctx | nindent 4 }}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: {{ .name }}-writer
subjects:
  - kind: ServiceAccount
    name: {{ include "dfe-common.serviceAccountName" $ctx }}
    namespace: {{ $ctx.Release.Namespace }}
{{- end -}}

{{/*
dfe-engine.sidecarServiceAccount -- the account the hunt runner or keda shim runs as: one of its own, rendered by
dfe-engine.sidecarServiceAccountObject, that carries nothing, because neither sidecar calls the Kubernetes API. The
engine's account carries the grants. Takes (dict "ctx" . "name" <workload name>).
*/}}
{{- define "dfe-engine.sidecarServiceAccount" -}}
{{ .name }}
{{- end -}}

{{/*
dfe-engine.sidecarServiceAccountObject -- the ServiceAccount
sidecarServiceAccount names. Takes (dict "ctx" . "name" <workload name>
"component" <app.kubernetes.io/component>).
*/}}
{{- define "dfe-engine.sidecarServiceAccountObject" -}}
apiVersion: v1
kind: ServiceAccount
metadata:
  name: {{ .name }}
  labels:
    app.kubernetes.io/name: {{ .name }}
    app.kubernetes.io/part-of: {{ .ctx.Values.project | quote }}
    app.kubernetes.io/managed-by: "helm"
    app.kubernetes.io/component: {{ .component }}
    dfe.hyperi.io/env: {{ .ctx.Values.env | quote }}
    dfe.hyperi.io/cloud: {{ .ctx.Values.cloud | quote }}
# Neither workload calls the Kubernetes API.
automountServiceAccountToken: false
---
{{- end -}}

{{/*
An explicit hyperdx.baseUrl wins, for a fork outside the cluster. Otherwise it
is derived from the fork's API service, defaulting to this release's namespace
so a co-deployed fork needs no configuration at all. https once the fork serves TLS.
*/}}
{{- define "dfe-engine.hyperdxBaseUrl" -}}
{{- with .Values.hyperdx.baseUrl -}}
{{ . }}
{{- else -}}
{{- $ns := .Values.hyperdx.namespace | default .Release.Namespace -}}
{{- $scheme := ternary "https" "http" (eq (include "dfe-common.inClusterTls" (dict "ctx" . "hop" "hyperdx")) "true") -}}
{{- printf "%s://%s.%s.svc.cluster.local:%v" $scheme .Values.hyperdx.service $ns .Values.hyperdx.apiPort -}}
{{- end -}}
{{- end -}}

{{/*
dfe-engine.clickhouseTls -- "true" when the engine and its sidecars dial
ClickHouse over HTTPS, empty otherwise.

dfe-common.clickhouseTls holds the rule, the one clickhouse-cluster serves by.

A clickhouse.secure key fails the render: nothing reads it, so a values file
setting one would dial plaintext without a word. So do clickhouse.verify and
clickhouse.tls.verify: the server certificate is always verified, and a private
CA goes in clickhouse.tls.ca.
*/}}
{{- define "dfe-engine.clickhouseTls" -}}
{{- if hasKey $.Values.clickhouse "secure" -}}
{{- fail "clickhouse.secure is not read -- set clickhouse.tls.enabled, the one block clickhouse-cluster, dfe-loader and hyperdx read too" -}}
{{- end -}}
{{- $tls := .Values.clickhouse.tls | default dict -}}
{{- if or (hasKey $.Values.clickhouse "verify") (hasKey $tls "verify") -}}
{{- fail "clickhouse.verify and clickhouse.tls.verify are removed: the ClickHouse server certificate is always verified. Delete the key and set clickhouse.tls.ca to the CA that signed the server certificate" -}}
{{- end -}}
{{- include "dfe-common.clickhouseTls" (dict "clickhouse" .Values.clickhouse "side" "client") -}}
{{- end -}}

{{/*
dfe-engine.clickhouseCaDir -- where the ClickHouse CA is mounted, or empty when
the image's system roots verify the server. Takes the root context.
*/}}
{{- define "dfe-engine.clickhouseCaDir" -}}
{{- if include "dfe-engine.clickhouseTls" . -}}
{{- $ca := dig "tls" "ca" dict .Values.clickhouse -}}
{{- if or $ca.secretName $ca.configMapName -}}/etc/dfe/clickhouse-ca{{- end -}}
{{- end -}}
{{- end -}}

{{/*
dfe-engine.clickhouseEnv -- where the engine, the hunt runner and the keda shim
reach ClickHouse, and over what. One helper for the three pods, for the reason
clickhouseAuthEnv gives.
*/}}
{{- define "dfe-engine.clickhouseEnv" -}}
{{- $ch := .Values.clickhouse -}}
{{- $tls := include "dfe-engine.clickhouseTls" . -}}
- name: DFE_ENGINE_CLICKHOUSE_HOST
  value: {{ $ch.host | quote }}
- name: DFE_ENGINE_CLICKHOUSE_PORT
  value: {{ ternary $ch.tls.port $ch.port (eq $tls "true") | quote }}
- name: DFE_ENGINE_CLICKHOUSE_DATA_DATABASE
  value: {{ $ch.database | quote }}
{{- /* The engine's own default is secure, so plaintext is stated, not omitted. */}}
- name: DFE_ENGINE_CLICKHOUSE_SECURE
  value: {{ ternary "true" "false" (eq $tls "true") | quote }}
{{- if $tls }}
{{- with (include "dfe-engine.clickhouseCaDir" .) }}
- name: DFE_ENGINE_CLICKHOUSE_CA_CERT
  value: {{ printf "%s/%s" . ($ch.tls.ca.dataKey | default "ca.crt") | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
dfe-engine.clickhouseCaVolume / clickhouseCaMount -- the CA's volume and its
mount, both empty when no CA is mounted. A directory mount, so a rotated CA
reaches the file DFE_ENGINE_CLICKHOUSE_CA_CERT names.
*/}}
{{- define "dfe-engine.clickhouseCaVolume" -}}
{{- if include "dfe-engine.clickhouseCaDir" . -}}
{{- $ca := .Values.clickhouse.tls.ca -}}
{{- $key := $ca.dataKey | default "ca.crt" -}}
- name: clickhouse-ca
  {{- if $ca.secretName }}
  secret:
    secretName: {{ $ca.secretName }}
  {{- else }}
  configMap:
    name: {{ $ca.configMapName }}
  {{- end }}
    items:
      - key: {{ $key }}
        path: {{ $key }}
{{- end -}}
{{- end -}}

{{- define "dfe-engine.clickhouseCaMount" -}}
{{- with (include "dfe-engine.clickhouseCaDir" .) -}}
- name: clickhouse-ca
  mountPath: {{ . }}
  readOnly: true
{{- end -}}
{{- end -}}

{{/*
dfe-engine.tlsExceptions -- common.yaml engineTls.exceptions as the JSON the engine
reads, or empty when there are none. A null entry clears a default. A peer the
engine does not name, or an entry with no name or reason, fails the render; the
engine checks the rest at startup.
*/}}
{{- define "dfe-engine.tlsExceptions" -}}
{{- $peers := list "oidc" "kubernetes" "forge" "hyperdx" "registry" "synthetic-stream" "admin-links" "storage" "kafka" -}}
{{- $exceptions := dict -}}
{{- range $peer, $entry := (.Values.engineTls | default dict).exceptions | default dict -}}
{{- if not (has $peer $peers) -}}
{{- fail (printf "engineTls.exceptions.%s -- the engine takes exceptions for %s only" $peer (join ", " $peers)) -}}
{{- end -}}
{{- if not (kindIs "invalid" $entry) -}}
{{- include "dfe-engine.tlsException" (dict "key" (printf "engineTls.exceptions.%s" $peer) "entry" $entry) -}}
{{- $_ := set $exceptions $peer $entry -}}
{{- end -}}
{{- end -}}
{{- if $exceptions -}}
{{ toJson $exceptions }}
{{- end -}}
{{- end -}}

{{/*
dfe-engine.tlsException -- fails the render unless the entry at .key is a map with
a name and a reason. Takes (dict "key" <values path> "entry" <entry>).
*/}}
{{- define "dfe-engine.tlsException" -}}
{{- if not (and (kindIs "map" .entry) (get (.entry | default dict) "name") (get (.entry | default dict) "reason")) -}}
{{- fail (printf "%s needs a name and a reason" .key) -}}
{{- end -}}
{{- end -}}
