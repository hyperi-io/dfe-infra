#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_should_install.py
#  Purpose:      Prove bootstrap.sh upgrades the operators it installed and
#                adopts every other, whatever names its deployment
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for bootstrap.sh's dfe_should_install.

The gate decides adopt-or-install from the CRD and the operator's deployment. The
Helm chart names the deployment one thing and the upstream plain-manifest install
another (MetalLB's is `controller`, the chart's `metallb-controller`), so a
manifest install read as a lingering CRD and got a second controller beside it.
Each case runs the gate as bootstrap.sh calls it for the operator, against a fake
kubectl holding the cluster in a fixture.

    python3 -m pytest scripts/tests/test_should_install.py -q
"""

import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from _bootstrap import function_lines

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "bootstrap"))
import helm_releases  # noqa: E402

BOOTSTRAP = REPO_ROOT / "bootstrap" / "bootstrap.sh"
HELPERS = (
    "dfe_have_crd",
    "dfe_have_ready_deploy",
    "dfe_installed_by_bootstrap",
    "dfe_should_install",
)

FAKE_KUBECTL = """#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
fixture = json.load(open(os.environ["FAKE_FIXTURE"], encoding="utf-8"))
if args[:2] == ["get", "crd"]:
    sys.exit(0 if args[2] in fixture["crds"] else 1)
if args[:2] == ["get", "ns"]:
    annotations = fixture.get("namespaces", {}).get(args[2])
    if annotations is None:
        sys.exit(1)
    wanted = "dfe.hyperi.io/installed-by-bootstrap"
    escaped = wanted.replace(".", "\\\\.")
    assert args[3:] == ["-o", "jsonpath={.metadata.annotations." + escaped + "}"], args
    print(annotations.get(wanted, ""), end="")
    sys.exit(0)
if args[:4] == ["-n", "argocd", "get", "svc"]:
    labels = fixture.get("services", {}).get(args[4])
    if labels is None:
        sys.exit(1)
    print(labels.get("app.kubernetes.io/part-of", "") + "/" + labels.get("app.kubernetes.io/component", ""), end="")
    sys.exit(0)
if args[0] == "-n" and args[2:4] == ["get", "deploy"]:
    ns = args[1]
    here = [d for d in fixture["deployments"] if d["ns"] == ns]
    if "-l" not in args:
        sys.exit(0 if any(d["name"] == args[4] for d in here) else 1)
    wanted = dict(pair.split("=", 1) for pair in args[args.index("-l") + 1].split(","))
    for d in here:
        if all(d["labels"].get(k) == v for k, v in wanted.items()):
            print(d.get("ready", ""))
    sys.exit(0)
sys.exit(1)
"""


# bootstrap.sh's own definition of the ownership annotation, for the helpers that read it.
OWNED_LINE = next(
    line
    for line in BOOTSTRAP.read_text(encoding="utf-8").splitlines()
    if line.startswith("DFE_OWNED_ANNOTATION=")
)


# The `dfe_should_install ...` call each operator's step makes, read out of bootstrap.sh.
def gate_call(name: str) -> str:
    text = BOOTSTRAP.read_text(encoding="utf-8").replace("\\\n", " ")
    match = re.search(rf"if (dfe_should_install {re.escape(name)} [^;]+); then", text)
    assert match, name
    return re.sub(r"\s+", " ", match.group(1))


def run_gate(tmp_path: Path, name: str, fixture: dict, env: dict | None = None):
    """rc and output of the gate for operator `name` against `fixture`."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    kubectl = bindir / "kubectl"
    kubectl.write_text(FAKE_KUBECTL, encoding="utf-8", newline="\n")
    kubectl.chmod(0o755)
    (tmp_path / "fixture.json").write_text(json.dumps(fixture), encoding="utf-8")
    lines = BOOTSTRAP.read_text(encoding="utf-8").splitlines()
    helpers = [line for helper in HELPERS for line in function_lines(lines, helper)]
    script = "\n".join(
        ["set -uo pipefail", OWNED_LINE, *helpers, f'{gate_call(name)}; echo "rc=$?"']
    )
    out = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_FIXTURE": str(tmp_path / "fixture.json"),
            **(env or {}),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    rc = int(re.search(r"rc=(\d+)", out.stdout).group(1))
    return rc, out.stdout


INSTALL, ADOPT = 0, 1
METALLB_CRD = "ipaddresspools.metallb.io"
CERT_MANAGER_CRD = "certificates.cert-manager.io"
ESO_CRD = "clustersecretstores.external-secrets.io"

CASES = [
    pytest.param(
        "metallb",
        [METALLB_CRD],
        [
            {
                "ns": "metallb-system",
                "name": "metallb-controller",
                "labels": {},
                "ready": "1",
            }
        ],
        ADOPT,
        id="metallb_chart_named_deployment",
    ),
    pytest.param(
        "metallb",
        [METALLB_CRD],
        [
            {
                "ns": "metallb-system",
                "name": "controller",
                "labels": {"app": "metallb", "component": "controller"},
                "ready": "1",
            }
        ],
        ADOPT,
        id="metallb_upstream_manifest",
    ),
    pytest.param(
        "metallb",
        [METALLB_CRD],
        [
            {
                "ns": "metallb-system",
                "name": "controller",
                "labels": {
                    "app.kubernetes.io/name": "metallb",
                    "app.kubernetes.io/component": "controller",
                },
                "ready": "2",
            }
        ],
        ADOPT,
        id="metallb_renamed_chart_release",
    ),
    pytest.param(
        "cert-manager",
        [CERT_MANAGER_CRD],
        [
            {
                "ns": "cert-manager",
                "name": "cm-controller",
                "labels": {"app.kubernetes.io/name": "cert-manager"},
                "ready": "1",
            }
        ],
        ADOPT,
        id="cert_manager_manifest_under_another_name",
    ),
    pytest.param(
        "external-secrets",
        [ESO_CRD],
        [
            {
                "ns": "external-secrets",
                "name": "eso",
                "labels": {"app.kubernetes.io/name": "external-secrets"},
                "ready": "1",
            }
        ],
        ADOPT,
        id="external_secrets_manifest_under_another_name",
    ),
    pytest.param(
        "metallb",
        [METALLB_CRD],
        [
            {
                "ns": "metallb-system",
                "name": "controller",
                "labels": {"app": "metallb", "component": "controller"},
                "ready": "",
            }
        ],
        INSTALL,
        id="labelled_deployment_with_no_ready_replica",
    ),
    pytest.param(
        "metallb",
        [METALLB_CRD],
        [
            {
                "ns": "kube-system",
                "name": "controller",
                "labels": {"app": "metallb", "component": "controller"},
                "ready": "1",
            }
        ],
        INSTALL,
        id="labelled_deployment_in_another_namespace",
    ),
    pytest.param(
        "metallb",
        [METALLB_CRD],
        [
            {
                "ns": "metallb-system",
                "name": "speaker-ui",
                "labels": {"app": "other"},
                "ready": "1",
            }
        ],
        INSTALL,
        id="unrelated_deployment_in_the_namespace",
    ),
    pytest.param(
        "metallb", [METALLB_CRD], [], INSTALL, id="lingering_crd_and_nothing_else"
    ),
    pytest.param(
        "cert-manager",
        [],
        [{"ns": "cert-manager", "name": "cert-manager", "labels": {}, "ready": "1"}],
        INSTALL,
        id="no_crd",
    ),
]


@pytest.mark.parametrize(("name", "crds", "deployments", "want"), CASES)
def test_the_gate_adopts_a_running_operator_whatever_installed_it(
    tmp_path, name, crds, deployments, want
):
    rc, _ = run_gate(tmp_path, name, {"crds": crds, "deployments": deployments})

    assert rc == want


def test_a_forced_install_wins_over_a_running_operator(tmp_path):
    fixture = {
        "crds": [METALLB_CRD],
        "deployments": [
            {
                "ns": "metallb-system",
                "name": "controller",
                "labels": {"app": "metallb", "component": "controller"},
                "ready": "1",
            }
        ],
    }

    rc, out = run_gate(tmp_path, "metallb", fixture, env={"DFE_FORCE_INSTALL": "true"})

    assert rc == INSTALL
    assert "DFE_FORCE_INSTALL" in out


def test_the_adoption_names_why_it_skipped_the_install(tmp_path):
    fixture = {
        "crds": [METALLB_CRD],
        "deployments": [
            {
                "ns": "metallb-system",
                "name": "controller",
                "labels": {"app": "metallb", "component": "controller"},
                "ready": "1",
            }
        ],
    }

    _, out = run_gate(tmp_path, "metallb", fixture)

    assert "ADOPT" in out
    assert "under another name" in out


OWNED = {"dfe.hyperi.io/installed-by-bootstrap": "true"}
OWNED_CASES = [
    pytest.param(
        "cert-manager",
        CERT_MANAGER_CRD,
        "cert-manager",
        "cert-manager",
        id="cert_manager",
    ),
    pytest.param(
        "external-secrets",
        ESO_CRD,
        "external-secrets",
        "external-secrets",
        id="external_secrets",
    ),
    pytest.param(
        "metallb", METALLB_CRD, "metallb-system", "metallb-controller", id="metallb"
    ),
]


@pytest.mark.parametrize(("name", "crd", "ns", "deploy"), OWNED_CASES)
@pytest.mark.parametrize(
    ("annotations", "want"),
    [
        pytest.param(OWNED, INSTALL, id="annotated_upgrades"),
        pytest.param({}, ADOPT, id="unannotated_adopts"),
        pytest.param(
            {"dfe.hyperi.io/installed-by-bootstrap": "false"},
            ADOPT,
            id="annotation_not_true_adopts",
        ),
    ],
)
def test_a_second_run_upgrades_only_what_bootstrap_installed(
    tmp_path, name, crd, ns, deploy, annotations, want
):
    fixture = {
        "crds": [crd],
        "deployments": [{"ns": ns, "name": deploy, "labels": {}, "ready": "1"}],
        "namespaces": {ns: annotations},
    }

    rc, out = run_gate(tmp_path, name, fixture)

    assert rc == want, out
    assert ("UPGRADE in place" in out) == (want == INSTALL), out


# (operator, namespace) for each step that installs with helm and gates on the annotation.
HELM_STEPS = [
    ("cert-manager", "cert-manager"),
    ("external-secrets", "external-secrets"),
    ("metallb", "metallb-system"),
]


@pytest.mark.parametrize(("name", "ns"), HELM_STEPS)
def test_every_gated_install_marks_its_namespace(name, ns):
    """The gate reads the namespace the install annotates, or a second run adopts its own release."""
    call = gate_call(name).split()
    text = BOOTSTRAP.read_text(encoding="utf-8")

    assert call[3] == ns
    assert (
        f'run kubectl annotate namespace {ns} "${{DFE_OWNED_ANNOTATION}}=true" --overwrite'
        in text
    )


def test_bootstrap_destroy_and_dfe_ops_name_the_same_annotation():
    destroy = (REPO_ROOT / "bootstrap" / "destroy.sh").read_text(encoding="utf-8")
    escaped = re.search(r"^OWNED_ANNOTATION='([^']+)'", destroy, re.M).group(1)
    owned = OWNED_LINE.split("=", 1)[1].strip("'")

    assert owned == helm_releases.OWNED_ANNOTATION
    assert escaped.replace("\\.", ".") == owned


def run_valkey(tmp_path: Path, services: dict, service: str = "valkey") -> int:
    """rc of bootstrap.sh's dfe_bootstrap_valkey for `service` against `services`."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    kubectl = bindir / "kubectl"
    kubectl.write_text(FAKE_KUBECTL, encoding="utf-8", newline="\n")
    kubectl.chmod(0o755)
    (tmp_path / "fixture.json").write_text(
        json.dumps({"crds": [], "deployments": [], "services": services}),
        encoding="utf-8",
    )
    lines = BOOTSTRAP.read_text(encoding="utf-8").splitlines()
    helper = function_lines(lines, "dfe_bootstrap_valkey")
    script = "\n".join(
        ["set -uo pipefail", *helper, f'dfe_bootstrap_valkey {service}; echo "rc=$?"']
    )
    out = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_FIXTURE": str(tmp_path / "fixture.json"),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return int(re.search(r"rc=(\d+)", out.stdout).group(1))


def _template_labels(kind: str) -> dict:
    docs = yaml.safe_load_all(
        (REPO_ROOT / "bootstrap" / "templates" / "valkey.yaml").read_text(
            encoding="utf-8"
        )
    )
    return next(d for d in docs if d["kind"] == kind)["metadata"]["labels"]


@pytest.mark.parametrize(
    ("services", "want"),
    [
        pytest.param({"valkey": "template"}, 0, id="the_template_service_is_ours"),
        pytest.param(
            {"valkey": {"app.kubernetes.io/part-of": "argocd"}},
            1,
            id="part_of_argocd_alone_is_not",
        ),
        pytest.param(
            {"valkey": {"app.kubernetes.io/name": "valkey"}},
            1,
            id="another_cache_named_valkey_is_adopted",
        ),
        pytest.param({}, 1, id="no_service"),
    ],
)
def test_valkey_is_upgraded_only_when_the_template_made_it(tmp_path, services, want):
    if services.get("valkey") == "template":
        services = {"valkey": _template_labels("Service")}

    assert run_valkey(tmp_path, services) == want


def _dfe_ops():
    loader = importlib.machinery.SourceFileLoader(
        "dfeops_should_install", str(REPO_ROOT / "scripts" / "dfe-ops")
    )
    spec = importlib.util.spec_from_loader("dfeops_should_install", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["dfeops_should_install"] = module
    loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("rc", "items", "want"),
    [
        pytest.param(
            0,
            [
                {"metadata": {"name": "cert-manager", "annotations": OWNED}},
                {"metadata": {"name": "external-secrets", "annotations": {}}},
                {"metadata": {"name": "metallb-system"}},
            ],
            {"cert-manager"},
            id="only_the_annotated_namespace",
        ),
        pytest.param(1, [], set(), id="kubectl_cannot_list"),
    ],
)
def test_preflight_previews_upgrade_for_the_namespaces_the_gate_upgrades(
    monkeypatch, rc, items, want
):
    dfe_ops = _dfe_ops()
    monkeypatch.setattr(
        dfe_ops, "_kubectl_json", lambda _base, *_args: (rc, {"items": items}, "")
    )

    assert dfe_ops._bootstrap_owned_namespaces([]) == want
