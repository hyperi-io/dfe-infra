{{/*
dfe-extras.transportGuard -- fail the render when kafka.mode runs a transport the
profile was not built for.

Each profile's per-app values configure one transport statically (direct gRPC
endpoints on slim and mesh, broker topics on single and scale), and kafka.mode
is also a deployer key ($values/infra/common.yaml, the cluster secret's
kafka_mode). A deployer value that moves the transport under a profile would
otherwise leave every stage wired for the other one. extras.transports names
each profile's transport; a profile it does not list is not checked.
*/}}
{{- define "dfe-extras.transportGuard" -}}
{{- $profile := toString (.Values.profile | default "") -}}
{{- $declared := toString (dig "transports" $profile "" (.Values.extras | default dict)) -}}
{{- if $declared -}}
{{- $runs := include "dfe-common.transport" . -}}
{{- if ne $runs $declared -}}
{{- $mode := "" -}}
{{- with .Values.kafka }}{{ $mode = toString (.mode | default "") }}{{ end -}}
{{- fail (printf "dfe-extras: kafka.mode %q runs the %s transport, but the %s profile is built for %s -- set kafka.mode back in the deploy repo's infra/common.yaml or the cluster secret's dfe.hyperi.io/kafka_mode, or deploy a profile built for %s" $mode $runs $profile $declared $runs) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.projectGuard -- fail the render when the project is not dfe.

The suite's service names (dfe-receiver, dfe-loader, ...), the engine's dfe- name
prefix and the push and wait-for-engine addresses all assume it, so a renamed
project renders objects nothing points at. `project` is dfe-extras' own key
(extras.defaults) and `global.project` the thin chart's (argocd/values/common.yaml
sets it to dfe), and a deployer reaches both from $values/infra/common.yaml or the
instance overlay.
*/}}
{{- define "dfe-extras.projectGuard" -}}
{{- $global := .Values.global | default dict -}}
{{- range $path, $holder := dict "project" .Values "global.project" $global -}}
{{- if hasKey $holder "project" -}}
{{- $value := index $holder "project" -}}
{{- if and (not (kindIs "invalid" $value)) (ne (toString $value) "dfe") -}}
{{- fail (printf "dfe-extras: %s is %q, but the suite's service names, the engine's dfe- prefix and the push and wait-for-engine addresses all assume the project is \"dfe\" -- leave project and global.project unset in the deploy repo's values, which keeps argocd/values/common.yaml's global.project: dfe" $path (toString $value)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.telemetryModeGuard -- the refusal of a telemetry.mode no OTLP endpoint
resolves from.

apps/_common.yaml's otlpEndpointTemplate names an endpoint for hyperdx, receiver and
external, and none for prometheus by design. Any other value also resolves to an
empty endpoint, which every app reads as "export nothing", so a typo would switch
the stack's self-monitoring off with no error. Unset reads as hyperdx, as the
template reads it.
*/}}
{{- define "dfe-extras.telemetryModeGuard" -}}
{{- $mode := toString ((.Values.telemetry | default dict).mode | default "hyperdx") -}}
{{- $known := list "hyperdx" "receiver" "external" "prometheus" -}}
{{- if not (has $mode $known) -}}
{{- fail (printf "dfe-extras: telemetry.mode is %q, which resolves no OTLP endpoint, so every app would export nothing -- set it to one of %s in the deploy repo's infra/common.yaml" $mode (join ", " $known)) -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.otlpSchemeGuard -- fail the render on an http:// endpoint that names the stack's own collector while it serves TLS.
*/}}
{{- define "dfe-extras.otlpSchemeGuard" -}}
{{- $t := .Values.telemetry | default dict -}}
{{- $written := include "dfe-extras.otlpNamed" . | default (toString (get $t (printf "%sEndpoint" ($t.mode | default "hyperdx")))) -}}
{{- if and (include "dfe-extras.otlpTls" .) (regexMatch "^http://[^/]+:431[78](/|$)" (lower $written)) -}}
{{- fail (printf "dfe-extras: %s names the stack's own collector, which serves OTLP over TLS, so write the endpoint with https://" $written) -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.receiverExposureGuard -- the receiver's door, refused where it would
not do what it says.

The door is exposure.groups.ingest (argocd/values/common.yaml), which the gateway chart reads too. exposure.mode is
retired and refused by name, with no shim.

Door loadbalancer is the receiver's own load balancer, which argocd/values/apps/dfe-receiver renders from
exposure.groups.ingest.allow and exposure.public (docs/ingest-edge.md). scalo-service's own publicService reads none
of them, so switched on it renders a second load balancer of the same name with no allow list, and any other key
set under it reaches nothing. loadBalancerIP is the appset's, carrying the cluster secret's receiver address.

Kubernetes filters on loadBalancerSourceRanges for a LoadBalancer only, a named AWS security group drops
them, and a deny list on that door could land only in the receiver's server.ip_filter, which no values layer
reaches, so each is refused rather than ignored.

Door gateway on its own routes through an HTTPRoute serving the listener named `http`, so any other exposed
listener has no path and the render fails. Beside another door it isn't caught: the tunnel delivers a client
onto the pod network and it dials the ClusterIP, and the load balancer carries every public port.
*/}}
{{- define "dfe-extras.receiverExposureGuard" -}}
{{- if not (kindIs "invalid" .Values.exposure.mode) }}
{{- fail (printf "dfe-receiver: exposure.mode is %q and retired -- the receiver's door is exposure.groups.ingest.door: loadbalancer (its own load balancer, rendered while exposure.groups.ingest.allow names the senders; was public), gateway (receiver.{domain} on the gateway; was internal) or tunnel (no public door; was vpn). Move it there, in the deploy repo's infra/common.yaml (docs/ingest-edge.md)" (toString .Values.exposure.mode)) }}
{{- end }}
{{- $ingest := .Values.exposure.groups.ingest }}
{{- if not (kindIs "map" $ingest) }}
{{- fail (printf "dfe-receiver: exposure.groups.ingest is %v (a %s) -- it is a map of enabled, allow, deny and door, which argocd/values/common.yaml supplies and a deployment changes in its deploy repo's infra/common.yaml" $ingest (kindOf $ingest)) }}
{{- end }}
{{- if not (kindIs "bool" $ingest.enabled) }}
{{- fail (printf "dfe-receiver: exposure.groups.ingest.enabled is %v (a %s), not a bool -- a quoted \"false\" is truthy and would open the door. Write true or false unquoted" $ingest.enabled (kindOf $ingest.enabled)) }}
{{- end }}
{{- $doors := (include "dfe-common.ingestDoors" . | fromJson).items }}
{{- if and $ingest.enabled (not $doors) }}
{{- fail "dfe-receiver: exposure.groups.ingest.door is an empty list -- name loadbalancer, gateway or tunnel, or set exposure.groups.ingest.enabled: false for no door" }}
{{- end }}
{{- range $door := $doors }}
{{- if not (has $door (list "loadbalancer" "gateway" "tunnel")) }}
{{- fail (printf "dfe-receiver: exposure.groups.ingest.door is %q -- it takes loadbalancer, gateway or tunnel, or a list of them" $door) }}
{{- end }}
{{- end }}
{{- range $list := list "allow" "deny" }}
{{- $value := index $ingest $list }}
{{- if not (or (kindIs "slice" $value) (kindIs "invalid" $value)) }}
{{- fail (printf "dfe-receiver: exposure.groups.ingest.%s is %v (a %s) -- it is a YAML list of CIDR ranges, such as [203.0.113.0/24], never a comma-separated string" $list $value (kindOf $value)) }}
{{- end }}
{{- range $entry := $value | default list }}
{{- if not (include "dfe-extras.isCidr" $entry) }}
{{- fail (printf "dfe-receiver: exposure.groups.ingest.%s carries %q, which is not a CIDR range -- every entry needs an address and a prefix length, such as 203.0.113.7/32" $list (toString $entry)) }}
{{- end }}
{{- end }}
{{- end }}
{{- $pub := .Values.exposure.public | default dict }}
{{- if hasKey $pub "loadBalancerSourceRanges" }}
{{- fail "dfe-receiver: exposure.public.loadBalancerSourceRanges is retired -- the receiver's allow list is exposure.groups.ingest.allow, and an empty one renders no load balancer at all rather than an open one. Move the ranges there, in the deploy repo's infra/common.yaml" }}
{{- end }}
{{- $renamed := dict "type" "serviceType" }}
{{- range $key, $value := .Values.publicService | default dict }}
{{- if eq $key "enabled" }}
{{- if eq (toString $value) "true" }}
{{- fail "dfe-receiver: publicService.enabled is true, which renders scalo-service's own load balancer beside the one exposure.groups.ingest.door: loadbalancer renders, under the same name and with no allow list -- leave it false, and set exposure.groups.ingest with exposure.public (docs/ingest-edge.md)" }}
{{- end }}
{{- else if and (ne $key "loadBalancerIP") (not (empty $value)) }}
{{- fail (printf "dfe-receiver: publicService.%s is set, and nothing renders the receiver's load balancer from it -- set exposure.public.%s instead (docs/ingest-edge.md)" $key (get $renamed $key | default $key)) }}
{{- end }}
{{- end }}
{{- $loadbalancer := and $ingest.enabled (has "loadbalancer" $doors) }}
{{- $type := toString ($pub.serviceType | default "LoadBalancer") }}
{{- if and $loadbalancer $ingest.allow (ne $type "LoadBalancer") }}
{{- fail (printf "dfe-receiver: exposure.groups.ingest.allow is set with exposure.public.serviceType %q, and Kubernetes only filters on loadBalancerSourceRanges for a LoadBalancer -- set serviceType: LoadBalancer, or exposure.groups.ingest.door: tunnel and put the allow list in front of the node ports yourself" $type) }}
{{- end }}
{{- if and $loadbalancer $ingest.deny }}
{{- fail (printf "dfe-receiver: exposure.groups.ingest.deny is %v on door loadbalancer, and nothing enforces it there -- cloud load balancer rules are allow-only, and the receiver's server.ip_filter is read from its config file, which no values layer can derive from the ingest group. Narrow exposure.groups.ingest.allow instead, or use door gateway, where Envoy refuses the deny list ahead of the allow list (docs/ingest-edge.md)" $ingest.deny) }}
{{- end }}
{{- $annotations := $pub.annotations | default dict }}
{{- if hasKey $annotations "service.beta.kubernetes.io/aws-load-balancer-security-groups" }}
{{- fail "dfe-receiver: exposure.public.annotations names service.beta.kubernetes.io/aws-load-balancer-security-groups -- a named group replaces the frontend security group the AWS Load Balancer Controller fills from loadBalancerSourceRanges, so exposure.groups.ingest.allow would stop filtering. Remove it" }}
{{- end }}
{{- with $pub.eipAllocations }}
{{- $subnets := $pub.subnets | default list }}
{{- if not (and (kindIs "slice" .) (kindIs "slice" $subnets)) }}
{{- fail "dfe-receiver: exposure.public.eipAllocations and exposure.public.subnets are YAML lists -- the appset writes both from the cluster secret's dfe.hyperi.io/receiver_eip_allocations and dfe.hyperi.io/receiver_subnets" }}
{{- end }}
{{- if ne (len .) (len $subnets) }}
{{- fail (printf "dfe-receiver: exposure.public.eipAllocations names %d Elastic IPs and exposure.public.subnets %d subnets -- the AWS Load Balancer Controller takes one allocation per subnet, in the same order" (len .) (len $subnets)) }}
{{- end }}
{{- if ne (toString (index $annotations "service.beta.kubernetes.io/aws-load-balancer-scheme")) "internet-facing" }}
{{- fail "dfe-receiver: exposure.public.eipAllocations is set and exposure.public.annotations does not set service.beta.kubernetes.io/aws-load-balancer-scheme: internet-facing -- an Elastic IP attaches only to an internet-facing NLB" }}
{{- end }}
{{- end }}
{{- if and $ingest.enabled (eq (join "," $doors) "gateway") }}
{{- range .Values.listeners }}
{{- if and .exposed (ne .name "http") }}
{{- fail (printf "dfe-receiver: listener %q (%v/%s) is exposed but exposure.groups.ingest.door is gateway, and the cluster Gateway routes only the http listener. Either set door: loadbalancer so it gets the receiver's own load balancer, or add a dedicated Gateway listener plus a TCPRoute/UDPRoute for it and mark this listener exposed: false." .name .port (.protocol | default "TCP")) }}
{{- end }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
dfe-extras.isCidr -- "true" for an IPv4 or IPv6 address with a prefix length its family has.
*/}}
{{- define "dfe-extras.isCidr" -}}
{{- $octet := "(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" -}}
{{- $four := printf "^(%s\\.){3}%s/([0-9]|[12][0-9]|3[0-2])$" $octet $octet -}}
{{- $six := "^([0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}/([0-9]|[1-9][0-9]|1[01][0-9]|12[0-8])$" -}}
{{- if or (regexMatch $four (toString .)) (regexMatch $six (toString .)) }}true{{ end -}}
{{- end -}}

{{/*
dfe-extras.receiverWecGuard -- refuse Windows event listeners that would lose a
host's place in its logs, or that the receiver would not load.

The cluster secret's dfe.hyperi.io/wec_store annotation is the one source of the store.
It adds the wec-file overlays: wec.store for the engine, which writes it into the
receiver's config, and here the claims. So wec.store, the claims and
config.wec.bookmarks.store have to agree.

One replica owns the files. The overlay's checks run with the listeners off too, so the
first credential finds a receiver that can take it.
*/}}
{{- define "dfe-extras.receiverWecGuard" -}}
{{- $wec := .Values.wec | default dict -}}
{{- $allow := $wec.allow -}}
{{- if not (or (kindIs "slice" $allow) (kindIs "invalid" $allow)) -}}
{{- fail (printf "dfe-receiver: wec.allow is %v (a %s) -- it is a YAML list of CIDR ranges, such as [203.0.113.0/24]" $allow (kindOf $allow)) -}}
{{- end -}}
{{- range $entry := $allow | default list -}}
{{- if not (include "dfe-extras.isCidr" $entry) -}}
{{- fail (printf "dfe-receiver: wec.allow carries %q, which is not a CIDR range -- every entry needs an address and a prefix length, such as 203.0.113.7/32" (toString $entry)) -}}
{{- end -}}
{{- end -}}
{{- if hasKey ($wec.annotations | default dict) "service.beta.kubernetes.io/aws-load-balancer-security-groups" -}}
{{- fail "dfe-receiver: wec.annotations names service.beta.kubernetes.io/aws-load-balancer-security-groups -- a named group replaces the one the AWS Load Balancer Controller fills from wec.allow, so the allow list would stop filtering. Remove it" -}}
{{- end -}}
{{- $config := mergeOverwrite (deepCopy (.Values.config | default dict)) (deepCopy (.Values.configOverrides | default dict)) -}}
{{- $bus := include "dfe-common.transportIsBus" . -}}
{{- $fix := "Annotate the cluster secret dfe.hyperi.io/wec_store=file, which applies the wec-file overlays (docs/ingest-edge.md), or run a profile with a Kafka" -}}
{{- $named := toString ($wec.store | default "") -}}
{{- if not (has $named (list "" "kafka" "file")) -}}
{{- fail (printf "dfe-receiver: wec.store is %q -- it takes file, kafka or nothing. %s" $named $fix) -}}
{{- end -}}
{{- $paths := .Values.writablePaths | default dict -}}
{{- $claimed := dict -}}
{{- range $name := list "wec" "dlq" -}}
{{- $path := get $paths $name | default dict -}}
{{- if and (ne (toString $path.enabled) "false") (eq (toString (dig "persistence" "enabled" false $path)) "true") -}}
{{- $_ := set $claimed $name true -}}
{{- end -}}
{{- end -}}
{{- if eq $named "file" -}}
{{- if not $claimed.wec -}}
{{- fail (printf "dfe-receiver: wec.store is file and writablePaths.wec is not on a claim, so each host's place in its logs would go with the pod. %s" $fix) -}}
{{- end -}}
{{- $replicas := include "dfe-extras.mostReplicas" . -}}
{{- if gt (int $replicas) 1 -}}
{{- fail (printf "dfe-receiver: wec.store is file and the receiver may run %d replicas, and one replica owns the files. Set replicaCount, keda.minReplicaCount and keda.maxReplicaCount to 1 in the receiver's own values, which leaves every protocol on one pod, or run a profile with a Kafka" (int $replicas)) -}}
{{- end -}}
{{- if ne (toString ((.Values.strategy | default dict).type | default "Recreate")) "Recreate" -}}
{{- fail "dfe-receiver: wec.store is file and strategy.type is not Recreate, so a rollout's second pod would wait for the claim for ever. Leave strategy to the wec-file overlay" -}}
{{- end -}}
{{- else if $claimed.wec -}}
{{- fail (printf "dfe-receiver: writablePaths.wec is on a claim and wec.store is %q, so the engine would name another store. The cluster secret's dfe.hyperi.io/wec_store annotation sets both. Set wec.store nowhere else" $named) -}}
{{- end -}}
{{- if eq (toString (dig "wec" "enabled" false $config)) "true" -}}
{{- $store := toString (dig "wec" "bookmarks" "store" "" $config | default "") -}}
{{- if not (has $store (list "" "kafka" "file")) -}}
{{- fail (printf "dfe-receiver: wec.bookmarks.store is %q -- it takes kafka or file. %s" $store $fix) -}}
{{- end -}}
{{- if and (not $bus) (ne $store "file") -}}
{{- fail (printf "dfe-receiver: Windows event listeners are on with no Kafka and wec.bookmarks.store %s, so each host's place in its logs would go with the pod. %s" ($store | default "unset") $fix) -}}
{{- end -}}
{{- if ne (eq $store "file") (eq $named "file") -}}
{{- fail (printf "dfe-receiver: wec.bookmarks.store is %q and wec.store is %q. The engine writes the first from the second, which only the cluster secret's dfe.hyperi.io/wec_store annotation sets" $store $named) -}}
{{- end -}}
{{- $listeners := dig "wec" "listeners" list $config | default list -}}
{{- if not $listeners -}}
{{- fail "dfe-receiver: Windows event listeners are on with none in config.wec.listeners, and a policy with no port admits every port" -}}
{{- end -}}
{{- range $listeners -}}
{{- if not (regexMatch ":[1-9][0-9]{0,4}$" (toString .bind_address)) -}}
{{- fail (printf "dfe-receiver: config.wec.listeners has the bind_address %q, which names no port" (toString .bind_address)) -}}
{{- end -}}
{{- end -}}
{{- if eq (toString (dig "routing" "dlq" "enabled" true $config)) "false" -}}
{{- fail "dfe-receiver: Windows event listeners are on with routing.dlq.enabled false, which the receiver does not load. Turn the dead-letter queue on" -}}
{{- end -}}
{{- if and (or (not $bus) (eq (toString (.Values.dlq | default dict).mode) "file_only")) (not $claimed.dlq) -}}
{{- fail (printf "dfe-receiver: Windows event listeners are on with dead letters in files and writablePaths.dlq not on a claim, so they would go with the pod. %s" $fix) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.mostReplicas -- the most replicas the component may run.

KEDA is on unless keda.enabled is false, because the contract turns it on, and its
ceiling is the library's 10 where nothing names one.
*/}}
{{- define "dfe-extras.mostReplicas" -}}
{{- $replicas := int (.Values.replicaCount | default 1) -}}
{{- $keda := .Values.keda | default dict -}}
{{- if ne (toString $keda.enabled) "false" -}}
{{- $replicas = max $replicas (int ($keda.minReplicaCount | default 1)) (int ($keda.maxReplicaCount | default 10)) -}}
{{- end -}}
{{- $hpa := .Values.autoscaling | default dict -}}
{{- if $hpa.enabled -}}
{{- $replicas = max $replicas (int ($hpa.minReplicas | default 1)) (int ($hpa.maxReplicas | default 10)) -}}
{{- end -}}
{{- $replicas -}}
{{- end -}}

{{/*
dfe-extras.relayReady -- "true" where the cluster secret's dfe.hyperi.io/relay annotation is, else empty.
*/}}
{{- define "dfe-extras.relayReady" -}}
{{- if eq (toString (.Values.relay | default dict).ready) "true" }}true{{ end -}}
{{- end -}}

{{/*
dfe-extras.otherValue -- one setting as the container reads it, quoted where it does
not match, else empty.

Every env form that is set counts, flat (DLQ_MODE) or nested (ROUTING__DLQ__MODE),
and the config's value only where none is, so no spelling passes unread.
*/}}
{{- define "dfe-extras.otherValue" -}}
{{- $full := join "_" .path | upper -}}
{{- $names := list (printf "%s_%s" .prefix $full) (printf "%s_%s" .prefix (trimPrefix "ROUTING_" $full)) -}}
{{- $seen := list -}}
{{- range $name, $value := .env -}}
{{- if has (upper $name | replace "__" "_") $names }}{{ $seen = append $seen (toString $value) }}{{ end -}}
{{- end -}}
{{- if not $seen -}}
{{- $node := .config -}}
{{- $found := true -}}
{{- range $key := .path -}}
{{- if and $found (kindIs "map" $node) -}}
{{- $found = hasKey $node $key -}}
{{- $node = index $node $key -}}
{{- else -}}
{{- $found = false -}}
{{- end -}}
{{- end -}}
{{- $value := .default -}}
{{- if and $found (not (kindIs "invalid" $node)) }}{{ $value = $node }}{{ end -}}
{{- $seen = list (toString $value) -}}
{{- end -}}
{{- $other := "" -}}
{{- range $value := $seen -}}
{{- $read := ternary (clean $value) $value (hasPrefix "^/" $.match) -}}
{{- if not (regexMatch $.match $read) }}{{ $other = printf "%q" $value }}{{ end -}}
{{- end -}}
{{- $other -}}
{{- end -}}

{{/*
dfe-extras.bytes -- a Kubernetes quantity in bytes, 0 where it cannot be read.
*/}}
{{- define "dfe-extras.bytes" -}}
{{- $scale := dict "" 1 "k" 1000 "M" 1000000 "G" 1000000000 "T" 1000000000000 "P" 1000000000000000 "Ki" 1024 "Mi" 1048576 "Gi" 1073741824 "Ti" 1099511627776 "Pi" 1125899906842624 -}}
{{- if kindIs "string" . -}}
{{- $number := regexFind "^[0-9]+([.][0-9]+)?" . -}}
{{- $unit := trimPrefix $number . -}}
{{- if and $number (hasKey $scale $unit) }}{{ mulf $number (get $scale $unit) | int64 }}{{ else }}0{{ end -}}
{{- else -}}
{{- int64 . -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.relayGuard -- refuse a receiver or loader that could lose a dead letter from
a remote site, which deletes a record once it is answered.

It runs wherever the annotation is set, so the first relay credential finds both apps
ready, and a bound relay needs the annotation. It can't read what extraEnvFrom sets or
how big an existingClaim is.
*/}}
{{- define "dfe-extras.relayGuard" -}}
{{- $app := toString .Values.chartName -}}
{{- $config := mergeOverwrite (deepCopy (.Values.config | default dict)) (deepCopy (.Values.configOverrides | default dict)) -}}
{{- $ready := include "dfe-extras.relayReady" . -}}
{{- $bound := false -}}
{{- if eq $app "dfe-receiver" -}}
{{- range $binding := dig "ingest_bindings" "credentials" dict $config | default dict -}}
{{- if kindIs "map" $binding -}}
{{- if not (kindIs "invalid" $binding.relay) }}{{ $bound = true }}{{ end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and $bound (not $ready) -}}
{{- fail (printf "%s: config.ingest_bindings binds a relay, and this deployment is not set to keep a remote site's dead letters. Annotate the cluster secret dfe.hyperi.io/relay=true, which applies the relay overlays to dfe-receiver and dfe-loader (docs/ingest-edge.md)" $app) -}}
{{- end -}}
{{- if $ready -}}
{{- $fix := "The cluster secret's dfe.hyperi.io/relay annotation sets this through the relay overlays, so remove it from the deploy repo's values (docs/ingest-edge.md)" -}}
{{- $env := dict -}}
{{- range include (printf "%s.env" $app) . | fromYamlArray }}{{ $_ := set $env .name .value }}{{ end -}}
{{- /* extraEnv last: scalo-service gives it the name both maps carry. */ -}}
{{- range $map := list .Values.integrationEnv .Values.extraEnv -}}
{{- range $name, $value := $map | default dict -}}
{{- $_ := set $env $name (tpl (toString $value) $) -}}
{{- end -}}
{{- end -}}
{{- $in := dict "env" $env "config" $config "prefix" ($app | upper | replace "-" "_") -}}
{{- if $bound -}}
{{- if include "dfe-extras.otherValue" (merge (dict "path" (list "routing" "dlq" "file_durable") "default" false "match" "^true$") $in) -}}
{{- fail (printf "%s: config.ingest_bindings binds a relay and routing.dlq.file_durable is not true, which the receiver does not start on. Set config.routing.dlq.file_durable: true beside dfe.hyperi.io/relay" $app) -}}
{{- end -}}
{{- end -}}
{{- /* Off, a transport answers or commits before the record is safe. */ -}}
{{- $inputs := list "server" "grpc" "otlp" "lumberjack" "splunk_hec" "prometheus_rw" "fluent" "webhook" -}}
{{- if eq $app "dfe-loader" }}{{ $inputs = list (ternary "kafka" "grpc" (not (empty (include "dfe-common.transportIsBus" .)))) }}{{ end -}}
{{- range $input := $inputs -}}
{{- with include "dfe-extras.otherValue" (merge (dict "path" (list $input "acknowledgements" "enabled") "default" true "match" "^true$") $in) -}}
{{- fail (printf "%s: %s.acknowledgements.enabled is %s, so a record is answered before it is safe and a crash loses it. Leave it on beside dfe.hyperi.io/relay" $app $input .) -}}
{{- end -}}
{{- end -}}
{{- if include "dfe-extras.otherValue" (merge (dict "path" (list "routing" "dlq" "enabled") "default" true "match" "^true$") $in) -}}
{{- fail (printf "%s: the dead-letter queue is off, so a record it cannot deliver would be lost. %s" $app $fix) -}}
{{- end -}}
{{- with include "dfe-extras.otherValue" (merge (dict "path" (list "routing" "dlq" "mode") "default" "cascade" "match" "^(cascade|fan_out|file_only)$") $in) -}}
{{- fail (printf "%s: the dead-letter queue's mode is %s, which keeps no file of what Kafka turns away. %s" $app . $fix) -}}
{{- end -}}
{{- $path := (.Values.writablePaths | default dict).dlq | default dict -}}
{{- $fileOff := include "dfe-extras.otherValue" (merge (dict "path" (list "routing" "dlq" "file_enabled") "default" true "match" "^true$") $in) -}}
{{- if or (eq (toString $path.enabled) "false") $fileOff -}}
{{- fail (printf "%s: writablePaths.dlq.enabled or routing.dlq.file_enabled is false, so the dead-letter queue has no file. %s" $app $fix) -}}
{{- end -}}
{{- with include "dfe-extras.otherValue" (merge (dict "path" (list "routing" "dlq" "file_path") "default" "/var/spool/dfe/dlq" "match" "^/var/spool/dfe/dlq(/|$)") $in) -}}
{{- fail (printf "%s: routing.dlq.file_path is %s, which is not under /var/spool/dfe/dlq, where the dead-letter volume mounts, so the files would go with the pod. Leave it unset beside dfe.hyperi.io/relay" $app .) -}}
{{- end -}}
{{- $claimed := eq (toString (dig "persistence" "enabled" false $path)) "true" -}}
{{- $toKafka := include "dfe-extras.otherValue" (merge (dict "path" (list "routing" "dlq" "mode") "default" "cascade" "match" "^(cascade|fan_out)$") $in) | empty -}}
{{- $kafkaOn := include "dfe-extras.otherValue" (merge (dict "path" (list "routing" "dlq" "kafka_enabled") "default" true "match" "^true$") $in) | empty -}}
{{- $kafka := and (not (empty (include "dfe-common.transportIsBus" .))) $toKafka $kafkaOn -}}
{{- if not (or $kafka $claimed) -}}
{{- fail (printf "%s: dead letters go to files alone and writablePaths.dlq is not on a claim, so they would go with the pod. %s" $app $fix) -}}
{{- end -}}
{{- if $claimed -}}
{{- $size := dig "persistence" "size" "" $path | default "1Gi" -}}
{{- if and (not $kafka) (not (dig "persistence" "existingClaim" "" $path)) (lt (include "dfe-extras.bytes" $size | int64) 2147483648) -}}
{{- fail (printf "%s: writablePaths.dlq.persistence.size is %v, and files are the only dead-letter backend, so the claim must be 2Gi or more. %s" $app $size $fix) -}}
{{- end -}}
{{- $replicas := int (include "dfe-extras.mostReplicas" .) -}}
{{- if gt $replicas 1 -}}
{{- fail (printf "%s: dead letters are on a claim, which one replica owns, and it may run %d replicas. Leave replicaCount, keda.minReplicaCount and keda.maxReplicaCount at the 1 dfe.hyperi.io/relay sets with no Kafka, or run a profile with a Kafka" $app $replicas) -}}
{{- end -}}
{{- if ne (toString (.Values.strategy | default dict).type) "Recreate" -}}
{{- fail (printf "%s: dead letters are on a claim and strategy.type is not Recreate, so a rollout's second pod would wait for the claim for ever. %s" $app $fix) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.receiverTelemetryGuard -- the receiver's refusal of telemetry.mode
receiver with its OTLP listener off.

With no receiverEndpoint, every app in receiver mode exports to this receiver's
OTLP port, which it binds only while config.otlp.enabled is true. The contract
marks both OTLP ports public, so turning them on also serves them on the
receiver's load balancer.
*/}}
{{- define "dfe-extras.receiverTelemetryGuard" -}}
{{- $telemetry := .Values.telemetry | default dict -}}
{{- $listening := eq (toString (dig "otlp" "enabled" false (.Values.config | default dict))) "true" -}}
{{- if and (eq (toString ($telemetry.mode | default "hyperdx")) "receiver") (not $telemetry.receiverEndpoint) (not $listening) -}}
{{- fail "dfe-receiver: telemetry.mode is \"receiver\" but config.otlp.enabled is not true, so every app exports to a port the receiver does not bind -- set config.otlp.enabled: true in the receiver's values (which also serves OTLP on the receiver's load balancer), name telemetry.receiverEndpoint, or choose another telemetry.mode" -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.kafkaSecretGuard -- the refusal of an empty kafka.saslSecretName while
the pod still reads the contract's kafka credential.

argocd/values/apps names the kafka group's Secret through a secrets.kafka.existingSecret
that renders kafka.saslSecretName, so an empty name becomes a secretKeyRef with no
name, which the API server rejects. scalo-service reads secrets.kafka.enabled as
written, so a deployment without the credential sets it false beside the name.
It reads the layered values alone, so it runs for every component, those with no
defaults under extras.defaults included.
*/}}
{{- define "dfe-extras.kafkaSecretGuard" -}}
{{- $group := dig "kafka" dict (.Values.secrets | default dict) -}}
{{- $reads := and (ne (toString (dig "enabled" true $group)) "false") (contains "saslSecretName" (toString (dig "existingSecret" "" $group))) -}}
{{- if and $reads (empty (dig "saslSecretName" "unset" (.Values.kafka | default dict))) -}}
{{- fail (printf "%s: kafka.saslSecretName is empty, which names no Secret for the kafka credential the pod still reads -- set secrets.kafka.enabled: false beside it to run without one, or name the Secret" (toString .Values.chartName)) -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.engineContentGuard -- the refusal of a content entry no init container
materialises.

The engine's content init containers are a fixed list in
argocd/values/apps/dfe-engine, one named content-<entry> per pin, because
scalo-service renders initContainers from values and cannot range over
content.entries. An entry without one leaves the engine reading a directory
nothing fills. A container whose entry is dropped runs and materialises nothing.
A render with no initContainers at all carries no engine values to hold the
entries to, as when this chart renders on its own defaults.
*/}}
{{- define "dfe-extras.engineContentGuard" -}}
{{- if .Values.initContainers -}}
{{- $names := list -}}
{{- range .Values.initContainers }}{{ $names = append $names (toString .name) }}{{ end -}}
{{- range (.Values.content | default dict).entries | default list -}}
{{- if not (has (printf "content-%s" .name) $names) -}}
{{- fail (printf "dfe-engine: content.entries carries %q, and no init container named content-%s materialises it -- the content init containers are a fixed list in argocd/values/apps/dfe-engine/values.yaml, so restate initContainers with one for it beside the entry" .name .name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.valuesMigrationGuard -- the refusal of a deploy repo still written for
the 2.2.0 charts.

files/values-migrations.yaml maps each key the 2.2.0 charts read to the key the
thin charts read, and `dfe-ops upgrade migrate-values` writes the new key beside
the old. A rule with a `guard` fails the render while its old key holds a value
and its new key holds none (guard empty), or a different one (guard equal, for a
new key an integration layer always sets). Rendered on, such an overlay renames
each per-config workload, prunes the fetcher's cursor claim and empties the
transforms' file sets. A `copy` rule's old key is still read, so its message asks
for both. A failed render leaves the Application's live objects as they are.
*/}}
{{- define "dfe-extras.valuesMigrationGuard" -}}
{{- $map := .Files.Get "files/values-migrations.yaml" | fromYaml -}}
{{- $service := toString .Values.chartName -}}
{{- range $id, $rule := $map.rules -}}
{{- $guard := toString ($rule.guard | default "") -}}
{{- $apps := list -}}
{{- range splitList "," (toString $rule.apps) }}{{ $apps = append $apps (trim .) }}{{ end -}}
{{- if and $guard (or (has "*" $apps) (has $service $apps)) -}}
{{- $old := get (include "dfe-extras.valueAt" (dict "values" $.Values "path" (toString $rule.from)) | fromJson) "v" -}}
{{- $new := get (include "dfe-extras.valueAt" (dict "values" $.Values "path" (toString $rule.to)) | fromJson) "v" -}}
{{- $stale := and (not (empty $old)) (empty $new) -}}
{{- if eq $guard "equal" -}}
{{- $stale = and (not (empty $old)) (ne (toJson $old) (toJson $new)) -}}
{{- end -}}
{{- if and $stale (eq (toString $rule.kind) "copy") -}}
{{- fail (printf "%s: %s is set and %s is not -- the app charts read %s and every other chart reads %s, so set both to the same value" $service $rule.from $rule.to $rule.to $rule.from) -}}
{{- else if $stale -}}
{{- fail (printf "%s: %s is set and %s is not -- the overlay was written for the charts before %s, and the charts from %s read %s in its place. Run dfe-ops upgrade migrate-values --deploy <deploy repo checkout>, then commit and push (docs/deployment/upgrades.md#migrate-values)" $service $rule.from $rule.to (toString $map.since) (toString $map.since) $rule.to) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.valueAt -- the value at a dotted path through maps, as JSON {"v": value},
or {} where any step is missing. Takes (dict "values" <map> "path" "a.b.c").
*/}}
{{- define "dfe-extras.valueAt" -}}
{{- $node := .values -}}
{{- $found := true -}}
{{- range splitList "." .path -}}
{{- if and $found (kindIs "map" $node) (hasKey $node .) -}}
{{- $node = index $node . -}}
{{- else -}}
{{- $found = false -}}
{{- end -}}
{{- end -}}
{{- if $found }}{{ dict "v" $node | toJson }}{{ else }}{{ dict | toJson }}{{ end -}}
{{- end -}}

{{/*
dfe-extras.culvertListenerGuard -- culvert's refusal of a listener list with no
tunnel in it. local.yaml sets the receiver's list on the same key, so a culvert
that does not restate its own would otherwise open the receiver's ports.
*/}}
{{- define "dfe-extras.culvertListenerGuard" -}}
{{- $names := list -}}
{{- range .Values.listeners }}{{ $names = append $names .name }}{{ end -}}
{{- if not (or (has "wireguard" $names) (has "openvpn-udp" $names)) -}}
{{- fail "culvert: listeners carries neither wireguard nor openvpn-udp, so the server would accept no tunnel at all" -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.culvertProtocolGuard -- culvert's refusal of a protocol in its profile.

dfe-extras drives culvert's protocol from `listeners`, through CULVERT_PROTOCOL in
dfe-culvert-env, which beats any profile key. A config.protocol (or
configOverrides.protocol) of wireguard or both changes nothing culvert runs, but
it opens the contract's gated wireguard port beside the one apps/culvert/values.yaml
declares in extraPorts, and the API server refuses a pod with two ports of one name.
*/}}
{{- define "dfe-extras.culvertProtocolGuard" -}}
{{- $config := mergeOverwrite (deepCopy (.Values.config | default dict)) (deepCopy (.Values.configOverrides | default dict)) -}}
{{- $protocol := toString ($config.protocol | default "") -}}
{{- if has $protocol (list "wireguard" "both") -}}
{{- fail (printf "culvert: config.protocol is %q, which opens the contract's wireguard port beside the one apps/culvert/values.yaml declares, so the pod carries two ports named wireguard and the API server refuses it. dfe-extras sets the protocol from listeners, through CULVERT_PROTOCOL, which beats the profile anyway -- add or drop the wireguard listener instead, and leave config.protocol unset." $protocol) -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.culvertPolicyGuard -- keep culvert's NetworkPolicy to one renderer.

culvert's tunnel policy is named <fullname> and switched by networkPolicy.enabled,
which is also the switch and the name of the thin chart's own ingress policy.
The layers reach both charts, so a layer setting it true would render two
NetworkPolicies of one name in one Application. The tunnel policy is on unless
a layer sets it false.
*/}}
{{- define "dfe-extras.culvertPolicyGuard" -}}
{{- if eq (toString .Values.chartName) "culvert" -}}
{{- $policy := .Values.networkPolicy | default dict -}}
{{- if and (hasKey $policy "enabled") (eq (toString $policy.enabled) "true") -}}
{{- fail "dfe-extras: networkPolicy.enabled is true in a values layer, which also turns on the culvert chart's own NetworkPolicy of the same name -- leave it unset (the tunnel policy is on by default) or set it false to drop the tunnel policy" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
dfe-extras.archiverEndpointGuard -- fail the render on a plain http:// s3.endpoint off loopback.

dfe-archiver refuses one in production (archive.allow_insecure_transport), so the render names it
first. archive.allowInsecureTransport passes the opt-out through.
*/}}
{{- define "dfe-extras.archiverEndpointGuard" -}}
{{- $endpoint := lower (toString (dig "endpoint" "" (.Values.s3 | default dict))) -}}
{{- $allowed := eq (toString (dig "allowInsecureTransport" false (.Values.archive | default dict))) "true" -}}
{{- if and (hasPrefix "http://" $endpoint) (not $allowed) -}}
{{- $host := get (urlParse $endpoint) "hostname" -}}
{{- if not (or (eq $host "localhost") (eq $host "::1") (hasPrefix "127." $host)) -}}
{{- fail (printf "s3.endpoint %q is plain http off loopback, which dfe-archiver refuses in production -- use https, or set archive.allowInsecureTransport true" $endpoint) -}}
{{- end -}}
{{- end -}}
{{- end }}
