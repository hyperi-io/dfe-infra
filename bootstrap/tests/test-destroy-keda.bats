#!/usr/bin/env bats
# A KEDA resource that is terminating once no KEDA operator is left to clear
# finalizer.keda.sh holds its Argo Application, and so destroy.sh, forever.
# The same goes for an Application once Argo itself is gone, and for any
# namespace a finalizer holds, so every one of those waits is bounded.
# kubectl is a stub that logs every call and answers from files in STUB_DIR:
#   operator-running   a KEDA operator pod is Running
#   pods-unreadable    listing the operator pod fails
#   stuck              the line a terminating ScaledObject prints; the Argo
#                      Application stays until the patch lands
#   argocd-held        the argocd namespace outlives its delete timeout, and
#                      this file is the condition message it carries
#   argocd-goes        the held argocd namespace has gone by the end
#   app-held           the app namespace, dfe-test, outlives its delete
#   unreadable         substrings, one a line: a request holding one fails
#   stalled            a substring: a request holding it uses up its limit, then fails
#   tunnel             the culvert namespace exists, holding what this file lists
#   tunnel-unreadable  listing what the culvert namespace holds fails
#   claimed-volumes    "<volume>|<namespace>|<claim>|<disk>|<reclaim policy>|<size>|<driver>|<store>"
#                      lines the claimed-volume listing prints
#   claimed-polls      how many of those listings show them, or every one when absent
#   call-seconds       how long every kubectl call takes, in seconds of the clock
#   applications       "<name> <charts>" lines the Application listing prints
#   lb-services        "<namespace>|<name>|<finalizers>" LoadBalancer Services
#   held-polls         how many Service listings a deleted Service still shows
#   crds               the CRDs the cluster has, as `kubectl get crd -o name` prints them
#   kafkas             the Kafka resources in every namespace
#   services-unreadable  listing the Services fails
#   cluster-facts      the six annotation lines read off the cluster secret
#   nodeclaim-polls    how many NodeClaim listings still show two NodeClaims once
#                      karpenter-pools is deleted; before that they always show
#   nodeclaims-unreadable  listing the NodeClaims fails
#   pools-polls        how many listings of the karpenter-pools Application still show it
#   owner-patch-refused  patching an Application by its plain name fails
#   pdbs               "<namespace>|<name>" PodDisruptionBudgets
#   pods               "<namespace>|<name>|<karpenter.sh/do-not-disrupt>" pods
#   held-apps          Application names the listing prints until the operators' are deleted
#   documentdb-volumes  the PersistentVolumes a volume listing prints, one a line
#   volumes-unreadable  listing the PersistentVolumes fails
#   volume-patch-refused  the PersistentVolumes, one a line, whose patch fails
# aws is a stub too: it logs every call to aws.log, answers the three describes
# from security-groups.json, interfaces.json and instances.json, refuses every
# delete with an error naming an account when aws-refuses exists, and refuses a
# terminate the same way when terminate-refuses exists.
# The clock is a file: `date +%s` reads it, sleep and each kubectl call advance
# it, and trace.log stamps every kubectl call with it, so a test sees how long
# a wait ran without waiting.
# No cluster and no cloud account is involved.

setup() {
    REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../.." && pwd)"
    DESTROY="${REPO_ROOT}/bootstrap/destroy.sh"
    STUB_DIR="${BATS_TEST_TMPDIR}/stub"
    mkdir -p "${STUB_DIR}/bin"
    : > "${STUB_DIR}/kubectl.log"
    : > "${STUB_DIR}/trace.log"
    : > "${STUB_DIR}/aws.log"
    echo 1000000 > "${STUB_DIR}/clock"
    cat > "${STUB_DIR}/bin/kubectl" <<'STUB'
#!/usr/bin/env bash
limit=forever
if [[ "${!#}" == --request-timeout=* ]]; then
    limit="${!#}"
    limit="${limit#*=}"
    set -- "${@:1:$#-1}"
elif [[ "$*" == *--timeout=* ]]; then
    limit=waits
fi
printf '%s\n' "$*" >> "${STUB_DIR}/kubectl.log"
now="$(cat "${STUB_DIR}/clock")"
printf '%s %s %s\n' "${now}" "${limit}" "$*" >> "${STUB_DIR}/limits.log"
printf '%s %s\n' "${now}" "$*" >> "${STUB_DIR}/trace.log"
if [[ -f "${STUB_DIR}/call-seconds" ]]; then
    echo $((now + $(cat "${STUB_DIR}/call-seconds"))) > "${STUB_DIR}/clock"
fi
if [[ -f "${STUB_DIR}/stalled" && "$*" == *"$(cat "${STUB_DIR}/stalled")"* ]]; then
    echo $((now + ${limit%s})) > "${STUB_DIR}/clock"
    exit 1
fi
if [[ -f "${STUB_DIR}/unreadable" ]] && grep -qF -f "${STUB_DIR}/unreadable" <<<"$*"; then
    echo "Unable to connect to the server" >&2
    exit 1
fi
case "$*" in
    "-n keda get pods "*)
        if [[ -f "${STUB_DIR}/pods-unreadable" ]]; then
            echo "error: pods unreadable" >&2
            exit 1
        fi
        if [[ -f "${STUB_DIR}/operator-running" ]]; then
            echo "pod/keda-operator-7d9f6b5c4-x2x8q"
        fi
        ;;
    "get scaledobjects.keda.sh "*)
        if [[ -f "${STUB_DIR}/stuck" && ! -f "${STUB_DIR}/patched" ]]; then
            cat "${STUB_DIR}/stuck"
        fi
        ;;
    "get persistentvolumes -o jsonpath="*)
        [[ -f "${STUB_DIR}/volumes-unreadable" ]] && exit 1
        if [[ -f "${STUB_DIR}/claimed-polls" ]]; then
            left="$(cat "${STUB_DIR}/claimed-polls")"
            (( left > 0 )) || exit 0
            echo $((left - 1)) > "${STUB_DIR}/claimed-polls"
        fi
        [[ -f "${STUB_DIR}/claimed-volumes" ]] && cat "${STUB_DIR}/claimed-volumes"
        ;;
    "get persistentvolumes "*)
        [[ -f "${STUB_DIR}/volumes-unreadable" ]] && exit 1
        [[ -f "${STUB_DIR}/documentdb-volumes" ]] && cat "${STUB_DIR}/documentdb-volumes"
        ;;
    "patch persistentvolume/"*)
        grep -qxF -- "${2}" "${STUB_DIR}/volume-patch-refused" 2>/dev/null && exit 1
        ;;
    "patch "*)
        : > "${STUB_DIR}/patched"
        ;;
    "-n argocd patch applications.argoproj.io "*)
        [[ -f "${STUB_DIR}/owner-patch-refused" ]] && exit 1
        ;;
    "-n argocd get applications.argoproj.io -o jsonpath="*)
        [[ -f "${STUB_DIR}/applications" ]] && cat "${STUB_DIR}/applications"
        ;;
    "-n argocd get secret dfe-cluster "*)
        [[ -f "${STUB_DIR}/cluster-facts" ]] && cat "${STUB_DIR}/cluster-facts"
        ;;
    "-n argocd delete applications.argoproj.io "*karpenter-pools-dfe-aws-test*)
        : > "${STUB_DIR}/pools-deleted"
        ;;
    "-n argocd delete applications.argoproj.io "*strimzi-kafka-operator-dfe-aws-test*)
        : > "${STUB_DIR}/operators-deleted"
        ;;
    "get poddisruptionbudgets.policy -A "*)
        [[ -f "${STUB_DIR}/pdbs" ]] && cat "${STUB_DIR}/pdbs"
        ;;
    "get pods -A "*)
        [[ -f "${STUB_DIR}/pods" ]] && cat "${STUB_DIR}/pods"
        ;;
    "get nodeclaims.karpenter.sh "*)
        [[ -f "${STUB_DIR}/nodeclaims-unreadable" ]] && exit 1
        [[ -f "${STUB_DIR}/nodeclaim-polls" ]] || exit 0
        left="$(cat "${STUB_DIR}/nodeclaim-polls")"
        if [[ -f "${STUB_DIR}/pools-deleted" ]]; then
            (( left > 0 )) || exit 0
            echo $((left - 1)) > "${STUB_DIR}/nodeclaim-polls"
        fi
        printf '%s\n' nodeclaim.karpenter.sh/general-x7k2p nodeclaim.karpenter.sh/general-q9m4d
        ;;
    "get ec2nodeclasses.karpenter.k8s.aws -o json")
        cat "${STUB_DIR}/nodeclasses.json" 2>/dev/null || echo '{"items": []}'
        ;;
    "-n kube-system logs -l app.kubernetes.io/name=karpenter "*)
        cat "${STUB_DIR}/karpenter.log" 2>/dev/null || true
        ;;
    "get services -A "*)
        [[ -f "${STUB_DIR}/services-unreadable" ]] && exit 1
        while IFS='|' read -r ns name finalizers; do
            gone="${STUB_DIR}/deleted-${ns}-${name}"
            if [[ ! -f "${gone}" ]]; then
                printf 'services|%s|%s||%s\n' "${ns}" "${name}" "${finalizers}"
            elif (( $(cat "${gone}") > 0 )); then
                echo $(($(cat "${gone}") - 1)) > "${gone}"
                printf 'services|%s|%s|2026-10-11T09:17:22Z|%s\n' "${ns}" "${name}" "${finalizers}"
            fi
        done < <(cat "${STUB_DIR}/lb-services" 2>/dev/null)
        ;;
    "-n "*" delete services "*)
        cat "${STUB_DIR}/held-polls" > "${STUB_DIR}/deleted-${2}-${5}" 2>/dev/null || echo 0 > "${STUB_DIR}/deleted-${2}-${5}"
        ;;
    "-n argocd get applications.argoproj.io karpenter-pools-dfe-aws-test "*)
        left="$(cat "${STUB_DIR}/pools-polls" 2>/dev/null || echo 0)"
        (( left > 0 )) || exit 0
        echo $((left - 1)) > "${STUB_DIR}/pools-polls"
        echo application.argoproj.io/karpenter-pools-dfe-aws-test
        ;;
    "-n argocd get applications.argoproj.io "*)
        if [[ -f "${STUB_DIR}/stuck" && ! -f "${STUB_DIR}/patched" ]]; then
            echo "application.argoproj.io/dfe-receiver"
        fi
        if [[ -f "${STUB_DIR}/held-apps" && ! -f "${STUB_DIR}/operators-deleted" ]]; then
            cat "${STUB_DIR}/held-apps"
        fi
        ;;
    "delete ns argocd "*)
        [[ -f "${STUB_DIR}/argocd-held" ]] && exit 1
        ;;
    "get ns argocd "*--ignore-not-found*)
        [[ -f "${STUB_DIR}/argocd-held" && ! -f "${STUB_DIR}/argocd-goes" ]] && echo namespace/argocd
        ;;
    "get ns argocd "*)
        [[ -f "${STUB_DIR}/argocd-held" ]] && cat "${STUB_DIR}/argocd-held"
        ;;
    "get crd -o name"*)
        [[ -f "${STUB_DIR}/crds" ]] && cat "${STUB_DIR}/crds"
        ;;
    "get kafkas.kafka.strimzi.io -A "*)
        [[ -f "${STUB_DIR}/kafkas" ]] && cat "${STUB_DIR}/kafkas"
        ;;
    "get ns culvert "*)
        [[ -f "${STUB_DIR}/tunnel" ]] && echo namespace/culvert
        ;;
    "-n culvert get persistentvolumeclaims,secrets"*)
        [[ -f "${STUB_DIR}/tunnel-unreadable" ]] && exit 1
        cat "${STUB_DIR}/tunnel"
        ;;
    "delete ns dfe-test "*)
        [[ -f "${STUB_DIR}/app-held" ]] && exit 1
        ;;
    "get ns dfe-test "*)
        [[ -f "${STUB_DIR}/app-held" ]] && echo namespace/dfe-test
        ;;
    "get ns cert-manager "*|"get ns external-secrets "*)
        # Installed by bootstrap, unless the test says the cluster carried it.
        [[ -f "${STUB_DIR}/adopted" ]] || echo true
        ;;
esac
exit 0
STUB
    cat > "${STUB_DIR}/bin/aws" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${STUB_DIR}/aws.log"
case "${1} ${2}" in
    "ec2 describe-security-groups")
        cat "${STUB_DIR}/security-groups.json" 2>/dev/null || echo '{"SecurityGroups": []}'
        ;;
    "ec2 describe-network-interfaces")
        cat "${STUB_DIR}/interfaces.json" 2>/dev/null || echo '{"NetworkInterfaces": []}'
        ;;
    "ec2 describe-instances")
        cat "${STUB_DIR}/instances.json" 2>/dev/null || echo '{"Reservations": []}'
        ;;
    "ec2 terminate-instances")
        if [[ -f "${STUB_DIR}/terminate-refuses" ]]; then
            echo "An error occurred (UnauthorizedOperation) when calling the TerminateInstances operation: arn:aws:iam::000000000000:role/runner" >&2
            exit 254
        fi
        ;;
    "ec2 delete-"*)
        if [[ -f "${STUB_DIR}/aws-refuses" ]]; then
            echo "An error occurred (DependencyViolation) when calling the operation: arn:aws:iam::000000000000:role/runner" >&2
            exit 254
        fi
        ;;
esac
exit 0
STUB
    # The Helm uninstalls are not under test.
    printf '#!/bin/sh\nexit 0\n' > "${STUB_DIR}/bin/helm"
    # A pause costs the clock what it asks for and no real time.
    cat > "${STUB_DIR}/bin/sleep" <<'STUB'
#!/usr/bin/env bash
echo $(($(cat "${STUB_DIR}/clock") + ${1%%.*})) > "${STUB_DIR}/clock"
STUB
    cat > "${STUB_DIR}/bin/date" <<'STUB'
#!/usr/bin/env bash
if [[ "${1:-}" == "+%s" ]]; then
    cat "${STUB_DIR}/clock"
else
    exec /bin/date "$@"
fi
STUB
    chmod +x "${STUB_DIR}/bin/"*
    export STUB_DIR
    export PATH="${STUB_DIR}/bin:${PATH}"
    unset DFE_DRY_RUN DFE_CLOUD DFE_REGION DFE_KUBE_CLUSTER_NAME DFE_VPC_ID DFE_RUN_TAGS DFE_DELETE_TUNNEL DFE_CLUSTER_DESTROYED
    export DFE_NAMESPACE=dfe-test
}

stick() {
    printf '%s\n' "ScaledObject dfe-a dfe-receiver-scaler ${1}" > "${STUB_DIR}/stuck"
}

# Line number of the first line of ${2} containing the fixed string ${1}.
line_of() {
    grep -nF -- "${1}" <<<"${2}" | head -n 1 | cut -d: -f1
}

# Line number of the last line of ${2} containing the fixed string ${1}.
last_line_of() {
    grep -nF -- "${1}" <<<"${2}" | tail -n 1 | cut -d: -f1
}

RUN_TAGS='{"dfe-e2e":"r20261011t084205z-8e3968","expires-at":"2026-10-11T11:57:05Z"}'
# What the load balancer controller tags a run's security groups with.
RUN_SG_TAGS='[{"Key":"elbv2.k8s.aws/cluster","Value":"dfe-cycle"},{"Key":"dfe-e2e","Value":"r20261011t084205z-8e3968"},{"Key":"expires-at","Value":"2026-10-11T11:57:05Z"}]'
RUN_ENI_TAGS='[{"Key":"dfe-e2e","Value":"r20261011t084205z-8e3968"},{"Key":"expires-at","Value":"2026-10-11T11:57:05Z"}]'

# The edge gateway's Service behind the controller, still held for ${1} listings
# after it is deleted.
gateway_behind_the_controller() {
    printf '%s\n' \
        'aws-load-balancer-controller-dfe-aws-test aws-load-balancer-controller' \
        'envoy-gateway-config-dfe-aws-test' \
        'envoy-gateway gateway-helm' > "${STUB_DIR}/applications"
    echo 'envoy-gateway-system|envoy-gw|["service.k8s.aws/resources"]' > "${STUB_DIR}/lb-services"
    echo "${1}" > "${STUB_DIR}/held-polls"
}

# The cluster secret of an AWS test run, with ${1} as its run tags when given.
a_test_run() {
    printf '%s\n' aws us-west-2 dfe-cycle vpc-0run "${1-${RUN_TAGS}}" dfe-test > "${STUB_DIR}/cluster-facts"
}

# The run's own group, one carrying no run tag, one from another run, and one
# with every tag in another VPC.
security_groups() {
    printf '{"SecurityGroups": [%s, %s, %s, %s]}\n' \
        "{\"GroupId\": \"sg-run\", \"VpcId\": \"vpc-0run\", \"Tags\": ${RUN_SG_TAGS}}" \
        '{"GroupId": "sg-untagged", "VpcId": "vpc-0run", "Tags": [{"Key": "elbv2.k8s.aws/cluster", "Value": "dfe-cycle"}]}' \
        '{"GroupId": "sg-other-run", "VpcId": "vpc-0run", "Tags": [{"Key": "elbv2.k8s.aws/cluster", "Value": "dfe-cycle"}, {"Key": "dfe-e2e", "Value": "r20261012t000000z-000000"}, {"Key": "expires-at", "Value": "2026-10-11T11:57:05Z"}]}' \
        "{\"GroupId\": \"sg-elsewhere\", \"VpcId\": \"vpc-other\", \"Tags\": ${RUN_SG_TAGS}}" \
        > "${STUB_DIR}/security-groups.json"
}

# A detached interface of the run's and an attached one, both holding the group.
interfaces() {
    printf '{"NetworkInterfaces": [%s, %s]}\n' \
        "{\"NetworkInterfaceId\": \"eni-detached\", \"VpcId\": \"vpc-0run\", \"Status\": \"available\", \"TagSet\": ${RUN_ENI_TAGS}}" \
        "{\"NetworkInterfaceId\": \"eni-attached\", \"VpcId\": \"vpc-0run\", \"Status\": \"in-use\", \"TagSet\": ${RUN_ENI_TAGS}}" \
        > "${STUB_DIR}/interfaces.json"
}

aws_log() {
    cat "${STUB_DIR}/aws.log"
}

log() {
    cat "${STUB_DIR}/kubectl.log"
}

@test "a ScaledObject stuck on finalizer.keda.sh with no KEDA operator running is patched" {
    stick '["finalizer.keda.sh"]'
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" == *'patch ScaledObject.keda.sh dfe-receiver-scaler -n dfe-a --type merge -p {"metadata":{"finalizers":null}}'* ]]
    [[ "${output}" == *"cleared finalizer.keda.sh from ScaledObject dfe-a/dfe-receiver-scaler"* ]]
    [[ "${output}" != *"WARN"* ]]
}

@test "nothing is patched while a KEDA operator pod is running" {
    touch "${STUB_DIR}/operator-running"
    stick '["finalizer.keda.sh"]'
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "$(log)" != *"patch ScaledObject.keda.sh"* ]]
    [[ "${output}" == *"WARN: ArgoCD Applications still present"* ]]
}

@test "nothing is patched when the operator pod cannot be listed" {
    touch "${STUB_DIR}/pods-unreadable"
    stick '["finalizer.keda.sh"]'
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "$(log)" != *"patch ScaledObject.keda.sh"* ]]
    [[ "${output}" == *"WARN: ArgoCD Applications still present"* ]]
}

@test "a terminating resource without finalizer.keda.sh is left alone" {
    stick '["example.com/other"]'
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "$(log)" != *"patch ScaledObject.keda.sh"* ]]
    [[ "${output}" == *"WARN: ArgoCD Applications still present"* ]]
}

@test "an Application left when Argo is uninstalled has its finalizers cleared first" {
    touch "${STUB_DIR}/operator-running"
    stick '["finalizer.keda.sh"]'
    # shellcheck disable=SC2016 # the stub expands $* when it runs, not here
    printf '#!/usr/bin/env bash\nprintf "helm %%s\\n" "$*" >> "${STUB_DIR}/kubectl.log"\n' > "${STUB_DIR}/bin/helm"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    local log_text patched uninstalled
    log_text="$(log)"
    patched="$(line_of '-n argocd patch application.argoproj.io/dfe-receiver --type merge -p {"metadata":{"finalizers":null}}' "${log_text}")"
    uninstalled="$(line_of 'helm uninstall argocd -n argocd' "${log_text}")"
    [ -n "${patched}" ]
    [ -n "${uninstalled}" ]
    [ "${patched}" -lt "${uninstalled}" ]
    [[ "${output}" == *"cleared the finalizers on application.argoproj.io/dfe-receiver"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - what application.argoproj.io/dfe-receiver deployed, which Argo never finished deleting"* ]]
}

@test "no namespace delete can wait forever" {
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local deletes
    deletes="$(grep -E '^delete ns ' "${STUB_DIR}/kubectl.log")"
    [ -n "${deletes}" ]
    [[ "$(grep -cv -- '--timeout=120s' <<<"${deletes}")" -eq 0 ]]
}

@test "a namespace still terminating at its timeout is named and the teardown finishes" {
    echo "Some content in the namespace has finalizers remaining: resources-finalizer.argocd.argoproj.io in 1 resource instances" \
        > "${STUB_DIR}/argocd-held"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"WARN: namespace argocd still terminating after 120s, continuing: Some content in the namespace has finalizers remaining: resources-finalizer.argocd.argoproj.io"* ]]
    [[ "$(log)" == *"delete ns cert-manager --ignore-not-found --timeout=120s"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - namespace argocd"* ]]
}

@test "a namespace that goes after its timeout leaves the teardown complete" {
    echo "terminating" > "${STUB_DIR}/argocd-held"
    touch "${STUB_DIR}/argocd-goes"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "${output}" == *"WARN: namespace argocd still terminating after 120s"* ]]
    [[ "${output}" == *"=== Teardown complete ==="* ]]
}

@test "an app namespace that never goes fails the teardown" {
    touch "${STUB_DIR}/app-held"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - namespace dfe-test"* ]]
}

@test "the app namespace is the one the deployment chose, and another dfe-* one is never touched" {
    printf '%s\n' 'acme|dfe-receiver' 'dfe-other|theirs' > "${STUB_DIR}/pdbs"
    printf '%s\n' local "" dfe-local "" "" acme > "${STUB_DIR}/cluster-facts"
    run env DFE_NAMESPACE=dfe-other bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" == *"delete ns acme --ignore-not-found --timeout=120s"* ]]
    [[ "$(log)" == *"-n acme delete poddisruptionbudgets.policy dfe-receiver"* ]]
    [[ "$(log)" != *"dfe-other"* ]]
}

@test "with no cluster secret the environment names the app namespace, and with neither it is left behind" {
    run env DFE_NAMESPACE=acme bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" == *"delete ns acme --ignore-not-found --timeout=120s"* ]]
    run env -u DFE_NAMESPACE bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - the app namespace, which neither the cluster secret nor DFE_NAMESPACE names"* ]]
}

# One teardown a row: a request that fails, then the exit code and a line of what is left.
@test "a listing that fails is left behind, never read as empty" {
    local failed="" request status_want line
    while IFS='~' read -r request status_want line; do
        echo "${request}" > "${STUB_DIR}/unreadable"
        run bash "${DESTROY}" --force
        if [[ "${status}" -ne "${status_want}" || "${output}" != *"=== Teardown incomplete ==="*"  - ${line}"* ]]; then
            failed="${failed}${request}: exit ${status}"$'\n'"${output}"$'\n'
        fi
    done <<'ROWS'
get ns culvert~3~namespace culvert, which could not be read
get crd~3~the Strimzi CRDs, which could not be listed
get applications.argoproj.io~3~the Applications, which could not be listed
get persistentvolumes -o~4~the volumes the deleted namespaces claimed, which could not be listed
ROWS
    [[ -z "${failed}" ]] || { echo "${failed}"; false; }
}

@test "Strimzi CRDs that hold another tenant's resource stay, and ones that cannot be read exit 3" {
    echo customresourcedefinition.apiextensions.k8s.io/kafkas.kafka.strimzi.io > "${STUB_DIR}/crds"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" == *"delete crd kafkas.kafka.strimzi.io"* ]]
    : > "${STUB_DIR}/kubectl.log"
    echo kafka/theirs > "${STUB_DIR}/kafkas"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "${output}" == *"Strimzi CRDs left in place -- still holding a resource: kafkas.kafka.strimzi.io"* ]]
    echo 'get kafkas.kafka.strimzi.io -A' > "${STUB_DIR}/unreadable"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - the Strimzi CRDs, because what these hold could not be listed: kafkas.kafka.strimzi.io"* ]]
    [[ "$(log)" != *"delete crd"* ]]
}

@test "every request to the cluster has a limit, and a stalled listing ends with its wait" {
    echo 'get persistentvolumes -o jsonpath=' > "${STUB_DIR}/stalled"
    run bash "${DESTROY}" --force
    [ "$status" -eq 4 ]
    [[ "${output}" == *"  - the volumes the deleted namespaces claimed, which could not be listed"* ]]
    [[ "$(grep -c ' forever ' "${STUB_DIR}/limits.log")" -eq 0 ]]
    local waited
    [[ "${output}" =~ claimed\ are\ still\ there\ after\ ([0-9]+)s ]]
    waited="${BASH_REMATCH[1]}"
    [ "${waited}" -le 190 ]
}

@test "a test run nothing can sweep for want of the aws CLI is not a complete teardown" {
    a_test_run
    rm "${STUB_DIR}/bin/aws"
    mkdir "${STUB_DIR}/tools"
    local tool
    for tool in bash cat cut dirname env grep head python3 sort tail; do
        ln -s "$(command -v "${tool}")" "${STUB_DIR}/tools/${tool}"
    done
    run env PATH="${STUB_DIR}/bin:${STUB_DIR}/tools" bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"WARN: no aws CLI or python3 on PATH, so nothing was swept"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"nodes and load balancer security groups in vpc-0run"* ]]
}

# The culvert namespace once its Application has gone, holding the PKI claim Argo keeps.
a_kept_tunnel() {
    echo persistentvolumeclaim/dfe-culvert-pki > "${STUB_DIR}/tunnel"
    echo 'pvc-4e5f|culvert|dfe-culvert-pki|vol-0tunnel|Delete|1Gi|ebs.csi.aws.com|' > "${STUB_DIR}/claimed-volumes"
}

@test "the fleet tunnel stays on a cluster that stays, without its pull secret, and the teardown says so" {
    a_kept_tunnel
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" == *"-n culvert delete secret ghcr-pull-secret --ignore-not-found"* ]]
    [[ "$(log)" != *"delete ns culvert"* ]]
    [[ "${output}" == *"culvert left in place with persistentvolumeclaim/dfe-culvert-pki -- DFE_DELETE_TUNNEL=true (dfe-ops teardown --with-tunnel) deletes it, with any CA and client allocations"*"its disk outlives a destroyed cluster otherwise"* ]]
    [[ "${output}" == *"=== Teardown complete ==="* ]]
}

@test "a kept tunnel whose cluster goes next names its disk and exits 4" {
    a_kept_tunnel
    run env DFE_CLUSTER_DESTROYED=true bash "${DESTROY}" --force
    [ "$status" -eq 4 ]
    [[ "$(log)" != *"delete ns culvert"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - the fleet tunnel's volume pvc-4e5f and its disk vol-0tunnel, claimed by culvert/dfe-culvert-pki"* ]]
}

@test "a tunnel deleted before its cluster goes leaves nothing once its disk has gone" {
    a_kept_tunnel
    echo 2 > "${STUB_DIR}/claimed-polls"
    run env DFE_CLUSTER_DESTROYED=true DFE_DELETE_TUNNEL=true bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" == *"delete ns culvert"* ]]
    [[ "${output}" == *"=== Teardown complete ==="* ]]
}

@test "a culvert namespace holding only the pull secret and the in-cluster certificate goes with them" {
    touch "${STUB_DIR}/tunnel"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text secret ns certificate tls
    log_text="$(log)"
    secret="$(line_of '-n culvert delete secret ghcr-pull-secret' "${log_text}")"
    certificate="$(line_of '-n culvert delete certificates.cert-manager.io dfe-culvert-tls' "${log_text}")"
    tls="$(line_of '-n culvert delete secret dfe-culvert-tls' "${log_text}")"
    ns="$(line_of 'delete ns culvert --ignore-not-found --timeout=120s' "${log_text}")"
    [ -n "${secret}" ]
    [ -n "${ns}" ]
    [ "${secret}" -lt "${ns}" ]
    [ -n "${certificate}" ]
    [ "${certificate}" -lt "${tls}" ]
    [ "${tls}" -lt "${ns}" ]
    [[ "${output}" != *"culvert left in place"* ]]
}

@test "a culvert namespace holding its PKI in a Secret, or that cannot be read, stays" {
    echo secret/dfe-culvert-pki > "${STUB_DIR}/tunnel"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "${output}" == *"culvert left in place with secret/dfe-culvert-pki"* ]]
    touch "${STUB_DIR}/tunnel-unreadable"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"culvert left in place with contents that could not be listed"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - namespace culvert, whose contents could not be listed"* ]]
    [[ "$(log)" != *"delete ns culvert"* ]]
}

# One teardown a row: the volumes claimed, how many listings show them, whether the cluster goes
# next, then the exit code, how many times they are listed and a line the report ends with.
@test "a volume that should go is waited for and exits 4, and one its class retains does neither" {
    local delete='kubectl patch persistentvolume/pvc-0a1b --type merge -p '"'"'{"spec":{"persistentVolumeReclaimPolicy":"Delete"}}'"'"
    local ebs='100Gi|ebs.csi.aws.com|' failed="" what volumes polls destroyed status_want listed_want line
    while IFS='~' read -r what volumes polls destroyed status_want listed_want line; do
        : > "${STUB_DIR}/kubectl.log"
        echo 1000000 > "${STUB_DIR}/clock"
        printf '%b\n' "${volumes}" > "${STUB_DIR}/claimed-volumes"
        rm -f "${STUB_DIR}/claimed-polls"
        [[ "${polls}" == "always" ]] || echo "${polls}" > "${STUB_DIR}/claimed-polls"
        run env DFE_CLUSTER_DESTROYED="${destroyed}" DFE_CLOUD=aws DFE_REGION=us-west-2 bash "${DESTROY}" --force
        if [[ "${status}" -ne "${status_want}" || "${output}" != *"${line}"* ]] \
            || [[ "$(grep -c '^get persistentvolumes -o jsonpath=' "${STUB_DIR}/kubectl.log")" -ne "${listed_want}" ]]; then
            failed="${failed}${what}: exit ${status}"$'\n'"${output}"$'\n'
        fi
    done <<ROWS
goes while waited for~pvc-0a1b|clickhouse|data-0|vol-0a1b|Delete|${ebs}~3~false~0~4~=== Teardown complete ===
another tenant's~pvc-9z|tenant|data-0|vol-9z|Delete|${ebs}~always~false~0~1~=== Teardown complete ===
never goes~pvc-0a1b|clickhouse|data-0|vol-0a1b|Delete|${ebs}~always~false~4~37~  - volume pvc-0a1b and its disk vol-0a1b, claimed by clickhouse/data-0
never goes, no disk named~pvc-2c3d|keda|spool-0||Delete|1Gi||~always~false~4~37~  - volume pvc-2c3d, claimed by keda/spool-0
retained by its class~pvc-0a1b|clickhouse|data-0|vol-0a1b|Retain|${ebs}~always~false~0~1~  - volume pvc-0a1b and its disk vol-0a1b, 100Gi, claimed by clickhouse/data-0: ${delete}
retained, on an EBS disk whose cluster goes next~pvc-0a1b|clickhouse|data-0|vol-0a1b|Retain|${ebs}~always~true~0~2~  - volume pvc-0a1b and its disk vol-0a1b, 100Gi, claimed by clickhouse/data-0: aws ec2 delete-volume --region us-west-2 --volume-id vol-0a1b
one retained beside one that never goes~pvc-0a1b|clickhouse|data-0|vol-0a1b|Retain|${ebs}\\npvc-2c3d|otel|spool-0|vol-2c3d|Delete|${ebs}~always~false~4~37~  - volume pvc-2c3d and its disk vol-2c3d, claimed by otel/spool-0
HyperDX's store still on Retain~pvc-0a1b|cnpg|dfe-documentdb-1|vol-0a1b|Retain|${ebs}dfe-documentdb~always~false~4~37~  - volume pvc-0a1b and its disk vol-0a1b, claimed by cnpg/dfe-documentdb-1
a retained tunnel whose cluster goes next~pvc-4e5f|culvert|dfe-culvert-pki|vol-0tunnel|Retain|${ebs}~always~true~0~2~  - volume pvc-4e5f and its disk vol-0tunnel, 100Gi, claimed by culvert/dfe-culvert-pki: aws ec2 delete-volume
ROWS
    [[ -z "${failed}" ]] || { echo "${failed}"; false; }
}

@test "a volume left behind and its stuck namespace are both named" {
    touch "${STUB_DIR}/app-held"
    echo 'pvc-2c3d|dfe-test|spool-0||Delete|1Gi||' > "${STUB_DIR}/claimed-volumes"
    run bash "${DESTROY}" --force
    [ "$status" -eq 4 ]
    [[ "${output}" == *"WARN: volumes the deleted namespaces claimed are still there after 180s"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - volume pvc-2c3d, claimed by dfe-test/spool-0"*"  - namespace dfe-test"* ]]
}

@test "DFE_DELETE_TUNNEL=true deletes the fleet tunnel's namespace, its load balancer and its PodDisruptionBudget" {
    echo persistentvolumeclaim/dfe-culvert-pki > "${STUB_DIR}/tunnel"
    echo 'culvert|dfe-culvert-public-udp|[]' > "${STUB_DIR}/lb-services"
    echo 'culvert|dfe-culvert' > "${STUB_DIR}/pdbs"
    run env DFE_DELETE_TUNNEL=true bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" == *"-n culvert delete services dfe-culvert-public-udp"* ]]
    [[ "$(log)" == *"-n culvert delete poddisruptionbudgets.policy dfe-culvert"* ]]
    [[ "$(log)" == *"delete ns culvert --ignore-not-found --timeout=120s"* ]]
    [[ "${output}" != *"culvert left in place"* ]]
}

@test "a healthy teardown patches nothing and reports no warning" {
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" != *"patch "* ]]
    [[ "${output}" != *"WARN"* ]]
}

@test "the ApplicationSets go first, then KEDA's resources, then the Applications" {
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text appset scaledobject scaledjob triggerauth applications
    log_text="$(log)"
    appset="$(line_of '-n argocd delete applicationset --all' "${log_text}")"
    scaledobject="$(line_of 'delete scaledobject --all -A' "${log_text}")"
    scaledjob="$(line_of 'delete scaledjob --all -A' "${log_text}")"
    triggerauth="$(line_of 'delete triggerauthentication --all -A' "${log_text}")"
    applications="$(line_of '-n argocd delete applications.argoproj.io --all' "${log_text}")"
    [ -n "${appset}" ]
    [ "${appset}" -lt "${scaledobject}" ]
    [ "${scaledobject}" -lt "${scaledjob}" ]
    [ "${scaledjob}" -lt "${triggerauth}" ]
    [ "${triggerauth}" -lt "${applications}" ]
}

@test "no delete in step 1 can wait forever" {
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" == *"delete scaledobject --all -A --timeout=30s"* ]]
    [[ "$(log)" == *"delete scaledjob --all -A --timeout=30s"* ]]
    [[ "$(log)" == *"delete triggerauthentication --all -A --timeout=30s"* ]]
    [[ "$(log)" == *"-n argocd delete applications.argoproj.io --all --wait=false"* ]]
}

@test "the dry run prints the same order and touches no cluster" {
    run env DFE_DRY_RUN=true bash "${DESTROY}"
    [ "$status" -eq 0 ]
    local appset scaledobject applications backstop
    appset="$(line_of 'kubectl -n argocd delete applicationset --all' "${output}")"
    scaledobject="$(line_of 'kubectl delete scaledobject --all -A' "${output}")"
    applications="$(line_of 'kubectl -n argocd delete applications.argoproj.io --all' "${output}")"
    backstop="$(line_of 'clearing finalizer.keda.sh' "${output}")"
    [ -n "${appset}" ]
    [ "${appset}" -lt "${scaledobject}" ]
    [ "${scaledobject}" -lt "${applications}" ]
    [ "${applications}" -lt "${backstop}" ]
    [ ! -s "${STUB_DIR}/kubectl.log" ]
}

# Seconds of the clock the Application wait ran: from its first kubectl call to
# step 3's volume listing, less the 10s and 5s settle pauses of steps 2 and 3.
applications_wait_seconds() {
    local first_poll step3
    first_poll="$(awk '$3 == "keda" { print $1; exit }' "${STUB_DIR}/trace.log")"
    step3="$(awk '$2 == "get" && $3 == "persistentvolumes" { print $1; exit }' "${STUB_DIR}/trace.log")"
    [ -n "${first_poll}" ]
    [ -n "${step3}" ]
    echo $((step3 - 15 - first_poll))
}

@test "the Application wait ends at its 300s budget when every kubectl call takes time" {
    echo 2 > "${STUB_DIR}/call-seconds"
    stick '["example.com/other"]'
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    local waited
    waited="$(applications_wait_seconds)"
    # A poll is five calls of 2s, and the one under way at the deadline finishes.
    [ "${waited}" -ge 300 ]
    [ "${waited}" -le 310 ]
    [[ "${output}" =~ WARN:\ ArgoCD\ Applications\ still\ present\ after\ ([0-9]+)s ]]
    [ "${BASH_REMATCH[1]}" -eq "${waited}" ]
}

@test "quick polls still get the whole 300s budget" {
    stick '["example.com/other"]'
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    local waited
    waited="$(applications_wait_seconds)"
    [ "${waited}" -ge 300 ]
    [ "${waited}" -le 305 ]
}

@test "Applications that are gone end the wait at the first poll, however slow the calls" {
    echo 40 > "${STUB_DIR}/call-seconds"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    # One operator check per poll.
    [ "$(grep -c -- '^-n keda get pods' "${STUB_DIR}/kubectl.log")" -eq 1 ]
    [[ "${output}" != *"WARN"* ]]
}

@test "the load balancer controller outlives every load balancer it reconciles" {
    gateway_behind_the_controller 2
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text orphaned others released polled controller
    log_text="$(log)"
    orphaned="$(line_of '-n argocd delete applicationset --all --cascade=orphan' "${log_text}")"
    others="$(line_of '-n argocd delete applications.argoproj.io envoy-gateway-config-dfe-aws-test envoy-gateway --wait=false' "${log_text}")"
    released="$(line_of '-n envoy-gateway-system delete services envoy-gw' "${log_text}")"
    polled="$(last_line_of 'get services -A' "${log_text}")"
    controller="$(line_of '-n argocd delete applications.argoproj.io --all' "${log_text}")"
    [ -n "${orphaned}" ]
    [ -n "${others}" ]
    [ -n "${released}" ]
    [ -n "${controller}" ]
    [ "${orphaned}" -lt "${others}" ]
    [ "${others}" -lt "${released}" ]
    [ "${released}" -lt "${polled}" ]
    [ "${polled}" -lt "${controller}" ]
    # The first listing deletes it, two more still show the finalizer, the fourth finds it gone.
    [ "$(grep -c -- '^get services -A' <<<"${log_text}")" -eq 4 ]
    [ "$(grep -c -- 'delete applications.argoproj.io .*aws-load-balancer-controller' <<<"${log_text}")" -eq 0 ]
    [[ "${output}" != *"WARN"* ]]
}

@test "a load balancer the controller never releases is named, and the teardown goes on at 300s" {
    gateway_behind_the_controller 1000
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" =~ WARN:\ the\ load\ balancer\ controller\ still\ holds\ services/envoy-gateway-system/envoy-gw\ after\ ([0-9]+)s ]]
    [ "${BASH_REMATCH[1]}" -ge 300 ]
    [ "${BASH_REMATCH[1]}" -le 305 ]
    [[ "$(log)" == *"-n argocd delete applications.argoproj.io --all --wait=false"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - what the load balancer controller holds: services/envoy-gateway-system/envoy-gw"* ]]
}

@test "a load balancer in a namespace the teardown keeps is never touched" {
    echo 'other-tenant|their-lb|["service.k8s.aws/resources"]' > "${STUB_DIR}/lb-services"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" != *"-n other-tenant delete"* ]]
    [[ "${output}" != *"WARN"* ]]
}

@test "a Service list the cluster will not answer is never read as released" {
    touch "${STUB_DIR}/services-unreadable"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" =~ WARN:\ the\ load\ balancer\ controller\ still\ holds\ \(the\ cluster\ did\ not\ list\ every\ Service\ and\ Ingress\)\ after\ ([0-9]+)s ]]
    [ "${BASH_REMATCH[1]}" -ge 300 ]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - what the load balancer controller holds: (the cluster did not list every Service and Ingress)"* ]]
}

@test "the sweep deletes the run's load balancer security group and refuses one without the run tags" {
    a_test_run
    security_groups
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    local aws_text
    aws_text="$(aws_log)"
    [[ "${aws_text}" == *"ec2 describe-security-groups --region us-west-2 --output json --filters Name=vpc-id,Values=vpc-0run Name=tag:elbv2.k8s.aws/cluster,Values=dfe-cycle"* ]]
    [[ "${aws_text}" == *"ec2 delete-security-group --region us-west-2 --group-id sg-run"* ]]
    [ "$(grep -c -- 'delete-security-group' <<<"${aws_text}")" -eq 1 ]
    [[ "${output}" == *"left security group sg-untagged: it does not carry dfe-e2e,expires-at"* ]]
    [[ "${output}" == *"left security group sg-other-run: it does not carry dfe-e2e"* ]]
    [[ "${output}" == *"left security group sg-elsewhere: it is outside the run VPC"* ]]
    [[ "${output}" == *"deleted security group sg-run"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - security group sg-untagged: it does not carry dfe-e2e,expires-at"* ]]
    # Outside the VPC so tofu destroy never meets it.
    [[ "${output}" != *"  - security group sg-elsewhere"* ]]
    # Last, once every namespace and its load balancers are gone.
    [ "$(line_of '==> [8/9]' "${output}")" -lt "$(line_of 'deleted security group sg-run' "${output}")" ]
}

@test "a detached interface of the run's goes before its group, and an attached one stays" {
    a_test_run
    security_groups
    interfaces
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    local aws_text eni group
    aws_text="$(aws_log)"
    [[ "${aws_text}" == *"ec2 describe-network-interfaces --region us-west-2 --output json --filters Name=vpc-id,Values=vpc-0run Name=group-id,Values=sg-run"* ]]
    eni="$(line_of 'ec2 delete-network-interface --region us-west-2 --network-interface-id eni-detached' "${aws_text}")"
    group="$(line_of 'ec2 delete-security-group --region us-west-2 --group-id sg-run' "${aws_text}")"
    [ -n "${eni}" ]
    [ -n "${group}" ]
    [ "${eni}" -lt "${group}" ]
    [[ "${aws_text}" != *"--network-interface-id eni-attached"* ]]
    [[ "${output}" == *"left network interface eni-attached on sg-run: it is still attached"* ]]
}

@test "a cluster secret without run tags is never swept" {
    a_test_run ""
    security_groups
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [ ! -s "${STUB_DIR}/aws.log" ]
    [[ "${output}" == *"names no run tags"* ]]
}

@test "a cluster that is not on AWS makes no aws call" {
    printf '%s\n' local local dfe-local "" "" dfe-test > "${STUB_DIR}/cluster-facts"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [ ! -s "${STUB_DIR}/aws.log" ]
    [[ "${output}" == *"the cluster secret names local, not aws, so there is nothing to sweep"* ]]
}

@test "with no cluster secret and no DFE_CLOUD nothing is swept, and it says neither names a cloud" {
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [ ! -s "${STUB_DIR}/aws.log" ]
    [[ "${output}" == *"neither the cluster secret nor DFE_CLOUD names a cloud"* ]]
    [[ "${output}" != *"not aws"* ]]
}

# The cloud root's facts for the same run a_test_run describes, as dfe-ops teardown --from-terraform passes them.
run_facts_in_the_environment() {
    export DFE_CLOUD=aws DFE_REGION=us-west-2 DFE_KUBE_CLUSTER_NAME=dfe-cycle DFE_VPC_ID=vpc-0run DFE_RUN_TAGS="${RUN_TAGS}"
}

@test "with no cluster secret the caller's DFE_* facts mark the test run, and step 9 sweeps it" {
    run_facts_in_the_environment
    security_groups
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"the cluster secret names no cloud, so the run's facts come from DFE_CLOUD, DFE_REGION, DFE_KUBE_CLUSTER_NAME, DFE_VPC_ID and DFE_RUN_TAGS"* ]]
    [[ "$(aws_log)" == *"ec2 describe-security-groups --region us-west-2 --output json --filters Name=vpc-id,Values=vpc-0run Name=tag:elbv2.k8s.aws/cluster,Values=dfe-cycle"* ]]
    [[ "${output}" == *"deleted security group sg-run"* ]]
    [[ "${output}" == *"left security group sg-other-run: it does not carry dfe-e2e"* ]]
}

@test "the caller's facts without run tags sweep nothing, and say where they came from" {
    run_facts_in_the_environment
    unset DFE_RUN_TAGS
    security_groups
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [ ! -s "${STUB_DIR}/aws.log" ]
    [[ "${output}" == *"the DFE_* environment names no run tags, VPC, cluster or region"* ]]
}

@test "a cluster secret that names a cloud wins over the caller's facts" {
    a_test_run
    run_facts_in_the_environment
    export DFE_VPC_ID=vpc-other DFE_REGION=eu-west-1
    security_groups
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "$(aws_log)" == *"--region us-west-2 --output json --filters Name=vpc-id,Values=vpc-0run"* ]]
    [[ "$(aws_log)" != *"vpc-other"* ]]
    [[ "$(aws_log)" != *"eu-west-1"* ]]
    [[ "${output}" != *"the run's facts come from DFE_CLOUD"* ]]
}

@test "a delete AWS refuses is reported by its error code, never its message" {
    a_test_run
    security_groups
    touch "${STUB_DIR}/aws-refuses"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"WARN: could not delete security group sg-run: DependencyViolation"* ]]
    [[ "${output}" != *"000000000000"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - security group sg-run"* ]]
}

@test "the dry run names the load balancer release and the sweep, and calls neither kubectl nor aws" {
    a_test_run
    run env DFE_DRY_RUN=true bash "${DESTROY}"
    [ "$status" -eq 0 ]
    local release controller sweep
    release="$(line_of 'wait up to 300s for the controller' "${output}")"
    controller="$(line_of 'kubectl -n argocd delete applications.argoproj.io --all' "${output}")"
    sweep="$(line_of "delete each security group in the run's VPC" "${output}")"
    [ -n "${release}" ]
    [ -n "${controller}" ]
    [ -n "${sweep}" ]
    [ "${release}" -lt "${controller}" ]
    [ "${controller}" -lt "${sweep}" ]
    [ ! -s "${STUB_DIR}/kubectl.log" ]
    [ ! -s "${STUB_DIR}/aws.log" ]
}

# The cluster add-ons Application, whose resources are ApplicationSets, beside the load balancer
# controller and one app. The listing prints each one's resource kinds where it prints charts.
applicationset_owner() {
    printf '%s\n' \
        'dfe-addons-dfe-aws-test ApplicationSet ApplicationSet' \
        'aws-load-balancer-controller-dfe-aws-test aws-load-balancer-controller' \
        'dfe-receiver-default-dfe-aws-test  helm/charts/dfe-receiver' > "${STUB_DIR}/applications"
}

@test "the Application syncing the ApplicationSets goes after the root ApplicationSet and before the rest" {
    applicationset_owner
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text root patched deleted rest others
    log_text="$(log)"
    root="$(line_of '-n argocd delete applicationset dfe-cluster-addons --ignore-not-found --cascade=orphan' "${log_text}")"
    patched="$(line_of '-n argocd patch applications.argoproj.io dfe-addons-dfe-aws-test --type merge -p {"metadata":{"finalizers":null}}' "${log_text}")"
    deleted="$(line_of '-n argocd delete applications.argoproj.io dfe-addons-dfe-aws-test --wait=false' "${log_text}")"
    # The first delete of a synced ApplicationSet, which the owner would answer by syncing it back.
    rest="$(line_of '-n argocd delete applicationset --all --cascade=orphan' "${log_text}")"
    others="$(line_of 'dfe-receiver-default-dfe-aws-test --wait=false' "${log_text}")"
    [ -n "${root}" ]
    [ -n "${patched}" ]
    [ -n "${deleted}" ]
    [ -n "${others}" ]
    [ "${root}" -lt "${patched}" ]
    [ "${patched}" -lt "${deleted}" ]
    [ "${deleted}" -lt "${rest}" ]
    [ "${rest}" -lt "${others}" ]
    # The controllers and the app keep their finalizers, which delete what they deployed.
    [ "$(grep -c -- '-n argocd patch applications.argoproj.io' <<<"${log_text}")" -eq 1 ]
    [[ "${output}" == *"dfe-addons-dfe-aws-test syncs ApplicationSets: deleted it without its finalizer"* ]]
    [[ "${output}" != *"WARN"* ]]
}

@test "an ApplicationSet owner whose finalizer stays is never deleted, and the teardown goes on" {
    applicationset_owner
    touch "${STUB_DIR}/owner-patch-refused"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" != *"-n argocd delete applications.argoproj.io dfe-addons-dfe-aws-test --wait=false"* ]]
    [[ "${output}" == *"WARN: could not delete dfe-addons-dfe-aws-test, which syncs ApplicationSets, without its finalizer"* ]]
    [[ "${output}" == *"=== Teardown complete ==="* ]]
}

@test "the dry run names the ApplicationSet owners before the orphaning delete and KEDA" {
    run env DFE_DRY_RUN=true bash "${DESTROY}"
    [ "$status" -eq 0 ]
    local appset owners scaledobject
    appset="$(line_of 'kubectl -n argocd delete applicationset --all' "${output}")"
    owners="$(line_of 'delete every Application that syncs ApplicationSets without its finalizer' "${output}")"
    scaledobject="$(line_of 'kubectl delete scaledobject --all -A' "${output}")"
    [ -n "${owners}" ]
    [ "${owners}" -lt "${appset}" ]
    [ "${appset}" -lt "${scaledobject}" ]
    [ ! -s "${STUB_DIR}/kubectl.log" ]
}

# An AWS deployment's Applications: both controllers, Karpenter's pools and one app,
# with two NodeClaims that take ${1} listings to go once the pools are deleted. The
# pools render from ${2}, the node-pools chart by default.
karpenter_deployment() {
    printf '%s\n' \
        'aws-load-balancer-controller-dfe-aws-test aws-load-balancer-controller' \
        'karpenter-dfe-aws-test karpenter' \
        "karpenter-pools-dfe-aws-test  ${2:-helm/charts/node-pools}" \
        'dfe-receiver-default-dfe-aws-test  helm/charts/dfe-receiver' > "${STUB_DIR}/applications"
    echo "${1}" > "${STUB_DIR}/nodeclaim-polls"
}

# A run's Karpenter node, and five instances step 9 must leave: one with no run
# tags, one of another cluster, a managed node group's, one in another VPC, and one
# already shutting down.
instances() {
    local karpenter='{"Key": "karpenter.sh/nodepool", "Value": "general"}'
    local owned='{"Key": "kubernetes.io/cluster/dfe-cycle", "Value": "owned"}'
    local run='{"Key": "dfe-e2e", "Value": "r20261011t084205z-8e3968"}, {"Key": "expires-at", "Value": "2026-10-11T11:57:05Z"}'
    printf '{"Reservations": [{"Instances": [%s, %s, %s, %s, %s, %s]}]}\n' \
        "{\"InstanceId\": \"i-run\", \"VpcId\": \"vpc-0run\", \"State\": {\"Name\": \"running\"}, \"Tags\": [${karpenter}, ${owned}, ${run}]}" \
        "{\"InstanceId\": \"i-no-run-tags\", \"VpcId\": \"vpc-0run\", \"State\": {\"Name\": \"running\"}, \"Tags\": [${karpenter}, ${owned}]}" \
        "{\"InstanceId\": \"i-other-cluster\", \"VpcId\": \"vpc-0run\", \"State\": {\"Name\": \"running\"}, \"Tags\": [${karpenter}, {\"Key\": \"kubernetes.io/cluster/other\", \"Value\": \"owned\"}, ${run}]}" \
        "{\"InstanceId\": \"i-node-group\", \"VpcId\": \"vpc-0run\", \"State\": {\"Name\": \"running\"}, \"Tags\": [${owned}, ${run}]}" \
        "{\"InstanceId\": \"i-elsewhere\", \"VpcId\": \"vpc-other\", \"State\": {\"Name\": \"running\"}, \"Tags\": [${karpenter}, ${owned}, ${run}]}" \
        "{\"InstanceId\": \"i-going\", \"VpcId\": \"vpc-0run\", \"State\": {\"Name\": \"shutting-down\"}, \"Tags\": [${karpenter}, ${owned}, ${run}]}" \
        > "${STUB_DIR}/instances.json"
}

@test "Karpenter's pools go after the load balancers, and its controller only once every NodeClaim is gone" {
    karpenter_deployment 2
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text others released pools last_claims controller
    log_text="$(log)"
    others="$(line_of '-n argocd delete applications.argoproj.io dfe-receiver-default-dfe-aws-test --wait=false' "${log_text}")"
    released="$(last_line_of 'get services -A' "${log_text}")"
    pools="$(line_of '-n argocd delete applications.argoproj.io karpenter-pools-dfe-aws-test --wait=false' "${log_text}")"
    last_claims="$(last_line_of 'get nodeclaims.karpenter.sh -o name' "${log_text}")"
    controller="$(line_of '-n argocd delete applications.argoproj.io --all' "${log_text}")"
    [ -n "${others}" ]
    [ -n "${pools}" ]
    [ -n "${last_claims}" ]
    [ "${others}" -lt "${released}" ]
    [ "${released}" -lt "${pools}" ]
    [ "${pools}" -lt "${last_claims}" ]
    [ "${last_claims}" -lt "${controller}" ]
    # Two listings still show the NodeClaims, the third finds them gone.
    [ "$(grep -c -- '^get nodeclaims.karpenter.sh' <<<"${log_text}")" -eq 3 ]
    [[ "${output}" != *"WARN"* ]]
}

@test "the pools are found by their Application name, whatever chart path they render from" {
    # A cluster synced before the chart moved still carries the old path.
    karpenter_deployment 2 helm/charts/karpenter-pools
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text first released pools last_claims controller
    log_text="$(log)"
    first="$(grep -m 1 -- '^-n argocd delete applications.argoproj.io ' <<<"${log_text}")"
    released="$(last_line_of 'get services -A' "${log_text}")"
    pools="$(line_of '-n argocd delete applications.argoproj.io karpenter-pools-dfe-aws-test --wait=false' "${log_text}")"
    last_claims="$(last_line_of 'get nodeclaims.karpenter.sh -o name' "${log_text}")"
    controller="$(line_of '-n argocd delete applications.argoproj.io --all' "${log_text}")"
    [[ "${first}" != *"karpenter-pools"* ]]
    [ -n "${pools}" ]
    [ "${released}" -lt "${pools}" ]
    [ "${pools}" -lt "${last_claims}" ]
    [ "${last_claims}" -lt "${controller}" ]
    [[ "${output}" != *"WARN"* ]]
}

@test "neither Karpenter Application goes with the first delete, and no delete names the controller" {
    karpenter_deployment 0
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local first
    first="$(grep -m 1 -- '^-n argocd delete applications.argoproj.io ' "${STUB_DIR}/kubectl.log")"
    [[ "${first}" == *"dfe-receiver-default-dfe-aws-test"* ]]
    [[ "${first}" != *"karpenter"* ]]
    [[ "${first}" != *"aws-load-balancer-controller"* ]]
    [ "$(grep -c -- 'delete applications.argoproj.io .*karpenter-dfe-aws-test' "${STUB_DIR}/kubectl.log")" -eq 0 ]
}

@test "NodeClaims that never go are named, and the teardown goes on at 600s" {
    karpenter_deployment 100000
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" =~ WARN:\ Karpenter\ still\ holds\ nodeclaim.karpenter.sh/general-x7k2p\ nodeclaim.karpenter.sh/general-q9m4d\ after\ ([0-9]+)s ]]
    [ "${BASH_REMATCH[1]}" -ge 600 ]
    [ "${BASH_REMATCH[1]}" -le 605 ]
    [[ "$(log)" == *"-n argocd delete applications.argoproj.io --all --wait=false"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - what Karpenter held: nodeclaim.karpenter.sh/general-x7k2p nodeclaim.karpenter.sh/general-q9m4d"* ]]
}

@test "Karpenter's controller goes only once the pools' Application is gone, as it alone clears their finalizers" {
    karpenter_deployment 1
    echo 2 > "${STUB_DIR}/pools-polls"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text last_pools controller
    log_text="$(log)"
    last_pools="$(last_line_of '-n argocd get applications.argoproj.io karpenter-pools-dfe-aws-test --ignore-not-found -o name' "${log_text}")"
    controller="$(line_of '-n argocd delete applications.argoproj.io --all' "${log_text}")"
    [ -n "${last_pools}" ]
    [ "${last_pools}" -lt "${controller}" ]
    # Two listings still show it, the third finds it gone.
    [ "$(grep -c -- '^-n argocd get applications.argoproj.io karpenter-pools-dfe-aws-test' <<<"${log_text}")" -eq 3 ]
    [[ "${output}" != *"WARN"* ]]
}

@test "a pools Application that never goes is named at 600s, and no later wait counts it" {
    data_operators_on_karpenter 0
    echo 100000 > "${STUB_DIR}/pools-polls"
    echo application.argoproj.io/karpenter-pools-dfe-aws-test > "${STUB_DIR}/held-apps"
    echo '{"items": [{"metadata": {"name": "general", "deletionTimestamp": "2026-12-24T10:54:18Z", "finalizers": ["karpenter.k8s.aws/termination"]}}]}' > "${STUB_DIR}/nodeclasses.json"
    echo '{"level": "ERROR", "message": "Reconciler error", "error": "deleting launch templates"}' > "${STUB_DIR}/karpenter.log"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"deleting since 2026-12-24T10:54:18Z, held by karpenter.k8s.aws/termination"* ]]
    [[ "${output}" == *"Reconciler error: deleting launch templates"* ]]
    [[ "${output}" =~ WARN:\ Karpenter\ still\ holds\ karpenter-pools-dfe-aws-test\ after\ ([0-9]+)s ]]
    [ "${BASH_REMATCH[1]}" -ge 600 ]
    [ "${BASH_REMATCH[1]}" -le 605 ]
    [[ "${output}" != *"Applications still present"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - what Karpenter held: karpenter-pools-dfe-aws-test"* ]]
}

@test "an Application step 1 gave up on is named, and step 3 doesn't wait for it again" {
    data_operators
    stick '["example.com/other"]'
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "$(log)" == *"-n argocd delete applications.argoproj.io strimzi-kafka-operator-dfe-aws-test"* ]]
    [ "$(grep -c -- 'WARN: ArgoCD Applications still present after [0-9]*s, continuing: dfe-receiver$' <<<"${output}")" -eq 1 ]
}

@test "a NodeClaim list the cluster will not answer is never read as gone" {
    karpenter_deployment 0
    touch "${STUB_DIR}/nodeclaims-unreadable"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" =~ WARN:\ Karpenter\ still\ holds\ NodeClaims\ the\ cluster\ would\ not\ list\ after\ ([0-9]+)s ]]
    [ "${BASH_REMATCH[1]}" -ge 600 ]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - what Karpenter held: NodeClaims the cluster would not list"* ]]
}

# The same Applications as layer1-addons.yaml and layer2-platform.yaml render them: a
# digest-pinned chart is an OCI source carrying a repoURL and path "." but no chart.
oci_controllers() {
    printf '%s\n' \
        'aws-load-balancer-controller-dfe-aws-test  .  oci://public.ecr.aws/eks/aws-load-balancer-controller' \
        'karpenter-dfe-aws-test  .  oci://public.ecr.aws/karpenter/karpenter' \
        'karpenter-pools-dfe-aws-test     helm/charts/node-pools https://github.com/hyperi-io/dfe-infra.git https://git.example.com/dfe-deploy.git' \
        'dfe-receiver-default-dfe-aws-test  .  oci://ghcr.io/hyperi-io/charts/dfe-receiver' > "${STUB_DIR}/applications"
    echo "${1}" > "${STUB_DIR}/nodeclaim-polls"
}

@test "a digest-pinned Karpenter controller still outlives every NodeClaim its pools launched" {
    oci_controllers 2
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text first pools last_claims controller
    log_text="$(log)"
    first="$(grep -m 1 -- '^-n argocd delete applications.argoproj.io ' <<<"${log_text}")"
    [[ "${first}" == *"dfe-receiver-default-dfe-aws-test"* ]]
    [[ "${first}" != *"karpenter"* ]]
    [[ "${first}" != *"aws-load-balancer-controller"* ]]
    pools="$(line_of '-n argocd delete applications.argoproj.io karpenter-pools-dfe-aws-test --wait=false' "${log_text}")"
    last_claims="$(last_line_of 'get nodeclaims.karpenter.sh -o name' "${log_text}")"
    controller="$(line_of '-n argocd delete applications.argoproj.io --all' "${log_text}")"
    [ -n "${pools}" ]
    [ -n "${last_claims}" ]
    [ "${pools}" -lt "${last_claims}" ]
    [ "${last_claims}" -lt "${controller}" ]
    [ "$(grep -c -- 'delete applications.argoproj.io .*karpenter-dfe-aws-test' <<<"${log_text}")" -eq 0 ]
    [[ "${output}" != *"WARN"* ]]
}

# The digest-pinned controller beside the pools and network-policies, both of which
# carry a deploy repo whose URL ends in /karpenter as their values source.
deploy_repo_named_karpenter() {
    printf '%s\n' \
        'karpenter-dfe-aws-test  .  oci://public.ecr.aws/karpenter/karpenter' \
        'karpenter-pools-dfe-aws-test     helm/charts/node-pools https://github.com/hyperi-io/dfe-infra.git https://git.example.com/acme/karpenter' \
        'network-policies-dfe-aws-test     helm/charts/network-policies https://github.com/hyperi-io/dfe-infra.git https://git.example.com/acme/karpenter' \
        > "${STUB_DIR}/applications"
    echo "${1}" > "${STUB_DIR}/nodeclaim-polls"
}

@test "pools deployed from a repo named karpenter still go before every NodeClaim, and the controller after" {
    deploy_repo_named_karpenter 2
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text pools last_claims controller
    log_text="$(log)"
    pools="$(line_of '-n argocd delete applications.argoproj.io karpenter-pools-dfe-aws-test --wait=false' "${log_text}")"
    last_claims="$(last_line_of 'get nodeclaims.karpenter.sh -o name' "${log_text}")"
    controller="$(line_of '-n argocd delete applications.argoproj.io --all' "${log_text}")"
    [ -n "${pools}" ]
    [ -n "${last_claims}" ]
    [ -n "${controller}" ]
    [ "${pools}" -lt "${last_claims}" ]
    [ "${last_claims}" -lt "${controller}" ]
    [ "$(grep -c -- '^get nodeclaims.karpenter.sh' <<<"${log_text}")" -eq 3 ]
    [ "$(grep -c -- 'delete applications.argoproj.io .*karpenter-dfe-aws-test' <<<"${log_text}")" -eq 0 ]
    [[ "${output}" != *"WARN"* ]]
}

@test "an app deployed from a repo named karpenter goes with the first delete, not with the controller" {
    deploy_repo_named_karpenter 0
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local first
    first="$(grep -m 1 -- '^-n argocd delete applications.argoproj.io ' "${STUB_DIR}/kubectl.log")"
    [[ "${first}" == "-n argocd delete applications.argoproj.io network-policies-dfe-aws-test --wait=false" ]]
}

@test "every namespace ESO or cert-manager clears a finalizer in goes before that controller does" {
    # shellcheck disable=SC2016 # the stub expands $* when it runs, not here
    printf '#!/usr/bin/env bash\nprintf "helm %%s\\n" "$*" >> "${STUB_DIR}/kubectl.log"\n' > "${STUB_DIR}/bin/helm"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text argocd gateway cert_manager_ns cert_manager eso eso_ns
    log_text="$(log)"
    argocd="$(line_of 'delete ns argocd ' "${log_text}")"
    gateway="$(line_of 'delete ns envoy-gateway-system ' "${log_text}")"
    cert_manager="$(line_of 'helm uninstall cert-manager -n cert-manager' "${log_text}")"
    cert_manager_ns="$(line_of 'delete ns cert-manager ' "${log_text}")"
    eso="$(line_of 'helm uninstall external-secrets -n external-secrets' "${log_text}")"
    eso_ns="$(line_of 'delete ns external-secrets ' "${log_text}")"
    [ -n "${argocd}" ]
    [ -n "${gateway}" ]
    [ -n "${cert_manager}" ]
    [ -n "${cert_manager_ns}" ]
    [ -n "${eso}" ]
    [ -n "${eso_ns}" ]
    [ "${argocd}" -lt "${cert_manager}" ]
    [ "${gateway}" -lt "${cert_manager}" ]
    [ "${cert_manager}" -lt "${cert_manager_ns}" ]
    [ "${cert_manager_ns}" -lt "${eso}" ]
    [ "${eso}" -lt "${eso_ns}" ]
    [ "$(grep -c -- '^delete ns cert-manager ' <<<"${log_text}")" -eq 1 ]
}

@test "cert-manager and ESO that bootstrap installed are uninstalled and their namespaces deleted" {
    printf '#!/usr/bin/env bash\nprintf "helm %%s\\n" "$*" >> "${STUB_DIR}/kubectl.log"\n' > "${STUB_DIR}/bin/helm"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text
    log_text="$(log)"
    [[ "${log_text}" == *"helm uninstall cert-manager -n cert-manager"* ]]
    [[ "${log_text}" == *"helm uninstall external-secrets -n external-secrets"* ]]
    [[ "${log_text}" == *"delete ns cert-manager "* ]]
    [[ "${log_text}" == *"delete ns external-secrets "* ]]
    [[ "${output}" != *"left running"* ]]
}

@test "cert-manager and ESO the cluster carried before bootstrap are left running, and the teardown says so" {
    : > "${STUB_DIR}/adopted"
    printf '#!/usr/bin/env bash\nprintf "helm %%s\\n" "$*" >> "${STUB_DIR}/kubectl.log"\n' > "${STUB_DIR}/bin/helm"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text
    log_text="$(log)"
    [[ "${log_text}" != *"helm uninstall cert-manager"* ]]
    [[ "${log_text}" != *"helm uninstall external-secrets"* ]]
    [[ "${log_text}" != *"delete ns cert-manager "* ]]
    [[ "${log_text}" != *"delete ns external-secrets "* ]]
    [[ "${output}" == *"cert-manager left running"* ]]
    [[ "${output}" == *"external-secrets left running"* ]]
    [[ "${output}" == *"metallb-system and its address pool left in place"* ]]
    [[ "${log_text}" != *"helm uninstall metallb"* ]]
}

@test "the PodDisruptionBudgets and do-not-disrupt pods of a torn-down namespace go before the pools, and no other tenant's" {
    karpenter_deployment 0
    printf '%s\n' 'dfe-test|dfe-receiver' 'kube-system|coredns' > "${STUB_DIR}/pdbs"
    printf '%s\n' 'dfe-test|dfe-loader-0|true' 'dfe-test|dfe-ui-1|' 'other-tenant|theirs|true' > "${STUB_DIR}/pods"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text released pdb annotated pools
    log_text="$(log)"
    released="$(last_line_of 'get services -A' "${log_text}")"
    pdb="$(line_of '-n dfe-test delete poddisruptionbudgets.policy dfe-receiver --ignore-not-found --wait=false' "${log_text}")"
    annotated="$(line_of '-n dfe-test annotate pod dfe-loader-0 karpenter.sh/do-not-disrupt-' "${log_text}")"
    pools="$(line_of '-n argocd delete applications.argoproj.io karpenter-pools-dfe-aws-test --wait=false' "${log_text}")"
    [ -n "${pdb}" ]
    [ -n "${annotated}" ]
    [ -n "${pools}" ]
    [ "${released}" -lt "${pdb}" ]
    [ "${pdb}" -lt "${pools}" ]
    [ "${annotated}" -lt "${pools}" ]
    [[ "${log_text}" != *"-n kube-system delete poddisruptionbudgets"* ]]
    [[ "${log_text}" != *"annotate pod dfe-ui-1"* ]]
    [[ "${log_text}" != *"-n other-tenant annotate"* ]]
    [[ "${output}" != *"WARN"* ]]
}

# A scale deployment's three data operators beside the data app they finalize and the load balancer controller.
data_operators() {
    printf '%s\n' \
        'strimzi-kafka-operator-dfe-aws-test strimzi-kafka-operator  https://strimzi.io/charts/' \
        'clickhouse-operator-helm-dfe-aws-test clickhouse-operator-helm  ghcr.io/clickhouse' \
        'redpanda-operator-dfe-aws-test operator  https://charts.redpanda.com' \
        'kafka-dfe-aws-test    helm/charts/kafka https://github.com/hyperi-io/dfe-infra.git https://git.example.com/dfe-deploy.git' \
        'aws-load-balancer-controller-dfe-aws-test aws-load-balancer-controller  https://aws.github.io/eks-charts' \
        > "${STUB_DIR}/applications"
    printf '%s\n' \
        application.argoproj.io/strimzi-kafka-operator-dfe-aws-test \
        application.argoproj.io/clickhouse-operator-helm-dfe-aws-test \
        application.argoproj.io/redpanda-operator-dfe-aws-test > "${STUB_DIR}/held-apps"
}

@test "the data operators outlive step 1, and go in step 3 only after the CRs they finalize" {
    data_operators
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text first rest kafka redpanda operators
    log_text="$(log)"
    first="$(grep -m 1 -- '^-n argocd delete applications.argoproj.io ' <<<"${log_text}")"
    [[ "${first}" == *"kafka-dfe-aws-test"* ]]
    [[ "${first}" != *"operator"* ]]
    rest="$(grep -- '^-n argocd delete applications.argoproj.io .*aws-load-balancer-controller-dfe-aws-test' <<<"${log_text}")"
    [[ "${rest}" == *"kafka-dfe-aws-test"* ]]
    [[ "${rest}" != *"operator-"* ]]
    [[ "${log_text}" != *"-n argocd delete applications.argoproj.io --all"* ]]
    kafka="$(line_of '-n strimzi delete kafka --all' "${log_text}")"
    redpanda="$(line_of '-n strimzi delete redpandas.cluster.redpanda.com --all' "${log_text}")"
    operators="$(line_of '-n argocd delete applications.argoproj.io strimzi-kafka-operator-dfe-aws-test clickhouse-operator-helm-dfe-aws-test redpanda-operator-dfe-aws-test --wait=false' "${log_text}")"
    [ -n "${kafka}" ]
    [ -n "${redpanda}" ]
    [ -n "${operators}" ]
    [ "${kafka}" -lt "${operators}" ]
    [ "${redpanda}" -lt "${operators}" ]
    # Neither wait counts an operator still held, so neither runs to its cap.
    [[ "${output}" != *"WARN"* ]]
}

@test "the DocumentDB operator goes in step 3, after the DocumentDB CR it finalizes" {
    printf '%s\n' \
        'documentdb-operator-dfe-aws-test  . oci://ghcr.io/documentdb/documentdb-operator' \
        'documentdb-dfe-aws-test    helm/charts/documentdb https://github.com/hyperi-io/dfe-infra.git https://git.example.com/dfe-deploy.git' \
        > "${STUB_DIR}/applications"
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text first cr operator
    log_text="$(log)"
    first="$(grep -m 1 -- '^-n argocd delete applications.argoproj.io ' <<<"${log_text}")"
    [[ "${first}" == *"documentdb-dfe-aws-test"* ]]
    [[ "${first}" != *"documentdb-operator-dfe-aws-test"* ]]
    cr="$(line_of '-n cnpg delete dbs.documentdb.io --all --timeout=120s' "${log_text}")"
    operator="$(line_of '-n argocd delete applications.argoproj.io documentdb-operator-dfe-aws-test --wait=false' "${log_text}")"
    [ -n "${cr}" ]
    [ -n "${operator}" ]
    [ "${cr}" -lt "${operator}" ]
    [[ "${output}" != *"WARN"* ]]
}

# The DocumentDB operator and its store, and the two volumes the operator labelled.
documentdb_store() {
    printf '%s\n' \
        'documentdb-operator-dfe-aws-test  . oci://ghcr.io/documentdb/documentdb-operator' \
        'documentdb-dfe-aws-test    helm/charts/documentdb https://github.com/hyperi-io/dfe-infra.git https://git.example.com/dfe-deploy.git' \
        > "${STUB_DIR}/applications"
    printf '%s\n' persistentvolume/pvc-0a1b persistentvolume/pvc-2c3d > "${STUB_DIR}/documentdb-volumes"
}

STORE_VOLUMES='documentdb.io/cluster=dfe-documentdb,documentdb.io/namespace=cnpg'
TO_DELETE='--type merge -p {"spec":{"persistentVolumeReclaimPolicy":"Delete"}}'

@test "the store's volumes are found by the operator's labels and set to Delete once it has gone, before their namespace" {
    documentdb_store
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text operator listed first second ns
    log_text="$(log)"
    operator="$(line_of '-n argocd delete applications.argoproj.io documentdb-operator-dfe-aws-test --wait=false' "${log_text}")"
    listed="$(line_of "get persistentvolumes -l ${STORE_VOLUMES} -o name" "${log_text}")"
    first="$(line_of "patch persistentvolume/pvc-0a1b ${TO_DELETE}" "${log_text}")"
    second="$(line_of "patch persistentvolume/pvc-2c3d ${TO_DELETE}" "${log_text}")"
    ns="$(line_of 'delete ns cnpg ' "${log_text}")"
    [ -n "${operator}" ]
    [ -n "${listed}" ]
    [ -n "${first}" ]
    [ -n "${second}" ]
    [ -n "${ns}" ]
    # The operator puts Retain back on any volume of a store it still runs.
    [ "${operator}" -lt "${listed}" ]
    [ "${listed}" -lt "${first}" ]
    [ "${first}" -lt "${second}" ]
    [ "${second}" -lt "${ns}" ]
    # One labelled listing, and no delete of a volume, which would leave its disk behind.
    [ "$(grep -c -- '^get persistentvolumes -l' <<<"${log_text}")" -eq 1 ]
    [[ "${log_text}" != *"delete persistentvolume"* ]]
    [[ "${log_text}" != *"delete pv"* ]]
    [[ "${output}" == *"persistentvolume/pvc-0a1b of HyperDX's store set to Delete, so it goes with its disk"* ]]
    [[ "${output}" != *"WARN"* ]]
}

@test "a volume that refuses Delete is named, and the store's other volumes still go" {
    documentdb_store
    echo persistentvolume/pvc-0a1b > "${STUB_DIR}/volume-patch-refused"
    echo 'pvc-0a1b|cnpg|dfe-documentdb-1|vol-0a1b|Retain|100Gi|ebs.csi.aws.com|dfe-documentdb' > "${STUB_DIR}/claimed-volumes"
    run bash "${DESTROY}" --force
    [ "$status" -eq 4 ]
    [[ "${output}" == *"WARN: could not set persistentvolume/pvc-0a1b of HyperDX's store to Delete, so it and its disk stay"* ]]
    [[ "${output}" == *"persistentvolume/pvc-2c3d of HyperDX's store set to Delete, so it goes with its disk"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - volume pvc-0a1b and its disk vol-0a1b, claimed by cnpg/dfe-documentdb-1"* ]]
}

@test "a volume list the cluster will not answer patches nothing, says so, and the teardown goes on" {
    documentdb_store
    touch "${STUB_DIR}/volumes-unreadable"
    run bash "${DESTROY}" --force
    [ "$status" -eq 4 ]
    [[ "${output}" == *"WARN: could not list the volumes labelled ${STORE_VOLUMES}, so any the store kept stay"* ]]
    [[ "$(log)" != *"patch persistentvolume"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - the volumes the deleted namespaces claimed, which could not be listed"* ]]
}

@test "the dry run names the store's volumes after the operators and before their namespace, and calls no kubectl" {
    run env DFE_DRY_RUN=true bash "${DESTROY}"
    [ "$status" -eq 0 ]
    local operators volumes ns
    operators="$(line_of "delete the data operators' Applications" "${output}")"
    volumes="$(line_of "set every PersistentVolume labelled ${STORE_VOLUMES} to reclaim policy Delete" "${output}")"
    ns="$(line_of 'kubectl delete ns cnpg --ignore-not-found' "${output}")"
    [ -n "${operators}" ]
    [ -n "${volumes}" ]
    [ -n "${ns}" ]
    [ "${operators}" -lt "${volumes}" ]
    [ "${volumes}" -lt "${ns}" ]
    [ ! -s "${STUB_DIR}/kubectl.log" ]
}

# The data operators and Karpenter on one cluster, with the PodDisruptionBudgets a
# Kafka and a ClickHouseCluster carry and two NodeClaims that take ${1} listings to go.
data_operators_on_karpenter() {
    data_operators
    printf '%s\n' \
        'karpenter-dfe-aws-test karpenter' \
        'karpenter-pools-dfe-aws-test  helm/charts/node-pools' >> "${STUB_DIR}/applications"
    echo "${1}" > "${STUB_DIR}/nodeclaim-polls"
    printf '%s\n' 'strimzi|dfe-kafka-kafka' 'clickhouse|dfe-clickhouse' > "${STUB_DIR}/pdbs"
}

@test "every data CR goes before its PodDisruptionBudget and the pools, and the operators only after the drain" {
    data_operators_on_karpenter 2
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    local log_text pdb pools last_claims operators cr deleted
    log_text="$(log)"
    pdb="$(line_of '-n strimzi delete poddisruptionbudgets.policy dfe-kafka-kafka' "${log_text}")"
    pools="$(line_of '-n argocd delete applications.argoproj.io karpenter-pools-dfe-aws-test --wait=false' "${log_text}")"
    last_claims="$(last_line_of 'get nodeclaims.karpenter.sh -o name' "${log_text}")"
    operators="$(line_of '-n argocd delete applications.argoproj.io strimzi-kafka-operator-dfe-aws-test clickhouse-operator-helm-dfe-aws-test redpanda-operator-dfe-aws-test --wait=false' "${log_text}")"
    [ -n "${pdb}" ]
    [ -n "${pools}" ]
    [ -n "${last_claims}" ]
    [ -n "${operators}" ]
    # While a CR stands its operator puts back a PodDisruptionBudget deleted from under it.
    for cr in '-n strimzi delete kafka' '-n strimzi delete redpandas.cluster.redpanda.com' \
        '-n cnpg delete dbs.documentdb.io' '-n cnpg delete clusters.postgresql.cnpg.io' '-n clickhouse delete clickhousecluster' \
        '-n clickhouse delete keepercluster' '-n clickhouse delete clickhouseinstallation'; do
        deleted="$(line_of "${cr} --all --timeout=120s" "${log_text}")"
        [ -n "${deleted}" ]
        [ "${deleted}" -lt "${pdb}" ]
    done
    [ "${pdb}" -lt "${pools}" ]
    [ "${pools}" -lt "${last_claims}" ]
    [ "${last_claims}" -lt "${operators}" ]
    [[ "${output}" != *"WARN"* ]]
}

@test "the dry run names the data CRs before the drain blockers, and the operators after the pools" {
    run env DFE_DRY_RUN=true bash "${DESTROY}"
    [ "$status" -eq 0 ]
    local kafka clickhouse blockers pools operators
    kafka="$(line_of 'kubectl -n strimzi delete kafka --all --timeout=120s' "${output}")"
    clickhouse="$(line_of 'kubectl -n clickhouse delete clickhouseinstallation --all --timeout=120s' "${output}")"
    blockers="$(line_of 'delete every PodDisruptionBudget' "${output}")"
    pools="$(line_of 'delete karpenter-pools' "${output}")"
    operators="$(line_of "delete the data operators' Applications" "${output}")"
    [ -n "${kafka}" ]
    [ -n "${clickhouse}" ]
    [ "${kafka}" -lt "${blockers}" ]
    [ "${clickhouse}" -lt "${blockers}" ]
    [ "${blockers}" -lt "${pools}" ]
    [ "${pools}" -lt "${operators}" ]
    [ ! -s "${STUB_DIR}/kubectl.log" ]
}

@test "a cluster without karpenter-pools never waits on NodeClaims" {
    gateway_behind_the_controller 0
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(log)" != *"nodeclaims"* ]]
    [[ "${output}" != *"WARN"* ]]
}

@test "step 9 terminates the run's Karpenter node, before the security groups, and leaves every other instance" {
    a_test_run
    instances
    security_groups
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    local aws_text terminate wait_line group
    aws_text="$(aws_log)"
    [[ "${aws_text}" == *"ec2 describe-instances --region us-west-2 --output json --filters Name=vpc-id,Values=vpc-0run Name=tag:kubernetes.io/cluster/dfe-cycle,Values=owned Name=tag-key,Values=karpenter.sh/nodepool Name=instance-state-name,Values=pending,running,stopping,stopped"* ]]
    terminate="$(line_of 'ec2 terminate-instances --region us-west-2 --instance-ids i-run' "${aws_text}")"
    wait_line="$(line_of 'ec2 wait instance-terminated --region us-west-2 --instance-ids i-run' "${aws_text}")"
    group="$(line_of 'ec2 delete-security-group' "${aws_text}")"
    [ -n "${terminate}" ]
    [ -n "${wait_line}" ]
    [ "${terminate}" -lt "${wait_line}" ]
    [ "${wait_line}" -lt "${group}" ]
    [ "$(grep -c -- 'terminate-instances' <<<"${aws_text}")" -eq 1 ]
    [[ "$(grep -- 'terminate-instances' <<<"${aws_text}")" == *"--instance-ids i-run" ]]
    [[ "${output}" == *"left instance i-no-run-tags: it does not carry dfe-e2e,expires-at"* ]]
    [[ "${output}" == *"left instance i-other-cluster: it does not carry kubernetes.io/cluster/dfe-cycle"* ]]
    [[ "${output}" == *"left instance i-node-group: it does not carry karpenter.sh/nodepool"* ]]
    [[ "${output}" == *"left instance i-elsewhere: it is outside the run VPC"* ]]
    [[ "${output}" == *"left instance i-going: it is already terminating"* ]]
    [[ "${output}" == *"terminated i-run"* ]]
    # Only this cluster's own node counts as left behind.
    [ "$(grep -c -- '^  - node ' <<<"${output}")" -eq 1 ]
    [[ "${output}" == *"  - node i-no-run-tags: it does not carry dfe-e2e,expires-at"* ]]
}

@test "no instance is looked for without the run tags on the cluster secret" {
    a_test_run ""
    instances
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [ ! -s "${STUB_DIR}/aws.log" ]
    [[ "${output}" == *"names no run tags"* ]]
}

@test "a run with no Karpenter node left terminates nothing and says so" {
    a_test_run
    run bash "${DESTROY}" --force
    [ "$status" -eq 0 ]
    [[ "$(aws_log)" == *"ec2 describe-instances"* ]]
    [[ "$(aws_log)" != *"terminate-instances"* ]]
    [[ "${output}" == *"no node a Karpenter pool launched for this run is left in vpc-0run"* ]]
}

@test "a terminate AWS refuses is reported by its error code, and the security group sweep still runs" {
    a_test_run
    instances
    security_groups
    touch "${STUB_DIR}/terminate-refuses"
    run bash "${DESTROY}" --force
    [ "$status" -eq 3 ]
    [[ "${output}" == *"WARN: could not terminate i-run: UnauthorizedOperation"* ]]
    [[ "${output}" != *"000000000000"* ]]
    [[ "$(aws_log)" != *"ec2 wait"* ]]
    [[ "${output}" == *"deleted security group sg-run"* ]]
    [[ "${output}" == *"=== Teardown incomplete ==="*"  - nodes i-"* ]]
}

@test "the dry run names the NodeClaim wait before the controllers go, and the node backstop before the group sweep" {
    run env DFE_DRY_RUN=true bash "${DESTROY}"
    [ "$status" -eq 0 ]
    local nodeclaims controller nodes groups
    nodeclaims="$(line_of 'wait up to 600s for Karpenter to remove every NodeClaim' "${output}")"
    controller="$(line_of 'kubectl -n argocd delete applications.argoproj.io --all' "${output}")"
    nodes="$(line_of 'terminate each instance in the run' "${output}")"
    groups="$(line_of "delete each security group in the run's VPC" "${output}")"
    [ -n "${nodeclaims}" ]
    [ -n "${nodes}" ]
    [ "${nodeclaims}" -lt "${controller}" ]
    [ "${controller}" -lt "${nodes}" ]
    [ "${nodes}" -lt "${groups}" ]
    [ ! -s "${STUB_DIR}/kubectl.log" ]
}
