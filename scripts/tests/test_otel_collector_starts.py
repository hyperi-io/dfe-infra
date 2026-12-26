#  Project:      dfe-infra
#  File:         test_otel_collector_starts.py
#  Purpose:      Run every collector the otel-collector chart renders through the
#                pinned image's own `validate`, with the args its pod passes.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The pinned collector accepts each rendered config and its command line.

A collector release can remove a config key or make a feature gate permanent. A
render test passes on both, and the pod then exits at start.

    env DFE_COLLECTOR_VALIDATE=1 python3 -m pytest scripts/tests/test_otel_collector_starts.py

CI always runs it. Elsewhere it needs docker and that variable, because it pulls
the image.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHART = REPO_ROOT / "helm" / "charts" / "otel-collector"
CONFIG_DIR = "/etc/otel"
ACCOUNT_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
FLAVOUR = "clusterTelemetry.providerLogs"
# The Event Hub receiver parses its connection string while it validates.
SECRETS = {
    "AZURE_EVENT_HUB_CONNECTION": "Endpoint=sb://example.servicebus.windows.net/;"
    "SharedAccessKeyName=placeholder;SharedAccessKey=placeholder;EntityPath=hub"
}

pytestmark = pytest.mark.skipif(
    not (os.environ.get("CI") or os.environ.get("DFE_COLLECTOR_VALIDATE")),
    reason="pulls the collector image: set DFE_COLLECTOR_VALIDATE=1",
)

CASES = {
    "default": [],
    "aws": [
        f"{FLAVOUR}.flavour=aws",
        f"{FLAVOUR}.aws.region=us-west-2",
        f"{FLAVOUR}.aws.eksAuditLogGroup=/aws/eks/example/cluster",
        f"{FLAVOUR}.aws.cloudTrailLogGroup=/aws/cloudtrail/example-cloudtrail",
    ],
    "azure": [
        f"{FLAVOUR}.flavour=azure",
        f"{FLAVOUR}.azure.connectionSecretName=hub",
    ],
    "gcp": [
        f"{FLAVOUR}.flavour=gcp",
        f"{FLAVOUR}.gcp.subscription=projects/p/subscriptions/s",
    ],
    "rancher": [f"{FLAVOUR}.flavour=rancher"],
}


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd, capture_output=True, encoding="utf-8", errors="replace", check=False
    )


def render(sets: list[str]) -> list[dict]:
    # Every deploy layers this file, and it turns the in-cluster TLS on.
    common = REPO_ROOT / "argocd" / "values" / "common.yaml"
    cmd = ["helm", "template", "otel", str(CHART), "-f", str(common)]
    for value in sets:
        cmd += ["--set", value]
    out = run(cmd)
    assert out.returncode == 0, out.stderr
    return [doc for doc in yaml.safe_load_all(out.stdout) if doc]


def collectors(docs: list[dict]) -> list[tuple[str, dict, dict[str, str]]]:
    """Each collector workload's name, container and config files."""
    files = {d["metadata"]["name"]: d["data"] for d in docs if d["kind"] == "ConfigMap"}
    found = []
    for doc in docs:
        if doc["kind"] not in ("Deployment", "DaemonSet"):
            continue
        spec = doc["spec"]["template"]["spec"]
        container = spec["containers"][0]
        if "opentelemetry-collector" not in container["image"]:
            continue
        (config,) = [
            v["configMap"]["name"] for v in spec["volumes"] if v["name"] == "config"
        ]
        found.append((doc["metadata"]["name"], container, files[config]))
    return found


@pytest.mark.parametrize("case", CASES)
def test_the_pinned_collector_accepts_what_the_chart_passes_it(
    case: str, tmp_path: Path
) -> None:
    workloads = collectors(render(CASES[case]))
    assert len(workloads) == (2 if case == "default" else 3)
    account = tmp_path / "account"
    account.mkdir()
    for file in ("token", "ca.crt", "namespace"):
        (account / file).write_text("placeholder", encoding="utf-8")
    for name, container, files in workloads:
        config_dir = tmp_path / name
        config_dir.mkdir()
        for file, text in files.items():
            (config_dir / file).write_text(text, encoding="utf-8", newline="\n")
        cmd = ["docker", "run", "--rm", "-v", f"{config_dir}:{CONFIG_DIR}:ro"]
        cmd += ["-v", f"{account}:{ACCOUNT_DIR}:ro"]
        for mount in container["volumeMounts"]:
            if mount["name"] != "config":
                cmd += ["--tmpfs", mount["mountPath"]]
        for var in container.get("env", []):
            value = var.get("value") or SECRETS.get(var["name"], "placeholder")
            cmd += ["-e", f"{var['name']}={value}"]
        out = run([*cmd, container["image"], "validate", *container["args"]])
        assert out.returncode == 0, f"{name}: {out.stderr[-2000:]}"
