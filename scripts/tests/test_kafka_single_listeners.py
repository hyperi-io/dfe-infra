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

Redpanda's admin API takes no credential either, and the start script's rpk
calls reach it on loopback, so the script binds it there.

    python3 -m pytest scripts/tests/test_kafka_single_listeners.py -q

Needs `helm` on PATH.
"""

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
        "--show-only",
        "templates/kafka-single.yaml",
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


@pytest.mark.parametrize("sets", BROKER_TLS)
def test_the_redpanda_admin_api_binds_loopback(sets: tuple[str, ...]) -> None:
    (statefulset,) = [d for d in single("redpanda", sets) if d["kind"] == "StatefulSet"]
    script = statefulset["spec"]["template"]["spec"]["containers"][0]["args"][0]
    admin = [
        line for line in script.splitlines() if "config set redpanda.admin " in line
    ]
    assert len(admin) == 1, "the start script leaves the admin API on the image default"
    assert '"address":"127.0.0.1","port":9644' in admin[0], admin[0]
