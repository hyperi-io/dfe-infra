#  Project:      dfe-infra
#  File:         test_otlp_tls.py
#  Purpose:      The collector's OTLP/gRPC port runs TLS at both ends.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""inClusterTls.otlp turns 4317 and every sender that dials it together.

Needs `helm` on PATH.
"""

import json
import subprocess

import pytest
import yaml

from _charts import REPO_ROOT
from _gate import effective_env, golden, render_app

VALUES = REPO_ROOT / "argocd" / "values"
COLLECTOR = "dfe-otel-collector-gateway.otel.svc.cluster.local"
GRPC_APPS = (
    "dfe-archiver",
    "dfe-fetcher",
    "dfe-loader",
    "dfe-receiver",
    "dfe-transform-elastic",
    "dfe-transform-vector",
    "dfe-transform-vrl",
)
OFF = {"inClusterTls": {"otlp": False}}
ELSEWHERE = "http://otlp.example.com:4317"


@pytest.mark.parametrize(
    ("infra", "endpoint", "trusts"),
    [
        (None, f"https://{COLLECTOR}:4317", True),
        (OFF, f"http://{COLLECTOR}:4317", False),
        ({"telemetry": {"hyperdxEndpoint": "otlp.example.com:4317"}}, ELSEWHERE, False),
        ({"otel": {"endpoint": ELSEWHERE}}, ELSEWHERE, False),
    ],
)
@pytest.mark.parametrize("app", GRPC_APPS)
def test_an_app_trusts_the_in_cluster_ca_only_where_it_dials_our_collector(
    app: str, infra: dict | None, endpoint: str, trusts: bool
) -> None:
    """scalo rejects a tls section beside an http:// endpoint, so the two move together."""
    cell = ("single", "local")
    docs = render_app(app, *cell, infra=infra) if infra else golden(app, *cell)
    env = effective_env(docs, f"Deployment/{app}")
    prefix = app.upper().replace("-", "_")
    trust = {
        f"{prefix}_{section}__TLS__CA_PATHS": "/etc/dfe-tls/ca.crt"
        for section in ("METRICS__OTEL", "OTEL_TRACING")
    }
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == endpoint
    assert {n: env[n] for n in trust if n in env} == (trust if trusts else {})
    assert len([d for d in docs if d["kind"] == "Certificate"]) == trusts


def _collector(*sets: str) -> list[dict]:
    """The collector chart as Argo renders it, with every sender it has turned on."""
    gnmic = ("gnmic.enabled=true", "gnmic.targets.sw1.address=192.0.2.1")
    cmd = ["helm", "template", "dfe-otel-collector", "--namespace", "otel"]
    cmd += [str(REPO_ROOT / "helm" / "charts" / "otel-collector")]
    cmd += ["-f", str(VALUES / "common.yaml")]
    for item in (*gnmic, *sets):
        cmd += ["--set", item]
    done = subprocess.run(cmd, capture_output=True, encoding="utf-8", check=True)
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def _configs(docs: list[dict]) -> dict[str, dict]:
    return {
        name: yaml.safe_load(text)
        for d in docs
        if d["kind"] == "ConfigMap"
        for name, text in d["data"].items()
    }


def test_the_collector_serves_a_certificate_its_agents_verify() -> None:
    docs = _collector()
    configs = _configs(docs)
    (cert,) = [d for d in docs if d["kind"] == "Certificate"]
    assert COLLECTOR in cert["spec"]["dnsNames"]
    grpc = configs["gateway-config.yaml"]["receivers"]["otlp"]["protocols"]["grpc"]
    assert (grpc["tls"]["cert_file"], grpc["tls"]["min_version"]) == (
        "/etc/otel-tls/tls.crt",
        "1.3",
    )
    agent = configs["daemonset-config.yaml"]["exporters"]["otlp/gateway"]
    assert agent["endpoint"].rsplit(":", 1)[0] in cert["spec"]["dnsNames"]
    assert agent["tls"]["ca_file"] == "/etc/otel-tls/ca.crt"
    gnmic = configs["gnmic.yaml"]["outputs"]["otel-collector"]
    assert gnmic["endpoint"].rsplit(":", 1)[0] in cert["spec"]["dnsNames"]
    assert gnmic["tls"] == {"ca-file": "/etc/otel-tls/ca.crt"}


FLAVOUR = "clusterTelemetry.providerLogs"
SENDERS = {
    "aws": (
        f"{FLAVOUR}.flavour=aws",
        f"{FLAVOUR}.aws.region=us-west-2",
        f"{FLAVOUR}.aws.eksAuditLogGroup=/aws/eks/example/cluster",
    ),
    "rancher": (f"{FLAVOUR}.flavour=rancher",),
}


@pytest.mark.parametrize("flavour", sorted(SENDERS))
def test_every_pod_mounts_the_ca_its_config_names(flavour: str) -> None:
    """The gateway, the node agent, gnmic and the provider's own log reader."""
    docs = _collector(*SENDERS[flavour])
    configs = {
        d["metadata"]["name"]: d["data"] for d in docs if d["kind"] == "ConfigMap"
    }
    (cert,) = [d for d in docs if d["kind"] == "Certificate"]
    named = {}
    for doc in docs:
        if doc["kind"] not in ("Deployment", "DaemonSet"):
            continue
        pod = doc["spec"]["template"]["spec"]
        text = json.dumps(
            [
                configs[v["configMap"]["name"]]
                for v in pod["volumes"]
                if v.get("configMap", {}).get("name") in configs
            ]
        )
        if "/etc/otel-tls/" not in text:
            continue
        holding = [
            v["name"]
            for v in pod["volumes"]
            if (v.get("secret") or {}).get("secretName") == cert["spec"]["secretName"]
        ]
        mounts = {
            m["mountPath"]
            for c in pod["containers"]
            for m in c["volumeMounts"]
            if m["name"] in holding
        }
        named[doc["metadata"]["name"]] = mounts
    assert len(named) == 4, sorted(named)
    assert set(map(frozenset, named.values())) == {frozenset({"/etc/otel-tls"})}, named
    # An unverified sender would never notice a lost mount.
    senders = [
        tree["exporters"]["otlp/gateway"]["tls"]
        for tree in _configs(docs).values()
        if "otlp/gateway" in tree.get("exporters", {})
    ]
    assert len(senders) == 2, senders
    assert {tls.get("ca_file") for tls in senders} == {"/etc/otel-tls/ca.crt"}


def test_the_switch_off_leaves_no_end_on_tls() -> None:
    docs = _collector("inClusterTls.otlp=false", "inClusterTls.hyperdx=false")
    assert "otel-tls" not in json.dumps(docs)
    assert not [d for d in docs if d["kind"] == "Certificate"]
    agent = _configs(docs)["daemonset-config.yaml"]["exporters"]["otlp/gateway"]
    assert agent["tls"] == {"insecure": True}


@pytest.mark.parametrize(
    ("sets", "insecure"), [((), False), (("exporters.hyperdx.insecure=true",), True)]
)
def test_the_hyperdx_exporter_is_plaintext_only_when_asked(
    sets: tuple[str, ...], insecure: bool
) -> None:
    on = ("exporters.hyperdx.enabled=true", "exporters.hyperdx.endpoint=x:4317")
    gateway = _configs(_collector(*on, *sets))["gateway-config.yaml"]
    assert gateway["exporters"]["otlp/hyperdx"]["tls"] == {"insecure": insecure}


def test_the_agents_dial_the_port_the_gateway_service_serves() -> None:
    configs = _configs(_collector("gateway.service.grpcPort=14317"))
    ends = {
        name: tree["exporters"]["otlp/gateway"]["endpoint"]
        for name, tree in configs.items()
        if "otlp/gateway" in tree.get("exporters", {})
    }
    assert ends
    assert {end.rsplit(":", 1)[1] for end in ends.values()} == {"14317"}, ends


def test_the_collectors_token_goes_to_https_operator_ports_alone() -> None:
    gateway = _configs(_collector())["gateway-config.yaml"]
    jobs = {
        j["scheme"]: j
        for j in gateway["receivers"]["prometheus"]["config"]["scrape_configs"]
        if j["job_name"].startswith("platform-components")
    }
    port = "__meta_kubernetes_endpoint_port_name"
    picks = {
        scheme: [
            r["action"]
            for r in job["relabel_configs"]
            if r["source_labels"] == [port] and r["regex"] == "https"
        ]
        for scheme, job in jobs.items()
    }
    assert picks == {"https": ["keep"], "http": ["drop"]}
    assert "authorization" in jobs["https"]
    assert "authorization" not in jobs["http"]
