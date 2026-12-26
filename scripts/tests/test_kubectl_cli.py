#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_kubectl_cli.py
#  Purpose:      Prove kubectl's JSON and flags are read once and run_kubectl survives
#                a byte that is not UTF-8
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for scripts/kubectl_cli.py.

    python3 -m pytest scripts/tests/test_kubectl_cli.py -q

A fake `kubectl` first on PATH writes fixed bytes, so no cluster is involved.
"""

import os
import sys
from argparse import Namespace
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
import kubectl_cli  # noqa: E402

# Echoes its argv, a UTF-8 e-acute, then a byte no UTF-8 decoder accepts.
FAKE_KUBECTL = """#!/usr/bin/env python3
import sys

sys.stdout.buffer.write(" ".join(sys.argv[1:]).encode("utf-8") + b" caf\\xc3\\xa9 \\xff\\n")
"""


@pytest.fixture
def fake_kubectl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(FAKE_KUBECTL, encoding="utf-8", newline="\n")
    kubectl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            'echo "{\\"argv\\": \\"$*\\"}"',
            (0, {"argv": "--context c get pods -o json"}, ""),
        ),
        ("echo one >&2; echo two >&2; exit 3", (3, {}, "one\ntwo")),
        ("exit 1", (1, {}, "")),
        ("echo oops", (1, {}, "unparseable kubectl output: Expecting value")),
        ('echo "{\\"argv\\": \\"$DFE_TEST\\"}"', (0, {"argv": "set"}, "")),
    ],
    ids=["a document", "a failure", "a silent failure", "not JSON", "its environment"],
)
def test_kubectl_json_returns_the_document_or_why_there_is_none(
    tmp_path: Path, script: str, expected: tuple[int, dict, str]
) -> None:
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8", newline="\n")
    kubectl.chmod(0o755)
    rc, document, error = kubectl_cli.kubectl_json(
        [str(kubectl), "--context", "c"], "get", "pods", env={"DFE_TEST": "set"}
    )
    assert (rc, document) == expected[:2]
    assert error.startswith(expected[2])
    assert bool(error) == bool(expected[2])


@pytest.mark.parametrize(
    ("read", "nothing"), [("kubectl_json", {}), ("kubectl_text", "")]
)
def test_a_read_gives_up_on_an_api_server_that_never_answers(
    read: str,
    nothing: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kubectl = tmp_path / "kubectl"
    kubectl.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8", newline="\n")
    kubectl.chmod(0o755)
    monkeypatch.setattr(kubectl_cli, "READ_TIMEOUT", 0.2)
    assert getattr(kubectl_cli, read)([str(kubectl)], "get", "pods") == (
        1,
        nothing,
        "kubectl gave no answer in 0.2s",
    )


@pytest.mark.parametrize(
    ("kubeconfig", "context", "prefix"),
    [
        (None, None, []),
        ("k.yaml", None, ["--kubeconfig", "k.yaml"]),
        ("k.yaml", "c", ["--kubeconfig", "k.yaml", "--context", "c"]),
    ],
)
def test_kubectl_prefix_names_only_what_is_set(
    kubeconfig: str | None, context: str | None, prefix: list[str]
) -> None:
    args = Namespace(kubeconfig=kubeconfig, context=context)
    assert kubectl_cli.kubectl_prefix(args) == prefix


@pytest.mark.usefixtures("fake_kubectl")
def test_output_is_utf8_and_a_bad_byte_is_replaced_not_raised() -> None:
    done = kubectl_cli.run_kubectl(["get", "nodes"])
    e_acute, replacement = chr(0xE9), chr(0xFFFD)
    assert done.returncode == 0
    assert done.stdout == f"get nodes caf{e_acute} {replacement}\n"
