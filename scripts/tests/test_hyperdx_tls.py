#  Project:      dfe-infra
#  File:         test_hyperdx_tls.py
#  Purpose:      dfe-hyperdx's ports and everything that dials them run TLS together.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""inClusterTls.hyperdx turns dfe-hyperdx's two ports and each of their callers together.

Needs `helm` on PATH.
"""

import subprocess

import pytest
import yaml

from _charts import REPO_ROOT, chart_dir
from _gate import effective_env, golden, render_app
from _weave import weave

APP = "dfe-hyperdx"
PROBES = ("startupProbe", "livenessProbe", "readinessProbe")
CELL = ("single", "local")
OFF = {"inClusterTls": {"hyperdx": False}}
PROBES_OFF = {p: {"httpGet": {"scheme": "HTTP"}} for p in PROBES}


def _probe_schemes(docs: list[dict]) -> set[str]:
    (pod,) = [d for d in docs if d["kind"] == "Deployment"]
    (main,) = [
        c for c in pod["spec"]["template"]["spec"]["containers"] if c["name"] == APP
    ]
    return {main[p]["httpGet"].get("scheme", "HTTP") for p in PROBES}


def _scrape(*sets: str) -> tuple[dict, list[dict]]:
    """The collector's dfe-services job, and every document of its chart."""
    chart = REPO_ROOT / "helm" / "charts" / "otel-collector"
    common = REPO_ROOT / "argocd" / "values" / "common.yaml"
    cmd = ["helm", "template", "dfe-otel-collector", str(chart), "-f", str(common)]
    for item in sets:
        cmd += ["--set", item]
    done = subprocess.run(cmd, capture_output=True, encoding="utf-8", check=True)
    docs = [d for d in yaml.safe_load_all(done.stdout) if d]
    (config,) = [
        yaml.safe_load(d["data"]["gateway-config.yaml"])
        for d in docs
        if d["kind"] == "ConfigMap" and "gateway-config.yaml" in d["data"]
    ]
    jobs = config["receivers"]["prometheus"]["config"]["scrape_configs"]
    (job,) = [j for j in jobs if j["job_name"] == "dfe-services"]
    return job, docs


def test_hyperdx_serves_the_certificate_its_callers_verify() -> None:
    docs = golden(APP, *CELL)
    env = effective_env(docs, f"Deployment/{APP}")
    assert env["HYPERDX_TLS_CERT_PATH"] == "/etc/dfe-tls/tls.crt"
    assert env["HYPERDX_TLS_KEY_PATH"] == "/etc/dfe-tls/tls.key"
    assert env["HYPERDX_TLS_PROFILE"] == "cnsa2"
    assert _probe_schemes(docs) == {"HTTPS"}
    (cert,) = [d for d in docs if d["kind"] == "Certificate"]
    job, _ = _scrape()
    assert job["tls_config"]["server_name"] in cert["spec"]["dnsNames"]


def _engine_env(infra: dict) -> tuple[dict, list[dict]]:
    docs = render_app("dfe-engine", *CELL, infra=infra)
    return effective_env(docs, "Deployment/dfe-engine"), docs


def test_the_engine_verifies_hyperdx_against_the_internal_ca() -> None:
    # With its own API on HTTP the engine still needs a copy of the CA.
    env, docs = _engine_env({"inClusterTls": {"engine": False, "grpc": False}})
    assert env["DFE_ENGINE_HYPERDX_BASE_URL"].startswith("https://")
    assert env["DFE_ENGINE_HYPERDX_CA_CERT"] == "/etc/dfe-tls/ca.crt"
    assert [d["metadata"]["name"] for d in docs if d["kind"] == "Certificate"] == [
        "dfe-engine-tls"
    ]


@pytest.mark.parametrize(
    "infra",
    [OFF, {"hyperdx": {"baseUrl": "https://search.example.com"}}],
    ids=["switch", "named-url"],
)
def test_the_engine_keeps_the_system_store_elsewhere(infra: dict) -> None:
    env, _ = _engine_env(infra)
    assert "DFE_ENGINE_HYPERDX_CA_CERT" not in env


def test_the_switch_off_leaves_no_end_on_tls() -> None:
    docs = render_app(APP, *CELL, infra=OFF, overlay=PROBES_OFF)
    assert "HYPERDX_TLS_CERT_PATH" not in effective_env(docs, f"Deployment/{APP}")
    assert _probe_schemes(docs) == {"HTTP"}
    job, _ = _scrape("inClusterTls.hyperdx=false")
    assert "tls_config" not in job
    assert "__scheme__" not in {r.get("target_label") for r in job["relabel_configs"]}


@pytest.mark.parametrize(
    ("infra", "overlay", "probe"),
    [
        (OFF, None, "startupProbe"),
        *((None, {p: PROBES_OFF[p]}, p) for p in PROBES),
    ],
    ids=["switch", *PROBES],
)
def test_a_probe_on_the_other_scheme_fails_the_render(
    infra: dict | None, overlay: dict | None, probe: str
) -> None:
    with pytest.raises(weave().WeaveError, match=f"{probe} dials"):
        render_app(APP, *CELL, infra=infra, overlay=overlay)


def test_the_collector_scrapes_hyperdx_alone_over_https() -> None:
    job, _ = _scrape()
    (scheme,) = [
        r for r in job["relabel_configs"] if r.get("target_label") == "__scheme__"
    ]
    assert (scheme["regex"], scheme["replacement"]) == (APP, "https")
    assert "scheme" not in job


def test_the_scrape_has_its_ca_with_otlp_tls_off() -> None:
    job, docs = _scrape("inClusterTls.otlp=false")
    (cert,) = [d for d in docs if d["kind"] == "Certificate"]
    (gateway,) = [
        d
        for d in docs
        if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-gateway")
    ]
    pod = gateway["spec"]["template"]["spec"]
    (volume,) = [
        v["name"]
        for v in pod["volumes"]
        if (v.get("secret") or {}).get("secretName") == cert["spec"]["secretName"]
    ]
    (mount,) = [
        m["mountPath"]
        for c in pod["containers"]
        for m in c["volumeMounts"]
        if m["name"] == volume
    ]
    assert job["tls_config"]["ca_file"] == f"{mount}/ca.crt"


@pytest.mark.parametrize("on", [True, False])
def test_the_edge_gateway_verifies_hyperdx_as_its_other_callers_do(on: bool) -> None:
    """Plain HTTP to a TLS port, or the reverse, and the console's search never loads."""
    (cert,) = [d for d in golden(APP, *CELL) if d["kind"] == "Certificate"]
    (served,) = [n for n in cert["spec"]["dnsNames"] if n.endswith(".cluster.local")]
    values = REPO_ROOT / "argocd" / "values"
    cmd = ["helm", "template", "edge", str(chart_dir("envoy-gateway-config"))]
    for name in ("common", "local", "edge-onprem", "profile-single"):
        cmd += ["-f", str(values / f"{name}.yaml")]
    for item in (
        f"appNamespace={served.split('.')[1]}",
        "domain=dfe.example.com",
        f"inClusterTls.hyperdx={str(on).lower()}",
    ):
        cmd += ["--set", item]
    done = subprocess.run(cmd, capture_output=True, encoding="utf-8", check=True)
    policies = [
        d["spec"]
        for d in yaml.safe_load_all(done.stdout)
        if d
        and d["kind"] == "BackendTLSPolicy"
        and [t["name"] for t in d["spec"]["targetRefs"]] == [APP]
    ]
    if not on:
        assert policies == []
        return
    (policy,) = policies
    (ca,) = policy["validation"]["caCertificateRefs"]
    assert (ca["kind"], ca["name"]) == ("Secret", cert["spec"]["secretName"])
    assert policy["validation"]["hostname"] == served
