#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         scripts/kubectl_cli.py
#  Purpose:      Run kubectl, read its JSON and build the flags that aim it at a
#                cluster, once for every script here
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""kubectl_cli -- the shared plumbing under every `kubectl` CLI call in this repo.

Building the argv (``--kubeconfig``, ``get nodes -o json``, ``version -o
json``), choosing `check` and the timeout, and turning a non-zero exit or a
missing binary into the caller's own error type all stay with the caller --
they differ deliberately (check_platform.py's `cluster_version` wants
`check=True` and no timeout, letting `CalledProcessError` propagate raw;
dfe_ops_readiness_report.py wants `check=False` and a timeout of its own) -- `run_kubectl`
is only the part that never varied between them: run `kubectl <args>`, capture
both streams as text.

    from kubectl_cli import kubectl_json, run_kubectl

    done = run_kubectl(["get", "nodes", "-o", "json"], timeout=60)
    rc, nodes, error = kubectl_json(["kubectl"], "get", "nodes")
"""

from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Mapping

# Seconds a read of the API server gets. kubectl itself waits forever on one that accepts and never answers.
READ_TIMEOUT = 60


def run_kubectl(
    args: list[str], *, timeout: float | None = None, check: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run ``kubectl <args>``, capturing stdout/stderr as UTF-8 text.

    Decoding is pinned rather than left to the locale, and an undecodable byte
    becomes U+FFFD instead of raising.

    Args:
        args: The full argv after ``kubectl`` -- the caller assembles
            ``--kubeconfig``, the verb and ``-o json`` itself.
        timeout: Seconds before the call counts as a hang, passed straight to
            `subprocess.run`. None means no timeout, matching the caller that
            never set one.
        check: Passed straight to `subprocess.run` -- True raises
            `CalledProcessError` on a non-zero exit instead of returning it,
            for the one caller that wants that.

    Returns:
        The completed process.

    Raises:
        FileNotFoundError: The `kubectl` binary is not on PATH. Uncaught
            here: whether that is fatal and what it should say is a
            per-caller decision.
        subprocess.CalledProcessError: Only when `check` is True and the
            call exits non-zero.
    """
    return subprocess.run(
        ["kubectl", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
        timeout=timeout,
    )


def kubectl_prefix(args: argparse.Namespace) -> list[str]:
    """The `--kubeconfig` and `--context` flags `args` names, ahead of every kubectl verb."""
    prefix = []
    if args.kubeconfig:
        prefix += ["--kubeconfig", args.kubeconfig]
    if args.context:
        prefix += ["--context", args.context]
    return prefix


def kubectl_text(
    kube: list[str], *argv: str, env: Mapping[str, str] | None = None
) -> tuple[int, str, str]:
    """Run ``<kube> <argv>``, a read, and return what it prints.

    Args:
        kube: kubectl and the flags that aim it at a cluster.
        argv: The verb and what it reads.
        env: The environment kubectl runs in, or None to inherit.

    Returns:
        (exit code, stdout, stderr), or (1, "", why) once READ_TIMEOUT has passed.
    """
    try:
        done = subprocess.run(
            [*kube, *argv],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
            timeout=READ_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return 1, "", f"kubectl gave no answer in {READ_TIMEOUT}s"
    return done.returncode, done.stdout, done.stderr


def kubectl_json(
    kube: list[str], *argv: str, env: Mapping[str, str] | None = None
) -> tuple[int, dict, str]:
    """Run ``<kube> <argv> -o json`` and parse what it prints.

    Args:
        kube: kubectl and the flags that aim it at a cluster.
        argv: The verb and what it reads.
        env: The environment kubectl runs in, or None to inherit.

    Returns:
        (0, the document, "") on success, else (a non-zero code, {}, the whole of
        stderr, why the output did not parse, or that READ_TIMEOUT passed).
    """
    rc, out, err = kubectl_text(kube, *argv, "-o", "json", env=env)
    if rc != 0:
        return rc, {}, err.strip()
    try:
        return 0, json.loads(out), ""
    except json.JSONDecodeError as exc:
        return 1, {}, f"unparseable kubectl output: {exc}"
