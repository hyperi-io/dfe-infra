#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_kafka_single_listeners.py
#  Purpose:      Hold the single-tier broker's unauthenticated listeners to
#                loopback, so a pod on the network reaches the SASL listeners only.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The single tier's listener binds, as the kafka chart renders them.

Apache Kafka's KRaft controller listener is PLAINTEXT and the broker has no
authorizer on it, so a bind to every interface lets any pod that can route to
the broker read the quorum. The broker is the only voter, so the controller
listener binds 127.0.0.1 and `controller.quorum.voters` dials `localhost`.

Redpanda's admin API, HTTP Proxy and Schema Registry take no credential either,
nor does its RPC port. A lone broker needs them on loopback alone, so the start
script binds them there. A cluster's brokers bind every interface whatever the
operator's chart is told, so there each HTTP port asks for a login.

    python3 -m pytest scripts/tests/test_kafka_single_listeners.py -q

Needs `helm` on PATH.
"""

import json
import subprocess
from functools import cache
from pathlib import Path

import pytest
import yaml

from _charts import chart_dir

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
VALUES = REPO_ROOT / "argocd" / "values"

# The hosts a listener reaches only from inside its own pod.
LOOPBACK = {"127.0.0.1", "localhost", "[::1]"}

# kafka.tls turns the SASL_SSL listener on, as the single profile does.
TLS = ("kafka.tls.bootstrapServers=dfe-kafka.dfe-local.svc.cluster.local:9093",)

BROKER_TLS = [pytest.param((), id="plain"), pytest.param(TLS, id="tls")]


@cache
def single(provider: str, sets: tuple[str, ...]) -> tuple[dict, ...]:
    """The single-tier objects for one provider, from the chart's own defaults."""
    cmd = [
        "helm",
        "template",
        "kafka",
        str(chart_dir("kafka")),
        "--set",
        "kafka.mode=single",
        "--set",
        f"kafka.provider={provider}",
        "--set",
        "kafka.redpanda.acceptLicense=true",
        "--set",
        "appNamespace=dfe-local",
    ]
    for s in sets:
        cmd += ["--set", s]
    out = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return tuple(d for d in yaml.safe_load_all(out.stdout) if d)


def kafka_properties(sets: tuple[str, ...]) -> dict[str, str]:
    """The broker's server.properties template as a key -> value map."""
    (config,) = [d for d in single("strimzi", sets) if d["kind"] == "ConfigMap"]
    lines = config["data"]["server.properties.template"].splitlines()
    pairs = (
        line.partition("=")
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    )
    return {key: value for key, _, value in pairs}


def listeners(properties: dict[str, str]) -> dict[str, str]:
    """Each listener's name -> the host it binds, empty for every interface."""
    bound = {}
    for entry in properties["listeners"].split(","):
        name, _, address = entry.partition("://")
        host, _, _port = address.rpartition(":")
        bound[name] = host
    return bound


@pytest.mark.parametrize("sets", BROKER_TLS)
def test_the_controller_listener_binds_loopback(sets: tuple[str, ...]) -> None:
    properties = kafka_properties(sets)
    assert listeners(properties)["CONTROLLER"] == "127.0.0.1", properties["listeners"]
    assert properties["controller.quorum.voters"] == "1@localhost:9094"


@pytest.mark.parametrize("sets", BROKER_TLS)
def test_only_sasl_listeners_bind_beyond_loopback(sets: tuple[str, ...]) -> None:
    """A PLAINTEXT or SSL listener on a reachable interface is a door with no login."""
    properties = kafka_properties(sets)
    protocols = dict(
        pair.split(":")
        for pair in properties["listener.security.protocol.map"].split(",")
    )
    reachable = {
        name: protocols[name]
        for name, host in listeners(properties).items()
        if host not in LOOPBACK
    }
    assert reachable, properties["listeners"]
    assert all(protocol.startswith("SASL_") for protocol in reachable.values()), (
        reachable
    )
    # A listener named for TLS and mapped to plaintext would still take a login.
    assert all(protocols[name] == name for name in reachable), protocols


@pytest.mark.parametrize("provider", ["strimzi", "redpanda"])
@pytest.mark.parametrize(
    ("sets", "port", "protocol"),
    [
        pytest.param((), 9092, "SASL_PLAINTEXT", id="plain"),
        pytest.param(TLS, 9093, "SASL_SSL", id="tls"),
    ],
)
def test_the_broker_serves_clients_on_one_port(
    provider: str, sets: tuple[str, ...], port: int, protocol: str
) -> None:
    """With kafka.tls set, nothing answers in plaintext beside the TLS listener."""
    docs = single(provider, sets)
    (service,) = [d for d in docs if d["kind"] == "Service"]
    assert [p["port"] for p in service["spec"]["ports"]] == [port]
    (statefulset,) = [d for d in docs if d["kind"] == "StatefulSet"]
    (container,) = statefulset["spec"]["template"]["spec"]["containers"]
    assert [p["containerPort"] for p in container["ports"]] == [port]
    assert container["readinessProbe"]["tcpSocket"]["port"] == port
    if provider == "redpanda":
        apis = [
            json.loads(line.split("'")[1])
            for line in container["args"][0].splitlines()
            if "kafka_api '" in line
        ]
        named = [[(one["name"], one["port"]) for one in api] for api in apis]
        assert named == [[(protocol, port)], [(protocol, port)]]
        # rpk turns TLS on in a line of its own, whatever the listener is called.
        tls = [
            json.loads(line.split("'")[1])
            for line in container["args"][0].splitlines()
            if "kafka_api_tls '" in line
        ]
        on = [[(one["name"], one["enabled"]) for one in entry] for entry in tls]
        assert on == ([[(protocol, True)]] if sets else []), tls
    else:
        properties = kafka_properties(sets)
        assert set(listeners(properties)) == {protocol, "CONTROLLER"}
        assert properties["inter.broker.listener.name"] == protocol


@pytest.mark.parametrize(
    ("sets", "names"), [((), ["plain", "tls"]), (TLS, ["tls"])], ids=["plain", "tls"]
)
def test_strimzi_drops_its_plain_listener_with_a_ca(
    sets: tuple[str, ...], names: list[str]
) -> None:
    docs = single("strimzi", ("kafka.mode=cluster", *sets))
    (kafka,) = [d for d in docs if d["kind"] == "Kafka"]
    served = kafka["spec"]["kafka"]["listeners"]
    assert [one["name"] for one in served] == names
    assert {one["name"]: one["tls"] for one in served}["tls"] is True


def test_a_redpanda_cluster_serves_clients_over_tls_with_a_ca() -> None:
    docs = single("redpanda", ("kafka.mode=cluster", *TLS))
    (cluster,) = [d for d in docs if d["kind"] == "Redpanda"]
    assert (
        cluster["spec"]["clusterSpec"]["listeners"]["kafka"]["tls"]["enabled"] is True
    )


@pytest.mark.parametrize("sets", BROKER_TLS)
def test_only_redpandas_client_listener_leaves_loopback(sets: tuple[str, ...]) -> None:
    """Unset, the image binds each of these to every interface with no login."""
    (statefulset,) = [d for d in single("redpanda", sets) if d["kind"] == "StatefulSet"]
    script = statefulset["spec"]["template"]["spec"]["containers"][0]["args"][0]
    bound = {}
    for line in script.splitlines():
        words = line.split(maxsplit=5)
        if words[:4] == ["rpk", "redpanda", "config", "set"] and "address" in line:
            value = json.loads(line.split("'")[1])
            (one,) = value if isinstance(value, list) else [value]
            bound[words[4]] = (one["address"], one["port"])
    del bound["redpanda.kafka_api"], bound["redpanda.advertised_kafka_api"]
    assert bound == {
        "redpanda.admin": ("127.0.0.1", 9644),
        "pandaproxy.pandaproxy_api": ("127.0.0.1", 8082),
        "schema_registry.schema_registry_api": ("127.0.0.1", 8081),
        "redpanda.rpc_server": ("127.0.0.1", 33145),
    }


@pytest.mark.parametrize("sets", BROKER_TLS)
def test_every_redpanda_cluster_port_asks_for_a_login(sets: tuple[str, ...]) -> None:
    """A disabled listener is still bound by the broker, so off isn't enough."""
    docs = single("redpanda", ("kafka.mode=cluster", *sets))
    (cluster,) = [d for d in docs if d["kind"] == "Redpanda"]
    spec = cluster["spec"]["clusterSpec"]
    assert spec["config"]["cluster"]["admin_api_require_auth"] is True
    assert spec["auth"]["sasl"]["enabled"] is True
    for name in ("http", "schemaRegistry"):
        assert spec["listeners"][name]["enabled"] is False
        assert spec["listeners"][name]["authenticationMethod"] == "http_basic"
    external = {
        name: listener["external"]["default"]["enabled"]
        for name, listener in spec["listeners"].items()
    }
    assert external == dict.fromkeys(
        ("admin", "http", "schemaRegistry", "kafka"), False
    )
