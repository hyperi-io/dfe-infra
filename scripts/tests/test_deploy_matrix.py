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
