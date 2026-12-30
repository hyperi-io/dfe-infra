#  Project:      dfe-infra
#  File:         test_otlp_tls.py
#  Purpose:      The collector's OTLP ports run TLS at both ends.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""inClusterTls.otlp turns 4317, 4318 and every sender that dials them together.

Needs `helm` on PATH.
"""

import json
import re
import subprocess

import pytest
import yaml

from _charts import REPO_ROOT
from _gate import INSTANCE, effective_env, golden, object_id, pod_spec, render_app
from _weave import weave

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
ELSEWHERE_TLS = "https://otlp.example.com:4318"
OURS = f"https://{COLLECTOR}:4318"
OURS_SHORT = "https://dfe-otel-collector-gateway.otel:4318"
LONGER_HOST = f"https://{COLLECTOR}.example.com:4318"
KEDA_PORT = 4321
INGRESS = ("otel.ingress.enabled=true", "otel.ingress.auth.remoteKey=a/b")


@pytest.mark.parametrize(
    ("infra", "endpoint", "trusts"),
    [
        (None, f"https://{COLLECTOR}:4317", True),
        (OFF, f"http://{COLLECTOR}:4317", False),
        ({"telemetry": {"hyperdxEndpoint": "otlp.example.com:4317"}}, ELSEWHERE, False),
        ({"otel": {"endpoint": ELSEWHERE}}, ELSEWHERE, False),
        (
            {"otel": {"endpoint": f"https://{COLLECTOR}:4317"}},
            f"https://{COLLECTOR}:4317",
            True,
        ),
        (
            {"telemetry": {"hyperdxEndpoint": f"{COLLECTOR}:4317"}},
            f"https://{COLLECTOR}:4317",
            True,
        ),
    ],
)
@pytest.mark.parametrize("app", GRPC_APPS)
def test_an_app_trusts_the_in_cluster_ca_only_where_it_dials_our_collector(
    app: str, infra: dict | None, endpoint: str, trusts: bool
) -> None:
    """scalo rejects a tls section beside an http:// endpoint so the two move together."""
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


ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
HTTP_SENDERS = {
    "dfe-engine": ("dfe-engine", "OTEL_EXPORTER_OTLP_CERTIFICATE"),
    "dfe-hunt-runner": ("dfe-engine", "OTEL_EXPORTER_OTLP_CERTIFICATE"),
    "dfe-keda-shim": ("dfe-engine", "OTEL_EXPORTER_OTLP_CERTIFICATE"),
    "dfe-culvert": ("culvert", "OTEL_EXPORTER_OTLP_CERTIFICATE"),
    "dfe-ui": ("dfe-ui", "NODE_EXTRA_CA_CERTS"),
    "dfe-hyperdx": ("dfe-hyperdx", "NODE_CA_SOURCES"),
}
CA = "/etc/dfe-tls/ca.crt"
# dfe-hyperdx's render refuses its hop off without these.
HTTP_PROBE = {"httpGet": {"scheme": "HTTP"}}
OVERLAYS = {
    "culvert": INSTANCE["culvert"]["local"],
    "dfe-hyperdx": {
        f"{name}Probe": HTTP_PROBE for name in ("liveness", "readiness", "startup")
    },
}


@pytest.mark.parametrize(
    ("infra", "endpoint", "trusts"),
    [
        ({}, f"https://{COLLECTOR}:4318", True),
        (OFF, f"http://{COLLECTOR}:4318", False),
        (
            {"telemetry": {"hyperdxEndpoint": "otlp.example.com:4317"}},
            "http://otlp.example.com:4318",
            False,
        ),
        ({"otel": {"endpoint": ELSEWHERE}}, ELSEWHERE, False),
        ({"otel": {"endpoint": OURS}}, OURS, True),
        ({"otel": {"endpoint": OURS_SHORT}}, OURS_SHORT, True),
        ({"otel": {"endpoint": LONGER_HOST}}, LONGER_HOST, False),
        ({"telemetry": {"hyperdxEndpoint": f"{COLLECTOR}:4317"}}, OURS, True),
        ({"telemetry": {"mode": "external", "externalEndpoint": OURS}}, OURS, True),
        ({"extraEnv": {ENDPOINT: ELSEWHERE_TLS}}, ELSEWHERE_TLS, False),
    ],
    ids=[
        "on",
        "off",
        "another-collector",
        "endpoint-override",
        "ours-by-override",
        "ours-by-short-name",
        "a-longer-host",
        "ours-by-hyperdx-endpoint",
        "ours-by-external-mode",
        "env-override",
    ],
)
@pytest.mark.parametrize("workload", HTTP_SENDERS)
def test_an_http_sender_trusts_the_collector_with_every_other_hop_plain(
    workload: str, infra: dict, endpoint: str, trusts: bool
) -> None:
    """Another hop's CA would hide a lost one, so only the otlp hop is on here."""
    app, variable = HTTP_SENDERS[workload]
    hops = {"engine": False, "hyperdx": False, "grpc": False}
    tls = hops | infra.get("inClusterTls", {})
    values = infra | {"inClusterTls": tls}
    # An app's own values set extraEnv, and they are layered over the infra ones.
    overlay = OVERLAYS.get(app, {}) | {"extraEnv": values.pop("extraEnv", {})}
    docs = render_app(app, "single", "local", infra=values, overlay=overlay)
    env = effective_env(docs, f"Deployment/{workload}")
    assert env[ENDPOINT] == endpoint
    assert env.get("CULVERT_OTEL_ENDPOINT", endpoint) == endpoint
    trusted = [env.get(variable)]
    if app == "dfe-hyperdx":
        # Its init container joins the sources into the one file Node reads.
        trusted = str(env.get(variable, "")).split()
        assert not trusts or env["NODE_EXTRA_CA_CERTS"] == "/etc/dfe/node-ca/ca.crt"
    assert (CA in trusted) == trusts, trusted
    issued = [d["spec"]["secretName"] for d in docs if d["kind"] == "Certificate"]
    assert len(issued) == trusts, issued
    if not trusts:
        return
    pod = pod_spec(next(d for d in docs if object_id(d) == f"Deployment/{workload}"))
    volumes = {v["name"]: v.get("secret") or {} for v in pod["volumes"]}
    readers = pod["containers"][:1] + [
        c for c in pod.get("initContainers", []) if c["name"].endswith("-ca")
    ]
    assert len(readers) == (2 if variable.startswith("NODE_") else 1)
    for container in readers:
        (name,) = [
            m["name"]
            for m in container["volumeMounts"]
            if m["mountPath"] == "/etc/dfe-tls"
        ]
        assert volumes[name]["secretName"] == issued[0], container["name"]


@pytest.mark.parametrize(
    "values",
    [
        {"otel": {"endpoint": f"http://{COLLECTOR}:4318"}},
        {"telemetry": {"hyperdxEndpoint": f"http://{COLLECTOR}:4317"}},
    ],
    ids=["otel-endpoint", "hyperdx-endpoint"],
)
def test_a_plain_endpoint_naming_our_collector_needs_its_tls_off(values: dict) -> None:
    with pytest.raises(weave().WeaveError, match="write the endpoint with https://"):
        render_app("dfe-ui", "single", "local", infra=values)
    render_app("dfe-ui", "single", "local", infra=values | OFF)


def test_a_renewed_certificate_never_restarts_the_tunnel() -> None:
    """culvert reads only ca.crt, and a restart drops every tunnel."""
    docs = render_app("culvert", "single", "local", overlay=OVERLAYS["culvert"])
    (cert,) = [d for d in docs if d["kind"] == "Certificate"]
    notes = cert["spec"]["secretTemplate"]["annotations"]
    assert notes["reloader.stakater.com/ignore"] == "true"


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
    served = {
        "cert_file": "/etc/otel-tls/tls.crt",
        "key_file": "/etc/otel-tls/tls.key",
        "min_version": "1.3",
        "reload_interval": "5m",
    }
    protocols = configs["gateway-config.yaml"]["receivers"]["otlp"]["protocols"]
    assert {name: port["tls"] for name, port in protocols.items()} == {
        "grpc": served,
        "http": served,
    }
    agent = configs["daemonset-config.yaml"]["exporters"]["otlp/gateway"]
    assert agent["endpoint"].rsplit(":", 1)[0] in cert["spec"]["dnsNames"]
    assert agent["tls"]["ca_file"] == "/etc/otel-tls/ca.crt"
    gnmic = configs["gnmic.yaml"]["outputs"]["otel-collector"]
    assert gnmic["endpoint"].rsplit(":", 1)[0] in cert["spec"]["dnsNames"]
    assert gnmic["tls"] == {"ca-file": "/etc/otel-tls/ca.crt"}


def _gateway_policy(docs: list[dict]) -> dict:
    (gateway,) = [
        d for d in docs if object_id(d) == "Deployment/dfe-otel-collector-gateway"
    ]
    (policy,) = [d for d in docs if d["kind"] == "NetworkPolicy"]
    labels = gateway["spec"]["template"]["metadata"]["labels"]
    selector = policy["spec"]["podSelector"]["matchLabels"]
    assert selector
    assert selector.items() <= labels.items()
    return policy["spec"]


def _served_ports(docs: list[dict]) -> set[int]:
    """Every port the gateway listens on, its pod names or its Service targets."""
    config = json.dumps(_configs(docs)["gateway-config.yaml"])
    listening = {int(port) for port in re.findall(r'"0\.0\.0\.0:(\d+)"', config)}
    pod = pod_spec(
        next(d for d in docs if object_id(d) == "Deployment/dfe-otel-collector-gateway")
    )
    (container,) = pod["containers"]
    named = {p["name"]: p["containerPort"] for p in container["ports"]}
    service = next(
        d for d in docs if object_id(d) == "Service/dfe-otel-collector-gateway"
    )
    targets = [p["targetPort"] for p in service["spec"]["ports"]]
    targets += [
        container[probe]["httpGet"]["port"]
        for probe in ("livenessProbe", "readinessProbe")
    ]
    return listening | set(named.values()) | {named.get(t, t) for t in targets}


@pytest.mark.parametrize(
    "sets",
    [
        (),
        INGRESS,
        ("gateway.service.prometheusPort=18889", "healthCheckPort=23133"),
        ("inClusterTls.otlp=false",),
    ],
    ids=["default", "ingress", "moved-ports", "tls-off"],
)
def test_the_gateway_policy_admits_every_port_and_kedas_from_keda_alone(
    sets: tuple[str, ...],
) -> None:
    docs = _collector(*sets)
    policy = _gateway_policy(docs)
    assert policy["policyTypes"] == ["Ingress"]
    keda = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "keda"}}
    }
    admitted: dict[int, list] = {}
    for rule in policy["ingress"]:
        for port in rule["ports"]:
            assert port["protocol"] == "TCP"
            admitted.setdefault(port["port"], []).append(rule.get("from"))
    served = _served_ports(docs)
    assert admitted == {p: [[keda] if p == KEDA_PORT else None] for p in served}


@pytest.mark.parametrize(
    "key",
    [
        "otel.ingress.port",
        "gateway.service.grpcPort",
        "gateway.service.httpPort",
        "gateway.service.prometheusPort",
        "healthCheckPort",
    ],
)
def test_no_other_port_of_the_gateway_is_kedas(key: str) -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _collector(*INGRESS, f"{key}={KEDA_PORT}")
    assert f"{key} is {KEDA_PORT}, the port the gateway keeps for KEDA" in (
        refused.value.stderr
    )


def test_keda_sends_plain_metrics_to_a_port_that_takes_nothing_else() -> None:
    addons = yaml.safe_load(
        (REPO_ROOT / "argocd" / "appsets" / "layer1-addons.yaml").read_text()
    )
    (keda,) = [
        element
        for generator in addons["spec"]["generators"]
        for child in generator["matrix"]["generators"]
        for element in child.get("list", {}).get("elements", [])
        if element["chart"] == "keda"
    ]
    charts = REPO_ROOT / "helm" / "charts"
    for chart in ("otel-collector", "network-policies"):
        values = yaml.safe_load((charts / chart / "values.yaml").read_text())
        assert values["kedaNamespace"] == keda["namespace"], chart
    uri = yaml.safe_load(keda["chartValuesYaml"])["opentelemetry"]["collector"]["uri"]
    docs = _collector()
    service = next(
        d for d in docs if object_id(d) == "Service/dfe-otel-collector-gateway"
    )
    ports = {p["name"]: p["port"] for p in service["spec"]["ports"]}
    (target,) = [
        p["targetPort"] for p in service["spec"]["ports"] if p["name"] == "otlp-keda"
    ]
    pod = pod_spec(
        next(d for d in docs if object_id(d) == "Deployment/dfe-otel-collector-gateway")
    )
    named = {p["name"]: p["containerPort"] for p in pod["containers"][0]["ports"]}
    assert named[target] == ports["otlp-keda"]
    assert uri == f"http://{COLLECTOR}:{ports['otlp-keda']}"
    config = _configs(docs)["gateway-config.yaml"]
    endpoint = {"endpoint": f"0.0.0.0:{ports['otlp-keda']}"}
    assert config["receivers"]["otlp/keda"] == {"protocols": {"http": endpoint}}
    fed = [
        name
        for name, pipeline in config["service"]["pipelines"].items()
        if "otlp/keda" in pipeline["receivers"]
    ]
    assert fed == ["metrics"]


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
