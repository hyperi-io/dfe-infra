#!/usr/bin/env bats
# smoke-test-argo-webhook.sh: a Forgejo test delivery has to show up in Argo's log.
# kubectl is a stub that answers from files in STUB_DIR:
#   no-forgejo     the Forgejo deployment does not exist
#   repos          the JSON the repo search prints
#   hooks          the JSON the hook listing prints
#   test-code      the HTTP code the test delivery returns (default 204)
#   argo-log       the lines argocd-server's log holds
#   argo-log.N     the same while the Nth test delivery is the latest (wins over argo-log)
#   argo-log.late  extra lines argocd-server logs once the 10s grace sleep has run
#   forgejo-log    the lines the Forgejo log holds
# The stubs also write what the script did: posts (one line a test delivery) and
# sleeps (one line a sleep). date prints one second later each time it is asked for a
# since-time (2026-01-01T00:00:01Z, then :02Z), so a log read names the attempt it
# belongs to. No cluster is involved.

setup() {
    REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../.." && pwd)"
    SMOKE="${REPO_ROOT}/bootstrap/smoke-test-argo-webhook.sh"
    STUB_DIR="${BATS_TEST_TMPDIR}/stub"
    mkdir -p "${STUB_DIR}/bin"
    printf '%s' '{"ok":true,"data":[{"id":1,"full_name":"dfe-admin/deploy"}]}' > "${STUB_DIR}/repos"
    printf '%s' '[{"id":7,"type":"gogs","config":{"content_type":"json","url":"http://argocd-server.argocd.svc/api/webhook"},"events":["push"]}]' > "${STUB_DIR}/hooks"
    cat > "${STUB_DIR}/bin/kubectl" <<'STUB'
#!/usr/bin/env bash
case "$*" in
    "-n forgejo get deploy "*)
        [[ -f "${STUB_DIR}/no-forgejo" ]] && exit 1
        ;;
    "-n forgejo exec "*)
        case "$*" in
            *"repos/search"*) cat "${STUB_DIR}/repos" ;;
            *"/hooks/7/tests"*)
                echo x >> "${STUB_DIR}/posts"
                printf '\n%s\n' "$(cat "${STUB_DIR}/test-code" 2>/dev/null || echo 204)"
                exit 0
                ;;
            *"/hooks"*) cat "${STUB_DIR}/hooks" ;;
        esac
        printf '\n200\n'
        ;;
    "-n argocd logs "*)
        n="$( { cat "${STUB_DIR}/posts" 2>/dev/null || true; } | wc -l | tr -d ' ')"
        cat "${STUB_DIR}/argo-log.${n}" 2>/dev/null || cat "${STUB_DIR}/argo-log" 2>/dev/null
        if grep -qx 10 "${STUB_DIR}/sleeps" 2>/dev/null; then cat "${STUB_DIR}/argo-log.late" 2>/dev/null; fi
        ;;
    "-n forgejo logs "*)
        cat "${STUB_DIR}/forgejo-log" 2>/dev/null
        ;;
esac
exit 0
STUB
    cat > "${STUB_DIR}/bin/date" <<'STUB'
#!/usr/bin/env bash
if [[ "$*" == "-u +%Y-%m-%dT%H:%M:%SZ" ]]; then
    n="$(cat "${STUB_DIR}/clock" 2>/dev/null || echo 0)"
    n=$((n + 1))
    echo "${n}" > "${STUB_DIR}/clock"
    printf '2026-01-01T00:00:%02dZ\n' "${n}"
    exit 0
fi
exec /bin/date "$@"
STUB
    cat > "${STUB_DIR}/bin/sleep" <<'STUB'
#!/bin/sh
echo "$*" >> "${STUB_DIR}/sleeps"
exit 0
STUB
    chmod +x "${STUB_DIR}/bin/kubectl" "${STUB_DIR}/bin/date" "${STUB_DIR}/bin/sleep"
    export STUB_DIR
    export PATH="${STUB_DIR}/bin:${PATH}"
}

# Test deliveries the script has fired.
posts() { { cat "${STUB_DIR}/posts" 2>/dev/null || true; } | wc -l | tr -d ' '; }

# Forget what an earlier run in the same test did.
reset_stub() { rm -f "${STUB_DIR}/posts" "${STUB_DIR}/sleeps" "${STUB_DIR}/clock"; }

PUSH_EVENT='time="x" level=info msg="Received push event repo: http://f/dfe-admin/deploy, revision: main, touchedHead: true"'

@test "an Argo that logs the push event on the first delivery passes clean" {
    echo "${PUSH_EVENT}" > "${STUB_DIR}/argo-log"
    run bash "${SMOKE}"
    [ "$status" -eq 0 ]
    [[ "${output}" == *"carries the Argo webhook (hook 7)"* ]]
    [[ "${output}" == *"[PASS] Argo accepted the push event on attempt 1 of 3, "*"s after the test delivery"* ]]
    [[ "${output}" != *"[WARN]"* ]]
    [[ "${output}" == *"0 warned"* ]]
    [ "$(posts)" -eq 1 ]
}

@test "a push event on attempt 2 passes as a WARN carrying the evidence of the miss" {
    echo 'level=info msg="Webhook processing failed: boom"' > "${STUB_DIR}/argo-log.1"
    echo "${PUSH_EVENT}" > "${STUB_DIR}/argo-log.2"
    echo 'level=error msg="webhook delivery to argocd failed: context deadline exceeded"' > "${STUB_DIR}/forgejo-log"
    run env DFE_WEBHOOK_WAIT=2 bash "${SMOKE}"
    [ "$status" -eq 0 ]
    [[ "${output}" == *"[WARN] Argo logged the push event on attempt 2 of 3, "*"after 1 missed"* ]]
    [[ "${output}" != *"[PASS] Argo accepted"* ]]
    [[ "${output}" == *"attempt 1 of 3: no push event within 2s"* ]]
    # The miss prints as it happens and again under the WARN, indented, with both ends' lines.
    [ "$(grep -c 'Webhook processing failed: boom' <<<"${output}")" -eq 2 ]
    [[ "${output}" == *"      miss 1, since 2026-01-01T00:00:01Z:"* ]]
    [[ "${output}" == *"      "*"webhook delivery to argocd failed"* ]]
    [[ "${output}" != *"miss 2"* ]]
    [[ "${output}" == *"1 warned"* ]]
    [ "$(posts)" -eq 2 ]
}

@test "a push event on the last attempt is still a WARN, naming both misses" {
    echo "${PUSH_EVENT}" > "${STUB_DIR}/argo-log.3"
    run env DFE_WEBHOOK_WAIT=2 bash "${SMOKE}"
    [ "$status" -eq 0 ]
    [[ "${output}" == *"[WARN] Argo logged the push event on attempt 3 of 3, "*"after 2 missed"* ]]
    [[ "${output}" == *"miss 1, since 2026-01-01T00:00:01Z:"* ]]
    [[ "${output}" == *"miss 2, since 2026-01-01T00:00:02Z:"* ]]
    [ "$(posts)" -eq 3 ]
}

@test "a miss on every attempt fails, waits the grace and reads the logs again from the first attempt" {
    echo 'level=info msg="Webhook processing failed: boom"' > "${STUB_DIR}/argo-log"
    echo 'level=warning msg="Queue is full, discarding webhook payload"' > "${STUB_DIR}/argo-log.late"
    run env DFE_WEBHOOK_WAIT=2 bash "${SMOKE}"
    [ "$status" -ne 0 ]
    [ "$(posts)" -eq 3 ]
    grep -qx 10 "${STUB_DIR}/sleeps"
    [[ "${output}" == *"[FAIL] no push event was logged within 2s of any of 3 test deliveries"* ]]
    [[ "${output}" == *"a delivery lost or late"* ]]
    [[ "${output}" == *"a wrong hook"* ]]
    [[ "${output}" == *"a wrong route to argocd-server"* ]]
    [[ "${output}" == *"a wrong webhook.gogs.secret"* ]]
    [[ "${output}" == *"The log lines above tell them apart"* ]]
    [[ "${output}" != *"[WARN]"* ]]
    # Each of the 3 misses prints evidence from its own since-time, the re-read from the first.
    [ "$(grep -c 'argocd-server log .* since 2026-01-01T00:00:01Z' <<<"${output}")" -eq 2 ]
    [ "$(grep -c 'argocd-server log .* since 2026-01-01T00:00:02Z' <<<"${output}")" -eq 1 ]
    [ "$(grep -c 'argocd-server log .* since 2026-01-01T00:00:03Z' <<<"${output}")" -eq 1 ]
    # A line that only lands after the grace shows up in the re-read and nowhere before it.
    [ "$(grep -c 'discarding webhook payload' <<<"${output}")" -eq 1 ]
    [[ "${output}" == *"waiting 10s for a late delivery"*"discarding webhook payload"*"[FAIL]"* ]]
}

@test "a miss prints both ends' webhook log lines" {
    echo 'level=info msg="HMAC mismatch on webhook"' > "${STUB_DIR}/argo-log"
    echo 'level=error msg="Delivery: Post http://argocd-server/api/webhook: context deadline exceeded"' > "${STUB_DIR}/forgejo-log"
    run env DFE_WEBHOOK_WAIT=2 bash "${SMOKE}"
    [ "$status" -ne 0 ]
    [[ "${output}" == *"argocd-server log"* ]]
    [[ "${output}" == *"HMAC mismatch on webhook"* ]]
    [[ "${output}" == *"forgejo/dfe-forgejo log"* ]]
    [[ "${output}" == *"context deadline exceeded"* ]]
}

@test "the evidence catches Argo's rejection, restart and queue-full lines" {
    local line
    for line in \
        'Gogs webhook HMAC verification failed' \
        'Webhook processing failed: signature mismatch' \
        'gogs secret modified. restarting' \
        'Queue is full, discarding webhook payload' \
        'discarding the payload'; do
        reset_stub
        echo "level=info msg=\"${line}\"" > "${STUB_DIR}/argo-log"
        run env DFE_WEBHOOK_ATTEMPTS=1 DFE_WEBHOOK_WAIT=2 bash "${SMOKE}"
        [ "$status" -ne 0 ]
        [[ "${output}" == *"${line}"* ]]
    done
}

@test "DFE_WEBHOOK_ATTEMPTS sets how many test deliveries a miss is given" {
    local n
    for n in 1 2 4; do
        reset_stub
        run env DFE_WEBHOOK_ATTEMPTS="${n}" DFE_WEBHOOK_WAIT=2 bash "${SMOKE}"
        [ "$status" -ne 0 ]
        [ "$(posts)" -eq "${n}" ]
        [[ "${output}" == *"any of ${n} test deliveries"* ]]
    done
}

@test "DFE_WEBHOOK_GRACE sets the wait before the last read" {
    run env DFE_WEBHOOK_ATTEMPTS=1 DFE_WEBHOOK_WAIT=2 DFE_WEBHOOK_GRACE=7 bash "${SMOKE}"
    [ "$status" -ne 0 ]
    grep -qx 7 "${STUB_DIR}/sleeps"
    [[ "${output}" == *"waiting 7s for a late delivery"* ]]
}

@test "a repo with no Argo hook fails" {
    echo '[]' > "${STUB_DIR}/hooks"
    run bash "${SMOKE}"
    [ "$status" -ne 0 ]
    [[ "${output}" == *"no Argo webhook"* ]]
}

@test "a hook on some other URL is not the Argo hook" {
    echo '[{"id":7,"type":"gogs","config":{"url":"http://elsewhere/notify"}}]' > "${STUB_DIR}/hooks"
    run bash "${SMOKE}"
    [ "$status" -ne 0 ]
    [[ "${output}" == *"no Argo webhook"* ]]
}

@test "a test delivery Forgejo refuses fails on the first attempt with no retry and no grace" {
    local code
    for code in 500 404 ''; do
        reset_stub
        printf '%s' "${code}" > "${STUB_DIR}/test-code"
        run bash "${SMOKE}"
        [ "$status" -ne 0 ]
        [[ "${output}" == *"[FAIL] Forgejo refused the test delivery on attempt 1 of 3 (HTTP ${code:-none})"* ]]
        [[ "${output}" != *"waiting"* ]]
        [ "$(posts)" -eq 1 ]
        [ ! -f "${STUB_DIR}/sleeps" ]
    done
}

@test "no repository at all fails" {
    echo '{"ok":true,"data":[]}' > "${STUB_DIR}/repos"
    run bash "${SMOKE}"
    [ "$status" -ne 0 ]
    [[ "${output}" == *"lists no repository"* ]]
}

@test "a deploy with no bundled Forgejo skips and says so" {
    : > "${STUB_DIR}/no-forgejo"
    run bash "${SMOKE}"
    [ "$status" -eq 0 ]
    [[ "${output}" == *"SKIP"* ]]
}
