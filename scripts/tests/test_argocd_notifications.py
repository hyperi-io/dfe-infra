#  Project:      dfe-infra
#  File:         test_argocd_notifications.py
#  Purpose:      Prove Argo CD reports a broken app and stays quiet for a
#                healthy or starting one, through Argo CD's own rule engine.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""bootstrap/argocd-notifications.yaml, evaluated by `argocd admin notifications`.

The chart writes notifiers, triggers and templates into argocd-notifications-cm
unchanged, so the ConfigMap is built here from the values file with no cluster
and no chart download. The engine cases skip where the argocd CLI is absent.
"""

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
VALUES = REPO_ROOT / "bootstrap" / "argocd-notifications.yaml"
ARGOCD_URL = "https://argocd.dfe.example.com"
TRIGGERS = ("on-health-degraded", "on-sync-failed", "on-comparison-error")

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import render_dial  # noqa: E402

needs_argocd = pytest.mark.requires_tool("argocd")


def _finished(minutes_ago: int) -> str:
    then = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return then.strftime("%Y-%m-%dT%H:%M:%SZ")


def _status(
    health: str,
    sync: str,
    phase: str = "",
    minutes_ago: int = 60,
    error: str = "",
    at: dict | None = None,
) -> dict:
    """An Application status whose sync, or whose error, dates from minutes_ago."""
    status: dict = {
        "health": {"status": health},
        "sync": {"status": sync, **(at or {})},
    }
    if phase:
        status["operationState"] = {"phase": phase, "message": 'job "a" said no'}
        if phase != "Running":
            status["operationState"]["finishedAt"] = _finished(minutes_ago)
    if error:
        status["conditions"] = [
            {
                "type": "ComparisonError",
                "message": error,
                "lastTransitionTime": _finished(minutes_ago),
            }
        ]
    return status


# Each status is built inside its test: a full run outlasts the triggers' own delays.
CASES = {
    "healthy": (partial(_status, "Healthy", "Synced", "Succeeded"), set()),
    "degraded": (
        partial(_status, "Degraded", "Synced", "Succeeded", at={"revision": "a1b2"}),
        {"on-health-degraded"},
    ),
    "still-starting": (partial(_status, "Degraded", "Synced", "Succeeded", 13), set()),
    "mid-sync": (partial(_status, "Degraded", "OutOfSync", "Running"), set()),
    "never-synced": (partial(_status, "Degraded", "Synced"), {"on-health-degraded"}),
    "sync-failed": (
        partial(
            _status,
            "Healthy",
            "OutOfSync",
            "Failed",
            at={"revisions": ["2.14.83", "a1b2"]},
        ),
        {"on-sync-failed"},
    ),
    "cannot-render": (
        partial(_status, "Healthy", "Synced", error='bad "chart"'),
        {"on-comparison-error"},
    ),
    "git-host-still-starting": (
        partial(
            _status, "Healthy", "Unknown", minutes_ago=2, error="connection refused"
        ),
        set(),
    ),
    "just-created": (lambda: None, set()),
}


def _notifications() -> dict:
    return yaml.safe_load(VALUES.read_text(encoding="utf-8"))["notifications"]


def _argocd(tmp_path: Path, status: dict | None, *args: str) -> str:
    values = _notifications()
    config = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "argocd-notifications-cm", "namespace": "argocd"},
        "data": {
            "context": yaml.safe_dump({"argocdUrl": ARGOCD_URL}),
            **values["notifiers"],
            **values["triggers"],
            **values["templates"],
        },
    }
    app = {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Application",
        "metadata": {"name": "dfe-loader", "namespace": "argocd"},
        "spec": {"project": "dfe-apps"},
    }
    if status is not None:
        app["status"] = status
    # The CLI parses a kubeconfig before it reads the files, and dials nothing.
    nowhere = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "none",
        "contexts": [{"name": "none", "context": {"cluster": "none", "user": "none"}}],
        "clusters": [
            {"name": "none", "cluster": {"server": "https://cluster.invalid"}}
        ],
        "users": [{"name": "none", "user": {"token": "none"}}],
    }
    docs = {"cm.yaml": config, "app.yaml": app, "nowhere.yaml": nowhere}
    for name, doc in docs.items():
        (tmp_path / name).write_text(yaml.safe_dump(doc), encoding="utf-8")
    done = subprocess.run(
        [
            "argocd",
            "admin",
            "notifications",
            *args,
            str(tmp_path / "app.yaml"),
            "--config-map",
            str(tmp_path / "cm.yaml"),
            "--secret",
            ":empty",
            "--kubeconfig",
            str(tmp_path / "nowhere.yaml"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    # A condition that errors still answers false and exits 0.
    assert "failed to execute" not in done.stdout + done.stderr
    return done.stdout


@needs_argocd
@pytest.mark.parametrize("case", CASES)
def test_each_trigger_fires_only_for_its_own_problem(case: str, tmp_path: Path) -> None:
    build, want = CASES[case]
    status = build()
    fired = set()
    for trigger in TRIGGERS:
        out = _argocd(tmp_path, status, "trigger", "run", trigger)
        assert "true" in out or "false" in out, out
        if "true" in out:
            fired.add(trigger)
    assert fired == want


@needs_argocd
@pytest.mark.parametrize("case", CASES)
def test_the_message_names_the_app_its_state_and_revision_and_no_error_text(
    case: str, tmp_path: Path
) -> None:
    status = CASES[case][0]()
    out = _argocd(tmp_path, status, "template", "notify", "deploy-problem")
    status = status or {}
    body = json.loads(out[out.index("{") : out.rindex("}") + 1])
    body = json.loads(body["body"]) if "body" in body else body
    assert body["app"] == "dfe-loader"
    assert body["url"] == f"{ARGOCD_URL}/applications/argocd/dfe-loader"
    assert body["health"] == status.get("health", {}).get("status", "Unknown")
    at = status.get("sync", {})
    revision = ", ".join(at.get("revisions", [at.get("revision", "unknown")]))
    assert body["revision"] == revision
    for named in ("dfe-loader", body["health"], body["sync"], revision, body["url"]):
        assert named in body["text"]
    # A render error can quote a value, and whoever reads the channel would see it.
    said = [c["message"] for c in status.get("conditions", [])]
    if "operationState" in status:
        said.append(status["operationState"]["message"])
    sent = json.dumps(body)
    assert not [text for text in said if json.dumps(text)[1:-1] in sent]


def _dial(environment: str, backend: str, ref: str) -> dict[str, object]:
    return {
        "tags": {"environment": environment},
        "secrets": {"backend": backend},
        "notifications": {"webhook_ref": ref},
    }


@pytest.mark.parametrize(
    ("environment", "backend", "ref", "refusal"),
    [
        ("prod", "aws-sm", "", "tells nobody"),
        ("prod", "openbao", "", "tells nobody"),
        # Blank lets stack-deploy choose, so the refusal has to offer none.
        ("prod", "", "", "or set secrets.backend none"),
        ("prod", "", "notify/deploy", None),
        ("prod", "openbao", "notify/deploy", None),
        ("prod", "none", "", None),
        ("test", "openbao", "", None),
        ("test", "none", "notify/deploy", "has no store"),
    ],
)
def test_the_dial_refuses_a_silent_production_and_a_webhook_with_no_store(
    environment: str, backend: str, ref: str, refusal: str | None
) -> None:
    dial = _dial(environment, backend, ref)
    if refusal is None:
        render_dial._notification_refusals(dial)
        return
    with pytest.raises(render_dial.DialError, match=refusal):
        render_dial._notification_refusals(dial)


def test_the_dial_names_the_env_key_bootstrap_reads() -> None:
    updates = render_dial._env_updates(_dial("test", "openbao", "notify/deploy"))
    assert updates["DFE_NOTIFICATIONS_WEBHOOK_REF"] == "notify/deploy"
    # Blanked in the dial, it has to go from an env file an earlier render wrote.
    updates = render_dial._env_updates(_dial("test", "openbao", ""))
    assert updates["DFE_NOTIFICATIONS_WEBHOOK_REF"] == ""
