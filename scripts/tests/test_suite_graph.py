#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_suite_graph.py
#  Purpose:      Cover the suite.yaml reader and the queries dfe-stack suite
#                and check_suite_drift.py build on, plus the live file's
#                structural soundness.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for scripts/suite_graph.py.

The reader is a hand-written subset parser, so the shapes suite.yaml uses --
nested maps, block sequences of maps and of scalars, flow lists, quoted strings
with hashes and colons inside -- are each asserted, the shapes it REFUSES are
asserted too, and the live file is loaded and validated so a shape the reader
cannot handle fails here before it fails in a tool.

    python3 scripts/tests/test_suite_graph.py

No third-party deps and no test runner, matching the tools it tests.
"""

from __future__ import annotations

import datetime
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from _expect import expect, standalone, summary

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import suite_graph  # noqa: E402

# The vocabulary the file documents and the tooling on both sides branches on.
# A kind added to suite.yaml without a check on the hyperi-ai side is the
# failure this pins down.
EDGE_KIND_NAMES = [
    "cargo-dep",
    "contract-guard",
    "derived-pins",
    "generated-file",
    "image-pin",
    "lock-dep",
    "mirrored-logic",
    "python-dep",
    "vendored-file",
    "version-pin",
]

RUNTIME_KIND_NAMES = ["content-provision", "http-api", "management-api"]


def expect_raises(name: str, call, needle: str = "") -> None:
    """The reader must REFUSE a shape, naming it, rather than coerce a value."""
    try:
        call()
    except ValueError as exc:
        expect(
            name, not needle or needle in str(exc), f"raised without {needle!r}: {exc}"
        )
        return
    expect(name, False, "did not raise")


SAMPLE = """
schema: "1"
tags:
  audience:
    general: "Stands alone: value with a colon # and a hash"
edge_kinds:
  cargo-dep:
    means: "range"
    gates: [cargo-build, cargo-test]
runtime_kinds:
  http-api:
    means: "The consumer calls the producer's API at run time."
nodes:
  lib-a:
    repo: org/lib-a
    package: lib_a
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
    # a comment between nodes
  app-b:
    repo: org/app-b
    role: service
    language: rust
    audience: suite
    maturity: alpha
    support: standard
    licence: BUSL-1.1
    classification: product
    classification_source: org-property
    default_in_pass: false
    artefacts:
      - kind: container
        registry: ghcr
        public: false
        published: false
  side-c:
    repo: org/side-c
    role: service
    language: python
    audience: general
    maturity: ga
    support: standard
    licence: Apache-2.0
    classification: general-oss
    classification_source: org-property
    optional: true
    default_in_pass: true
    artefacts:
      - kind: container
        registry: ghcr
        public: true
edges:
  - from: lib-a
    to: app-b
    kind: cargo-dep
    type: potential
    evidence: "app-b/Cargo.toml"
    note: "second range at Cargo.toml:180"
runtime_edges:
  - from: app-b
    to: side-c
    kind: http-api
    note: "side-c calls app-b"
lanes:
  - name: libraries
    members: [lib-a]
    why: "first"
  - name: consumers
    members:
      - app-b
      - side-c
    why: "second"
"""


def test_reader_shapes() -> None:
    g = suite_graph.parse_block_yaml(SAMPLE)
    expect("top-level scalar", g["schema"] == "1")
    expect(
        "quoted string keeps its colon and hash",
        g["tags"]["audience"]["general"]
        == "Stands alone: value with a colon # and a hash",
    )
    expect(
        "flow list of words",
        g["edge_kinds"]["cargo-dep"]["gates"] == ["cargo-build", "cargo-test"],
    )
    expect(
        "booleans",
        g["nodes"]["lib-a"]["default_in_pass"] is True
        and g["nodes"]["app-b"]["default_in_pass"] is False,
    )
    expect(
        "block sequence of maps",
        g["nodes"]["lib-a"]["artefacts"]
        == [{"kind": "crate", "registry": "crates.io", "public": True}],
    )
    expect("comment between nodes does not end the map", "app-b" in g["nodes"])
    expect(
        "edge map with note", g["edges"][0]["note"] == "second range at Cargo.toml:180"
    )
    expect("block sequence of scalars", g["lanes"][1]["members"] == ["app-b", "side-c"])
    expect(
        "two lanes", [lane["name"] for lane in g["lanes"]] == ["libraries", "consumers"]
    )
    expect("runtime edge with no evidence", g["runtime_edges"][0]["kind"] == "http-api")


def test_reader_refuses_what_pyyaml_would_read_differently() -> None:
    parse = suite_graph.parse_block_yaml
    expect_raises(
        "a single-quoted scalar is refused",
        lambda: parse("role: 'library'\n"),
        "single-quoted",
    )
    expect_raises(
        "an escaped quote inside a quoted string is refused",
        lambda: parse('note: "he said \\"hi\\" then left"\n'),
        "escaped quote",
    )
    expect_raises(
        "a quoted item in a flow list is refused",
        lambda: parse('gates: ["a,b", c]\n'),
        "flow list",
    )
    expect_raises("a tab indent is refused", lambda: parse("nodes:\n\ta: 1\n"), "tab")
    expect_raises(
        "a duplicate key is refused",
        lambda: parse("nodes:\n  a:\n    x: 1\n  a:\n    x: 2\n"),
        "duplicate",
    )
    expect(
        "only lowercase true and false are booleans",
        parse("flag: True\nother: yes\n") == {"flag": "True", "other": "yes"},
    )


def test_validate_catches_the_obvious() -> None:
    g = suite_graph.parse_block_yaml(SAMPLE)
    expect(
        "sample validates clean",
        suite_graph.validate(g) == [],
        str(suite_graph.validate(g)),
    )
    g["edges"].append(
        {
            "from": "lib-a",
            "to": "ghost",
            "kind": "cargo-dep",
            "type": "potential",
            "evidence": "x/y:1",
        }
    )
    expect(
        "unknown consumer is a problem",
        any("ghost" in p for p in suite_graph.validate(g)),
    )
    g["edges"][0]["type"] = "maybe"
    expect(
        "unknown edge type is a problem",
        any("type must be" in p for p in suite_graph.validate(g)),
    )
    g["nodes"]["app-b"]["default_in_pass"] = True
    expect(
        "alpha in a default pass is a problem",
        any("alpha" in p for p in suite_graph.validate(g)),
    )


def test_validate_negative_cases() -> None:
    """One case per branch, each starting from the clean sample."""

    def broken(mutate) -> list[str]:
        g = suite_graph.parse_block_yaml(SAMPLE)
        mutate(g)
        return suite_graph.validate(g)

    def drop_required(g):
        del g["nodes"]["lib-a"]["support"]

    expect(
        "a missing required field is named",
        any("missing `support`" in p for p in broken(drop_required)),
    )
    expect(
        "an unknown edge kind is named",
        any(
            "not in edge_kinds" in p
            for p in broken(lambda g: g["edges"][0].__setitem__("kind", "telepathy"))
        ),
    )
    expect(
        "an edge citing nothing is named",
        any(
            "no evidence" in p
            for p in broken(lambda g: g["edges"][0].__setitem__("evidence", ""))
        ),
    )
    for cited in ("app-b/Cargo.toml:35", "app-b/Cargo.toml:35-36"):
        expect(
            f"a cargo-dep edge citing {cited} is named, the manifest alone being the citation",
            any(
                "cites the manifest alone" in p
                for p in broken(
                    lambda g, cited=cited: g["edges"][0].__setitem__("evidence", cited)
                )
            ),
        )
    expect(
        "a line on a kind that cites a code site is not refused",
        not any(
            "cites the manifest alone" in p
            for p in broken(
                lambda g: g["edges"][0].update(
                    kind="mirrored-logic", evidence="app-b/src/config.rs:35"
                )
            )
        ),
    )
    expect(
        "a runtime edge into a non-node is named",
        any(
            "is not a node" in p
            for p in broken(lambda g: g["runtime_edges"][0].__setitem__("to", "ghost"))
        ),
    )
    expect(
        "a runtime kind from the BUILD vocabulary is refused",
        any(
            "runtime_kinds" in p
            for p in broken(
                lambda g: g["runtime_edges"][0].__setitem__("kind", "cargo-dep")
            )
        ),
    )
    expect(
        "a lane member that is not a node is named",
        any(
            "member ghost is not a node" in p
            for p in broken(lambda g: g["lanes"][0]["members"].append("ghost"))
        ),
    )
    expect(
        "default_in_pass that is not a boolean is named",
        any(
            "not true or false" in p
            for p in broken(
                lambda g: g["nodes"]["lib-a"].__setitem__("default_in_pass", "yes")
            )
        ),
    )
    expect(
        "an artefact flag that is not a boolean is named",
        any(
            "artefact `public`" in p
            for p in broken(
                lambda g: g["nodes"]["lib-a"]["artefacts"][0].__setitem__(
                    "public", "True"
                )
            )
        ),
    )
    expect(
        "an audience outside the vocabulary is named",
        any(
            "audience" in p
            for p in broken(
                lambda g: g["nodes"]["lib-a"].__setitem__("audience", "everyone")
            )
        ),
    )
    expect(
        "a node in no lane is named",
        any(
            "in no lane" in p
            for p in broken(lambda g: g["lanes"][0]["members"].remove("lib-a"))
        ),
    )
    expect(
        "an empty unconsumed note is named",
        any(
            "`unconsumed` is empty" in p
            for p in broken(lambda g: g["nodes"]["lib-a"].__setitem__("unconsumed", ""))
        ),
    )
    expect(
        "an unconsumed note on a node with no package is named",
        any(
            "`unconsumed` needs a `package`" in p
            for p in broken(
                lambda g: g["nodes"]["app-b"].__setitem__(
                    "unconsumed", "nothing uses it"
                )
            )
        ),
    )
    for field in suite_graph.NODE_BUILD_TEXT:
        for label, node, value, needle in (
            ("text on a producer is sound", "lib-a", "A sentence.", ""),
            ("an empty string is named", "lib-a", "  ", "empty or not a string"),
            ("a list is named", "lib-a", ["one", "two"], "empty or not a string"),
            (
                "text on a node with no out-edge is named",
                "app-b",
                "A sentence.",
                "no out-edge",
            ),
        ):
            problems = [
                p
                for p in broken(
                    lambda g, node=node, field=field, value=value: g["nodes"][
                        node
                    ].__setitem__(field, value)
                )
                if f"`{field}`" in p
            ]
            expect(
                f"{field}: {label}",
                bool(problems) == bool(needle) and all(needle in p for p in problems),
                str(problems),
            )
    for mark in suite_graph.BUILD_TEXT_MARKUP:
        for field in suite_graph.NODE_BUILD_TEXT:
            problems = broken(
                lambda g, field=field, mark=mark: g["nodes"]["lib-a"].__setitem__(
                    field, f"A sentence {mark} more."
                )
            )
            expect(
                f"{field} holding {mark!r} is named",
                any("reads as markup" in p for p in problems),
                str(problems),
            )
    for label, edit, needle in (
        (
            "a token on a cited line is sound",
            {"evidence": "app-b/src/x.rs:3", "token": "Config"},
            "",
        ),
        (
            "an empty token is named",
            {"evidence": "app-b/src/x.rs:3", "token": " "},
            "`token` is empty",
        ),
        (
            "a token with no cited line is named",
            {"token": "Config"},
            "needs a cited line",
        ),
    ):
        problems = [
            p
            for p in broken(lambda g, edit=edit: g["edges"][0].update(edit))
            if "`token`" in p
        ]
        expect(
            f"edge {label}",
            bool(problems) == bool(needle) and all(needle in p for p in problems),
            str(problems),
        )
    expect(
        "an unconsumed note on a node with a package is sound",
        not any(
            "unconsumed" in p
            for p in broken(
                lambda g: g["nodes"]["lib-a"].__setitem__(
                    "unconsumed", "nothing uses it"
                )
            )
        ),
    )


def test_queries() -> None:
    g = suite_graph.parse_block_yaml(SAMPLE)
    rows = suite_graph.cycle_table(g)
    expect(
        "the build-cycle table joins the kind",
        rows[0]["gates"] == ["cargo-build", "cargo-test"],
    )
    s = suite_graph.slice_graph(g, producer="lib-a")
    expect(
        "producer slice keeps producer and consumers",
        sorted(s["nodes"]) == ["app-b", "lib-a"],
    )
    expect(
        "producer slice keeps only the kinds it uses",
        list(s["edge_kinds"]) == ["cargo-dep"],
    )
    s = suite_graph.slice_graph(g, consumer="app-b")
    expect(
        "consumer slice keeps the consumer and what reaches it",
        sorted(s["nodes"]) == ["app-b", "lib-a"] and len(s["edges"]) == 1,
    )
    expect(
        "consumer slice of a node nothing reaches is just the node",
        list(suite_graph.slice_graph(g, consumer="lib-a")["nodes"]) == ["lib-a"],
    )
    s = suite_graph.slice_graph(g, lane="libraries")
    expect(
        "lane slice keeps only the lane's members",
        list(s["nodes"]) == ["lib-a"] and s["edges"] == [],
    )
    expect(
        "in_edges answers what reaches a consumer",
        [e["from"] for e in suite_graph.in_edges(g, "app-b")] == ["lib-a"],
    )


def test_unknown_slice_names_what_exists() -> None:
    g = suite_graph.parse_block_yaml(SAMPLE)
    for label, kwargs, needle in (
        ("an unknown producer", {"producer": "ghost"}, "lib-a"),
        ("an unknown consumer", {"consumer": "ghost"}, "lib-a"),
        ("an unknown lane", {"lane": "ghost"}, "libraries"),
    ):
        try:
            suite_graph.slice_graph(g, **kwargs)
        except KeyError as exc:
            expect(f"{label} names what exists", needle in exc.args[0], exc.args[0])
        else:
            expect(f"{label} names what exists", False, "did not raise")


def block_lines(block: str) -> list[str]:
    return [line.strip() for line in block.splitlines()]


def header_at(lines: list[str]) -> int:
    """Index of the `flowchart TB` or `flowchart LR` line."""
    return next(
        i for i, line in enumerate(lines) if line in ("flowchart TB", "flowchart LR")
    )


def test_mermaid_and_docs_render() -> None:
    g = suite_graph.parse_block_yaml(SAMPLE)
    services = suite_graph.mermaid_overview(g, "services")
    libraries = suite_graph.mermaid_overview(g, "libraries")
    platform = suite_graph.mermaid_overview(g, "platform")
    expect(
        "the services overview holds the service nodes, boxed by language",
        'subgraph rust_services["Rust services"]' in services
        and 'subgraph python_services["Python services"]' in services
        and "<b>lib-a</b>" not in services,
        services,
    )
    expect(
        "the libraries overview holds the library nodes alone",
        'subgraph libraries["Libraries"]' in libraries
        and "<b>app-b</b>" not in libraries
        and "<b>lib-a</b>" in libraries,
        libraries,
    )
    expect(
        "the platform overview holds neither a service nor a library",
        "<b>app-b</b>" not in platform and "<b>lib-a</b>" not in platform,
        platform,
    )
    expect(
        "an optional member says so in a subtitle and takes its role colour",
        'side_c("<b>side-c</b><br/><span>optional</span>")' in services
        and "class app_b,side_c part" in block_lines(services),
        services,
    )
    producer = suite_graph.mermaid_producer(g, "lib-a")
    lines = block_lines(producer)
    expect(
        "a producer block opens its flowchart with an accTitle and a one-line accDescr",
        lines[header_at(lines) + 1] == "accTitle: L4 Detail -- lib-a build cycle"
        and lines[header_at(lines) + 2].startswith("accDescr: ")
        and ":" not in lines[header_at(lines) + 2].removeprefix("accDescr: "),
        producer,
    )
    expect(
        "the producer takes its colour and a one-consumer block draws one solid labelled arrow",
        "class lib_a,app_b part" in lines and "lib_a -->|cargo-dep| app_b" in lines,
        producer,
    )
    g["edges"].append(dict(g["edges"][0], evidence="app-b/other:1"))
    expect(
        "repeated edges of one kind collapse to one arrow with a count",
        "lib_a -->|cargo-dep x2| app_b" in suite_graph.mermaid_producer(g, "lib-a"),
    )
    page = "intro\n<!-- suite-graph:begin producer:lib-a -->\nstale\n<!-- suite-graph:end producer:lib-a -->\nouttro\n"
    rendered = suite_graph.render_docs(g, page)
    expect(
        "marked block is replaced", "stale" not in rendered and "```mermaid" in rendered
    )
    expect(
        "prose outside the block survives",
        rendered.startswith("intro\n") and rendered.endswith("outtro\n"),
    )
    expect("render is idempotent", suite_graph.render_docs(g, rendered) == rendered)
    empty = "intro\n<!-- suite-graph:begin producer:lib-a -->\n<!-- suite-graph:end producer:lib-a -->\nouttro\n"
    filled = suite_graph.render_docs(g, empty)
    expect(
        "an EMPTY marker pair is rendered too",
        "```mermaid" in filled and "lib_a" in filled,
        filled,
    )
    expect("an empty pair renders the same as a stale one", filled == rendered)


def test_consumers_with_the_same_arrow_share_one_box() -> None:
    """Fan-out: one box and one arrow for consumers that get the same arrow."""

    def edge(to: str, kind: str, kind_type: str) -> dict:
        return {"from": "lib-a", "to": to, "kind": kind, "type": kind_type}

    cargo = ("cargo-dep", "potential")
    pin = ("image-pin", "lockstep")
    nodes = {
        name: {"role": role, "language": language, "audience": "suite"}
        for name, role, language in (
            ("a-1", "service", "rust"),
            ("a-2", "service", "rust"),
            ("b-1", "library", "python"),
            ("b-2", "service", "rust"),
            ("c-1", "service", "rust"),
            ("lib-a", "library", "rust"),
        )
    }
    base = {"nodes": nodes, "edge_kinds": {}}
    for label, edges, expected, absent in (
        (
            "two consumers with one kind become a box with one arrow",
            [edge("a-1", *cargo), edge("a-2", *cargo)],
            [
                'subgraph rust_services["Rust services"]',
                "lib_a -->|cargo-dep| rust_services",
            ],
            ["lib_a -->|cargo-dep| a_1"],
        ),
        (
            "a consumer alone stays a plain node",
            [edge("a-1", *cargo)],
            ["lib_a -->|cargo-dep| a_1"],
            ["subgraph"],
        ),
        (
            "two kinds to every consumer give one arrow per kind",
            [edge(to, *kind) for to in ("a-1", "a-2") for kind in (cargo, pin)],
            [
                "lib_a -->|cargo-dep| rust_services",
                "lib_a -->|image-pin| rust_services",
            ],
            ["cargo-dep, image-pin", "potential", "lockstep"],
        ),
        (
            "a derived edge is dotted and no other is",
            [edge("a-1", "derived-pins", "derived"), edge("a-2", *cargo)],
            ["lib_a -.->|derived-pins| a_1", "lib_a -->|cargo-dep| a_2"],
            ["subgraph"],
        ),
        (
            "members of mixed language and role are titled by what they share",
            [edge("a-1", *cargo), edge("b-1", *cargo)],
            ['subgraph members["Members"]'],
            ["Rust"],
        ),
        (
            "the same title twice takes a second box id",
            [
                edge("a-1", *cargo),
                edge("a-2", *cargo),
                edge("b-2", *pin),
                edge("c-1", *pin),
            ],
            [
                'subgraph rust_services["Rust services"]',
                'subgraph rust_services_2["Rust services"]',
            ],
            [],
        ),
    ):
        block = suite_graph.mermaid_producer(dict(base, edges=edges), "lib-a")
        expect(
            label,
            all(want in block for want in expected)
            and not any(bad in block for bad in absent),
            block,
        )


def test_block_names_and_unknown_blocks() -> None:
    g = suite_graph.parse_block_yaml(SAMPLE)
    expect(
        "the page can carry the three overview blocks and one block per producer",
        suite_graph.block_names(g)
        == [
            "overview:services",
            "overview:libraries",
            "overview:platform",
            "producer:lib-a",
        ],
        str(suite_graph.block_names(g)),
    )
    for name in ("overview", "producer:ghost", "nonsense"):
        try:
            suite_graph.render_block(g, name)
        except KeyError as exc:
            expect(
                f"the unknown block {name!r} raises and names what exists",
                "overview:services" in exc.args[0],
                exc.args[0],
            )
        else:
            expect(f"the unknown block {name!r} raises", False, "did not raise")
    page = "<!-- suite-graph:begin ghost -->\n<!-- suite-graph:end ghost -->\n"
    try:
        suite_graph.render_docs(g, page)
    except KeyError:
        expect("an unknown block on a page raises", True)
    else:
        expect("an unknown block on a page raises", False, "did not raise")


def _live_blocks() -> list[tuple[str, str]]:
    g = suite_graph.load()
    return list(suite_graph.render_blocks(g, suite_graph.block_names(g)).items())


def test_a_block_leaves_the_house_style_to_merrow() -> None:
    """The generator writes no frontmatter or classDef, and ends each block on the pair merrow fills."""
    g = suite_graph.parse_block_yaml(SAMPLE)
    for block in (
        suite_graph.mermaid_overview(g, "services"),
        suite_graph.mermaid_producer(g, "lib-a"),
    ):
        lines = block_lines(block)
        expect(
            "a bare block opens on its flowchart and ends on an empty merrow pair",
            lines[0].startswith("flowchart ")
            and lines[-2:] == [suite_graph.MERROW_BEGIN, suite_graph.MERROW_END]
            and not any(ln.startswith(("classDef", "style ")) for ln in lines),
            block,
        )


def test_an_unpartnered_merrow_marker_is_refused() -> None:
    """merrow exits 2 on a begin marker with no end, because every line under it would go."""
    page = (
        f"```mermaid\nflowchart LR\n    a --> b\n    {suite_graph.MERROW_BEGIN}\n```\n"
    )
    expect_raises(
        "a begin marker with no end raises and names the missing end",
        lambda: suite_graph.apply_house(page),
        "merrow:end",
    )


def test_class_lines_are_the_house_style() -> None:
    """merrow fills each block with the house frontmatter, classDef lines and boundary styles."""
    g = suite_graph.parse_block_yaml(SAMPLE)
    sample = suite_graph.render_blocks(
        g,
        [
            "overview:services",
            "overview:libraries",
            "overview:platform",
            "producer:lib-a",
        ],
    )
    blocks = [*sample.values(), *(block for _, block in _live_blocks())]
    for block in blocks:
        expect(
            "a block opens with the house frontmatter",
            block.startswith("---\nconfig:\n  theme: base\n"),
            block[:80],
        )
        defined = [ln for ln in block_lines(block) if ln.startswith("classDef")]
        used = {ln.split()[2] for ln in block_lines(block) if ln.startswith("class ")}
        expect(
            "every class a block applies has its line, and no brand colour appears",
            used <= {ln.split()[1] for ln in defined}
            and not re.search(r"#(?:2EA4F6|2DED88|000647)", block, re.IGNORECASE),
            block,
        )
        expect(
            "no thick arrow, linkStyle, click or init directive, and style only draws a boundary",
            not re.search(r"==>|^\s*(linkStyle|click)\b|%%\{", block, re.MULTILINE)
            and all(
                re.fullmatch(
                    r"style \w+ fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4",
                    ln,
                )
                for ln in block_lines(block)
                if ln.startswith("style ")
            ),
            block,
        )


def test_generated_blocks_follow_the_standard() -> None:
    """Rules the checker reads from the source, held without a browser."""

    for name, block in _live_blocks():
        lines = block_lines(block)
        at = header_at(lines)
        expect(
            f"{name} has an accTitle at L4 and an accDescr on one line",
            lines[at + 1].startswith("accTitle: L4 Detail -- ")
            and lines[at + 2].startswith("accDescr: "),
            block,
        )
        labels = re.findall(r"-(?:->|\.->)\|([^|]*)\|", block)
        expect(
            f"{name} labels every arrow, with no parenthesis or quote in a label",
            len(labels) == len(re.findall(r"-(?:->|\.->)", block))
            and not any(c in label for label in labels for c in '("'),
            str(labels),
        )
        nodes = re.findall(r'^\s*\w+\("<b>', block, re.MULTILINE)
        expect(f"{name} stays within 12 nodes", len(nodes) <= 12, str(len(nodes)))
    again = dict(_live_blocks())
    expect(
        "every block renders the same twice",
        all(block == again[name] for name, block in _live_blocks()),
    )


def _header_lines(text: str) -> list[str]:
    return [
        ln.strip()
        for ln in text.splitlines()[:12]
        if ln.strip().startswith(("License:", "Copyright:"))
    ]


def test_live_pages_are_in_sync() -> None:
    """Every committed page equals a fresh render, and each diagram sits on the page that owns it."""
    g = suite_graph.load()
    page = suite_graph.DOCS_PAGE.read_text(encoding="utf-8", errors="replace")
    fresh = suite_graph.render_site(g, page)
    for path, want in fresh.items():
        shown = str(path.relative_to(REPO_ROOT))
        got = (
            path.read_text(encoding="utf-8", errors="replace")
            if path.is_file()
            else None
        )
        expect(
            f"{shown} equals a fresh render of suite.yaml",
            got == want,
            "run `scripts/dfe-stack suite --render-docs`",
        )
        if path != suite_graph.DOCS_PAGE:
            expect(
                f"{shown} carries the licence lines of the suite-graph page",
                _header_lines(want) == _header_lines(page) != [],
                str(_header_lines(want)),
            )
    expect(
        "no page in docs/suite-graph/ is written for no producer",
        suite_graph.stale_pages(fresh) == [],
        str(suite_graph.stale_pages(fresh)),
    )
    expect(
        "the suite-graph page carries the overview blocks and no producer block",
        sorted(suite_graph.doc_block_names(page))
        == sorted(suite_graph.OVERVIEW_BLOCKS),
        str(suite_graph.doc_block_names(page)),
    )
    for name in suite_graph.producers(g):
        text = suite_graph.producer_page_path(name).read_text(encoding="utf-8")
        expect(
            f"the {name} page carries its own block and no other",
            suite_graph.doc_block_names(text) == [f"producer:{name}"],
            str(suite_graph.doc_block_names(text)),
        )


def test_dfe_stack_check_docs_fails_on_a_missing_producer_page() -> None:
    """The `dfe-stack suite --check-docs` path, run on a copy of the tree, fails the way the drift check does."""
    with tempfile.TemporaryDirectory(prefix="suite-docs-") as tmp:
        tree = Path(tmp)
        shutil.copytree(
            REPO_ROOT / "scripts",
            tree / "scripts",
            ignore=shutil.ignore_patterns("tests", "acceptance", "__pycache__"),
        )
        shutil.copy(REPO_ROOT / "suite.yaml", tree / "suite.yaml")
        shutil.copytree(
            REPO_ROOT / "docs" / "suite-graph", tree / "docs" / "suite-graph"
        )
        shutil.copy(
            REPO_ROOT / "docs" / "suite-graph.md", tree / "docs" / "suite-graph.md"
        )

        def run() -> tuple[int, str]:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(tree / "scripts" / "dfe-stack"),
                    "suite",
                    "--check-docs",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            return proc.returncode, proc.stdout + proc.stderr

        code, output = run()
        expect("the copied tree is in sync", code == 0 and "in sync" in output, output)
        (tree / "docs" / "suite-graph" / "dfe-loader.md").unlink()
        code, output = run()
        expect(
            "a missing producer page fails and names the render command",
            code == 1
            and "docs/suite-graph/dfe-loader.md is missing" in output
            and "dfe-stack suite --render-docs" in output,
            output,
        )


def test_live_page_names_every_general_member_and_every_cycle_runs_through_dfe_infra() -> (
    None
):
    """Two claims the page states by hand, held to the file."""
    g = suite_graph.load()
    page = suite_graph.DOCS_PAGE.read_text(encoding="utf-8", errors="replace")
    general = next(ln for ln in page.splitlines() if ln.startswith("- `general`"))
    missing = [
        n
        for n, v in g["nodes"].items()
        if v["audience"] == "general" and n not in general
    ]
    expect("the general bullet names every general node", missing == [], str(missing))
    onward: dict[str, set[str]] = {}
    for edge in g["edges"]:
        onward.setdefault(edge["from"], set()).add(edge["to"])
    cycles: list[list[str]] = []

    def walk(start: str, path: list[str]) -> None:
        for nxt in sorted(onward.get(path[-1], ())):
            if nxt == start:
                cycles.append(path)
            elif nxt not in path and nxt > start:
                walk(start, [*path, nxt])

    for node in sorted(onward):
        walk(node, [node])
    expect("the live graph has cycles to resolve", cycles != [], "")
    off = [c for c in cycles if "dfe-infra" not in c]
    expect("every cycle in the live graph runs through dfe-infra", off == [], str(off))


def test_overview_descriptions_say_what_each_block_holds() -> None:
    """Each block counts its own members and boxes, singular where there is one."""
    g = suite_graph.parse_block_yaml(SAMPLE)
    for block, want in (
        ("services", "The suite has 2 services, in 2 boxes."),
        ("libraries", "The suite has 1 library, in 1 box."),
        ("platform", "The suite has 0 platform members, in 0 boxes."),
    ):
        descr = next(
            ln
            for ln in block_lines(suite_graph.mermaid_overview(g, block))
            if ln.startswith("accDescr: ")
        )
        expect(f"the {block} overview says what it holds", want in descr, descr)


def test_producer_pages_and_the_index() -> None:
    """A producer's page is its note, its diagram and its caption, and nothing else."""
    g = suite_graph.parse_block_yaml(SAMPLE)
    page = "# page\n\n"
    plain = suite_graph.render_site(g, page)
    lib_path = suite_graph.producer_page_path("lib-a")
    expect(
        "the pages are the suite-graph page, the index and one page per producer",
        set(plain) == {suite_graph.DOCS_PAGE, suite_graph.INDEX_PAGE, lib_path},
        str(sorted(plain)),
    )
    written = dict(
        g,
        nodes=dict(
            g["nodes"],
            **{
                "lib-a": dict(
                    g["nodes"]["lib-a"],
                    build_note="A lib-a release moves the range in app-b.",
                    build_caption="The range stops below 2.",
                )
            },
        ),
    )
    link = "[L4 Detail -- Suite overview, libraries](../suite-graph.md#the-members)"
    for label, graph, note, caption in (
        (
            "a node with no build text gets the default sentence and the edge types",
            g,
            "A lib-a release puts 1 consumer in motion.",
            "*Figure 1. L4 Detail -- lib-a build cycle. Potential: `cargo-dep`.* Up: "
            + link,
        ),
        (
            "a node with build text shows it above the diagram and after the types",
            written,
            "A lib-a release moves the range in app-b.",
            "*Figure 1. L4 Detail -- lib-a build cycle. Potential: `cargo-dep`. "
            "The range stops below 2.* Up: " + link,
        ),
    ):
        text = suite_graph.render_site(graph, page)[lib_path]
        lines = text.splitlines()
        begin = lines.index("<!-- suite-graph:begin producer:lib-a -->")
        expect(
            f"{label}: the note is the paragraph above the diagram",
            lines[begin - 2] == note and lines[begin - 1] == "",
            text[:600],
        )
        expect(
            f"{label}: the caption links the suite-graph page and the index",
            any(
                ln.startswith(caption)
                and ln.endswith("and [The suite graph build cycles](README.md).")
                for ln in lines
            ),
            text[-400:],
        )
        expect(
            f"{label}: the page opens on the licence header, a generated notice and an H1",
            lines[0] == "<!--"
            and "File:         docs/suite-graph/lib-a.md" in lines[2]
            and any("Do not edit by hand" in ln for ln in lines[:12])
            and "# lib-a build cycle" in lines[:14],
            text[:600],
        )
        expect(
            f"{label}: the page holds one diagram, filled by merrow",
            text.count("```mermaid") == 1 and "%% merrow:begin" in text,
        )
    for role, overview in (
        ("library", "libraries"),
        ("service", "services"),
        ("content", "platform"),
    ):
        node = dict(g["nodes"]["lib-a"], role=role)
        text = suite_graph.render_site(
            dict(g, nodes=dict(g["nodes"], **{"lib-a": node})), page
        )[lib_path]
        expect(
            f"a {role} producer's caption goes Up to the {overview} overview",
            f"[L4 Detail -- Suite overview, {overview}](" in text,
            text[-300:],
        )
    index = plain[suite_graph.INDEX_PAGE]
    expect(
        "the index links each producer's page with what its release puts in motion",
        "- [lib-a](lib-a.md) puts app-b in motion.\n" in index
        and "# The suite graph build cycles" in index,
        index,
    )
    expect(
        "the index defines each kind a producer's arrows use, from edge_kinds",
        "## Edge kinds" in index and "`cargo-dep` -- range\n" in index,
        index,
    )
    expect(
        "a second render of the rendered pages changes nothing",
        suite_graph.render_site(g, plain[suite_graph.DOCS_PAGE]) == plain,
    )


def test_write_site_writes_what_changed_and_deletes_the_stale() -> None:
    """A page that already matches is left alone, one the graph stopped writing goes, a non-page file stays."""
    with tempfile.TemporaryDirectory(prefix="suite-pages-") as tmp:
        folder = Path(tmp)
        a, b = folder / "a.md", folder / "b.md"
        (folder / "notes.txt").write_text("keep\n", encoding="utf-8", newline="\n")
        for label, pages, want_written, want_removed in (
            ("a first write creates both pages", {a: "a\n", b: "b\n"}, {a, b}, set()),
            ("a second write changes nothing", {a: "a\n", b: "b\n"}, set(), set()),
            ("a changed page is rewritten", {a: "a2\n", b: "b\n"}, {a}, set()),
            ("a page the graph stopped writing is deleted", {a: "a2\n"}, set(), {b}),
        ):
            written, removed = suite_graph.write_site(pages, folder)
            on_disk = {p: p.read_text(encoding="utf-8") for p in folder.glob("*.md")}
            expect(
                label,
                set(written) == want_written
                and set(removed) == want_removed
                and on_disk == pages
                and (folder / "notes.txt").is_file(),
                f"written {written}, removed {removed}, on disk {sorted(on_disk)}",
            )


def test_an_unmatched_marker_is_refused() -> None:
    """A begin marker with no end marker can never be rewritten, so it must not read as in sync."""
    g = suite_graph.parse_block_yaml(SAMPLE)
    for label, page in (
        (
            "no end marker at all",
            "<!-- suite-graph:begin producer:lib-a -->\nstale\nouttro\n",
        ),
        (
            "the end marker names a different block",
            "<!-- suite-graph:begin producer:lib-a -->\nstale\n"
            "<!-- suite-graph:end producer:lib_a -->\n",
        ),
    ):
        expect_raises(
            f"{label} raises and names the block",
            lambda page=page: suite_graph.render_docs(g, page),
            "producer:lib-a",
        )


def test_live_file() -> None:
    g = suite_graph.load()
    problems = suite_graph.validate(g)
    expect("live suite.yaml validates", problems == [], "; ".join(problems))
    expect("live file has a verified date", bool(g.get("verified")))
    try:
        datetime.date.fromisoformat(str(g.get("verified")))
        parsed = True
    except ValueError:
        parsed = False
    expect("the verified date parses as YYYY-MM-DD", parsed, str(g.get("verified")))
    expect(
        "every lane member is a node",
        all(m in g["nodes"] for lane in g["lanes"] for m in lane["members"]),
    )
    expect(
        "the edge-kind vocabulary is the documented ten",
        sorted(g["edge_kinds"]) == EDGE_KIND_NAMES,
        str(sorted(g["edge_kinds"])),
    )
    expect(
        "the runtime-kind vocabulary is separate and declared",
        sorted(g["runtime_kinds"]) == RUNTIME_KIND_NAMES,
        str(sorted(g.get("runtime_kinds", {}))),
    )
    expect(
        "every library node names the package it publishes",
        all(
            "package" in g["nodes"][e["from"]]
            for e in g["edges"]
            if e["kind"] in ("cargo-dep", "python-dep")
        ),
    )


def test_no_version_literal_in_the_live_file() -> None:
    """The rule is about the raw TEXT: a semver token anywhere is a second place to look a pin up."""
    text = suite_graph.SUITE_FILE.read_text(encoding="utf-8", errors="replace")
    verified = str(suite_graph.load().get("verified") or "")
    found = [
        token
        for token in re.findall(r"\b\d+\.\d+\.\d+[A-Za-z0-9.+-]*", text)
        if token != verified
    ]
    expect("no version literal anywhere in the raw file", found == [], str(found[:5]))


def main() -> int:
    with standalone():
        test_reader_shapes()
        test_reader_refuses_what_pyyaml_would_read_differently()
        test_validate_catches_the_obvious()
        test_validate_negative_cases()
        test_queries()
        test_unknown_slice_names_what_exists()
        test_mermaid_and_docs_render()
        test_consumers_with_the_same_arrow_share_one_box()
        test_block_names_and_unknown_blocks()
        test_a_block_leaves_the_house_style_to_merrow()
        test_an_unpartnered_merrow_marker_is_refused()
        test_class_lines_are_the_house_style()
        test_generated_blocks_follow_the_standard()
        test_dfe_stack_check_docs_fails_on_a_missing_producer_page()
        test_live_page_names_every_general_member_and_every_cycle_runs_through_dfe_infra()
        test_overview_descriptions_say_what_each_block_holds()
        test_producer_pages_and_the_index()
        test_write_site_writes_what_changed_and_deletes_the_stale()
        test_live_pages_are_in_sync()
        test_an_unmatched_marker_is_refused()
        test_live_file()
        test_no_version_literal_in_the_live_file()
        return summary()


if __name__ == "__main__":
    raise SystemExit(main())
