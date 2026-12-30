#!/usr/bin/env bash
#  Project:      dfe-infra
#  File:         destroy.sh
#  Purpose:      Clean teardown of DFE deployment (reverse of bootstrap.sh)
#  Language:     Bash
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
set -euo pipefail

DRY_RUN="${DFE_DRY_RUN:-false}"
# The most any one delete below waits; kubectl's own default is to wait forever.
DELETE_TIMEOUT="120s"
# Seconds step 1 waits for the Argo CD Applications to go.
APPLICATIONS_WAIT=300
# Seconds step 1 gives the load balancer controller to delete what it created.
LOAD_BALANCERS_WAIT=300
# Seconds step 1 gives Karpenter to terminate the nodes its pools launched and release the pools.
NODECLAIMS_WAIT=600
# Seconds step 9 gives the volumes the deleted namespaces claimed to go with their disks.
VOLUMES_WAIT=180
# Seconds one request to the API server gets, and the least one gets near the end of a wait.
REQUEST_TIMEOUT=60
REQUEST_FLOOR=10
# The namespaces step 4 deletes, then steps 7 and 8. With the app namespace and keda
# they are every namespace this teardown removes, and the only ones step 1 touches.
DATA_NAMESPACES=(strimzi kafka clickhouse clickhouse-operator-system clickhouse-operator cnpg cnpg-system documentdb-operator otel hyperdx reloader external-dns redpanda-operator forgejo gitea links)
PLATFORM_NAMESPACES=(argocd envoy-gateway-system cert-manager external-secrets)
# The fleet tunnel's namespace holds its CA and client allocations so it goes only when asked for.
TUNNEL_NAMESPACE=culvert
if [[ "${DFE_DELETE_TUNNEL:-false}" == "true" ]]; then
    DATA_NAMESPACES+=("${TUNNEL_NAMESPACE}")
fi
# What bootstrap.sh names the registry pull secret it writes for a private mirror.
PULL_SECRET=ghcr-pull-secret
# The tunnel's copy of the in-cluster CA, which the next install would trust in place of its own new root.
TUNNEL_CERTIFICATE=dfe-culvert-tls
# The labels the DocumentDB operator puts on each volume of HyperDX's store, which
# helm/charts/documentdb names dfe-documentdb in the cnpg namespace.
DOCUMENTDB_VOLUMES="documentdb.io/cluster=dfe-documentdb,documentdb.io/namespace=cnpg"
# Facts off the Argo CD cluster secret, which step 7 deletes, or the caller's DFE_* environment.
CLUSTER_CLOUD=""
CLUSTER_REGION=""
CLUSTER_NAME=""
CLUSTER_VPC=""
CLUSTER_RUN_TAGS=""
# The namespace the apps run in, which the deployment chose.
APP_NAMESPACE=""
# Where those facts came from, for step 9's report.
CLUSTER_FACTS_SOURCE="the cluster secret"
# The Applications a wait gave up on, which no later wait counts.
OVERDUE_APPLICATIONS=""
# What Karpenter still held when step 1 gave up on it.
OVERDUE_POOLS=""
# The namespaces that outlived their delete, looked at again at the end.
OVERDUE_NAMESPACES=""
# Every namespace this teardown deleted, whose volumes step 9 looks for.
DELETED_NAMESPACES=""
# What is left at the end, one line each, and the exit code that says so: 3 when it goes
# with the cluster and its network, 4 when any of it outlives them.
LEFT=""
LEFT_EXIT=0
# The volumes kept because their storage class retains them, one line each.
KEPT=""

left_behind() {
    LEFT="${LEFT}  - ${2}"$'\n'
    if (( ${1} > LEFT_EXIT )); then
        LEFT_EXIT="${1}"
    fi
}

# kubectl waits forever on an API server that accepts and never answers, so each request gets
# REQUEST_TIMEOUT, or what is left of the calling wait's deadline. A delete that waits has its own --timeout.
kubectl() {
    local arg left limit="${REQUEST_TIMEOUT}"
    for arg in "$@"; do
        if [[ "${arg}" == --timeout=* ]]; then
            command kubectl "$@"
            return
        fi
    done
    if [[ -n "${deadline:-}" ]]; then
        left=$((deadline - $(date +%s)))
        (( left >= limit )) || limit="${left}"
        (( limit >= REQUEST_FLOOR )) || limit="${REQUEST_FLOOR}"
    fi
    command kubectl "$@" --request-timeout="${limit}s"
}

run() {
    if [[ "${DRY_RUN}" == "true" ]]; then
        echo "[DRY-RUN] $*"
    else
        "$@"
    fi
}

# Success only when kubectl answered and no KEDA operator pod is running, so an
# unreadable answer never reads as "gone".
keda_operator_absent() {
    local pods
    pods="$(kubectl -n keda get pods -l app.kubernetes.io/name=keda-operator \
        --field-selector=status.phase=Running -o name 2>/dev/null)" || return 1
    [[ -z "${pods}" ]]
}

# Only the KEDA operator clears finalizer.keda.sh, so a KEDA resource still
# terminating once the operator is gone would hold its Argo Application forever.
clear_stranded_keda_finalizers() {
    local resource kind ns name finalizers
    keda_operator_absent || return 0
    for resource in scaledobjects scaledjobs triggerauthentications; do
        while read -r kind ns name finalizers; do
            [[ "${finalizers}" == *'"finalizer.keda.sh"'* ]] || continue
            if kubectl patch "${kind}.keda.sh" "${name}" -n "${ns}" --type merge \
                -p '{"metadata":{"finalizers":null}}' >/dev/null 2>&1; then
                echo "  no KEDA operator is running: cleared finalizer.keda.sh from ${kind} ${ns}/${name}"
            else
                echo "  WARN: could not clear finalizer.keda.sh from ${kind} ${ns}/${name}"
            fi
        done < <(kubectl get "${resource}.keda.sh" -A -o jsonpath='{range .items[?(@.metadata.deletionTimestamp)]}{.kind}{" "}{.metadata.namespace}{" "}{.metadata.name}{" "}{.metadata.finalizers}{"\n"}{end}' 2>/dev/null || true)
    done
}

# The Applications, one a line and none where Argo CD's CRD is not installed. Fails when they cannot be listed.
list_applications() {
    local listing
    if ! listing="$(kubectl -n argocd get applications.argoproj.io -o name 2>&1)"; then
        [[ "${listing}" == *"doesn't have a resource type"* ]]
        return
    fi
    grep '^application' <<<"${listing}" || true
}

# Bounded by the clock, kubectl calls included, and blind to the held-back
# names in ${1} and any an earlier wait gave up on. The poll under way
# at the deadline finishes so the wait ends within one poll of APPLICATIONS_WAIT.
await_applications_gone() {
    local held="${1:-} ${OVERDUE_APPLICATIONS}" started now deadline nap app remaining listed unread
    started="$(date +%s)"
    deadline=$((started + APPLICATIONS_WAIT))
    while :; do
        clear_stranded_keda_finalizers
        remaining=""
        unread=""
        listed="$(list_applications)" || unread=" any the cluster would not list"
        while read -r app; do
            if [[ -n "${app}" && " ${held} " != *" ${app#*/} "* ]]; then
                remaining="${remaining} ${app#*/}"
            fi
        done <<<"${listed}"
        if [[ -z "${remaining}${unread}" ]]; then
            return 0
        fi
        now="$(date +%s)"
        (( now < deadline )) || break
        nap=$((deadline - now))
        (( nap <= 5 )) || nap=5
        sleep "${nap}"
    done
    OVERDUE_APPLICATIONS="${OVERDUE_APPLICATIONS}${remaining}"
    echo "  WARN: ArgoCD Applications still present after $((now - started))s, continuing:${remaining}${unread}"
}

# Nothing clears resources-finalizer.argocd.argoproj.io once Argo is gone, and an
# Application still carrying it holds the argocd namespace in Terminating for good.
release_stranded_applications() {
    local app listed
    if ! listed="$(list_applications)"; then
        left_behind 3 "the Applications, which could not be listed, and what they deployed"
        return 0
    fi
    while read -r app; do
        [[ -n "${app}" ]] || continue
        if kubectl -n argocd patch "${app}" --type merge \
            -p '{"metadata":{"finalizers":null}}' >/dev/null 2>&1; then
            echo "  Argo is about to go: cleared the finalizers on ${app}, which never finished deleting its resources"
        else
            echo "  WARN: could not clear the finalizers on ${app}"
        fi
        left_behind 3 "what ${app} deployed, which Argo never finished deleting"
    done <<<"${listed}"
}

# Bounded, so a namespace held by a finalizer whose controller is already gone
# cannot stall the teardown; one still terminating says what holds it.
delete_namespace() {
    local ns="${1}" held
    if [[ "${DRY_RUN}" == "true" ]]; then
        echo "[DRY-RUN] kubectl delete ns ${ns} --ignore-not-found --timeout=${DELETE_TIMEOUT}"
        return 0
    fi
    DELETED_NAMESPACES="${DELETED_NAMESPACES} ${ns}"
    kubectl delete ns "${ns}" --ignore-not-found --timeout="${DELETE_TIMEOUT}" 2>/dev/null && return 0
    held="$(kubectl get ns "${ns}" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.message}{" "}{end}' 2>/dev/null || true)"
    echo "  WARN: namespace ${ns} still terminating after ${DELETE_TIMEOUT}, continuing: ${held:-nothing on it says why}"
    OVERDUE_NAMESPACES="${OVERDUE_NAMESPACES}${ns}"$'\n'
}

# An unreadable answer never reads as gone.
name_namespaces_left() {
    local ns found
    while read -r ns; do
        [[ -n "${ns}" ]] || continue
        if ! found="$(kubectl get ns "${ns}" --ignore-not-found -o name 2>/dev/null)" || [[ -n "${found}" ]]; then
            left_behind 3 "namespace ${ns}"
        fi
    done <<<"${OVERDUE_NAMESPACES}"
}

# The one command that deletes the disk of volume ${1}. Once tofu destroy has taken the
# cluster no provisioner is left to do it so an EBS disk is then deleted by its id.
delete_volume_command() {
    local pv="${1}" disk="${2}" driver="${3}"
    if [[ "${DFE_CLUSTER_DESTROYED:-false}" == "true" && "${driver}" == ebs.csi.aws.com ]]; then
        echo "aws ec2 delete-volume --region ${CLUSTER_REGION:-<region>} --volume-id ${disk}"
    else
        echo "kubectl patch persistentvolume/${pv} --type merge -p '{\"spec\":{\"persistentVolumeReclaimPolicy\":\"Delete\"}}'"
    fi
}

# "gone|<text>" per volume claimed from a namespace in ${1} that should go with its claim, and
# "kept|<text>" per one whose class retains it. HyperDX's store is the former: our chart sets its
# Retain and step 3 takes it off. Fails when they cannot be listed.
volumes_claimed_from() {
    local listing pv ns claim disk policy size driver store
    listing="$(kubectl get persistentvolumes -o jsonpath='{range .items[*]}{.metadata.name}{"|"}{.spec.claimRef.namespace}{"|"}{.spec.claimRef.name}{"|"}{.spec.csi.volumeHandle}{"|"}{.spec.persistentVolumeReclaimPolicy}{"|"}{.spec.capacity.storage}{"|"}{.spec.csi.driver}{"|"}{.metadata.labels.documentdb\.io/cluster}{"\n"}{end}' 2>/dev/null)" || return 1
    while IFS='|' read -r pv ns claim disk policy size driver store; do
        [[ -n "${ns}" && " ${1} " == *" ${ns} "* ]] || continue
        if [[ "${policy}" == "Retain" && -z "${store}" ]]; then
            echo "kept|volume ${pv}${disk:+ and its disk ${disk}}, ${size}, claimed by ${ns}/${claim}: $(delete_volume_command "${pv}" "${disk}" "${driver}")"
        else
            echo "gone|volume ${pv}${disk:+ and its disk ${disk}}, claimed by ${ns}/${claim}"
        fi
    done <<<"${listing}"
}

# Sorts the lines of ${1} into KEPT and, each after the text in ${2}, what is left behind.
record_volumes() {
    local fate volume
    while IFS='|' read -r fate volume; do
        case "${fate}" in
            kept) KEPT="${KEPT}  - ${volume}"$'\n' ;;
            gone) left_behind 4 "${2:-}${volume}" ;;
        esac
    done <<<"${1}"
}

# A disk its provisioner has not deleted outlives the cluster and an unreadable list never reads as gone.
await_volumes_gone() {
    local started now deadline nap left
    started="$(date +%s)"
    deadline=$((started + VOLUMES_WAIT))
    while :; do
        if ! left="$(volumes_claimed_from "${DELETED_NAMESPACES}")"; then
            left="gone|the volumes the deleted namespaces claimed, which could not be listed"
        elif [[ $'\n'"${left}" != *$'\n'"gone|"* ]]; then
            record_volumes "${left}"
            return 0
        fi
        now="$(date +%s)"
        (( now < deadline )) || break
        nap=$((deadline - now))
        (( nap <= 5 )) || nap=5
        sleep "${nap}"
    done
    echo "  WARN: volumes the deleted namespaces claimed are still there after $((now - started))s"
    record_volumes "${left}"
}

# The kept tunnel's disk, when the caller destroys the cluster next and nothing would delete it.
name_tunnel_disk() {
    local left
    if left="$(volumes_claimed_from "${TUNNEL_NAMESPACE}")"; then
        record_volumes "${left}" "the fleet tunnel's "
    else
        left_behind 4 "the fleet tunnel's volumes, which could not be listed"
    fi
}

# Without DFE_DELETE_TUNNEL the namespace goes only when nothing in it could be the tunnel's: its
# PKI is a claim or, on external PKI, a Secret. The registry credential and the in-cluster certificate go either way.
settle_tunnel_namespace() {
    local held found secret
    if [[ "${DRY_RUN}" == "true" ]]; then
        echo "[DRY-RUN] kubectl -n ${TUNNEL_NAMESPACE} delete secret ${PULL_SECRET} ${TUNNEL_CERTIFICATE}, and the namespace once it holds no claim, Secret or workload"
        return 0
    fi
    if ! found="$(kubectl get ns "${TUNNEL_NAMESPACE}" --ignore-not-found -o name 2>/dev/null)"; then
        left_behind 3 "namespace ${TUNNEL_NAMESPACE}, which could not be read"
        return 0
    fi
    [[ -n "${found}" ]] || return 0
    # First, or a running cert-manager writes the Secret again. It fails where the CRD is absent, and nothing would write it then.
    kubectl -n "${TUNNEL_NAMESPACE}" delete certificates.cert-manager.io "${TUNNEL_CERTIFICATE}" --ignore-not-found --timeout="${DELETE_TIMEOUT}" >/dev/null 2>&1 || true
    for secret in "${PULL_SECRET}" "${TUNNEL_CERTIFICATE}"; do
        if ! kubectl -n "${TUNNEL_NAMESPACE}" delete secret "${secret}" --ignore-not-found --timeout="${DELETE_TIMEOUT}" >/dev/null 2>&1; then
            echo "  WARN: could not delete the secret ${TUNNEL_NAMESPACE}/${secret}"
            left_behind 3 "the secret ${TUNNEL_NAMESPACE}/${secret}"
        fi
    done
    if ! held="$(kubectl -n "${TUNNEL_NAMESPACE}" get persistentvolumeclaims,secrets,deployments,statefulsets,daemonsets -o name 2>/dev/null)"; then
        held="contents that could not be listed"
        left_behind 3 "namespace ${TUNNEL_NAMESPACE}, whose contents could not be listed"
    elif [[ -z "${held}" ]]; then
        echo "  ${TUNNEL_NAMESPACE} holds nothing of a tunnel's, so it goes too"
        delete_namespace "${TUNNEL_NAMESPACE}"
        return 0
    fi
    echo "  ${TUNNEL_NAMESPACE} left in place with ${held//$'\n'/, } -- DFE_DELETE_TUNNEL=true (dfe-ops teardown --with-tunnel) deletes it, with any CA and client allocations the fleet tunnel keeps there, and its disk outlives a destroyed cluster otherwise"
}

# The annotation bootstrap.sh puts on the namespace of an operator it installed
# (DFE_OWNED_ANNOTATION there). An operator without it was adopted from the
# cluster and may serve other tenants, so this teardown leaves it running.
OWNED_ANNOTATION='dfe\.hyperi\.io/installed-by-bootstrap'

# Success when bootstrap installed the operator whose namespace this is. A dry run
# reads nothing and counts every operator as installed, so it prints the full order.
bootstrap_installed() {
    local owned
    [[ "${DRY_RUN}" == "true" ]] && return 0
    owned="$(kubectl get ns "${1}" -o "jsonpath={.metadata.annotations.${OWNED_ANNOTATION}}" 2>/dev/null)" || return 1
    [[ "${owned}" == "true" ]]
}

# Success when this teardown deletes the namespace; anything elsewhere belongs to
# another tenant on the cluster and is never touched.
torn_down_namespace() {
    local listed
    [[ "${1}" == keda || "${1}" == "${APP_NAMESPACE}" ]] && return 0
    for listed in "${DATA_NAMESPACES[@]}" "${PLATFORM_NAMESPACES[@]}"; do
        [[ "${1}" == "${listed}" ]] && return 0
    done
    return 1
}

# The cluster secret lives in the argocd namespace step 7 deletes, so it is read first.
# A bootstrap that stopped before writing it, or a second teardown, leaves none, and
# then the caller's DFE_* facts stand in: `dfe-ops teardown --from-terraform` passes them.
read_cluster_facts() {
    local facts
    if facts="$(kubectl -n argocd get secret dfe-cluster -o jsonpath='{.metadata.annotations.dfe\.hyperi\.io/cloud}{"\n"}{.metadata.annotations.dfe\.hyperi\.io/region}{"\n"}{.metadata.annotations.dfe\.hyperi\.io/cluster_name}{"\n"}{.metadata.annotations.dfe\.hyperi\.io/vpc_id}{"\n"}{.metadata.annotations.dfe\.hyperi\.io/run_tags}{"\n"}{.metadata.annotations.dfe\.hyperi\.io/dfe_namespace}{"\n"}' 2>/dev/null)"; then
        { read -r CLUSTER_CLOUD; read -r CLUSTER_REGION; read -r CLUSTER_NAME; read -r CLUSTER_VPC; read -r CLUSTER_RUN_TAGS; read -r APP_NAMESPACE; } <<<"${facts}" || true
    fi
    APP_NAMESPACE="${APP_NAMESPACE:-${DFE_NAMESPACE:-}}"
    [[ -z "${CLUSTER_CLOUD}" ]] || return 0
    CLUSTER_CLOUD="${DFE_CLOUD:-}"
    CLUSTER_REGION="${DFE_REGION:-}"
    CLUSTER_NAME="${DFE_KUBE_CLUSTER_NAME:-}"
    CLUSTER_VPC="${DFE_VPC_ID:-}"
    CLUSTER_RUN_TAGS="${DFE_RUN_TAGS:-}"
    CLUSTER_FACTS_SOURCE="the DFE_* environment"
}

# An Application that syncs ApplicationSets recreates any one deleted, and its own delete then
# cascades through every Application the copy adopted, both controllers included.
release_applicationset_owners() {
    local name kinds
    while read -r name kinds; do
        [[ -n "${name}" && " ${kinds} " == *" ApplicationSet "* ]] || continue
        if kubectl -n argocd patch applications.argoproj.io "${name}" --type merge \
            -p '{"metadata":{"finalizers":null}}' >/dev/null 2>&1 \
            && kubectl -n argocd delete applications.argoproj.io "${name}" --wait=false >/dev/null 2>&1; then
            echo "  ${name} syncs ApplicationSets: deleted it without its finalizer, so it neither puts them back nor cascades through them"
        else
            echo "  WARN: could not delete ${name}, which syncs ApplicationSets, without its finalizer"
        fi
    done < <(kubectl -n argocd get applications.argoproj.io -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.resources[*].kind}{"\n"}{end}' 2>/dev/null || true)
}

# Success when ${1}, an Application's sources, names chart ${2}. A digest-pinned
# chart is an OCI source with no chart field, so its name ends the repoURL. A git
# repoURL ending the same way names a repo.
names_chart() {
    local source sources
    read -ra sources <<<"${1}"
    for source in "${sources[@]}"; do
        if [[ "${source}" == "${2}" || ( "${source}" == oci://* && "${source}" == */"${2}" ) ]]; then
            return 0
        fi
    done
    return 1
}

# "<role> <name>" per Application -- lb, karpenter, pools, operator (a data
# operator) or other -- and nothing when they cannot be listed. pools goes by
# the Application's name, which layer2-platform.yaml keeps while its chart moves.
application_roles() {
    local listing name sources role
    listing="$(kubectl -n argocd get applications.argoproj.io -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.spec.source.chart}{" "}{.spec.source.path}{" "}{.spec.source.repoURL}{" "}{.spec.sources[*].chart}{" "}{.spec.sources[*].path}{" "}{.spec.sources[*].repoURL}{"\n"}{end}' 2>/dev/null)" || return 0
    while read -r name sources; do
        [[ -n "${name}" ]] || continue
        if [[ "${name}" == karpenter-pools-* ]]; then
            role=pools
        elif names_chart "${sources}" aws-load-balancer-controller; then
            role=lb
        elif names_chart "${sources}" karpenter; then
            role=karpenter
        elif names_chart "${sources}" strimzi-kafka-operator || names_chart "${sources}" clickhouse-operator-helm \
            || names_chart "${sources}" documentdb-operator || [[ " ${sources} " == *"//charts.redpanda.com"* ]]; then
            role=operator
        else
            role=other
        fi
        echo "${role} ${name}"
    done <<<"${listing}"
}

# The names of the Applications in ${2} with role ${1}, space-separated.
names_in_role() {
    local want="${1}" role name names=""
    while read -r role name; do
        if [[ "${role}" == "${want}" && -n "${name}" ]]; then
            names="${names} ${name}"
        fi
    done <<<"${2}"
    echo "${names# }"
}

# Deletes without waiting every Application in ${1} but the data operators',
# which step 3 deletes once their CRs are gone, or all of them when none is one.
delete_applications_but_operators() {
    local role name names=()
    if [[ -z "$(names_in_role operator "${1}")" ]]; then
        kubectl -n argocd delete applications.argoproj.io --all --wait=false 2>/dev/null || true
        return 0
    fi
    while read -r role name; do
        if [[ "${role}" != operator && -n "${name}" ]]; then
            names+=("${name}")
        fi
    done <<<"${1}"
    (( ${#names[@]} > 0 )) || return 0
    kubectl -n argocd delete applications.argoproj.io "${names[@]}" --wait=false 2>/dev/null || true
}

# Only its operator clears a data CR's finalizer, and while a CR stands its
# operator puts back any PodDisruptionBudget deleted from under it, so each CR
# goes while step 1 keeps the operators running, before the drain. Bounded all the same.
delete_data_resources() {
    run kubectl -n strimzi delete kafka --all --timeout="${DELETE_TIMEOUT}" 2>/dev/null || true
    # The kafka chart's Redpanda cluster, on the redpanda provider.
    run kubectl -n strimzi delete redpandas.cluster.redpanda.com --all --timeout="${DELETE_TIMEOUT}" 2>/dev/null || true
    # HyperDX's store. Its operator clears the CR's finalizer, and the CloudNativePG
    # Cluster it owns goes with it, or with the delete after it.
    run kubectl -n cnpg delete dbs.documentdb.io --all --timeout="${DELETE_TIMEOUT}" 2>/dev/null || true
    run kubectl -n cnpg delete clusters.postgresql.cnpg.io --all --timeout="${DELETE_TIMEOUT}" 2>/dev/null || true
    # ClickHouseCluster and KeeperCluster are the clickhouse.com operator's kinds,
    # clickhouseinstallation the Altinity operator's, and any left keeps its
    # finalizer and blocks step 4's namespace delete.
    run kubectl -n clickhouse delete clickhousecluster --all --timeout="${DELETE_TIMEOUT}" 2>/dev/null || true
    run kubectl -n clickhouse delete keepercluster --all --timeout="${DELETE_TIMEOUT}" 2>/dev/null || true
    run kubectl -n clickhouse delete clickhouseinstallation --all --timeout="${DELETE_TIMEOUT}" 2>/dev/null || true
}

# The store's volumes are Retain, so its disks would outlive the teardown. With
# the operator gone nothing puts Retain back, and Delete hands each volume and its
# disk to the provisioner, now or when the namespace delete releases its claim.
release_documentdb_volumes() {
    local volumes pv
    if ! volumes="$(kubectl get persistentvolumes -l "${DOCUMENTDB_VOLUMES}" -o name 2>/dev/null)"; then
        echo "  WARN: could not list the volumes labelled ${DOCUMENTDB_VOLUMES}, so any the store kept stay"
        return 0
    fi
    if [[ -z "${volumes}" ]]; then
        echo "  no volume labelled ${DOCUMENTDB_VOLUMES} is left"
        return 0
    fi
    while read -r pv; do
        [[ -n "${pv}" ]] || continue
        if kubectl patch "${pv}" --type merge -p '{"spec":{"persistentVolumeReclaimPolicy":"Delete"}}' >/dev/null 2>&1; then
            echo "  ${pv} of HyperDX's store set to Delete, so it goes with its disk"
        else
            echo "  WARN: could not set ${pv} of HyperDX's store to Delete, so it and its disk stay"
        fi
    done <<<"${volumes}"
}

# A PodDisruptionBudget or karpenter.sh/do-not-disrupt in a namespace this
# teardown removes protects nothing now but still holds a draining node, so
# both go before the pools.
release_drain_blockers() {
    local ns name hold
    while IFS='|' read -r ns name; do
        if [[ -z "${name}" ]] || ! torn_down_namespace "${ns}"; then
            continue
        fi
        kubectl -n "${ns}" delete poddisruptionbudgets.policy "${name}" --ignore-not-found --wait=false >/dev/null 2>&1 \
            || echo "  WARN: could not delete PodDisruptionBudget ${ns}/${name}"
    done < <(kubectl get poddisruptionbudgets.policy -A -o jsonpath='{range .items[*]}{.metadata.namespace}{"|"}{.metadata.name}{"\n"}{end}' 2>/dev/null || true)
    while IFS='|' read -r ns name hold; do
        if [[ -z "${hold}" ]] || ! torn_down_namespace "${ns}"; then
            continue
        fi
        kubectl -n "${ns}" annotate pod "${name}" karpenter.sh/do-not-disrupt- >/dev/null 2>&1 \
            || echo "  WARN: could not take karpenter.sh/do-not-disrupt off pod ${ns}/${name}"
    done < <(kubectl get pods -A -o jsonpath='{range .items[*]}{.metadata.namespace}{"|"}{.metadata.name}{"|"}{.metadata.annotations.karpenter\.sh/do-not-disrupt}{"\n"}{end}' 2>/dev/null || true)
}

# Deletes without waiting the Applications in ${2} with role ${1}, failing when there are none.
delete_applications_in_role() {
    local want="${1}" role name names=()
    while read -r role name; do
        if [[ "${role}" == "${want}" && -n "${name}" ]]; then
            names+=("${name}")
        fi
    done <<<"${2}"
    (( ${#names[@]} > 0 )) || return 1
    kubectl -n argocd delete applications.argoproj.io "${names[@]}" --wait=false 2>/dev/null || true
}

# Bounded, and an unreadable answer never reads as gone: a node still running when Karpenter goes holds the subnets tofu destroy deletes.
# ${1} names the pools' Applications. Karpenter clears an EC2NodeClass's finalizer only after its last NodeClaim so they outlive the nodes.
await_pools_gone() {
    local pools started now deadline nap held left
    read -ra pools <<<"${1}"
    started="$(date +%s)"
    deadline=$((started + NODECLAIMS_WAIT))
    while :; do
        if ! held="$(kubectl get nodeclaims.karpenter.sh -o name 2>/dev/null)"; then
            held="NodeClaims the cluster would not list"
        elif [[ -z "${held}" ]]; then
            held="${1}"
            if left="$(kubectl -n argocd get applications.argoproj.io "${pools[@]}" --ignore-not-found -o name 2>/dev/null)" && [[ -z "${left}" ]]; then
                return 0
            fi
        fi
        now="$(date +%s)"
        (( now < deadline )) || break
        nap=$((deadline - now))
        (( nap <= 5 )) || nap=5
        sleep "${nap}"
    done
    OVERDUE_APPLICATIONS="${OVERDUE_APPLICATIONS} ${1}"
    OVERDUE_POOLS="${held//$'\n'/ }"
    echo "  WARN: Karpenter still holds ${held//$'\n'/ } after $((now - started))s, continuing; step 9 terminates a test run's nodes"
    # Read while Karpenter still runs: its log goes with it and it alone clears an EC2NodeClass's finalizer.
    python3 "$(dirname "$0")/../scripts/dfe-ops" readiness-report --karpenter-only || true
}

# Prints resource|namespace|name|deletionTimestamp|finalizers for each Gateway,
# LoadBalancer Service, Ingress and TargetGroupBinding. Fails when the Services
# or Ingresses cannot be listed; the other two kinds exist only where the edge
# module or the load balancer controller installed their CRDs.
load_balancer_objects() {
    local fields='|{.metadata.namespace}|{.metadata.name}|{.metadata.deletionTimestamp}|{.metadata.finalizers}{"\n"}{end}'
    local status=0
    kubectl get gateways.gateway.networking.k8s.io -A -o jsonpath="{range .items[*]}gateways.gateway.networking.k8s.io${fields}" 2>/dev/null || true
    kubectl get services -A -o jsonpath="{range .items[?(@.spec.type==\"LoadBalancer\")]}services${fields}" 2>/dev/null || status=1
    kubectl get ingresses.networking.k8s.io -A -o jsonpath="{range .items[*]}ingresses.networking.k8s.io${fields}" 2>/dev/null || status=1
    kubectl get targetgroupbindings.elbv2.k8s.aws -A -o jsonpath="{range .items[*]}targetgroupbindings.elbv2.k8s.aws${fields}" 2>/dev/null || true
    return "${status}"
}

# The AWS Load Balancer Controller deletes a load balancer, its target groups and
# its security groups only while it runs, and a security group it leaves behind
# stops tofu destroy deleting the VPC. So everything it reconciles in the
# namespaces this teardown removes is deleted, and it is kept until its *.k8s.aws/
# finalizers clear. Bounded like the Application wait, and an unreadable answer
# never reads as released.
release_load_balancers() {
    local started now deadline nap objects held resource ns name deleting finalizers
    started="$(date +%s)"
    deadline=$((started + LOAD_BALANCERS_WAIT))
    while :; do
        held=""
        objects="$(load_balancer_objects)" || held=" (the cluster did not list every Service and Ingress)"
        while IFS='|' read -r resource ns name deleting finalizers; do
            if [[ -z "${name}" ]] || ! torn_down_namespace "${ns}"; then
                continue
            fi
            if [[ -z "${deleting}" ]]; then
                kubectl -n "${ns}" delete "${resource}" "${name}" --ignore-not-found --wait=false 2>/dev/null \
                    || echo "  WARN: could not delete ${resource} ${ns}/${name}"
            fi
            if [[ "${finalizers}" == *k8s.aws/* ]]; then
                held="${held} ${resource%%.*}/${ns}/${name}"
            fi
        done <<<"${objects}"
        [[ -n "${held}" ]] || return 0
        now="$(date +%s)"
        (( now < deadline )) || break
        nap=$((deadline - now))
        (( nap <= 5 )) || nap=5
        sleep "${nap}"
    done
    echo "  WARN: the load balancer controller still holds${held} after $((now - started))s, continuing"
    left_behind 3 "what the load balancer controller holds:${held}"
}

# The aws CLI's error code alone: its full message can name the caller's account and role.
aws_error_code() {
    local pattern='\(([A-Za-z.]+)\)'
    if [[ "${1}" =~ ${pattern} ]]; then
        echo "${BASH_REMATCH[1]}"
    else
        echo "an error with no code"
    fi
}

# "delete <id>", "keep <id> <why>" or "stray <id> <why>" for each item in the aws JSON on stdin.
# Only a detached one in the VPC named by ${2}, not already terminating, with every tag in ${1} and
# after ${2}, is marked delete, so a filter the API did not apply widens nothing. A stray lacks only
# this run's tags, so this cluster made it and nothing here may delete it.
select_run_owned() {
    python3 -c '
import json, sys
try:
    need = json.loads(sys.argv[1])
    raw = sys.stdin.read()
    data = json.loads(raw) if raw.strip() else {}
except ValueError:
    sys.exit(2)
if not isinstance(need, dict) or not need or not all(isinstance(v, str) and v for v in need.values()):
    sys.exit(2)
owner = dict(arg.split("=", 1) for arg in sys.argv[3:] if "=" in arg)
present = [arg for arg in sys.argv[3:] if "=" not in arg]
items = data.get("SecurityGroups", []) + data.get("NetworkInterfaces", [])
items += [i for r in data.get("Reservations", []) for i in r.get("Instances", [])]
for item in items:
    ident = item.get("GroupId") or item.get("NetworkInterfaceId") or item.get("InstanceId")
    tags = {t.get("Key"): t.get("Value") for t in item.get("Tags") or item.get("TagSet") or []}
    unowned = [k for k, v in owner.items() if tags.get(k) != v] + [k for k in present if not tags.get(k)]
    missing = sorted(unowned + [k for k, v in need.items() if tags.get(k) != v])
    if item.get("VpcId") != sys.argv[2]:
        print("keep", ident, "it is outside the run VPC")
    elif item.get("Status", "available") != "available":
        print("keep", ident, "it is still attached")
    elif (item.get("State") or {}).get("Name") in ("shutting-down", "terminated"):
        print("keep", ident, "it is already terminating")
    elif missing:
        print("keep" if unowned else "stray", ident, "it does not carry", ",".join(missing))
    else:
        print("delete", ident)
' "$@"
}

# A detached network interface still holding the group stops it being deleted.
delete_detached_interfaces() {
    local group="${1}" interfaces verdicts verdict id why error
    if ! interfaces="$(aws ec2 describe-network-interfaces --region "${CLUSTER_REGION}" --output json \
        --filters "Name=vpc-id,Values=${CLUSTER_VPC}" "Name=group-id,Values=${group}" 2>/dev/null)" \
        || ! verdicts="$(select_run_owned "${CLUSTER_RUN_TAGS}" "${CLUSTER_VPC}" <<<"${interfaces}")"; then
        echo "  WARN: could not list the network interfaces holding ${group}"
        return 0
    fi
    while read -r verdict id why; do
        if [[ -z "${id}" ]]; then
            continue
        elif [[ "${verdict}" != "delete" ]]; then
            echo "  left network interface ${id} on ${group}: ${why}"
        elif error="$(aws ec2 delete-network-interface --region "${CLUSTER_REGION}" --network-interface-id "${id}" 2>&1 >/dev/null)"; then
            echo "  deleted network interface ${id}, which held ${group}"
        else
            echo "  WARN: could not delete network interface ${id}: $(aws_error_code "${error}")"
        fi
    done <<<"${verdicts}"
}

# Success when the cluster facts name an AWS test run step 9 can sweep, and says why not otherwise.
test_run_sweepable() {
    if [[ "${CLUSTER_FACTS_SOURCE}" != "the cluster secret" ]]; then
        echo "  the cluster secret names no cloud, so the run's facts come from DFE_CLOUD, DFE_REGION, DFE_KUBE_CLUSTER_NAME, DFE_VPC_ID and DFE_RUN_TAGS"
    fi
    if [[ -z "${CLUSTER_CLOUD}" ]]; then
        echo "  neither the cluster secret nor DFE_CLOUD names a cloud, so nothing marks a test run to sweep"
        return 1
    fi
    if [[ "${CLUSTER_CLOUD}" != "aws" ]]; then
        echo "  ${CLUSTER_FACTS_SOURCE} names ${CLUSTER_CLOUD}, not aws, so there is nothing to sweep"
        return 1
    fi
    if [[ -z "${CLUSTER_RUN_TAGS}" || -z "${CLUSTER_VPC}" || -z "${CLUSTER_NAME}" || -z "${CLUSTER_REGION}" ]]; then
        echo "  ${CLUSTER_FACTS_SOURCE} names no run tags, VPC, cluster or region, so nothing is marked as a test run's"
        return 1
    fi
    if ! command -v aws >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
        echo "  WARN: no aws CLI or python3 on PATH, so nothing was swept"
        left_behind 3 "this test run's nodes and load balancer security groups in ${CLUSTER_VPC}, which nothing looked for"
        return 1
    fi
}

# Only a test run's nodes are terminated: in its VPC, owned by its cluster, launched from a Karpenter pool and carrying every run tag.
terminate_karpenter_nodes() {
    local reservations verdicts verdict id why error nodes=()
    if ! reservations="$(aws ec2 describe-instances --region "${CLUSTER_REGION}" --output json \
        --filters "Name=vpc-id,Values=${CLUSTER_VPC}" "Name=tag:kubernetes.io/cluster/${CLUSTER_NAME},Values=owned" \
        "Name=tag-key,Values=karpenter.sh/nodepool" "Name=instance-state-name,Values=pending,running,stopping,stopped" 2>/dev/null)"; then
        echo "  WARN: could not list the instances in ${CLUSTER_VPC}"
        left_behind 3 "this run's Karpenter nodes in ${CLUSTER_VPC}, which could not be listed"
        return 0
    fi
    if ! verdicts="$(select_run_owned "${CLUSTER_RUN_TAGS}" "${CLUSTER_VPC}" "kubernetes.io/cluster/${CLUSTER_NAME}=owned" karpenter.sh/nodepool <<<"${reservations}")"; then
        echo "  WARN: the run tags in ${CLUSTER_FACTS_SOURCE} are not a JSON object of strings, so no instance was terminated"
        left_behind 3 "this run's Karpenter nodes in ${CLUSTER_VPC}, which its run tags could not pick out"
        return 0
    fi
    while read -r verdict id why; do
        if [[ -z "${id}" ]]; then
            continue
        elif [[ "${verdict}" != "delete" ]]; then
            echo "  left instance ${id}: ${why}"
            [[ "${verdict}" != "stray" ]] || left_behind 3 "node ${id}: ${why}"
        else
            nodes+=("${id}")
        fi
    done <<<"${verdicts}"
    if (( ${#nodes[@]} == 0 )); then
        echo "  no node a Karpenter pool launched for this run is left in ${CLUSTER_VPC}"
        return 0
    fi
    if ! error="$(aws ec2 terminate-instances --region "${CLUSTER_REGION}" --instance-ids "${nodes[@]}" 2>&1 >/dev/null)"; then
        echo "  WARN: could not terminate ${nodes[*]}: $(aws_error_code "${error}")"
        left_behind 3 "nodes ${nodes[*]}"
        return 0
    fi
    echo "  terminating nodes Karpenter left running: ${nodes[*]}"
    # The waiter gives up after its own 40 polls 15s apart, so this cannot stall the teardown.
    if error="$(aws ec2 wait instance-terminated --region "${CLUSTER_REGION}" --instance-ids "${nodes[@]}" 2>&1 >/dev/null)"; then
        echo "  terminated ${nodes[*]}"
    else
        echo "  WARN: ${nodes[*]} not yet terminated, continuing: $(aws_error_code "${error}")"
        left_behind 3 "nodes ${nodes[*]}, still terminating"
    fi
}

# A security group the load balancer controller did not get to delete stops tofu
# destroy deleting the VPC. Only a test run's are swept: in its VPC, carrying the
# controller's cluster tag and every run tag the controller was told to apply.
sweep_load_balancer_security_groups() {
    local groups verdicts verdict id why error swept=0
    if ! groups="$(aws ec2 describe-security-groups --region "${CLUSTER_REGION}" --output json \
        --filters "Name=vpc-id,Values=${CLUSTER_VPC}" "Name=tag:elbv2.k8s.aws/cluster,Values=${CLUSTER_NAME}" 2>/dev/null)"; then
        echo "  WARN: could not list the security groups in ${CLUSTER_VPC}"
        left_behind 3 "this run's load balancer security groups in ${CLUSTER_VPC}, which could not be listed"
        return 0
    fi
    if ! verdicts="$(select_run_owned "${CLUSTER_RUN_TAGS}" "${CLUSTER_VPC}" "elbv2.k8s.aws/cluster=${CLUSTER_NAME}" <<<"${groups}")"; then
        echo "  WARN: the run tags in ${CLUSTER_FACTS_SOURCE} are not a JSON object of strings, so no security group was swept"
        left_behind 3 "this run's load balancer security groups in ${CLUSTER_VPC}, which its run tags could not pick out"
        return 0
    fi
    while read -r verdict id why; do
        if [[ -z "${id}" ]]; then
            continue
        elif [[ "${verdict}" != "delete" ]]; then
            echo "  left security group ${id}: ${why}"
            [[ "${verdict}" != "stray" ]] || left_behind 3 "security group ${id}: ${why}"
            continue
        fi
        swept=$((swept + 1))
        delete_detached_interfaces "${id}"
        if error="$(aws ec2 delete-security-group --region "${CLUSTER_REGION}" --group-id "${id}" 2>&1 >/dev/null)"; then
            echo "  deleted security group ${id}"
        else
            echo "  WARN: could not delete security group ${id}: $(aws_error_code "${error}")"
            left_behind 3 "security group ${id}"
        fi
    done <<<"${verdicts}"
    (( swept > 0 )) || echo "  no security group of this run's load balancers is left in ${CLUSTER_VPC}"
}

echo "=== DFE Teardown ==="
echo "This will DELETE all DFE resources from the cluster."
echo ""

if [[ "${DRY_RUN}" != "true" ]] && [[ "${1:-}" != "--force" ]]; then
    read -rp "Are you sure? (type 'yes' to confirm): " confirm
    if [[ "${confirm}" != "yes" ]]; then
        echo "Aborted."
        exit 0
    fi
fi

if [[ "${DRY_RUN}" != "true" ]]; then
    read_cluster_facts
fi

echo "==> [1/9] Deleting ArgoCD Applications + ApplicationSets, and the DFE data CRs"
# Orphaned, so Argo stops generating Applications while each one stays, still
# carrying the finalizer that deletes what it deployed, until it is deleted below.
run kubectl -n argocd delete applicationset dfe-cluster-addons --ignore-not-found --cascade=orphan 2>/dev/null || true
# Before the rest, because deleting one of them starts a sync that puts it back.
if [[ "${DRY_RUN}" != "true" ]]; then
    release_applicationset_owners
else
    echo "[DRY-RUN] delete every Application that syncs ApplicationSets without its finalizer"
fi
run kubectl -n argocd delete applicationset --all --cascade=orphan 2>/dev/null || true
# KEDA clears its own finalizer.keda.sh, so its resources go while it still runs.
run kubectl delete scaledobject --all -A --timeout=30s 2>/dev/null || true
run kubectl delete scaledjob --all -A --timeout=30s 2>/dev/null || true
run kubectl delete triggerauthentication --all -A --timeout=30s 2>/dev/null || true
# The load balancer controller's Application goes last, once it has released
# every load balancer the others took. The data CRs, then Karpenter's pools,
# follow the load balancers, its controller their nodes, the operators step 3.
if [[ "${DRY_RUN}" != "true" ]]; then
    roles="$(application_roles)"
    delete_applications_in_role other "${roles}" || true
    release_load_balancers
    delete_data_resources
    release_drain_blockers
    if delete_applications_in_role pools "${roles}"; then
        await_pools_gone "$(names_in_role pools "${roles}")"
    fi
    # Fully qualified: on a Rancher-managed cluster the bare `app` resolves to
    # app.catalog.cattle.io and every Argo Application survives the teardown.
    delete_applications_but_operators "${roles}"
    await_applications_gone "$(names_in_role operator "${roles}")"
else
    echo "[DRY-RUN] delete every Application but the AWS Load Balancer Controller's, Karpenter's, karpenter-pools and the data operators', then every Gateway, LoadBalancer Service, Ingress and TargetGroupBinding in the namespaces this teardown removes, and wait up to ${LOAD_BALANCERS_WAIT}s for the controller's finalizers to clear"
    delete_data_resources
    echo "[DRY-RUN] delete every PodDisruptionBudget and take karpenter.sh/do-not-disrupt off every pod in the namespaces this teardown removes"
    echo "[DRY-RUN] delete karpenter-pools, and wait up to ${NODECLAIMS_WAIT}s for Karpenter to remove every NodeClaim and release the pools before its controller goes"
    echo "[DRY-RUN] kubectl -n argocd delete applications.argoproj.io --all --wait=false, the data operators' excepted"
    echo "[DRY-RUN] wait for the Applications to go, clearing finalizer.keda.sh from any KEDA resource still terminating once no KEDA operator pod is running"
fi

echo "==> [2/9] Waiting for ArgoCD to clean up managed resources..."
if [[ "${DRY_RUN}" != "true" ]]; then
    sleep 10
fi

echo "==> [3/9] Deleting the data operators"
# Step 1 deleted the CRs they finalize, so they go once the nodes have drained.
if [[ "${DRY_RUN}" != "true" ]]; then
    if delete_applications_in_role operator "${roles}"; then
        await_applications_gone
    fi
    sleep 5
    release_documentdb_volumes
else
    echo "[DRY-RUN] delete the data operators' Applications, and wait up to ${APPLICATIONS_WAIT}s for them to go"
    echo "[DRY-RUN] set every PersistentVolume labelled ${DOCUMENTDB_VOLUMES} to reclaim policy Delete, so each goes with its disk"
fi

echo "==> [4/9] Deleting DFE namespaces"
# DATA_NAMESPACES: data-plane + operator + bundled deploy-repo (Forgejo) namespaces.
# The operator namespaces (clickhouse-operator-system/redpanda-operator) and kafka
# exist only in some profiles; --ignore-not-found makes listing them harmless when a
# profile did not create them. Missing any there strands the namespace (+ its
# finalizers) after a teardown, which then blocks a clean redeploy.
# clickhouse-operator is the pre-rc.7 namespace, kept so a teardown of an older
# deploy cannot leave a second operator reconciling the same CRs.
# Deleting the external-dns namespace here does not itself clean up the DNS
# records it published on AWS: sync policy only removes a record once it has
# reconciled the Service/Ingress deletion from step 1, and this script gives
# it no guaranteed time to do that before its pod is gone. That is what
# terraform/modules/kubernetes-cluster/aws/dns.tf's destroy-time cleanup is
# for -- it empties the private zone itself, independent of whether
# external-dns ever got the chance.
for ns in "${DATA_NAMESPACES[@]}"; do
    delete_namespace "${ns}"
done
# KEDA registers the external-metrics APIService cluster-wide; deleting its
# namespace strands the registration, which leaves the metrics API unavailable and
# fails every later readiness/teardown pass that touches it.
run kubectl delete apiservice v1beta1.external.metrics.k8s.io --ignore-not-found 2>/dev/null || true
if [[ "${DRY_RUN}" == "true" ]]; then
    echo "[DRY-RUN] kubectl delete ns <the app namespace, dfe_namespace on the cluster secret>"
elif [[ -n "${APP_NAMESPACE}" ]]; then
    delete_namespace "${APP_NAMESPACE}"
else
    left_behind 3 "the app namespace, which neither the cluster secret nor DFE_NAMESPACE names"
fi
# Last, once no ScaledObject can still need its operator.
delete_namespace keda
if [[ "${DFE_DELETE_TUNNEL:-false}" != "true" ]]; then
    settle_tunnel_namespace
fi

echo "==> [5/9] Deleting the Strimzi CRDs"
# A leftover Strimzi CRD keeps every version it stored, and the next operator
# release's chart refuses one it no longer serves.
# Deleting a CRD deletes its resources cluster-wide, so all stay while any still
# holds one or cannot be read.
if [[ "${DRY_RUN}" != "true" ]]; then
    strimzi_crds=""
    strimzi_held=""
    strimzi_unread=""
    if ! crds="$(kubectl get crd -o name 2>/dev/null)"; then
        left_behind 3 "the Strimzi CRDs, which could not be listed"
        crds=""
    fi
    while read -r crd; do
        crd="${crd#*/}"
        strimzi_crds="${strimzi_crds} ${crd}"
        if ! held="$(kubectl get "${crd}" -A -o name 2>/dev/null </dev/null)"; then
            strimzi_unread="${strimzi_unread} ${crd}"
        elif [[ -n "${held}" ]]; then
            strimzi_held="${strimzi_held} ${crd}"
        fi
    done < <(grep '\.strimzi\.io$' <<<"${crds}" || true)
    if [[ -z "${strimzi_crds}" ]]; then
        echo "  no Strimzi CRD to delete"
    elif [[ -n "${strimzi_unread}" ]]; then
        left_behind 3 "the Strimzi CRDs, because what these hold could not be listed:${strimzi_unread}"
    elif [[ -n "${strimzi_held}" ]]; then
        # A namespace of ours that never went is reported on its own, so this is another tenant's.
        echo "  Strimzi CRDs left in place -- still holding a resource:${strimzi_held}"
    else
        # shellcheck disable=SC2086 # one word per CRD name
        if ! kubectl delete crd ${strimzi_crds} --ignore-not-found --timeout=120s 2>/dev/null; then
            echo "  WARN: could not delete the Strimzi CRDs:${strimzi_crds}"
            left_behind 3 "the Strimzi CRDs:${strimzi_crds}"
        fi
    fi
else
    echo "[DRY-RUN] kubectl delete crd <every *.strimzi.io CRD, once none holds a resource>"
fi

echo "==> [6/9] Uninstalling ArgoCD + Valkey"
if [[ "${DRY_RUN}" != "true" ]]; then
    release_stranded_applications
else
    echo "[DRY-RUN] clear the finalizers on any Application still present, which nothing clears once Argo is gone"
fi
run helm uninstall argocd -n argocd 2>/dev/null || true
run helm uninstall dfe-valkey -n argocd 2>/dev/null || true

# Read before step 1: the namespaces carry the answer, and step 7 removes them.
# Each is checked once, so a step that fails midway cannot flip a later one.
CERT_MANAGER_INSTALLED=false
ESO_INSTALLED=false
bootstrap_installed cert-manager && CERT_MANAGER_INSTALLED=true
bootstrap_installed external-secrets && ESO_INSTALLED=true

echo "==> [7/9] Uninstalling Layer 1 (cert-manager, ESO)"
# Only ESO clears an ExternalSecret's finalizer and only cert-manager an ACME
# challenge's, so a namespace goes while both still run, and a controller's own
# namespace once its release is uninstalled.
delete_namespace argocd
delete_namespace envoy-gateway-system
if [[ "${CERT_MANAGER_INSTALLED}" == "true" ]]; then
    run helm uninstall cert-manager -n cert-manager 2>/dev/null || true
    delete_namespace cert-manager
else
    echo "  cert-manager left running -- this cluster carried it before bootstrap, so other tenants may depend on it"
fi
if [[ "${ESO_INSTALLED}" == "true" ]]; then
    run helm uninstall external-secrets -n external-secrets 2>/dev/null || true
else
    echo "  external-secrets left running -- this cluster carried it before bootstrap, so other tenants may depend on it"
fi

echo "==> [8/9] Cleaning up namespaces"
if [[ "${ESO_INSTALLED}" == "true" ]]; then
    delete_namespace external-secrets
fi
# destroy.sh cannot tell a MetalLB bootstrap installed from one the cluster
# already carried, and removing an adopted LoadBalancer provider would strand
# every other tenant's Service on the cluster.
echo "  metallb-system and its address pool left in place -- an adopted LoadBalancer provider is never removed"

echo "==> [9/9] Removing what is left in a test run's VPC, and looking for what outlived this teardown"
if [[ "${DRY_RUN}" != "true" ]]; then
    if test_run_sweepable; then
        terminate_karpenter_nodes
        sweep_load_balancer_security_groups
    elif [[ -n "${OVERDUE_POOLS}" ]]; then
        left_behind 3 "what Karpenter held: ${OVERDUE_POOLS}"
    fi
    await_volumes_gone
    if [[ "${DFE_CLUSTER_DESTROYED:-false}" == "true" && "${DFE_DELETE_TUNNEL:-false}" != "true" ]]; then
        name_tunnel_disk
    fi
    name_namespaces_left
else
    echo "[DRY-RUN] terminate each instance in the run's VPC that a Karpenter pool launched for its cluster and that carries every run tag"
    echo "[DRY-RUN] delete each security group in the run's VPC carrying the load balancer controller's cluster tag and every run tag, with its detached network interfaces"
    echo "[DRY-RUN] wait up to ${VOLUMES_WAIT}s for the volumes the deleted namespaces claimed to go, and name any left with its disk, and any its storage class retains"
fi

echo ""
if [[ -n "${LEFT}" ]]; then
    echo "=== Teardown incomplete ==="
    echo "Left behind:"
    printf '%s' "${LEFT}"
else
    echo "=== Teardown complete ==="
fi
if [[ -n "${KEPT}" ]]; then
    echo "Kept by a storage class that retains its volumes, each with the command that deletes it:"
    printf '%s' "${KEPT}"
fi
echo ""
echo "To also destroy OpenTofu state:"
echo "  cd terraform/environments/local && tofu destroy"
echo "  (AWS: cd terraform/environments/aws && tofu destroy -- the private DNS"
echo "  zone empties itself of what external-dns published as its own last"
echo "  step, so it needs no manual record cleanup first; see docs/deployment/aws.md)"
echo ""
echo "To redeploy:"
echo "  cd terraform/environments/local && tofu apply"
echo "  python3 bootstrap/bridge.py --tf-dir terraform/environments/local"
exit "${LEFT_EXIT}"
