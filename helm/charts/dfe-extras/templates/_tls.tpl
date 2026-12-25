{{/*
dfe-extras.inClusterTls -- "true" when hop (dict "ctx" . "hop" "grpc" | "engine" | "hyperdx") runs TLS, empty otherwise.

On when inClusterTls.enabled, the hop's own switch, and a CA to sign with: inClusterTls.issuerRef, or the internal
CA (clickhouse.tls.internalCA.present, true in every DFE deploy). docs/threat-model.md#in-cluster-transport.
*/}}
{{- define "dfe-extras.inClusterTls" -}}
{{- $values := .ctx.Values -}}
{{- $tls := $values.inClusterTls | default dict -}}
{{- $ca := or (dig "issuerRef" "name" "" $tls) (eq (toString (dig "tls" "internalCA" "present" false ($values.clickhouse | default dict))) "true") -}}
{{- if and (eq (toString $tls.enabled) "true") (eq (toString (get $tls .hop)) "true") $ca -}}
true
{{- end -}}
{{- end }}

{{/* dfe-extras.pushTls -- "true" when the direct transport's Push listeners run TLS, empty otherwise. */}}
{{- define "dfe-extras.pushTls" -}}
{{- if eq (include "dfe-common.transport" .) "direct" -}}
{{- include "dfe-extras.inClusterTls" (dict "ctx" . "hop" "grpc") -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.tlsProfile -- inClusterTls.profile, cnsa2 when unset. cnsa2 is the one profile: scalo fails config load on
standard, and cnsa2-strict accepts ML-DSA-87 certificates, which cert-manager can't issue (cert-manager#9436).
*/}}
{{- define "dfe-extras.tlsProfile" -}}
{{- $profile := toString (dig "profile" "" (.Values.inClusterTls | default dict)) | default "cnsa2" -}}
{{- if ne $profile "cnsa2" -}}
{{- fail (printf "inClusterTls.profile is %q -- the one TLS profile is cnsa2" $profile) -}}
{{- end -}}
{{- $profile -}}
{{- end }}

{{/*
dfe-extras.tlsIssuer -- the issuer every in-cluster cert is requested from: inClusterTls.issuerRef, else the internal CA.
*/}}
{{- define "dfe-extras.tlsIssuer" -}}
{{- $tls := .Values.inClusterTls | default dict -}}
{{- $name := dig "issuerRef" "name" "" $tls | default (dig "tls" "internalCA" "issuerName" "dfe-internal-ca" (.Values.clickhouse | default dict)) -}}
name: {{ $name }}
kind: {{ dig "issuerRef" "kind" "ClusterIssuer" $tls }}
group: cert-manager.io
{{- end }}

{{/*
dfe-extras.tlsSecret -- the Secret cert-manager writes this component's keypair and CA to: <fullname>-tls.
*/}}
{{- define "dfe-extras.tlsSecret" -}}
{{- printf "%s-tls" (include "dfe-common.fullname" .) -}}
{{- end }}

{{/*
dfe-extras.tlsCertificate -- the component's server certificate: ECDSA P-384 from the in-cluster issuer, named for its
Service in every in-cluster spelling, and localhost for a port-forward and the checks run in the pod.
*/}}
{{- define "dfe-extras.tlsCertificate" -}}
{{- $name := include "dfe-common.fullname" . -}}
{{- $ns := .Release.Namespace -}}
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: {{ $name }}-tls
  labels:
    {{- include "dfe-common.labels" . | nindent 4 }}
  annotations:
    # Issued before the pods that mount it start.
    argocd.argoproj.io/sync-wave: "-1"
spec:
  secretName: {{ include "dfe-extras.tlsSecret" . }}
  commonName: {{ $name }}
  dnsNames:
    - {{ $name }}
    - {{ $name }}.{{ $ns }}
    - {{ $name }}.{{ $ns }}.svc
    - {{ $name }}.{{ $ns }}.svc.cluster.local
    - localhost
  privateKey:
    algorithm: ECDSA
    size: 384
    rotationPolicy: Always
  usages:
    - digital signature
    - server auth
    - client auth
  issuerRef:
    {{- include "dfe-extras.tlsIssuer" . | nindent 4 }}
{{- end }}

{{/*
dfe-extras.tlsMountPath -- where every DFE app mounts its <fullname>-tls Secret (tls.crt, tls.key, ca.crt).
*/}}
{{- define "dfe-extras.tlsMountPath" -}}
/etc/dfe-tls
{{- end }}
