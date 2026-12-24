#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_otel_kafka_scrape.py
#  Purpose:      Prove the collector's kafka_metrics receiver dials a managed
#                broker with TLS, its provider's mechanism and one entry per broker.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The gateway's kafka_metrics receiver against each kind of broker.

    python3 -m pytest scripts/tests/test_otel_kafka_scrape.py

Needs `helm` on PATH.
"""

import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "helm" / "charts" / "otel-collector"
BROKERS = "b-1.x.example.invalid:9096,b-2.x.example.invalid:9096"
TLS_LISTENER = "dfe-kafka-kafka-bootstrap.strimzi.svc.cluster.local:9093"


def render(template: str, *sets: str) -> dict:
    cmd = ["helm", "template", "oc", str(CHART), "--show-only", template]
    cmd += ["--set", "clusterTelemetry.kafka.enabled=true"]
    for item in sets:
        cmd += ["--set", item]
    out = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert out.returncode == 0, f"helm template failed for {sets}:\n{out.stderr}"
    (doc,) = [doc for doc in yaml.safe_load_all(out.stdout) if doc]
    return doc


def kafka_metrics(*sets: str) -> dict:
    configmap = render("templates/configmap.yaml", *sets)
    return yaml.safe_load(configmap["data"]["gateway-config.yaml"])["receivers"][
        "kafka_metrics"
    ]


def managed(provider: str, *extra: str) -> dict:
    return kafka_metrics(
        "kafka.mode=external",
        f"kafka.external.provider={provider}",
        f"kafka.bootstrapServers={BROKERS.replace(',', '\\,')}",
        *extra,
    )


@pytest.mark.parametrize(
    ("provider", "mechanism"),
    [
        ("msk", "SCRAM-SHA-512"),
        ("redpanda-cloud", "SCRAM-SHA-512"),
        ("confluent-cloud", "PLAIN"),
    ],
)
def test_a_managed_broker_gets_tls_its_mechanism_and_each_broker(
    provider: str, mechanism: str
) -> None:
    receiver = managed(provider)
    assert receiver["brokers"] == BROKERS.split(",")
    assert receiver["tls"] == {}
    assert list(receiver["auth"]) == ["sasl"]
    assert receiver["auth"]["sasl"]["mechanism"] == mechanism
    # Named, it is a floor as well, and Redpanda serves no ListOffsets as new as 3.6's.
    assert "protocol_version" not in receiver


def test_the_shipped_broker_stays_plaintext_scram() -> None:
    receiver = kafka_metrics()
    assert receiver["brokers"] == ["dfe-kafka.strimzi.svc.cluster.local:9092"]
    assert "tls" not in receiver
    assert receiver["auth"]["sasl"]["mechanism"] == "SCRAM-SHA-512"


def test_the_in_cluster_tls_listener_is_dialled_and_verified_against_its_ca() -> None:
    receiver = kafka_metrics(f"kafka.tls.bootstrapServers={TLS_LISTENER}")
    assert receiver["brokers"] == [TLS_LISTENER]
    assert receiver["tls"] == {"ca_file": "/etc/dfe-kafka-ca/ca.crt"}
    assert receiver["auth"]["sasl"]["mechanism"] == "SCRAM-SHA-512"
    gateway = render(
        "templates/gateway-deployment.yaml",
        f"kafka.tls.bootstrapServers={TLS_LISTENER}",
    )
    pod = gateway["spec"]["template"]["spec"]
    (mount,) = [
        m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "kafka-ca"
    ]
    (volume,) = [v for v in pod["volumes"] if v["name"] == "kafka-ca"]
    assert mount["mountPath"] == "/etc/dfe-kafka-ca"
    assert volume["secret"] == {"secretName": "dfe-kafka-ca"}


def test_a_managed_broker_ignores_the_in_cluster_tls_listener() -> None:
    receiver = managed("msk", f"kafka.tls.bootstrapServers={TLS_LISTENER}")
    assert receiver["brokers"] == BROKERS.split(",")
    assert receiver["tls"] == {}
    gateway = render(
        "templates/gateway-deployment.yaml",
        "kafka.mode=external",
        "kafka.external.provider=msk",
        f"kafka.tls.bootstrapServers={TLS_LISTENER}",
    )
    volumes = gateway["spec"]["template"]["spec"]["volumes"]
    assert "kafka-ca" not in [v["name"] for v in volumes]


def test_an_explicit_mechanism_beats_the_provider_table() -> None:
    assert (
        managed("msk", "clusterTelemetry.kafka.sasl.mechanism=SCRAM-SHA-256")["auth"][
            "sasl"
        ]["mechanism"]
        == "SCRAM-SHA-256"
    )


def test_a_self_run_tls_listener_asks_for_tls() -> None:
    assert kafka_metrics("clusterTelemetry.kafka.tls.enabled=true")["tls"] == {}


def test_tls_without_sasl_renders_no_auth_block() -> None:
    receiver = kafka_metrics(
        "clusterTelemetry.kafka.tls.enabled=true",
        "clusterTelemetry.kafka.sasl.enabled=false",
    )
    assert receiver["tls"] == {}
    assert "auth" not in receiver


def test_an_unknown_provider_fails_the_render() -> None:
    cmd = [
        "helm",
        "template",
        "oc",
        str(CHART),
        "--set",
        "clusterTelemetry.kafka.enabled=true",
    ]
    cmd += ["--set", "kafka.mode=external", "--set", "kafka.external.provider=nope"]
    out = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert out.returncode != 0
    assert "unknown provider" in out.stderr
