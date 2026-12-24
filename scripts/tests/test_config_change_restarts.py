#  Project:      dfe-infra
#  File:         scripts/tests/test_config_change_restarts.py
#  Purpose:      A changed ConfigMap restarts the pods that read it
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""A changed ConfigMap has to restart the pods that read it.

Kubernetes never updates a subPath mount in a running pod, and a server that
reads its config once at start ignores a file that does change. So a workload
that mounts its own chart's ConfigMap carries a hash of it, or a Reloader
annotation, on the pod template.

Needs `helm` on PATH.
"""

import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
VALUES = REPO_ROOT / "argocd" / "values"
CHARTS = sorted(
    path.parent.name
    for path in (REPO_ROOT / "helm" / "charts").glob("*/Chart.yaml")
    if yaml.safe_load(path.read_text(encoding="utf-8")).get("type") != "library"
    # Emits no object, and refuses to render without a cluster secret's facts
    and path.parent.name != "required-values"
)
PROFILES = ("slim", "single", "scale")
WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet")


def render(chart: str, profile: str, *sets: str) -> list[dict]:
    cmd = ["helm", "template", chart, str(REPO_ROOT / "helm" / "charts" / chart)]
    for name in ("common", "local", f"profile-{profile}"):
        cmd += ["-f", str(VALUES / f"{name}.yaml")]
    for item in ("appNamespace=dfe", *sets):
        cmd += ["--set", item]
    done = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return [doc for doc in yaml.safe_load_all(done.stdout) if doc]


def restarts_on_change(workload: dict) -> bool:
    metas = (workload["metadata"], workload["spec"]["template"]["metadata"])
    keys = [key for meta in metas for key in meta.get("annotations") or {}]
    return any("checksum/" in key or "reloader" in key for key in keys)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("chart", CHARTS)
def test_a_workload_restarts_when_its_config_changes(chart: str, profile: str) -> None:
    docs = render(chart, profile)
    own = {doc["metadata"]["name"] for doc in docs if doc["kind"] == "ConfigMap"}
    stale = []
    for doc in docs:
        if doc["kind"] not in WORKLOADS:
            continue
        volumes = doc["spec"]["template"]["spec"].get("volumes") or []
        mounted = {v["configMap"]["name"] for v in volumes if "configMap" in v}
        if mounted & own and not restarts_on_change(doc):
            stale.append(f"{doc['kind']} {doc['metadata']['name']}")
    assert not stale, f"{stale} keep running on their old config"


@pytest.mark.parametrize(
    ("chart", "name", "change", "restarts"),
    [
        ("clickhouse-cluster", "dfe-clickhouse", "clickhouse.serverLog.count=4", True),
        (
            "clickhouse-cluster",
            "dfe-clickhouse",
            "clickhouse.resources.requests.cpu=2",
            False,
        ),
        ("kafka", "dfe-kafka", "kafka.profile.single.autoCreateTopics=changed", True),
        (
            "kafbat",
            "dfe-kafbat",
            "kafka.tls.bootstrapServers=elsewhere.example:9093",
            True,
        ),
    ],
)
def test_the_pod_template_moves_with_the_config(
    chart: str, name: str, change: str, restarts: bool
) -> None:
    def template(*sets: str) -> dict:
        (found,) = [
            doc
            for doc in render(chart, "single", *sets)
            if doc["kind"] in WORKLOADS and doc["metadata"]["name"] == name
        ]
        return found["spec"]["template"]["metadata"].get("annotations") or {}

    assert (template() != template(change)) is restarts
