#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_check_suite_drift.py
#  Purpose:      Cover check_suite_drift.py's verdicts -- what FAILs, what is
#                only advisory, what the lock scan makes of a package a member
#                resolves, and what --strict does about a citation or lock
#                file that was never checked.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for scripts/check_suite_drift.py.

A drift check whose patterns have stopped matching prints the same OK as one
that is working, so each verdict gets a case that produces it. Every case
builds a whole tiny repo layout in a temp directory -- the scripts, a
suite.yaml, a versions.yaml, two charts, the docs page and the member clones --
and runs the check there as a real subprocess. Nothing is mocked and no module
attribute is patched: the check reads its own repo root off its own location,
so a temp copy is the only honest way to give it a different tree.

The member clone (app-b) is a REAL git repo -- one commit, with
refs/remotes/origin/main pointed at it to stand in for a fetch -- because the
check now reads that ref via `git show`, not the clone's working tree. A case
that wants to prove the ref is what gets read, not the checkout, commits one
Cargo.toml and then dirties the working tree with a different one afterward.

    python3 scripts/tests/test_check_suite_drift.py

No third-party deps and no test runner, matching the tools it tests.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from _expect import expect, standalone, summary

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import suite_graph  # noqa: E402

GIT = shutil.which("git")
# The check renders the suite-graph page through merrow (scripts/tests/requirements-merrow.txt).
MERROW = shutil.which("merrow")

SUITE = """\
schema: "1"
verified: "2026-09-03"
edge_kinds:
  cargo-dep:
    means: "range"
    check: "does it admit"
    gates: [cargo-build]
  image-pin:
    means: "tag plus digest"
    check: "bump and re-resolve"
    gates: [drift-check]
runtime_kinds:
  http-api:
    means: "the consumer calls the producer's API at run time"
nodes:
  lib-a:
    repo: org/lib-a
    package: liba
    role: library
    language: rust
    audience: general
    maturity: ga
    support: standard
    licence: Apache-2.0
    classification: oss
    classification_source: in-repo
    default_in_pass: true
    artefacts:
      - kind: crate
        registry: crates.io
        public: true
  app-b:
    repo: org/app-b
    role: service
    language: rust
    audience: suite
    maturity: ga
    support: standard
    licence: BUSL-1.1
    classification: product
    classification_source: org-property
    default_in_pass: true
    artefacts:
      - kind: container
        registry: ghcr
        public: false
  dfe-infra:
    repo: org/dfe-infra
    role: infra
    language: python
    audience: suite
    maturity: ga
    support: standard
    licence: BUSL-1.1
    classification: product
    classification_source: org-property
    default_in_pass: true
    artefacts:
      - kind: git-tag
        registry: github
        public: false
edges:
  - from: lib-a
    to: app-b
    kind: cargo-dep
    type: potential
    evidence: "app-b/Cargo.toml"
  - from: app-b
    to: dfe-infra
    kind: image-pin
    type: lockstep
    evidence: "dfe-infra/versions.yaml"
lanes:
  - name: libraries
    members: [lib-a]
    why: "first"
  - name: consumers
    members: [app-b]
    why: "second"
  - name: deployment
    members: [dfe-infra]
    why: "last"
"""

VERSIONS = """\
current: "1.0.0"
stacks:
  1.0.0:
    apps:
      app-b: "v1"
    digests:
      app-b: "sha256:app-b-image"
    chart-digests:
      app-b: "sha256:app-b-chart"
"""

CHART = """\
apiVersion: v2
name: dfe-app-b
description: a chart
type: application
version: 0.1.0
appVersion: "v1"
"""

CARGO = """\
[package]
name = "app-b"

[dependencies]
tokio = "1"
liba = { version = ">=1.0, <2" }
"""

PAGE_HEAD = "# page\n\n"

# The same lib-a -> app-b dependency declared a second way, as a Python
# distribution.
PYPROJECT = """\
[project]
name = "app-b"
dependencies = [
    "liba>=1.0,<2",
]
"""

PY_KIND = """\
  python-dep:
    means: "range"
    check: "does it admit"
    gates: [pytest]
"""

PY_EDGE = """\
  - from: lib-a
    to: app-b
    kind: python-dep
    type: potential
    evidence: "app-b/pyproject.toml"
"""

PY_SUITE = SUITE.replace("  image-pin:\n", PY_KIND + "  image-pin:\n", 1).replace(
    "lanes:\n", PY_EDGE + "lanes:\n", 1
)

# A second library the member takes only as an optional dependency, which is how
# dfe-fetcher takes dfe-clickhouse: declared by range in its manifest, resolved in its lock.
LIB_C_NODE = """\
  lib-c:
    repo: org/lib-c
    package: libc-ext
    role: library
    language: rust
    audience: general
    maturity: ga
    support: standard
    licence: Apache-2.0
    classification: oss
    classification_source: in-repo
    default_in_pass: true
    artefacts:
      - kind: crate
        registry: crates.io
        public: true
"""

LIB_C_EDGE = """\
  - from: lib-c
    to: app-b
    kind: cargo-dep
    type: potential
    evidence: "app-b/Cargo.toml"
"""

# lib-c is a node with no edge to app-b.
LIB_C_SUITE = SUITE.replace("edges:\n", LIB_C_NODE + "edges:\n", 1).replace(
    "members: [lib-a]", "members: [lib-a, lib-c]", 1
)
LIB_C_EDGE_SUITE = LIB_C_SUITE.replace("lanes:\n", LIB_C_EDGE + "lanes:\n", 1)
# app-b reaches libc-ext only through another member's range, so its lock is the citation.
LIB_C_LOCK_EDGE_SUITE = LIB_C_SUITE.replace(
    "lanes:\n",
    LIB_C_EDGE.replace("kind: cargo-dep", "kind: lock-dep").replace(
        "app-b/Cargo.toml", "app-b/Cargo.lock"
    )
    + "lanes:\n",
    1,
).replace(
    "  image-pin:\n",
    '  lock-dep:\n    means: "lock only"\n    check: "move the lock"\n    gates: [cargo-build]\n  image-pin:\n',
    1,
)
LIB_C_UNCONSUMED_SUITE = LIB_C_EDGE_SUITE.replace(
    "    package: libc-ext\n",
    '    package: libc-ext\n    unconsumed: "No member uses libc-ext."\n',
    1,
)

CARGO_WITH_C = CARGO + 'libc-ext = { version = "0.1", optional = true }\n'

CARGO_LOCK = """\
version = 4

[[package]]
name = "app-b"
version = "0.1.0"

[[package]]
name = "liba"
version = "1.2.3"
source = "registry+https://github.com/rust-lang/crates.io-index"
"""

CARGO_LOCK_WITH_C = (
    CARGO_LOCK
    + """
[[package]]
name = "libc-ext"
version = "0.1.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
"""
)

# A Python lock that happens to name a Rust producer's package: a different ecosystem.
UV_LOCK_NAMING_LIB_C = """\
version = 1

[[package]]
name = "libc-ext"
version = "9.9.9"
source = { registry = "https://pypi.org/simple" }
"""

# lib-d publishes to PyPI under a name uv.lock writes in its normalised form.
LIB_D_NODE = """\
  lib-d:
    repo: org/lib-d
    package: Lib_D.pkg
    role: library
    language: python
    audience: general
    maturity: ga
    support: standard
    licence: Apache-2.0
    classification: oss
    classification_source: in-repo
    default_in_pass: true
    artefacts:
      - kind: package
        registry: pypi
        public: true
"""
LIB_D_SUITE = SUITE.replace("edges:\n", LIB_D_NODE + "edges:\n", 1).replace(
    "members: [lib-a]", "members: [lib-a, lib-d]", 1
)
UV_LOCK_NAMING_LIB_D = """\
version = 1

[[package]]
name = "lib-d-pkg"
version = "0.4.0"
source = { registry = "https://pypi.org/simple" }
"""


def build(
    root: Path,
    *,
    suite: str = SUITE,
    versions: str = VERSIONS,
    cargo: str = CARGO,
    clones: bool = True,
    orphan_chart: bool = True,
    worktree_cargo: str | None = None,
    with_ref: bool = True,
    clone_files: dict[str, str] | None = None,
    worktree_files: dict[str, str] | None = None,
) -> Path:
    """A whole tiny dfe-infra beside its member clones, ready to check.

    `worktree_cargo`, when given, overwrites app-b's Cargo.toml AFTER the
    commit -- an uncommitted change standing in for a feature branch or a
    clone behind origin, to prove the check reads `ref` and not the checkout.
    `worktree_files` does the same for any other path in the clone.
    `with_ref` false leaves refs/remotes/origin/main unset, standing in for a
    clone that has never been fetched. `clone_files` adds files to app-b's
    commit, keyed by path in the clone.
    """
    infra = root / "infra"
    (infra / "scripts").mkdir(parents=True)
    for name in ("manifest_deps.py", "suite_graph.py", "check_suite_drift.py"):
        shutil.copyfile(SCRIPTS / name, infra / "scripts" / name)
    _write(infra / "suite.yaml", suite)
    _write(infra / "versions.yaml", versions)
    # A chart outside the dfe- prefix, which the member check leaves alone.
    _write(infra / "helm/charts/kafka/Chart.yaml", CHART)
    if orphan_chart:
        _write(infra / "helm/charts/dfe-orphan/Chart.yaml", CHART)

    graph = suite_graph.load(infra / "suite.yaml")
    page = PAGE_HEAD + "".join(
        f"{suite_graph.BEGIN.format(name=name)}\n{suite_graph.END.format(name=name)}\n"
        for name in suite_graph.OVERVIEW_BLOCKS
    )
    for path, text in suite_graph.render_site(graph, page).items():
        _write(infra / path.relative_to(REPO_ROOT), text)

    if clones:
        _make_clone(
            root / "repos" / "app-b",
            cargo,
            worktree_cargo=worktree_cargo,
            with_ref=with_ref,
            clone_files=clone_files or {},
            worktree_files=worktree_files or {},
        )
    return infra


def _make_clone(
    clone: Path,
    cargo: str,
    *,
    worktree_cargo: str | None,
    with_ref: bool,
    clone_files: dict[str, str],
    worktree_files: dict[str, str],
) -> None:
    """A real app-b repo: one commit, refs/remotes/origin/main standing in for a fetch."""
    clone.mkdir(parents=True)
    _run_git(clone, "init", "-q", "-b", "main")
    _run_git(clone, "config", "user.email", "test@example.invalid")
    _run_git(clone, "config", "user.name", "Test")
    _write(clone / "Cargo.toml", cargo)
    _run_git(clone, "add", "Cargo.toml")
    for name, text in clone_files.items():
        _write(clone / name, text)
        _run_git(clone, "add", name)
    _run_git(clone, "commit", "-q", "-m", "initial")
    if with_ref:
        _run_git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
    if worktree_cargo is not None:
        _write(clone / "Cargo.toml", worktree_cargo)
    for name, text in worktree_files.items():
        _write(clone / name, text)


def _run_git(cwd: Path, *args: str) -> None:
    subprocess.run(
        [GIT, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _replace_in(relative: str, old: str, new: str) -> Callable[[Path], None]:
    """An edit that swaps the first `old` in a tree's file for `new`, and fails if `old` is absent."""

    def edit(infra: Path) -> None:
        text = (infra / relative).read_text(encoding="utf-8")
        assert old in text, f"{relative} has no {old!r}"
        _write(infra / relative, text.replace(old, new, 1))

    return edit


def _add_page(relative: str, text: str) -> Callable[[Path], None]:
    def edit(infra: Path) -> None:
        _write(infra / relative, text)

    return edit


def _remove(relative: str) -> Callable[[Path], None]:
    def edit(infra: Path) -> None:
        (infra / relative).unlink()

    return edit


def check(
    infra: Path, *args: str, diagram_check: Path | None = None
) -> tuple[int, str]:
    """Run the copied check with a PATH holding git and merrow only.

    DIAGRAM_CHECK names the diagram checker. By default it names a file that
    does not exist, so the result never depends on what the host has installed.
    """
    restricted = infra.parent / "restricted-path"
    restricted.mkdir(exist_ok=True)
    env = dict(os.environ)
    tools = [str(Path(tool).parent) for tool in (GIT, MERROW) if tool]
    env["PATH"] = os.pathsep.join(tools) or str(restricted)
    env["DIAGRAM_CHECK"] = str(diagram_check or infra.parent / "no-diagram-check.py")
    proc = subprocess.run(
        [sys.executable, str(infra / "scripts" / "check_suite_drift.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


def _one_case(
    name: str,
    expect_code: int,
    needle: str,
    *,
    extra_args: tuple[str, ...] = (),
    edit: Callable[[Path], None] | None = None,
    **kwargs,
) -> None:
    """One built tree, optionally edited, one check run, one verdict."""
    with tempfile.TemporaryDirectory(prefix="suite-drift-") as tmp:
        root = Path(tmp)
        infra = build(root, **kwargs)
        if edit:
            edit(infra)
        code, output = check(infra, "--repos", str(root / "repos"), *extra_args)
        expect(name, code == expect_code and needle in output, f"exit {code}\n{output}")


def main() -> int:
    with standalone():
        with tempfile.TemporaryDirectory(prefix="suite-drift-") as tmp:
            root = Path(tmp)
            infra = build(root)
            repos = str(root / "repos")

            code, output = check(infra, "--repos", repos)
            expect(
                "a sound tree with the clones present is OK",
                code == 0 and "OK -- suite.yaml" in output,
                f"exit {code}\n{output}",
            )
            expect(
                "a chart with no member is advisory, not a failure",
                "WARN  chart dfe-orphan" in output,
                output,
            )
            expect(
                "a missing diagram checker is reported, not swallowed",
                "SKIPPED  diagram source pass" in output,
                output,
            )
            for label, body, want_code, needle in (
                ("passes", "print('0 failing')\n", 0, "OK -- suite.yaml"),
                (
                    "rejects a block",
                    "print('FAIL  page.md:3')\nprint('        R7 no accTitle')\nraise SystemExit(1)\n",
                    1,
                    "diagram_check rejects a diagram -- FAIL  page.md:3 R7 no accTitle",
                ),
            ):
                fake = root / "fake-diagram-check.py"
                fake.write_text(body, encoding="utf-8", newline="\n")
                code, output = check(infra, "--repos", repos, diagram_check=fake)
                expect(
                    f"an installed diagram checker that {label} decides the run",
                    code == want_code and needle in output,
                    f"exit {code}\n{output}",
                )

            recorder = root / "recording-diagram-check.py"
            recorder.write_text(
                "import sys\nfrom pathlib import Path\n"
                "Path(__file__).with_suffix('.seen').write_text("
                "'\\n'.join(sys.argv[1:]), encoding='utf-8')\n",
                encoding="utf-8",
                newline="\n",
            )
            code, output = check(infra, "--repos", repos, diagram_check=recorder)
            seen = sorted(
                Path(arg).resolve().relative_to(infra.resolve()).as_posix()
                for arg in recorder.with_suffix(".seen")
                .read_text(encoding="utf-8")
                .split()
                if arg.endswith(".md")
            )
            expect(
                "the diagram source pass reads the suite-graph page, the index and every producer's page",
                code == 0
                and seen
                == [
                    "docs/suite-graph.md",
                    "docs/suite-graph/README.md",
                    "docs/suite-graph/app-b.md",
                    "docs/suite-graph/lib-a.md",
                ],
                f"exit {code}, saw {seen}\n{output}",
            )

            code, output = check(infra, "--repos", repos, "--strict")
            expect(
                "--strict with the diagram checker absent and the clones present still exits 0",
                code == 0,
                f"exit {code}\n{output}",
            )
            expect(
                "an absent diagram checker is not counted as a repo skip",
                "0 repo(s) skipped" in output,
                output,
            )

            code, output = check(infra, "--repos", str(root / "nowhere"), "--strict")
            expect(
                "--strict with the clones absent exits 2",
                code == 2 and "never checked" in output,
                f"exit {code}\n{output}",
            )

            code, output = check(infra, "--repos", str(root / "nowhere"))
            expect(
                "without --strict the same skip exits 0 and says so",
                code == 0 and "SKIPPED  citations and lock files in app-b" in output,
                f"exit {code}\n{output}",
            )

        _one_case(
            "a citation correct on origin/main but wrong in the working tree is OK",
            0,
            "OK -- suite.yaml",
            worktree_cargo=CARGO.replace(
                'liba = { version = ">=1.0, <2" }', 'tokio2 = "1"'
            ),
        )
        _one_case(
            "a citation wrong on origin/main but correct in the working tree FAILs",
            1,
            "does not declare liba",
            cargo=CARGO.replace('liba = { version = ">=1.0, <2" }', 'tokio2 = "1"'),
            worktree_cargo=CARGO,
        )
        _one_case(
            "--ref '' reads the working tree, the old behaviour",
            0,
            "OK -- suite.yaml",
            cargo=CARGO.replace('liba = { version = ">=1.0, <2" }', 'tokio2 = "1"'),
            worktree_cargo=CARGO,
            extra_args=("--ref", ""),
        )
        _one_case(
            "a clone with no origin/main is SKIPPED, naming the ref",
            0,
            "SKIPPED  citations and lock files in app-b: origin/main not found -- git fetch first",
            with_ref=False,
        )
        _one_case(
            "--strict over a clone with no origin/main exits 2",
            2,
            "never checked",
            with_ref=False,
            extra_args=("--strict",),
        )

        _one_case(
            "an in-repo citation whose file is gone FAILs",
            1,
            "file is gone",
            suite=SUITE.replace(
                'evidence: "dfe-infra/versions.yaml"',
                'evidence: "dfe-infra/helm/charts/dfe-app-b/Chart.yaml:6"',
            ),
        )
        _one_case(
            "an image-pin edge whose producer the stack no longer tags FAILs",
            1,
            "has no tag under apps: or content: for app-b",
            versions=VERSIONS.replace(
                '    apps:\n      app-b: "v1"\n', '    apps:\n      other: "v1"\n'
            ),
        )
        _one_case(
            "an image-pin edge whose producer has no digest FAILs",
            1,
            "has no digest under digests: for app-b",
            versions=VERSIONS.replace('      app-b: "sha256:app-b-image"\n', ""),
        )
        _one_case(
            "a producer tagged under content: is pinned",
            0,
            "OK -- suite.yaml",
            versions=VERSIONS.replace(
                '    apps:\n      app-b: "v1"\n',
                '    apps:\n      other: "v1"\n    content:\n      app-b: "v1"\n',
            ),
            suite=SUITE + 'non_members:\n  other: "no release tag yet"\n',
        )
        _one_case(
            "a thin chart the stack pins with no member is advisory",
            0,
            "WARN  chart ghost-chart has no member",
            versions=VERSIONS + '      ghost-chart: "unpublished"\n',
        )
        _one_case(
            "a citation past the end of its file FAILs",
            1,
            "fewer than 99 lines",
            suite=SUITE.replace(
                '"dfe-infra/versions.yaml"', '"dfe-infra/versions.yaml:99"'
            ),
        )
        # An image-pin edge from app-b cites versions.yaml: line 5 is the apps: entry
        # for app-b, line 6 is `digests:`, line 2 is `stacks:`.
        for label, code, needle, cite, extra in (
            (
                "a cited line holding the producer's name is sound",
                0,
                "OK -- suite.yaml",
                "5",
                "",
            ),
            (
                "a cited range holding it on one line is sound",
                0,
                "OK -- suite.yaml",
                "4-5",
                "",
            ),
            (
                "a cited line that does not hold it FAILs, naming the line and the needle",
                1,
                "app-b -> dfe-infra evidence dfe-infra/versions.yaml:2: line 2 doesn't hold 'app-b'",
                "2",
                "",
            ),
            (
                "a cited range that does not hold it FAILs, naming the range",
                1,
                "lines 2-3 don't hold 'app-b'",
                "2-3",
                "",
            ),
            (
                "an edge token on the cited line is what the line must hold",
                0,
                "OK -- suite.yaml",
                "6",
                '    token: "digests"\n',
            ),
            (
                "a cited line that lacks the edge token FAILs, naming the token",
                1,
                "line 5 doesn't hold 'digests'",
                "5",
                '    token: "digests"\n',
            ),
        ):
            _one_case(
                label,
                code,
                needle,
                suite=SUITE.replace(
                    '    evidence: "dfe-infra/versions.yaml"\n',
                    f'    evidence: "dfe-infra/versions.yaml:{cite}"\n{extra}',
                ),
            )
        _one_case(
            "a producer's package is what a cited line holds when the edge has no token",
            1,
            "line 5 doesn't hold 'appb-pkg'",
            suite=SUITE.replace(
                '    evidence: "dfe-infra/versions.yaml"\n',
                '    evidence: "dfe-infra/versions.yaml:5"\n',
            ).replace(
                "  app-b:\n    repo: org/app-b\n",
                "  app-b:\n    repo: org/app-b\n    package: appb-pkg\n",
            ),
        )
        _one_case(
            "a cargo-dep citation carrying a line number is a structural failure",
            1,
            "cites the manifest alone, never a line",
            suite=SUITE.replace('"app-b/Cargo.toml"', '"app-b/Cargo.toml:6"'),
        )
        _one_case(
            "a dependency added above the declaration leaves the citation sound",
            0,
            "OK -- suite.yaml",
            cargo=CARGO.replace(
                'tokio = "1"\n', 'tokio = "1"\nserde = "1"\nbytes = "1"\n'
            ),
        )
        _one_case(
            "a manifest that no longer declares the package FAILs",
            1,
            "app-b/Cargo.toml: the manifest does not declare liba",
            cargo=CARGO.replace('liba = { version = ">=1.0, <2" }', 'tokio2 = "1"'),
        )
        _one_case(
            "a commented-out declaration is not a declaration",
            1,
            "does not declare liba",
            cargo=CARGO.replace("liba =", "# liba ="),
        )
        _one_case(
            "a declaration under a table that is not a dependency table is not one",
            1,
            "does not declare liba",
            cargo=CARGO.replace("[dependencies]", "[patch.crates-io]"),
        )
        _one_case(
            "a declaration with no version range does not carry a cargo-dep edge",
            1,
            "declares liba with no version range ([dependencies])",
            cargo=CARGO.replace('{ version = ">=1.0, <2" }', '{ path = "../lib-a" }'),
        )
        _one_case(
            "a manifest that is not TOML FAILs rather than reading as undeclared",
            1,
            "the manifest is not readable TOML",
            cargo=CARGO.replace("[dependencies]", "[dependencies"),
        )
        _one_case(
            "a python-dep manifest declaring the distribution is OK",
            0,
            "OK -- suite.yaml",
            suite=PY_SUITE,
            clone_files={"pyproject.toml": PYPROJECT},
        )
        _one_case(
            "a python-dep requirement added above the declaration leaves the citation sound",
            0,
            "OK -- suite.yaml",
            suite=PY_SUITE,
            clone_files={
                "pyproject.toml": PYPROJECT.replace(
                    "dependencies = [\n", 'dependencies = [\n    "tokio>=1",\n'
                )
            },
        )
        _one_case(
            "a python-dep line naming a longer distribution is not the package",
            1,
            "does not declare liba",
            suite=PY_SUITE,
            clone_files={"pyproject.toml": PYPROJECT.replace("liba>=", "liba-extra>=")},
        )
        # The lock scan: the case it exists for is a member that resolves a library
        # as an optional dependency while suite.yaml draws no edge to it.
        _one_case(
            "a Cargo.lock resolving a node's package with no edge to the member FAILs, naming both",
            1,
            "app-b Cargo.lock resolves libc-ext 0.1.1, and suite.yaml has no edge lib-c -> app-b",
            suite=LIB_C_SUITE,
            cargo=CARGO_WITH_C,
            clone_files={"Cargo.lock": CARGO_LOCK_WITH_C},
        )
        _one_case(
            "a lock-dep edge whose lock resolves the package is OK with no manifest declaration",
            0,
            "OK -- suite.yaml",
            suite=LIB_C_LOCK_EDGE_SUITE,
            clone_files={"Cargo.lock": CARGO_LOCK_WITH_C},
        )
        _one_case(
            "a lock-dep edge whose lock no longer resolves the package FAILs",
            1,
            "the lock no longer resolves libc-ext",
            suite=LIB_C_LOCK_EDGE_SUITE,
            clone_files={"Cargo.lock": CARGO_LOCK},
        )
        _one_case(
            "the same lock with the edge drawn is OK",
            0,
            "OK -- suite.yaml",
            suite=LIB_C_EDGE_SUITE,
            cargo=CARGO_WITH_C,
            clone_files={"Cargo.lock": CARGO_LOCK_WITH_C},
        )
        _one_case(
            "an edge whose package the lock does not resolve is OK",
            0,
            "OK -- suite.yaml",
            suite=LIB_C_EDGE_SUITE,
            cargo=CARGO_WITH_C,
            clone_files={"Cargo.lock": CARGO_LOCK},
        )
        _one_case(
            "a lock resolving the package of a node the member already has an edge from is OK",
            0,
            "OK -- suite.yaml",
            clone_files={"Cargo.lock": CARGO_LOCK},
        )
        _one_case(
            "a lock is read from origin/main, so a working tree that resolves more is OK",
            0,
            "OK -- suite.yaml",
            suite=LIB_C_SUITE,
            cargo=CARGO_WITH_C,
            clone_files={"Cargo.lock": CARGO_LOCK},
            worktree_files={"Cargo.lock": CARGO_LOCK_WITH_C},
        )
        _one_case(
            "and a working tree that resolves less does not hide what origin/main resolves",
            1,
            "resolves libc-ext 0.1.1, and suite.yaml has no edge lib-c -> app-b",
            suite=LIB_C_SUITE,
            cargo=CARGO_WITH_C,
            clone_files={"Cargo.lock": CARGO_LOCK_WITH_C},
            worktree_files={"Cargo.lock": CARGO_LOCK},
        )
        _one_case(
            "a uv.lock naming a rust node's package is another ecosystem and is not read as it",
            0,
            "OK -- suite.yaml",
            suite=LIB_C_SUITE,
            cargo=CARGO_WITH_C,
            clone_files={"Cargo.lock": CARGO_LOCK, "uv.lock": UV_LOCK_NAMING_LIB_C},
        )
        _one_case(
            "a uv.lock matches a python node's package by its PEP 503 name",
            1,
            "app-b uv.lock resolves Lib_D.pkg 0.4.0, and suite.yaml has no edge lib-d -> app-b",
            suite=LIB_D_SUITE,
            clone_files={"Cargo.lock": CARGO_LOCK, "uv.lock": UV_LOCK_NAMING_LIB_D},
        )
        _one_case(
            "a lock that is not TOML FAILs rather than reading as resolving nothing",
            1,
            "app-b Cargo.lock: the lock is not readable TOML",
            clone_files={"Cargo.lock": "[[package\n"},
        )
        _one_case(
            "a node marked unconsumed whose package a lock resolves warns, and exits 0",
            0,
            "WARN  node lib-c is marked unconsumed, but app-b Cargo.lock resolves libc-ext 0.1.1",
            suite=LIB_C_UNCONSUMED_SUITE,
            cargo=CARGO_WITH_C,
            clone_files={"Cargo.lock": CARGO_LOCK_WITH_C},
        )
        with tempfile.TemporaryDirectory(prefix="suite-drift-") as tmp:
            root = Path(tmp)
            infra = build(
                root,
                suite=LIB_C_UNCONSUMED_SUITE,
                cargo=CARGO_WITH_C,
                clone_files={"Cargo.lock": CARGO_LOCK},
            )
            code, output = check(infra, "--repos", str(root / "repos"))
            expect(
                "an unconsumed note that no lock contradicts raises no warning",
                code == 0 and "unconsumed" not in output,
                f"exit {code}\n{output}",
            )

        _one_case(
            "a producer with no package declared FAILs rather than guessing",
            1,
            "declares no `package`",
            suite=SUITE.replace("    package: liba\n", ""),
        )
        for label, code, needle, edit in (
            (
                "a stale block on the suite-graph page FAILs",
                1,
                "docs/suite-graph.md differs from suite.yaml",
                _replace_in(
                    "docs/suite-graph.md", "```mermaid\n", "```mermaid\n%% stale\n"
                ),
            ),
            (
                "a stale producer page FAILs",
                1,
                "docs/suite-graph/lib-a.md differs from suite.yaml",
                _replace_in(
                    "docs/suite-graph/lib-a.md", "A lib-a release", "A lib-x release"
                ),
            ),
            (
                "a stale index FAILs",
                1,
                "docs/suite-graph/README.md differs from suite.yaml",
                _replace_in(
                    "docs/suite-graph/README.md",
                    "- [app-b](app-b.md)",
                    "- [app-x](app-b.md)",
                ),
            ),
            (
                "a missing index FAILs",
                1,
                "docs/suite-graph/README.md is missing",
                _remove("docs/suite-graph/README.md"),
            ),
            (
                "a missing suite-graph page FAILs",
                1,
                "docs/suite-graph.md is missing",
                _remove("docs/suite-graph.md"),
            ),
            (
                "a page written for no producer FAILs",
                1,
                "docs/suite-graph/ghost.md is generated for no producer",
                _add_page("docs/suite-graph/ghost.md", "# ghost\n"),
            ),
            (
                "a producer with out-edges and no page FAILs",
                1,
                "docs/suite-graph/app-b.md is missing -- run `dfe-stack suite --render-docs`",
                _remove("docs/suite-graph/app-b.md"),
            ),
            (
                "an overview block the suite-graph page lacks is advisory",
                0,
                "WARN  overview block overview:services is not in docs/suite-graph.md",
                _add_page("docs/suite-graph.md", "# page\n\n"),
            ),
        ):
            _one_case(label, code, needle, edit=edit)
        _one_case(
            "a versions.yaml with no apps block is a failure, not an advisory",
            1,
            "has no apps: block",
            versions='current: "1.0.0"\nstacks:\n  1.0.0:\n    images:\n      x: "y"\n',
        )
        _one_case(
            "a versions.yaml app with no member is advisory",
            0,
            "WARN  versions.yaml apps.ghost",
            versions=VERSIONS.replace(
                '      app-b: "v1"\n', '      app-b: "v1"\n      ghost: "v1"\n'
            ),
        )
        _one_case(
            "a chart declared a non-member raises no advisory",
            0,
            "0 advisory",
            suite=SUITE + 'non_members:\n  dfe-orphan: "no release tag yet"\n',
        )
        _one_case(
            "a non-member that is also a node FAILs",
            1,
            "is also a node",
            suite=SUITE + 'non_members:\n  app-b: "no release tag yet"\n',
        )
        _one_case(
            "a non-member naming no chart and no pin FAILs as stale",
            1,
            "outlived the advisory",
            suite=SUITE + 'non_members:\n  dfe-gone: "no release tag yet"\n',
        )

        # Held at zero on the committed tree: a new chart joins the graph or
        # records in suite.yaml why it does not.
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "check_suite_drift.py")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        expect(
            "the committed suite.yaml raises no advisory",
            "0 advisory" in proc.stdout,
            proc.stdout + proc.stderr,
        )
        expect("and still passes", proc.returncode == 0, f"exit {proc.returncode}")
        return summary()


if __name__ == "__main__":
    raise SystemExit(main())
