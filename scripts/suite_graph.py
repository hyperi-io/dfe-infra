#  Project:      dfe-infra
#  File:         suite_graph.py
#  Purpose:      Read suite.yaml (membership + build-cycle edges) with the
#                standard library and answer the questions the tooling asks:
#                out-edges of a producer, in-edges of a consumer, the
#                build-cycle table, a lane / producer / consumer slice, and
#                the Mermaid blocks docs/suite-graph.md and docs/suite-graph/
#                carry.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""suite.yaml reader and queries, shared by dfe-stack and check_suite_drift.py.

suite.yaml is written in a block-style subset -- nested maps, block sequences
of scalars or maps, one-line flow sequences of plain words, double-quoted
one-line strings -- so this reader stays small and runs on a bare CI image.
PyYAML reads the same file; the subset is chosen so the two agree on every
value once the numerals it uses are quoted. Anything outside the subset that
the two would read DIFFERENTLY -- a single-quoted scalar, an escaped quote
inside a quoted string, a quoted item in a flow list, a tab-indented line --
is rejected here rather than coerced into a value PyYAML would disagree with.
"""

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from manifest_deps import PACKAGE_KINDS

REPO_ROOT = Path(__file__).resolve().parent.parent
SUITE_FILE = REPO_ROOT / "suite.yaml"
DOCS_PAGE = REPO_ROOT / "docs" / "suite-graph.md"
# Every *.md in this directory is written by render_site, so one that is not is stale.
PAGES_DIR = REPO_ROOT / "docs" / "suite-graph"
INDEX_PAGE = PAGES_DIR / "README.md"

EDGE_TYPES = ("potential", "lockstep", "derived")
AUDIENCES = ("general", "suite")
NODE_REQUIRED = (
    "repo",
    "role",
    "language",
    "audience",
    "maturity",
    "support",
    "licence",
    "classification",
    "classification_source",
    "default_in_pass",
    "artefacts",
)
# Fields that are a yes or a no, wherever they appear. Only lowercase
# `true`/`false` reads as a boolean, so `True` or `yes` lands here as a string
# and is named rather than silently taken for truth.
NODE_FLAGS = ("default_in_pass", "optional")
ARTEFACT_FLAGS = ("public", "published")
# The prose a producer's generated page carries, one string each.
NODE_BUILD_TEXT = ("build_note", "build_caption")
# A page puts that prose in raw: a star ends a caption's italics and a comment opener reads as a marker.
BUILD_TEXT_MARKUP = ("*", "<!--")

# The `:<line>` or `:<start>-<end>` a citation may end in.
_CITED_LINE = re.compile(r":\d+(?:-\d+)?$")

BEGIN = "<!-- suite-graph:begin {name} -->"
END = "<!-- suite-graph:end {name} -->"


# ---------------------------------------------------------------------------
# Reader
# ---------------------------------------------------------------------------

_KEY = re.compile(r"^([A-Za-z0-9_.-]+):(?:\s+(.*))?$")


def _strip_comment(text: str) -> str:
    """Drop a trailing ` # ...` outside quotes; a quoted value keeps its hashes."""
    if text.startswith('"'):
        end = text.find('"', 1)
        return text if end < 0 else text[: end + 1]
    return text.split(" #", 1)[0].rstrip()


def _scalar(text: str):
    text = _strip_comment(text.strip())
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        if '\\"' in text:
            raise ValueError(
                f"suite.yaml: escaped quote in {text!r}; this reader does not "
                f"unescape, and PyYAML would -- rewrite the value without one"
            )
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        items = [p.strip() for p in inner.split(",")]
        for item in items:
            if item.startswith(('"', "'")):
                raise ValueError(
                    f"suite.yaml: quoted item {item!r} in the flow list {text!r}; "
                    f"flow lists take plain words only -- use a block sequence"
                )
        return [_scalar(p) for p in items]
    if text.startswith("'"):
        raise ValueError(
            f"suite.yaml: single-quoted scalar {text!r}; this reader keeps the "
            f"quotes and PyYAML would strip them -- use double quotes"
        )
    if text in ("true", "false"):
        return text == "true"
    return text


def parse_block_yaml(text: str):
    """Parse the block-style subset suite.yaml is written in.

    Raises:
        ValueError: On a line outside the subset, or a shape this reader and
            PyYAML would disagree about.
    """
    lines: list[tuple[int, str]] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        leading = raw[: len(raw) - len(raw.lstrip())]
        if "\t" in leading:
            raise ValueError(
                f"suite.yaml line {number}: indented with a tab; YAML indents "
                f"with spaces and a tab is not an indent at all"
            )
        lines.append((len(leading), raw.strip()))

    def parse_at(i: int, indent: int):
        if i >= len(lines):
            return {}, i
        if lines[i][1].startswith("- "):
            return parse_seq(i, indent)
        return parse_map(i, indent, {})

    def parse_map(i: int, indent: int, out: dict):
        while i < len(lines) and lines[i][0] == indent:
            content = lines[i][1]
            if content.startswith("- "):
                break
            m = _KEY.match(content)
            if not m:
                raise ValueError(f"suite.yaml: cannot read line {content!r}")
            key, rest = m.group(1), m.group(2)
            if key in out:
                raise ValueError(
                    f"suite.yaml: duplicate key {key!r}; the second one would "
                    f"silently replace the first"
                )
            if rest is None or not _strip_comment(rest.strip()):
                if i + 1 < len(lines) and lines[i + 1][0] > indent:
                    out[key], i = parse_at(i + 1, lines[i + 1][0])
                else:
                    out[key], i = {}, i + 1
            else:
                out[key], i = _scalar(rest), i + 1
        return out, i

    def parse_seq(i: int, indent: int):
        items = []
        while i < len(lines) and lines[i][0] == indent and lines[i][1].startswith("- "):
            rest = lines[i][1][2:].strip()
            m = _KEY.match(rest)
            if m and (m.group(2) is not None or rest.endswith(":")):
                first: dict = {}
                key, val = m.group(1), m.group(2)
                child_indent = indent + 2
                if val is None or not _strip_comment(val.strip()):
                    if i + 1 < len(lines) and lines[i + 1][0] > child_indent:
                        first[key], i = parse_at(i + 1, lines[i + 1][0])
                    else:
                        first[key], i = {}, i + 1
                else:
                    first[key], i = _scalar(val), i + 1
                if (
                    i < len(lines)
                    and lines[i][0] == child_indent
                    and not lines[i][1].startswith("- ")
                ):
                    first, i = parse_map(i, child_indent, first)
                items.append(first)
            else:
                items.append(_scalar(rest))
                i += 1
        return items, i

    result, i = parse_at(0, lines[0][0] if lines else 0)
    if i != len(lines):
        raise ValueError(f"suite.yaml: unread content from line {lines[i][1]!r}")
    return result


def load(path: Path = SUITE_FILE) -> dict:
    return parse_block_yaml(path.read_text(encoding="utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# Validation -- the graph must be internally consistent before anything walks it
# ---------------------------------------------------------------------------


def validate(graph: dict) -> list[str]:
    """Structural problems, each a one-line sentence. Empty means sound."""
    problems: list[str] = []
    nodes = graph.get("nodes", {})
    kinds = graph.get("edge_kinds", {})
    runtime_kinds = graph.get("runtime_kinds", {})
    in_a_lane = {m for lane in graph.get("lanes", []) for m in lane.get("members", [])}
    drawn = set(producers(graph))
    for name, node in nodes.items():
        for field in NODE_REQUIRED:
            if field not in node:
                problems.append(f"node {name}: missing `{field}`")
        for field in NODE_FLAGS:
            if field in node and not isinstance(node[field], bool):
                problems.append(
                    f"node {name}: `{field}` is {node[field]!r}, which is not true or false"
                )
        if "unconsumed" in node:
            note = node["unconsumed"]
            if not isinstance(note, str) or not note.strip():
                problems.append(
                    f"node {name}: `unconsumed` is empty, so it says nothing"
                )
            elif not node.get("package"):
                problems.append(
                    f"node {name}: `unconsumed` needs a `package`, or no lock can contradict it"
                )
        for field in NODE_BUILD_TEXT:
            if field not in node:
                continue
            if not isinstance(node[field], str) or not node[field].strip():
                problems.append(
                    f"node {name}: `{field}` is empty or not a string, so a page can't show it"
                )
            elif any(mark in node[field] for mark in BUILD_TEXT_MARKUP):
                problems.append(
                    f"node {name}: `{field}` holds `*` or `<!--`, which a page reads as markup"
                )
            elif name not in drawn:
                problems.append(
                    f"node {name}: `{field}` has no out-edge to draw, so no page shows it"
                )
        for artefact in node.get("artefacts", []) or []:
            if not isinstance(artefact, dict):
                continue
            for field in ARTEFACT_FLAGS:
                if field in artefact and not isinstance(artefact[field], bool):
                    problems.append(
                        f"node {name}: artefact `{field}` is {artefact[field]!r}, "
                        f"which is not true or false"
                    )
        if "audience" in node and node["audience"] not in AUDIENCES:
            problems.append(
                f"node {name}: audience {node['audience']!r} is not one of "
                f"{', '.join(AUDIENCES)}"
            )
        if (
            node.get("maturity") in ("alpha", "beta")
            and node.get("default_in_pass") is True
        ):
            problems.append(
                f"node {name}: {node['maturity']} members must not be default_in_pass"
            )
        if name not in in_a_lane:
            problems.append(f"node {name}: in no lane, so no pass ever reaches it")
    for edge in graph.get("edges", []):
        where = f"edge {edge.get('from')} -> {edge.get('to')}"
        for end in ("from", "to"):
            if edge.get(end) not in nodes:
                problems.append(f"{where}: `{end}` is not a node")
        if edge.get("kind") not in kinds:
            problems.append(f"{where}: kind {edge.get('kind')!r} is not in edge_kinds")
        if edge.get("type") not in EDGE_TYPES:
            problems.append(f"{where}: type must be one of {', '.join(EDGE_TYPES)}")
        if "token" in edge:
            cites_a_line = any(
                _CITED_LINE.search(str(edge.get(side) or ""))
                for side in ("evidence", "source")
            )
            if not isinstance(edge["token"], str) or not edge["token"].strip():
                problems.append(f"{where}: `token` is empty or not a string")
            elif not cites_a_line:
                problems.append(f"{where}: `token` needs a cited line to look in")
        if not edge.get("evidence"):
            problems.append(f"{where}: no evidence cited")
        elif edge.get("kind") in PACKAGE_KINDS and _CITED_LINE.search(
            str(edge["evidence"])
        ):
            problems.append(
                f"{where}: a {edge['kind']} edge cites the manifest alone, never a line -- "
                f"the declaration is found by the producer's `package`, and a line moves "
                f"with every dependency added above it"
            )
    for edge in graph.get("runtime_edges", []):
        where = f"runtime edge {edge.get('from')} -> {edge.get('to')}"
        for end in ("from", "to"):
            if edge.get(end) not in nodes:
                problems.append(f"{where}: `{end}` is not a node")
        if edge.get("kind") not in runtime_kinds:
            problems.append(
                f"{where}: kind {edge.get('kind')!r} is not in runtime_kinds -- "
                f"the two vocabularies are separate"
            )
    for lane in graph.get("lanes", []):
        for member in lane.get("members", []):
            if member not in nodes:
                problems.append(
                    f"lane {lane.get('name')}: member {member} is not a node"
                )
    problems += _waiver_problems(graph.get("pin_waivers", []), nodes)
    return problems


WAIVER_FIELDS = ("member", "file", "image", "reason")
# A version or a digest in a waiver: the stack moves on and the waiver would not.
_VERSION_LITERAL = re.compile(r"\d+\.\d+|sha256:")


def _waiver_problems(waivers: object, nodes: dict) -> list[str]:
    if not isinstance(waivers, list):
        return [f"pin_waivers: is {type(waivers).__name__}, not a list"]
    problems = []
    for n, waiver in enumerate(waivers, start=1):
        if not isinstance(waiver, dict):
            problems.append(
                f"pin_waivers #{n}: not a map of {', '.join(WAIVER_FIELDS)}"
            )
            continue
        where = f"pin_waivers #{n} ({waiver.get('member')} {waiver.get('file')})"
        problems += [
            f"{where}: missing `{f}`" for f in WAIVER_FIELDS if not waiver.get(f)
        ]
        if waiver.get("member") and waiver["member"] not in nodes:
            problems.append(f"{where}: member {waiver['member']} is not a node")
        problems += [
            f"{where}: `{f}` carries a version literal ({waiver[f]!r}); name the image, not a version"
            for f in WAIVER_FIELDS
            if isinstance(waiver.get(f), str) and _VERSION_LITERAL.search(waiver[f])
        ]
    return problems


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def producers(graph: dict) -> list[str]:
    """Every node with an out-edge, sorted: each has a diagram and a generated page."""
    return sorted({e["from"] for e in graph.get("edges", []) if e.get("from")})


def out_edges(graph: dict, producer: str) -> list[dict]:
    return [e for e in graph.get("edges", []) if e.get("from") == producer]


def in_edges(graph: dict, consumer: str) -> list[dict]:
    return [e for e in graph.get("edges", []) if e.get("to") == consumer]


def cycle_table(graph: dict) -> list[dict]:
    """The BUILD-CYCLE table -- not graph cycles.

    One row per (producer, kind, type), consumers merged: what a release at
    the producer puts in motion, and the gates that prove each check.
    """
    rows: dict[tuple[str, str, str], list[str]] = {}
    for edge in graph.get("edges", []):
        key = (edge["from"], edge["kind"], edge["type"])
        rows.setdefault(key, []).append(edge["to"])
    out = []
    for (producer, kind, etype), consumers in sorted(rows.items()):
        spec = graph["edge_kinds"].get(kind, {})
        out.append(
            {
                "producer": producer,
                "consumers": sorted(set(consumers)),
                "kind": kind,
                "type": etype,
                "check": spec.get("check", ""),
                "gates": spec.get("gates", []),
            }
        )
    return out


def slice_graph(
    graph: dict,
    *,
    producer: str | None = None,
    consumer: str | None = None,
    lane: str | None = None,
) -> dict:
    """The subgraph one task needs.

    A producer's out-edges (what a release there puts in motion), a consumer's
    in-edges (what reaches it, which is what a person picking up one member
    wants), or one lane's members and the edges among them.

    Raises:
        KeyError: If the node or lane is not in the graph, naming what is.
    """
    nodes = graph.get("nodes", {})
    if producer:
        if producer not in nodes:
            raise KeyError(
                f"no node named {producer!r}; nodes are {', '.join(sorted(nodes))}"
            )
        edges = out_edges(graph, producer)
        keep = {producer} | {e["to"] for e in edges}
    elif consumer:
        if consumer not in nodes:
            raise KeyError(
                f"no node named {consumer!r}; nodes are {', '.join(sorted(nodes))}"
            )
        edges = in_edges(graph, consumer)
        keep = {consumer} | {e["from"] for e in edges}
    elif lane:
        lanes = {entry["name"]: entry for entry in graph.get("lanes", [])}
        if lane not in lanes:
            raise KeyError(f"no lane named {lane!r}; lanes are {', '.join(lanes)}")
        keep = set(lanes[lane]["members"])
        edges = [e for e in graph["edges"] if e["from"] in keep and e["to"] in keep]
    else:
        return graph
    kinds = {e["kind"] for e in edges}
    return {
        "schema": graph.get("schema"),
        "verified": graph.get("verified"),
        "edge_kinds": {k: v for k, v in graph["edge_kinds"].items() if k in kinds},
        "nodes": {n: graph["nodes"][n] for n in sorted(keep)},
        "edges": edges,
    }


# ---------------------------------------------------------------------------
# Mermaid -- the blocks docs/suite-graph.md and docs/suite-graph/ carry between markers
# ---------------------------------------------------------------------------

# merrow writes each block's frontmatter, classDef lines and boundary styles
# between these markers, from this profile.
HOUSE_PROFILE = "house"
MERROW_BEGIN = "%% merrow:begin"
MERROW_END = "%% merrow:end"
MERROW_REQUIREMENTS = "scripts/tests/requirements-merrow.txt"

# A named DFE component keeps its own colour in every diagram. Any other node
# takes the colour of its role.
IDENTITY_CLASS = {
    "dfe-receiver": "ingest",
    "dfe-fetcher": "ingest",
    "dfe-transform-vrl": "xform",
    "dfe-transform-vector": "xform",
    "dfe-transform-elastic": "xform",
    "dfe-loader": "load",
    "dfe-archiver": "load",
    "dfe-ui": "ui",
    "dfe-hyperdx": "ui",
    "dfe-engine": "control",
    "dfe-infra": "control",
    "dfe-docker": "control",
    "dfe-deploy": "control",
    "culvert": "control",
}
ROLE_CLASS = {
    "service": "part",
    "library": "part",
    "infra": "control",
    "content": "store",
    "ui": "ui",
}

INDENT = "    "
LEVEL = "L4 Detail"
# The most a group's grid holds. Three columns keep a block under the docs
# column's 860 px at full text size.
GRID_COLUMNS = 3
GRID_ROWS = 3

_LANGUAGE = {"rust": "Rust", "python": "Python", "typescript": "TypeScript"}
_ROLE_TITLE = {
    "service": "Services",
    "library": "Libraries",
    "infra": "Infra",
    "content": "Content",
    "ui": "UI",
}

OVERVIEW_BLOCKS = ("overview:services", "overview:libraries", "overview:platform")


def _mid(name: str) -> str:
    return name.replace("-", "_").replace(".", "_")


def _label(name: str, node: dict) -> str:
    return name + (" (optional)" if node.get("optional") else "")


def _node(name: str, node: dict) -> str:
    """`id("<b>name</b>")`, with an `optional` subtitle where the node is."""
    sub = "<br/><span>optional</span>" if node.get("optional") else ""
    return f'{_mid(name)}("<b>{name}</b>{sub}")'


def _class_of(name: str, node: dict) -> str:
    return IDENTITY_CLASS.get(name) or ROLE_CLASS.get(node["role"], "part")


def _class_lines(members: list[str], graph: dict) -> dict[str, list[str]]:
    """Node ids by class, for every named member."""
    out: dict[str, list[str]] = {}
    for name in members:
        out.setdefault(_class_of(name, graph["nodes"][name]), []).append(_mid(name))
    return out


def _names(names: list[str]) -> str:
    """`a`, `a and b`, `a, b and c`."""
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _counted(count: int, one: str, many: str) -> str:
    """`1 box`, `2 boxes`."""
    return f"{count} {one if count == 1 else many}"


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")


def _grid(ids: list[str]) -> list[str]:
    """Invisible links that lay a group's members out in rows of a grid.

    A subgraph that an arrow ends on loses its own direction and stacks its
    members, so the rows are set here, with `~~~`. The grid has the fewest
    empty cells within GRID_COLUMNS wide and GRID_ROWS high, then the fewest
    columns. Rows are as even as they can be, and never a lone member beside
    other rows, which Mermaid puts at the top of the group.
    """
    n = len(ids)
    best: tuple[int, int, list[int]] | None = None
    for columns in range(1, GRID_COLUMNS + 1):
        rows = -(-n // columns)
        base, extra = divmod(n, rows)
        sizes = [base + (row < extra) for row in range(rows)]
        if rows > GRID_ROWS or (columns > 1 and 1 in sizes):
            continue
        candidate = (columns * rows - n, columns, sizes)
        if best is None or candidate[:2] < best[:2]:
            best = candidate
    sizes = best[2] if best else [n]
    chains, at = [], 0
    for size in sizes:
        chains.append(ids[at : at + size])
        at += size
    return [" ~~~ ".join(chain) for chain in chains if len(chain) > 1]


def _block(
    title: str,
    descr: str,
    body: list[str],
    *,
    classes: dict[str, list[str]],
    groups: list[str],
) -> str:
    """One flowchart: header, nodes and arrows in `body`, class assignments, then the pair merrow fills."""
    # Groups stack top to bottom with their members in rows, which keeps the block
    # inside 860 px. A block with no group is a short chain and reads left to right.
    lines = [
        f"flowchart {'TB' if groups else 'LR'}",
        f"{INDENT}accTitle: {LEVEL} -- {title}",
    ]
    lines.append(f"{INDENT}accDescr: {descr}")
    lines.append("")
    lines += [f"{INDENT}{line}" if line else "" for line in body]
    lines.append("")
    lines += [
        f"{INDENT}class {','.join(ids)} {name}" for name, ids in sorted(classes.items())
    ]
    lines += [f"{INDENT}{MERROW_BEGIN}", f"{INDENT}{MERROW_END}"]
    return "\n".join(lines)


def _subgraph(gid: str, title: str, members: list[str], graph: dict) -> list[str]:
    lines = [f'subgraph {gid}["{title}"]', f"{INDENT}direction LR"]
    lines += [f"{INDENT}{_node(name, graph['nodes'][name])}" for name in members]
    lines += [f"{INDENT}{chain}" for chain in _grid([_mid(n) for n in members])]
    lines.append("end")
    return lines


def _group_title(members: list[str], graph: dict) -> str:
    """What the members share: their language and role where both agree."""
    nodes = [graph["nodes"][name] for name in members]
    languages = {node["language"] for node in nodes}
    roles = {node["role"] for node in nodes}
    language = _LANGUAGE.get(next(iter(languages)), "") if len(languages) == 1 else ""
    role = "members"
    if len(roles) == 1:
        only = next(iter(roles))
        role = _ROLE_TITLE.get(only, only).lower()
    title = f"{language} {role}".strip()
    return title[:1].upper() + title[1:]


def mermaid_overview(graph: dict, block: str) -> str:
    """Nodes only, in boxes by what they share. Edges are the per-producer diagrams' job.

    `services` is the service nodes boxed by language, `libraries` the library
    nodes, and `platform` every other node boxed by role.
    """
    nodes = graph["nodes"]
    if block == "services":
        key, titles = "language", _LANGUAGE
        picked = [n for n in nodes if nodes[n]["role"] == "service"]
        scope = "Suite overview, services"
        what = ("service", "services")
    elif block == "libraries":
        key, titles = "role", _ROLE_TITLE
        picked = [n for n in nodes if nodes[n]["role"] == "library"]
        scope = "Suite overview, libraries"
        what = ("library", "libraries")
    else:
        key, titles = "role", _ROLE_TITLE
        picked = [n for n in nodes if nodes[n]["role"] not in ("service", "library")]
        scope = "Suite overview, platform"
        what = ("platform member", "platform members")
    picked_sorted = sorted(picked)
    boxes: dict[str, list[str]] = {}
    for name in picked_sorted:
        boxes.setdefault(nodes[name][key], []).append(name)
    order = sorted(boxes, key=lambda k: (-len(boxes[k]), k))
    body: list[str] = []
    ids: list[str] = []
    descr = []
    for k in order:
        title = titles.get(k, k.capitalize())
        if key == "language":
            title += " services"
        ids.append(_slug(title))
        body += _subgraph(ids[-1], title, boxes[k], graph)
        listed = [_label(n, nodes[n]) for n in boxes[k]]
        descr.append(f"{_names(listed)} sit in {title}.")
    # The largest box takes the top row and the rest share the row under it, so
    # four boxes stay under the page's 600 px height.
    body += [f"{ids[0]} ~~~ {gid}" for gid in ids[1:]]
    return _block(
        scope,
        f"The suite has {_counted(len(picked), *what)}, in "
        f"{_counted(len(order), 'box', 'boxes')}. {' '.join(descr)}",
        body,
        classes=_class_lines(picked_sorted, graph),
        groups=ids,
    )


def _edge_arrows(edges: list[dict]) -> tuple[tuple[str, str], ...]:
    """One (label, arrow) per kind among the edges between a producer and a consumer.

    The label is the kind, with a count for a repeat. Pipe labels take neither
    quotes nor parentheses, so it is plain words. The arrow is dotted only
    when every edge of that kind is derived: a consumer holding no copy at all.
    """
    by_kind: dict[str, list[dict]] = {}
    for edge in edges:
        by_kind.setdefault(edge["kind"], []).append(edge)
    return tuple(
        (
            kind + (f" x{len(same)}" if len(same) > 1 else ""),
            "-.->" if all(edge["type"] == "derived" for edge in same) else "-->",
        )
        for kind, same in sorted(by_kind.items())
    )


def _in_motion(producer: str, consumers: int) -> str:
    return f"A {producer} release puts {consumers} consumer{'s' * (consumers != 1)} in motion."


def mermaid_producer(graph: dict, producer: str) -> str:
    """One producer and everything a release there puts in motion.

    Consumers that get the same arrows merge into one box, with one arrow per
    kind to it.
    """
    nodes = graph["nodes"]
    arrows: dict[str, tuple[tuple[str, str], ...]] = {}
    for consumer in sorted({e["to"] for e in out_edges(graph, producer)}):
        edges = [e for e in out_edges(graph, producer) if e["to"] == consumer]
        arrows[consumer] = _edge_arrows(edges)
    shared: dict[tuple[tuple[str, str], ...], list[str]] = {}
    for consumer, arrow in arrows.items():
        shared.setdefault(arrow, []).append(consumer)
    items = sorted(shared.items(), key=lambda item: item[1][0])
    body = [_node(producer, nodes[producer])]
    named = [producer]
    links: list[str] = []
    groups: list[str] = []
    taken = {_mid(n) for n in nodes}
    descr = []
    for pairs, members in items:
        if len(members) == 1:
            target = _mid(members[0])
            body.append(_node(members[0], nodes[members[0]]))
        else:
            title = _group_title(members, graph)
            target = _slug(title)
            while target in taken:
                target += "_2"
            taken.add(target)
            groups.append(target)
            body += _subgraph(target, title, members, graph)
        named += members
        links += [
            f"{_mid(producer)} {arrow}|{label}| {target}" for label, arrow in pairs
        ]
        listed = [_label(m, nodes[m]) for m in members]
        take = "takes" if len(members) == 1 else "take"
        descr.append(
            f"{_names(listed)} {take} {_names([label for label, _ in pairs])}."
        )
    return _block(
        f"{producer} build cycle",
        f"{_in_motion(producer, len(arrows))} {' '.join(descr)}",
        [*body, "", *links],
        classes=_class_lines(named, graph),
        groups=groups,
    )


def block_names(graph: dict) -> list[str]:
    """Every block the graph can draw: the three overviews, then one per producer."""
    return [*OVERVIEW_BLOCKS, *(f"producer:{p}" for p in producers(graph))]


def _bare_block(graph: dict, name: str) -> str:
    """One block as the generator writes it, before merrow fills the house style."""
    if name in OVERVIEW_BLOCKS:
        return mermaid_overview(graph, name.split(":", 1)[1])
    if name.startswith("producer:") and name.split(":", 1)[1] in graph["nodes"]:
        return mermaid_producer(graph, name.split(":", 1)[1])
    raise KeyError(
        f"unknown block {name!r}; use {' or '.join(OVERVIEW_BLOCKS)} or producer:<node>"
    )


def apply_house(text: str) -> str:
    """Return the Markdown page `text` with every marked fence filled by `merrow diagram apply`.

    Raises:
        RuntimeError: If merrow is not installed, or exits other than 0 or 2.
        ValueError: If merrow refuses the page (exit 2), such as a marker with no partner.
    """
    merrow = shutil.which("merrow")
    if merrow is None:
        raise RuntimeError(
            f"merrow is not installed: uv pip install --require-hashes -r {MERROW_REQUIREMENTS}"
        )
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "page.md"
        page.write_text(text, encoding="utf-8", newline="\n")
        result = subprocess.run(
            [merrow, "diagram", "apply", "--profile", HOUSE_PROFILE, str(page)],
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode == 2:
            raise ValueError(
                f"merrow diagram apply refused the page: {result.stderr.strip()}"
            )
        if result.returncode != 0:
            raise RuntimeError(
                f"merrow diagram apply exited {result.returncode}: {result.stderr.strip()}"
            )
        return page.read_text(encoding="utf-8")


def render_blocks(graph: dict, names: list[str]) -> dict[str, str]:
    """Return each named block in the house style, from one merrow run."""
    fences = [f"```mermaid\n{_bare_block(graph, name)}\n```" for name in names]
    styled = apply_house("\n\n".join(fences) + "\n")
    bodies = re.findall(r"^```mermaid\n(.*?)\n```$", styled, re.MULTILINE | re.DOTALL)
    return dict(zip(names, bodies, strict=True))


def render_block(graph: dict, name: str) -> str:
    """Return one block in the house style."""
    return render_blocks(graph, [name])[name]


def render_docs(graph: dict, text: str) -> str:
    """Replace every marked block in a docs page with its freshly generated Mermaid.

    An empty pair of markers is a block too: that is how a page asks for a
    diagram it has never held.

    Raises:
        ValueError: If a begin marker has no matching end marker. That block
            can never be rewritten, so render and check would both report
            green over content that is stale for good.
    """
    pattern = re.compile(
        r"<!-- suite-graph:begin (?P<name>[A-Za-z0-9_:.-]+) -->\n(?:.*?\n)?<!-- suite-graph:end (?P=name) -->",
        re.DOTALL,
    )
    replaced: list[str] = []

    def replace(m: re.Match) -> str:
        name = m.group("name")
        body = _bare_block(graph, name)
        replaced.append(name)
        return f"{BEGIN.format(name=name)}\n```mermaid\n{body}\n```\n{END.format(name=name)}"

    fresh = pattern.sub(replace, text)
    unmatched = []
    pending = list(replaced)
    for name in doc_block_names(text):
        if name in pending:
            pending.remove(name)
        else:
            unmatched.append(name)
    if unmatched:
        raise ValueError(
            f"suite-graph block {unmatched[0]!r} has a begin marker and no "
            f"matching end marker, so it can never be rewritten"
        )
    return apply_house(fresh)


def doc_block_names(text: str) -> list[str]:
    return re.findall(r"<!-- suite-graph:begin ([A-Za-z0-9_:.-]+) -->", text)


# ---------------------------------------------------------------------------
# Generated pages -- one per producer, and the index that lists them
# ---------------------------------------------------------------------------

_PAGE_HEADER = """\
<!--
  Project:      dfe-infra
  File:         docs/suite-graph/{file}
  Purpose:      {purpose}
  Language:     Markdown
  License:      BUSL-1.1
  Copyright:    (c) 2026 HYPERI PTY LIMITED
-->
<!-- Generated by `scripts/dfe-stack suite --render-docs` from suite.yaml. Do not edit by hand. -->
"""
INDEX_TITLE = "The suite graph build cycles"
# The overview figure a producer sits in: its role picks the box, as in mermaid_overview.
_OVERVIEW_OF_ROLE = {"service": "services", "library": "libraries"}
# Joins pages into one text so merrow runs once, and cuts the result back apart.
_PAGE_BREAK = "\n<!-- suite-graph:page-break -->\n\n"


def producer_page_path(producer: str) -> Path:
    return PAGES_DIR / f"{producer}.md"


def _consumers(graph: dict, producer: str) -> list[str]:
    return sorted({e["to"] for e in out_edges(graph, producer)})


def _types_sentence(graph: dict, producer: str) -> str:
    """``Lockstep: `image-pin`. Potential: `mirrored-logic`, `vendored-file`.``, from the edges drawn."""
    kinds: dict[str, set[str]] = {}
    for edge in out_edges(graph, producer):
        kinds.setdefault(edge["type"], set()).add(edge["kind"])
    return " ".join(
        f"{kind_type.capitalize()}: {', '.join(f'`{k}`' for k in sorted(kinds[kind_type]))}."
        for kind_type in EDGE_TYPES
        if kind_type in kinds
    )


def _producer_page(graph: dict, producer: str) -> str:
    """One producer's page, its diagram block empty for render_docs to fill."""
    node = graph["nodes"][producer]
    note = node.get("build_note") or _in_motion(
        producer, len(_consumers(graph, producer))
    )
    caption = " ".join(
        [_types_sentence(graph, producer), *filter(None, [node.get("build_caption")])]
    )
    overview = _OVERVIEW_OF_ROLE.get(node["role"], "platform")
    up = f"[{LEVEL} -- Suite overview, {overview}](../suite-graph.md#the-members)"
    block = f"producer:{producer}"
    header = _PAGE_HEADER.format(
        file=f"{producer}.md",
        purpose=f"The {producer} build cycle: what a release there puts in motion.",
    )
    return (
        f"{header}\n# {producer} build cycle\n\n{note}\n\n"
        f"{BEGIN.format(name=block)}\n{END.format(name=block)}\n\n"
        f"*Figure 1. {LEVEL} -- {producer} build cycle. {caption}* "
        f"Up: {up} and [{INDEX_TITLE}]({INDEX_PAGE.name}).\n"
    )


def _index_page(graph: dict) -> str:
    """The page that links every producer's page, one line each."""
    items = "\n".join(
        f"- [{name}]({name}.md) puts {_names(_consumers(graph, name))} in motion."
        for name in producers(graph)
    )
    used = sorted({edge["kind"] for edge in graph.get("edges", [])})
    meanings = "\n\n".join(
        f"`{kind}` -- {graph['edge_kinds'][kind].get('means', '')}"
        for kind in used
        if kind in graph.get("edge_kinds", {})
    )
    header = _PAGE_HEADER.format(
        file=INDEX_PAGE.name,
        purpose="Every producer's build-cycle page, one line each, and the edge kinds their arrows name.",
    )
    return (
        f"{header}\n# {INDEX_TITLE}\n\n"
        "One page per producer draws what a release there puts in motion. "
        "The members and what each edge type means are on [the suite graph](../suite-graph.md).\n\n"
        f"{items}\n\n"
        "## Edge kinds\n\n"
        "Each arrow on a producer's page is labelled with the kind of edge it draws.\n\n"
        f"{meanings}\n"
    )


def render_texts(graph: dict, texts: list[str]) -> list[str]:
    """`render_docs` over several pages, with one merrow run between them."""
    return render_docs(graph, _PAGE_BREAK.join(texts)).split(_PAGE_BREAK)


def render_site(graph: dict, page: str) -> dict[Path, str]:
    """Every docs page the graph writes, by path.

    That is `page`, the hand-written suite-graph page, with its marked blocks
    filled, then one page per producer and the index that lists them.

    Raises:
        ValueError: As `render_docs` does, for a marker with no partner.
    """
    names = producers(graph)
    texts = render_texts(
        graph, [page, *(_producer_page(graph, name) for name in names)]
    )
    return {
        DOCS_PAGE: texts[0],
        INDEX_PAGE: _index_page(graph),
        **{
            producer_page_path(name): text
            for name, text in zip(names, texts[1:], strict=True)
        },
    }


def stale_pages(pages: dict[Path, str], directory: Path = PAGES_DIR) -> list[Path]:
    """The *.md files in `directory` that `pages` does not write."""
    return sorted(path for path in directory.glob("*.md") if path not in pages)


def write_site(
    pages: dict[Path, str], directory: Path = PAGES_DIR
) -> tuple[list[Path], list[Path]]:
    """Write each page that differs from disk, and delete the stale ones in `directory`.

    Returns:
        The paths written and the paths deleted.
    """
    written = []
    for path, text in pages.items():
        on_disk = (
            path.read_text(encoding="utf-8", errors="replace")
            if path.exists()
            else None
        )
        if on_disk != text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            written.append(path)
    removed = stale_pages(pages, directory)
    for path in removed:
        path.unlink()
    return written, removed
