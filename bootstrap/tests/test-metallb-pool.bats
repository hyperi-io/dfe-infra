#!/usr/bin/env bats
# MetalLB hands out no address it holds no pool for, so on a bare on-prem
# cluster this template is the whole difference between the gateway and the
# receiver holding their published addresses and both sitting Pending.
# Addresses here are TEST-NET-1 (RFC 5737), never an estate value.

setup() {
    REPO_ROOT="$(cd "$(dirname "${BATS_TEST_FILENAME}")/../.." && pwd)"
    TPL="${REPO_ROOT}/bootstrap/templates/metallb-pool.yaml.tpl"
    RENDER="${REPO_ROOT}/bootstrap/render_env.py"
    export DFE_GATEWAY_IP="192.0.2.10"
    export DFE_RECEIVER_IP="192.0.2.11"
}

@test "both front-door addresses render as single-address /32 entries" {
    run python3 "${RENDER}" < "${TPL}"
    [ "$status" -eq 0 ]
    [[ "$output" == *'"192.0.2.10/32"'* ]]
    [[ "$output" == *'"192.0.2.11/32"'* ]]
}

@test "the tunnel's address joins the pool only where the deployment names one" {
    run env DFE_TUNNEL_POOL_ENTRY='- "192.0.2.12/32"' python3 "${RENDER}" < "${TPL}"
    [ "$status" -eq 0 ]
    [[ "$output" == *$'"192.0.2.11/32"\n    - "192.0.2.12/32"\n'* ]]
    run env DFE_TUNNEL_POOL_ENTRY="" python3 "${RENDER}" < "${TPL}"
    [ "$status" -eq 0 ]
    [ "$(grep -c '/32"' <<<"$output")" -eq 2 ]
    grep -qF 'export DFE_TUNNEL_POOL_ENTRY="${DFE_TUNNEL_ADDRESS:+- \"${DFE_TUNNEL_ADDRESS}/32\"}"' \
        "${REPO_ROOT}/bootstrap/bootstrap.sh"
}

@test "nothing is left unsubstituted" {
    run python3 "${RENDER}" < "${TPL}"
    [ "$status" -eq 0 ]
    [[ ! "$output" == *'${'* ]]
}

@test "the pool and its advertisement render into metallb-system" {
    run python3 "${RENDER}" < "${TPL}"
    [ "$status" -eq 0 ]
    [[ "$output" == *"kind: IPAddressPool"* ]]
    [[ "$output" == *"kind: L2Advertisement"* ]]
    [[ "$(grep -c 'namespace: metallb-system' <<<"$output")" -eq 2 ]]
}

@test "the addresses are only handed to a Service that asks for them" {
    run python3 "${RENDER}" < "${TPL}"
    [ "$status" -eq 0 ]
    [[ "$output" == *"autoAssign: false"* ]]
}

@test "the advertisement names the pool it advertises" {
    run python3 "${RENDER}" < "${TPL}"
    [ "$status" -eq 0 ]
    [[ "$output" == *"ipAddressPools:"* ]]
    [[ "$(grep -c 'dfe-front-door' <<<"$output")" -eq 3 ]]
}

@test "an unset address renders a bare /32, which is why bootstrap.sh guards" {
    run env DFE_GATEWAY_IP="" DFE_RECEIVER_IP="192.0.2.11" python3 "${RENDER}" < "${TPL}"
    [ "$status" -eq 0 ]
    [[ "$output" == *'"/32"'* ]]
}
