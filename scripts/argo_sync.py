#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         scripts/argo_sync.py
#  Purpose:      Hard-refresh a deployment's Argo CD Applications and wait until
#                every one tracking the deploy repo has settled, so a reading of
#                the cluster is never taken before a pushed change has landed.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""argo_sync -- land a pushed change on the cluster now, and know when it has.

Argo CD polls the deploy repo, and a commit pushed to it can take up to 16 minutes
to show in the cluster (docs/deploy-helpers.md). A hard refresh asks for the
comparison at once. An Application is settled when it has taken the refresh,
finished any sync operation, and reports Synced and Healthy.

    import argo_sync

    ok, detail = argo_sync.settle(["kubectl"], "argocd", timeout=600)
"""

import json
import subprocess
import sys
import time

# Set to "hard", Argo CD compares the Application against its repo now, and the controller removes it afterwards.
REFRESH_ANNOTATION = "argocd.argoproj.io/refresh"
# The dfe-cluster secret's annotations that name the repos a deployment tracks.
TRACKED_REPO_ANNOTATIONS = ("dfe.hyperi.io/repo_url", "dfe.hyperi.io/config_repo_url")
CLUSTER_SECRET = "dfe-cluster"
APPLICATIONS = "applications.argoproj.io"
# Seconds between Application readings while a refresh lands.
POLL_INTERVAL = 10.0


def _say(message: str) -> None:
    print(message, file=sys.stderr)


def last_line(text: str) -> str:
    """Return the last line of *text* that says anything."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _kubectl(
    kube: list[str], argv: list[str], env: dict[str, str] | None
) -> tuple[int, str, str]:
    """Run ``kube argv`` and return (exit code, stdout, stderr)."""
    done = subprocess.run(
        [*kube, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    return done.returncode, done.stdout, done.stderr


def _kubectl_json(
    kube: list[str], argv: list[str], env: dict[str, str] | None
) -> tuple[int, dict, str]:
    """Run ``kube argv -o json`` and return (exit code, parsed output or {}, error)."""
    rc, out, err = _kubectl(kube, [*argv, "-o", "json"], env)
    if rc != 0:
        return rc, {}, err.strip()
    try:
        return 0, json.loads(out), ""
    except json.JSONDecodeError as exc:
        return 1, {}, f"unparseable kubectl output: {exc}"


def normalise_repo(url: str) -> str:
    """A repo URL reduced to what two spellings of the same repo share."""
    url = url.strip().rstrip("/")
    if url.endswith(".git"):
        url = url[: -len(".git")]
    return url.lower()


def tracked_repos(
    kube: list[str], namespace: str, env: dict[str, str] | None = None
) -> tuple[list[str], str]:
    """The repos this deployment tracks, as (repo URLs, read error).

    A secret that cannot be read is an error rather than an empty list, which
    would silently widen the wait to every Application on the cluster.

    Args:
        kube: kubectl and the flags that aim it at the cluster.
        namespace: The Argo CD namespace, which holds the dfe-cluster secret.
        env: The environment kubectl runs in, or None to inherit.

    Returns:
        The normalised repo URLs and an empty error, or no repos and why the secret was not read.
    """
    rc, doc, err = _kubectl_json(
        kube, ["-n", namespace, "get", "secret", CLUSTER_SECRET], env
    )
    if rc != 0:
        return [], last_line(err) or f"kubectl exited {rc}"
    annotations = (doc.get("metadata") or {}).get("annotations") or {}
    return [
        normalise_repo(annotations[key])
        for key in TRACKED_REPO_ANNOTATIONS
        if annotations.get(key)
    ], ""


def app_repos(app: dict) -> list[str]:
    """Every repo an Application draws from, single-source or multi-source."""
    spec = app.get("spec") or {}
    sources = list(spec.get("sources") or [])
    if spec.get("source"):
        sources.append(spec["source"])
    return [normalise_repo(s["repoURL"]) for s in sources if s.get("repoURL")]


def converging(apps: list[dict], repos: list[str]) -> list[str]:
    """One `<app> (<why>)` line per tracked Application that has not settled.

    Sync status alone would pass an Application whose operation is still
    Running. It would also pass one that has not yet taken the refresh, whose
    Synced and Healthy are the state from before the push.

    Args:
        apps: The Application documents.
        repos: The repos to judge, from `tracked_repos`. Empty judges every Application.

    Returns:
        The unsettled Applications, empty once every tracked one has settled.
    """
    pending = []
    for app in apps:
        if repos and not any(r in repos for r in app_repos(app)):
            continue
        metadata = app.get("metadata") or {}
        name = metadata.get("name", "<unnamed>")
        status = app.get("status") or {}
        sync = (status.get("sync") or {}).get("status") or "Unknown"
        health = (status.get("health") or {}).get("status") or "Unknown"
        phase = (status.get("operationState") or {}).get("phase") or ""
        if REFRESH_ANNOTATION in (metadata.get("annotations") or {}):
            pending.append(f"{name} (refresh pending)")
        elif phase == "Running":
            pending.append(f"{name} (operation Running)")
        elif sync != "Synced":
            pending.append(f"{name} (sync {sync})")
        elif health != "Healthy":
            pending.append(f"{name} (health {health})")
    return pending


def hard_refresh(
    kube: list[str], namespace: str, env: dict[str, str] | None = None
) -> tuple[int, int, str]:
    """Ask every Application in *namespace* to compare itself against its repo now.

    Args:
        kube: kubectl and the flags that aim it at the cluster.
        namespace: The Argo CD namespace holding the Applications.
        env: The environment kubectl runs in, or None to inherit.

    Returns:
        (kubectl's exit code, how many Applications were annotated, kubectl's last line when it failed).
    """
    rc, out, err = _kubectl(
        kube,
        [
            "-n",
            namespace,
            "annotate",
            APPLICATIONS,
            "--all",
            f"{REFRESH_ANNOTATION}=hard",
            "--overwrite",
        ],
        env,
    )
    if rc != 0:
        return rc, 0, last_line(err) or last_line(out)
    return 0, len([line for line in out.splitlines() if line.strip()]), ""


def wait_until_settled(
    kube: list[str],
    namespace: str,
    repos: list[str],
    timeout: float,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Block until every tracked Application is Synced, Healthy and not operating.

    A readiness gate that exits on its first clean poll judges the pods the
    previous revision left behind, and so does a read of the cluster.

    Args:
        kube: kubectl and the flags that aim it at the cluster.
        namespace: The Argo CD namespace holding the Applications.
        repos: The repos to wait on, from `tracked_repos`.
        timeout: Seconds to wait. One reading is always taken.
        env: The environment kubectl runs in, or None to inherit.

    Returns:
        (True, how many settled), or (False, each Application still converging and why).
    """
    deadline = time.monotonic() + timeout
    while True:
        rc, doc, err = _kubectl_json(kube, ["-n", namespace, "get", APPLICATIONS], env)
        if rc == 0:
            apps = doc.get("items") or []
            pending = converging(apps, repos)
            if not pending:
                settled = f"{len(apps)} Application(s) Synced and Healthy"
                _say(f"    {settled}")
                return True, settled
            detail = ", ".join(pending[:8])
            if len(pending) > 8:
                detail += f", +{len(pending) - 8} more"
        else:
            detail = f"cannot read Applications: {err}"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, f"still converging after {timeout:g}s -- {detail}"
        _say(f"    still converging: {detail}")
        time.sleep(min(POLL_INTERVAL, remaining))


def settle(
    kube: list[str],
    namespace: str,
    timeout: float,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Hard-refresh the deployment's Applications, then wait until they settle.

    Args:
        kube: kubectl and the flags that aim it at the cluster.
        namespace: The Argo CD namespace holding the Applications.
        timeout: Seconds to wait for the Applications once they are refreshed.
        env: The environment kubectl runs in, or None to inherit.

    Returns:
        (True, how many settled), or (False, why they did not: a kubectl
        failure, or each Application still converging).
    """
    rc, annotated, why = hard_refresh(kube, namespace, env)
    if rc != 0:
        return False, f"could not hard-refresh the Applications in {namespace}: {why}"
    if annotated == 0:
        _say(f"    [warn] no Applications in {namespace}, so nothing was refreshed")
    repos, why = tracked_repos(kube, namespace, env)
    if why:
        return False, f"cannot read the {CLUSTER_SECRET} secret: {why}"
    _say(
        f"    {annotated} Application(s) refreshed, waiting on "
        f"{', '.join(repos) if repos else f'every Application in {namespace}'}"
    )
    return wait_until_settled(kube, namespace, repos, timeout, env)
