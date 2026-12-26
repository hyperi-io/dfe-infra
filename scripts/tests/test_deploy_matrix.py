#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_deploy_matrix.py
#  Purpose:      Prove which pods a matrix cell counts as ready, and what its broker serves
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Which `kubectl get pods` lines a deploy_matrix cell counts as ready, and what its broker serves.

python3 -m pytest scripts/tests/test_deploy_matrix.py -q
"""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deploy_matrix


@pytest.mark.parametrize(
    ("line", "ready"),
    [
        ("dfe-clickhouse-0  1/1  Running  0  5m", True),
        ("dfe-clickhouse-version-probe  0/1  Completed  0  5m", True),
        ("dfe-clickhouse-0  0/1  Running  0  5m", False),
        ("dfe-clickhouse-0  1/2  Running  0  5m", False),
        ("dfe-clickhouse-0  0/1  Pending  0  5m", False),
        ("dfe-clickhouse-0  0/1  CrashLoopBackOff  4  5m", False),
        ("dfe-clickhouse-version-probe  0/1  Error  0  5m", False),
        ("No resources found", False),
        ("", False),
    ],
)
def test_pod_ready(line: str, ready: bool) -> None:
    """A finished Job pod is ready at 0/1, and a failed one is not."""
    assert deploy_matrix._pod_ready(line) is ready


@pytest.mark.parametrize(
    "cell",
    [c for c in deploy_matrix.default_matrix() if c.chart == "kafka" and c.deploys],
    ids=lambda c: c.cell_id,
)
def test_a_kafka_cell_asks_for_no_certificate(cell: deploy_matrix.Cell) -> None:
    """No issuer runs in a cell, and the acceptance dials the plaintext listener."""
    chart = deploy_matrix.CHARTS / cell.chart
    flags = deploy_matrix._mode_flag(cell)
    out = deploy_matrix._run(["helm", "template", cell.release, str(chart), *flags])
    assert out.returncode == 0, out.stderr
    assert "kind: Certificate" not in out.stdout


@pytest.mark.parametrize(
    ("pods", "ready"),
    [
        ("dfe-kafka-topics-x7 0/1 Completed 0 1m", False),
        ("dfe-kafka-topics-x7 0/1 Completed 0 1m\ndfe-kafka-0 1/1 Running 0 1m", True),
    ],
    ids=["a-finished-job-alone", "with-its-broker"],
)
def test_a_finished_job_never_stands_in_for_the_broker(
    monkeypatch: pytest.MonkeyPatch, pods: str, ready: bool
) -> None:
    cell = next(
        c
        for c in deploy_matrix.default_matrix()
        if c.chart == "kafka" and c.mode == "single" and c.deploys
    )
    monkeypatch.setattr(
        deploy_matrix,
        "_run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, pods, ""),
    )
    monkeypatch.setattr(deploy_matrix.time, "sleep", lambda _s: None)
    assert deploy_matrix.wait_ready(cell)[0] is ready


@pytest.mark.parametrize(
    ("label", "refused"), [("a" * 16, False), ("a" * 30, True)], ids=["fits", "long"]
)
def test_an_instance_label_helm_would_refuse_stops_the_run(
    monkeypatch: pytest.MonkeyPatch, label: str, refused: bool
) -> None:
    ran: list[deploy_matrix.Cell] = []

    def cell(one: deploy_matrix.Cell, *, do_apply: bool) -> deploy_matrix.CellResult:
        ran.append(one)
        return deploy_matrix.CellResult(one.cell_id, rendered=True)

    monkeypatch.setattr(deploy_matrix, "run_cell", cell)
    monkeypatch.setattr(deploy_matrix, "INSTANCE", "")
    monkeypatch.setattr(sys, "argv", ["deploy_matrix.py", "--instance", label])
    if refused:
        with pytest.raises(SystemExit):
            deploy_matrix.main()
    else:
        assert deploy_matrix.main() == 0
    assert bool(ran) is not refused
