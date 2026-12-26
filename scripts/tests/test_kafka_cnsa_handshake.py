#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_kafka_cnsa_handshake.py
#  Purpose:      A cnsa2 client completes a TLS handshake against the 9093
#                certificate the kafka chart renders for each in-cluster broker.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The 9093 certificate against scalo-rs's cnsa2 TLS lists (#483).

scalo-rs offers only ECDSA P-384 and ML-DSA-87 signatures under ``cnsa2``, so a
broker presenting an RSA leaf fails the handshake with alert 40. Strimzi mints
RSA leaves whatever its cluster CA is, which is why every in-cluster broker
serves 9093 from the chart's own keypair. These tests mint a leaf to the
rendered Certificate's key type and names, serve it with ``openssl s_server``
and dial each name a client uses with the cnsa2 lists.
"""

import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from _expect import expect, standalone, summary
from _weave import render_data

# scalo-rs src/crypto.rs:111-113, the cnsa2 profile's groups and signature algorithms.
CNSA2_GROUPS = "MLKEM1024:SecP384r1MLKEM1024:secp384r1"
CNSA2_SIGALGS = "ecdsa_secp384r1_sha384:mldsa87"

# What a client dials, per cell: the bootstrap address and one broker's advertised address.
CELLS = {
    "scale": (
        "dfe-kafka-kafka-bootstrap.strimzi.svc.cluster.local",
        "dfe-kafka-dfe-kafka-pool-0.dfe-kafka-kafka-brokers.strimzi.svc",
    ),
    "single": (
        "dfe-kafka.strimzi.svc.cluster.local",
        "dfe-kafka-0.dfe-kafka.strimzi.svc",
    ),
}


def _openssl(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["openssl", *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _openssl_has_cnsa2() -> bool:
    found = re.search(r"OpenSSL (\d+)\.(\d+)", _openssl("version").stdout)
    return bool(found) and (int(found[1]), int(found[2])) >= (3, 5)


needs_cnsa2 = pytest.mark.skipif(
    not _openssl_has_cnsa2(), reason="needs OpenSSL 3.5+ for ML-KEM and ML-DSA"
)


def _certificate(profile: str) -> dict:
    with tempfile.TemporaryDirectory() as deploy:
        docs = render_data("kafka", profile, "aws", Path(deploy))
    (cert,) = [
        d
        for d in docs
        if d.get("kind") == "Certificate" and d["metadata"]["name"] == "dfe-kafka-tls"
    ]
    return cert["spec"]


def _mint(work: Path, spec: dict) -> None:
    """A P-384 CA like dfe-internal-ca, and a leaf with the spec's key and names."""
    key = spec["privateKey"]
    newkey = (
        ["-newkey", "ec", "-pkeyopt", f"ec_paramgen_curve:P-{key['size']}"]
        if key["algorithm"] == "ECDSA"
        else ["-newkey", f"rsa:{key['size']}"]
    )
    ca = _openssl(
        "req", "-x509", "-nodes", "-newkey", "ec",
        "-pkeyopt", "ec_paramgen_curve:P-384", "-sha384", "-days", "1",
        "-subj", "/CN=test-internal-ca",
        "-keyout", str(work / "ca.key"), "-out", str(work / "ca.crt"),
    )  # fmt: skip
    assert ca.returncode == 0, ca.stderr
    sans = ",".join(f"DNS:{name}" for name in spec["dnsNames"])
    leaf = _openssl(
        "req", "-x509", "-nodes", *newkey, "-sha384", "-days", "1",
        "-subj", "/CN=dfe-kafka", "-addext", f"subjectAltName={sans}",
        "-CA", str(work / "ca.crt"), "-CAkey", str(work / "ca.key"),
        "-keyout", str(work / "tls.key"), "-out", str(work / "tls.crt"),
    )  # fmt: skip
    assert leaf.returncode == 0, leaf.stderr


def _handshakes(work: Path, names: tuple[str, ...]) -> dict[str, str]:
    """Each name's s_client outcome against an s_server presenting the leaf."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [
            "openssl", "s_server", "-accept", f"127.0.0.1:{port}", "-naccept", str(len(names)),
            "-cert", str(work / "tls.crt"), "-key", str(work / "tls.key"), "-www",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )  # fmt: skip
    try:
        assert server.stdout is not None
        while "ACCEPT" not in server.stdout.readline():
            assert server.poll() is None, "s_server exited before it listened"
        outcomes = {}
        for name in names:
            client = _openssl(
                "s_client", "-connect", f"127.0.0.1:{port}", "-servername", name,
                "-groups", CNSA2_GROUPS, "-sigalgs", CNSA2_SIGALGS,
                "-CAfile", str(work / "ca.crt"), "-verify_hostname", name,
                "-verify_return_error", "-brief",
                stdin="",
            )  # fmt: skip
            ok = client.returncode == 0 and "Verification: OK" in client.stderr
            outcomes[name] = "ok" if ok else client.stderr.strip()[-300:]
        return outcomes
    finally:
        server.kill()
        server.wait(timeout=10)


@needs_cnsa2
@pytest.mark.parametrize("profile", sorted(CELLS))
def test_a_cnsa2_client_handshakes_with_the_rendered_certificate(profile: str) -> None:
    spec = _certificate(profile)
    with tempfile.TemporaryDirectory() as tmp:
        _mint(Path(tmp), spec)
        outcomes = _handshakes(Path(tmp), CELLS[profile])
    expect(
        f"{profile}: every address a client dials verifies under cnsa2",
        all(outcome == "ok" for outcome in outcomes.values()),
        f"got {outcomes}",
    )


@needs_cnsa2
def test_an_rsa_leaf_fails_the_cnsa2_handshake() -> None:
    """Strimzi's own leaf: RSA 2048 under any cluster CA."""
    spec = _certificate("scale") | {
        "privateKey": {"algorithm": "RSA", "size": 2048},
    }
    with tempfile.TemporaryDirectory() as tmp:
        _mint(Path(tmp), spec)
        outcomes = _handshakes(Path(tmp), CELLS["scale"][:1])
    expect(
        "scale: the server finds no cnsa2 signature for an RSA leaf (alert 40)",
        all("alert number 40" in outcome for outcome in outcomes.values()),
        f"got {outcomes}",
    )


def _java_options(profile: str) -> dict[str, dict[str, str]]:
    """Each Kafka JVM's system properties, by the object that sets them."""
    pools = {"kafka": {"controllerPool": {"enabled": True}}}
    with tempfile.TemporaryDirectory() as deploy:
        docs = render_data("kafka", profile, "aws", Path(deploy), extra_values=pools)
    found = {}
    for doc in docs:
        name = f"{doc['kind']}/{doc['metadata']['name']}"
        if doc["kind"] == "KafkaNodePool":
            options = doc["spec"].get("jvmOptions", {}).get("javaSystemProperties", [])
            found[name] = {o["name"]: o["value"] for o in options}
        elif doc["kind"] == "StatefulSet":
            (broker,) = doc["spec"]["template"]["spec"]["containers"]
            env = {e["name"]: e.get("value", "") for e in broker["env"]}
            options = env.get("KAFKA_OPTS", "").split()
            found[name] = dict(
                o.removeprefix("-D").split("=", 1)
                for o in options
                if o.startswith("-D")
            )
    return found


@pytest.mark.parametrize(("profile", "jvms"), [("scale", 2), ("single", 1)])
def test_every_kafka_jvm_names_the_hybrid_group_first(profile: str, jvms: int) -> None:
    """Java 25 leaves SecP384r1MLKEM1024 off by default, and has no MLKEM1024 for TLS."""
    found = _java_options(profile)
    java_has = [g for g in CNSA2_GROUPS.split(":") if g != "MLKEM1024"]
    expect(f"{profile}: {jvms} Kafka JVMs render", len(found) == jvms, sorted(found))
    for name, properties in found.items():
        expect(
            f"{profile}: {name} offers the cnsa2 groups Java has, in order",
            properties.get("jdk.tls.namedGroups") == ",".join(java_has),
            properties,
        )


def main() -> int:
    with standalone():
        test_every_kafka_jvm_names_the_hybrid_group_first("scale", 2)
        test_every_kafka_jvm_names_the_hybrid_group_first("single", 1)
        for profile in sorted(CELLS):
            test_a_cnsa2_client_handshakes_with_the_rendered_certificate(profile)
        test_an_rsa_leaf_fails_the_cnsa2_handshake()
        return summary()


if __name__ == "__main__":
    sys.exit(main())
