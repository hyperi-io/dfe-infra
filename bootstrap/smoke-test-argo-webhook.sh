#!/usr/bin/env bash
#  Project:      dfe-infra
#  File:         smoke-test-argo-webhook.sh
#  Purpose:      Prove a push to the bundled Forgejo deploy repo reaches Argo CD
#                before the repo poll, by firing Forgejo's own test delivery and
#                reading Argo's log for the push event it accepted.
#  Language:     Bash
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
# Argo logs "Received push event" only once it accepts a delivery: the HMAC checks out
# against argocd-secret's webhook.gogs.secret, or no secret is set and nothing is
# checked. So the line proves the hook exists, reaches argocd-server and that Argo
# accepted the delivery with Forgejo's secret or with none. It does not prove a secret
# is set. Forgejo sends each test delivery once and never retries, so the check fires up
# to DFE_WEBHOOK_ATTEMPTS of them. A pass on the first is [PASS], a pass after a miss is
# [WARN] with the evidence of each miss, and a miss on every attempt fails. The admin
# credential is read inside the Forgejo pod and never leaves it. No repository is
# written.
#
#   bash bootstrap/smoke-test-argo-webhook.sh [kubeconfig]
#
# A deploy with no bundled Forgejo (the deploy repo is hosted elsewhere) has no
# hook of ours to prove and exits 0 saying so.
set -uo pipefail

[ -n "${1:-}" ] && export KUBECONFIG="$1"

NS_FORGEJO="${DFE_FORGEJO_NS:-forgejo}"
NS_ARGOCD="${DFE_ARGOCD_NS:-argocd}"
FORGEJO_DEPLOY="${DFE_FORGEJO_DEPLOY:-dfe-forgejo}"
# Lines kept of each log printed when the delivery is not seen.
EVIDENCE_LINES="${DFE_WEBHOOK_EVIDENCE_LINES:-40}"
# Seconds Argo gets to log each delivery. The poll it replaces is 300.
WAIT="${DFE_WEBHOOK_WAIT:-30}"
# Test deliveries fired before the check fails.
ATTEMPTS="${DFE_WEBHOOK_ATTEMPTS:-3}"
# Seconds the last read of the logs waits first, for a delivery that lands after its window.
GRACE="${DFE_WEBHOOK_GRACE:-10}"

PASS=0; FAIL=0; WARN=0
pass() { echo "  [PASS] $1"; PASS=$((PASS+1)); }
fail() { echo "  [FAIL] $1"; FAIL=$((FAIL+1)); }
# A pass that needed more than one delivery: it does not fail the run, and each one is counted.
warn() { echo "  [WARN] $1"; WARN=$((WARN+1)); }

# The webhook lines of both ends since $1 (a UTC RFC 3339 time), so a failed run says which
# side dropped the delivery. A log that can't be read prints nothing and never fails the script.
webhook_evidence() {
    local since="$1"
    echo "  --- argocd-server log (webhook|push|hmac|restarting|discarding) since ${since}"
    { kubectl -n "${NS_ARGOCD}" logs deploy/argocd-server --since-time="${since}" 2>&1 \
        | grep -iE 'webhook|push|hmac|restarting|discarding' | tail -n "${EVIDENCE_LINES}"; } || true
    echo "  --- ${NS_FORGEJO}/${FORGEJO_DEPLOY} log (webhook|hook) since ${since}"
    { kubectl -n "${NS_FORGEJO}" logs "deploy/${FORGEJO_DEPLOY}" --since-time="${since}" 2>&1 \
        | grep -iE 'webhook|hook' | tail -n "${EVIDENCE_LINES}"; } || true
}

# True once argocd-server logs a push event since $1 (a UTC RFC 3339 time), polled every
# 2s for WAIT seconds. grep reads to the end so kubectl never takes a SIGPIPE that
# pipefail would turn into a miss.
push_event_logged() {
    local since="$1" waited
    for ((waited = 0; waited < WAIT; waited += 2)); do
        if kubectl -n "${NS_ARGOCD}" logs deploy/argocd-server --since-time="${since}" 2>/dev/null \
            | grep -F 'Received push event' >/dev/null; then
            return 0
        fi
        sleep 2
    done
    return 1
}

echo "=== DFE Forgejo -> Argo push webhook ==="

if ! kubectl -n "${NS_FORGEJO}" get deploy "${FORGEJO_DEPLOY}" >/dev/null 2>&1; then
    echo "  [SKIP] no bundled Forgejo (${NS_FORGEJO}/${FORGEJO_DEPLOY}): this deploy's repo host registers its own hook"
    exit 0
fi

# Runs in the Forgejo pod, which has GITEA_ADMIN_USER and GITEA_ADMIN_PASSWORD in its
# env. curl reads the credential from its config on stdin, so it never sits in an
# argv a process listing shows.
forgejo_api() {
    local method="$1" path="$2"
    # shellcheck disable=SC2016 # the pod's shell expands these, not ours
    kubectl -n "${NS_FORGEJO}" exec "deploy/${FORGEJO_DEPLOY}" -- sh -c \
        'printf "user = \"%s:%s\"\n" "$GITEA_ADMIN_USER" "$GITEA_ADMIN_PASSWORD" | curl -s -K - -o - -w "\n%{http_code}" -X "$0" "http://localhost:${GITEA__server__HTTP_PORT:-3000}/api/v1$1"' \
        "${method}" "${path}" 2>/dev/null
}

repos="$(forgejo_api GET '/repos/search?limit=50' | sed '$d' | tr ',{}' '\n\n\n' | sed -n 's/^"full_name":"\(.*\)"$/\1/p')"
if [[ -z "${repos}" ]]; then
    fail "Forgejo lists no repository, so there is no deploy repo to push to"
fi

hook_repo=""; hook_id=""
for repo in ${repos}; do
    # One hook per line: each starts {"id":N and its config nests the url.
    id="$(forgejo_api GET "/repos/${repo}/hooks" | sed '$d' | sed 's/{"id":/\n{"id":/g' \
        | grep -F '/api/webhook' | sed -n 's/^{"id":\([0-9]*\),.*/\1/p' | head -1)"
    if [[ -n "${id}" ]]; then hook_repo="${repo}"; hook_id="${id}"; break; fi
done

if [[ -z "${hook_id}" ]]; then
    fail "no Argo webhook (a hook on /api/webhook) is registered on any Forgejo repo"
else
    pass "Forgejo repo ${hook_repo} carries the Argo webhook (hook ${hook_id})"
    seen=false; refused=false; first_since=""; misses=""
    for ((attempt = 1; attempt <= ATTEMPTS; attempt++)); do
        since="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        [[ -n "${first_since}" ]] || first_since="${since}"
        started="${SECONDS}"
        code="$(forgejo_api POST "/repos/${hook_repo}/hooks/${hook_id}/tests" | tail -1)"
        if [[ "${code}" != "204" ]]; then
            fail "Forgejo refused the test delivery on attempt ${attempt} of ${ATTEMPTS} (HTTP ${code:-none})"
            refused=true; break
        fi
        if push_event_logged "${since}"; then
            seen=true; break
        fi
        echo "  attempt ${attempt} of ${ATTEMPTS}: no push event within ${WAIT}s of the test delivery"
        evidence="$(webhook_evidence "${since}")"
        echo "${evidence}"
        misses="${misses}miss ${attempt}, since ${since}:"$'\n'"${evidence}"$'\n'
    done
    if [[ "${seen}" == "true" ]]; then
        took=$((SECONDS - started))
        if (( attempt == 1 )); then
            pass "Argo accepted the push event on attempt 1 of ${ATTEMPTS}, ${took}s after the test delivery (the repo poll is 300s)"
        else
            warn "Argo logged the push event on attempt ${attempt} of ${ATTEMPTS}, ${took}s after its test delivery, after $((attempt - 1)) missed (a lost or late delivery, evidence of each miss below)"
            printf '%s' "${misses}" | sed 's/^/      /'
        fi
    elif [[ "${refused}" != "true" ]]; then
        echo "  waiting ${GRACE}s for a late delivery, then reading both logs again since the first attempt"
        sleep "${GRACE}"
        webhook_evidence "${first_since}"
        fail "no push event was logged within ${WAIT}s of any of ${ATTEMPTS} test deliveries. Forgejo sends each once and never retries, so a delivery lost or late, a wrong hook, a wrong route to argocd-server or a wrong webhook.gogs.secret all look like this. The log lines above tell them apart"
    fi
fi

echo ""
echo "=== Results: ${PASS} passed, ${FAIL} failed, ${WARN} warned ==="
(( FAIL == 0 ))
