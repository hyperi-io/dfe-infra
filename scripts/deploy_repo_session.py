#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         scripts/deploy_repo_session.py
#  Purpose:      Give a git checkout of the bundled in-cluster Forgejo deploy
#                repo the admin credential and a route to it, without the
#                operator ever handling either.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Clone, pull and push the bundled Forgejo deploy repo with its own admin credential.

The bundled repo is private and its only credential is the Secret bootstrap made,
so a plain `git push` from an operator's clone cannot work. A session reads that
Secret in this process, port-forwards the Forgejo Service, points the checkout's
origin at the forward, and hands git the credential through GIT_CONFIG_* in its
environment: never argv, never the URL, never the checkout's .git/config.

    with BundledRepo(kubeconfig=None).open(Path("deploy")) as session:
        subprocess.run(["git", "-C", "deploy", "push"], env={**os.environ, **session.git_env})
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import socket
import subprocess
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path

FORGEJO_REMOTE_PORT = 3000


class SessionError(RuntimeError):
    """The deploy repo could not be reached or authenticated."""


def _kubectl(kubeconfig: str | None, *args: str) -> list[str]:
    return ["kubectl", *(["--kubeconfig", kubeconfig] if kubeconfig else []), *args]


def read_admin(kubeconfig: str | None, namespace: str, secret: str) -> tuple[str, str]:
    """The (username, password) of the Forgejo admin Secret, read in this process."""
    out = subprocess.run(
        _kubectl(kubeconfig, "-n", namespace, "get", "secret", secret, "-o", "json"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if out.returncode != 0:
        raise SessionError(
            f"cannot read secret {namespace}/{secret}: {out.stderr.strip().splitlines()[-1:] or ['no detail']}"
        )
    try:
        data = json.loads(out.stdout)["data"]
        return base64.b64decode(data["username"]).decode(), base64.b64decode(
            data["password"]
        ).decode()
    except (KeyError, ValueError) as exc:
        raise SessionError(
            f"secret {namespace}/{secret} lacks a username and password: {exc!r}"
        ) from exc


def git_auth_env(user: str, password: str) -> dict[str, str]:
    """Environment that makes git send HTTP basic auth, with nothing on argv."""
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {token}",
        "GIT_TERMINAL_PROMPT": "0",
    }


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)


@dataclass
class Session:
    """An open route to the deploy repo: the remote URL and the environment git needs."""

    url: str
    git_env: dict[str, str] = field(repr=False)
    # Opens the route again on the same URL, for a caller that may have replaced the Forgejo pod.
    reconnect: Callable[[], None] = field(default=lambda: None, repr=False)


@dataclass
class BundledRepo:
    """Where the bundled deploy repo lives and how to reach it."""

    kubeconfig: str | None = None
    namespace: str = "forgejo"
    service: str = "svc/dfe-forgejo"
    secret: str = "dfe-forgejo-admin"
    repo: str = "deploy"
    owner: str | None = None
    # Set to skip the port-forward and the Secret read: a test's local bare repo.
    url_override: str | None = None
    ready_timeout: float = 30.0
    # A replaced Forgejo pod pulls its image and migrates before it answers.
    restart_timeout: float = 300.0

    @contextlib.contextmanager
    def open(self, checkout: Path) -> Generator[Session]:
        """Forward Forgejo, point `checkout`'s origin at it (cloning it when absent), then clean up."""
        if self.url_override is not None:
            session = Session(self.url_override, {})
            self._attach(checkout, session)
            yield session
            return
        user, password = read_admin(self.kubeconfig, self.namespace, self.secret)
        port = free_port()
        forward = self._connect(port, self.ready_timeout)

        def reconnect() -> None:
            nonlocal forward
            _stop(forward)
            forward = self._connect(port, self.restart_timeout)

        try:
            session = Session(
                f"http://127.0.0.1:{port}/{self.owner or user}/{self.repo}.git",
                git_auth_env(user, password),
                reconnect,
            )
            self._attach(checkout, session)
            yield session
        finally:
            _stop(forward)

    def _connect(self, port: int, timeout: float) -> subprocess.Popen:
        """Forward `port` to Forgejo, opening it again until Forgejo answers through it.

        kubectl ties a forward to the pod it first picked, so one opened while Forgejo
        restarts can end at the pod on its way out.

        Raises:
            SessionError: Forgejo did not answer within `timeout` seconds.
        """
        deadline = time.monotonic() + timeout
        reason = "the port never opened"
        while True:
            forward = self._forward(port)
            try:
                reason = self._unanswered(port, forward, deadline, reason)
            except BaseException:
                # An interrupt here would leave the forward running with nobody holding it.
                _stop(forward)
                raise
            if not reason:
                return forward
            _stop(forward)
            if time.monotonic() >= deadline:
                raise SessionError(
                    f"{self.namespace}/{self.service} did not answer within {timeout:.0f}s: {reason}"
                )
            time.sleep(0.5)

    def _forward(self, port: int) -> subprocess.Popen:
        """Start `kubectl port-forward` from `port` to Forgejo."""
        return subprocess.Popen(
            _kubectl(
                self.kubeconfig,
                "-n",
                self.namespace,
                "port-forward",
                self.service,
                f"{port}:{FORGEJO_REMOTE_PORT}",
            ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _unanswered(
        self, port: int, forward: subprocess.Popen, deadline: float, reason: str
    ) -> str:
        """Why Forgejo does not answer through `forward`, or empty once it does.

        `reason` is the last forward's, kept where this one meets the deadline first.
        """
        while time.monotonic() < deadline:
            if forward.poll() is not None:
                said = (forward.stderr.read() if forward.stderr else "").strip()
                return f"port-forward exited: {said.splitlines()[-1:] or 'no detail'}"
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("GET", "/api/healthz")
                status = connection.getresponse().status
            except ConnectionRefusedError:
                pass
            except (OSError, http.client.HTTPException) as err:
                return f"the connection dropped: {err}"
            else:
                if status == http.client.OK:
                    return ""
                reason = f"/api/healthz answered {status}"
            finally:
                connection.close()
            time.sleep(0.5)
        return reason

    def _attach(self, checkout: Path, session: Session) -> None:
        """Clone `checkout`, or retarget it, fetch, and fast-forward it.

        The engine pushes to the deploy repo too, so a kept checkout goes stale.
        A diverged one is refused, because a commit on it is rejected at push.
        """
        env = {**os.environ, **session.git_env}
        if not (checkout / ".git").exists():
            checkout.parent.mkdir(parents=True, exist_ok=True)
            self._git(env, checkout, "clone", "--quiet", session.url, str(checkout))
            return
        self._git(
            env,
            checkout,
            "-C",
            str(checkout),
            "remote",
            "set-url",
            "origin",
            session.url,
        )
        self._git(env, checkout, "-C", str(checkout), "fetch", "--quiet", "origin")
        counts = self._git(
            env,
            checkout,
            "-C",
            str(checkout),
            "rev-list",
            "--left-right",
            "--count",
            "HEAD...@{upstream}",
        )
        ahead, behind = (int(part) for part in counts.split())
        if behind and ahead:
            raise SessionError(
                f"{checkout} has {ahead} commit(s) the deploy repo lacks, and the deploy repo has "
                f"{behind} it lacks: rebase it onto origin, or remove the unpushed commits"
            )
        if behind:
            self._git(
                env,
                checkout,
                "-C",
                str(checkout),
                "merge",
                "--ff-only",
                "--quiet",
                "@{upstream}",
            )

    @staticmethod
    def _git(env: dict[str, str], checkout: Path, *args: str) -> str:
        """Run one git command for `_attach`, raising SessionError with git's last line on failure."""
        run = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
        if run.returncode != 0:
            detail = run.stderr.strip().splitlines()[-1:] or ["no detail"]
            raise SessionError(
                f"cannot attach {checkout} to the deploy repo: {detail[0]}"
            )
        return run.stdout.strip()
