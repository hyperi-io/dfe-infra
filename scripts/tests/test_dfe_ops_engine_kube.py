#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_dfe_ops_engine_kube.py
#  Purpose:      `dfe-ops engine-kube-api` fails with a line, never a traceback, on an answer it can't read.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""`dfe-ops engine-kube-api` on an answer it can't read. test_readiness_gate.py holds its verdicts."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dfe_ops_engine_kube as engine_kube

POD = {
    "metadata": {"name": "dfe-engine-0"},
    "spec": {"containers": [{"name": "engine", "envFrom": []}]},
}
PODS = json.dumps({"items": [POD]})


@pytest.mark.parametrize(
    ("pods", "configmaps", "said"),
    [
        ("Bad Gateway", "", "[FAIL] cannot list dfe-engine's pods in dfe: unparseable"),
        (PODS, "", "[FAIL] cannot read the ConfigMaps in dfe: unparseable"),
    ],
    ids=["the pods", "the ConfigMaps"],
)
def test_an_answer_that_is_not_json_fails_with_a_line(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    pods: str,
    configmaps: str,
    said: str,
) -> None:
    for name, body in (("pods", pods), ("configmaps", configmaps)):
        (tmp_path / name).write_text(body, encoding="utf-8", newline="\n")
    fake = tmp_path / "kubectl"
    fake.write_text(
        f'#!/bin/sh\ncd "{tmp_path}"\ncase "$3 $4" in\n"exec "*) ;;\n'
        '"get pods") cat pods ;;\n"get configmaps") cat configmaps ;;\nesac\n',
        encoding="utf-8",
        newline="\n",
    )
    fake.chmod(0o755)
    assert engine_kube.check([str(fake)], "dfe") == 1
    assert said in capsys.readouterr().out
