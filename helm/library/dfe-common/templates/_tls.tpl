{{/*
dfe-common.tlsProfile -- inClusterTls.profile, empty when unset so scalo applies its own default.
scalo fails config load on any name outside its profile table, so the render refuses it first.
*/}}
{{- define "dfe-common.tlsProfile" -}}
{{- $profile := toString (dig "profile" "" (.Values.inClusterTls | default dict)) -}}
{{- if and $profile (not (has $profile (list "standard" "cnsa2" "cnsa2-strict"))) -}}
{{- fail (printf "inClusterTls.profile is %q -- scalo's profiles are standard, cnsa2 and cnsa2-strict" $profile) -}}
{{- end -}}
{{- $profile -}}
{{- end }}
