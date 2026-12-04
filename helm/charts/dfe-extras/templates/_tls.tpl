{{/*
dfe-extras.inClusterTls -- "true" when hop (dict "ctx" . "hop" "grpc" | "engine" | "hyperdx") runs TLS, empty otherwise.

On when inClusterTls.enabled, the hop's own switch, and a CA to sign with: inClusterTls.issuerRef, or the edge
module's internal CA (the clickhouse.tls.internalCA.present fact the appsets set). docs/threat-model.md#in-cluster-transport.
*/}}
{{- define "dfe-extras.inClusterTls" -}}
{{- $values := .ctx.Values -}}
{{- $tls := $values.inClusterTls | default dict -}}
{{- $ca := or (dig "issuerRef" "name" "" $tls) (eq (toString (dig "tls" "internalCA" "present" false ($values.clickhouse | default dict))) "true") -}}
{{- if and (eq (toString $tls.enabled) "true") (eq (toString (get $tls .hop)) "true") $ca -}}
{{- $profile := toString ($tls.profile | default "standard") -}}
{{- if not (has $profile (list "standard" "cnsa2" "cnsa2-strict")) -}}
{{- fail (printf "inClusterTls.profile is %q -- scalo's profiles are standard, cnsa2 and cnsa2-strict" $profile) -}}
{{- end -}}
true
{{- end -}}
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
Service in every in-cluster spelling.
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
spec:
  secretName: {{ include "dfe-extras.tlsSecret" . }}
  commonName: {{ $name }}
  dnsNames:
    - {{ $name }}
    - {{ $name }}.{{ $ns }}
    - {{ $name }}.{{ $ns }}.svc
    - {{ $name }}.{{ $ns }}.svc.cluster.local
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
