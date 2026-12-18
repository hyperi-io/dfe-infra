#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         check_suite_drift.py
#  Purpose:      Keep suite.yaml honest: structurally sound, every edge
#                citation still there, every cited manifest still declaring
#                the producer's package with a version range, every package a
#                member's lock file resolves from a producer backed by an
#                edge, every chart and app pin matched to a member or to a
#                declared non-member, and docs/suite-graph.md and the pages in
#                docs/suite-graph/ equal to what the file generates, so a page
#                that is missing, stale or written for no producer fails.
#                Cross-repo citations and lock files are read from each member
#                clone's fetched `--ref` (default origin/main), never the
#                clone's working tree, so a clone sitting on a feature branch
#                or behind origin cannot produce a false pass or a false fail.
#                Reported SKIPPED, loudly, when the clone or the ref is not
#                there to read.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Drift-check for suite.yaml, in the check_versions_drift.py mould.

    python3 scripts/check_suite_drift.py [--repos DIR] [--ref REF] [--strict]

FAIL (exit 1): a structural problem, a citation whose file no longer exists, a
cargo-dep or python-dep citation whose manifest no longer declares the
producer's package with a version range, a member whose Cargo.lock or uv.lock
resolves a producer's `package` with no edge from that producer to it, an
image-pin edge into dfe-infra whose producer the current versions.yaml stack no
longer pins, a `non_members` entry that is also a node or that names nothing,
a docs page that is missing or differs from what the file generates, or a page
in docs/suite-graph/ that the file generates for no producer.

WARN (exit 0): a chart in the tree, a thin chart the stack pins, or a
versions.yaml app pin with no member, an overview block the suite-graph page
doesn't carry, or a node carrying an `unconsumed` note whose
package a member's lock file resolves anyway -- advisory, because a repo joins
the suite when it tags and its chart may exist first, and a stale note is a
documentation fault rather than a broken edge. A name listed under
`non_members` raises no advisory: the reason is recorded there instead.

SKIPPED: a citation or lock file in a member repo that is not on disk, or
whose `--ref` (default origin/main) the clone does not have. Exit 0 by default
so the helm-lint job stays green on a bare checkout; exit 2 under --strict so
a run that had the clones cannot pass on a check that never looked at them. A
skip is printed either way -- a silent skip is how a check reports green while
failing.

`--strict` is for an OPERATOR'S pre-release run, on a box with the member
clones on disk. It is NOT for a CI workflow: a runner has no member clones, so
every cross-repo citation is skipped there and --strict would exit 2 every
time.

Member clones are looked for under --repos (default: the parent of this repo,
which is where /projects/<name> puts them). A cross-repo citation or lock file
is read from the clone's `--ref` (default origin/main) via `git show`, not the
working tree -- a clone on a feature branch or behind origin cannot false-pass
or false-fail what the main branch does not have. This check does NOT fetch:
the operator runs `git fetch origin main` in each member clone first. Pass
`--ref ""` to read the working tree instead, the old behaviour. dfe-infra's own
files always read this repo's working tree -- it is the repo under check, so a
`--ref` on it would check whether this change has landed on main, which is
backwards.

The lock scan reads Cargo.lock and uv.lock at each member's root, and a
producer's package is matched in the ecosystem it publishes to: a rust
producer in Cargo.lock, a python one in uv.lock. scalo-rs and scalo-py are both
`scalo` and never answer for each other.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import manifest_deps
import suite_graph

REPO_ROOT = suite_graph.REPO_ROOT
DOCS_PAGE = suite_graph.DOCS_PAGE
CHARTS = REPO_ROOT / "helm" / "charts"
VERSIONS = REPO_ROOT / "versions.yaml"

_CITE = re.compile(
    r"^(?P<repo>[A-Za-z0-9_.-]+)/(?P<path>[^:]+?)(?::(?P<line>\d+)(?:-(?P<end>\d+))?)?$"
)


def _cited(evidence: str) -> tuple[str, str, int | None, int | None]:
    m = _CITE.match(evidence)
    if not m:
        raise ValueError(f"unreadable citation {evidence!r}")
    start = m.group("line")
    end = m.group("end") or start
    return (
        m.group("repo"),
        m.group("path"),
        int(start) if start else None,
        int(end) if end else None,
    )


def _split_lines(text: str) -> list[str]:
    """Physical lines, newline-separators stripped -- the unit both readers produce."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _ref_exists(git: str, clone: Path, ref: str) -> bool:
    proc = subprocess.run(
        [
            git,
            "-C",
            str(clone),
            "rev-parse",
            "--verify",
            "--quiet",
            f"{ref}^{{commit}}",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode == 0


def _git_show(git: str, clone: Path, ref: str, rel: str) -> tuple[bool, str]:
    """The blob at ref:rel -- (False, "") when that path does not exist at ref."""
    proc = subprocess.run(
        [git, "-C", str(clone), "show", f"{ref}:{rel}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode == 0, proc.stdout


def declaration_problem(kind: str, manifest: str, package: str) -> str | None:
    """Why a cited manifest does not carry a cargo-dep or python-dep edge, or None when it does.

    The edge means the consumer declares the producer's package BY RANGE, so a
    declaration with no range (a workspace, path or git dependency) does not
    carry it on its own.

    Args:
        kind: The edge kind, one of manifest_deps.PACKAGE_KINDS.
        manifest: The cited manifest's contents.
        package: The name the producer publishes under.

    Returns:
        One clause naming what is wrong, or None.
    """
    try:
        found = manifest_deps.declarations(manifest, kind, package)
    except ValueError as exc:
        return f"the manifest is not readable TOML ({exc})"
    if not found:
        return f"the manifest does not declare {package}"
    if not any(declaration.spec for declaration in found):
        tables = ", ".join(f"[{declaration.table}]" for declaration in found)
        return f"the manifest declares {package} with no version range ({tables})"
    return None


@dataclass(slots=True)
class Clones:
    """Where a member's files are read from, and which members could not be reached.

    dfe-infra's own files always come from this working tree. Another member's
    come from `ref` in its clone, or from the clone's working tree when `ref` is
    empty.

    Attributes:
        repos: The directory holding the member clones.
        ref: The git ref cross-repo files are read at; empty reads the working tree.
        git: The git binary, or None when it is not on PATH.
        no_clone: Members with no clone on disk, as reads found them.
        no_ref: Members whose clone lacks `ref`, or every one when git is missing.
    """

    repos: Path
    ref: str
    git: str | None
    no_clone: set[str] = field(default_factory=set)
    no_ref: set[str] = field(default_factory=set)
    _ref_present: dict[str, bool] = field(default_factory=dict, init=False, repr=False)

    def read(self, repo: str, rel: str) -> tuple[bool, str] | None:
        """One file of a member as (found, contents), or None when it cannot be reached.

        A member that cannot be reached is recorded in no_clone or no_ref and is
        not a finding here: the caller reports it as skipped.
        """
        if repo == "dfe-infra":
            return _working_tree(REPO_ROOT / rel)
        base = self.repos / repo
        if not (base / ".git").exists():
            self.no_clone.add(repo)
            return None
        if not self.ref:
            return _working_tree(base / rel)
        if not self.git:
            self.no_ref.add(repo)
            return None
        if repo not in self._ref_present:
            self._ref_present[repo] = _ref_exists(self.git, base, self.ref)
        if not self._ref_present[repo]:
            self.no_ref.add(repo)
            return None
        return _git_show(self.git, base, self.ref, rel)


def _working_tree(path: Path) -> tuple[bool, str]:
    """The file at `path` as (found, contents)."""
    if not path.exists():
        return False, ""
    return True, path.read_text(encoding="utf-8", errors="replace")


def _squash(text: str) -> str:
    """Lower case without the separators of a name, so dfe-engine meets dfe_engine."""
    return re.sub(r"[-_.\s]", "", text).lower()


def _needle(graph: dict, edge: dict) -> str:
    """What a cited line range must hold: the edge's `token`, else its producer's package or name."""
    producer = edge["from"]
    return (
        edge.get("token")
        or (graph["nodes"].get(producer) or {}).get("package")
        or producer
    )


def check_citations(graph: dict, clones: Clones) -> list[str]:
    """Every cited file is there, long enough, holds its needle, and for a package edge still declares the package."""
    fails: list[str] = []
    for edge in graph["edges"] + graph.get("runtime_edges", []):
        for side in ("evidence", "source"):
            citation = edge.get(side)
            if not citation:
                continue
            repo, rel, start, end = _cited(citation)
            read = clones.read(repo, rel)
            if read is None:
                continue
            where = f"{edge['from']} -> {edge['to']} {side} {citation}"
            found, content = read
            if not found:
                fails.append(f"{where}: file is gone")
                continue
            if end is not None and len(_split_lines(content)) < end:
                fails.append(f"{where}: file has fewer than {end} lines")
                continue
            if start is not None:
                needle = _needle(graph, edge)
                cited = "\n".join(_split_lines(content)[start - 1 : end])
                if _squash(needle) not in _squash(cited):
                    span = (
                        f"line {start} doesn't"
                        if start == end
                        else f"lines {start}-{end} don't"
                    )
                    fails.append(f"{where}: {span} hold {needle!r}")
                    continue
            kind = edge.get("kind")
            if side != "evidence" or kind not in (
                *manifest_deps.PACKAGE_KINDS,
                "lock-dep",
            ):
                continue
            package = (graph["nodes"].get(edge["from"]) or {}).get("package")
            if not package:
                fails.append(f"{where}: node {edge['from']} declares no `package`")
            elif kind == "lock-dep":
                if problem := lock_problem(rel, content, package):
                    fails.append(f"{where}: {problem}")
            elif problem := declaration_problem(kind, content, package):
                fails.append(f"{where}: {problem}")
    return fails


def lock_problem(rel: str, lock: str, package: str) -> str | None:
    """Why a lock-dep edge's cited lock no longer supports it, or None when it does."""
    kind = {name: kind for kind, name in manifest_deps.LOCK_FILES.items()}.get(
        Path(rel).name
    )
    if kind is None:
        return f"a lock-dep edge cites {rel}, which is not a Cargo.lock or uv.lock"
    try:
        versions = manifest_deps.locked(lock, kind, package)
    except ValueError as exc:
        return f"the lock is not readable TOML ({exc})"
    return None if versions else f"the lock no longer resolves {package}"


# A producer's package is resolved into the lock of the ecosystem it publishes to.
_LOCK_KIND_BY_LANGUAGE = {"rust": "cargo-dep", "python": "python-dep"}


def check_locks(graph: dict, clones: Clones) -> tuple[list[str], list[str]]:
    """Every package a member's lock resolves from a producer has an edge from it.

    A lock that resolves the package of a node with no edge to the member that
    holds the lock is a consumer the graph does not know about, so it fails. A
    node carrying an `unconsumed` note whose package a lock resolves anyway has a
    note that is no longer true, so it warns.

    Args:
        graph: The parsed suite.yaml.
        clones: Where the members' lock files are read from.

    Returns:
        (fails, warns).
    """
    nodes = graph["nodes"]
    linked = {(edge["from"], edge["to"]) for edge in graph["edges"]}
    fails: list[str] = []
    warns: list[str] = []
    for member in nodes:
        for kind, lock in manifest_deps.LOCK_FILES.items():
            producers = [
                (name, node["package"])
                for name, node in nodes.items()
                if name != member
                and node.get("package")
                and _LOCK_KIND_BY_LANGUAGE.get(node.get("language")) == kind
            ]
            read = clones.read(member, lock) if producers else None
            if read is None or not read[0]:
                continue
            _, text = read
            for producer, package in producers:
                try:
                    versions = manifest_deps.locked(text, kind, package)
                except ValueError as exc:
                    fails.append(
                        f"{member} {lock}: the lock is not readable TOML ({exc})"
                    )
                    break
                if not versions:
                    continue
                resolved = f"{member} {lock} resolves {package} {', '.join(versions)}"
                if (producer, member) not in linked:
                    fails.append(
                        f"{resolved}, and suite.yaml has no edge {producer} -> {member}"
                    )
                if nodes[producer].get("unconsumed"):
                    warns.append(
                        f"node {producer} is marked unconsumed, but {resolved}"
                    )
    return fails, warns


def read_stack() -> tuple[list[str], dict[str, set[str]]]:
    """The current stack's section keys -- apps, content, digests, chart-digests.

    A versions.yaml this cannot read at all is a FAIL, not an advisory: with no
    `current:` pointer or no apps block there is nothing to check against, and
    reporting zero findings would read as a clean check. A missing section
    other than apps reads as empty.
    """
    text = VERSIONS.read_text(encoding="utf-8", errors="replace")
    current = re.search(r'^current:\s*"([^"]+)"', text, re.MULTILINE)
    if not current:
        return ["versions.yaml has no `current:` pointer"], {}
    block = re.search(
        rf"^  {re.escape(current.group(1))}:\n(.*?)(?=^  [0-9]|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    sections: dict[str, set[str]] = {}
    for name in ("apps", "content", "digests", "chart-digests"):
        section = rf"^    {re.escape(name)}:\n(.*?)(?=^    [a-z]|\Z)"
        found = (
            re.search(section, block.group(1), re.MULTILINE | re.DOTALL)
            if block
            else None
        )
        if found:
            keys = re.findall(
                r"^      ([A-Za-z0-9_.-]+):", found.group(1), re.MULTILINE
            )
            sections[name] = set(keys)
    if "apps" not in sections:
        return [f"versions.yaml stack {current.group(1)} has no apps: block"], {}
    return [], sections


def check_charts(graph: dict, stack: dict[str, set[str]]) -> tuple[list[str], set[str]]:
    """Every dfe-* chart in the tree and every thin chart the stack pins has a member (advisory).

    Returns the chart names it looked at, so a `non_members` entry naming none
    of them can be reported as stale.
    """
    declared = graph.get("non_members") or {}
    charts = {
        p.name for p in CHARTS.iterdir() if p.is_dir() and p.name.startswith("dfe-")
    }
    charts |= stack.get("chart-digests", set())
    warns = [
        f"chart {chart} has no member in suite.yaml"
        for chart in sorted(charts)
        if chart not in graph["nodes"] and chart not in declared
    ]
    return warns, charts


def check_app_pins(
    graph: dict, stack: dict[str, set[str]]
) -> tuple[list[str], set[str]]:
    """versions.yaml apps: keys with no member -- advisory, the pin may predate the tag."""
    declared = graph.get("non_members") or {}
    keys = stack.get("apps", set())
    warns = [
        f"versions.yaml apps.{key} has no member in suite.yaml"
        for key in sorted(keys)
        if key not in graph["nodes"] and key not in declared
    ]
    return warns, keys


def check_image_pins(graph: dict, stack: dict[str, set[str]]) -> list[str]:
    """Each image-pin edge into dfe-infra names a producer the current stack still pins.

    The pin is a tag under apps: or content: and its digest under digests:, so
    an edge whose producer lost either is describing a pin that is not there.
    """
    tagged = stack.get("apps", set()) | stack.get("content", set())
    fails = []
    for edge in graph["edges"]:
        if edge.get("kind") != "image-pin" or edge.get("to") != "dfe-infra":
            continue
        producer = edge["from"]
        missing = [
            what
            for what, present in (
                ("tag under apps: or content:", producer in tagged),
                ("digest under digests:", producer in stack.get("digests", set())),
            )
            if not present
        ]
        if missing:
            fails.append(
                f"{producer} -> dfe-infra image-pin: the current versions.yaml stack has no "
                f"{' and no '.join(missing)} for {producer}"
            )
    return fails


def check_non_members(graph: dict, named: set[str]) -> list[str]:
    """A silenced advisory must still be about something that exists.

    An entry that is also a node contradicts the file, and one matching no
    chart and no app pin silences an advisory nothing can raise any more.
    """
    fails: list[str] = []
    for name, why in sorted((graph.get("non_members") or {}).items()):
        if not isinstance(why, str) or not why.strip():
            fails.append(f"non_members {name}: no reason recorded")
        if name in graph["nodes"]:
            fails.append(
                f"non_members {name}: is also a node, so the file disagrees with itself"
            )
        elif name not in named:
            fails.append(
                f"non_members {name}: names no chart and no versions.yaml app pin -- "
                f"the entry has outlived the advisory it silences"
            )
    return fails


def check_overview_blocks() -> list[str]:
    """Overview blocks the suite-graph page never asked for -- advisory.

    The page is hand-written and render-docs fills only the marker pairs it
    holds, so a block with no pair is a gap the render can't close. A missing
    generated page is not this: check_docs fails it.
    """
    if not DOCS_PAGE.exists():
        return []
    text = DOCS_PAGE.read_text(encoding="utf-8", errors="replace")
    drawn = set(suite_graph.doc_block_names(text))
    page = DOCS_PAGE.relative_to(REPO_ROOT)
    return [
        f"overview block {name} is not in {page}"
        for name in suite_graph.OVERVIEW_BLOCKS
        if name not in drawn
    ]


def check_docs(graph: dict) -> tuple[list[str], list[str]]:
    """The suite-graph pages match the file, and pass the diagram checker's source pass where it is installed."""
    rel = DOCS_PAGE.relative_to(REPO_ROOT)
    if not DOCS_PAGE.exists():
        return [f"{rel} is missing"], []
    text = DOCS_PAGE.read_text(encoding="utf-8", errors="replace")
    try:
        fresh = suite_graph.render_site(graph, text)
    except ValueError as exc:
        return [f"{rel}: {exc}"], []
    fix = "run `dfe-stack suite --render-docs`"
    fails: list[str] = []
    present: list[Path] = []
    for path, want in fresh.items():
        shown = path.relative_to(REPO_ROOT)
        if not path.exists():
            fails.append(f"{shown} is missing -- {fix}")
            continue
        present.append(path)
        if path.read_text(encoding="utf-8", errors="replace") != want:
            fails.append(f"{shown} differs from suite.yaml -- {fix}")
    fails += [
        f"{path.relative_to(REPO_ROOT)} is generated for no producer -- {fix} to delete it"
        for path in suite_graph.stale_pages(fresh)
    ]
    if fails:
        return fails, []
    checker = Path(
        os.environ.get("DIAGRAM_CHECK")
        or Path.home() / ".local/share/hyperi-ai/tools/diagram_check.py"
    )
    if not checker.is_file():
        return [], [f"diagram source pass: {checker} is not installed"]
    proc = subprocess.run(
        [sys.executable, str(checker), "--no-render", *map(str, present)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        lines = (proc.stdout + proc.stderr).splitlines()
        fail = next(
            (i for i, line in enumerate(lines) if line.startswith("FAIL")), None
        )
        detail = (
            " ".join(x.strip() for x in lines[fail : fail + 2])
            if fail is not None
            else "see its output"
        )
        return [f"suite-graph pages: diagram_check rejects a diagram -- {detail}"], []
    return [], []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--repos",
        type=Path,
        default=REPO_ROOT.parent,
        help="directory holding the member clones (default: this repo's parent)",
    )
    parser.add_argument(
        "--ref",
        default="origin/main",
        help="git ref to read cross-repo citations and lock files from "
        "(default: origin/main); pass --ref '' to read each clone's "
        "working tree instead",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 2 when any citation or lock file had to be skipped",
    )
    args = parser.parse_args()

    graph = suite_graph.load()
    fails = [f"structure: {p}" for p in suite_graph.validate(graph)]
    warns: list[str] = []
    tool_skipped: list[str] = []
    git = shutil.which("git") if args.ref else None
    clones = Clones(args.repos.resolve(), args.ref, git)
    if not fails:
        fails += check_citations(graph, clones)
        f, w = check_locks(graph, clones)
        fails += f
        warns += w
        f, stack = read_stack()
        fails += f
        if not f:
            w, charts = check_charts(graph, stack)
            warns += w
            w, pins = check_app_pins(graph, stack)
            warns += w
            fails += check_image_pins(graph, stack)
            fails += check_non_members(graph, charts | pins)
        warns += check_overview_blocks()
        f, s = check_docs(graph)
        fails += f
        tool_skipped += s

    for line in warns:
        print(f"WARN  {line}")
    for line in fails:
        print(f"FAIL  {line}")
    for line in tool_skipped:
        print(f"SKIPPED  {line}")
    no_clone = sorted(clones.no_clone)
    no_ref = sorted(clones.no_ref)
    if no_clone:
        print(
            f"SKIPPED  citations and lock files in {', '.join(no_clone)}: "
            f"clone not found under {args.repos}"
        )
    if no_ref:
        reason = (
            f"{args.ref} not found -- git fetch first" if git else "git is not on PATH"
        )
        print(f"SKIPPED  citations and lock files in {', '.join(no_ref)}: {reason}")
    skipped = no_clone + no_ref
    if fails:
        print(f"FAIL -- {len(fails)} problem(s) in suite.yaml")
        return 1
    print(
        f"OK -- suite.yaml: {len(graph['nodes'])} members, {len(graph['edges'])} edges, "
        f"{len(warns)} advisory, {len(skipped)} repo(s) skipped"
    )
    if skipped and args.strict:
        print(
            "FAIL -- --strict and the cross-repo citations and lock files were never checked"
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
