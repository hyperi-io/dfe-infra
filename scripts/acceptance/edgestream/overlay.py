#  Project:      dfe-infra
#  File:         acceptance/edgestream/overlay.py
#  Purpose:      The deploy-repo files the suite writes to give an appliance its
#                VPN and both of the receiver's listeners.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""edgestream.overlay -- the tunnel's and the receiver's values files, as the run needs them."""

from collections.abc import Mapping, Sequence

from ruamel.yaml.comments import CommentedMap, CommentedSeq

from acceptance.deploy_repo import DeployRepoError, edited, listed, under

TUNNEL = "values/culvert-default-values.yaml"
RECEIVER = "values/dfe-receiver-default-values.yaml"
HTTP_PORT, GRPC_PORT = 8080, 6000
SENT_TO = (HTTP_PORT, GRPC_PORT)


def tunnel(original: str | None) -> str:
    """Return the tunnel's values file, its clients reaching both of the receiver's listeners.

    A deployment with no tunnel gets one for the run, on a CA culvert mints itself.
    """

    def change(doc: CommentedMap) -> None:
        if original is None:
            doc["deploy"] = CommentedMap(service="culvert", instance="default")
            doc["pki"] = CommentedMap(mode="local")
        ports = listed(TUNNEL, under(TUNNEL, doc, "ingest"), "ports")
        have = {int(entry["port"]) for entry in ports}
        for port in SENT_TO:
            if port not in have:
                ports.append(CommentedMap(port=port, protocol="TCP"))
        # An empty list opens every port, and one that names some has to name these too.
        named = (doc.get("routes") or {}).get("allowedPorts")
        if named:
            wanted = [f"{port}/tcp" for port in SENT_TO]
            named.extend(port for port in wanted if port not in named)

    return edited(TUNNEL, original, change)


def shared(text: str, secret: str, pods: int) -> str:
    """Return the tunnel's values file for *pods* pods serving the identity in *secret*."""

    def change(doc: CommentedMap) -> None:
        doc["keda"] = CommentedMap(
            enabled=True, minReplicaCount=pods, maxReplicaCount=pods
        )
        doc["pki"] = CommentedMap(
            mode="external", existingSecret=secret, sharedWireguard=True
        )
        # Under Local a layer 2 load balancer sends every client to one node's pods.
        doc.setdefault("exposure", CommentedMap())["externalTrafficPolicy"] = "Cluster"

    return edited(TUNNEL, text, change)


def receiver(original: str | None, serving: Sequence[Mapping]) -> str:
    """Return the receiver's values file, with its Vector listener open beside HTTP.

    Args:
        original: The file as the deploy repo holds it.
        serving: The live Service's ports. Helm replaces a list, so a file that
            names no listeners has to restate every one the receiver has.

    Raises:
        DeployRepoError: The deploy repo holds no receiver, or one with no Vector listener.
    """
    if original is None:
        raise DeployRepoError(f"the deploy repo holds no {RECEIVER} to change")

    def change(doc: CommentedMap) -> None:
        listeners = doc.get("listeners") or CommentedSeq(
            CommentedMap(
                name=port["name"],
                port=port["port"],
                protocol=port.get("protocol", "TCP"),
                exposed=False,
            )
            for port in serving
        )
        missing = set(SENT_TO) - {int(entry["port"]) for entry in listeners}
        if missing:
            raise DeployRepoError(
                f"the receiver has no listener on {', '.join(map(str, sorted(missing)))}"
            )
        for entry in listeners:
            if int(entry["port"]) in SENT_TO:
                entry["exposed"] = True
        doc["listeners"] = listeners

    return edited(RECEIVER, original, change)
