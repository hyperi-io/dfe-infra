#  Project:      dfe-infra
#  File:         test_push_tls.py
#  Purpose:      The direct transport's Push hop runs TLS at both ends.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""inClusterTls.grpc turns the Push listeners and every sender that dials them together.

Needs `helm` on PATH.
"""

from urllib.parse import urlsplit

import pytest
import yaml

from _gate import CLOUDS, configmap_files, effective_env, golden, render_app

LISTENERS = {
    "dfe-archiver": "DFE_ARCHIVER_GRPC__",
    "dfe-loader": "DFE_LOADER_GRPC__",
    "dfe-transform-elastic": "DFE_TRANSFORM_ELASTIC_SOURCE__",
    "dfe-transform-vector": "DFE_TRANSFORM_VECTOR_SOURCE__",
    "dfe-transform-vrl": "DFE_TRANSFORM_VRL_SOURCE__",
}
SENDERS = {
    "dfe-receiver": "DFE_RECEIVER_LOADER__GRPC_TLS__",
    "dfe-transform-elastic": "DFE_TRANSFORM_ELASTIC_SINK__ENDPOINT_TLS__",
    "dfe-transform-vector": "DFE_TRANSFORM_VECTOR_SINK__ENDPOINT_TLS__",
    "dfe-transform-vrl": "DFE_TRANSFORM_VRL_SINK__ENDPOINT_TLS__",
}
ALL_PLAIN = {
    "inClusterTls": {"grpc": False, "otlp": False, "engine": False, "hyperdx": False}
}
GRPC_PLAIN = {"inClusterTls": {"grpc": False}}
GRPC_ALONE = {"inClusterTls": {**ALL_PLAIN["inClusterTls"], "grpc": True}}


def _of(docs: list[dict], kind: str) -> list[dict]:
    return [d for d in docs if d["kind"] == kind]


def _files(docs: list[dict], app: str) -> set[str]:
    """The /etc/dfe-tls files the app's container sees, from the Secret its Certificate writes."""
    pod = _of(docs, "Deployment")[0]["spec"]["template"]["spec"]
    (secret,) = [v["secret"] for v in pod["volumes"] if v["name"] == "dfe-tls"]
    assert secret["secretName"] == _of(docs, "Certificate")[0]["spec"]["secretName"]
    (mount,) = [
        m["mountPath"]
        for m in pod["containers"][0]["volumeMounts"]
        if m["name"] == "dfe-tls"
    ]
    items = secret.get("items") or [
        {"path": f} for f in ("ca.crt", "tls.crt", "tls.key")
    ]
    return {f"{mount}/{item['path']}" for item in items}


@pytest.mark.parametrize("cell", [(p, c) for p in ("slim", "mesh") for c in CLOUDS])
@pytest.mark.parametrize("app", sorted({*LISTENERS, *SENDERS}))
def test_each_end_reads_files_its_certificate_mounts(app: str, cell: tuple) -> None:
    docs = golden(app, *cell)
    env, files = effective_env(docs, f"Deployment/{app}"), _files(docs, app)
    assert not [n for n in env if "ALLOW_INSECURE_TRANSPORT" in n and env[n] == "true"]
    if listener := LISTENERS.get(app):
        assert env[f"{listener}LISTEN_TLS__PROFILE"] == "cnsa2"
        assert env[f"{listener}LISTEN_TLS__CERT_FILE"] in files
        assert env[f"{listener}LISTEN_TLS__KEY_FILE"] in files
    if sender := SENDERS.get(app):
        assert env[f"{sender}TRUST"] == "bundle"
        assert env[f"{sender}CA_PATHS"] in files


@pytest.mark.parametrize("profile", ["slim", "mesh"])
def test_the_receiver_sees_no_key_only_the_ca_it_checks_the_loader_with(
    profile: str,
) -> None:
    docs = golden("dfe-receiver", profile, "local")
    assert _files(docs, "dfe-receiver") == {"/etc/dfe-tls/ca.crt"}


@pytest.mark.parametrize("profile", ["single", "scale"])
def test_the_receiver_waits_for_the_kafka_ca_to_be_copied(profile: str) -> None:
    (deployment,) = _of(golden("dfe-receiver", profile, "local"), "Deployment")
    volumes = deployment["spec"]["template"]["spec"]["volumes"]
    (ca,) = [v for v in volumes if v["name"] == "dfe-kafka-ca"]
    assert ca["secret"]["secretName"] == "dfe-kafka-ca"
    assert not ca["secret"].get("optional")


@pytest.mark.parametrize("app", sorted(SENDERS))
def test_slim_senders_dial_a_name_on_the_loader_certificate(app: str) -> None:
    (config,) = [
        yaml.safe_load(next(iter(configmap_files(d).values())))
        for d in _of(golden(app, "slim", "local"), "ConfigMap")
        if d["metadata"]["name"] == f"{app}-config"
    ]
    dialled = config["loader"]["address"] if app == "dfe-receiver" else ""
    endpoint = f"https://{dialled}" if dialled else config["sink"]["endpoint"]
    (cert,) = _of(golden("dfe-loader", "slim", "local"), "Certificate")
    assert urlsplit(endpoint).scheme == "https"
    assert urlsplit(endpoint).hostname in cert["spec"]["dnsNames"]


@pytest.mark.parametrize("infra", [ALL_PLAIN, GRPC_PLAIN], ids=["every-hop", "grpc"])
@pytest.mark.parametrize("app", sorted({*LISTENERS, *SENDERS, "dfe-engine"}))
def test_the_switch_off_leaves_no_end_on_tls(app: str, infra: dict) -> None:
    docs = render_app(app, "mesh", "local", infra=infra)
    env = effective_env(docs, f"Deployment/{app}")
    assert not [n for n in env if "GRPC_TLS" in n or "LISTEN_TLS" in n]
    assert not [n for n in env if "ENDPOINT_TLS" in n or "DIRECT_TLS_CA" in n]
    # The other hops may still need one.
    assert infra is GRPC_PLAIN or not _of(docs, "Certificate")
    assert not _of(docs, "BackendTLSPolicy")
    if listener := LISTENERS.get(app):
        assert env[f"{listener}ALLOW_INSECURE_TRANSPORT"] == "true"


def _endpoint(docs: list[dict], app: str) -> str:
    """The address the app dials: its config file's, unless its environment names one."""
    (config,) = [
        yaml.safe_load(next(iter(configmap_files(d).values())))
        for d in _of(docs, "ConfigMap")
        if d["metadata"]["name"] == f"{app}-config"
    ]
    name = SENDERS[app].removesuffix("_TLS__")
    env = effective_env(docs, f"Deployment/{app}")
    return env.get(name, config["sink"]["endpoint"])


LOADER = {
    "slim": "dfe-loader:6000",
    "mesh": "dfe-loader-mesh.envoy-gateway-system.svc.cluster.local:6000",
}
ELSEWHERE = "https://loader.example.com:6000"


@pytest.mark.parametrize("profile", sorted(LOADER))
@pytest.mark.parametrize("app", sorted(set(SENDERS) - {"dfe-receiver"}))
def test_a_transform_dials_the_loader_as_the_switch_says(
    app: str, profile: str
) -> None:
    assert _endpoint(golden(app, profile, "local"), app) == f"https://{LOADER[profile]}"
    plain = f"http://{LOADER[profile]}"
    for overlay, wanted in (
        (None, plain),
        # What dfe-engine compiles with the switch off, and an instance's own loader.
        (plain, plain),
        (ELSEWHERE, ELSEWHERE),
    ):
        docs = render_app(
            app,
            profile,
            "local",
            infra=GRPC_PLAIN,
            overlay={"config": {"sink": {"endpoint": overlay}}} if overlay else None,
        )
        assert _endpoint(docs, app) == wanted


@pytest.mark.parametrize(("profile", "certificates"), [("mesh", 1), ("scale", 0)])
def test_the_push_hop_alone_gives_the_engine_a_certificate(
    profile: str, certificates: int
) -> None:
    """On the bus no Push listener runs, so the engine has no endpoint to verify."""
    docs = render_app("dfe-engine", profile, "local", infra=GRPC_ALONE)
    env = effective_env(docs, "Deployment/dfe-engine")
    assert len(_of(docs, "Certificate")) == certificates
    assert ("DFE_ENGINE_DIRECT_TLS_CA" in env) == bool(certificates)


@pytest.mark.parametrize("app", sorted({*LISTENERS, *SENDERS}))
def test_the_mesh_proxy_verifies_each_pool_but_the_receivers(app: str) -> None:
    """The edge gateway dials the receiver's Service over HTTP, so no policy may cover it."""
    policies = _of(golden(app, "mesh", "local"), "BackendTLSPolicy")
    assert len(policies) == (app in LISTENERS)
