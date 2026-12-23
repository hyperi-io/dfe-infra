#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_deploy_matrix.py
#  Purpose:      Prove which pods a matrix cell counts as ready
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Which `kubectl get pods` lines a deploy_matrix cell counts as ready.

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
