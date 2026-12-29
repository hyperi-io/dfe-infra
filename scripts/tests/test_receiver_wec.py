#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_receiver_wec.py
#  Purpose:      Hold dfe-receiver's Windows event listeners to the door, the
#                certificate and the store a deployer gives them.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The Windows event listeners, off by default and refused where they would lose events.

dfe-engine compiles ``config.wec`` into the receiver's overlay from the credentials
that sign Windows hosts in, so each case carries what it writes.

    python3 -m pytest scripts/tests/test_receiver_wec.py -q
"""

import base64
import json
from pathlib import Path

import pytest

from _gate import PROFILES
from _weave import contract, render_app, weave

SENDERS = ["198.51.100.0/24"]
TLS = "/etc/dfe-receiver-wec-tls"
ON_FILE = {"dfe.hyperi.io/wec_store": "file"}
ONE_POD = {"replicaCount": 1, "keda": {"minReplicaCount": 1, "maxReplicaCount": 1}}
BUS = ("single", "scale")


def _wec(*ports: int, store: str | None = "kafka", **config: object) -> dict:
    """What dfe-engine compiles for a listener on each of *ports*, and the store it names."""
    listeners = [
        {"bind_address": f"0.0.0.0:{port}", "identities": []} for port in ports
    ]
    wec: dict = {"enabled": True, "listeners": listeners}
    if store is not None:
        wec["bookmarks"] = {"store": store}
    return {"config": {"wec": wec, **config}}


def _named(docs: list[dict], kind: str, name: str) -> dict | None:
    return next(
        (d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name), None
    )


def _pod(docs: list[dict]) -> dict:
    deployment = _named(docs, "Deployment", "dfe-receiver")
    assert deployment is not None
    return deployment["spec"]["template"]["spec"]


@pytest.fixture
def wec_contract(tmp_path: Path) -> Path:
    """The receiver's contract with the listeners' ports and their files' path."""
    body = json.loads(contract("dfe-receiver").read_text(encoding="utf-8"))
    on = {"kind": "equals", "path": "config.wec.enabled", "value": "true"}
    held = {p["name"] for p in body["extra_ports"]}
    for name, port in (("wec", 5986), ("wec-certificate", 5987)):
        if name not in held:
            entry = {
                "name": name,
                "port": port,
                "protocol": "TCP",
                "public": True,
                "when": on,
            }
            body["extra_ports"].append(entry)
    if "wec" not in {p["name"] for p in body["writable_paths"]}:
        gate = {"kind": "equals", "path": "config.wec.bookmarks.store", "value": "file"}
        body["writable_paths"].append(
            {
                "name": "wec",
                "path": WEC_PATH,
                "size": "1Gi",
                "persistent": True,
                "when": gate,
            }
        )
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(body), encoding="utf-8", newline="\n")
    return path


@pytest.mark.parametrize("cloud", ["aws", "local"])
@pytest.mark.parametrize(
    ("overlay", "infra", "ports"),
    [
        ({}, {"wec": {"allow": SENDERS}}, None),
        (_wec(5986), None, None),
        (_wec(5986), {"wec": {"allow": SENDERS}}, [5986]),
        (_wec(5987), {"wec": {"allow": SENDERS}}, [5987]),
        (_wec(5986, 5987), {"wec": {"allow": SENDERS}}, [5986, 5987]),
    ],
    ids=["off", "no senders named", "kerberos", "certificate", "both"],
)
def test_only_the_ports_in_use_open_and_only_to_named_senders(
    wec_contract, cloud, overlay, infra, ports
) -> None:
    group = {"allow": ["203.0.113.0/24"], "door": "loadbalancer"}
    general = {"exposure": {"groups": {"ingest": group}}}
    docs = render_app(
        "dfe-receiver",
        "single",
        cloud,
        overlay=overlay,
        infra={**general, **(infra or {})},
        contract=wec_contract,
    )

    door = _named(docs, "Service", "dfe-receiver-wec")
    policy = _named(docs, "NetworkPolicy", "dfe-receiver-wec")
    if ports is None:
        assert door is None
        assert policy is None
    else:
        assert door is not None
        assert policy is not None
        assert door["spec"]["type"] == "LoadBalancer"
        assert door["spec"]["loadBalancerSourceRanges"] == SENDERS
        assert [
            (p["port"], p["targetPort"], p["protocol"]) for p in door["spec"]["ports"]
        ] == [(port, port, "TCP") for port in ports]
        deployment = _named(docs, "Deployment", "dfe-receiver")
        assert deployment is not None
        pods = deployment["spec"]["selector"]["matchLabels"]
        assert door["spec"]["selector"] == pods
        assert policy["spec"]["podSelector"]["matchLabels"] == pods
        assert door["spec"]["externalTrafficPolicy"] == "Local"
        admitted = [{"protocol": "TCP", "port": port} for port in ports]
        senders = [{"ipBlock": {"cidr": cidr}} for cidr in SENDERS]
        # An NLB checks its targets' health from its own addresses.
        rule = {"ports": admitted, **({} if cloud == "aws" else {"from": senders})}
        assert policy["spec"]["ingress"] == [rule]
    shared = _named(docs, "Service", "dfe-receiver-public")
    assert shared is not None
    assert not {5986, 5987} & {p["port"] for p in shared["spec"]["ports"]}
    ingest = _named(docs, "NetworkPolicy", "dfe-receiver-ingest")
    assert ingest is not None
    assert "from" not in ingest["spec"]["ingress"][0]
    assert not {5986, 5987} & {p["port"] for p in ingest["spec"]["ingress"][0]["ports"]}


@pytest.mark.parametrize("profile", PROFILES)
def test_off_there_is_no_port_door_policy_or_claim(wec_contract, profile) -> None:
    docs = render_app(
        "dfe-receiver",
        profile,
        "local",
        overlay={},
        infra={"wec": {"allow": SENDERS}},
        contract=wec_contract,
    )

    assert _named(docs, "Service", "dfe-receiver-wec") is None
    assert _named(docs, "NetworkPolicy", "dfe-receiver-wec") is None
    assert not [d for d in docs if d["kind"] == "PersistentVolumeClaim"]
    ports = _pod(docs)["containers"][0]["ports"]
    assert not {5986, 5987} & {p["containerPort"] for p in ports}
    env = _named(docs, "ConfigMap", "dfe-receiver-env")
    assert env is not None
    queue = env["data"].get("DFE_RECEIVER_DLQ_ENABLED")
    assert queue == (None if profile in BUS else "false")


@pytest.mark.parametrize(
    ("allow", "fence"),
    [(SENDERS, "listed"), ([*SENDERS, "::/0"], "allow-all")],
)
def test_its_door_takes_its_own_annotations_and_marks_an_open_list(
    wec_contract, allow, fence
) -> None:
    cert = "service.beta.kubernetes.io/aws-load-balancer-ssl-cert"
    general = {"groups": {"ingest": {"allow": SENDERS}}, "public": {}}
    general["public"] = {"annotations": {cert: "arn:aws:acm:acme"}}
    docs = render_app(
        "dfe-receiver",
        "single",
        "aws",
        overlay=_wec(5986),
        infra={
            "exposure": general,
            "wec": {"allow": allow, "annotations": {"acme.example/team": "wec"}},
        },
        contract=wec_contract,
    )

    shared = _named(docs, "Service", "dfe-receiver-public")
    door = _named(docs, "Service", "dfe-receiver-wec")
    assert shared is not None
    assert door is not None
    assert cert in shared["metadata"]["annotations"]
    held = door["metadata"]["annotations"]
    assert cert not in held
    assert held["acme.example/team"] == "wec"
    assert held["dfe.hyperi.io/ingest-fence"] == fence
    assert held["service.beta.kubernetes.io/aws-load-balancer-type"] == "external"


@pytest.mark.parametrize("profile", PROFILES)
def test_the_certificate_and_the_file_set_are_mounted_and_neither_holds_the_pod(
    profile,
) -> None:
    pod = _pod(render_app("dfe-receiver", profile, "local", overlay={}))

    volumes = {v["name"]: v for v in pod["volumes"]}
    mounts = {m["name"]: m["mountPath"] for m in pod["containers"][0]["volumeMounts"]}
    assert volumes["wec-tls"]["secret"]["optional"] is True
    assert mounts["wec-tls"] == TLS
    assert mounts["fileset-wec"] == "/etc/dfe-receiver-wec"


@pytest.mark.parametrize("secret", ["", "acme-wec-tls"])
def test_the_engine_is_told_of_the_certificate_only_once_its_secret_is_named(
    secret,
) -> None:
    docs = render_app(
        "dfe-engine",
        "single",
        "local",
        overlay={},
        infra={"wec": {"tlsSecretName": secret}},
    )

    env = _named(docs, "ConfigMap", "dfe-engine-env")
    assert env is not None
    named = {
        k: v for k, v in env["data"].items() if k.startswith("DFE_ENGINE_INGEST_WEC_")
    }
    assert named == (
        {
            "DFE_ENGINE_INGEST_WEC_CERT_FILE": f"{TLS}/tls.crt",
            "DFE_ENGINE_INGEST_WEC_KEY_FILE": f"{TLS}/tls.key",
            "DFE_ENGINE_INGEST_WEC_KERBEROS_PORT": "5986",
            "DFE_ENGINE_INGEST_WEC_CERTIFICATE_PORT": "5987",
        }
        if secret
        else {}
    )


def test_the_receiver_mounts_the_secret_the_deployer_names() -> None:
    infra = {"wec": {"tlsSecretName": "acme-wec-tls"}}
    pod = _pod(render_app("dfe-receiver", "single", "local", overlay={}, infra=infra))

    secret = {v["name"]: v for v in pod["volumes"]}["wec-tls"]["secret"]
    assert secret["secretName"] == "acme-wec-tls"


@pytest.mark.parametrize("annotations", [{}, ON_FILE])
def test_the_annotation_tells_the_engine_the_store(annotations) -> None:
    docs = render_app(
        "dfe-engine",
        "single",
        "local",
        overlay={},
        infra={"wec": {"tlsSecretName": "acme-wec-tls"}},
        annotations=annotations,
    )

    env = _named(docs, "ConfigMap", "dfe-engine-env")
    assert env is not None
    told = env["data"].get("DFE_ENGINE_INGEST_WEC_STORE")
    assert told == ("file" if annotations else None)


WEC_PATH = "/var/lib/dfe-receiver/wec"
DLQ_PATH = "/var/spool/dfe/dlq"


def _claims_by_path(docs: list[dict]) -> dict[str, dict]:
    """The claim behind each path the receiver mounts one at."""
    pod = _pod(docs)
    held = {
        v["name"]: _named(
            docs, "PersistentVolumeClaim", v["persistentVolumeClaim"]["claimName"]
        )
        for v in pod["volumes"]
        if "persistentVolumeClaim" in v
    }
    return {
        m["mountPath"]: claim
        for m in pod["containers"][0]["volumeMounts"]
        if (claim := held.get(m["name"])) is not None
    }


@pytest.mark.parametrize("profile", BUS)
def test_with_kafka_neither_positions_nor_dead_letters_take_a_claim(
    wec_contract, profile
) -> None:
    docs = render_app(
        "dfe-receiver", profile, "local", overlay=_wec(5986), contract=wec_contract
    )

    assert _claims_by_path(docs) == {}
    assert not [d for d in docs if d["kind"] == "PersistentVolumeClaim"]


@pytest.mark.parametrize("profile", PROFILES)
def test_the_wec_file_overlay_keeps_positions_and_dead_letters_on_claims(
    wec_contract, profile
) -> None:
    docs = render_app(
        "dfe-receiver",
        profile,
        "local",
        overlay={**_wec(5986, store="file"), **ONE_POD},
        annotations=ON_FILE,
        contract=wec_contract,
    )

    deployment = _named(docs, "Deployment", "dfe-receiver")
    assert deployment is not None
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    claims = _claims_by_path(docs)
    assert set(claims) == {WEC_PATH, DLQ_PATH}
    sizes = {
        where: claim["spec"]["resources"]["requests"]["storage"]
        for where, claim in claims.items()
    }
    assert sizes == {WEC_PATH: "1Gi", DLQ_PATH: "2Gi"}
    for claim in claims.values():
        assert (
            claim["metadata"]["annotations"]["argocd.argoproj.io/sync-options"]
            == "Prune=false"
        )
    env = _named(docs, "ConfigMap", "dfe-receiver-env")
    assert env is not None
    assert env["data"].get("DFE_RECEIVER_DLQ_ENABLED", "true") == "true"
    mode = "kafka_only" if profile in BUS else "file_only"
    assert env["data"]["DFE_RECEIVER_DLQ_MODE"] == mode
    mounted = _named(docs, "ConfigMap", "dfe-receiver-config")
    assert mounted is not None
    config = base64.b64decode(mounted["binaryData"]["config.yaml"]).decode("utf-8")
    assert "store: file" in config


ON_WEC = _wec(5986, store="file")


def _off_claim(name: str, **path: object) -> dict:
    return {**ONE_POD, "writablePaths": {name: path}}


def _refused(profile: str, said: str, **options: object) -> None:
    with pytest.raises(weave().WeaveError, match=said):
        render_app("dfe-receiver", profile, "local", **options)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    ("overlay", "said"),
    [
        (ON_WEC, "may run"),
        ({}, "may run"),
        ({**ON_WEC, **ONE_POD, "replicaCount": 2}, "may run 2 replicas"),
        (
            {**ON_WEC, "keda": {"minReplicaCount": 3, "maxReplicaCount": 1}},
            "may run 3 replicas",
        ),
        (_off_claim("wec", enabled=False), "not on a claim"),
        (_off_claim("wec", persistence={"enabled": False}), "not on a claim"),
        (
            {**ON_WEC, **_off_claim("wec", persistence={"enabled": False})},
            "has no claim for it",
        ),
        ({**ON_WEC, **ONE_POD, "strategy": {"type": "RollingUpdate"}}, "not Recreate"),
    ],
    ids=[
        "KEDA's ceiling",
        "KEDA's ceiling with the listeners off",
        "replicaCount",
        "KEDA's floor",
        "path off",
        "claim off",
        "claim off with the listeners on",
        "rolling",
    ],
)
def test_expected_fail_the_file_store_needs_one_replica_and_a_claim(
    wec_contract, profile, overlay, said
) -> None:
    _refused(profile, said, overlay=overlay, annotations=ON_FILE, contract=wec_contract)


@pytest.mark.parametrize("profile", PROFILES)
def test_expected_fail_a_receiver_chart_with_no_bookmark_path(
    tmp_path, profile
) -> None:
    body = json.loads(contract("dfe-receiver").read_text(encoding="utf-8"))
    paths = [p for p in body["writable_paths"] if p["name"] != "wec"]
    old = tmp_path / "old.json"
    old.write_text(json.dumps({**body, "writable_paths": paths}), encoding="utf-8")
    _refused(
        profile,
        "has no claim for it",
        overlay={**ON_WEC, **ONE_POD},
        annotations=ON_FILE,
        contract=old,
    )


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("store", [None, "kafka"])
def test_expected_fail_a_kafka_store_needs_a_kafka(profile, store) -> None:
    render = {"overlay": {**_wec(5986, store=store), **ONE_POD}}
    if profile in BUS:
        render_app("dfe-receiver", profile, "local", **render)
        return
    _refused(profile, f"store {store or 'unset'}", **render)


@pytest.mark.parametrize(
    ("overlay", "infra", "annotations", "said"),
    [
        (_wec(5986, store="files"), {}, {}, "takes kafka or file"),
        ({}, {"store": "files"}, {}, "takes file, kafka or nothing"),
        (ON_WEC, {}, {}, 'is "file" and wec.store is ""'),
        ({}, {"store": "file"}, {}, "not on a claim"),
        ({**_wec(5986), **ONE_POD}, {}, ON_FILE, 'is "kafka" and wec.store is "file"'),
        (ONE_POD, {"store": "kafka"}, ON_FILE, "is on a claim and wec.store"),
    ],
    ids=[
        "misspelt in the config",
        "misspelt by hand",
        "config alone",
        "by hand alone",
        "annotation alone",
        "by hand over the annotation",
    ],
)
def test_expected_fail_two_sources_name_different_stores(
    wec_contract, overlay, infra, annotations, said
) -> None:
    _refused(
        "single",
        said,
        overlay=overlay,
        infra={"wec": infra},
        annotations=annotations,
        contract=wec_contract,
    )


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    ("overlay", "said"),
    [
        (_wec(store="file"), "none in config.wec.listeners"),
        (_wec(0, store="file"), "names no port"),
        (_wec(5986, store="file", routing={"dlq": {"enabled": False}}), "dlq.enabled"),
        (
            {**ON_WEC, **_off_claim("dlq", persistence={"enabled": False})},
            "dead letters in files",
        ),
    ],
    ids=["no listener", "no port", "queue off", "queue off its claim"],
)
def test_expected_fail_what_the_receiver_would_not_load_or_would_lose(
    wec_contract, profile, overlay, said
) -> None:
    files = {"dlq": {"mode": "file_only"}} if "dead letters" in said else {}
    _refused(
        profile,
        said,
        overlay={**overlay, **ONE_POD, **files},
        annotations=ON_FILE,
        contract=wec_contract,
    )


@pytest.mark.parametrize(
    "allow",
    [
        "203.0.113.0/24",
        ["203.0.113.7"],
        ["203.0.113.256/32"],
        ["203.0.113.0/33"],
        ["203.0.113/24"],
        ["2001:db8::/129"],
        [":/0"],
    ],
)
@pytest.mark.parametrize("door", ["wec", "ingest"])
def test_expected_fail_senders_that_are_not_a_list_of_ranges(allow, door) -> None:
    infra = {
        "wec": {"wec": {"allow": allow}},
        "ingest": {"exposure": {"groups": {"ingest": {"allow": allow}}}},
    }[door]
    _refused("single", "CIDR range", overlay=_wec(5986), infra=infra)


def test_an_ipv6_range_is_taken(wec_contract) -> None:
    render_app(
        "dfe-receiver",
        "single",
        "local",
        overlay=_wec(5986),
        infra={"wec": {"allow": ["2001:db8::/32", "::/0", "::1/128"]}},
        contract=wec_contract,
    )


def test_expected_fail_a_named_security_group_on_its_load_balancer() -> None:
    group = {"service.beta.kubernetes.io/aws-load-balancer-security-groups": "sg-1"}
    _refused("single", "security-groups", infra={"wec": {"annotations": group}})
