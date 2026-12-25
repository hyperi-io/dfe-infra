#!/usr/bin/env bats
# bootstrap.sh's dfe_resync_forgejo: a Synced Forgejo Application is asked for one sync,
# so its setup Job reads a changed sizing seed. kubectl is a stub. No cluster is involved.

setup() {
    REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../.." && pwd)"
    export CALLS="${BATS_TEST_TMPDIR}/calls"
    DRIVER="${BATS_TEST_TMPDIR}/resync.sh"
    {
        echo 'set -euo pipefail'
        cat <<'STUB'
kubectl() {
    case "$*" in
        *"-o name"*) [[ -z "${DOWN:-}" ]] || return 1; printf '%s\n' ${APPS} ;;
        *jsonpath*) printf '%s' "${STATE}" ;;
        *) echo "$*" >> "${CALLS}" ;;
    esac
}
STUB
        sed -n '/^dfe_resync_forgejo() {$/,/^}$/p' "${REPO_ROOT}/bootstrap/bootstrap.sh"
        echo 'dfe_resync_forgejo'
    } > "${DRIVER}"
    export APPS="application.argoproj.io/dfe-engine application.argoproj.io/forgejo-one"
    touch "${CALLS}"
}

@test "a Synced Forgejo is asked for one sync and no other Application is" {
    export STATE=Synced
    run bash "${DRIVER}"
    [ "$status" -eq 0 ]
    [ "$(wc -l < "${CALLS}")" -eq 1 ]
    grep -qF 'patch application.argoproj.io/forgejo-one --type merge -p {"operation":' "${CALLS}"
}

@test "one that is out of sync or already syncing is left to it" {
    export STATE
    for STATE in OutOfSync 'Synced{"sync":{}}' ''; do
        run bash "${DRIVER}"
        [ "$status" -eq 0 ]
    done
    [ ! -s "${CALLS}" ]
}

@test "Applications that can't be listed stop the run" {
    export STATE=Synced DOWN=1
    run bash "${DRIVER}"
    [ "$status" -ne 0 ]
}

@test "a first bootstrap with no Forgejo Application yet asks for nothing" {
    export APPS="" STATE=Synced
    run bash "${DRIVER}"
    [ "$status" -eq 0 ]
    [ ! -s "${CALLS}" ]
}
