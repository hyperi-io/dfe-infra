#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_relay_site_alerts.py
#  Purpose:      Assert the remote site alerts render as a PrometheusRule only
#                for a relay, on a cluster that serves the PrometheusRule API.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""dfe-extras' PrometheusRules for remote sites, on dfe-receiver and dfe-fetcher.

python3 -m pytest scripts/tests/test_relay_site_alerts.py -q
"""

import subprocess
from pathlib import Path

import pytest
import yaml

from _charts import REPO_ROOT, chart_dir
from _weave import helm

VALUES = REPO_ROOT / "argocd" / "values"
APPS = VALUES / "apps"
LAYERS = [
    VALUES / "common.yaml",
    VALUES / "local.yaml",
    VALUES / "profile-single.yaml",
    APPS / "_common.yaml",
]
APP = APPS / "dfe-receiver"
RELAY_LAYERS = [APP / "relay-true.yaml", APP / "relay-true-single.yaml"]
RULE_API = "monitoring.coreos.com/v1/PrometheusRule"


def _render(
    tmp_path: Path,
    *,
    app: str = "dfe-receiver",
    relay: bool = True,
    api: bool = True,
    overlay: str = "",
) -> subprocess.CompletedProcess[str]:
    deployer = tmp_path / "deployer.yaml"
    deployer.write_text(overlay, encoding="utf-8", newline="\n")
    is_relay = relay and app == "dfe-receiver"
    relay_layers = [p for p in RELAY_LAYERS if is_relay and p.is_file()]
    cmd = [
        helm(),
        "template",
        app,
        str(chart_dir("dfe-extras")),
        "--namespace",
        "dfe",
        "--set",
        f"chartName={app}",
        "--set",
        "global.registry=ghcr.io/hyperi-io",
        "--set-string",
        f"relay.ready={str(is_relay).lower()}",
    ]
    if api:
        cmd += ["--api-versions", RULE_API]
    for layer in [*LAYERS, APPS / app / "values.yaml", *relay_layers, deployer]:
        cmd += ["-f", str(layer)]
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", check=False
    )


def _rules(out: subprocess.CompletedProcess[str]) -> dict[str, dict]:
    assert out.returncode == 0, out.stderr
    return {
        rule["alert"]: rule
        for doc in yaml.safe_load_all(out.stdout)
        if doc and doc["kind"] == "PrometheusRule"
        for group in doc["spec"]["groups"]
        for rule in group["rules"]
    }


def _one_line(rule: dict) -> str:
    return " ".join(rule["expr"].split())


def test_a_relay_gets_both_alerts(tmp_path: Path) -> None:
    rules = _rules(_render(tmp_path))

    assert sorted(rules) == ["DfeRelaySiteNotStoring", "DfeRelaySiteSilent"]
    assert {r["labels"]["severity"] for r in rules.values()} == {"warning"}
    assert {r["for"] for r in rules.values()} == {"5m"}
    assert _one_line(rules["DfeRelaySiteSilent"]).endswith("> 900")
    assert "> 1800 and on" in _one_line(rules["DfeRelaySiteNotStoring"])


@pytest.mark.parametrize(
    "without",
    [
        pytest.param({"api": False}, id="no-prometheus-operator"),
        pytest.param({"relay": False}, id="no-relay"),
        pytest.param(
            {"overlay": "relayAlerts:\n  enabled: false\n"}, id="switched-off"
        ),
    ],
)
def test_no_rule_renders_where_it_is_not_wanted(tmp_path: Path, without: dict) -> None:
    assert _rules(_render(tmp_path))
    assert _rules(_render(tmp_path, **without)) == {}


def test_the_times_and_severities_are_chart_values(tmp_path: Path) -> None:
    overlay = (
        "relayAlerts:\n"
        "  silent: {afterSeconds: 600, for: 2m, severity: critical}\n"
        "  notStoring: {afterSeconds: 7200, for: 10m, severity: info}\n"
    )
    rules = _rules(_render(tmp_path, overlay=overlay))
    silent, stuck = rules["DfeRelaySiteSilent"], rules["DfeRelaySiteNotStoring"]

    assert (silent["for"], silent["labels"]["severity"]) == ("2m", "critical")
    assert (stuck["for"], stuck["labels"]["severity"]) == ("10m", "info")
    assert _one_line(silent).endswith("> 600")
    assert "<= 600)" in _one_line(stuck)
    assert "> 7200 and on" in _one_line(stuck)
    assert "<= 7200 )" in _one_line(stuck)


def test_expected_fail_a_misspelt_setting_is_refused(tmp_path: Path) -> None:
    out = _render(tmp_path, overlay="relayAlerts:\n  silent:\n    afterSecond: 600\n")

    assert out.returncode != 0
    assert "afterSecond" in out.stderr


def test_signed_files_alerts_are_dfe_fetchers(tmp_path: Path) -> None:
    rules = _rules(_render(tmp_path, app="dfe-fetcher"))
    overlay = (
        "signedFilesAlerts:\n"
        "  silent: {for: 2m, severity: critical}\n"
        "  missing: {for: 1h, severity: info}\n"
    )
    changed = _rules(_render(tmp_path, app="dfe-fetcher", overlay=overlay))

    assert {name: _one_line(rule) for name, rule in rules.items()} == {
        "DfeSignedFilesSiteSilent": "max by (namespace, site) (signed_files_site_quiet) > 0",
        "DfeSignedFilesMissing": "max by (namespace, site) (signed_files_missing) > 0",
    }
    assert {r["for"] for r in rules.values()} == {"5m"}
    assert {n: (r["for"], r["labels"]["severity"]) for n, r in changed.items()} == {
        "DfeSignedFilesSiteSilent": ("2m", "critical"),
        "DfeSignedFilesMissing": ("1h", "info"),
    }


@pytest.mark.parametrize(
    "without",
    [
        pytest.param({"api": False}, id="no-prometheus-operator"),
        pytest.param(
            {"overlay": "signedFilesAlerts:\n  enabled: false\n"}, id="switched-off"
        ),
    ],
)
def test_no_signed_files_rule_where_it_is_not_wanted(
    tmp_path: Path, without: dict
) -> None:
    assert _rules(_render(tmp_path, app="dfe-fetcher", **without)) == {}
