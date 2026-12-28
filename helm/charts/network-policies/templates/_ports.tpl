{{/*
network-policies.ports -- a rule's ports, as YAML.

Kubernetes reads a rule with no port, or with an entry that names none, as every port, so
either fails the render naming the value to fix.

Usage:
  {{- include "network-policies.ports" (dict "ports" $ports "from" "internetEgress.ports") | nindent 8 }}
*/}}
{{- define "network-policies.ports" -}}
{{- if not .ports -}}
{{- fail (printf "network-policies: %s is empty, and a policy rule with no port opens every port. Name the ports, or turn the policy off" .from) -}}
{{- end -}}
{{- range .ports }}
{{- if not .port -}}
{{- fail (printf "network-policies: %s has an entry with no port, which opens every port" $.from) -}}
{{- end }}
- port: {{ .port }}
  protocol: {{ .protocol | default "TCP" }}
{{- end }}
{{- end }}
