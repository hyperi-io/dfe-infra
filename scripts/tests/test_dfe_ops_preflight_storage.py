#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_dfe_ops_preflight_storage.py
#  Purpose:      Prove preflight's storage verdict agrees with what bootstrap
#                does: a fresh EKS cluster with only gp2 passes, because
#                bootstrap creates the named class there, while the same
#                missing class off AWS is still refused. And that Redpanda on
#                scale is told when it has fewer nodes than brokers.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for dfe-ops `_storage_class_verdict`, the preflight storage check.

Offline: the StorageClass list arrives as arguments, so nothing calls kubectl.

    python3 -m pytest scripts/tests/test_dfe_ops_preflight_storage.py -q
"""

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest

from _expect import expect

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

_loader = importlib.machinery.SourceFileLoader(
    "dfeops_storage", str(REPO_ROOT / "scripts" / "dfe-ops")
)
_spec = importlib.util.spec_from_loader("dfeops_storage", _loader)
dfeops = importlib.util.module_from_spec(_spec)
sys.modules["dfeops_storage"] = dfeops
_loader.exec_module(dfeops)
verdict = dfeops._storage_class_verdict


def test_fresh_eks_with_only_gp2_passes() -> None:
    level, msg = verdict("gp3", "aws", ["gp2"], [])
    expect("a missing gp3 on AWS is ok", level == "ok", f"got {level}: {msg}")
    expect("the message says bootstrap creates it", "bootstrap creates it" in msg, msg)


def test_a_missing_named_class_off_aws_is_refused() -> None:
    level, msg = verdict("gp3", "gcp", ["standard-rwo"], ["standard-rwo"])
    expect("a missing class on GCP fails", level == "fail", f"got {level}: {msg}")
    expect("the message lists what exists", "standard-rwo" in msg, msg)


def test_a_missing_named_class_with_no_cloud_is_refused() -> None:
    level, _ = verdict("fast-ssd", "", ["local-path"], [])
    expect("on-prem with the wrong class fails", level == "fail", f"got {level}")


CONTROL_PLANE = {"key": "node-role.kubernetes.io/control-plane", "effect": "NoSchedule"}
BROKER_POOL = {
    "key": "dfe.hyperi.io/workload",
    "value": "kafka-broker",
    "effect": "NoSchedule",
}
KEEPER_POOL = {**BROKER_POOL, "value": "clickhouse-keeper"}


def test_each_redpanda_broker_needs_a_node_it_can_take() -> None:
    for name, specs, level, count in (
        ("three", [{}, {}, {}], "ok", 3),
        ("broker pool", [{"taints": [BROKER_POOL]}] * 3, "ok", 3),
        ("one", [{}], "warn", 1),
        ("cordoned", [{}, {}, {"unschedulable": True}], "warn", 2),
        ("control plane", [{}, {}, {"taints": [CONTROL_PLANE]}], "warn", 2),
        ("none", [], "warn", 0),
        # The chart requires the pool's label once a tainted pool exists.
        ("a pool beside", [{}, {}, {}, {"taints": [BROKER_POOL]}], "warn", 1),
        ("another pool", [{}, {}, {"taints": [KEEPER_POOL]}], "warn", 2),
    ):
        nodes = [{"spec": spec} for spec in specs]
        said, msg = dfeops._redpanda_nodes_verdict(3, nodes)
        held = said == level and f"redpanda: {count} node(s)" in msg
        expect(f"{name}: {level} on {count} node(s)", held, f"got {said}: {msg}")


@pytest.mark.usefixtures("no_cluster")
def test_preflight_counts_the_nodes_when_redpanda_is_chosen(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """stack-deploy takes the provider from either place, so preflight has to."""
    ready = {"conditions": [{"type": "Ready", "status": "True"}]}
    node = {
        "metadata": {"name": "one"},
        "spec": {},
        "status": {**ready, "allocatable": {"cpu": "4", "memory": "8Gi"}},
    }

    def answer(base: list[str], *argv: str) -> tuple[int, dict, str]:
        return 0, {"items": [node] if "nodes" in argv else []}, ""

    monkeypatch.setattr(dfeops, "_kubectl_json", answer)
    env_file = tmp_path / "cloud.env"
    for case, exported, written in (
        ("exported", "redpanda", ""),
        ("in the env file", "", "redpanda"),
        ("strimzi", "strimzi", ""),
    ):
        monkeypatch.setenv("DFE_KAFKA_PROVIDER", exported)
        env_file.write_text(
            f'DFE_KAFKA_PROVIDER="{written}"\n' if written else "", encoding="utf-8"
        )
        argv = ["preflight", "--mode", "scale", "--env-file", str(env_file)]
        dfeops.cmd_preflight(dfeops.build_parser().parse_args(argv))
        said = capsys.readouterr()
        warned = "1 node(s) can take a broker and scale runs 3" in said.out + said.err
        assert warned == ("strimzi" not in case), (case, said)


def test_an_existing_named_class_passes() -> None:
    level, _ = verdict("gp3", "aws", ["gp2", "gp3"], [])
    expect("an existing class is ok", level == "ok", f"got {level}")


def test_local_path_on_an_empty_cluster_passes() -> None:
    level, _ = verdict("local-path", "", [], [])
    expect("bootstrap installs local-path", level == "ok", f"got {level}")


def test_no_named_class_uses_the_default() -> None:
    level, msg = verdict("", "aws", ["gp2"], ["gp2"])
    expect(
        "a default class is ok", level == "ok" and "gp2" in msg, f"got {level}: {msg}"
    )


def test_no_named_class_and_no_default_warns() -> None:
    level, _ = verdict("", "", [], [])
    expect("no class at all only warns", level == "warn", f"got {level}")
