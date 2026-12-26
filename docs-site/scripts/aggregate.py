#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         docs-site/scripts/aggregate.py
#  Purpose:      Gather every public suite member's docs/ at the refs each
#                released stack pins into the docs site's content tree.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""aggregate -- one content tree per released DFE stack, pulled from the members.

    python3 docs-site/scripts/aggregate.py                  # every released stack
    python3 docs-site/scripts/aggregate.py --stack 2.2.1    # one of them
    python3 docs-site/scripts/aggregate.py --next           # plus /next/ from each default branch
    python3 docs-site/scripts/aggregate.py --work-dir .tmp/docs-clones   # keep the clones

A released stack is a versions.yaml block at `maturity: release`, not withdrawn,
named X.Y.Z or X.Y.Z-fix.N, less the stacks docs-site/publish.yaml drops.
Membership and the sidebar order come from `dfe-stack suite`, lane by lane, first
appearance winning. Each member is fetched anonymously at the ref its stack pins:
`apps.<member>` or `content.<member>`, and the stack's own tag for dfe-infra. A
member the stack does not pin, or one an anonymous fetch refuses, is reported and
left out.

publish.yaml also names the pages each member keeps internal, which are not
copied, the members whose docs mount inside another member's section, and docs
pins: a ref a released stack reads one member's docs/ at in place of its pin.
journeys.yaml places every published page in a journey section, and site.json
carries those placements to docusaurus.config.js, which builds the sidebar.

Writes, under --out (default docs-site/content/):

    <build>/<member>/...              the member's docs/, links that leave docs/ sent to GitHub
    <build>/<member>/_category_.json  its sidebar label and lane position
    <build>/<parent>/<member>/...     a member publish.yaml mounts under another
    <build>/...                       docs-site/content-root/, the suite's own pages
    _specs/<build>/dfe-engine.json    the engine's committed OpenAPI spec at its pin, MDX-safe
    _specs/<build>/dfe-engine.raw.json  the same spec byte for byte, for download
    _reports/strays-<build>.md        every docs/ file outside the documentation standard
    site.json                         the builds, newest release first, for docusaurus.config.js

Needs python3 and git, and reads public repositories only.
"""

import argparse
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SITE_ROOT = REPO_ROOT / "docs-site"
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import yaml_subset  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cli_reference  # noqa: E402

VERSIONS_FILE = REPO_ROOT / "versions.yaml"
DFE_STACK = REPO_ROOT / "scripts" / "dfe-stack"
CONTENT_ROOT = SITE_ROOT / "content-root"
DEFAULT_OUT = SITE_ROOT / "content"
PUBLISH_FILE = SITE_ROOT / "publish.yaml"
JOURNEYS_FILE = SITE_ROOT / "journeys.yaml"
# journeys.yaml's name for the suite's own pages, and for a member's catch-all rule.
ROOT_PAGES = "content-root"
# Where the site's own pages sit in STACK_REPO_MEMBER, so its docs/ can link to them.
ROOT_PAGES_IN_REPO = f"{SITE_ROOT.relative_to(REPO_ROOT).as_posix()}/{ROOT_PAGES}/"
DEFAULT_PLACE = "default"
# The publish.yaml internal path that keeps a member's whole docs/ off the site.
WHOLE_MEMBER = "all-pages"
# Files in content-root/ for the people editing it, never copied into a build.
EDITOR_ONLY = ("VOICE.md",)

# Where the site is served. docusaurus.config.js and agent_layer.py read it from site.json.
SITE_URL = "https://dfe.docs.hyperi.io"
GITHUB = "https://github.com"
RAW_GITHUB = "https://raw.githubusercontent.com"
RELEASE = "release"
WITHDRAWN = "withdrawn"
NEXT = "next"
_COMMIT = re.compile(r"[0-9a-f]{40}")
HEAD = "HEAD"
# release.yml cuts the stack version as this repo's own tag.
STACK_REPO_MEMBER = "dfe-infra"
PIN_SECTIONS = ("apps", "content")
# Working artefacts some docs/ trees carry, which are not product documentation.
WORKING_DIRS = frozenset({"plans", "superpowers"})
# The documentation standard binds the repos we control upstream. A fork follows its upstream.
UPSTREAM_LED = frozenset({"fork"})
SPEC_MEMBER = "dfe-engine"
# Where the engine commits its spec: openapi/ from v1.22.83, openapi-spec/ before it.
SPEC_FILES = ("openapi/openapi.json", "openapi-spec/openapi.json")
API_DIR = "api"
API_LABEL = "HTTP API reference"
# Tables dfe-infra generates from its charts: page region name -> the file that fills it.
GENERATED_REGIONS = {"dfe-keda-table": "docs-site/generated/keda-table.md"}
SPARSE_PATTERNS = (
    "/docs/",
    *(f"/{path}" for path in SPEC_FILES),
    *(f"/{path}" for path in GENERATED_REGIONS.values()),
)
# The root pages hold the sidebar positions below this one, and members follow in lane order.
FIRST_MEMBER_POSITION = 10
MARKDOWN = (".md", ".mdx")
NOT_RENDERED = (".rst", ".adoc", ".txt")
IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")
BANNED_NAMES = frozenset(
    {"design.md", "context.md", "notes.md", "todo.md", "scratch.md"}
)
LANDING = "README.md"
_LANDINGS = frozenset({"readme.md", "index.md"})
# A member with no landing page opens its sidebar section on its architecture page.
ARCHITECTURE = ("architecture.md", "ARCHITECTURE.md")
# What git prints when an anonymous fetch meets a private or missing repository.
REFUSED = ("could not read Username", "Repository not found", "Authentication failed")
# What git prints when a network call dies on a stalled, reset or failing connection.
TRANSIENT = re.compile(
    r"timed out|operation too slow|connection reset|connection refused"
    r"|could not resolve host|temporary failure in name resolution"
    r"|returned error: 5\d\d|rpc failed|early eof|remote end hung up"
    r"|failed to connect",
    re.IGNORECASE,
)
# libcurl's connect phase ignores http.lowSpeedLimit, so a dropped SYN waits its own
# 300 s default and only a hard cap on the git call ends it sooner.
GIT_NETWORK_TIMEOUT = 120
# Seconds to wait before the second and third attempt at a stalled fetch.
RETRY_BACKOFF = (5.0, 15.0)
CATEGORY_FILE = "_category_.json"
SITE_FILE = "site.json"

# X.Y.Z, or X.Y.Z-fix.N for a fix release cut on an earlier stack.
_RELEASE_NAME = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-fix\.(\d+))?")
# A library's release tag: vX.Y.Z or X.Y.Z, with no pre-release suffix.
_RELEASE_TAG = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
_INLINE_TARGET = re.compile(r"(\]\(\s*)(<[^>\n]*>|[^)\s]+)")
_REF_DEFINITION = re.compile(r"^( {0,3}\[[^\]\n]+\]:[ \t]*)(<[^>\n]*>|\S+)")
_HTML_TARGET = re.compile(r"(\b(?:href|src)\s*=\s*\")([^\"]*)(\")")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
# A brace opens a JSX expression, and a less-than opens a tag only before a letter, / or !.
_MDX_SPECIAL = re.compile(r"(?<!\\)([{}]|<(?=[A-Za-z/!]))")
_MDX_REFERENCE = {"{": "&#123;", "}": "&#125;", "<": "&lt;"}
_FRONT_MATTER = re.compile(r"\A---\r?\n.*?\r?\n---[ \t]*\r?\n", re.DOTALL)
# Docusaurus counts an anchor by its id only so a link to an <a name> fails the build.
_NAMED_ANCHOR = re.compile(r"(<a\s+)name(?=\s*=)")
_LEADING_COMMENT = re.compile(r"\A\s*<!--.*?-->[ \t]*(?:\r?\n)*", re.DOTALL)
_TITLE_FIELD = re.compile(r"^title:[ \t]*(.+?)[ \t]*$", re.MULTILINE)
_H1 = re.compile(r"^#[ \t]+(.+?)[ \t#]*$", re.MULTILINE)
# The page aggregate.py writes where a section's docs/ has no landing of its own.
SECTION_INDEX = "index.md"
# The first line of that page, which docs-site/scripts/gate.py skips: its titles are checked on their own pages.
SECTION_INDEX_MARK = "<!-- aggregate.py: section index -->"


class Rule(StrEnum):
    """Why a docs/ file sits outside the documentation standard, or a member was left out."""

    LANDING = "no README.md landing page"
    INDEX_LANDING = "landing page named index.md (the standard lands on README.md)"
    CASE = "uppercase in the filename (lowercase-kebab .md)"
    UNDERSCORE = "underscore in the filename (separate words with a hyphen)"
    BANNED = "a file the standard bans from docs/"
    NOT_MARKDOWN = "prose that is not markdown, so it is not rendered"
    WORKING = "working artefacts, not published"
    SYMLINK = "a symbolic link, not published"
    LINK = "a link that leaves the repository"
    NO_PIN = "no pin in this stack"
    REFUSED = "an anonymous fetch was refused"
    NO_DOCS = "no docs/ at the pinned ref"
    NO_SPEC = "no committed OpenAPI spec at the pinned ref"
    NO_DOCKER = "no docker on this host, so no CLI reference page"
    NO_CLI = "the engine image at the pinned ref renders no CLI reference page"
    ALL_INTERNAL = "every page is internal, so nothing is published"


LEFT_OUT = frozenset({Rule.NO_PIN, Rule.REFUSED, Rule.NO_DOCS, Rule.ALL_INTERNAL})


class FetchError(RuntimeError):
    """A git command failed for a reason other than the repository being private."""


class RefusedError(FetchError):
    """An anonymous fetch was refused: the repository is private, renamed or gone."""


class TransientError(FetchError):
    """A git network call failed on a timeout, a reset or refused connection, or a 5xx."""


@dataclass(frozen=True, slots=True)
class Member:
    """One suite member, in sidebar order.

    Attributes:
        name: The suite.yaml node name.
        repo: The GitHub owner/name it lives at.
        lane: The first lane that lists it.
        position: Its sidebar position.
        classification: The node's declared classification, such as product or fork.
        group: The Components group publish.yaml puts it in, or "" for none.
    """

    name: str
    repo: str
    lane: str
    position: int
    classification: str = ""
    group: str = ""


@dataclass(frozen=True, slots=True)
class Build:
    """One static build of the site: a released stack, or the unlisted preview.

    Attributes:
        name: The stack version, or ``next``.
        base_url: Where the build is served.
        listed: Whether the version dropdown shows it.
        refs: The ref each member is fetched at. A member absent here has no pin.
        docs_refs: The ref a member's docs/ is read at instead, from publish.yaml.
            The engine's OpenAPI spec stays at its `refs` pin.
    """

    name: str
    base_url: str
    listed: bool
    refs: Mapping[str, str]
    docs_refs: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Checkout:
    """A sparse checkout of one member at one ref.

    Attributes:
        path: The checkout's root.
        commit: The commit the ref resolved to.
    """

    path: Path
    commit: str


@dataclass(frozen=True, slots=True)
class Finding:
    """One stray: a file outside the standard, or a member left out.

    Attributes:
        member: The member it belongs to.
        path: The repo path it concerns.
        rule: What is wrong with it.
        detail: The link target or other specifics, when there are any.
    """

    member: str
    path: str
    rule: Rule
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Policy:
    """What publish.yaml says to leave out and where to mount a member.

    Attributes:
        dropped: Released stacks the site does not build.
        mounts: member -> the member whose section it mounts inside.
        internal: member -> repo paths it keeps off the site. A path ending in /
            covers a directory.
        docs_refs: stack -> member -> the ref its docs/ is read at for that stack.
        groups: Each Components group with its members, in sidebar order.
        latest: Members no stack pins, read at their newest release tag.
    """

    dropped: frozenset[str] = frozenset()
    mounts: Mapping[str, str] = field(default_factory=dict)
    internal: Mapping[str, frozenset[str]] = field(default_factory=dict)
    docs_refs: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    groups: tuple[tuple[str, tuple[str, ...]], ...] = ()
    latest: frozenset[str] = frozenset()

    def internal_to(self, member: str) -> frozenset[str]:
        """The repo paths one member keeps off the site.

        Args:
            member: The member's name.

        Returns:
            Its internal paths, such as ``docs/testing-cycle.md`` or ``docs/archive/``.
        """
        return self.internal.get(member, frozenset())


@dataclass(frozen=True, slots=True)
class Journeys:
    """The sidebar journeys.yaml sets: journeys, their sections, and where pages sit.

    Attributes:
        order: Each journey with its sections, in sidebar order.
        placement: member (or ``content-root``) -> a path under its docs/ ->
            ``Journey / Section``, or "" for the top of the sidebar.
    """

    order: tuple[tuple[str, tuple[str, ...]], ...] = ()
    placement: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def keys_for(self, member: str, prefix: str) -> dict[str, str]:
        """One member's placements, keyed the way docusaurus.config.js matches doc ids.

        Args:
            member: The member, or ``content-root``.
            prefix: Where its pages sit in the build, such as ``dfe-ui/dfe-hyperdx``.

        Returns:
            Doc id, or id prefix ending in /, -> ``Journey / Section``. The longest
            key that matches a doc id wins.

        Raises:
            SystemExit: The member publishes pages and journeys.yaml does not place it.
        """
        rules = self.placement.get(member)
        if rules is None:
            raise SystemExit(
                f"error: {JOURNEYS_FILE.name}: {member} publishes and has no placement"
            )
        base = f"{prefix}/" if prefix else ""
        keys: dict[str, str] = {}
        for path, place in rules.items():
            if path == DEFAULT_PLACE:
                keys[base] = place
            elif path.lower().endswith(MARKDOWN):
                keys[base + posixpath.splitext(path)[0]] = place
            else:
                keys[base + path] = place
        return keys

    def manifest(self) -> list[dict[str, object]]:
        """The journeys and sections for site.json, in sidebar order."""
        return [
            {"label": label, "sections": list(sections)}
            for label, sections in self.order
        ]


@dataclass(slots=True)
class BuildResult:
    """What one build assembled, for site.json and the stray report.

    Attributes:
        build: The build assembled.
        members: One site.json entry per member included.
        fetched: Member name -> the commit fetched, for every member fetched, docs or not.
        findings: Every stray and every member left out.
        openapi: The OpenAPI paths for docusaurus.config.js, when the engine has a spec.
        cli: The generated CLI reference page and the image it came from, when rendered.
        placements: Doc id or id prefix -> "Journey / Section", for the sidebar.
    """

    build: Build
    members: list[dict[str, str]] = field(default_factory=list)
    fetched: dict[str, str] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    openapi: dict[str, str] | None = None
    cli: dict[str, str] | None = None
    placements: dict[str, str] = field(default_factory=dict)


def _run(
    cmd: list[str],
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    """Run a command and capture its text output as UTF-8, never raising on a bad byte.

    Args:
        cmd: The argument list.
        env: The environment, or None for the current one.
        timeout: Seconds before the command and its children are killed, or None.

    Returns:
        The finished process. A command killed at `timeout` returns 124 and a stderr
        saying it timed out.
    """
    if timeout is None:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
    # Its own session, so the kill reaches git-remote-https that holds the pipes open.
    with subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if hasattr(os, "killpg"):
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            process.communicate()
            return subprocess.CompletedProcess(
                cmd, 124, "", f"timed out after {timeout:g} s"
            )
    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)


def anonymous_git_env() -> dict[str, str]:
    """An environment in which git can reach no credential and prompt for none.

    Returns:
        The current environment less every GIT_* variable, with no global or system
        config (so no credential helper or URL rewrite) and terminal prompts off.
    """
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        # A transfer under 1 KB/s for 30 s is dead. Env, not `-c`, so every git call
        # inherits it, the lazy blob fetch inside `checkout` included.
        GIT_HTTP_LOW_SPEED_LIMIT="1000",
        GIT_HTTP_LOW_SPEED_TIME="30",
    )
    return env


class Fetcher:
    """Anonymous, shallow, sparse checkouts of member repositories, one per repo and ref."""

    def __init__(
        self,
        work: Path,
        git_base: str = GITHUB,
        local: Mapping[str, Path] | None = None,
    ) -> None:
        """Fetch into `work`, from repositories under `git_base`.

        Args:
            work: The directory the checkouts are made in. A checkout already there,
                at a ref other than HEAD, is reused.
            git_base: The URL the owner/name repo paths are appended to.
            local: owner/name -> a working tree served as that repo at every ref, so
                uncommitted docs/ edits can be previewed.
        """
        self._work = work
        self._base = git_base.rstrip("/")
        self._env = anonymous_git_env()
        self._local = dict(local) if local is not None else {}
        self._done: dict[tuple[str, str], Checkout] = {}

    def fetch(self, repo: str, ref: str) -> Checkout:
        """Check `repo` out at `ref`, docs/ and the OpenAPI spec only.

        Args:
            repo: The owner/name to fetch.
            ref: A tag, a commit or HEAD.

        Returns:
            The checkout.

        Raises:
            RefusedError: The anonymous fetch was refused.
            FetchError: Any other git failure, a missing ref among them.
        """
        if repo in self._local:
            return local_checkout(self._local[repo])
        key = (repo, ref)
        if key in self._done:
            return self._done[key]
        dest = self._work / f"{repo.replace('/', '__')}@{ref}"
        marker = dest / ".git" / "dfe-docs-commit"
        sparse = dest / ".git" / "info" / "sparse-checkout"
        same_paths = sparse.is_file() and sparse.read_text(
            encoding="utf-8"
        ).split() == list(SPARSE_PATTERNS)
        if ref != HEAD and marker.is_file() and same_paths:
            checkout = Checkout(dest, marker.read_text(encoding="utf-8").strip())
        else:
            if dest.exists():
                shutil.rmtree(dest)
            checkout = self._checkout(repo, ref, dest)
            marker.write_text(checkout.commit + "\n", encoding="utf-8", newline="\n")
        self._done[key] = checkout
        return checkout

    def _checkout(self, repo: str, ref: str, dest: Path) -> Checkout:
        """Make the checkout, trying again on a transient network failure.

        Args:
            repo: The owner/name to fetch.
            ref: A tag, a commit or HEAD.
            dest: Where to check it out. Emptied before every attempt.

        Returns:
            The checkout.

        Raises:
            RefusedError: The repository is private, renamed or gone. Never retried.
            FetchError: A failure that trying again won't fix, such as a missing ref,
                or the last transient failure once every attempt is spent.
        """

        def attempt() -> Checkout:
            if dest.exists():
                shutil.rmtree(dest)
            return self._attempt(repo, ref, dest)

        return self._retrying(f"{repo}@{ref}", attempt)

    @staticmethod
    def _retrying[T](what: str, attempt: Callable[[], T]) -> T:
        """Call `attempt`, again after each transient network failure while attempts last."""
        attempts = len(RETRY_BACKOFF) + 1
        for number, delay in enumerate(RETRY_BACKOFF, start=1):
            try:
                return attempt()
            except TransientError as exc:
                print(
                    f"retry: {what} attempt {number}/{attempts} failed "
                    f"({exc}), next in {delay:g} s",
                    file=sys.stderr,
                )
                time.sleep(delay)
        return attempt()

    def _attempt(self, repo: str, ref: str, dest: Path) -> Checkout:
        url = f"{self._base}/{repo}.git"
        self._git("init", "-q", str(dest))
        self._git("-C", str(dest), "remote", "add", "origin", url)
        sparse = dest / ".git" / "info" / "sparse-checkout"
        sparse.parent.mkdir(parents=True, exist_ok=True)
        sparse.write_text(
            "\n".join(SPARSE_PATTERNS) + "\n", encoding="utf-8", newline="\n"
        )
        self._git("-C", str(dest), "config", "core.sparseCheckout", "true")
        self._git(
            "-C",
            str(dest),
            "fetch",
            "-q",
            "--depth",
            "1",
            "--filter=blob:none",
            "origin",
            ref,
            timeout=GIT_NETWORK_TIMEOUT,
        )
        self._git(
            "-C", str(dest), "checkout", "-q", "FETCH_HEAD", timeout=GIT_NETWORK_TIMEOUT
        )
        commit = self._git("-C", str(dest), "rev-parse", "FETCH_HEAD^{commit}").strip()
        return Checkout(dest, commit)

    def newest_release(self, repo: str) -> str | None:
        """The repo's newest release tag, or None when it has none.

        Args:
            repo: The owner/name path under the git base.

        Returns:
            The highest vX.Y.Z or X.Y.Z tag, pre-releases left out. HEAD for a repo
            served from a working tree, which holds one version.

        Raises:
            RefusedError: The repository is private, renamed or gone. Never retried.
            FetchError: Any other git failure, once every attempt is spent.
        """
        if repo in self._local:
            return HEAD
        url = f"{self._base}/{repo}.git"
        out = self._retrying(
            f"{repo} tags",
            lambda: self._git(
                "ls-remote", "--tags", "--refs", url, timeout=GIT_NETWORK_TIMEOUT
            ),
        )
        tags = [line.rsplit("refs/tags/", 1)[-1] for line in out.splitlines()]
        return newest_release_tag(tags)

    def _git(self, *args: str, timeout: float | None = None) -> str:
        done = _run(["git", *args], env=self._env, timeout=timeout)
        if done.returncode == 0:
            return done.stdout
        message = (
            f"git {' '.join(args)} failed ({done.returncode}): {done.stderr.strip()}"
        )
        if any(sign in done.stderr for sign in REFUSED):
            raise RefusedError(message)
        if TRANSIENT.search(done.stderr):
            raise TransientError(message)
        raise FetchError(message)


def newest_release_tag(tags: Iterable[str]) -> str | None:
    """The highest release tag among `tags`, or None when none is a release.

    Args:
        tags: Tag names, such as ``v2.14.83`` or ``v0.5.7-rc.1``.

    Returns:
        The highest vX.Y.Z or X.Y.Z tag. A pre-release suffix rules a tag out.
    """
    releases = [
        (tuple(int(part) for part in found.groups()), tag)
        for tag in tags
        if (found := _RELEASE_TAG.fullmatch(tag))
    ]
    return max(releases)[1] if releases else None


def with_latest(builds: Iterable[Build], latest: Mapping[str, str]) -> list[Build]:
    """Each listed build with the unpinned members' newest release tags added.

    Args:
        builds: The planned builds.
        latest: member -> its newest release tag.

    Returns:
        The builds. A stack's own pin beats a newest tag, and /next/ is unchanged.
    """
    return [
        replace(build, refs={**latest, **build.refs}) if build.listed else build
        for build in builds
    ]


def recorded_tags(site_file: Path, libraries: Iterable[str]) -> dict[str, str]:
    """The library tags another assembly put in its listed builds.

    Args:
        site_file: The site.json that assembly wrote.
        libraries: The members read at their newest release.

    Returns:
        member -> the tag, without a member that assembly left out.
    """
    site = json.loads(site_file.read_text(encoding="utf-8"))
    listed = (build for build in site["builds"] if build["listed"])
    return {
        member["name"]: member["ref"]
        for build in listed
        for member in build["members"]
        if member["name"] in set(libraries)
    }


def newest_tags(
    fetcher: Fetcher, libraries: Iterable[Member]
) -> tuple[dict[str, str], list[str]]:
    """Look up each library's newest release tag.

    Args:
        fetcher: Where the tags are read.
        libraries: The members read at their newest release.

    Returns:
        member -> its tag, and the members whose lookup was refused. A library with
        no release tag is in neither, and is left out of the listed builds.

    Raises:
        FetchError: A lookup failed for any other reason.
    """
    latest: dict[str, str] = {}
    refused: list[str] = []
    for member in libraries:
        try:
            tag = fetcher.newest_release(member.repo)
        except RefusedError as exc:
            print(f"  {member.name}: left out, {exc}", file=sys.stderr)
            refused.append(member.name)
            continue
        if tag:
            latest[member.name] = tag
        else:
            print(f"  {member.name}: no release tag, left out", file=sys.stderr)
    return latest, refused


def released_stacks(tree: Mapping[str, object]) -> list[str]:
    """The released stacks in a parsed versions.yaml, newest first.

    Args:
        tree: versions.yaml as `yaml_subset.parse` returns it.

    Returns:
        Every stack at `maturity: release`, not withdrawn, named X.Y.Z or X.Y.Z-fix.N.
    """
    stacks = tree.get("stacks")
    if not isinstance(stacks, dict):
        return []
    found: list[tuple[tuple[int, ...], str]] = []
    for name, block in stacks.items():
        match = _RELEASE_NAME.fullmatch(name)
        if not match or not isinstance(block, dict):
            continue
        if block.get("maturity") == RELEASE and block.get("support") != WITHDRAWN:
            found.append((tuple(int(part or 0) for part in match.groups()), name))
    return [name for _, name in sorted(found, reverse=True)]


def load_suite(dfe_stack: Path = DFE_STACK) -> dict:
    """Read suite.yaml's whole graph through `dfe-stack suite`, which validates it first.

    Args:
        dfe_stack: The dfe-stack CLI.

    Returns:
        The graph as JSON: nodes, edges and lanes.

    Raises:
        SystemExit: dfe-stack refused the graph.
    """
    done = _run([sys.executable, str(dfe_stack), "suite"])
    if done.returncode != 0:
        raise SystemExit(f"error: dfe-stack suite failed:\n{done.stderr.strip()}")
    return json.loads(done.stdout)


def load_policy(tree: Mapping[str, object], members: Iterable[str]) -> Policy:
    """Read a parsed publish.yaml, refusing anything that names no member.

    Args:
        tree: publish.yaml as `yaml_subset.parse` returns it.
        members: Every suite member's name.

    Returns:
        The policy.

    Raises:
        SystemExit: A section is not a map, a name is not a member, a member mounts
            under itself or under a member that is mounted in turn, a path leaves
            docs/, or a group names a mounted member or one another group holds.
    """
    known = set(members)
    keys = (
        "dropped_versions",
        "mount_under",
        "internal",
        "docs_refs",
        "sidebar_groups",
        "latest_release",
    )
    sections = {key: tree.get(key) or {} for key in keys}
    problems = [
        f"`{key}` is not a map"
        for key, value in sections.items()
        if not isinstance(value, dict)
    ]
    if problems:
        raise SystemExit(f"error: {PUBLISH_FILE.name}: {'; '.join(problems)}")
    mounts = {
        str(child): str(parent) for child, parent in sections["mount_under"].items()
    }
    for child, parent in mounts.items():
        if child not in known or parent not in known:
            problems.append(f"mount_under {child} -> {parent}: not both members")
        elif child == parent or parent in mounts:
            problems.append(
                f"mount_under {child} -> {parent}: a parent must mount at the top level"
            )
    internal: dict[str, frozenset[str]] = {}
    for member, paths in sections["internal"].items():
        if member not in known or not isinstance(paths, dict):
            problems.append(f"internal {member}: not a member with a map of paths")
            continue
        bad = [
            path for path in paths if path.startswith("/") or ".." in path.split("/")
        ]
        problems += [
            f"internal {member}: {path} is not a path under docs/" for path in bad
        ]
        internal[member] = frozenset(
            "docs/" if path == WHOLE_MEMBER else f"docs/{path}" for path in paths
        )
    docs_refs: dict[str, dict[str, str]] = {}
    for stack, pins in sections["docs_refs"].items():
        if not isinstance(pins, dict):
            problems.append(f"docs_refs {stack}: not a map of member -> ref")
            continue
        for member, ref in pins.items():
            if member not in known or not isinstance(ref, str) or not ref:
                problems.append(f"docs_refs {stack} {member}: not a member with a ref")
                continue
            docs_refs.setdefault(str(stack), {})[member] = ref
    groups: list[tuple[str, tuple[str, ...]]] = []
    seen: set[str] = set()
    for label, names in sections["sidebar_groups"].items():
        if not isinstance(names, dict) or not names:
            problems.append(f"sidebar_groups {label}: not a map of members")
            continue
        for name in names:
            if name not in known or name in mounts or name in seen:
                problems.append(
                    f"sidebar_groups {label} {name}: not a top-level member in one group"
                )
        seen.update(names)
        groups.append((str(label), tuple(str(name) for name in names)))
    latest = frozenset(str(name) for name in sections["latest_release"])
    problems += [f"latest_release {name}: not a member" for name in latest - known]
    if problems:
        raise SystemExit(f"error: {PUBLISH_FILE.name}: {'; '.join(problems)}")
    return Policy(
        frozenset(sections["dropped_versions"]),
        mounts,
        internal,
        docs_refs,
        tuple(groups),
        latest,
    )


def load_journeys(tree: Mapping[str, object], members: Iterable[str]) -> Journeys:
    """Read a parsed journeys.yaml, refusing any place the sidebar does not define.

    Args:
        tree: journeys.yaml as `yaml_subset.parse` returns it.
        members: Every suite member's name.

    Returns:
        The journeys.

    Raises:
        SystemExit: A section is not a map, a name is neither a member nor
            content-root, a member has no default, or a place names no journey and
            section in the sidebar.
    """
    sidebar = tree.get("sidebar") or {}
    placement = tree.get("placement") or {}
    if not isinstance(sidebar, dict) or not isinstance(placement, dict):
        raise SystemExit(
            f"error: {JOURNEYS_FILE.name}: `sidebar` and `placement` are maps"
        )
    order = tuple(
        (journey, tuple(sections) if isinstance(sections, dict) else ())
        for journey, sections in sidebar.items()
    )
    places = {""} | {
        f"{journey} / {section}" for journey, sections in order for section in sections
    }
    known = set(members) | {ROOT_PAGES}
    problems: list[str] = []
    rules: dict[str, dict[str, str]] = {}
    for member, paths in placement.items():
        if member not in known or not isinstance(paths, dict):
            problems.append(f"placement {member}: not a member with a map of paths")
            continue
        if DEFAULT_PLACE not in paths:
            problems.append(f"placement {member}: no `{DEFAULT_PLACE}`")
        problems += [
            f"placement {member} {path}: {place!r} is no journey and section in `sidebar`"
            for path, place in paths.items()
            if place not in places
        ]
        rules[member] = dict(paths)
    if problems:
        raise SystemExit(f"error: {JOURNEYS_FILE.name}: {'; '.join(problems)}")
    return Journeys(order, rules)


def local_checkout(path: Path) -> Checkout:
    """Return a working tree as a checkout, at its HEAD commit, or "local" outside git.

    Args:
        path: The working tree's root.

    Returns:
        The checkout.
    """
    done = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return Checkout(path, done.stdout.strip() if done.returncode == 0 else "local")


def parse_local(values: Iterable[str], members: Iterable[Member]) -> dict[str, Path]:
    """Read --local MEMBER=PATH values into owner/name -> working tree.

    Args:
        values: The values as given.
        members: The suite members, which name the repos.

    Returns:
        owner/name -> the working tree's root.

    Raises:
        SystemExit: A value is not MEMBER=PATH, names no member, or has no docs/.
    """
    repos = {member.name: member.repo for member in members}
    local: dict[str, Path] = {}
    for value in values:
        name, eq, path = value.partition("=")
        if not eq or name not in repos:
            raise SystemExit(
                f"error: --local {value}: want MEMBER=PATH for a suite member"
            )
        root = Path(path).expanduser().resolve()
        if not (root / "docs").is_dir():
            raise SystemExit(f"error: --local {value}: {root} has no docs/")
        local[repos[name]] = root
    return local


def is_internal(repo_path: str, internal: frozenset[str]) -> bool:
    """Whether a repo path is one of a member's internal pages, or sits in an internal directory.

    Args:
        repo_path: A normalised repo path, such as ``docs/archive/old.md``.
        internal: The member's internal paths.

    Returns:
        True when the path is kept off the site. The comparison ignores case, so a
        lowercase key also covers the upper-case file a frozen stack tag still carries.
    """
    directory = repo_path.rstrip("/").lower() + "/"
    folded = {path.lower() for path in internal}
    return directory.rstrip("/") in folded or any(
        path.endswith("/") and directory.startswith(path) for path in folded
    )


def ordered_members(graph: Mapping[str, object]) -> list[Member]:
    """Every member, in the order the lanes first list it.

    Args:
        graph: The suite graph `load_suite` returns.

    Returns:
        One Member per node a lane names, positioned from FIRST_MEMBER_POSITION.
    """
    nodes = graph.get("nodes", {})
    first_lane: dict[str, str] = {}
    for lane in graph.get("lanes", []):
        for name in lane.get("members", []):
            first_lane.setdefault(name, lane["name"])
    return [
        Member(
            name,
            nodes[name]["repo"],
            lane,
            FIRST_MEMBER_POSITION + index,
            nodes[name].get("classification", ""),
        )
        for index, (name, lane) in enumerate(first_lane.items())
    ]


def grouped_members(
    members: Iterable[Member], groups: Iterable[tuple[str, Iterable[str]]]
) -> list[Member]:
    """The members in Components order: each group's in its order, then the rest.

    Args:
        members: The suite members, in lane order.
        groups: Each group's label with its member names, as publish.yaml lists them.

    Returns:
        The members, each grouped one carrying its label, repositioned from
        FIRST_MEMBER_POSITION.
    """
    members = list(members)
    by_name = {member.name: member for member in members}
    ordered: list[Member] = []
    for label, names in groups:
        ordered += [replace(by_name[name], group=label) for name in names]
    placed = {member.name for member in ordered}
    ordered += [member for member in members if member.name not in placed]
    return [
        replace(member, position=FIRST_MEMBER_POSITION + index)
        for index, member in enumerate(ordered)
    ]


def stack_refs(
    stack: str, block: Mapping[str, object], members: Iterable[Member]
) -> dict[str, str]:
    """The ref one stack pins for each member it pins.

    Args:
        stack: The stack version, which is also dfe-infra's tag.
        block: The stack's block from versions.yaml.
        members: The suite members.

    Returns:
        member name -> ref, for each member the stack pins.
    """
    refs: dict[str, str] = {}
    for member in members:
        if member.name == STACK_REPO_MEMBER:
            refs[member.name] = stack
            continue
        for section in PIN_SECTIONS:
            pins = block.get(section)
            ref = pins.get(member.name) if isinstance(pins, dict) else None
            if isinstance(ref, str) and ref:
                refs[member.name] = ref
                break
    return refs


def relink(
    target: str,
    *,
    doc_dir: str,
    repo: str,
    ref: str,
    internal: frozenset[str] = frozenset(),
    unlanded: frozenset[str] = frozenset(),
    titles: Mapping[str, str] | None = None,
    mount: str = "",
) -> tuple[str, bool]:
    """Point one link target that leaves the published docs at the file on GitHub, at `ref`.

    Args:
        target: The link target as written, optionally in angle brackets.
        doc_dir: The repo path of the directory holding the linking file.
        repo: The member's owner/name.
        ref: The tag or commit the file was fetched at.
        internal: The member's internal paths, which are linked on GitHub like any
            file outside docs/.
        unlanded: The member's directories with no landing page, which GitHub lists and
            the site can't open.
        titles: Page -> the anchor GitHub gives its title. Docusaurus gives a title none
            so a link to one goes to the page.
        mount: Where the member's docs/ lands in the build, set for STACK_REPO_MEMBER
            only. A link into the site's own pages then stays on the site.

    Returns:
        The target to write, and whether it escaped the repository (left unchanged).
    """
    bracketed = target.startswith("<") and target.endswith(">")
    raw = target[1:-1] if bracketed else target
    if not raw or raw.startswith(("#", "//")) or _SCHEME.match(raw):
        return target, False
    path, hash_mark, fragment = raw.partition("#")
    path, query_mark, query = path.partition("?")
    if not path:
        return target, False
    absolute = path.startswith("/")
    joined = path.lstrip("/") if absolute else posixpath.join(doc_dir, path)
    resolved = posixpath.normpath(joined)
    if resolved == ".." or resolved.startswith("../"):
        return target, True
    suffix = f"{query_mark}{query}{hash_mark}{fragment}"
    if mount and resolved.startswith(ROOT_PAGES_IN_REPO):
        here = posixpath.normpath(
            posixpath.join(mount, posixpath.relpath(doc_dir, "docs"))
        )
        new = posixpath.relpath(resolved[len(ROOT_PAGES_IN_REPO) :], here) + suffix
        return (f"<{new}>" if bracketed else new), False
    parts = resolved.split("/")
    # A directory link lands on its README.md, so an internal landing unpublishes the link.
    landing = f"{resolved}/{LANDING}" if path.endswith("/") else resolved
    published = (
        parts[0] == "docs"
        and not WORKING_DIRS.intersection(parts[1:])
        and not is_internal(resolved, internal)
        and not is_internal(landing, internal)
        and resolved not in unlanded
    )
    if published:
        titled = bool(fragment) and (titles or {}).get(resolved) == fragment
        if titled:
            suffix = f"{query_mark}{query}"
        if not absolute:
            if not titled:
                return target, False
            return (f"<{path}{suffix}>" if bracketed else path + suffix), False
        local = posixpath.relpath(resolved, doc_dir) + (
            "/" if path.endswith("/") else ""
        )
        new = local + suffix
    elif resolved == ".":
        new = f"{GITHUB}/{repo}/tree/{ref}{suffix}"
    elif resolved.lower().endswith(IMAGES):
        new = f"{RAW_GITHUB}/{repo}/{ref}/{resolved}{suffix}"
    else:
        directory = path.endswith("/") or resolved in unlanded
        kind = "tree" if directory else "blob"
        new = f"{GITHUB}/{repo}/{kind}/{ref}/{resolved}{suffix}"
    return (f"<{new}>" if bracketed else new), False


def rewrite_links(
    text: str,
    *,
    doc_path: str,
    repo: str,
    ref: str,
    internal: frozenset[str] = frozenset(),
    unlanded: frozenset[str] = frozenset(),
    titles: Mapping[str, str] | None = None,
    mount: str = "",
) -> tuple[str, list[str]]:
    """Rewrite every link in a markdown file that leaves the published docs, outside code.

    Inline links and images, reference definitions and HTML href/src attributes are
    read. Fenced code blocks and inline code spans are left as written.

    Args:
        text: The file's markdown.
        doc_path: The file's repo path, such as ``docs/deployment/aws.md``.
        repo: The member's owner/name.
        ref: The tag or commit the file was fetched at.
        internal: The member's internal paths.
        unlanded: The member's directories with no landing page.
        titles: Page -> its title's anchor, as `relink` takes it.
        mount: Where the member's docs/ lands in the build, as `relink` takes it.

    Returns:
        The rewritten markdown, and each target that escaped the repository.
    """
    doc_dir = posixpath.dirname(doc_path)
    escaped: list[str] = []

    def fix(match: re.Match[str]) -> str:
        new, escapes = relink(
            match.group(2),
            doc_dir=doc_dir,
            repo=repo,
            ref=ref,
            internal=internal,
            unlanded=unlanded,
            titles=titles,
            mount=mount,
        )
        if escapes:
            escaped.append(match.group(2))
        closing = match.group(3) if match.re is _HTML_TARGET else ""
        return match.group(1) + new + closing

    def prose(segment: str, at_line_start: bool) -> str:
        if at_line_start:
            segment = _REF_DEFINITION.sub(fix, segment)
        segment = _INLINE_TARGET.sub(fix, segment)
        return _HTML_TARGET.sub(fix, segment)

    return map_outside_code(text, prose), escaped


def map_outside_code(text: str, prose: Callable[[str, bool], str]) -> str:
    """Apply `prose` to every stretch of markdown outside fenced blocks and code spans.

    Args:
        text: The markdown.
        prose: Called with each stretch and whether it starts its line, returning the
            stretch to write.

    Returns:
        The markdown, code left exactly as written.
    """
    out: list[str] = []
    fence = ""
    for line in text.splitlines(keepends=True):
        opener = _FENCE.match(line)
        if fence:
            closes = (
                opener is not None
                and opener.group(1)[0] == fence[0]
                and len(opener.group(1)) >= len(fence)
                and not line[opener.end() :].strip()
            )
            fence = "" if closes else fence
            out.append(line)
            continue
        if opener:
            fence = opener.group(1)
            out.append(line)
            continue
        pieces: list[str] = []
        last = 0
        for span in _CODE_SPAN.finditer(line):
            pieces.append(prose(line[last : span.start()], last == 0))
            pieces.append(span.group(0))
            last = span.end()
        pieces.append(prose(line[last:], last == 0))
        out.append("".join(pieces))
    return "".join(out)


def mdx_safe(text: str) -> str:
    """Replace the characters MDX reads as code with character references, outside code.

    MDX and CommonMark both decode a character reference to the literal character, and
    a YAML front-matter string carries one as plain text, where a backslash escape is
    invalid.

    Args:
        text: Markdown prose, such as an OpenAPI description.

    Returns:
        The prose with each unescaped ``{`` and ``}``, and each ``<`` that would open a
        JSX tag, replaced.
    """
    return map_outside_code(
        text,
        lambda segment, _: _MDX_SPECIAL.sub(lambda m: _MDX_REFERENCE[m[1][0]], segment),
    )


def mdx_safe_spec(node: object) -> object:
    """An OpenAPI document with every `description` made safe to place in MDX.

    gen-api-docs writes descriptions into MDX pages as written, where ``{name}`` is
    evaluated as JavaScript and fails the build.

    Args:
        node: The parsed spec, or any part of it.

    Returns:
        A copy with each string `description` passed through `mdx_safe`.
    """
    if isinstance(node, dict):
        return {
            key: mdx_safe(value)
            if key == "description" and isinstance(value, str)
            else mdx_safe_spec(value)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [mdx_safe_spec(value) for value in node]
    return node


def find_strays(docs: Path, member: str) -> list[Finding]:
    """Every file and directory under one member's docs/ that sits outside the standard.

    Args:
        docs: The member's docs/ directory.
        member: The member's name.

    Returns:
        The findings, in path order.
    """
    findings: list[Finding] = []
    directories = [docs, *sorted(path for path in docs.rglob("*") if path.is_dir())]
    for directory in directories:
        relative = directory.relative_to(docs)
        repo_dir = "docs" if not relative.parts else f"docs/{relative.as_posix()}"
        if WORKING_DIRS.intersection(relative.parts):
            if relative.name in WORKING_DIRS:
                findings.append(Finding(member, f"{repo_dir}/", Rule.WORKING))
            continue
        if (
            any(part.startswith(".") for part in relative.parts)
            or directory.is_symlink()
        ):
            continue
        names = {path.name for path in directory.iterdir() if path.is_file()}
        prose = {name for name in names if name.lower().endswith(MARKDOWN)}
        if "index.md" in names and LANDING not in names:
            findings.append(Finding(member, f"{repo_dir}/index.md", Rule.INDEX_LANDING))
        elif prose and LANDING not in names:
            findings.append(Finding(member, f"{repo_dir}/", Rule.LANDING))
        for path in sorted(directory.iterdir()):
            findings += _file_strays(path, f"{repo_dir}/{path.name}", member)
    return findings


def _file_strays(path: Path, repo_path: str, member: str) -> list[Finding]:
    """The standard's naming rules, applied to one entry of a docs/ directory."""
    if path.is_symlink():
        return [Finding(member, repo_path, Rule.SYMLINK)]
    if not path.is_file() or path.name.startswith("."):
        return []
    lowered = path.name.lower()
    if lowered.endswith(NOT_RENDERED):
        return [Finding(member, repo_path, Rule.NOT_MARKDOWN)]
    if not lowered.endswith(MARKDOWN) or path.name == LANDING:
        return []
    if lowered in BANNED_NAMES:
        return [Finding(member, repo_path, Rule.BANNED)]
    found = []
    if path.stem != path.stem.lower():
        found.append(Finding(member, repo_path, Rule.CASE))
    if "_" in path.stem:
        found.append(Finding(member, repo_path, Rule.UNDERSCORE))
    return found


def copy_docs(
    docs: Path,
    dest: Path,
    *,
    member: Member,
    ref: str,
    internal: frozenset[str] = frozenset(),
    mount: str = "",
) -> list[Finding]:
    """Copy one member's docs/ into the build, rewriting links in its markdown.

    Working-artefact directories, internal pages, dotfiles and symbolic links are not
    copied: a link could name any file on the build host.

    Args:
        docs: The member's docs/ directory.
        dest: Where the member's pages go in the build.
        member: The member.
        ref: The tag or commit the docs were fetched at, for the GitHub links.
        internal: The member's internal paths.
        mount: Where `dest` sits in the build, as `relink` takes it.

    Returns:
        A LINK finding for each link that escaped the repository.
    """
    findings: list[Finding] = []
    # A subdirectory with no landing page is a 404 on the site so a link to it goes to GitHub.
    unlanded = frozenset(
        f"docs/{path.relative_to(docs).as_posix()}"
        for path in docs.rglob("*/")
        if not any(child.name.lower() in _LANDINGS for child in path.iterdir())
    )
    titles = {
        f"docs/{path.relative_to(docs).as_posix()}": title_anchor(path)
        for path in docs.rglob("*.md")
        if not path.is_symlink()
    }
    # rglob does not descend into a linked directory, so the entry itself is the only check.
    for path in sorted(docs.rglob("*")):
        relative = path.relative_to(docs)
        hidden = any(part.startswith(".") for part in relative.parts)
        if (
            path.is_symlink()
            or hidden
            or WORKING_DIRS.intersection(relative.parts[:-1])
        ):
            continue
        repo_path = f"docs/{relative.as_posix()}"
        if not path.is_file() or is_internal(repo_path, internal):
            continue
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if not path.name.lower().endswith(MARKDOWN):
            shutil.copyfile(path, target)
            continue
        text = drop_leading_comments(path.read_text(encoding="utf-8", errors="replace"))
        text = map_outside_code(
            text, lambda prose, _: _NAMED_ANCHOR.sub(r"\1id", prose)
        )
        rewritten, escaped = rewrite_links(
            text,
            doc_path=repo_path,
            repo=member.repo,
            ref=ref,
            internal=internal,
            unlanded=unlanded,
            titles=titles,
            mount=mount,
        )
        target.write_text(rewritten, encoding="utf-8", newline="\n")
        findings += [
            Finding(member.name, repo_path, Rule.LINK, link) for link in escaped
        ]
    return findings


def drop_leading_comments(text: str) -> str:
    """Remove the HTML comments that open a page, after any front matter.

    Docusaurus titles a page from its H1 only when the H1 comes first, and a comment
    renders nothing, so a file-header comment would otherwise leave the page titled by
    its filename. Each comment leaves its newlines behind, so a line in the build is
    the same line in the member's file, which is where the docs gate points.

    Args:
        text: The page's markdown.

    Returns:
        The markdown with its leading comments blanked and everything else untouched.
    """
    front = _FRONT_MATTER.match(text)
    head = front.group(0) if front else ""
    body = text[len(head) :]
    blank = ""
    while comment := _LEADING_COMMENT.match(body):
        blank += "\n" * comment.group(0).count("\n")
        body = body[comment.end() :]
    return head + blank + body


def write_json(path: Path, data: object) -> None:
    """Write `data` as indented JSON with a trailing newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def category(
    member: Member, *, ref: str, opening: str | None = None
) -> dict[str, object]:
    """The `_category_.json` for one member's sidebar entry.

    Args:
        member: The member.
        ref: The ref its docs came from.
        opening: The doc id the section opens on when its docs/ has no README.md,
            such as ``dfe-loader/architecture``. A README.md is the section's page
            without one, and with neither the section has no page of its own.

    Returns:
        The category.
    """
    data: dict[str, object] = {
        "label": member.name,
        "position": member.position,
        "collapsed": True,
        "customProps": {"lane": member.lane, "ref": ref},
    }
    if member.group:
        data["customProps"]["group"] = member.group
    if opening:
        data["link"] = {"type": "doc", "id": opening}
    return data


def mount_order(members: Iterable[Member], mounts: Mapping[str, str]) -> list[Member]:
    """The members in sidebar order, each mounted member after every top-level one.

    Args:
        members: The suite members, in sidebar order.
        mounts: member -> the member it mounts under.

    Returns:
        The members, top-level first, so a parent is assembled before its children.
    """
    members = list(members)
    return [m for m in members if m.name not in mounts] + [
        m for m in members if m.name in mounts
    ]


def assemble(
    build: Build,
    members: Iterable[Member],
    fetcher: Fetcher,
    out: Path,
    policy: Policy | None = None,
    journeys: Journeys | None = None,
    newest: str | None = None,
) -> BuildResult:
    """Assemble one build's content tree under `out`.

    Args:
        build: The build.
        members: The suite members, in sidebar order.
        fetcher: Where the checkouts come from.
        out: The content root. The build lands in ``out/<build name>``.
        policy: The internal pages and mounts publish.yaml sets. None publishes
            every page and mounts every member at the top level.
        journeys: The sidebar journeys.yaml sets. None leaves the sidebar one
            section per member.

    Returns:
        What was assembled.

    Raises:
        SystemExit: A member's docs/ collides with the generated API directory, with a
            member mounted inside it, or with the root pages, or a member publishes
            with no place in journeys.yaml.
    """
    policy = policy or Policy()
    members = mount_order(members, policy.mounts)
    result = BuildResult(build)
    root = out / build.name
    root.mkdir(parents=True)
    included: set[str] = set()
    tables: dict[str, str] = {}
    for member in members:
        ref = build.refs.get(member.name)
        if ref is None:
            result.findings.append(Finding(member.name, "", Rule.NO_PIN))
            continue
        released_ref = ref
        ref = build.docs_refs.get(member.name, ref)
        try:
            checkout = fetcher.fetch(member.repo, ref)
        except RefusedError:
            result.findings.append(
                Finding(member.name, "", Rule.REFUSED, f"{member.repo}@{ref}")
            )
            continue
        result.fetched[member.name] = checkout.commit
        if member.name == STACK_REPO_MEMBER:
            tables = generated_tables(checkout.path)
        docs = checkout.path / "docs"
        if docs.is_symlink():
            result.findings.append(Finding(member.name, "docs", Rule.SYMLINK))
            continue
        if not docs.is_dir():
            result.findings.append(Finding(member.name, "docs/", Rule.NO_DOCS, ref))
            continue
        link_ref = checkout.commit if ref == HEAD else ref
        parent = policy.mounts.get(member.name)
        dest = root / parent / member.name if parent in included else root / member.name
        if dest.exists():
            raise SystemExit(f"error: {dest.relative_to(out)} is already in the build")
        if member.classification not in UPSTREAM_LED:
            result.findings += find_strays(docs, member.name)
        internal = policy.internal_to(member.name)
        mount = (
            dest.relative_to(root).as_posix()
            if member.name == STACK_REPO_MEMBER
            else ""
        )
        result.findings += copy_docs(
            docs, dest, member=member, ref=link_ref, internal=internal, mount=mount
        )
        if not dest.is_dir():
            result.findings.append(Finding(member.name, "docs/", Rule.ALL_INTERNAL))
            continue
        if journeys:
            result.placements |= journeys.keys_for(
                member.name, dest.relative_to(root).as_posix()
            )
        opening = None
        if not (dest / LANDING).is_file():
            found = next(
                (name for name in ARCHITECTURE if (dest / name).is_file()), None
            )
            opening = (
                (dest / found).relative_to(root).with_suffix("").as_posix()
                if found
                else None
            )
            if not any(path.name.lower() in _LANDINGS for path in dest.iterdir()):
                write_section_index(dest, member.name)
        write_json(
            dest / CATEGORY_FILE, category(member, ref=link_ref, opening=opening)
        )
        included.add(member.name)
        result.members.append(
            {
                "name": member.name,
                "repo": member.repo,
                "ref": link_ref,
                "commit": checkout.commit,
                "path": dest.relative_to(root).as_posix(),
            }
        )
        if member.name == SPEC_MEMBER:
            spec_checkout = checkout
            if ref != released_ref:
                spec_checkout = fetcher.fetch(member.repo, released_ref)
            result.openapi = _place_spec(
                spec_checkout, build, dest, out, result.findings
            )
            result.cli = _place_cli(released_ref, root, dest, result.findings)
    quickstart = docker_quickstart(build, newest)
    if quickstart is not None:
        write_json(out / QUICKSTART_DIR / f"{build.name}.json", quickstart)
    libraries = {m.name: m.repo for m in members if m.name in policy.latest}
    copy_root(root, {member.name for member in members}, quickstart, libraries)
    if tables:
        for page in root.rglob("*"):
            if page.is_file() and page.name.lower().endswith(MARKDOWN):
                text = page.read_text(encoding="utf-8")
                filled = fill_generated(text, tables)
                if filled != text:
                    page.write_text(filled, encoding="utf-8", newline="\n")
    if journeys:
        result.placements |= journeys.keys_for(ROOT_PAGES, "")
    return result


def page_title(text: str, fallback: str) -> str:
    """A page's title as Docusaurus shows it: front-matter title, else the first H1.

    Args:
        text: The page's markdown.
        fallback: The title when the page sets neither, such as its file stem.

    Returns:
        The title.
    """
    front = _FRONT_MATTER.match(text)
    if front and (field := _TITLE_FIELD.search(front.group(0))):
        return field.group(1).strip("'\"")
    fence = ""
    for line in text[front.end() if front else 0 :].splitlines():
        opener = _FENCE.match(line)
        if opener and (not fence or opener.group(1)[0] == fence[0]):
            fence = "" if fence else opener.group(1)
        elif not fence and (heading := _H1.match(line)):
            return heading.group(1)
    return fallback


def title_anchor(page: Path) -> str:
    """The anchor GitHub gives a page's title, empty for a page with none."""
    title = page_title(page.read_text(encoding="utf-8", errors="replace"), "")
    return re.sub(r"[^\w\- ]", "", title.lower()).strip().replace(" ", "-")


def write_section_index(dest: Path, name: str) -> None:
    """Give a section with no README.md a page at its root that lists its pages.

    Without one, the section's own URL is a 404.

    Args:
        dest: The section's directory in the build.
        name: The section's sidebar label, which titles the page.
    """
    pages = sorted(
        (
            path
            for path in dest.rglob("*")
            if path.is_file()
            and path.name.lower().endswith(MARKDOWN)
            and path != dest / SECTION_INDEX
        ),
        # A directory's pages follow its landing, before any directory below it.
        key=lambda path: (
            path.relative_to(dest).parent.parts,
            path.name.lower() not in _LANDINGS,
            path.name.lower(),
        ),
    )
    lines = [
        SECTION_INDEX_MARK,
        f"# {name}",
        "",
        f"Every page in the {name} section.",
        "",
    ]
    for path in pages:
        relative = path.relative_to(dest)
        depth = len(relative.parts) - 1
        if path.name.lower() in _LANDINGS:
            depth = max(depth - 1, 0)
        text = path.read_text(encoding="utf-8", errors="replace")
        title = page_title(text, path.stem).replace("[", "\\[").replace("]", "\\]")
        lines.append(f"{'  ' * depth}- [{title}]({relative.as_posix()})")
    (dest / SECTION_INDEX).write_text(
        "\n".join(lines) + "\n", encoding="utf-8", newline="\n"
    )


def _place_spec(
    checkout: Checkout, build: Build, dest: Path, out: Path, findings: list[Finding]
) -> dict[str, str] | None:
    """Copy the engine's spec beside the builds and mark the directory its pages go in."""
    spec = next(
        (
            checkout.path / path
            for path in SPEC_FILES
            if (checkout.path / path).is_file()
        ),
        None,
    )
    if spec is None:
        findings.append(Finding(SPEC_MEMBER, " or ".join(SPEC_FILES), Rule.NO_SPEC))
        return None
    api = dest / API_DIR
    if api.exists():
        raise SystemExit(
            f"error: {SPEC_MEMBER}'s docs/ carries {API_DIR}/, the API pages' home"
        )
    placed = out / "_specs" / build.name / f"{SPEC_MEMBER}.json"
    document = json.loads(spec.read_text(encoding="utf-8"))
    write_json(placed, mdx_safe_spec(document))
    # The spec as published, for download: the MDX-safe copy above escapes its descriptions.
    raw = placed.with_suffix(".raw.json")
    shutil.copyfile(spec, raw)
    slice_path = (api / "sidebar.ts").relative_to(out / build.name).as_posix()
    # The sidebar generator swaps this category's items for the slice gen-api-docs writes.
    write_json(
        api / CATEGORY_FILE,
        {
            "label": API_LABEL,
            "position": 10_000,
            "customProps": {"openapiSlice": slice_path},
        },
    )
    return {
        "spec": placed.relative_to(out).as_posix(),
        "output": api.relative_to(out).as_posix(),
        "slice": slice_path,
        "raw": raw.relative_to(out).as_posix(),
    }


def _place_cli(
    ref: str, root: Path, dest: Path, findings: list[Finding]
) -> dict[str, str] | None:
    """Render the dfe CLI reference from the engine image into the engine's docs.

    Args:
        ref: The engine's pinned ref, which names its image tag.
        root: The build's root.
        dest: The engine's docs in the build.
        findings: Where a host with no docker, or an engine that renders no page, is recorded.

    Returns:
        The page's path in the build and the image it came from, or None without a page.

    Raises:
        SystemExit: The engine's docs/ carries the generated page's path.
        FetchError: docker could not run the image.
    """
    page = dest / cli_reference.PAGE
    if page.exists():
        raise SystemExit(
            f"error: {SPEC_MEMBER}'s docs/ carries {cli_reference.PAGE.as_posix()},"
            " the generated CLI page"
        )
    if shutil.which("docker") is None:
        findings.append(
            Finding(SPEC_MEMBER, cli_reference.PAGE.as_posix(), Rule.NO_DOCKER)
        )
        return None
    tag = cli_reference.image_tag(ref)
    try:
        rendered = cli_reference.render(tag, _run)
    except cli_reference.ImageError as exc:
        raise FetchError(str(exc)) from exc
    except cli_reference.RenderError as exc:
        findings.append(
            Finding(SPEC_MEMBER, cli_reference.PAGE.as_posix(), Rule.NO_CLI, str(exc))
        )
        return None
    page.parent.mkdir(parents=True, exist_ok=True)
    text = mdx_safe(cli_reference.page_text(rendered, tag))
    page.write_text(text, encoding="utf-8", newline="\n")
    return {
        "page": page.relative_to(root).as_posix(),
        "image": f"{cli_reference.IMAGE}:{tag}",
    }


def root_pages() -> dict[str, Path]:
    """Every file content-root/ publishes, less the editor-only ones.

    Returns:
        Its path relative to content-root/, as posix -> the file.
    """
    return {
        path.relative_to(CONTENT_ROOT).as_posix(): path
        for path in sorted(CONTENT_ROOT.rglob("*"))
        if path.is_file() and path.name not in EDITOR_ONLY
    }


DOCKER_MEMBER = "dfe-docker"
DOCKER_RELEASES = "https://github.com/hyperi-io/dfe-docker/releases"
# The same releases through the API, read with GH_TOKEN when it is set.
DOCKER_API = "https://api.github.com/repos/hyperi-io/dfe-docker/releases"
# Each dfe-docker release from v1.0.3 attaches the Docker-only install commands here.
DOCKER_QUICKSTART = "quickstart.json"
# Where a build's copy of that file is kept beside the builds, for preview.py and /quickstart.json.
QUICKSTART_DIR = "_quickstart"
# Schema 2 adds `packs`, the demo packs beside the default demo.
QUICKSTART_SCHEMAS = (1, 2)
# A pack's use_case is a path on this site.
WEBSITE = "https://hyperi.io"
_QUICKSTART_REGION = re.compile(
    r"<!-- docker-quickstart: (up|demo) -->\n.*?<!-- /docker-quickstart -->\n",
    re.DOTALL,
)


def _read(request: str | urllib.request.Request) -> bytes:
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def _release_asset(tag: str | None, token: str) -> bytes:
    """Read quickstart.json through the releases API, which a private dfe-docker needs.

    Args:
        tag: The release tag, or None for the latest release.
        token: A token that can read dfe-docker's contents.

    Returns:
        The asset's bytes.

    Raises:
        FetchError: The release has no quickstart.json.
    """

    def get(url: str, accept: str) -> bytes:
        request = urllib.request.Request(url, headers={"Accept": accept})
        # Unredirected: the asset redirects to storage that rejects a second credential.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        return _read(request)

    release = f"{DOCKER_API}/tags/{tag}" if tag else f"{DOCKER_API}/latest"
    assets = json.loads(get(release, "application/vnd.github+json")).get("assets", [])
    asset = next((a for a in assets if a.get("name") == DOCKER_QUICKSTART), None)
    if asset is None:
        raise FetchError(f"{release}: no {DOCKER_QUICKSTART} asset")
    return get(asset["url"], "application/octet-stream")


def _newest_quickstart_tag(token: str) -> str:
    """The newest published dfe-docker release that carries quickstart.json.

    Args:
        token: A token that can read dfe-docker's contents, or empty.

    Returns:
        The release's tag.

    Raises:
        FetchError: No recent release carries the file.
    """
    request = urllib.request.Request(
        f"{DOCKER_API}?per_page=20", headers={"Accept": "application/vnd.github+json"}
    )
    if token:
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    for release in json.loads(_read(request)):
        if release.get("draft") or release.get("prerelease"):
            continue
        names = {asset.get("name") for asset in release.get("assets", [])}
        if DOCKER_QUICKSTART in names:
            return release["tag_name"]
    raise FetchError(f"{DOCKER_API}: no recent release carries {DOCKER_QUICKSTART}")


def docker_quickstart(build: Build, newest: str | None) -> dict | None:
    """The quickstart.json of the dfe-docker release a build pins, with the form its pages show.

    The newest release and /next/ show the latest form, any other build the form
    pinned to its own release. /next/ falls back to the newest release that
    carries the file when the latest has none, with a CI warning. A publish.yaml
    docs_refs pin for dfe-docker wins over the stack's. A build whose stack pins
    dfe-docker by commit gets
    None and keeps the commands its pages carry, and so does a release whose file
    is not the one-line compose install: its init and docker-run lines need more
    than Docker on the reader's machine.

    Args:
        build: The build.
        newest: The newest released stack.

    Returns:
        The file's object with a "form" key added, or None.

    Raises:
        FetchError: The release has no quickstart.json of schema 1 or 2, a compose
            one without its up and demo notes, or a pack without its name, title,
            use case and command.
    """
    if build.name == NEXT:
        tag = None
        url, form = f"{DOCKER_RELEASES}/latest/download/{DOCKER_QUICKSTART}", "latest"
    else:
        ref = build.docs_refs.get(DOCKER_MEMBER) or build.refs.get(DOCKER_MEMBER, "")
        if not cli_reference.RELEASE_TAG.fullmatch(ref):
            return None
        tag = ref
        url = f"{DOCKER_RELEASES}/download/{ref}/{DOCKER_QUICKSTART}"
        form = "latest" if build.name == newest else "pinned"
    token = os.environ.get("GH_TOKEN", "")
    try:
        data = json.loads(_release_asset(tag, token) if token else _read(url))
    except (OSError, ValueError, FetchError) as exc:
        if build.name != NEXT:
            raise FetchError(f"{url}: {exc}") from exc
        # A release whose publish failed is marked latest with no assets, and /next/ is a preview.
        tag = _newest_quickstart_tag(token)
        url = f"{DOCKER_RELEASES}/download/{tag}/{DOCKER_QUICKSTART}"
        print(
            f"::warning::dfe-docker's latest release has no usable {DOCKER_QUICKSTART}"
            f" ({exc}), so /next/ shows {tag}'s"
        )
        try:
            data = json.loads(_release_asset(tag, token) if token else _read(url))
        except (OSError, ValueError) as retry_exc:
            raise FetchError(f"{url}: {retry_exc}") from retry_exc
    commands = [(data.get(kind) or {}).get(form) for kind in ("up", "demo")]
    if data.get("schema") not in QUICKSTART_SCHEMAS or not all(
        isinstance(lines, list) for lines in commands
    ):
        raise FetchError(
            f"{url}: not a schema 1 or 2 quickstart.json with up and demo commands"
        )
    if data.get("kind") != "compose":
        return None
    notes = data.get("notes") or {}
    if not all(isinstance(notes.get(kind), str) for kind in ("up", "demo")):
        raise FetchError(f"{url}: a compose quickstart.json without up and demo notes")
    packs = data.get("packs", [])
    if not isinstance(packs, list) or not all(_is_pack(pack, form) for pack in packs):
        raise FetchError(
            f"{url}: a pack without its name, title, use_case and {form} command"
        )
    return {**data, "packs": packs, "form": form}


def _is_pack(pack: object, form: str) -> bool:
    """Whether a quickstart.json pack carries what the demo page lists."""
    return (
        isinstance(pack, dict)
        and all(isinstance(pack.get(key), str) for key in ("name", "title", "use_case"))
        and pack["use_case"].startswith("/")
        and isinstance(pack.get(form), list)
        and bool(pack[form])
    )


def _removal(quickstart: dict, kind: str, form: str) -> str:
    """The removal step under a one-line install, for a release whose second command prints the login.

    Args:
        quickstart: docker_quickstart's result.
        kind: "up" or "demo".
        form: "latest" or "pinned".

    Returns:
        Markdown ending in a newline, or "" for a release with no `login` key.
    """
    up = quickstart[kind][form][0]
    if "login" not in quickstart or not up.endswith(" up -d"):
        return ""
    down = f"{up.removesuffix(' up -d')} down -v"
    after = {
        "up": "deletes the stack's data as well, the secrets it minted included.",
        "demo": (
            "removes the demo and its data. A demo pack takes its own tag in place of "
            "`demo`, and plain `down` stops it and keeps the data."
        ),
    }
    return f"\n`{down}` {after[kind]}\n"


def fill_quickstart(text: str, quickstart: dict | None) -> str:
    """Rewrite each docker-quickstart region of a page from a release's quickstart.json.

    Args:
        text: The page's markdown.
        quickstart: docker_quickstart's result. None leaves the page as written.

    Returns:
        The page.
    """
    if quickstart is None:
        return text
    form = quickstart["form"]
    packs = "".join(
        f"- [{pack['title']}]({WEBSITE}{pack['use_case']}): `{' && '.join(pack[form])}`\n"
        for pack in quickstart.get("packs", [])
    )
    others = {"up": "", "demo": f"\nOther demo use cases:\n\n{packs}" if packs else ""}

    def region(match: re.Match[str]) -> str:
        kind = match.group(1)
        commands = "\n".join(quickstart[kind][form])
        return (
            f"<!-- docker-quickstart: {kind} -->\n"
            f"<!-- landing -->\n```bash\n{commands}\n```\n\n"
            f"{quickstart['notes'][kind]}\n"
            f"{_removal(quickstart, kind, form)}"
            f"{others[kind]}"
            "<!-- /docker-quickstart -->\n"
        )

    return _QUICKSTART_REGION.sub(region, text)


def generated_tables(checkout: Path) -> dict[str, str]:
    """The generated tables a dfe-infra checkout carries, by region name.

    Args:
        checkout: The dfe-infra checkout.

    Returns:
        Region name -> table, for each file the checkout has. A ref older than a
        table has none for it, and its regions keep the text the page carries.
    """
    tables = {}
    for name, path in GENERATED_REGIONS.items():
        source = checkout / path
        if source.is_file() and not source.is_symlink():
            tables[name] = source.read_text(encoding="utf-8")
    return tables


def fill_generated(text: str, tables: Mapping[str, str]) -> str:
    """Rewrite each `<!-- name -->` ... `<!-- /name -->` region of a page from its table.

    Args:
        text: The page's markdown.
        tables: Region name -> the table that fills it.

    Returns:
        The page.
    """
    for name, table in tables.items():
        region = re.compile(
            rf"<!-- {re.escape(name)} -->\n.*?<!-- /{re.escape(name)} -->\n", re.DOTALL
        )
        body = table if table.endswith("\n") else table + "\n"
        filled = f"<!-- {name} -->\n{body}<!-- /{name} -->\n"
        # A callable keeps a backslash in the table literal, where a template would expand it.
        text = region.sub(lambda _, filled=filled: filled, text)
    return text


def copy_root(
    root: Path,
    member_names: set[str],
    quickstart: dict | None = None,
    libraries: Mapping[str, str] | None = None,
) -> None:
    """Copy the suite's own pages to the top of a build, refusing to overwrite a member.

    Args:
        root: The build's directory.
        member_names: Every member's name, none of which a root entry may take.
        quickstart: The build's dfe-docker quickstart.json, which fills the pages' install regions.
        libraries: As `match_case` takes them.

    Raises:
        SystemExit: content-root/ is missing, or one of its entries takes a member's name.
    """
    if not CONTENT_ROOT.is_dir():
        raise SystemExit(f"error: {CONTENT_ROOT} is missing")
    pages = root_pages()
    clash = sorted({relative.split("/")[0] for relative in pages} & member_names)
    if clash:
        raise SystemExit(
            f"error: content-root/ entries collide with members: {', '.join(clash)}"
        )
    for relative, path in pages.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if relative.lower().endswith(MARKDOWN):
            text = match_case(
                path.read_text(encoding="utf-8"),
                page=relative,
                root=root,
                libraries=libraries,
            )
            target.write_text(
                fill_quickstart(text, quickstart), encoding="utf-8", newline="\n"
            )
        else:
            shutil.copyfile(path, target)


def match_case(
    text: str, *, page: str, root: Path, libraries: Mapping[str, str] | None = None
) -> str:
    """Point each relative link in a root page at the spelling this build carries.

    The root pages serve every build, and a member renames a page between pins
    (``OPERATIONS.md`` at one, ``operations.md`` at the next). A link that names a
    file the build lacks is matched case-insensitively, one segment at a time, and
    left as written where no single file matches, which fails the build.

    Args:
        text: The page's markdown.
        page: The page's path in the build, as posix.
        root: The build's directory, with every member already copied in.
        libraries: member -> owner/name for each member no stack pins. A page one of them
            has moved is linked on GitHub instead, because its release changes nothing here.

    Returns:
        The markdown with each such link respelled.
    """
    page_dir = posixpath.dirname(page)

    def fix(match: re.Match[str]) -> str:
        target = match.group(2)
        bracketed = target.startswith("<") and target.endswith(">")
        raw = target[1:-1] if bracketed else target
        if not raw or raw.startswith(("#", "/")) or _SCHEME.match(raw):
            return match.group(0)
        path, hash_mark, fragment = raw.partition("#")
        path, query_mark, query = path.partition("?")
        if not path:
            return match.group(0)
        resolved = posixpath.normpath(posixpath.join(page_dir, path))
        found = _respell(resolved, root)
        member, _, inside = resolved.partition("/")
        if found:
            new = posixpath.relpath(found, page_dir or ".") + (
                "/" if path.endswith("/") else ""
            )
        elif member in (libraries or {}) and not (root / resolved).exists():
            new = f"{GITHUB}/{libraries[member]}/blob/{HEAD}/docs/{inside}"
        else:
            return match.group(0)
        new += f"{query_mark}{query}{hash_mark}{fragment}"
        closing = match.group(3) if match.re is _HTML_TARGET else ""
        return match.group(1) + (f"<{new}>" if bracketed else new) + closing

    def prose(segment: str, at_line_start: bool) -> str:
        if at_line_start:
            segment = _REF_DEFINITION.sub(fix, segment)
        segment = _INLINE_TARGET.sub(fix, segment)
        return _HTML_TARGET.sub(fix, segment)

    return map_outside_code(text, prose)


def _respell(resolved: str, root: Path) -> str | None:
    """Return `resolved` as the build spells it, or None if it is already so or matches nothing.

    Names are compared from directory listings, so a case-insensitive filesystem
    gives the same answer. README.md and index.md both land a directory, so a
    final segment naming either matches the other.
    """
    if resolved == "." or resolved.startswith("../"):
        return None
    current = root
    parts: list[str] = []
    segments = resolved.split("/")
    for depth, part in enumerate(segments):
        names = [p.name for p in current.iterdir()] if current.is_dir() else []
        if part not in names:
            wanted = {part.lower()}
            if depth == len(segments) - 1 and part.lower() in _LANDINGS:
                wanted = _LANDINGS
            names = [name for name in names if name.lower() in wanted]
            if len(names) != 1:
                return None
            part = names[0]
        parts.append(part)
        current = current / part
    respelled = "/".join(parts)
    return None if respelled == resolved else respelled


def stray_report(result: BuildResult) -> str:
    """Render one build's findings as a markdown warning list.

    Args:
        result: The assembled build.

    Returns:
        The report: a per-member summary table, then every finding.
    """
    by_member: dict[str, list[Finding]] = {}
    for finding in result.findings:
        by_member.setdefault(finding.member, []).append(finding)
    lines = [
        f"# Stray report: {result.build.name}",
        "",
        "Each member's docs/ checked against the documentation standard. Warnings only.",
        "",
        "| member | findings | most common |",
        "|---|---|---|",
    ]
    for member, findings in by_member.items():
        top_rule, top_count = Counter(finding.rule for finding in findings).most_common(
            1
        )[0]
        lines.append(f"| {member} | {len(findings)} | {top_rule} ({top_count}) |")
    for member, findings in by_member.items():
        lines += ["", f"## {member}", ""]
        for finding in findings:
            where = f"`{finding.path}`: " if finding.path else ""
            detail = f" (`{finding.detail}`)" if finding.detail else ""
            lines.append(f"- {where}{finding.rule}{detail}")
    return "\n".join(lines) + "\n"


def site_manifest(
    results: Iterable[BuildResult],
    dropped: Iterable[str] = (),
    journeys: Journeys | None = None,
    own_search: Iterable[str] = (),
) -> dict[str, object]:
    """The site.json docusaurus.config.js and build_site.py read.

    Args:
        results: The assembled builds, listed ones newest first.
        dropped: The released stacks publish.yaml drops, which build_site.py
            redirects to the newest release.
        journeys: The sidebar journeys. None keeps one section per member.
        own_search: The members whose pages go in a search index of their own.

    Returns:
        The site's URL, the newest listed build's name (None without one), every
        build with its page placements, the dropped stacks, the journeys, and the
        members with their own search index.
    """
    builds = [
        {
            "name": result.build.name,
            "base_url": result.build.base_url,
            "listed": result.build.listed,
            "members": result.members,
            "fetched": result.fetched,
            "openapi": result.openapi,
            "cli": result.cli,
            "placements": result.placements,
        }
        for result in results
    ]
    newest = next((build["name"] for build in builds if build["listed"]), None)
    return {
        "url": SITE_URL,
        "newest": newest,
        "builds": builds,
        "dropped": sorted(dropped),
        "journeys": journeys.manifest() if journeys else [],
        "own_search": sorted(own_search),
    }


def prepare_out(out: Path) -> None:
    """Empty the content root, refusing a non-empty directory this script did not write.

    Args:
        out: The content root.

    Raises:
        SystemExit: `out` holds files but no site.json.
    """
    if out.exists():
        if any(out.iterdir()) and not (out / SITE_FILE).is_file():
            raise SystemExit(f"error: refusing to clear {out}: it holds no {SITE_FILE}")
        shutil.rmtree(out)
    out.mkdir(parents=True)


def pin_next(builds: list[Build], site_file: Path) -> list[Build]:
    """Point the /next/ build at the member commits another assembly recorded.

    A docs pull request's gate compares its tree with main's. Both fetch every member's
    default branch, so a member merging between the two clones reads as new findings.

    Args:
        builds: The planned builds.
        site_file: A site.json whose /next/ build recorded each member's commit.

    Returns:
        The builds, /next/ fetching every member at its recorded commit.

    Raises:
        SystemExit: The file holds no /next/ build, or no commit for a member /next/ fetches.
    """
    site = json.loads(site_file.read_text(encoding="utf-8"))
    recorded = next((b for b in site.get("builds", []) if b.get("name") == NEXT), None)
    if recorded is None:
        raise SystemExit(f"error: {site_file} records no {NEXT} build")
    fetched = recorded.get("fetched", {})
    next_build = next((b for b in builds if b.name == NEXT), None)
    if next_build is None:
        return builds
    unpinned = sorted(
        n for n in next_build.refs if not _COMMIT.fullmatch(str(fetched.get(n, "")))
    )
    if unpinned:
        raise SystemExit(
            f"error: {site_file} recorded no commit for {', '.join(unpinned)}, "
            "so /next/ cannot be built at the same commits"
        )
    pinned = replace(next_build, refs={name: fetched[name] for name in next_build.refs})
    return [pinned if build is next_build else build for build in builds]


def plan_builds(
    tree: Mapping[str, object],
    members: list[Member],
    stacks: list[str],
    with_next: bool,
    dropped: frozenset[str] = frozenset(),
    docs_refs: Mapping[str, Mapping[str, str]] | None = None,
) -> list[Build]:
    """The builds to assemble: the chosen released stacks newest first, then /next/.

    Args:
        tree: The parsed versions.yaml.
        members: The suite members.
        stacks: Released stacks to build. Empty means every one.
        with_next: Whether to add the unlisted preview from each default branch.
        dropped: Released stacks the site does not build.
        docs_refs: stack -> member -> the ref its docs/ is read at, from publish.yaml.

    Returns:
        The builds.

    Raises:
        SystemExit: A named stack is not a released one or is dropped, a docs pin
            names a stack the site does not build, or there is nothing to build.
    """
    docs_refs = docs_refs or {}
    refused = sorted(set(stacks) & dropped)
    if refused:
        raise SystemExit(f"error: {PUBLISH_FILE.name} drops {', '.join(refused)}")
    released = [name for name in released_stacks(tree) if name not in dropped]
    stray_pins = sorted(set(docs_refs) - set(released))
    if stray_pins:
        names = ", ".join(stray_pins)
        raise SystemExit(
            f"error: {PUBLISH_FILE.name} docs_refs names no built stack: {names}"
        )
    unknown = sorted(set(stacks) - set(released))
    if unknown:
        have = ", ".join(released) or "none"
        raise SystemExit(
            f"error: not a released stack: {', '.join(unknown)} (released: {have})"
        )
    chosen = [name for name in released if not stacks or name in stacks]
    blocks = tree["stacks"]
    builds = [
        Build(
            name,
            f"/v/{name}/",
            True,
            stack_refs(name, blocks[name], members),
            dict(docs_refs.get(name, {})),
        )
        for name in chosen
    ]
    if with_next:
        heads = {member.name: HEAD for member in members}
        builds.append(Build(NEXT, f"/{NEXT}/", False, heads))
    if not builds:
        raise SystemExit(
            "error: versions.yaml holds no released stack, and --next was not given"
        )
    return builds


def summarise(result: BuildResult, emit: Callable[[str], None] = print) -> None:
    """Print one build's member count, who was left out, and its strays per member.

    Args:
        result: The assembled build.
        emit: Where each line goes.
    """
    left_out = [finding for finding in result.findings if finding.rule in LEFT_OUT]
    emit(
        f"{result.build.name}: {len(result.members)} members included, {len(left_out)} left out"
    )
    for finding in left_out:
        emit(f"  left out {finding.member}: {finding.rule}")
    strays = Counter(f.member for f in result.findings if f.rule not in LEFT_OUT)
    for member, count in strays.most_common():
        emit(f"  warning: {member}: {count} stray finding(s)")


def refused_members(results: Iterable[BuildResult]) -> list[str]:
    """Return the members any build left out because an anonymous fetch was refused."""
    return sorted(
        {f.member for r in results for f in r.findings if f.rule is Rule.REFUSED}
    )


def main(argv: list[str] | None = None) -> int:
    """Assemble the content tree for every requested build.

    Args:
        argv: The command-line arguments, less the program name.

    Returns:
        The exit status.
    """
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--stack",
        action="append",
        default=[],
        help="a released stack to build (repeatable, default every one)",
    )
    parser.add_argument(
        "--next",
        action="store_true",
        help="also build the unlisted /next/ preview from each default branch",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help="the content root (default docs-site/content)",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        help="keep the member checkouts here and reuse them next run",
    )
    parser.add_argument(
        "--git-base",
        default=GITHUB,
        help="the URL member repos are fetched under, such as a mirror",
    )
    parser.add_argument(
        "--local",
        action="append",
        default=[],
        metavar="MEMBER=PATH",
        help="read a member's docs/ from a working tree, uncommitted edits included (repeatable)",
    )
    parser.add_argument(
        "--next-refs",
        type=Path,
        metavar="SITE_JSON",
        help="fetch /next/ at the member commits and the libraries at the tags this site.json recorded, so two trees match",
    )
    parser.add_argument(
        "--require-members",
        action="store_true",
        help="fail when a member refuses an anonymous fetch, so a deploy never publishes without it",
    )
    args = parser.parse_args(argv)

    text = VERSIONS_FILE.read_text(encoding="utf-8")
    tree = yaml_subset.parse(text, source=str(VERSIONS_FILE))
    members = ordered_members(load_suite())
    publish = yaml_subset.parse(
        PUBLISH_FILE.read_text(encoding="utf-8"), source=str(PUBLISH_FILE)
    )
    policy = load_policy(publish, (member.name for member in members))
    members = grouped_members(members, policy.groups)
    sidebar = yaml_subset.parse(
        JOURNEYS_FILE.read_text(encoding="utf-8"), source=str(JOURNEYS_FILE)
    )
    journeys = load_journeys(sidebar, (member.name for member in members))
    builds = plan_builds(
        tree, members, args.stack, args.next, policy.dropped, policy.docs_refs
    )
    if args.next_refs:
        builds = pin_next(builds, args.next_refs)
    newest = next(iter(released_stacks(tree)), None)
    prepare_out(args.out)
    with tempfile.TemporaryDirectory(prefix="dfe-docs-") as scratch:
        work = args.work_dir or Path(scratch)
        work.mkdir(parents=True, exist_ok=True)
        fetcher = Fetcher(work, args.git_base, parse_local(args.local, members))
        latest: dict[str, str] = {}
        untagged: list[str] = []
        try:
            if args.next_refs:
                latest = recorded_tags(args.next_refs, policy.latest)
            elif any(build.listed for build in builds):
                latest, untagged = newest_tags(
                    fetcher, [m for m in members if m.name in policy.latest]
                )
            builds = with_latest(builds, latest)
            results = [
                assemble(build, members, fetcher, args.out, policy, journeys, newest)
                for build in builds
            ]
        except FetchError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    for result in results:
        report = args.out / "_reports" / f"strays-{result.build.name}.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(stray_report(result), encoding="utf-8", newline="\n")
        summarise(result)
    refused = sorted({*refused_members(results), *untagged})
    if args.require_members and refused:
        print(
            f"error: {', '.join(refused)} refused an anonymous fetch, so the site would"
            " publish without them. A private member's docs are never fetched with a token.",
            file=sys.stderr,
        )
        return 1
    write_json(
        args.out / SITE_FILE,
        site_manifest(results, policy.dropped, journeys, policy.latest),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
