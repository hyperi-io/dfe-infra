#  Project:      dfe-infra
#  File:         acceptance/review.py
#  Purpose:      Merge the forge review a production+team write opens and wait
#                for the engine to show it, so an acceptance suite can finish a
#                write the engine held instead of failing on it.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""review -- a held write, merged and then waited for.

In production with gitops mode team the engine answers a governed write by
opening a review on the deploy repo's forgejo and leaving main alone, so the
write takes effect only once someone merges it. The suites drive a real
deployment and have no human to merge, so they merge through the forge's API
with the credential the engine itself pushes with, then poll the engine until it
shows the write.

A direct write (a dev environment, or auto-merge on) opens no review, so none of
this runs for it: no forge call and no wait.

Standard library only, like the rest of the suites.
"""

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Self

from acceptance.onboarding import wizard

#: The response headers dfe-engine's api/review.py sets on a write it held.
REVIEW_HEADER = "X-DFE-Review-Required"
PR_URL_HEADER = "X-DFE-PR-Url"

#: Where dfe-ops acceptance forwards the deploy repo's forge, and who it signs in as.
FORGE_URL_VAR = "DFE_E2E_FORGE_URL"
FORGE_USER_VAR = "DFE_E2E_FORGE_USER"
FORGE_PASSWORD_VAR = "DFE_E2E_FORGE_PASSWORD"

#: The step-table row a held write adds.
SLUG = "review-merge"

#: How long the forge gets to take a merge, which it refuses while it still checks the branch.
MERGE_DEADLINE = 60.0
#: How long a merged create gets to appear in an engine read.
CREATE_DEADLINE = 60.0
#: Three of the engine's default gitops.converge_interval_seconds (60), the tick that applies a merged deploy.
DEPLOY_DEADLINE = 180.0
POLL_SECONDS = 2.0
REQUEST_TIMEOUT = 30
READING_CHARS = 160

# The review link as the forge prints it: the owner, the repo and the pull number.
_PULL = re.compile(r"/([^/]+)/([^/]+)/pulls/(\d+)/?$")


class ReviewError(RuntimeError):
    """A held write could not be merged, or the engine never showed it."""


@dataclass(frozen=True, slots=True)
class Held:
    """A write the engine sent to review, by the link it reported."""

    url: str

    @property
    def pull(self) -> tuple[str, str, int] | None:
        """The owner, repo and pull number the link names, or None when it names none.

        The host is dropped: the engine reports the in-cluster or public forge
        address, and the run reaches the forge through its own forward.
        """
        found = _PULL.search(self.url.split("?")[0])
        return (found[1], found[2], int(found[3])) if found else None


def held_by(headers: Mapping[str, str], body: object) -> Held | None:
    """The review a reply says its write was sent to, or None for a write that went to main.

    The engine says it in headers where the body is the resource itself, in the
    body's ``review_required`` and ``pr_url`` where the body is a write result,
    and in ``git.pending.pr_url`` for an account's password change.

    Args:
        headers: The reply's headers, in any case.
        body: The decoded body.

    Returns:
        The review, with an empty link when the engine held the write and named none.
    """
    lowered = {str(name).lower(): str(value) for name, value in headers.items()}
    fields = body if isinstance(body, dict) else {}
    git = fields.get("git")
    pending = git.get("pending") if isinstance(git, dict) else None
    account_url = str(pending.get("pr_url") or "") if isinstance(pending, dict) else ""
    required = (
        lowered.get(REVIEW_HEADER.lower(), "").lower() == "true"
        or fields.get("review_required") is True
    )
    if not (required or account_url):
        return None
    url = (
        lowered.get(PR_URL_HEADER.lower())
        or str(fields.get("pr_url") or "")
        or account_url
    )
    return Held(url)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib carries the Authorization header to whatever host one names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True, slots=True)
class Forge:
    """The deploy repo's forgejo, reached over its API with the engine's own push credential."""

    base: str
    user: str
    password: str = field(repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Self | None:
        """The forge `dfe-ops acceptance` names in DFE_E2E_FORGE_*, or None when it names none."""
        base = env.get(FORGE_URL_VAR, "").strip()
        if not base:
            return None
        return cls(base, env.get(FORGE_USER_VAR, ""), env.get(FORGE_PASSWORD_VAR, ""))

    def _call(self, method: str, route: str, body: object = None) -> tuple[int, str]:
        """One API call: the status, 0 when the forge did not answer, and the reply text."""
        login = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        request = urllib.request.Request(
            f"{self.base.rstrip('/')}{route}",
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Authorization": f"Basic {login}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.build_opener(_NoRedirect).open(
                request, timeout=REQUEST_TIMEOUT
            ) as response:
                return response.status, response.read().decode(errors="replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode(errors="replace")
        except (urllib.error.URLError, OSError) as exc:
            return 0, f"{self.base} did not answer ({type(exc).__name__})"

    def _reading(self, text: str) -> str:
        """The forge's message, or the start of its reply, with the credential taken out.

        The forge's 401 body can quote what it was sent.
        """
        try:
            document = json.loads(text)
        except ValueError:
            document = None
        if isinstance(document, dict) and document.get("message"):
            text = str(document["message"])
        login = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        for secret in (self.password, login):
            if secret:
                text = text.replace(secret, "[redacted]")
        return " ".join(text.split())[:READING_CHARS]

    def _state(self, route: str) -> str:
        """``merged``, the pull's own state, or empty when the forge would not say."""
        status, text = self._call("GET", route)
        try:
            document = json.loads(text) if status == 200 else None
        except ValueError:
            document = None
        if not isinstance(document, dict):
            return ""
        return "merged" if document.get("merged") else str(document.get("state") or "")

    def merge(
        self,
        held: Held,
        *,
        deadline: float = MERGE_DEADLINE,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> str:
        """Merge the review, retrying while the forge is still checking it.

        Args:
            held: The review the engine opened.
            deadline: Seconds the forge gets to take the merge.
            sleep: Waits between tries.
            clock: Monotonic seconds.

        Returns:
            One phrase for the result, such as ``merged (200)``.

        Raises:
            ReviewError: The link names no pull, the forge refused the login or
                the pull, the review was closed unmerged, or the forge would not
                take the merge within *deadline*.
        """
        pull = held.pull
        if pull is None:
            raise ReviewError(
                f"the review link {held.url!r} names no pull request"
                if held.url
                else "the engine named no review to merge"
            )
        owner, repo, index = pull
        route = f"/api/v1/repos/{owner}/{repo}/pulls/{index}"
        until = clock() + deadline
        while True:
            status, text = self._call("POST", f"{route}/merge", {"Do": "merge"})
            if 200 <= status < 300:
                return f"merged ({status})"
            if status in (401, 403, 404):
                # A wrong credential or a wrong pull answers the same on every try.
                raise ReviewError(
                    f"the forge refused the merge: {status} {self._reading(text)}"
                )
            state = self._state(route)
            if state == "merged":
                return f"merged (already merged, the merge call answered {status})"
            if state == "closed":
                raise ReviewError("the review was closed without being merged")
            if clock() >= until:
                raise ReviewError(
                    f"the forge did not take the merge within {deadline:.0f}s, "
                    f"last answer {status or 'none'} {self._reading(text)}"
                )
            sleep(POLL_SECONDS)


@dataclass(frozen=True, slots=True)
class Settled:
    """What merging a held write came to, in the line the step table carries."""

    ok: bool
    detail: str
    seconds: float = 0.0

    def row(self) -> wizard.StepResult:
        """The step-table row for it."""
        return wizard.StepResult(SLUG, "done" if self.ok else "failed", self.detail)


def settle(
    held: Held,
    what: str,
    landed: Callable[[], bool] | None = None,
    deadline: float = CREATE_DEADLINE,
    *,
    forge: Forge | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Settled:
    """Merge a held write's review, then poll until the engine shows the write.

    Never raises: the outcome is the row the caller records, and whether it ends
    the step is the caller's call.

    Args:
        held: The review the engine opened.
        what: The write, as the row names it.
        landed: A read that is true once the engine shows the write, or None
            where the next step's own wait covers it.
        deadline: Seconds the engine gets to show it once the review merged.
        forge: The forge to merge through, else the one DFE_E2E_FORGE_* names.
        sleep: Waits between polls.
        clock: Monotonic seconds.

    Returns:
        The outcome. A forge that is not named, or cannot be reached, is a failed one.
    """
    started = clock()
    chosen = forge or Forge.from_env(os.environ)
    lead = f"{what} was held for review {held.url or '(no link)'}"
    if chosen is None:
        return Settled(
            False,
            f"{lead}, and the forge is not reachable: {FORGE_URL_VAR} is unset, "
            "so nothing here can merge it",
        )
    try:
        merged = chosen.merge(held, sleep=sleep, clock=clock)
    except ReviewError as exc:
        return Settled(False, f"{lead}: {exc}", clock() - started)
    if landed is None:
        seconds = clock() - started
        return Settled(True, f"{lead}: {merged} in {seconds:.0f}s", seconds)
    until = clock() + deadline
    while True:
        try:
            if landed():
                break
        except OSError, ValueError, KeyError:
            # The engine mid-read is the same wait as the engine not having it yet.
            pass
        if clock() >= until:
            return Settled(
                False,
                f"{lead}: {merged}, and the engine did not show it within {deadline:.0f}s",
                clock() - started,
            )
        sleep(POLL_SECONDS)
    seconds = clock() - started
    return Settled(
        True, f"{lead}: {merged}, the engine showed it after {seconds:.0f}s", seconds
    )
