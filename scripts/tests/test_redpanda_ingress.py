#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_redpanda_ingress.py
#  Purpose:      Prove who reaches the Redpanda operator's brokers, and on which port.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Who can open a connection to a Redpanda broker.

Policies are additive, so each case is judged over every ingress policy that selects the
broker, the way the CNI does it.
"""

import pytest
import yaml
from test_keeper_ingress import REPO_ROOT, render_policies, selects

from _charts import chart_dir

ACCESS = yaml.safe_load(
    (chart_dir("network-policies") / "values.yaml").read_text(encoding="utf-8")
)["redpandaAccess"]
# The labels Redpanda operator 26.2.8 writes on a broker pod.
BROKER = {
    "app.kubernetes.io/name": "redpanda",
    "app.kubernetes.io/component": "redpanda-statefulset",
    "cluster.redpanda.com/broker": "true",
}
STRIMZI_BROKER = {"app.kubernetes.io/name": "kafka", "strimzi.io/kind": "Kafka"}
KAFKA, ADMIN, RPC = 9093, 9644, 33145
# The schema registry and the HTTP proxy, which the brokers bind and nothing calls, and a port nothing binds.
UNUSED = (8081, 8082, 12345)


def admits(
    broker: dict[str, str],
    port: int,
    namespace: str,
    labels: dict[str, str] | None = None,
    *sets: str,
) -> bool:
    """Whether any policy selecting this broker admits the source on the port."""
    source = {"kubernetes.io/metadata.name": namespace}
    for doc in render_policies(*sets):
        spec = doc["spec"]
        if (
            doc["metadata"]["namespace"] != ACCESS["namespace"]
            or "Ingress" not in spec["policyTypes"]
            or not selects(spec["podSelector"], broker)
        ):
            continue
        for rule in spec.get("ingress") or []:
            if "ports" in rule and port not in {p["port"] for p in rule["ports"]}:
                continue
            for peer in rule["from"]:
                in_namespace = (
                    selects(peer["namespaceSelector"], source)
                    if "namespaceSelector" in peer
                    else namespace == ACCESS["namespace"]
                )
                if in_namespace and selects(peer.get("podSelector", {}), labels or {}):
                    return True
    return False


@pytest.mark.parametrize(
    ("namespace", "labels", "ports"),
    [
        ("dfe-local", None, {KAFKA}),
        ("otel", None, {KAFKA}),
        ("kafka", None, {KAFKA}),
        ("redpanda-operator", None, {KAFKA, ADMIN}),
        ("strimzi", BROKER, {KAFKA, ADMIN, RPC}),
        # Another pod in the brokers' own namespace, such as Strimzi's operator.
        ("strimzi", None, set()),
        # A pod with the brokers' label in another namespace.
        ("dfe-local", BROKER, {KAFKA}),
        ("envoy-gateway-system", None, set()),
        ("clickhouse", None, set()),
        ("cnpg", None, set()),
        ("default", None, set()),
    ],
)
def test_each_source_reaches_only_its_own_broker_ports(
    namespace: str, labels: dict[str, str] | None, ports: set[int]
) -> None:
    reached = {
        p for p in (KAFKA, ADMIN, RPC, *UNUSED) if admits(BROKER, p, namespace, labels)
    }
    assert reached == ports


def test_a_strimzi_broker_keeps_the_data_namespace_policy() -> None:
    assert admits(STRIMZI_BROKER, KAFKA, "dfe-local")
    assert admits(STRIMZI_BROKER, KAFKA, "clickhouse")


def test_without_the_block_the_brokers_go_back_under_the_data_namespace_policy() -> (
    None
):
    assert admits(BROKER, RPC, "dfe-local", None, "redpandaAccess=null")


@pytest.mark.parametrize(
    ("app", "namespace"),
    [("kafbat", ACCESS["uiNamespace"]), ("kafka", ACCESS["namespace"])],
)
def test_the_policy_names_the_namespaces_the_appset_deploys_to(
    app: str, namespace: str
) -> None:
    appset = REPO_ROOT / "argocd" / "appsets" / "layer2-data.yaml"
    entry = f"- app: {app}\n                  namespace: {namespace}\n"
    assert entry in appset.read_text(encoding="utf-8")
