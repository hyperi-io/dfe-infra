#!/usr/bin/env bats
# bootstrap.sh's dfe_argocd_notifications: a webhook ref subscribes DFE's AppProjects
# and an empty one unsubscribes them. kubectl is a stub that records its arguments
# and what it is given on stdin. No cluster is involved.

setup() {
    REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../.." && pwd)"
    export SCRIPT_DIR="${REPO_ROOT}/bootstrap" TEMPLATES_DIR="${REPO_ROOT}/bootstrap/templates"
    export CALLS="${BATS_TEST_TMPDIR}/calls" APPLIED="${BATS_TEST_TMPDIR}/applied"
    DRIVER="${BATS_TEST_TMPDIR}/notifications.sh"
    {
        echo 'set -euo pipefail'
        echo 'run() { "$@"; }'
        echo 'kubectl() { echo "$*" >> "${CALLS}"; case "$*" in apply*) cat > "${APPLIED}" ;; *" wait "*) return "${WAIT:-0}" ;; esac; }'
        sed -n '/^dfe_argocd_notifications() {$/,/^}$/p' "${REPO_ROOT}/bootstrap/bootstrap.sh"
        echo 'dfe_argocd_notifications'
    } > "${DRIVER}"
}

@test "a webhook ref merges the URL into Argo's Secret and subscribes all three projects" {
    export DFE_NOTIFICATIONS_WEBHOOK_REF="notify/deploy"
    run bash "${DRIVER}"
    [ "$status" -eq 0 ]
    grep -qF 'key: "notify/deploy"' "${APPLIED}"
    grep -qF 'creationPolicy: Merge' "${APPLIED}"
    grep -qF 'secretKey: deploy-webhook-url' "${APPLIED}"
    grep -qF 'annotate appproject infra data dfe-apps' "${CALLS}"
    for trigger in on-health-degraded on-sync-failed on-comparison-error; do
        grep -qF "notifications.argoproj.io/subscribe.${trigger}.deploy= " "${CALLS}"
        grep -qF "trigger.${trigger}: |" "${SCRIPT_DIR}/argocd-notifications.yaml"
    done
}

@test "a webhook URL External Secrets can't read is a warning, not a promise" {
    export DFE_NOTIFICATIONS_WEBHOOK_REF="notify/deploy" WAIT=1
    run bash "${DRIVER}"
    [ "$status" -eq 0 ]
    [[ "$output" == *"WARNING: no webhook URL read from notify/deploy"* ]]
    [[ "$output" != *"posts to the webhook"* ]]
}

@test "an empty ref unsubscribes, removes the ExternalSecret and says nobody is told" {
    export DFE_NOTIFICATIONS_WEBHOOK_REF=""
    run bash "${DRIVER}"
    [ "$status" -eq 0 ]
    [[ "$output" == *"tells nobody"* ]]
    [ ! -e "${APPLIED}" ]
    grep -qF 'delete externalsecret argocd-notifications-webhook --ignore-not-found' "${CALLS}"
    grep -qF 'notifications.argoproj.io/subscribe.on-sync-failed.deploy- ' "${CALLS}"
}
