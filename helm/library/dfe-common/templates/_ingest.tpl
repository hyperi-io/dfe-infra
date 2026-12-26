{{/*
dfe-common.ingestDoors -- the doors exposure.groups.ingest.door names, one or a list, as {"items": [...]}.
*/}}
{{- define "dfe-common.ingestDoors" -}}
{{- $ingest := .Values.exposure.groups.ingest | default dict -}}
{{- $doors := list -}}
{{- range ternary $ingest.door (list (toString $ingest.door)) (kindIs "slice" $ingest.door) }}{{ $doors = append $doors (toString .) }}{{ end -}}
{{- dict "items" (uniq $doors) | toJson -}}
{{- end -}}
