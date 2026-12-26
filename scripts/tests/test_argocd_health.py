#  Project:      dfe-infra
#  File:         test_argocd_health.py
#  Purpose:      Prove Argo CD calls Redpanda's resources Healthy only once the
#                operator does, through Argo CD's own health engine.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""bootstrap/argocd-health.yaml, evaluated by `argocd admin settings`.

The chart writes configs.cm into argocd-cm unchanged, so the ConfigMap is built here
with no cluster. The engine cases skip where the argocd CLI is absent.
"""

import subprocess
from pathlib import Path

import pytest
import yaml

from _charts import chart_dir

REPO_ROOT = Path(__file__).resolve().parents[2]
VALUES = REPO_ROOT / "bootstrap" / "argocd-health.yaml"
PREFIX = "resource.customizations.health."


def _checks() -> dict[str, str]:
    return yaml.safe_load(VALUES.read_text(encoding="utf-8"))["configs"]["cm"]


def _health(tmp_path: Path, kind: str, conditions: list[dict] | None) -> str:
    """What Argo CD prints for one resource of this kind with these conditions."""
    resource: dict = {
        "apiVersion": "cluster.redpanda.com/v1alpha2",
        "kind": kind,
        "metadata": {"name": "dfe-kafka", "namespace": "strimzi"},
    }
    if conditions is not None:
        resource["status"] = {"conditions": conditions}
    argocd_cm = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": "argocd-cm",
            "namespace": "argocd",
            "labels": {"app.kubernetes.io/part-of": "argocd"},
        },
        "data": _checks(),
    }
    for name, doc in (("cm.yaml", argocd_cm), ("resource.yaml", resource)):
        (tmp_path / name).write_text(yaml.safe_dump(doc), encoding="utf-8")
    done = subprocess.run(
        [
            "argocd",
            "admin",
            "settings",
            "resource-overrides",
            "health",
            str(tmp_path / "resource.yaml"),
            "--argocd-cm-path",
            str(tmp_path / "cm.yaml"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


@pytest.mark.requires_tool("argocd")
@pytest.mark.parametrize(
    ("kind", "conditions", "want"),
    [
        ("Redpanda", None, "Progressing"),
        ("Redpanda", [{"type": "Ready", "status": "False"}], "Progressing"),
        ("Redpanda", [{"type": "LicenseValid", "status": "True"}], "Progressing"),
        ("Redpanda", [{"type": "Ready", "status": "True"}], "Progressing"),
        ("Redpanda", [{"type": "Healthy", "status": "True"}], "Progressing"),
        (
            "Redpanda",
            [
                {"type": "Ready", "status": "True"},
                {"type": "Healthy", "status": "False"},
            ],
            "Degraded",
        ),
        (
            "Redpanda",
            [
                {"type": "Ready", "status": "True"},
                {"type": "Healthy", "status": "True"},
            ],
            "Healthy",
        ),
        ("User", None, "Progressing"),
        ("User", [{"type": "Synced", "status": "False"}], "Progressing"),
        ("User", [{"type": "Synced", "status": "True"}], "Healthy"),
    ],
)
def test_a_redpanda_resource_takes_its_health_from_its_operator(
    kind: str, conditions: list[dict] | None, want: str, tmp_path: Path
) -> None:
    said = [{**c, "message": "as the operator put it"} for c in conditions or []]
    out = _health(tmp_path, kind, said or None)
    assert f"STATUS: {want}" in out, out


def test_every_redpanda_kind_the_chart_makes_has_a_check() -> None:
    kinds = {
        doc["kind"]
        for template in (chart_dir("kafka") / "templates").glob("redpanda*.yaml")
        for doc in [_head(template)]
        if doc["apiVersion"].partition("/")[0] == "cluster.redpanda.com"
    }
    assert {f"{PREFIX}cluster.redpanda.com_{kind}" for kind in kinds} == set(_checks())


def _head(template: Path) -> dict[str, str]:
    """The apiVersion and kind a one-document template opens with."""
    return dict(
        line.split(": ", 1)
        for line in template.read_text(encoding="utf-8").splitlines()
        if line.startswith(("apiVersion: ", "kind: "))
    )
