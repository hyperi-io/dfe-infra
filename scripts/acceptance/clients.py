#  Project:      dfe-infra
#  File:         acceptance/clients.py
#  Purpose:      The engine API, the datastore and the tidy-up calls every
#                acceptance suite makes, in one place: a bearer login, JSON
#                calls, one-row SQL over HTTP, and removing what a run created.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Thin clients, standard library only, so a suite needs nothing installed
beyond Playwright.

Both suites talk to the same engine and delete the same way, so the login, the
delete-and-confirm and the setup contract live here rather than once per suite.
"""

import json
import os
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from acceptance import review
from acceptance.onboarding import wizard


def tls_context(verify: bool) -> ssl.SSLContext | None:
    """The TLS posture for a run's own API calls."""
    if verify:
        return None
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


@dataclass
class Reply:
    status: int
    body: object
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    #: What merging the review did, set once the engine held the write and it merged.
    settled: review.Settled | None = None

    def __getitem__(self, key: str):
        return self.body[key]  # type: ignore[index]

    @property
    def held(self) -> review.Held | None:
        """The review the engine sent this write to, or None when it went to main."""
        return review.held_by(self.headers, self.body)


#: The engine route the console's Add Source posts to, whatever origin serves it.
SOURCES_ROUTE = "/api/v1/sources"


def source_created(response) -> bool:
    """Whether a reply the browser saw is the engine answering the console's Add Source."""
    path = urllib.parse.urlsplit(response.url).path.rstrip("/")
    return response.request.method == "POST" and path.endswith(SOURCES_ROUTE)


def reply_from_response(response) -> Reply:
    """A reply the browser saw, read as an API call's, so the console's write is judged the same way.

    Args:
        response: A Playwright response.

    Returns:
        The status, the headers and the JSON body, or the text where it is not JSON.
    """
    try:
        body = response.json()
    except ValueError:
        body = response.text()
    return Reply(response.status, body, dict(response.headers))


# The deploy route, whose merged review is shown by the engine's converge tick.
_DEPLOY_ROUTE = re.compile(r"/sources/([^/]+)/deploy")


@dataclass
class Engine:
    """The engine's API with a token kept fresh across a long run.

    A fresh deployment's admin must replace its issued password before the engine
    serves it anything else, and a run that has made that change holds the admin
    on ``new_password`` after it; login handles both.
    """

    base: str
    user: str
    password: str = field(repr=False)
    verify: bool = True
    token: str = field(default="", repr=False)
    new_password: str = field(default="", repr=False)
    #: The run's step table, which each review a held write opened adds a row to.
    rows: list[wizard.StepResult] | None = field(default=None, repr=False)

    def login(self) -> None:
        reply = self._request(
            "POST",
            "/auth/login",
            {"username": self.user, "password": self.password},
            auth=False,
        )
        if (
            reply.status == 401
            and self.new_password
            and self.new_password != self.password
        ):
            # An earlier run already replaced the issued password.
            self.password = self.new_password
            reply = self._request(
                "POST",
                "/auth/login",
                {"username": self.user, "password": self.password},
                auth=False,
            )
        if reply.status != 200:
            raise RuntimeError(f"engine login failed: {reply.status} {reply.body}")
        self.token = str(reply["access_token"])
        if isinstance(reply.body, dict) and reply.body.get("password_change_required"):
            self._complete_forced_change()

    def _complete_forced_change(self) -> None:
        """Replace the issued password, which the engine demands before anything else."""
        if not self.new_password:
            raise RuntimeError(
                f"'{self.user}' must change its issued password before the engine serves it. "
                "Set DFE_E2E_ADMIN_NEW_PASSWORD to the password to change it to"
            )
        # The engine's own-password route takes the password as well as the session.
        changed = self._request(
            "POST",
            "/auth/accounts/reset-password",
            {"current_password": self.password, "new_password": self.new_password},
        )
        if changed.status != 200:
            raise RuntimeError(
                f"forced password change failed: {changed.status} {changed.body}"
            )
        held = changed.held
        if held is not None:
            # The live account already holds the password. The merge makes it survive a rebuild, so a
            # failure is a row and does not stop the run.
            self._record(
                review.settle(held, f"the forced password change for '{self.user}'")
            )
        # The change ends every session the account held, so call() signs in again on the next 401.
        self.password = self.new_password

    def call(self, method: str, path: str, body: object = None) -> Reply:
        """One API call. A write the engine held for review is merged here and waited for.

        In production with gitops mode team the engine answers a write with a review
        and leaves main alone, so a caller that read the reply as applied would go on
        against a deployment that has not changed. A direct write returns as it came.

        Raises:
            review.ReviewError: The engine held the write and it could not be merged,
                or the engine did not show it once it was.
        """
        if not self.token:
            self.login()
        reply = self._request(method, path, body)
        if reply.status == 401:
            self.login()
            reply = self._request(method, path, body)
        held = reply.held if method != "GET" else None
        if held is not None:
            landed, deadline = self._landing(method, path, body, reply)
            outcome = review.settle(held, f"{method} {path}", landed, deadline)
            self._record(outcome)
            if not outcome.ok:
                raise review.ReviewError(outcome.detail)
            reply.settled = outcome
        return reply

    def _record(self, outcome: review.Settled) -> None:
        if self.rows is not None:
            self.rows.append(outcome.row())

    def _landing(
        self, method: str, path: str, body: object, reply: Reply
    ) -> tuple[Callable[[], bool] | None, float]:
        """The read that shows a merged write, and how long the engine gets to show it.

        A create is shown by the source reading back. A deploy is shown by the
        engine's converge tick applying it, which is the deploy record turning
        applied. Every other write is covered by the wait of the step after it.
        """
        route = path.partition("?")[0]
        answer = reply.body if isinstance(reply.body, dict) else {}
        if method == "POST" and route == "/sources" and isinstance(body, dict):
            if body.get("source"):
                return self._sources_read([str(body["source"])]), review.CREATE_DEADLINE
        if method == "POST" and route == "/sources/from-catalogue":
            names = [str(name) for name in answer.get("awaiting_review") or []]
            if names:
                return self._sources_read(names), review.CREATE_DEADLINE
        deploy = _DEPLOY_ROUTE.fullmatch(route)
        if method == "POST" and deploy and answer.get("version"):
            applied = self._deploy_applied(deploy[1], str(answer["version"]))
            return applied, review.DEPLOY_DEADLINE
        return None, review.CREATE_DEADLINE

    def _sources_read(self, names: list[str]) -> Callable[[], bool]:
        return lambda: all(
            self.call("GET", f"/sources/{name}").status == 200 for name in names
        )

    def _deploy_applied(self, name: str, version: str) -> Callable[[], bool]:
        def applied() -> bool:
            current = self.call("GET", f"/sources/{name}")
            versions = (
                current.body.get("versions") if isinstance(current.body, dict) else None
            )
            record = ((versions or {}).get(version) or {}).get(
                "source_deployment"
            ) or {}
            return current.status == 200 and record.get("applied") is True

        return applied

    def _request(
        self, method: str, path: str, body: object = None, *, auth: bool = True
    ) -> Reply:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(
            f"{self.base.rstrip('/')}/api/v1{path}",
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(
                request, timeout=180, context=tls_context(self.verify)
            ) as response:
                raw = response.read()
                status = response.status
                answered = dict(response.headers.items())
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
            answered = dict(exc.headers.items())
        try:
            decoded = json.loads(raw) if raw else None
        except ValueError:
            decoded = raw.decode(errors="replace")
        return Reply(status, decoded, answered)


#: A stored row's record as JSON text. dfe-loader writes a JSON payload to ``_json`` alone and
#: leaves ``_raw`` NULL, and LIKE refuses the JSON type, hence ``toString``.
RECORD_TEXT = "toString(_json)"

#: The bearer token a receiver that admits only known senders wants, beside DFE_E2E_RECEIVER_URL.
RECEIVER_TOKEN_ENV = "DFE_E2E_RECEIVER_TOKEN"


def receiver_headers() -> dict[str, str]:
    """The Authorization header for the receiver, or none when no token is set."""
    token = os.environ.get(RECEIVER_TOKEN_ENV, "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


# The kinds of source this suite mints as `acceptance-<kind>-<8 hex>`, a name the
# console's Sources list shows readably and its 40-character rule admits.
RUN_KINDS = ("filebeat", "elastic", "vector", "syslog", "aws", "onboard")
# The `<prefix><8 hex>` names earlier runs minted, which a sweep still clears.
LEGACY_RUN_PREFIXES = ("fb", "cw", "el", "vc", "sy", "onboard")
# The whole minted shape rather than the prefix alone, because a sweep removes
# sources and a deployment may own one called `elastic` or `fbprod`.
RUN_NAME = re.compile(
    rf"(?:acceptance-(?:{'|'.join(RUN_KINDS)})-|(?:{'|'.join(LEGACY_RUN_PREFIXES)}))"
    r"[0-9a-f]{8}"
)


def run_name(kind: str) -> str:
    """Return a new source name for *kind*, in the shape the stray sweep removes.

    Raises:
        ValueError: When *kind* is not one of RUN_KINDS.
    """
    if kind not in RUN_KINDS:
        raise ValueError(f"no source kind {kind!r}, expected one of {RUN_KINDS}")
    return f"acceptance-{kind}-{uuid.uuid4().hex[:8]}"


def table_ref(name: str) -> str:
    """Return *name* backtick-quoted, because a source label joins its words with '-'.

    Raises:
        ValueError: When *name* holds a backtick, which this quoting can't carry.
    """
    if "`" in name:
        raise ValueError(f"table name {name!r} holds a backtick")
    return f"`{name}`"


@dataclass
class Datastore:
    """ClickHouse over its HTTP interface, or over HTTPS verified against ca_file, else the system roots."""

    host: str
    port: int
    user: str
    password: str = field(default="", repr=False)
    database: str = "dfe"
    secure: bool = False
    ca_file: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Self:
        """The datastore `dfe-ops acceptance` names in a suite's DFE_E2E_CH_* variables."""
        secure = env.get("DFE_E2E_CH_SECURE", "") == "true"
        return cls(
            host=env.get("DFE_E2E_CH_HOST", ""),
            port=int(env.get("DFE_E2E_CH_PORT", "8443" if secure else "8123")),
            user=env.get("DFE_E2E_CH_USER", "default"),
            password=env.get("DFE_E2E_CH_PASSWORD", ""),
            database=env.get("DFE_E2E_CH_DB", "dfe"),
            secure=secure,
            ca_file=env.get("DFE_E2E_CH_CA_FILE", ""),
        )

    def query(self, sql: str) -> list[list]:
        params = urllib.parse.urlencode(
            {"database": self.database, "default_format": "JSONCompact"}
        )
        scheme = "https" if self.secure else "http"
        request = urllib.request.Request(
            f"{scheme}://{self.host}:{self.port}/?{params}",
            data=sql.encode(),
            method="POST",
            headers={"X-ClickHouse-User": self.user, "X-ClickHouse-Key": self.password},
        )
        context = (
            ssl.create_default_context(cafile=self.ca_file or None)
            if self.secure
            else None
        )
        try:
            with urllib.request.urlopen(
                request, timeout=60, context=context
            ) as response:
                return json.loads(response.read())["data"]
        except urllib.error.HTTPError as exc:
            text = exc.read().decode(errors="replace")
            if (
                "UNKNOWN_TABLE" in text
                or "doesn't exist" in text
                or "does not exist" in text
            ):
                return []
            raise RuntimeError(
                f"datastore refused the query: {exc.code} {text[:300]}"
            ) from exc

    def scalar(self, sql: str) -> int:
        rows = self.query(sql)
        return int(rows[0][0]) if rows else 0

    def table_exists(self, name: str) -> bool:
        return (
            self.scalar(
                f"SELECT count() FROM system.tables WHERE database = '{self.database}' AND name = '{name}'"
            )
            > 0
        )


def source_names(engine_url: str, verify: bool, token: str) -> tuple[str, ...]:
    """Every source the deployment currently carries."""
    request = urllib.request.Request(
        f"{engine_url.rstrip('/')}/api/v1/sources",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(
        request, timeout=60, context=tls_context(verify)
    ) as response:
        return tuple(str(item["name"]) for item in json.loads(response.read())["items"])


def remove_source(
    engine_url: str, verify: bool, token: str, name: str, deadline: float
) -> str:
    """Delete a source the run created, and confirm it went.

    Through the API rather than the console: this is the run tidying up after
    itself, not part of what it claims to prove.

    The confirmation is a read, not the DELETE's status. A delete commits to the
    deploy repo and reconciles the apps, which outlasts a gateway's own timeout,
    so a 504 on a delete that landed would otherwise read as a source left behind.

    Args:
        engine_url: Engine API base.
        verify: Whether to verify TLS.
        token: A bearer token for the engine.
        name: The source to remove.
        deadline: Seconds to keep checking that it went.

    Returns:
        One line saying whether it went.
    """
    request = urllib.request.Request(
        f"{engine_url.rstrip('/')}/api/v1/sources/{name}",
        method="DELETE",
        headers={"Authorization": f"Bearer {token}"},
    )
    status, held = "", None
    try:
        with urllib.request.urlopen(
            request, timeout=120, context=tls_context(verify)
        ) as response:
            status = str(response.status)
            held = _held_delete(response.headers, response.read())
    except urllib.error.HTTPError as exc:
        status = str(exc.code)
    except (urllib.error.URLError, OSError) as exc:
        status = type(exc).__name__

    reviewed = ""
    if held is not None:
        outcome = review.settle(held, f"DELETE /sources/{name}")
        if not outcome.ok:
            return f"could NOT remove {name}: {outcome.detail}"
        reviewed = f"; {outcome.detail}"

    until = time.monotonic() + deadline
    while True:
        try:
            if name not in source_names(engine_url, verify, token):
                return f"removed {name} (delete answered {status}{reviewed})"
        except urllib.error.URLError, OSError, ValueError, KeyError:
            pass
        if time.monotonic() >= until:
            return (
                f"could NOT remove {name}: still there {deadline:.0f}s after a {status}"
            )
        time.sleep(5)


def _held_delete(headers: Mapping[str, str], raw: bytes) -> review.Held | None:
    """The review a delete's reply names, or None when the delete went to main."""
    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        body = None
    return review.held_by(headers, body)


def engine_token(engine_url: str, verify: bool, user: str, password: str) -> str:
    """A bearer token for a run's own tidy-up, or empty when login fails."""
    request = urllib.request.Request(
        f"{engine_url.rstrip('/')}/api/v1/auth/login",
        data=json.dumps({"username": user, "password": password}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(
            request, timeout=60, context=tls_context(verify)
        ) as response:
            return str(json.loads(response.read())["access_token"])
    except urllib.error.URLError, OSError, ValueError, KeyError:
        return ""


def setup_status(engine_url: str, verify: bool) -> dict:
    """The deployment's setup contract.

    Args:
        engine_url: Engine API base.
        verify: Whether to verify TLS.

    Returns:
        The setup-status document.

    Raises:
        OnboardingError: The engine would not answer.
    """
    url = f"{engine_url.rstrip('/')}/api/v1/auth/setup-status"
    try:
        with urllib.request.urlopen(
            url, timeout=30, context=tls_context(verify)
        ) as response:
            return json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise wizard.OnboardingError(f"the engine did not serve {url}: {exc}") from exc


def companion(repo: Path, name: str) -> Path:
    """The checkout beside *repo*'s main clone, so a worktree resolves the same as a clone."""
    common = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    home = (repo / common).resolve().parent if common else repo
    return home.parent / name
