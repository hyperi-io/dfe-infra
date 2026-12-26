#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         scripts/dfe_ops_engine_kube.py
#  Purpose:      `dfe-ops engine-kube-api` -- fail when dfe-engine's own calls to
#                the Kubernetes API are failing. Registered on dfe-ops the way
#                dfe_ops_bastion.py is.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Whether dfe-engine reaches the Kubernetes API, read off its own metrics.

The engine writes ingest tokens and alert destinations into Secrets and refreshes
Argo CD through that API. With it broken the engine stays Ready, and a revoked
token keeps working. ``kubernetes_api_up{use=...}`` is 1 after a call that worked
and 0 after one that failed. An engine given a Secret for the receiver's bearer
tokens writes it at startup, so it always reports that use. One on a Secrets
Manager store has no such Secret and makes no call until someone reads an app's
status or changes a config.
"""

import argparse
import json
import os
import re
import subprocess

METRIC = "kubernetes_api_up"
ENGINE_SELECTOR = "app.kubernetes.io/name=dfe-engine"
MIRROR = "bearer_token_mirror"
MIRROR_ENV = "DFE_ENGINE_INGEST_BEARER_SECRET"
EXEC_TIMEOUT = 60
READ_METRICS = (
    "import urllib.request as u;"
    "print(u.urlopen('http://localhost:9090/metrics',timeout=10).read().decode())"
)
_SERIES = re.compile(rf"^{METRIC}\{{(?P<labels>[^}}]*)\}}\s+(?P<value>\S+)")
_USE = re.compile(r'(?:^|,)\s*use="(?P<use>[^"]*)"')


def readings(exposition: str) -> dict[str, bool]:
    """Return each use the engine reports, and whether its last call worked."""
    found = {}
    for line in exposition.splitlines():
        series = _SERIES.match(line)
        use = _USE.search(series["labels"]) if series else None
        if series and use:
            found[use["use"]] = float(series["value"]) != 0
    return found


def writes_mirror(pod: dict, configmaps: dict[str, dict[str, str]]) -> bool:
    """Whether the pod is given a Secret to write the receiver's bearer tokens into.

    Args:
        pod: The pod, as kubectl reads it.
        configmaps: The namespace's ConfigMap data by name, for `envFrom`.
    """
    for container in pod["spec"]["containers"]:
        named: dict[str, str] = {}
        for source in container.get("envFrom") or []:
            named |= configmaps.get(source.get("configMapRef", {}).get("name", ""), {})
        for env in container.get("env") or []:
            named[env["name"]] = env.get("value", "")
        if named.get(MIRROR_ENV):
            return True
    return False


def findings(
    pods: dict[str, dict[str, bool]], mirroring: set[str]
) -> tuple[list[str], str]:
    """Return a line for each fault, and the line for a pass.

    Args:
        pods: What each pod reports, from `readings`.
        mirroring: The pods given a bearer token Secret to write.
    """
    broken = [
        f"{pod}: dfe-engine reports no {METRIC} for {MIRROR}, which it writes at startup"
        for pod in sorted(mirroring)
        if MIRROR not in pods[pod]
    ]
    broken += [
        f"{pod}: dfe-engine's last Kubernetes API call for {use} failed. "
        f"GET /api/v1/system/status names the error"
        for pod, uses in sorted(pods.items())
        for use, up in sorted(uses.items())
        if not up
    ]
    working = sorted({use for uses in pods.values() for use in uses})
    if not working:
        return broken, (
            f"dfe-engine has made no Kubernetes API call: {MIRROR_ENV} is unset, so it mirrors no Secret"
        )
    return broken, f"dfe-engine reaches the Kubernetes API for {', '.join(working)}"


def kubectl(kube: list[str], *argv: str) -> tuple[int, str, str]:
    """Run kubectl and return (exit code, stdout, stderr), a timeout reading as exit 1."""
    try:
        done = subprocess.run(
            [*kube, *argv],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=EXEC_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return 1, "", f"no answer in {EXEC_TIMEOUT}s"
    return done.returncode, done.stdout, done.stderr.strip()


def check(kube: list[str], namespace: str) -> int:
    """Print the verdict on every running dfe-engine pod, and return the exit code.

    Args:
        kube: kubectl and the flags naming the cluster.
        namespace: The app namespace.
    """
    kube = [*kube, "-n", namespace]
    selector = ("-l", ENGINE_SELECTOR, "--field-selector=status.phase=Running")
    rc, out, err = kubectl(kube, "get", "pods", *selector, "-o", "json")
    if rc != 0:
        print(f"  [FAIL] cannot list dfe-engine's pods in {namespace}: {err}")
        return 1
    running = {
        item["metadata"]["name"]: item
        for item in json.loads(out)["items"]
        if "deletionTimestamp" not in item["metadata"]
    }
    if not running:
        print(f"  [skip] no dfe-engine pod runs in {namespace}")
        return 0
    pods = {}
    for name in running:
        rc, out, err = kubectl(kube, "exec", name, "--", "python3", "-c", READ_METRICS)
        if rc != 0:
            print(f"  [FAIL] cannot read {name}'s metrics on port 9090: {err}")
            return 1
        pods[name] = readings(out)
    rc, out, err = kubectl(kube, "get", "configmaps", "-o", "json")
    if rc != 0:
        print(f"  [FAIL] cannot read the ConfigMaps in {namespace}: {err}")
        return 1
    configmaps = {
        item["metadata"]["name"]: item.get("data") or {}
        for item in json.loads(out)["items"]
    }
    mirroring = {
        name for name, pod in running.items() if writes_mirror(pod, configmaps)
    }
    broken, passed = findings(pods, mirroring)
    for line in broken:
        print(f"  [FAIL] {line}")
    if broken:
        return 1
    print(f"  [pass] {passed}")
    return 0


def cmd_engine_kube_api(args: argparse.Namespace) -> int:
    """Fail when a running dfe-engine pod reports a failed call, or not the one it must make."""
    kube = ["kubectl"]
    if args.kubeconfig:
        kube += ["--kubeconfig", args.kubeconfig]
    if args.context:
        kube += ["--context", args.context]
    return check(kube, args.namespace)


def add_engine_kube_subparser(sub: argparse._SubParsersAction) -> None:
    """Register `engine-kube-api` on dfe-ops."""
    parser = sub.add_parser(
        "engine-kube-api",
        help="fail when dfe-engine reports that its own Kubernetes API calls are failing",
        description=f"Reads {METRIC} from every running dfe-engine pod. The readiness "
        f"gate runs it. A pod with {MIRROR_ENV} set must report {MIRROR}.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--kubeconfig",
        default=os.environ.get("KUBECONFIG"),
        help="kubeconfig for the target cluster (default: $KUBECONFIG / current context)",
    )
    parser.add_argument("--context", default=None, help="kubeconfig context")
    parser.add_argument("--namespace", required=True, help="the app namespace (DFE_NS)")
    parser.set_defaults(func=cmd_engine_kube_api)
