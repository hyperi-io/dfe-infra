#  Project:      dfe-infra
#  File:         acceptance/edgestream/pods.py
#  Purpose:      Put a tunnel's identity in a Secret so several culvert pods can
#                serve it, and find which pod holds each client.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""edgestream.pods -- several culvert pods serving one identity.

One pod's culvert mints the identity and issues the clients. Pods sharing an
identity hold no CA key, so they can do neither.
"""

import json
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence

from kubectl_cli import kubectl_json

from acceptance.edge.steps import kubectl
from acceptance.edgestream import hub, overlay, steps

SECRET = "acceptance-culvert-pki"
PKI = "/etc/vpn/pki"
CRL = "crl.pem"
PEERS = "wg-peers.conf"
# culvert rejects an empty peers file and keeps its last good one, so a comment lists nobody.
NOBODY = "# no clients\n"
# The key culvert reads each file under, and where the pod that minted it keeps it.
IDENTITY = {
    "ca.crt": f"{PKI}/ca.crt",
    "server.crt": f"{PKI}/issued/server.crt",
    "server.key": f"{PKI}/private/server.key",
    "tc.key": f"{PKI}/tc.key",
    CRL: f"{PKI}/{CRL}",
    "wg.key": f"{PKI}/wireguard/server_private.key",
}
ALLOCATIONS = f"{PKI}/wireguard/allocations.json"
# Set on a pod that reads its WireGuard clients from the Secret.
SHARED_PEERS_ENV = "CULVERT_SECRETS_WG_PEERS_PATH"
# A dial lands on a pod at random, so with two pods ten miss one time in 1,024.
DIALS = 10
PEERS_TIMEOUT = 120


def every(verdicts: Iterable[tuple[bool, str]]) -> tuple[bool, str]:
    """Return whether every verdict held, with all their details."""
    done = list(verdicts)
    return all(held for held, _ in done), "; ".join(detail for _, detail in done)


# --- the identity -----------------------------------------------------------------


def identity(kube: list[str], pod: str) -> dict[str, str]:
    """Return the identity *pod* minted, by the key each file takes in the Secret."""
    return {key: steps.in_pod(kube, pod, "cat", path) for key, path in IDENTITY.items()}


def peer_blocks(allocations: str, allowed: str) -> dict[str, str]:
    """Return each WireGuard client's block of the shared peers file, by client name.

    Args:
        allocations: culvert's own map of client name to tunnel address.
        allowed: What `wg show wg0 allowed-ips` printed, a public key and its address a line.
    """
    names = {
        address.split("/")[0]: name for name, address in json.loads(allocations).items()
    }
    blocks = {}
    for line in allowed.splitlines():
        key, address = line.split()[:2]
        name = names.get(address.split("/")[0])
        if name:
            peer = f"PublicKey = {key}\nAllowedIPs = {address}\n"
            blocks[name] = f"# {name}\n[Peer]\n{peer}"
    return blocks


def live_blocks(kube: list[str], pod: str) -> dict[str, str]:
    """Return `peer_blocks` for the clients *pod* serves."""
    return peer_blocks(
        steps.in_pod(kube, pod, "cat", ALLOCATIONS),
        steps.in_pod(kube, pod, "wg", "show", "wg0", "allowed-ips"),
    )


def secret(files: Mapping[str, str]) -> dict:
    """Return the Secret's manifest, marked so Reloader never restarts the pods over it."""
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": SECRET,
            "namespace": steps.NAMESPACE,
            "annotations": {"reloader.stakater.com/ignore": "true"},
        },
        "stringData": dict(files),
    }


def write_secret(kube: list[str], files: Mapping[str, str]) -> None:
    """Create or replace the Secret, its keys on kubectl's stdin.

    Raises:
        SuiteError: The cluster refused it.
    """
    apply = ["apply", "--server-side", "--field-manager=dfe-acceptance"]
    apply += ["--force-conflicts", "-f", "-"]
    code, _, err = kubectl(kube, *apply, stdin=json.dumps(secret(files)))
    if code:
        raise steps.SuiteError(f"the shared identity: {hub.last_line(err)}")


# --- the pods ---------------------------------------------------------------------


def serving(kube: list[str]) -> tuple[dict[str, int], str]:
    """Return the pods on the shared identity, or none and what the rollout still waits on.

    Each comes with how often its containers have restarted, because one that did keeps its name.
    """
    listing = ["-n", steps.NAMESPACE, "get", "pods", "-l", steps.SELECTOR]
    _, doc, _ = kubectl_json(kube, *listing)
    found = {}
    for item in doc.get("items") or []:
        name = item["metadata"]["name"]
        if not steps.ready_pod({"items": [item]}):
            return {}, f"{name} is not Ready, or is going"
        read = ["-n", steps.NAMESPACE, "exec", name, "--", "printenv", SHARED_PEERS_ENV]
        if kubectl(kube, *read)[0]:
            return {}, f"{name} serves an identity of its own"
        started = item["status"].get("containerStatuses") or []
        found[name] = sum(one.get("restartCount", 0) for one in started)
    return found, "" if found else "no culvert pod runs"


def held_on(listing: str) -> dict[str, str]:
    """Return the pod holding each client, from what `dfe-ops bastion peers` printed."""
    rows = [line.split() for line in listing.splitlines()]
    return {row[0]: row[-1] for row in rows[1:] if len(row) > 2}


def holders(kube: list[str]) -> dict[str, str]:
    """Return the pod holding each client.

    Raises:
        SuiteError: `dfe-ops bastion peers` failed.
    """
    argv = [sys.executable, str(steps.DFE_OPS), "bastion", "peers", *kube[1:]]
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=PEERS_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise steps.SuiteError(f"dfe-ops bastion peers: {exc}") from exc
    if done.returncode:
        raise steps.SuiteError(hub.last_line(done.stderr))
    return held_on(done.stderr)


def connected(tunnel: steps.Tunnel, one: hub.Appliance) -> tuple[bool, str]:
    """Whether one appliance dialled and reaches the receiver.

    No pod lists a WireGuard client as seen until the client has sent something.
    """
    up, detail = steps.dialed(tunnel, (one,))
    if not up:
        return False, detail

    def check() -> str:
        reached = one.connects(tunnel.receiver, overlay.HTTP_PORT)
        return "" if reached else f"{one.name} dialled and can't reach the receiver"

    problem = steps.wait_until(check, steps.DIAL_DEADLINE)
    return not problem, problem or detail


def apart(
    kube: list[str], tunnel: steps.Tunnel, pair: Sequence[hub.Appliance]
) -> tuple[bool, str]:
    """Whether two appliances sit on different pods, redialling the second until they do."""
    placed = ""
    for dials in range(1, DIALS + 1):
        if dials > 1:
            pair[1].restart()
        # One at a time: each pod hands out OpenVPN addresses of its own, so two clients can match.
        up, detail = every(connected(tunnel, one) for one in pair)
        if not up:
            return False, detail
        held = holders(kube)
        where = {one.name: held.get(one.name, "") for one in pair}
        placed = ", ".join(
            f"{name} on {pod or 'no pod'}" for name, pod in where.items()
        )
        if all(where.values()) and len(set(where.values())) == len(pair):
            return True, f"{placed}, on dial {dials}"
    return False, f"never on two pods in {DIALS} dials: {placed}"
