#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_apps_common.py
#  Purpose:      Prove argocd/values/apps/_common.yaml gives every app the OTLP
#                endpoint its telemetry settings select, its DFE labels and
#                reload annotations, and that each values file's nodeSelector and
#                tolerations equal its nodeScheduling.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for the fleet-wide integration values the scalo-service thin charts take.

    python3 -m pytest scripts/tests/test_apps_common.py -q
    DFE_WEAVE_HELM=<helm> DFE_WEAVE_LIBRARY=<scalo-service dir> \\
        python3 -m pytest scripts/tests/test_apps_common.py -q

Three tiers. The placement check reads the values files and needs nothing else. The
endpoint checks need helm: a stand-in chart renders extraEnv through tpl as the
library does, over the value files exactly as scripts/dfe-weave layers them, and the
result is compared with the endpoint each setting is known to select (KNOWN).
The thin-chart checks render the real chart and need the scalo-service library
(_weave.library). dfe-extras is left out of these renders: test_dfe_extras.py
holds it.

dfe-ui and dfe-hyperdx export over OTLP/HTTP, so their own integration values move
the resolved endpoint from the collector's 4317 to its 4318, and dfe-ui names the
protocol (OTLP_HTTP).

Receiver mode with no receiverEndpoint derives the receiver's OTLP port from its
contract, in the release namespace. The mode checks name an endpoint for that mode, and
the derived default is held against fixtures/contracts/dfe-receiver.json.

Telemetry settings and `cloud` reach each render through a deploy repo's infra/common.yaml,
the layer after the app files. The appset's `cloud` parameter beats that file, so the label
test passes the same cloud to the Target.
"""

import functools
import importlib.machinery
import importlib.util
import json
import re
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from _weave import CONTRACTS, REPO_ROOT, appset, helm, library, render_extras, weave


@functools.cache
def _dfe_ops() -> types.ModuleType:
    """scripts/dfe-ops, loaded by path because it carries no extension."""
    loader = importlib.machinery.SourceFileLoader(
        "dfeops_apps_common", str(REPO_ROOT / "scripts" / "dfe-ops")
    )
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader)
    )
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


w = weave()

VALUES = REPO_ROOT / "argocd" / "values"
COMMON = VALUES / "common.yaml"
# The label network-policies selects every instance of an app by.
POLICIES = REPO_ROOT / "helm" / "charts" / "network-policies" / "values.yaml"
APP_LABEL = yaml.safe_load(POLICIES.read_text(encoding="utf-8"))["appLabel"]
# The apps the manifest declares: deploy.service is the key the appset layers by.
SERVICES = tuple(
    yaml.safe_load((REPO_ROOT / "apps.yaml").read_text(encoding="utf-8"))["apps"]
)
CLOUDS = ("aws", "azure", "gcp", "local", "local-dfe")
VALUE_FILES = sorted(VALUES.glob("*.yaml"))
DIGEST = "sha256:" + "ab" * 32
ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
PROTOCOL = "OTEL_EXPORTER_OTLP_PROTOCOL"
# The apps that export over OTLP/HTTP, and the protocol their integration values name.
OTLP_HTTP: dict[str, list[str]] = {
    "dfe-engine": ["http/protobuf"],
    "dfe-ui": ["http/protobuf"],
    "culvert": ["http/protobuf"],
    "dfe-hyperdx": [],
}


def _for(service: str, mode: str, tls: bool) -> str:
    """The endpoint an app exports to: for an OTLP/HTTP app the HTTP port, which DFE's own collector serves in plaintext whatever otel.tls says."""
    endpoint = KNOWN[(mode, tls)]
    if service not in OTLP_HTTP:
        return endpoint
    if mode == "hyperdx":
        endpoint = endpoint.replace("https://", "http://")
    return re.sub(r":4317$", ":4318", endpoint)


# What each telemetry.mode needs beyond common.yaml, as a deployment's infra/common.yaml sets it.
# The receiver and external modes name their endpoint here; the receiver's derived default has
# its own tests below.
MODES = {
    "hyperdx": {},
    "receiver": {"receiverEndpoint": "dfe-receiver.dfe.svc.cluster.local:4317"},
    "external": {"externalEndpoint": "otlp.example.net:4317"},
    "prometheus": {},
}
TLS = pytest.mark.parametrize("tls", [False, True], ids=["tls-off", "tls-on"])
MODE = pytest.mark.parametrize("mode", MODES)
SERVICE = pytest.mark.parametrize("service", SERVICES)

# Endpoint shapes beyond the four modes: an override of the derived host, a collector in
# another namespace, a scheme the deployer wrote, and a mode left without its endpoint.
SHAPES = {
    "collector-namespace": ("hyperdx", {"collectorNamespace": "monitoring"}),
    "hyperdx-endpoint": ("hyperdx", {"hyperdxEndpoint": "collector.example.net:4317"}),
    "receiver-with-scheme": (
        "receiver",
        {"receiverEndpoint": "https://rx.example.net:8443"},
    ),
    "external-with-scheme": (
        "external",
        {"externalEndpoint": "https://otlp.example.net:4318"},
    ),
    "external-unset": ("external", {"externalEndpoint": ""}),
}

_COLLECTOR = "dfe-otel-collector-gateway.otel.svc.cluster.local:4317"
_ELSEWHERE = "dfe-otel-collector-gateway.monitoring.svc.cluster.local:4317"

# The endpoint each mode and shape exports to, by otel.tls. A bare host takes its scheme from
# otel.tls, a scheme the deployer wrote is kept, and an empty endpoint means export nothing.
# The collector DFE deploys serves TLS on 4317 whatever otel.tls says (inClusterTls.otlp).
KNOWN = {
    ("hyperdx", False): f"https://{_COLLECTOR}",
    ("hyperdx", True): f"https://{_COLLECTOR}",
    ("receiver", False): "http://dfe-receiver.dfe.svc.cluster.local:4317",
    ("receiver", True): "https://dfe-receiver.dfe.svc.cluster.local:4317",
    ("external", False): "http://otlp.example.net:4317",
    ("external", True): "https://otlp.example.net:4317",
    ("prometheus", False): "",
    ("prometheus", True): "",
    ("collector-namespace", False): f"https://{_ELSEWHERE}",
    ("collector-namespace", True): f"https://{_ELSEWHERE}",
    ("hyperdx-endpoint", False): "http://collector.example.net:4317",
    ("hyperdx-endpoint", True): "https://collector.example.net:4317",
    ("receiver-with-scheme", False): "https://rx.example.net:8443",
    ("receiver-with-scheme", True): "https://rx.example.net:8443",
    ("external-with-scheme", False): "https://otlp.example.net:4318",
    ("external-with-scheme", True): "https://otlp.example.net:4318",
    ("external-unset", False): "",
    ("external-unset", True): "",
}


def _overlay(
    mode: str,
    tls: bool,
    telemetry: dict | None = None,
    endpoint: str | None = None,
    **top: object,
) -> dict:
    """A deploy repo's infra/common.yaml choosing a telemetry mode, otel.tls and otel.endpoint."""
    otel = {"tls": tls, **({"endpoint": endpoint} if endpoint else {})}
    return {
        "telemetry": {"mode": mode, **MODES.get(mode, {}), **(telemetry or {})},
        "otel": otel,
        **top,
    }


def _key(overlay: dict) -> str:
    return json.dumps(overlay, sort_keys=True)


# ------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def deploy_for(tmp_path_factory: pytest.TempPathFactory) -> Callable[[dict], Path]:
    """A deploy repo directory holding the overlay as infra/common.yaml, made once per overlay."""
    root = tmp_path_factory.mktemp("deploy")
    made: dict[str, Path] = {}

    def make(overlay: dict) -> Path:
        key = _key(overlay)
        if key not in made:
            repo = root / f"d{len(made)}"
            (repo / "infra").mkdir(parents=True)
            (repo / "infra" / "common.yaml").write_text(
                yaml.safe_dump(overlay), encoding="utf-8"
            )
            made[key] = repo
        return made[key]

    return make


@pytest.fixture(scope="module")
def stand_in(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Charts that render each extraEnv entry through tpl on the root context, as the library does.

    One per app, under the chart name the appset pulls, in the directory returned.
    """
    root = tmp_path_factory.mktemp("stand-in")
    for service in SERVICES:
        chart = root / service
        (chart / "templates").mkdir(parents=True)
        (chart / "Chart.yaml").write_text(
            f"apiVersion: v2\nname: {chart.name}\nversion: 0.0.0\ntype: application\n",
            encoding="utf-8",
        )
        (chart / "templates" / "env.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: env\ndata:\n"
            "{{- range $name, $value := .Values.extraEnv }}\n"
            "  {{ $name }}: {{ tpl (toString $value) $ | quote }}\n"
            "{{- end }}\n",
            encoding="utf-8",
        )
    return root


def _contract_for(service: str) -> bytes:
    """The app's committed contract, else dfe-ui's under the app's own name.

    The integration values do not depend on the contract, so an app without a
    committed one is rendered through a stand-in for it.
    """
    committed = CONTRACTS / f"{service}.json"
    if committed.is_file():
        return committed.read_bytes()
    body = json.loads((CONTRACTS / "dfe-ui.json").read_text(encoding="utf-8"))
    body["app_name"] = service
    return json.dumps(body, indent=2).encode()


@pytest.fixture(scope="module")
def thin_charts(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """The thin chart of every app, assembled once from its scalo-service chart."""
    root = tmp_path_factory.mktemp("thin")
    charts = {}
    for service in SERVICES:
        charts[service] = w.assemble(
            _contract_for(service),
            library(service),
            root / service,
            version="1.0.0",
            tag="v1.0.0",
            digest=DIGEST,
        )
        w.build_dependency(helm(), charts[service])
    return charts


def _render(
    chart: Path,
    deploy: Path,
    service: str,
    cloud: str = "local",
    namespace: str = "dfe",
    env: str = "dev",
) -> list[dict]:
    target = w.Target(service, "slim", cloud, namespace=namespace, env=env)
    inputs = w.Inputs(
        appset=appset(w.appset_for(service)),
        chart=chart,
        deploy_repo=deploy,
        extras=False,
        helm=helm(),
    )
    return w.render_app(target, inputs).docs


def _stand_in_env(
    stand_ins: Path, deploy: Path, service: str, namespace: str = "dfe"
) -> dict[str, str]:
    docs = _render(stand_ins / service, deploy, service, namespace=namespace)
    return next(d for d in docs if d["kind"] == "ConfigMap")["data"]


def _deployment(docs: list[dict]) -> dict:
    return next(d for d in docs if d["kind"] == "Deployment")


def _container_env(docs: list[dict]) -> list[dict]:
    return _deployment(docs)["spec"]["template"]["spec"]["containers"][0]["env"]


def _env_values(docs: list[dict], name: str) -> list[str]:
    return [e["value"] for e in _container_env(docs) if e["name"] == name]


# ---------------------------------------------- the OTLP endpoint, through a stand-in


@SERVICE
@MODE
@TLS
def test_every_app_resolves_each_mode_to_its_known_endpoint(
    service: str,
    mode: str,
    tls: bool,
    stand_in: Path,
    deploy_for: Callable[[dict], Path],
) -> None:
    overlay = _overlay(mode, tls)
    env = _stand_in_env(stand_in, deploy_for(overlay), service)
    assert env[ENDPOINT] == _for(service, mode, tls)


@pytest.mark.parametrize(
    ("mode", "wrong"), [(m, o) for m in MODES for o in MODES if m != o]
)
def test_a_wrong_mode_yields_a_different_endpoint(
    mode: str,
    wrong: str,
    stand_in: Path,
    deploy_for: Callable[[dict], Path],
) -> None:
    env = _stand_in_env(stand_in, deploy_for(_overlay(mode, False)), "dfe-receiver")
    assert env[ENDPOINT] == KNOWN[(mode, False)]
    assert env[ENDPOINT] != KNOWN[(wrong, False)]


@pytest.mark.parametrize("shape", SHAPES)
@TLS
def test_an_endpoint_of_any_shape_resolves_to_its_known_endpoint(
    shape: str,
    tls: bool,
    stand_in: Path,
    deploy_for: Callable[[dict], Path],
) -> None:
    mode, telemetry = SHAPES[shape]
    overlay = _overlay(mode, tls, telemetry)
    env = _stand_in_env(stand_in, deploy_for(overlay), "dfe-receiver")
    assert env[ENDPOINT] == KNOWN[(shape, tls)]


# ------------------------------- receiver mode, with no endpoint named, through a stand-in


def _receiver_port(name: str) -> int:
    """A server port of the receiver's committed contract."""
    contract = json.loads(_contract_for("dfe-receiver"))
    (port,) = (p["port"] for p in contract["extra_ports"] if p["name"] == name)
    return port


def _derived(service: str, tls: bool, namespace: str = "dfe") -> str:
    """The receiver endpoint an app exports to when none is named.

    The receiver's OTLP/gRPC port, or its OTLP/HTTP port for an app that exports over HTTP.
    """
    port = _receiver_port("otlp-http" if service in OTLP_HTTP else "otlp-grpc")
    return f"{'https' if tls else 'http'}://dfe-receiver.{namespace}.svc.cluster.local:{port}"


def test_common_yaml_names_no_receiver_endpoint() -> None:
    """A literal would pin a port and a namespace; empty derives both."""
    common = yaml.safe_load(COMMON.read_text(encoding="utf-8"))
    assert common["telemetry"]["receiverEndpoint"] == ""


@SERVICE
@TLS
def test_receiver_mode_with_no_endpoint_derives_the_receivers_otlp_port(
    service: str, tls: bool, stand_in: Path, deploy_for: Callable[[dict], Path]
) -> None:
    overlay = _overlay("receiver", tls, {"receiverEndpoint": ""})
    env = _stand_in_env(stand_in, deploy_for(overlay), service)
    assert env[ENDPOINT] == _derived(service, tls)


@pytest.mark.parametrize("namespace", ["acme", "tenant-a"])
def test_receiver_mode_follows_the_release_namespace(
    namespace: str, stand_in: Path, deploy_for: Callable[[dict], Path]
) -> None:
    overlay = _overlay("receiver", False, {"receiverEndpoint": ""})
    env = _stand_in_env(stand_in, deploy_for(overlay), "dfe-engine", namespace)
    assert env[ENDPOINT] == _derived("dfe-engine", False, namespace)


# ------------------------------------------------ the OTLP endpoint, in the thin chart


@SERVICE
@MODE
@TLS
def test_the_thin_chart_exports_each_modes_known_endpoint(
    service: str,
    mode: str,
    tls: bool,
    thin_charts: dict[str, Path],
    deploy_for: Callable[[dict], Path],
) -> None:
    overlay = _overlay(mode, tls)
    docs = _render(thin_charts[service], deploy_for(overlay), service)
    assert _env_values(docs, ENDPOINT) == [_for(service, mode, tls)]
    # The app's own default protocol applies unless its integration values name one;
    # otherwise only an otel.endpoint override sets one.
    assert _env_values(docs, PROTOCOL) == OTLP_HTTP.get(service, [])


@MODE
@SERVICE
def test_an_otel_endpoint_override_wins_over_every_mode(
    service: str,
    mode: str,
    thin_charts: dict[str, Path],
    deploy_for: Callable[[dict], Path],
) -> None:
    http = service in OTLP_HTTP
    override = f"https://collector.example.net:{4318 if http else 4317}"
    overlay = _overlay(mode, False, endpoint=override)
    docs = _render(thin_charts[service], deploy_for(overlay), service)
    assert _env_values(docs, ENDPOINT) == [override]
    assert _env_values(docs, PROTOCOL) == ["http/protobuf" if http else "grpc"]


@TLS
def test_the_thin_receiver_exports_to_its_own_otlp_port_in_the_release_namespace(
    tls: bool, thin_charts: dict[str, Path], deploy_for: Callable[[dict], Path]
) -> None:
    overlay = _overlay("receiver", tls, {"receiverEndpoint": ""})
    docs = _render(
        thin_charts["dfe-receiver"],
        deploy_for(overlay),
        "dfe-receiver",
        namespace="acme",
    )
    assert _env_values(docs, ENDPOINT) == [_derived("dfe-receiver", tls, "acme")]


def test_the_derived_endpoint_names_a_service_port_the_receiver_serves_once_otlp_is_on(
    thin_charts: dict[str, Path], deploy_for: Callable[[dict], Path]
) -> None:
    """The listener is the receiver's config.otlp.enabled, which the derived endpoint does not turn on."""
    overlay = _overlay(
        "receiver", False, {"receiverEndpoint": ""}, config={"otlp": {"enabled": True}}
    )
    docs = _render(
        thin_charts["dfe-receiver"],
        deploy_for(overlay),
        "dfe-receiver",
        namespace="acme",
    )
    service = next(
        d
        for d in docs
        if d["kind"] == "Service" and not d["metadata"]["name"].endswith("-public")
    )
    (endpoint,) = _env_values(docs, ENDPOINT)
    host, _, port = endpoint.removeprefix("http://").rpartition(":")
    assert host == f"{service['metadata']['name']}.acme.svc.cluster.local"
    assert int(port) in {p["port"] for p in service["spec"]["ports"]}


def test_an_override_without_a_scheme_is_exported_as_written(
    thin_charts: dict[str, Path],
    deploy_for: Callable[[dict], Path],
) -> None:
    # No scheme is added to an otel.endpoint override: common.yaml says so.
    overlay = _overlay("hyperdx", False, endpoint="collector.example.net:4317")
    docs = _render(thin_charts["dfe-receiver"], deploy_for(overlay), "dfe-receiver")
    assert _env_values(docs, ENDPOINT) == ["collector.example.net:4317"]


# ------------------------------------------------------------- labels and reload


@SERVICE
def test_every_app_is_labelled_part_of_dfe_with_its_env_and_cloud(
    service: str, thin_charts: dict[str, Path], deploy_for: Callable[[dict], Path]
) -> None:
    # cloud is passed by the deploy repo and by the Target alike, so the label reads
    # the same whether the appset hands it over as a parameter or not.
    overlay = _overlay("hyperdx", False, cloud="aws")
    docs = _render(thin_charts[service], deploy_for(overlay), service, "aws")
    deployment = _deployment(docs)
    wanted = {
        "app.kubernetes.io/part-of": "dfe",
        "dfe.hyperi.io/env": "dev",
        "dfe.hyperi.io/cloud": "aws",
    }
    pod_labels = deployment["spec"]["template"]["metadata"]["labels"]
    assert wanted.items() <= deployment["metadata"]["labels"].items()
    assert wanted.items() <= pod_labels.items()
    assert deployment["metadata"]["annotations"]["reloader.stakater.com/auto"] == "true"


@SERVICE
@pytest.mark.parametrize("env", ["dev", "production"])
def test_every_app_exports_app_env(
    service: str,
    env: str,
    thin_charts: dict[str, Path],
    deploy_for: Callable[[dict], Path],
) -> None:
    """With no APP_ENV, scalo defaults to development and skips its production refusals."""
    docs = _render(
        thin_charts[service], deploy_for(_overlay("hyperdx", False)), service, env=env
    )
    assert _env_values(docs, "APP_ENV") == [env]


@pytest.mark.parametrize(
    ("env", "wanted"),
    [
        ("dev", "dev"),
        ("development", "development"),
        ("local", "local"),
        ("test", "test"),
        ("ci", "ci"),
        (" Dev ", "dev"),
        ("production", "production"),
        ("prod", "production"),
        ("staging", "production"),
        ("", "production"),
    ],
)
def test_app_env_maps_the_posture_as_the_engine_does(
    env: str, wanted: str, stand_in: Path, deploy_for: Callable[[dict], Path]
) -> None:
    """Only the engine's dev postures pass through. Anything else, unset included, is production."""
    docs = _render(
        stand_in / "dfe-receiver",
        deploy_for(_overlay("hyperdx", False)),
        "dfe-receiver",
        env=env,
    )
    data = next(d for d in docs if d["kind"] == "ConfigMap")["data"]
    assert data["APP_ENV"] == wanted
    # The readiness gate's `dfe-ops app-env` holds pods to the same mapping.
    assert _dfe_ops().expected_app_env(env) == wanted
    # So do the sidecars dfe-extras runs on the engine image.
    sidecars = {
        d["metadata"]["name"]: d
        for d in render_extras("dfe-engine", "scale", "local", env=env)
        if d.get("kind") == "Deployment"
        and d["metadata"]["name"] in ("dfe-hunt-runner", "dfe-keda-shim")
    }
    assert sorted(sidecars) == ["dfe-hunt-runner", "dfe-keda-shim"]
    for deployment in sidecars.values():
        (container,) = [
            c
            for c in deployment["spec"]["template"]["spec"]["containers"]
            if c["name"] != "git-sync"
        ]
        assert {e["name"]: e.get("value") for e in container["env"]}[
            "APP_ENV"
        ] == wanted


@SERVICE
def test_every_instance_carries_the_label_its_apps_policies_select(
    service: str, thin_charts: dict[str, Path], deploy_for: Callable[[dict], Path]
) -> None:
    """A per-config instance is named <app>-<source>, and the app label still names the app."""
    renamed = {**_overlay("hyperdx", False), "fullnameOverride": f"{service}-flowx"}
    docs = _render(thin_charts[service], deploy_for(renamed), service)
    pod_labels = _deployment(docs)["spec"]["template"]["metadata"]["labels"]
    assert pod_labels["app.kubernetes.io/name"] == f"{service}-flowx"
    assert pod_labels[APP_LABEL] == service


@pytest.mark.parametrize("cloud", ["aws", "local"])
def test_the_cloud_label_is_the_cloud_the_deployment_declares(
    cloud: str, thin_charts: dict[str, Path], deploy_for: Callable[[dict], Path]
) -> None:
    """The appset's cloud parameter and the cloud file's global.cloud both name it."""
    service = sorted(thin_charts)[0]
    docs = _render(
        thin_charts[service], deploy_for(_overlay("hyperdx", False)), service, cloud
    )
    assert _deployment(docs)["metadata"]["labels"]["dfe.hyperi.io/cloud"] == cloud


# ----------------------------------------------------------------------- placement


def _placement(data: dict) -> tuple[dict, list]:
    scheduling = data.get("nodeScheduling") or {}
    return scheduling.get("nodeSelector") or {}, scheduling.get("tolerations") or []


def _copy_matches(data: dict) -> bool:
    """Whether a file's top-level nodeSelector and tolerations equal its nodeScheduling."""
    return (
        data.get("nodeSelector") or {},
        data.get("tolerations") or [],
    ) == _placement(data)


@pytest.mark.parametrize("path", VALUE_FILES, ids=lambda p: p.name)
def test_each_values_file_places_pods_under_both_keys_alike(path: Path) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    assert _copy_matches(data), (path.name, _placement(data))


def test_a_copy_that_differs_from_node_scheduling_is_caught() -> None:
    scheduling = {"nodeSelector": {"dfe.hyperi.io/workload": "dfe"}, "tolerations": []}
    assert _copy_matches({"nodeScheduling": scheduling, **scheduling})
    assert not _copy_matches({"nodeScheduling": scheduling})
    assert not _copy_matches(
        {"nodeScheduling": scheduling, "nodeSelector": {"other": "dfe"}}
    )
    assert not _copy_matches({"nodeSelector": {"dfe.hyperi.io/workload": "dfe"}})


def test_the_local_cloud_pins_pods_to_the_dfe_nodes() -> None:
    data = yaml.safe_load((VALUES / "local.yaml").read_text(encoding="utf-8"))
    assert data["nodeSelector"] == {"dfe.hyperi.io/workload": "dfe"}
    assert [t["key"] for t in data["tolerations"]] == ["dfe.hyperi.io/workload"]


@pytest.mark.parametrize("cloud", CLOUDS)
def test_pods_take_the_placement_nodescheduling_gives_their_cloud(
    cloud: str, thin_charts: dict[str, Path], deploy_for: Callable[[dict], Path]
) -> None:
    data = yaml.safe_load((VALUES / f"{cloud}.yaml").read_text(encoding="utf-8")) or {}
    selector, tolerations = _placement(data)
    docs = _render(
        thin_charts["dfe-receiver"],
        deploy_for(_overlay("hyperdx", False)),
        "dfe-receiver",
        cloud,
    )
    pod = _deployment(docs)["spec"]["template"]["spec"]
    assert (pod.get("nodeSelector") or {}, pod.get("tolerations") or []) == (
        selector,
        tolerations,
    )
