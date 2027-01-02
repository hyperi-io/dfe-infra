{{/*
The karpenter-aws renderer: one Karpenter NodePool and one EC2NodeClass per pool
class, from the class's shared fields and its `aws` block.

  karpenter-aws.nodeClass  -- the class's EC2NodeClass settings, its own
                              overrides layered over pools.aws.nodeClass
  karpenter-aws.generation -- the generation number a family name carries
  karpenter-aws.terminationGracePeriod -- the class's drain bound, its own over
                              pools.terminationGracePeriod
  karpenter-aws.validate   -- the render guards, which pools.validate runs
  karpenter-aws.nodeClassKeys -- the keys an EC2NodeClass setting block takes,
                              at .at, checked a level deep
*/}}

{{- define "karpenter-aws.nodeClassKeys" -}}
{{- include "pools.keys" (dict "at" .at "value" .nodeClass "allowed" (list "amiAlias" "metadata" "rootVolume" "instanceStorePolicy") "what" "an EC2NodeClass setting") -}}
{{- with .nodeClass.metadata -}}
{{- include "pools.keys" (dict "at" (printf "%s.metadata" $.at) "value" . "allowed" (list "httpTokens" "httpPutResponseHopLimit") "what" "an instance metadata setting") -}}
{{- end -}}
{{- with .nodeClass.rootVolume -}}
{{- include "pools.keys" (dict "at" (printf "%s.rootVolume" $.at) "value" . "allowed" (list "sizeGi" "type" "iops" "throughputMibS") "what" "a root volume setting") -}}
{{- end -}}
{{- end -}}

{{- define "karpenter-aws.nodeClass" -}}
{{- $base := deepCopy .ctx.Values.pools.aws.nodeClass -}}
{{- mergeOverwrite $base (deepCopy (.class.aws.nodeClass | default dict)) | toYaml -}}
{{- end -}}

{{- define "karpenter-aws.terminationGracePeriod" -}}
{{- .class.terminationGracePeriod | default .ctx.Values.pools.terminationGracePeriod | default "" | toString -}}
{{- end -}}

{{- /* m9g -> 9, r9gd -> 9, c8gn -> 8. The first digit run after the class
       letters IS the generation, which is what makes the floor below checkable
       rather than advisory. */ -}}
{{- define "karpenter-aws.generation" -}}
{{- regexFind "[0-9]+" .family -}}
{{- end -}}

{{- define "karpenter-aws.validate" -}}
{{- $p := .ctx.Values.pools -}}

{{- range $key, $_ := $p.aws -}}
{{- if not (has $key (list "cluster" "tags" "runInstanceSizes" "nodeClass")) -}}
{{- fail (printf "pools.aws.%s is not a karpenter-aws setting -- pools.aws holds cluster, tags, runInstanceSizes and nodeClass" $key) -}}
{{- end -}}
{{- end -}}
{{- include "pools.keys" (dict "at" "pools.aws.cluster" "value" ($p.aws.cluster | default dict) "allowed" (list "discoveryTag" "instanceProfile" "kmsKeyId" "userData") "what" "a cluster fact the kubernetes-cluster module outputs") -}}
{{- include "karpenter-aws.nodeClassKeys" (dict "at" "pools.aws.nodeClass" "nodeClass" ($p.aws.nodeClass | default dict)) -}}
{{- range $name, $class := $p.classes -}}
{{- with ($class.aws | default dict).nodeClass -}}
{{- include "karpenter-aws.nodeClassKeys" (dict "at" (printf "pools.classes.%s.aws.nodeClass" $name) "nodeClass" .) -}}
{{- end -}}
{{- end -}}

{{- if not $p.classes -}}
{{- /* No classes declared: nothing renders, and the cluster facts below are not
       this deployment's to supply. */ -}}
{{- else -}}

{{- range $field := list "discoveryTag" "instanceProfile" "kmsKeyId" -}}
{{- if not (index $p.aws.cluster $field) -}}
{{- fail (printf "pools.classes names %d class(es) and pools.aws.cluster.%s is empty -- it comes from the kubernetes-cluster module's outputs, and without it the EC2NodeClass never reaches Ready" (len $p.classes) $field) -}}
{{- end -}}
{{- end -}}

{{- /* sprig's b64dec renders its own error text in place of a script it cannot decode. */ -}}
{{- with $p.aws.cluster.userData -}}
{{- if not (regexMatch "^[A-Za-z0-9+/]+={0,2}$" .) -}}
{{- fail "pools.aws.cluster.userData is not base64 -- it is the cloud root's DFE_NODE_USER_DATA output, carried unchanged" -}}
{{- end -}}
{{- end -}}

{{- $policies := list "WhenEmpty" "WhenEmptyOrUnderutilized" "Balanced" -}}
{{- $reasons := list "Underutilized" "Empty" "Drifted" -}}
{{- range $name, $class := $p.classes -}}

{{- if not (and $class.aws (kindIs "map" $class.aws)) -}}
{{- fail (printf "pools.classes.%s.aws is empty -- the karpenter-aws renderer reads the class's instance families and generation from it" $name) -}}
{{- end -}}
{{- range $key, $_ := $class.aws -}}
{{- if not (has $key (list "families" "generationGt" "generationIn" "nodeClass")) -}}
{{- fail (printf "pools.classes.%s.aws.%s is not a karpenter-aws field -- the class's shared fields sit beside aws, not under it" $name $key) -}}
{{- end -}}
{{- end -}}

{{- if not $class.aws.families -}}
{{- fail (printf "pools.classes.%s.aws.families is empty -- a pool with no family has nothing to launch" $name) -}}
{{- end -}}

{{- /* A test run's size list must hold a size the pool's pod fits, judged by size name and the c, m or r family's GiB a vCPU. */ -}}
{{- if and (omit ($p.aws.tags | default dict) "InspectorEc2Exclusion") $p.aws.runInstanceSizes (or $class.minVcpu $class.minMemoryGib) -}}
{{- $gib := get (dict "c" 2 "m" 4 "r" 8) (substr 0 1 (first $class.aws.families)) -}}
{{- $holds := false -}}
{{- range $size := $p.aws.runInstanceSizes -}}
{{- $vcpu := get (dict "medium" 1 "large" 2 "xlarge" 4) $size -}}
{{- if regexMatch "^[0-9]+xlarge$" $size -}}
{{- $vcpu = mul 4 (trimSuffix "xlarge" $size | int) -}}
{{- end -}}
{{- if not $vcpu -}}
{{- $holds = true -}}
{{- else if and (ge (int $vcpu) (int $class.minVcpu)) (or (not $gib) (ge (int (mul $vcpu $gib)) (int $class.minMemoryGib))) -}}
{{- $holds = true -}}
{{- end -}}
{{- end -}}
{{- if not $holds -}}
{{- fail (printf "pools.classes.%s needs a node of %d vCPU and %d GiB, and no size in pools.aws.runInstanceSizes (%s) is that large -- add one that is" $name (int $class.minVcpu) (int $class.minMemoryGib) (join ", " $p.aws.runInstanceSizes)) -}}
{{- end -}}
{{- end -}}

{{- if not $class.arch -}}
{{- fail (printf "pools.classes.%s.arch is empty -- cloud pools are arm64, and an unset arch lets Karpenter launch an image the DFE manifests have no layer for" $name) -}}
{{- end -}}

{{- if not $class.capacityTypes -}}
{{- fail (printf "pools.classes.%s.capacityTypes is empty -- name on-demand, or spot with on-demand behind it" $name) -}}
{{- end -}}

{{- if not (has ($class.consolidation | default dict).policy $policies) -}}
{{- fail (printf "pools.classes.%s.consolidation.policy is %q -- the CRD takes WhenEmpty, WhenEmptyOrUnderutilized or Balanced" $name (($class.consolidation | default dict).policy | toString)) -}}
{{- end -}}

{{- if not $class.consolidation.after -}}
{{- fail (printf "pools.classes.%s.consolidation.after is empty -- the CRD requires it, and its own default of 0s consolidates the moment a node looks idle" $name) -}}
{{- end -}}

{{- if not $class.budgets -}}
{{- fail (printf "pools.classes.%s.budgets is empty -- the CRD's default budget lets 10%% of the pool terminate at once, which takes a quorum with it on a pool of three" $name) -}}
{{- end -}}

{{- /* The CRD's own patterns for nodes and duration, and its pairing rule for schedule. */ -}}
{{- range $i, $budget := $class.budgets -}}
{{- if not (regexMatch "^((100|[0-9]{1,2})%|[0-9]+)$" (toString $budget.nodes)) -}}
{{- fail (printf "pools.classes.%s.budgets[%d].nodes is %q -- the CRD takes a node count or a whole percent up to 100%%, such as 1 or 25%%" $name $i (toString $budget.nodes)) -}}
{{- end -}}
{{- range $reason := ($budget.reasons | default list) -}}
{{- if not (has $reason $reasons) -}}
{{- fail (printf "pools.classes.%s.budgets[%d] names reason %q -- the CRD takes Underutilized, Empty or Drifted, and no reasons at all means every one" $name $i (toString $reason)) -}}
{{- end -}}
{{- end -}}
{{- if and $budget.schedule (not $budget.duration) -}}
{{- fail (printf "pools.classes.%s.budgets[%d] sets schedule with no duration -- the CRD refuses either without the other" $name $i) -}}
{{- end -}}
{{- if and $budget.duration (not $budget.schedule) -}}
{{- fail (printf "pools.classes.%s.budgets[%d] sets duration with no schedule -- the CRD refuses either without the other" $name $i) -}}
{{- end -}}
{{- with $budget.duration -}}
{{- if not (regexMatch "^((([0-9]+(h|m))|([0-9]+h[0-9]+m))(0s)?)$" (toString .)) -}}
{{- fail (printf "pools.classes.%s.budgets[%d].duration is %q -- the CRD takes hours and minutes only, such as 20h or 3h30m" $name $i (toString .)) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- /* An inactive budget allows everything, so a reason only scheduled budgets
       name is unlimited whenever none of them is running. */ -}}
{{- range $reason := $reasons -}}
{{- $covered := false -}}
{{- range $budget := $class.budgets -}}
{{- if and (not $budget.schedule) (or (not $budget.reasons) (has $reason ($budget.reasons | default list))) -}}
{{- $covered = true -}}
{{- end -}}
{{- end -}}
{{- if not $covered -}}
{{- fail (printf "pools.classes.%s names no always-on budget for %s -- Karpenter leaves a reason no active budget names unlimited, so add one with no schedule" $name $reason) -}}
{{- end -}}
{{- end -}}

{{- if not $class.expireAfter -}}
{{- fail (printf "pools.classes.%s.expireAfter is empty -- the CRD defaults it to 720h, so leaving it out is a forced 30-day replacement rather than no expiry. Say Never when that is what is meant" $name) -}}
{{- end -}}

{{- /* Karpenter's own CRD pattern. With no value a blocked drain waits forever. */ -}}
{{- $grace := include "karpenter-aws.terminationGracePeriod" (dict "ctx" $.ctx "class" $class) -}}
{{- if not (regexMatch "^([0-9]+(s|m|h))+$" $grace) -}}
{{- fail (printf "pools.classes.%s resolves terminationGracePeriod %q -- Karpenter takes digits then s, m or h, such as 24h, and with none a drain a PodDisruptionBudget blocks waits forever. Set pools.terminationGracePeriod, or the class's own" $name $grace) -}}
{{- end -}}

{{- if not $class.limits -}}
{{- fail (printf "pools.classes.%s.limits is empty -- an unlimited pool answers a runaway workload by buying nodes until the account's quota stops it" $name) -}}
{{- end -}}

{{- if and (not $class.aws.generationGt) (not $class.aws.generationIn) -}}
{{- fail (printf "pools.classes.%s.aws names neither generationGt nor generationIn -- without one, Karpenter may launch a family generation the shape policy rejected" $name) -}}
{{- end -}}

{{- /* Karpenter ANDs the requirements, so a floor at or above a listed family
       silently deletes that family. */ -}}
{{- range $family := $class.aws.families -}}
{{- $gen := include "karpenter-aws.generation" (dict "family" $family) -}}
{{- if not $gen -}}
{{- fail (printf "pools.classes.%s.aws.families names %q, which carries no generation digit -- Karpenter's instance-family label is the full family including its generation, such as m9g" $name $family) -}}
{{- end -}}
{{- if $class.aws.generationIn -}}
{{- if not (has $gen ($class.aws.generationIn | toStrings)) -}}
{{- fail (printf "pools.classes.%s pins generation %v and lists family %q, which is generation %s -- the two are ANDed, so that family can never be launched" $name $class.aws.generationIn $family $gen) -}}
{{- end -}}
{{- else if le (int $gen) (int $class.aws.generationGt) -}}
{{- fail (printf "pools.classes.%s sets generationGt %v and lists family %q at generation %s -- the two are ANDed, so that family can never be launched. The floor is one BELOW the oldest family named" $name $class.aws.generationGt $family $gen) -}}
{{- end -}}
{{- end -}}

{{- $nc := include "karpenter-aws.nodeClass" (dict "ctx" $.ctx "class" $class) | fromYaml -}}
{{- if not $nc.rootVolume.sizeGi -}}
{{- fail (printf "pools.classes.%s resolves no root volume size -- set pools.aws.nodeClass.rootVolume.sizeGi, or the class's own aws.nodeClass override" $name) -}}
{{- end -}}
{{- if not $nc.rootVolume.throughputMibS -}}
{{- fail (printf "pools.classes.%s resolves no root volume throughput -- unset, the EBS CSI default of 125 MiB/s applies whatever the volume's size" $name) -}}
{{- end -}}
{{- /* gp3 in a launch template, EC2 API reference, LaunchTemplateEbsBlockDeviceRequest. */ -}}
{{- $gib := int $nc.rootVolume.sizeGi -}}
{{- $mibS := int $nc.rootVolume.throughputMibS -}}
{{- $iops := int ($nc.rootVolume.iops | default 3000) -}}
{{- $maxIops := max 3000 (min 80000 (mul 500 $gib)) -}}
{{- $maxMibS := min 2000 (div $iops 4) -}}
{{- if gt $gib 65536 -}}
{{- fail (printf "pools.classes.%s asks for a %d GiB root volume. gp3 takes up to 65536" $name $gib) -}}
{{- end -}}
{{- if or (lt $iops 3000) (gt $iops (int $maxIops)) -}}
{{- fail (printf "pools.classes.%s asks for %d IOPS on the root volume. gp3 takes 3000 to %d at %d GiB" $name $iops $maxIops $gib) -}}
{{- end -}}
{{- if or (lt $mibS 125) (gt $mibS (int $maxMibS)) -}}
{{- fail (printf "pools.classes.%s asks for %d MiB/s on the root volume. gp3 takes 125 to %d at %d IOPS" $name $mibS $maxMibS $iops) -}}
{{- end -}}

{{- end -}}
{{- end -}}
{{- end -}}
