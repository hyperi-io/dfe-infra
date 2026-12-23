#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_dfe_ops_config_size.py
#  Purpose:      An acceptance run judges the largest ConfigMap it saw, not the last.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The sampled half of `dfe-ops config-size`. test_readiness_gate.py holds the sizes."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dfe_ops_config_size as config_size

KIB = 1024


def _answers(tmp_path: Path, *readings: int | None) -> list[str]:
    """A kubectl that reports one ConfigMap at each size in turn, None failing the read."""
    for turn, size in enumerate(readings):
        if size is not None:
            item = {"metadata": {"name": "cfg"}, "data": {"k": "x" * size * KIB}}
            body = json.dumps({"items": [item]})
            (tmp_path / f"{turn}.json").write_text(body, encoding="utf-8", newline="\n")
    fake = tmp_path / "kubectl"
    fake.write_text(
        f'#!/bin/sh\ncd "{tmp_path}"\nturn=$(ls -d turn.* 2>/dev/null | wc -l)\n'
        'mkdir "turn.$turn"\ncat "$(echo $turn).json"\n',
        encoding="utf-8",
        newline="\n",
    )
    fake.chmod(0o755)
    return [str(fake)]


@pytest.mark.parametrize(
    ("readings", "code", "said"),
    [
        ((10, 600, 10), 1, "holds 600 KiB"),
        ((10, 400, 10), 0, "400 KiB of the 1024"),
        ((None, 20), 0, "20 KiB of the 1024"),
        ((None, None), 1, "cannot read dfe's ConfigMaps"),
    ],
    ids=["a source came and went", "under", "one failed read", "never read"],
)
def test_the_largest_reading_is_the_one_judged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    readings: tuple[int | None, ...],
    code: int,
    said: str,
) -> None:
    sizes = config_size.Sizes(_answers(tmp_path, *readings), "dfe")
    for _ in readings:
        sizes.sample()
    assert sizes.report() == code
    assert said in capsys.readouterr().out
