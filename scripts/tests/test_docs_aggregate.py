#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_docs_aggregate.py
#  Purpose:      Cover docs-site/scripts/aggregate.py: which stacks and refs it
#                builds, how it rewrites links, what it reports as strays, and real
#                anonymous sparse fetches from local git repositories.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for the docs site's aggregate step.

The fetch and assemble tests build real git repositories under tmp_path and fetch
them over file://, so they need git and no network.

    python3 -m pytest scripts/tests/test_docs_aggregate.py -q
"""

import http.server
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / "docs-site" / "scripts" / "aggregate.py"

spec = importlib.util.spec_from_file_location("docs_aggregate", SCRIPT)
aggregate = importlib.util.module_from_spec(spec)
sys.modules["docs_aggregate"] = aggregate
spec.loader.exec_module(aggregate)

cli_reference = aggregate.cli_reference
place_cli = aggregate._place_cli

Build = aggregate.Build
BuildResult = aggregate.BuildResult
Finding = aggregate.Finding
Member = aggregate.Member
Rule = aggregate.Rule

REPO = "hyperi-io/dfe-infra"
GIT_IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.com")


def git(*args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        env=aggregate.anonymous_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def make_repo(root: Path, repo: str, files: dict[str, str], tag: str) -> str:
    """A repository at root/<repo>.git holding `files`, under an annotated tag. Returns the commit."""
    path = root / f"{repo}.git"
    path.mkdir(parents=True)
    git("init", "-q", "-b", "main", str(path))
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git("-C", str(path), "add", "-A")
    git("-C", str(path), *GIT_IDENTITY, "commit", "-q", "-m", "docs")
    git("-C", str(path), *GIT_IDENTITY, "tag", "-a", tag, "-m", tag)
    git("-C", str(path), "config", "uploadpack.allowFilter", "true")
    git("-C", str(path), "config", "uploadpack.allowAnySHA1InWant", "true")
    return git("-C", str(path), "rev-parse", "HEAD")


def write_tree(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def checkout_files(path: Path) -> list[str]:
    return sorted(
        found.relative_to(path).as_posix()
        for found in path.rglob("*")
        if found.is_file() and ".git" not in found.relative_to(path).parts
    )


@pytest.fixture(autouse=True)
def no_cli_render(monkeypatch: pytest.MonkeyPatch) -> None:
    """assemble never runs docker here. The CLI page has its own tests on place_cli."""
    monkeypatch.setattr(aggregate, "_place_cli", lambda ref, root, dest, findings: None)


@pytest.fixture
def remotes(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "remotes"
    commit = make_repo(
        root,
        "o/app",
        {
            "README.md": "# App\n",
            "docs/README.md": "# App docs\n",
            "docs/guide.md": "# Guide\n\n[readme](../README.md)\n",
            "openapi-spec/openapi.json": "{}\n",
            "openapi/openapi.json": "{}\n",
            "src/main.py": "print('not docs')\n",
        },
        "v1.0.0",
    )
    return root, commit


def load_build_site():
    build_spec = importlib.util.spec_from_file_location(
        "docs_build_site", SCRIPT.with_name("build_site.py")
    )
    build_site = importlib.util.module_from_spec(build_spec)
    build_spec.loader.exec_module(build_site)
    return build_site


# --- which stacks, members and refs -------------------------------------------


def test_only_release_maturity_x_y_z_stacks_count_newest_first() -> None:
    tree = {
        "stacks": {
            "2.2.0-rc.1": {"maturity": "rc", "support": "standard"},
            "2.2.0": {"maturity": "release", "support": "standard"},
            "2.10.0": {"maturity": "release", "support": "eol"},
            "2.9.1": {"maturity": "release", "support": "lts"},
            "2.2.1": {"maturity": "rc", "support": "withdrawn"},
            "2.3.0": {"maturity": "release", "support": "withdrawn"},
            "2.4.0-beta.1": {"maturity": "release", "support": "standard"},
        }
    }
    assert aggregate.released_stacks(tree) == ["2.10.0", "2.9.1", "2.2.0"]


def test_a_versions_file_without_stacks_releases_nothing() -> None:
    assert aggregate.released_stacks({}) == []
    assert aggregate.released_stacks({"stacks": "not a map"}) == []


def test_the_real_versions_file_releases_2_2_0_and_no_candidate() -> None:
    text = (REPO_ROOT / "versions.yaml").read_text(encoding="utf-8")
    released = aggregate.released_stacks(aggregate.yaml_subset.parse(text))
    assert "2.2.0" in released
    # A fix release (X.Y.Z-fix.N) counts, and a candidate (-rc, -alpha, -beta) never does.
    assert [name for name in released if "-" in name and "-fix." not in name] == []
    assert "2.2.2-fix.1" in released


def test_members_follow_the_lanes_and_the_first_lane_wins() -> None:
    graph = {
        "nodes": {
            name: {"repo": f"o/{name}", "classification": "product"} for name in "abcd"
        },
        "lanes": [
            {"name": "one", "members": ["a", "b"]},
            {"name": "two", "members": ["c", "a"]},
            {"name": "three", "members": ["d"]},
        ],
    }
    members = aggregate.ordered_members(graph)
    assert [(m.name, m.repo, m.lane, m.position) for m in members] == [
        ("a", "o/a", "one", 10),
        ("b", "o/b", "one", 11),
        ("c", "o/c", "two", 12),
        ("d", "o/d", "three", 13),
    ]


def test_the_real_suite_lists_every_member_once_through_dfe_stack() -> None:
    graph = aggregate.load_suite()
    names = [member.name for member in aggregate.ordered_members(graph)]
    assert len(names) == len(set(names))
    assert set(names) == set(graph["nodes"])


def test_a_stack_pins_apps_and_content_and_its_own_tag_for_dfe_infra() -> None:
    members = [
        Member("dfe-infra", "o/dfe-infra", "toolchain", 10),
        Member("dfe-engine", "o/dfe-engine", "consumers", 11),
        Member("dfe-docker", "o/dfe-docker", "toolchain", 12),
        Member("dfe-ui", "o/dfe-ui", "consumers", 13),
        Member("scalo-rs", "o/scalo-rs", "libraries", 14),
    ]
    block = {
        "apps": {"dfe-engine": "v1.0.0", "dfe-ui": ""},
        "content": {"dfe-docker": "abc123"},
    }
    assert aggregate.stack_refs("2.2.0", block, members) == {
        "dfe-infra": "2.2.0",
        "dfe-engine": "v1.0.0",
        "dfe-docker": "abc123",
    }


def test_the_real_2_2_0_stack_pins_no_library() -> None:
    text = (REPO_ROOT / "versions.yaml").read_text(encoding="utf-8")
    tree = aggregate.yaml_subset.parse(text)
    members = aggregate.ordered_members(aggregate.load_suite())
    refs = aggregate.stack_refs("2.2.0", tree["stacks"]["2.2.0"], members)
    assert refs["dfe-infra"] == "2.2.0"
    assert refs["dfe-engine"].startswith("v")
    libraries = {m.name for m in members if m.lane == "libraries"} - {"dfe-schemas"}
    assert libraries
    assert not libraries & set(refs)


def test_plan_builds_lists_released_stacks_then_the_preview() -> None:
    tree = {
        "stacks": {
            "2.2.0": {
                "maturity": "release",
                "support": "standard",
                "apps": {"x": "v1"},
            },
            "2.3.0-rc.1": {"maturity": "rc", "support": "standard"},
        }
    }
    members = [Member("x", "o/x", "consumers", 10)]
    builds = aggregate.plan_builds(tree, members, [], True)
    assert [(b.name, b.base_url, b.listed, dict(b.refs)) for b in builds] == [
        ("2.2.0", "/v/2.2.0/", True, {"x": "v1"}),
        ("next", "/next/", False, {"x": "HEAD"}),
    ]


def test_plan_builds_refuses_an_unreleased_stack_and_an_empty_plan() -> None:
    tree = {"stacks": {"2.3.0-rc.1": {"maturity": "rc", "support": "standard"}}}
    members = [Member("x", "o/x", "consumers", 10)]
    with pytest.raises(SystemExit, match=r"not a released stack: 2\.3\.0-rc\.1"):
        aggregate.plan_builds(tree, members, ["2.3.0-rc.1"], False)
    with pytest.raises(SystemExit, match="no released stack"):
        aggregate.plan_builds(tree, members, [], False)


@pytest.mark.parametrize(
    ("stacks", "expected"),
    [
        ([], ["2.2.1"]),
        (["2.2.1"], ["2.2.1"]),
        (["2.2.0"], r"publish\.yaml drops 2\.2\.0"),
        (["2.2.0", "2.2.1"], r"publish\.yaml drops 2\.2\.0"),
    ],
)
def test_a_dropped_stack_is_never_built(
    stacks: list[str], expected: list[str] | str
) -> None:
    release = {"maturity": "release", "support": "standard", "apps": {"x": "v1"}}
    tree = {"stacks": {"2.2.0": release, "2.2.1": release}}
    members = [Member("x", "o/x", "consumers", 10)]
    dropped = frozenset({"2.2.0"})
    if isinstance(expected, str):
        with pytest.raises(SystemExit, match=expected):
            aggregate.plan_builds(tree, members, stacks, False, dropped)
        return
    builds = aggregate.plan_builds(tree, members, stacks, False, dropped)
    assert [build.name for build in builds] == expected


@pytest.mark.parametrize(
    ("docs_refs", "expected"),
    [
        ({}, {}),
        ({"2.2.1": {"x": "abc123"}}, {"x": "abc123"}),
        ({"2.2.0": {"x": "abc123"}}, r"docs_refs names no built stack: 2\.2\.0"),
        ({"9.9.9": {"x": "abc123"}}, r"docs_refs names no built stack: 9\.9\.9"),
    ],
)
def test_a_docs_pin_rides_its_stack_and_names_only_a_built_one(
    docs_refs: dict, expected: dict | str
) -> None:
    release = {"maturity": "release", "support": "standard", "apps": {"x": "v1"}}
    tree = {"stacks": {"2.2.0": release, "2.2.1": release}}
    members = [Member("x", "o/x", "consumers", 10)]
    dropped = frozenset({"2.2.0"})
    if isinstance(expected, str):
        with pytest.raises(SystemExit, match=expected):
            aggregate.plan_builds(tree, members, [], True, dropped, docs_refs)
        return
    builds = aggregate.plan_builds(tree, members, [], True, dropped, docs_refs)
    assert [
        (build.name, dict(build.refs), dict(build.docs_refs)) for build in builds
    ] == [
        ("2.2.1", {"x": "v1"}, expected),
        ("next", {"x": "HEAD"}, {}),
    ]


# --- publish.yaml ------------------------------------------------------------------


def test_the_real_publish_file_names_real_members_and_keeps_the_newest_release() -> (
    None
):
    members = aggregate.ordered_members(aggregate.load_suite())
    text = aggregate.PUBLISH_FILE.read_text(encoding="utf-8")
    policy = aggregate.load_policy(
        aggregate.yaml_subset.parse(text), [member.name for member in members]
    )
    versions = aggregate.yaml_subset.parse((REPO_ROOT / "versions.yaml").read_text())
    builds = aggregate.plan_builds(versions, members, [], False, policy.dropped)
    assert "2.2.0" in policy.dropped
    # `latest` moves in its own PR after the release tags, so it can trail the newest release.
    released = [
        name
        for name in aggregate.released_stacks(versions)
        if name not in policy.dropped
    ]
    assert builds[0].name == released[0]
    assert versions["latest"] in [build.name for build in builds]
    assert policy.mounts == {"dfe-hyperdx": "dfe-ui"}
    assert "docs/testing-cycle.md" in policy.internal_to("dfe-infra")


@pytest.mark.parametrize(
    ("tree", "expected"),
    [
        ({}, aggregate.Policy()),
        (
            {
                "dropped_versions": {"1.0.0": "old"},
                "mount_under": {"b": "a"},
                "internal": {"a": {"x.md": "why", "old/": "why"}},
            },
            aggregate.Policy(
                frozenset({"1.0.0"}),
                {"b": "a"},
                {"a": frozenset({"docs/x.md", "docs/old/"})},
            ),
        ),
        (
            {"internal": {"c": {"all-pages": "a library"}}},
            aggregate.Policy(internal={"c": frozenset({"docs/"})}),
        ),
        ({"mount_under": "a"}, "`mount_under` is not a map"),
        ({"mount_under": {"b": "z"}}, "not both members"),
        ({"mount_under": {"a": "a"}}, "a parent must mount at the top level"),
        ({"mount_under": {"b": "a", "c": "b"}}, "a parent must mount at the top level"),
        ({"internal": {"z": {"x.md": "why"}}}, "internal z: not a member"),
        ({"internal": {"a": "x.md"}}, "internal a: not a member with a map"),
        (
            {"internal": {"a": {"../README.md": "why"}}},
            r"\.\./README\.md is not a path",
        ),
        ({"internal": {"a": {"/etc/x": "why"}}}, "/etc/x is not a path"),
        (
            {"docs_refs": {"2.2.1": {"a": "abc123"}}},
            aggregate.Policy(docs_refs={"2.2.1": {"a": "abc123"}}),
        ),
        ({"docs_refs": {"2.2.1": "abc123"}}, "docs_refs 2.2.1: not a map"),
        (
            {"sidebar_groups": {"G": {"a": "", "c": ""}, "H": {"b": ""}}},
            aggregate.Policy(groups=(("G", ("a", "c")), ("H", ("b",)))),
        ),
        ({"sidebar_groups": {"G": "a"}}, "sidebar_groups G: not a map of members"),
        ({"sidebar_groups": {"G": {}}}, "sidebar_groups G: not a map of members"),
        (
            {"sidebar_groups": {"G": {"z": ""}}},
            "sidebar_groups G z: not a top-level member",
        ),
        (
            {"sidebar_groups": {"G": {"a": ""}, "H": {"a": ""}}},
            "sidebar_groups H a: not a top-level member in one group",
        ),
        (
            {"mount_under": {"b": "a"}, "sidebar_groups": {"G": {"b": ""}}},
            "sidebar_groups G b: not a top-level member",
        ),
        ({"docs_refs": {"2.2.1": {"z": "abc123"}}}, "docs_refs 2.2.1 z: not a member"),
        (
            {"docs_refs": {"2.2.1": {"a": ""}}},
            "docs_refs 2.2.1 a: not a member with a ref",
        ),
    ],
)
def test_load_policy_reads_a_valid_file_and_names_every_problem(
    tree: dict, expected: object
) -> None:
    if isinstance(expected, str):
        with pytest.raises(SystemExit, match=expected):
            aggregate.load_policy(tree, ["a", "b", "c"])
        return
    assert aggregate.load_policy(tree, ["a", "b", "c"]) == expected


def test_the_real_journeys_file_places_every_member_that_publishes() -> None:
    members = [
        member.name for member in aggregate.ordered_members(aggregate.load_suite())
    ]
    policy = aggregate.load_policy(
        aggregate.yaml_subset.parse(aggregate.PUBLISH_FILE.read_text(encoding="utf-8")),
        members,
    )
    journeys = aggregate.load_journeys(
        aggregate.yaml_subset.parse(
            aggregate.JOURNEYS_FILE.read_text(encoding="utf-8")
        ),
        members,
    )
    assert [label for label, _ in journeys.order] == [
        "Evaluate",
        "Deploy",
        "Operate",
        "Reference",
    ]
    whole = {
        name for name in members if policy.internal_to(name) == frozenset({"docs/"})
    }
    assert whole == {
        "factbook-rs",
        "logreducer",
        "vector-vrl",
        "dfe-clickhouse-rs",
    }
    assert policy.latest == {"grippo-rs", "scalo-rs", "scalo-py"}
    assert set(members) - whole <= set(journeys.placement)
    assert aggregate.ROOT_PAGES in journeys.placement
    grouped = {name for _, names in policy.groups for name in names}
    published = set(members) - whole - set(policy.mounts)
    assert published <= grouped, "every published top-level member sits in a group"


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        (["v2.14.9", "v2.14.83", "v2.2.0"], "v2.14.83"),
        (["v0.5.7", "v0.5.10-rc.1", "v0.5.9"], "v0.5.9"),
        (["1.2.3", "v1.2.4"], "v1.2.4"),
        (["v1.0.0-rc.1", "latest", "docs/2.2.2"], None),
        ([], None),
    ],
    ids=["numeric-not-lexical", "rc-ruled-out", "bare-and-v", "none-release", "empty"],
)
def test_newest_release_tag_takes_the_highest_release(
    tags: list[str], expected: str | None
) -> None:
    assert aggregate.newest_release_tag(tags) == expected


def test_a_newest_tag_fills_a_listed_build_and_never_beats_a_stack_pin() -> None:
    listed = aggregate.Build("2.2.5", "/v/2.2.5/", True, {"culvert": "v2.1.33"})
    preview = aggregate.Build("next", "/next/", False, {"scalo-rs": "HEAD"})
    latest = {"scalo-rs": "v2.14.83", "culvert": "v9.9.9"}
    got = aggregate.with_latest([listed, preview], latest)
    assert got[0].refs == {"scalo-rs": "v2.14.83", "culvert": "v2.1.33"}
    assert got[1] == preview


@pytest.mark.parametrize(
    ("tree", "expected"),
    [
        ({"latest_release": {"a": ""}}, aggregate.Policy(latest=frozenset({"a"}))),
        ({"latest_release": {"z": ""}}, "latest_release z: not a member"),
        ({"latest_release": "a"}, "`latest_release` is not a map"),
    ],
)
def test_load_policy_reads_latest_release(tree: dict, expected: object) -> None:
    if isinstance(expected, str):
        with pytest.raises(SystemExit, match=expected):
            aggregate.load_policy(tree, ["a", "b"])
        return
    assert aggregate.load_policy(tree, ["a", "b"]) == expected


def test_grouped_members_follow_their_group_and_the_rest_keep_lane_order() -> None:
    members = [
        Member("dfe-infra", "o/dfe-infra", "toolchain", 10),
        Member("dfe-engine", "o/dfe-engine", "consumers", 11),
        Member("dfe-docker", "o/dfe-docker", "toolchain", 12),
        Member("dfe-ui", "o/dfe-ui", "consumers", 13),
        Member("scalo-rs", "o/scalo-rs", "libraries", 14),
    ]
    groups = (("Control plane", ("dfe-ui", "dfe-engine")), ("Infra", ("dfe-docker",)))
    got = aggregate.grouped_members(members, groups)
    assert [(m.name, m.group, m.position) for m in got] == [
        ("dfe-ui", "Control plane", 10),
        ("dfe-engine", "Control plane", 11),
        ("dfe-docker", "Infra", 12),
        ("dfe-infra", "", 13),
        ("scalo-rs", "", 14),
    ]
    assert aggregate.grouped_members(members, ()) == members


@pytest.mark.parametrize(
    ("group", "props"), [("Data plane", {"group": "Data plane"}), ("", {})]
)
def test_a_grouped_members_category_names_its_group(group: str, props: dict) -> None:
    member = Member("dfe-loader", "o/dfe-loader", "consumers", 11, group=group)
    got = aggregate.category(member, ref="v1.0.0")
    assert got["customProps"] == {"lane": "consumers", "ref": "v1.0.0", **props}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_components_nest_under_their_groups_in_first_appearance_order() -> None:
    def cat(label: str, group: str) -> dict:
        props = {"group": group} if group else {}
        return {"type": "category", "label": label, "customProps": props, "items": []}

    items = [
        cat("dfe-infra", "Infra"),
        cat("dfe-engine", "Control"),
        cat("dfe-docker", "Infra"),
        cat("loose", ""),
    ]
    script = (
        "const {groupComponents} = require(process.argv[1]);"
        "const out = groupComponents(JSON.parse(process.argv[2]));"
        "process.stdout.write(JSON.stringify(out));"
    )
    done = subprocess.run(
        [
            "node",
            "-e",
            script,
            str(REPO_ROOT / "docs-site" / "sidebar-journeys.js"),
            json.dumps(items),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    got = json.loads(done.stdout)
    assert [(c["label"], [i["label"] for i in c["items"]]) for c in got] == [
        ("Infra", ["dfe-infra", "dfe-docker"]),
        ("Control", ["dfe-engine"]),
        ("loose", []),
    ]


SIDEBAR = {"J": {"S": "", "T": ""}, "K": {"U": ""}}


@pytest.mark.parametrize(
    ("placement", "expected"),
    [
        (
            {"a": {"default": "J / S", "x/": "K / U", "x/y.md": "J / T", "top.md": ""}},
            {"a": {"default": "J / S", "x/": "K / U", "x/y.md": "J / T", "top.md": ""}},
        ),
        ({"z": {"default": "J / S"}}, "placement z: not a member"),
        ({"a": "J / S"}, "placement a: not a member with a map"),
        ({"a": {"x.md": "J / S"}}, "placement a: no `default`"),
        ({"a": {"default": "J / U"}}, "'J / U' is no journey and section"),
        ({"a": {"default": "J/S"}}, "'J/S' is no journey and section"),
    ],
)
def test_load_journeys_reads_a_valid_file_and_names_every_problem(
    placement: dict, expected: dict | str
) -> None:
    tree = {"sidebar": SIDEBAR, "placement": placement}
    if isinstance(expected, str):
        with pytest.raises(SystemExit, match=expected):
            aggregate.load_journeys(tree, ["a", "b"])
        return
    journeys = aggregate.load_journeys(tree, ["a", "b"])
    assert journeys.order == (("J", ("S", "T")), ("K", ("U",)))
    assert journeys.placement == expected
    assert journeys.manifest() == [
        {"label": "J", "sections": ["S", "T"]},
        {"label": "K", "sections": ["U"]},
    ]


@pytest.mark.parametrize(
    ("member", "prefix", "expected"),
    [
        (
            "a",
            "dfe-ui/a",
            {
                "dfe-ui/a/": "J / S",
                "dfe-ui/a/x/": "K / U",
                "dfe-ui/a/x/y": "J / T",
                "dfe-ui/a/top": "",
            },
        ),
        ("content-root", "", {"": "J / S", "README": ""}),
        ("b", "b", "b publishes and has no placement"),
    ],
)
def test_placements_are_keyed_by_doc_id_under_the_member_mount(
    member: str, prefix: str, expected: dict | str
) -> None:
    journeys = aggregate.Journeys(
        (("J", ("S", "T")), ("K", ("U",))),
        {
            "a": {"default": "J / S", "x/": "K / U", "x/y.md": "J / T", "top.md": ""},
            "content-root": {"default": "J / S", "README.md": ""},
        },
    )
    if isinstance(expected, str):
        with pytest.raises(SystemExit, match=expected):
            journeys.keys_for(member, prefix)
        return
    assert journeys.keys_for(member, prefix) == expected


# --- links ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("https://example.com/x", "https://example.com/x"),
        ("mailto:sales@example.com", "mailto:sales@example.com"),
        ("#anchor", "#anchor"),
        ("aws.md", "aws.md"),
        ("../architecture.md#sources", "../architecture.md#sources"),
        ("/docs/architecture.md", "../architecture.md"),
        ("/docs/kafka/", "../kafka/"),
        ("../../README.md", f"https://github.com/{REPO}/blob/2.2.0/README.md"),
        (
            "../../scripts/dfe-stack#L10",
            f"https://github.com/{REPO}/blob/2.2.0/scripts/dfe-stack#L10",
        ),
        ("../../helm/charts/", f"https://github.com/{REPO}/tree/2.2.0/helm/charts"),
        ("../../", f"https://github.com/{REPO}/tree/2.2.0"),
        ("/versions.yaml", f"https://github.com/{REPO}/blob/2.2.0/versions.yaml"),
        (
            "../../assets/flow.PNG",
            f"https://raw.githubusercontent.com/{REPO}/2.2.0/assets/flow.PNG",
        ),
        (
            "../plans/next.md",
            f"https://github.com/{REPO}/blob/2.2.0/docs/plans/next.md",
        ),
        ("<../../README.md>", f"<https://github.com/{REPO}/blob/2.2.0/README.md>"),
        (
            "../../a.md?plain=1#x",
            f"https://github.com/{REPO}/blob/2.2.0/a.md?plain=1#x",
        ),
    ],
)
def test_a_link_that_leaves_docs_points_at_github_at_the_ref(
    target: str, expected: str
) -> None:
    assert aggregate.relink(
        target, doc_dir="docs/deployment", repo=REPO, ref="2.2.0"
    ) == (
        expected,
        False,
    )


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (
            "../testing-cycle.md#msk",
            f"https://github.com/{REPO}/blob/2.2.1/docs/testing-cycle.md#msk",
        ),
        (
            "../archive/old.md",
            f"https://github.com/{REPO}/blob/2.2.1/docs/archive/old.md",
        ),
        ("../archive/", f"https://github.com/{REPO}/tree/2.2.1/docs/archive"),
        (
            "../archive/flow.png",
            f"https://raw.githubusercontent.com/{REPO}/2.2.1/docs/archive/flow.png",
        ),
        (
            "/docs/testing-cycle.md",
            f"https://github.com/{REPO}/blob/2.2.1/docs/testing-cycle.md",
        ),
        ("../archived.md", "../archived.md"),
        ("aws.md", "aws.md"),
        ("../pipeline/", f"https://github.com/{REPO}/tree/2.2.1/docs/pipeline"),
        ("../pipeline/routing.md", "../pipeline/routing.md"),
        (
            "../pipeline/README.md",
            f"https://github.com/{REPO}/blob/2.2.1/docs/pipeline/README.md",
        ),
    ],
)
def test_a_link_to_an_internal_page_points_at_github(
    target: str, expected: str
) -> None:
    internal = frozenset(
        {"docs/testing-cycle.md", "docs/archive/", "docs/pipeline/README.md"}
    )
    relinked = aggregate.relink(
        target, doc_dir="docs/deployment", repo=REPO, ref="2.2.1", internal=internal
    )
    assert relinked == (expected, False)


@pytest.mark.parametrize(
    ("repo_path", "expected"),
    [
        ("docs/testing-cycle.md", True),
        ("docs/TESTING-CYCLE.md", True),
        ("docs/Archive/Old.md", True),
        ("docs/archive/", True),
        ("docs/testing-cycle-notes.md", False),
        ("docs/deployment/aws.md", False),
        ("docs/AUTOSCALING.md", False),
    ],
)
def test_an_internal_key_matches_either_case_of_the_file(
    repo_path: str, expected: bool
) -> None:
    internal = frozenset({"docs/testing-cycle.md", "docs/archive/"})
    assert aggregate.is_internal(repo_path, internal) is expected


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("doc_id", "expected"),
    [
        ("dfe-infra/autoscaling", "Operate / Scaling"),
        ("dfe-infra/AUTOSCALING", "Operate / Scaling"),
        ("dfe-infra/Deployment/AWS", "Deploy / AWS"),
        ("dfe-infra/other", "Deploy / Default"),
    ],
)
def test_a_placement_key_places_both_spellings_of_a_page(
    doc_id: str, expected: str
) -> None:
    placements = {
        "dfe-infra/": "Deploy / Default",
        "dfe-infra/autoscaling": "Operate / Scaling",
        "dfe-infra/deployment/": "Deploy / AWS",
    }
    script = (
        "const {placeOf} = require(process.argv[1]);"
        "process.stdout.write(placeOf(process.argv[2], JSON.parse(process.argv[3])));"
    )
    done = subprocess.run(
        [
            "node",
            "-e",
            script,
            str(REPO_ROOT / "docs-site" / "sidebar-journeys.js"),
            doc_id,
            json.dumps(placements),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert done.stdout == expected


@pytest.mark.parametrize(
    ("doc_dir", "target", "mount", "expected"),
    [
        (
            "docs",
            "../docs-site/content-root/coming-from.md#sources-join",
            "dfe-infra",
            "../coming-from.md#sources-join",
        ),
        (
            "docs/deployment",
            "../../docs-site/content-root/coming-from.md",
            "dfe-infra",
            "../../coming-from.md",
        ),
        (
            "docs",
            "../docs-site/content-root/quickstart/aws.md",
            "dfe-infra",
            "../quickstart/aws.md",
        ),
        (
            "docs",
            "../docs-site/content-root/coming-from.md",
            "",
            f"https://github.com/{REPO}/blob/2.2.0/docs-site/content-root/coming-from.md",
        ),
        (
            "docs",
            "../docs-site/README.md",
            "dfe-infra",
            f"https://github.com/{REPO}/blob/2.2.0/docs-site/README.md",
        ),
    ],
)
def test_a_link_to_the_sites_own_pages_stays_on_the_site(
    doc_dir: str, target: str, mount: str, expected: str
) -> None:
    assert aggregate.relink(
        target, doc_dir=doc_dir, repo=REPO, ref="2.2.0", mount=mount
    ) == (
        expected,
        False,
    )


def test_a_link_out_of_the_repository_is_left_and_flagged() -> None:
    assert aggregate.relink(
        "../../../other/x.md", doc_dir="docs/deployment", repo=REPO, ref="2.2.0"
    ) == ("../../../other/x.md", True)


def test_links_inside_code_stay_as_written() -> None:
    text = (
        "See [the chart](../../helm/charts/x/values.yaml) and [aws](aws.md).\n"
        "Code `[not](../../README.md)` stays.\n"
        "```bash\n"
        "echo [x](../../README.md)\n"
        "```\n"
        "~~~~\n"
        "[x](../../README.md)\n"
        "~~~\n"
        "[still code](../../README.md)\n"
        "~~~~\n"
        '<img src="../../logo.svg"> <a href="../../LICENSE">licence</a>\n'
        "[ref]: ../../CONTRIBUTING.md\n"
        "[out](../../../elsewhere.md)\n"
    )
    new, escaped = aggregate.rewrite_links(
        text, doc_path="docs/deployment/page.md", repo=REPO, ref="v1"
    )
    lines = new.splitlines()
    blob = f"https://github.com/{REPO}/blob/v1"
    assert (
        lines[0]
        == f"See [the chart]({blob}/helm/charts/x/values.yaml) and [aws](aws.md)."
    )
    assert lines[1] == "Code `[not](../../README.md)` stays."
    assert lines[3] == "echo [x](../../README.md)"
    assert lines[6] == "[x](../../README.md)"
    assert lines[8] == "[still code](../../README.md)"
    raw = f"https://raw.githubusercontent.com/{REPO}/v1"
    assert (
        lines[10] == f'<img src="{raw}/logo.svg"> <a href="{blob}/LICENSE">licence</a>'
    )
    assert lines[11] == f"[ref]: {blob}/CONTRIBUTING.md"
    assert lines[12] == "[out](../../../elsewhere.md)"
    assert escaped == ["../../../elsewhere.md"]


def test_mdx_specials_become_references_in_prose_and_stay_in_code() -> None:
    text = (
        "Poll GET /syncs/{task_id} for <name>, in <1ms, `{kept}` in code, \\{already.\n"
        "```json\n"
        '{"id": 1}\n'
        "```\n"
    )
    assert aggregate.mdx_safe(text) == (
        "Poll GET /syncs/&#123;task_id&#125; for &lt;name>, in <1ms, `{kept}` in code,"
        " \\{already.\n"
        "```json\n"
        '{"id": 1}\n'
        "```\n"
    )


def test_only_spec_descriptions_are_escaped() -> None:
    spec = {
        "info": {"title": "API {v}", "description": "See {x}."},
        "paths": {
            "/items/{id}": {
                "get": {
                    "summary": "Get {id}",
                    "description": "Returns {id}.",
                    "parameters": [{"name": "id", "description": "The {id}."}],
                }
            }
        },
        "components": {
            "schemas": {"Item": {"properties": {"description": {"type": "string"}}}}
        },
    }
    safe = aggregate.mdx_safe_spec(spec)
    operation = safe["paths"]["/items/{id}"]["get"]
    assert safe["info"] == {"title": "API {v}", "description": "See &#123;x&#125;."}
    assert operation["summary"] == "Get {id}"
    assert operation["description"] == "Returns &#123;id&#125;."
    assert operation["parameters"][0]["description"] == "The &#123;id&#125;."
    assert safe["components"] == spec["components"]


def test_leading_header_comments_go_so_the_h1_titles_the_page() -> None:
    header = "<!--\nProject: x\nFile: docs/a.md\n-->\n\n<!-- second -->\n# Title\n\nBody <!-- kept -->\n"
    dropped = aggregate.drop_leading_comments(header)
    assert dropped == "\n" * 6 + "# Title\n\nBody <!-- kept -->\n"
    assert dropped.splitlines().index("# Title") == header.splitlines().index("# Title")
    front = "---\nsidebar_position: 2\n---\n<!-- header -->\n# Title\n"
    assert (
        aggregate.drop_leading_comments(front)
        == "---\nsidebar_position: 2\n---\n\n# Title\n"
    )


def test_a_page_without_a_leading_comment_is_unchanged() -> None:
    for text in (
        "# Title\n<!-- later -->\n",
        "Intro\n\n<!-- later -->\n",
        "<!-- never closed\n# T\n",
    ):
        assert aggregate.drop_leading_comments(text) == text


# --- strays and copying ----------------------------------------------------------


def test_every_departure_from_the_standard_is_reported(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    write_tree(
        docs,
        {
            "UPPER-CASE.md": "#",
            "snake_name.md": "#",
            "DESIGN.md": "#",
            "notes.txt": "x",
            "good-page.md": "#",
            "image.png": "x",
            "sub/index.md": "#",
            "deep/page.md": "#",
            "ok/README.md": "#",
            "ok/fine.md": "#",
            "plans/wip.md": "#",
            ".hidden/x.md": "#",
        },
    )
    (tmp_path / "secret.txt").write_text("x", encoding="utf-8")
    (docs / "linked.md").symlink_to(tmp_path / "secret.txt")
    found = {(f.path, f.rule) for f in aggregate.find_strays(docs, "m")}
    assert found == {
        ("docs/", Rule.LANDING),
        ("docs/UPPER-CASE.md", Rule.CASE),
        ("docs/snake_name.md", Rule.UNDERSCORE),
        ("docs/DESIGN.md", Rule.BANNED),
        ("docs/notes.txt", Rule.NOT_MARKDOWN),
        ("docs/sub/index.md", Rule.INDEX_LANDING),
        ("docs/deep/", Rule.LANDING),
        ("docs/plans/", Rule.WORKING),
        ("docs/linked.md", Rule.SYMLINK),
    }


def test_a_tree_that_follows_the_standard_reports_nothing(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    write_tree(
        docs,
        {
            "README.md": "#",
            "getting-started.md": "#",
            "guide/README.md": "#",
            "guide/deploy.md": "#",
            "guide/flow.svg": "<svg/>",
        },
    )
    assert aggregate.find_strays(docs, "m") == []


def test_copying_skips_links_working_dirs_and_dotfiles(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    write_tree(
        docs,
        {
            "README.md": "# M\n\n[main](../src/main.py)\n"
            '<a name="run"></a>Run it, not `<a name="code">`.\n',
            "img/flow.png": "png",
            "plans/wip.md": "# wip\n",
            ".private/x.md": "# x\n",
        },
    )
    outside = tmp_path / "outside"
    write_tree(outside, {"x.md": "# outside\n", "secret.txt": "secret"})
    (docs / "leak.md").symlink_to(outside / "secret.txt")
    (docs / "linked-dir").symlink_to(outside, target_is_directory=True)
    dest = tmp_path / "out"
    member = Member("m", "o/m", "consumers", 10)
    findings = aggregate.copy_docs(docs, dest, member=member, ref="v2")
    assert checkout_files(dest) == ["README.md", "img/flow.png"]
    assert (
        "(https://github.com/o/m/blob/v2/src/main.py)"
        in (dest / "README.md").read_text()
    )
    assert (
        '<a id="run"></a>Run it, not `<a name="code">`.'
        in (dest / "README.md").read_text()
    )
    assert findings == []


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        ("layers.md#record-layers", "layers.md"),
        ("<layers.md#record-layers>", "<layers.md>"),
        ("/docs/layers.md?plain=1#record-layers", "layers.md?plain=1"),
        ("layers.md#reading-one", "layers.md#reading-one"),
    ],
)
def test_a_link_to_a_pages_title_goes_to_the_page(
    tmp_path: Path, link: str, expected: str
) -> None:
    docs = tmp_path / "docs"
    write_tree(
        docs,
        {
            "README.md": f"# M\n\n[layers]({link})\n",
            "layers.md": "# Record `layers`\n\n## Reading one\n",
        },
    )
    dest = tmp_path / "out"
    member = Member("m", "o/m", "consumers", 10)
    assert aggregate.copy_docs(docs, dest, member=member, ref="v2") == []
    assert f"[layers]({expected})" in (dest / "README.md").read_text()


def test_copying_leaves_internal_pages_and_directories_out(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    write_tree(
        docs,
        {
            "README.md": "# M\n\n[cycle](testing-cycle.md) [old](archive/x.md)\n"
            "[bare](moves/) [named](moves) [gone](moves/README.md) "
            "[move](moves/1.md) [read](kafka/) [index](tls/)\n",
            "moves/1.md": "# 1\n",
            "kafka/README.md": "# K\n",
            "tls/index.md": "# T\n",
            "testing-cycle.md": "# cycle\n",
            "archive/x.md": "# x\n",
            "archive/flow.png": "png",
            "archived.md": "# kept\n",
        },
    )
    dest = tmp_path / "out"
    internal = frozenset({"docs/testing-cycle.md", "docs/archive/"})
    member = Member("m", "o/m", "consumers", 10)
    aggregate.copy_docs(docs, dest, member=member, ref="v2", internal=internal)
    assert checkout_files(dest) == [
        "README.md",
        "archived.md",
        "kafka/README.md",
        "moves/1.md",
        "tls/index.md",
    ]
    text = (dest / "README.md").read_text()
    assert "(https://github.com/o/m/blob/v2/docs/testing-cycle.md)" in text
    assert "(https://github.com/o/m/blob/v2/docs/archive/x.md)" in text
    # A directory with no landing page has nothing on the site to open.
    assert "[bare](https://github.com/o/m/tree/v2/docs/moves)" in text
    assert "[named](https://github.com/o/m/tree/v2/docs/moves)" in text
    # A page that isn't there stays a broken link, which fails the build.
    assert "[gone](moves/README.md)" in text
    assert "[move](moves/1.md) [read](kafka/) [index](tls/)" in text


@pytest.mark.parametrize(
    ("members", "expected"),
    [
        ({"member"}, ["README.md", "quick/a.md"]),
        ({"quick"}, "collide with members: quick"),
    ],
)
def test_the_root_pages_leave_editor_files_behind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    members: set[str],
    expected: list[str] | str,
) -> None:
    source = tmp_path / "content-root"
    write_tree(
        source,
        {
            "README.md": "# O\n",
            "VOICE.md": "# V\n",
            "quick/a.md": "# A\n",
            "quick/VOICE.md": "#",
        },
    )
    monkeypatch.setattr(aggregate, "CONTENT_ROOT", source)
    root = tmp_path / "build"
    root.mkdir()
    if isinstance(expected, str):
        with pytest.raises(SystemExit, match=expected):
            aggregate.copy_root(root, members)
        return
    aggregate.copy_root(root, members)
    assert checkout_files(root) == expected


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        pytest.param("../m/OPERATIONS.md", "../m/operations.md", id="renamed-lower"),
        pytest.param(
            "../m/ops/Guide.md#run", "../m/ops/guide.md#run", id="dir-and-fragment"
        ),
        pytest.param(
            "<../M/operations.md>", "<../m/operations.md>", id="bracketed-member"
        ),
        pytest.param("../m/ops/README.md", "../m/ops/index.md", id="landing-renamed"),
        pytest.param(
            "../m/README.md/x.md", "../m/README.md/x.md", id="landing-mid-path-left"
        ),
        pytest.param("../m/operations.md", "../m/operations.md", id="already-right"),
        pytest.param("../m/missing.md", "../m/missing.md", id="no-match-left"),
        pytest.param(
            "../lib/core/moved.md#x",
            "https://github.com/o/lib/blob/HEAD/docs/core/moved.md#x",
            id="library-page-moved",
        ),
        pytest.param("../lib/kept.md", "../lib/kept.md", id="library-page-kept"),
        pytest.param("../../outside.md", "../../outside.md", id="escapes-build"),
        pytest.param("https://x.io/A.md", "https://x.io/A.md", id="external"),
    ],
)
def test_root_page_links_take_the_builds_spelling(
    tmp_path: Path, link: str, expected: str
) -> None:
    root = tmp_path / "build"
    write_tree(
        root,
        {
            "m/operations.md": "#",
            "m/ops/guide.md": "#",
            "m/ops/index.md": "#",
            "lib/kept.md": "#",
        },
    )
    text = f"See [it]({link}) and `[code]({link})`.\n"
    out = aggregate.match_case(
        text, page="operate/day.md", root=root, libraries={"lib": "o/lib"}
    )
    assert out == f"See [it]({expected}) and `[code]({link})`.\n"


def test_the_preview_copies_saved_pages_and_removes_deleted_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview_spec = importlib.util.spec_from_file_location(
        "docs_preview", SCRIPT.with_name("preview.py")
    )
    preview = importlib.util.module_from_spec(preview_spec)
    preview_spec.loader.exec_module(preview)
    source = tmp_path / "content-root"
    write_tree(
        source, {"README.md": "# O\n", "VOICE.md": "# V\n", "quick/a.md": "# A\n"}
    )
    monkeypatch.setattr(preview.aggregate, "CONTENT_ROOT", source)
    build = tmp_path / "build"
    seen = preview.sync(build, {})
    assert checkout_files(build) == ["README.md", "quick/a.md"]
    (source / "quick" / "a.md").write_text("# A2\n", encoding="utf-8")
    os.utime(
        source / "quick" / "a.md", (seen["quick/a.md"] + 5, seen["quick/a.md"] + 5)
    )
    (source / "README.md").unlink()
    seen = preview.sync(build, seen)
    assert checkout_files(build) == ["quick/a.md"]
    assert (build / "quick" / "a.md").read_text() == "# A2\n"
    assert set(seen) == {"quick/a.md"}


def test_prepare_out_refuses_a_directory_it_did_not_write(tmp_path: Path) -> None:
    (tmp_path / "keep.txt").write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit, match="refusing to clear"):
        aggregate.prepare_out(tmp_path)
    assert (tmp_path / "keep.txt").is_file()


def test_prepare_out_clears_its_own_output(tmp_path: Path) -> None:
    out = tmp_path / "content"
    write_tree(out, {"site.json": "{}", "old/page.md": "#"})
    aggregate.prepare_out(out)
    assert list(out.iterdir()) == []


# --- fetching ---------------------------------------------------------------------


def test_a_tag_fetch_checks_out_docs_and_the_spec_at_the_tagged_commit(
    remotes: tuple[Path, str], tmp_path: Path
) -> None:
    root, commit = remotes
    checkout = aggregate.Fetcher(tmp_path / "work", f"file://{root}").fetch(
        "o/app", "v1.0.0"
    )
    assert checkout.commit == commit
    assert checkout_files(checkout.path) == [
        "docs/README.md",
        "docs/guide.md",
        "openapi-spec/openapi.json",
        "openapi/openapi.json",
    ]


def test_a_commit_pin_and_head_fetch_the_same_commit(
    remotes: tuple[Path, str], tmp_path: Path
) -> None:
    root, commit = remotes
    fetcher = aggregate.Fetcher(tmp_path / "work", f"file://{root}")
    assert fetcher.fetch("o/app", commit).commit == commit
    assert fetcher.fetch("o/app", "HEAD").commit == commit


def test_a_tag_checkout_is_reused_on_the_next_run(
    remotes: tuple[Path, str], tmp_path: Path
) -> None:
    root, commit = remotes
    work = tmp_path / "work"
    first = aggregate.Fetcher(work, f"file://{root}").fetch("o/app", "v1.0.0")
    (root / "o" / "app.git").rename(root / "o" / "gone.git")
    again = aggregate.Fetcher(work, f"file://{root}").fetch("o/app", "v1.0.0")
    assert again == first
    assert again.commit == commit


def test_a_missing_ref_is_a_fetch_error_and_not_a_refusal(
    remotes: tuple[Path, str], tmp_path: Path
) -> None:
    root, _ = remotes
    fetcher = aggregate.Fetcher(tmp_path / "work", f"file://{root}")
    with pytest.raises(aggregate.FetchError) as caught:
        fetcher.fetch("o/app", "v9.9.9")
    assert not isinstance(caught.value, aggregate.RefusedError)


TIMED_OUT = (
    "fatal: unable to access 'https://github.com/o/app.git/': "
    "Connection timed out after 300037 milliseconds"
)
NO_REF = "fatal: couldn't find remote ref v9.9.9"
NOT_FOUND = "remote: Repository not found.\nfatal: Authentication failed"


@pytest.mark.parametrize(
    ("fetch_stderr", "outcome", "error", "fetches"),
    [
        ([TIMED_OUT, ""], "ok", None, 2),
        ([TIMED_OUT, TIMED_OUT, ""], "ok", None, 3),
        (
            [TIMED_OUT] * 3,
            "fails",
            aggregate.TransientError,
            3,
        ),
        (
            ["fatal: unable to access: The requested URL returned error: 503"] * 3,
            "fails",
            aggregate.TransientError,
            3,
        ),
        (
            ["error: RPC failed; curl 56 Connection reset by peer"] * 3,
            "fails",
            aggregate.TransientError,
            3,
        ),
        (["timed out after 120 s"] * 3, "fails", aggregate.TransientError, 3),
        ([NOT_FOUND], "fails", aggregate.RefusedError, 1),
        ([NO_REF], "fails", aggregate.FetchError, 1),
        (
            ["fatal: unable to access: The requested URL returned error: 404"],
            "fails",
            aggregate.FetchError,
            1,
        ),
    ],
    ids=[
        "timeout-then-ok",
        "two-timeouts-then-ok",
        "timeout-every-attempt",
        "http-503-every-attempt",
        "reset-every-attempt",
        "killed-at-the-cap-every-attempt",
        "refused-is-not-retried",
        "missing-ref-is-not-retried",
        "http-404-is-not-retried",
    ],
)
def test_a_transient_fetch_failure_is_retried_and_a_real_one_is_not(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fetch_stderr: list[str],
    outcome: str,
    error: type[Exception] | None,
    fetches: int,
) -> None:
    monkeypatch.setattr(aggregate, "RETRY_BACKOFF", (0.0, 0.0))
    scripted = list(fetch_stderr)
    seen: list[str] = []

    def run(cmd: list[str], env: object = None, timeout: float | None = None):
        verb = cmd[3] if cmd[1] == "-C" else cmd[1]
        seen.append(verb)
        if verb == "init":
            Path(cmd[-1]).mkdir(parents=True)
        if verb == "fetch":
            assert timeout == aggregate.GIT_NETWORK_TIMEOUT
            stderr = scripted.pop(0)
            return subprocess.CompletedProcess(cmd, 1 if stderr else 0, "", stderr)
        out = "a" * 40 + "\n" if verb == "rev-parse" else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(aggregate, "_run", run)
    fetcher = aggregate.Fetcher(tmp_path / "work", "https://example.invalid")
    if error is None:
        assert fetcher.fetch("o/app", "v1.0.0").commit == "a" * 40
    else:
        with pytest.raises(error) as caught:
            fetcher.fetch("o/app", "v9.9.9")
        assert type(caught.value) is error
        assert fetch_stderr[-1].split("\n")[-1] in str(caught.value)
    assert seen.count("fetch") == fetches
    assert seen.count("init") == fetches


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ([TIMED_OUT, ""], ({"lib": "v2.0.0"}, [])),
        ([NOT_FOUND], ({}, ["lib"])),
        ([TIMED_OUT] * 3, aggregate.TransientError),
    ],
    ids=["timeout-then-ok", "refused", "timeout-every-attempt"],
)
def test_a_library_tag_lookup_fails_the_way_a_fetch_does(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stderr: list[str],
    expected: tuple | type[Exception],
) -> None:
    monkeypatch.setattr(aggregate, "RETRY_BACKOFF", (0.0, 0.0))
    scripted = list(stderr)

    def run(cmd: list[str], env: object = None, timeout: float | None = None):
        said = scripted.pop(0)
        tags = "a\trefs/tags/v1.9.0\na\trefs/tags/v2.0.0\n"
        return subprocess.CompletedProcess(cmd, 1 if said else 0, tags, said)

    monkeypatch.setattr(aggregate, "_run", run)
    libraries = [Member("lib", "o/lib", "producers", 10)]
    fetcher = aggregate.Fetcher(tmp_path, "https://example.invalid")
    if isinstance(expected, tuple):
        assert aggregate.newest_tags(fetcher, libraries) == expected
    else:
        with pytest.raises(expected):
            aggregate.newest_tags(fetcher, libraries)
    assert scripted == []


def test_a_local_library_is_read_without_its_remote(tmp_path: Path) -> None:
    fetcher = aggregate.Fetcher(
        tmp_path, "https://example.invalid", {"o/lib": tmp_path}
    )
    assert fetcher.newest_release("o/lib") == aggregate.HEAD


def test_a_second_tree_reads_the_libraries_at_the_first_ones_tags(
    tmp_path: Path,
) -> None:
    """A library tagged between the two would read as this pull request's findings."""
    lib, app = {"name": "lib", "ref": "v2.0.0"}, {"name": "app", "ref": "v1.0.0"}
    site = {
        "builds": [
            {"name": "2.2.1", "listed": True, "members": [lib, app]},
            {"name": "next", "listed": False, "members": [{**lib, "ref": "c" * 40}]},
        ]
    }
    site_file = tmp_path / "site.json"
    site_file.write_text(json.dumps(site), encoding="utf-8")
    recorded = aggregate.recorded_tags(site_file, ["lib", "untagged"])
    assert recorded == {"lib": "v2.0.0"}


def test_a_git_call_past_its_cap_is_killed_and_reports_a_timeout() -> None:
    done = aggregate._run(
        [sys.executable, "-c", "import time; time.sleep(60)"], timeout=1
    )
    assert done.returncode == 124
    assert aggregate.TRANSIENT.search(done.stderr)


def test_a_global_git_config_cannot_redirect_the_fetch(
    remotes: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, commit = remotes
    home = tmp_path / "home"
    home.mkdir()
    rewrite = f'[url "file:///nowhere/"]\n\tinsteadOf = file://{root}/\n'
    (home / ".gitconfig").write_text(rewrite, encoding="utf-8")
    plain = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    plain |= {"HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
    plain.pop("XDG_CONFIG_HOME", None)
    control = subprocess.run(
        ["git", "ls-remote", f"file://{root}/o/app.git"],
        env=plain,
        capture_output=True,
        check=False,
    )
    assert control.returncode != 0, "the rewrite should defeat an ordinary git"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    fetcher = aggregate.Fetcher(tmp_path / "work", f"file://{root}")
    assert fetcher.fetch("o/app", "v1.0.0").commit == commit


# --- one build, end to end ----------------------------------------------------------


@pytest.mark.parametrize("spec_path", aggregate.SPEC_FILES)
def test_assemble_lays_out_a_build(
    remotes: tuple[Path, str], tmp_path: Path, spec_path: str
) -> None:
    root, _ = remotes
    make_repo(
        root,
        "o/dfe-engine",
        {
            "docs/architecture.md": "# Arch\n\n[root](../README.md)\n",
            spec_path: json.dumps(
                {"openapi": "3.1.0", "info": {"description": "Poll GET /tasks/{id}."}}
            ),
        },
        "v2.0.0",
    )
    make_repo(
        root, "o/fork", {"docs/README.md": "#", "docs/UPSTREAM_NAME.md": "#"}, "v3.0.0"
    )
    make_repo(root, "o/own", {"docs/index.md": "# Own landing\n"}, "v4.0.0")
    members = [
        Member("app", "o/app", "toolchain", 10, "product"),
        Member("dfe-engine", "o/dfe-engine", "consumers", 11, "product"),
        Member("fork", "o/fork", "consumers", 12, "fork"),
        Member("lib", "o/lib", "libraries", 13, "oss"),
        Member("own", "o/own", "consumers", 14, "product"),
    ]
    refs = {"app": "v1.0.0", "dfe-engine": "v2.0.0", "fork": "v3.0.0", "own": "v4.0.0"}
    build = Build("9.9.9", "/v/9.9.9/", True, refs)
    out = tmp_path / "content"
    out.mkdir()
    fetcher = aggregate.Fetcher(tmp_path / "work", f"file://{root}")
    result = aggregate.assemble(build, members, fetcher, out)
    tree = out / "9.9.9"

    assert json.loads((tree / "app" / "_category_.json").read_text()) == {
        "label": "app",
        "position": 10,
        "collapsed": True,
        "customProps": {"lane": "toolchain", "ref": "v1.0.0"},
    }
    engine = json.loads((tree / "dfe-engine" / "_category_.json").read_text())
    assert engine["link"] == {"type": "doc", "id": "dfe-engine/architecture"}
    fork = json.loads((tree / "fork" / "_category_.json").read_text())
    assert "link" not in fork
    api = json.loads((tree / "dfe-engine" / "api" / "_category_.json").read_text())
    assert api["customProps"] == {"openapiSlice": "dfe-engine/api/sidebar.ts"}
    placed = json.loads((out / "_specs" / "9.9.9" / "dfe-engine.json").read_text())
    assert placed == {
        "openapi": "3.1.0",
        "info": {"description": "Poll GET /tasks/&#123;id&#125;."},
    }
    assert result.openapi == {
        "spec": "_specs/9.9.9/dfe-engine.json",
        "output": "9.9.9/dfe-engine/api",
        "slice": "dfe-engine/api/sidebar.ts",
        "raw": "_specs/9.9.9/dfe-engine.raw.json",
    }
    assert "{id}" in (out / "_specs" / "9.9.9" / "dfe-engine.raw.json").read_text()
    link = "(https://github.com/o/dfe-engine/blob/v2.0.0/README.md)"
    assert link in (tree / "dfe-engine" / "architecture.md").read_text()
    assert (tree / "README.md").is_file()
    assert (tree / "quickstart" / "docker.md").is_file()
    assert [entry["name"] for entry in result.members] == [
        "app",
        "dfe-engine",
        "fork",
        "own",
    ]
    assert [entry["path"] for entry in result.members] == [
        "app",
        "dfe-engine",
        "fork",
        "own",
    ]
    assert (tree / "own" / "index.md").read_text() == "# Own landing\n"
    assert (tree / "dfe-engine" / "index.md").read_text() == (
        f"{aggregate.SECTION_INDEX_MARK}\n# dfe-engine\n\nEvery page in the dfe-engine section.\n\n- [Arch](architecture.md)\n"
    )
    assert not (tree / "app" / "index.md").exists()
    assert {(f.member, f.path, f.rule) for f in result.findings} == {
        ("dfe-engine", "docs/", Rule.LANDING),
        ("lib", "", Rule.NO_PIN),
        ("own", "docs/index.md", Rule.INDEX_LANDING),
    }


@pytest.mark.parametrize(
    ("refs", "parent_docs", "expected"),
    [
        (
            {"ui": "v1.0.0", "hd": "v2.0.0"},
            {},
            ["ui/hd/README.md", "ui/hd/fork/README.md"],
        ),
        ({"hd": "v2.0.0"}, {}, ["hd/README.md", "hd/fork/README.md"]),
        (
            {"ui": "v1.0.0", "hd": "v2.0.0"},
            {"docs/hd/x.md": "# x\n"},
            "ui/hd is already",
        ),
    ],
)
def test_a_mounted_member_lands_inside_its_parent_when_the_parent_is_built(
    tmp_path: Path,
    refs: dict[str, str],
    parent_docs: dict[str, str],
    expected: list[str] | str,
) -> None:
    root = tmp_path / "remotes"
    make_repo(root, "o/ui", {"docs/README.md": "# UI\n", **parent_docs}, "v1.0.0")
    make_repo(
        root,
        "o/hd",
        {
            "docs/README.md": "# HD\n",
            "docs/fork/README.md": "# Fork\n",
            "docs/guide.md": "#\n",
        },
        "v2.0.0",
    )
    members = [
        Member("hd", "o/hd", "ui", 10, "fork"),
        Member("ui", "o/ui", "ui", 11, "product"),
    ]
    policy = aggregate.Policy(
        mounts={"hd": "ui"}, internal={"hd": frozenset({"docs/guide.md"})}
    )
    out = tmp_path / "content"
    out.mkdir()
    fetcher = aggregate.Fetcher(tmp_path / "work", f"file://{root}")
    build = Build("9.9.9", "/v/9.9.9/", True, refs)
    if isinstance(expected, str):
        with pytest.raises(SystemExit, match=expected):
            aggregate.assemble(build, members, fetcher, out, policy)
        return
    result = aggregate.assemble(build, members, fetcher, out, policy)
    pages = [path for path in checkout_files(out / "9.9.9") if path.endswith(".md")]
    assert [page for page in pages if "hd/" in page] == expected
    assert [entry["name"] for entry in result.members] == sorted(
        refs, key=["ui", "hd"].index
    )


@pytest.mark.parametrize(
    ("docs_refs", "page"),
    [
        ({}, "# Arch at release\n"),
        ({"dfe-engine": "docs-fix"}, "# Arch fixed\n"),
    ],
)
def test_a_docs_pin_moves_the_docs_and_leaves_the_spec_at_the_release(
    tmp_path: Path, docs_refs: dict[str, str], page: str
) -> None:
    root = tmp_path / "remotes"
    spec = {"openapi": "3.1.0", "info": {"title": "release"}}
    files = {
        "docs/architecture.md": "# Arch at release\n",
        "openapi-spec/openapi.json": "",
    }
    files["openapi-spec/openapi.json"] = json.dumps(spec)
    make_repo(root, "o/dfe-engine", files, "v2.0.0")
    repo = root / "o/dfe-engine.git"
    (repo / "docs" / "architecture.md").write_text("# Arch fixed\n", encoding="utf-8")
    spec["info"]["title"] = "later"
    (repo / "openapi-spec" / "openapi.json").write_text(
        json.dumps(spec), encoding="utf-8"
    )
    git("-C", str(repo), "add", "-A")
    git("-C", str(repo), *GIT_IDENTITY, "commit", "-q", "-m", "docs fix")
    git("-C", str(repo), *GIT_IDENTITY, "tag", "-a", "docs-fix", "-m", "docs-fix")
    members = [Member("dfe-engine", "o/dfe-engine", "consumers", 11, "product")]
    build = Build("9.9.9", "/v/9.9.9/", True, {"dfe-engine": "v2.0.0"}, docs_refs)
    out = tmp_path / "content"
    out.mkdir()
    fetcher = aggregate.Fetcher(tmp_path / "work", f"file://{root}")
    aggregate.assemble(build, members, fetcher, out)
    assert (out / "9.9.9" / "dfe-engine" / "architecture.md").read_text() == page
    placed = json.loads((out / "_specs" / "9.9.9" / "dfe-engine.json").read_text())
    assert placed["info"]["title"] == "release"


@pytest.mark.parametrize(
    ("placement", "expected"),
    [
        (
            {"ui": {"default": "J / S"}, "hd": {"default": "J / T", "fork/": "K / U"}},
            {
                "ui/": "J / S",
                "ui/hd/": "J / T",
                "ui/hd/fork/": "K / U",
                "": "J / S",
                "README": "",
            },
        ),
        ({"ui": {"default": "J / S"}}, "hd publishes and has no placement"),
    ],
)
def test_assemble_places_every_published_member_and_skips_a_wholly_internal_one(
    tmp_path: Path, placement: dict, expected: dict | str
) -> None:
    root = tmp_path / "remotes"
    make_repo(root, "o/ui", {"docs/README.md": "# UI\n"}, "v1.0.0")
    make_repo(
        root,
        "o/hd",
        {"docs/README.md": "# HD\n", "docs/fork/README.md": "#\n"},
        "v2.0.0",
    )
    make_repo(root, "o/lib", {"docs/README.md": "# Lib\n"}, "v3.0.0")
    members = [
        Member("ui", "o/ui", "ui", 10, "product"),
        Member("hd", "o/hd", "ui", 11, "fork"),
        Member("lib", "o/lib", "libraries", 12, "oss"),
    ]
    policy = aggregate.Policy(
        mounts={"hd": "ui"}, internal={"lib": frozenset({"docs/"})}
    )
    journeys = aggregate.Journeys(
        (("J", ("S", "T")), ("K", ("U",))),
        {**placement, "content-root": {"default": "J / S", "README.md": ""}},
    )
    out = tmp_path / "content"
    out.mkdir()
    fetcher = aggregate.Fetcher(tmp_path / "work", f"file://{root}")
    build = Build(
        "9.9.9", "/v/9.9.9/", True, {"ui": "v1.0.0", "hd": "v2.0.0", "lib": "v3.0.0"}
    )
    if isinstance(expected, str):
        with pytest.raises(SystemExit, match=expected):
            aggregate.assemble(build, members, fetcher, out, policy, journeys)
        return
    result = aggregate.assemble(build, members, fetcher, out, policy, journeys)
    assert result.placements == expected
    assert not (out / "9.9.9" / "lib").exists()
    assert ("lib", Rule.ALL_INTERNAL) in {(f.member, f.rule) for f in result.findings}
    assert [entry["name"] for entry in result.members] == ["ui", "hd"]
    manifest = aggregate.site_manifest([result], (), journeys)
    assert manifest["builds"][0]["placements"] == expected
    assert manifest["journeys"][0] == {"label": "J", "sections": ["S", "T"]}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("---\ntitle: 'From front matter'\n---\n# Heading\n", "From front matter"),
        ("intro\n\n# First heading #\n\n# Second\n", "First heading"),
        ("```\n# not a heading\n```\n# Real\n", "Real"),
        ("~~~\n```\n# inside\n~~~\n", "fallback"),
        ("## only a subheading\n", "fallback"),
    ],
)
def test_a_page_title_comes_from_front_matter_then_the_first_h1(
    text: str, expected: str
) -> None:
    assert aggregate.page_title(text, "fallback") == expected


def test_a_section_index_lists_every_page_by_title_nested_by_directory(
    tmp_path: Path,
) -> None:
    write_tree(
        tmp_path,
        {
            "guide.md": "# A [guide]\n",
            "ops/README.md": "# Operations\n",
            "ops/scale.md": "no heading\n",
            "ops/deep/tune.mdx": "---\ntitle: Tune\n---\n",
            "image.png": "",
        },
    )
    aggregate.write_section_index(tmp_path, "svc")
    lines = (tmp_path / "index.md").read_text().splitlines()
    assert lines[0] == aggregate.SECTION_INDEX_MARK
    assert lines[5:] == [
        "- [A \\[guide\\]](guide.md)",
        "- [Operations](ops/README.md)",
        "  - [scale](ops/scale.md)",
        "    - [Tune](ops/deep/tune.mdx)",
    ]


def test_a_build_fails_a_member_root_that_serves_no_page(tmp_path: Path) -> None:
    build_site = load_build_site()
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "index.html").write_text("")
    entry = {"members": [{"path": "a"}, {"path": "b/c"}]}
    assert build_site.missing_roots(entry, tmp_path) == ["b/c"]
    assert build_site.missing_roots({}, tmp_path) == []


def test_the_report_summarises_each_member_then_lists_every_finding() -> None:
    result = BuildResult(
        Build("1.0.0", "/v/1.0.0/", True, {}),
        findings=[
            Finding("a", "docs/X.md", Rule.CASE),
            Finding("a", "docs/Y.md", Rule.CASE),
            Finding("b", "", Rule.NO_PIN),
        ],
    )
    text = aggregate.stray_report(result)
    assert f"| a | 2 | {Rule.CASE} (2) |" in text
    assert f"| b | 1 | {Rule.NO_PIN} (1) |" in text
    assert f"- `docs/X.md`: {Rule.CASE}" in text
    assert f"- {Rule.NO_PIN}" in text


def test_the_manifest_names_the_newest_listed_build() -> None:
    results = [
        BuildResult(Build("2.3.0", "/v/2.3.0/", True, {})),
        BuildResult(Build("2.2.0", "/v/2.2.0/", True, {})),
        BuildResult(Build("next", "/next/", False, {})),
    ]
    manifest = aggregate.site_manifest(results)
    assert manifest["newest"] == "2.3.0"
    assert [build["name"] for build in manifest["builds"]] == ["2.3.0", "2.2.0", "next"]
    preview_only = aggregate.site_manifest(
        [BuildResult(Build("next", "/next/", False, {}))]
    )
    assert preview_only["newest"] is None
    assert (manifest["dropped"], manifest["own_search"]) == ([], [])
    full = aggregate.site_manifest(
        results, {"2.1.0", "1.9.0"}, own_search={"scalo-rs", "grippo-rs"}
    )
    assert full["dropped"] == ["1.9.0", "2.1.0"]
    assert full["own_search"] == ["grippo-rs", "scalo-rs"]


@pytest.mark.parametrize(
    ("dropped", "expected"),
    [
        ([], []),
        (
            ["2.2.0"],
            [
                "/v/2.2.0 /v/2.2.1/ 301",
                "/v/2.2.0/ /v/2.2.1/ 301",
                "/v/2.2.0/* /v/2.2.1/:splat 301",
            ],
        ),
    ],
)
def test_a_dropped_stack_redirects_to_the_same_path_in_the_newest(
    dropped: list[str], expected: list[str]
) -> None:
    lines = load_build_site().redirects("2.2.1", dropped, ["quickstart"]).splitlines()
    assert lines[:8] == [
        "/ /v/2.2.1/ 302",
        "/v /v/2.2.1/ 302",
        "/v/ /v/2.2.1/ 302",
        "/latest /v/2.2.1/ 302",
        "/latest/ /v/2.2.1/ 302",
        "/latest/* /v/2.2.1/:splat 302",
        "/quickstart /v/2.2.1/quickstart/ 302",
        "/quickstart/* /v/2.2.1/quickstart/:splat 302",
    ]
    assert lines[8:] == expected


# --- the docs gate -------------------------------------------------------------------

gate_spec = importlib.util.spec_from_file_location(
    "docs_gate", SCRIPT.with_name("gate.py")
)
gate = importlib.util.module_from_spec(gate_spec)
gate_spec.loader.exec_module(gate)
GATE_PHRASES = gate.load_phrases(
    aggregate.yaml_subset.parse(gate.GATE_FILE.read_text(encoding="utf-8"))
)
EM_DASH = "\u2014"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Use it; then go.\n", [(1, "semicolon", ";")]),
        ('`a; b` and [x](http://a;b) &amp; <a href="x;y">ok</a>\n', []),
        ("Text\n```bash\nset -e; run\n```\n", []),
        ("---\ntitle: a; b\n---\n# T\n", []),
        (
            "Leverage the seam.\n",
            [(1, "register", "seam"), (1, "register", "leverage")],
        ),
        ("Ships in 2.2.1-rc.7.\n", [(1, "process", "rc.N")]),
        ("It is expected to run.\n", [(1, "hedge", "is expected to")]),
        ("ElasticSearch output\n", [(1, "elasticsearch", "ElasticSearch")]),
        ("Elasticsearch output\n", []),
        (f"A {EM_DASH} dash\n", [(1, "ascii", "U+2014 em dash")]),
        ("$$\n\\alpha; \u03b2\n$$\nInline $\\beta;$ fine\n", []),
        ("<!-- a; b\nstill; comment -->\nok\n", []),
        (":::note Stub\n", [(1, "process", "stub admonition")]),
        ("Ask the lead. The leader is fine.\n", [(1, "process", "the lead")]),
        ("<!-- docs-gate: allow semicolon -- quoted -->\n\nA; b\n", []),
        ("A; b <!-- docs-gate: allow semicolon -- quoted -->\n", []),
        ("{/* docs-gate: allow semicolon -- quoted */} A; b\n", []),
        (
            "<!-- docs-gate: allow semicolon -- x -->\nA; b\nC; d\n",
            [(3, "semicolon", ";")],
        ),
        (
            f"<!-- docs-gate: off all -- maths -->\nA; b {EM_DASH} c\n<!-- docs-gate: on all -->\nE; f\n",
            [(4, "semicolon", ";")],
        ),
        (
            "<!-- docs-gate: allow semicolon -->\nA; b\n",
            [(1, "marker", "no reason after --"), (2, "semicolon", ";")],
        ),
        (
            "<!-- docs-gate: allow speling -- x -->\n",
            [(1, "marker", "unknown rule speling")],
        ),
        (
            "<!-- docs-gate: skip semicolon -- x -->\n",
            [(1, "marker", "unknown verb 'skip' (allow, off or on)")],
        ),
    ],
)
def test_the_gate_reads_prose_only_and_honours_its_markers(
    text: str, expected: list[tuple[int, str, str]]
) -> None:
    findings = gate.check_page(text, GATE_PHRASES, build="b", page="p.md")
    assert [(f.line, f.rule, f.term) for f in findings] == expected


def test_the_gate_needs_every_phrase_section() -> None:
    with pytest.raises(SystemExit, match="`hedge` is not a map"):
        gate.load_phrases({"process": {}, "register": {}})


def write_content(root: Path, pages: dict[str, str], build: str = "1.0.0") -> Path:
    members = [
        {"name": "dfe-ui", "repo": "o/dfe-ui"},
        {"name": "dfe-hyperdx", "repo": "o/dfe-hyperdx"},
    ]
    site = {"builds": [{"name": build, "members": members, "openapi": None}]}
    write_tree(
        root,
        {
            "site.json": json.dumps(site),
            **{f"{build}/{k}": v for k, v in pages.items()},
        },
    )
    return root


@pytest.mark.parametrize(
    ("pages", "exit_code", "new", "build"),
    [
        ({"dfe-ui/a.md": "# A\n\nIntro.\n\nOld; line.\n"}, 0, [], "1.0.0"),
        ({"dfe-ui/a.md": "# A\n\nOld; line.\n"}, 0, [], "1.0.0"),
        (
            {"dfe-ui/a.md": "# A\n\nOld; line, edited.\n"},
            1,
            ["o/dfe-ui docs/a.md:3: semicolon"],
            "1.0.0",
        ),
        (
            {
                "dfe-ui/a.md": "# A\n\nOld; line.\n",
                "dfe-ui/dfe-hyperdx/b.md": "# B\nNew; one.\n",
            },
            1,
            ["o/dfe-hyperdx docs/b.md:2: semicolon"],
            "1.0.0",
        ),
        (
            {"README.md": "# R\nRoot; page.\n"},
            1,
            ["hyperi-io/dfe-infra docs-site/content-root/README.md:2"],
            "1.0.0",
        ),
        # A build the baseline lacks takes its old findings from any baseline build.
        ({"dfe-ui/a.md": "# A\n\nOld; line.\n"}, 0, [], "1.0.0-fix.1"),
        (
            {"dfe-ui/a.md": "# A\n\nOld; line.\nNew; line.\n"},
            1,
            ["o/dfe-ui docs/a.md:4: semicolon"],
            "1.0.0-fix.1",
        ),
    ],
)
def test_the_gate_fails_only_on_findings_the_baseline_lacks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    pages: dict[str, str],
    exit_code: int,
    new: list[str],
    build: str,
) -> None:
    baseline = write_content(tmp_path / "main", {"dfe-ui/a.md": "# A\n\nOld; line.\n"})
    content = write_content(tmp_path / "pr", pages, build)
    summary = tmp_path / "summary.md"
    status = gate.main(
        [
            "--content",
            str(content),
            "--baseline",
            str(baseline),
            "--summary",
            str(summary),
        ]
    )
    out = capsys.readouterr().out
    assert status == exit_code
    for line in new:
        assert line in out
    assert f"{len(new)} finding(s) new against main" in summary.read_text()
    report_only = gate.main(
        ["--content", str(content), "--baseline", str(baseline), "--report-only"]
    )
    assert report_only == 0


@pytest.mark.parametrize(
    ("line", "exit_code"),
    [
        ("Old; see [notes](https://github.com/o/dfe-ui/blob/main/docs/notes.md).", 0),
        ("Old, edited; see [notes](notes.md).", 1),
    ],
    ids=["link-rewritten", "words-edited"],
)
def test_a_rewritten_link_target_is_not_a_new_finding(
    tmp_path: Path, line: str, exit_code: int
) -> None:
    """aggregate.py points a link at GitHub when its page stays off the site."""
    baseline = write_content(
        tmp_path / "main", {"dfe-ui/a.md": "# A\n\nOld; see [notes](notes.md).\n"}
    )
    content = write_content(tmp_path / "pr", {"dfe-ui/a.md": f"# A\n\n{line}\n"})
    assert (
        gate.main(["--content", str(content), "--baseline", str(baseline)]) == exit_code
    )


@pytest.mark.parametrize(
    ("pages", "args", "exit_code"),
    [
        ({"dfe-ui/a.md": "# A\n\nA deployment seam.\n"}, [], 1),
        ({"dfe-ui/a.md": "# A\n\nA deployment seam.\n"}, ["--report-only"], 0),
        (
            {"dfe-ui/a.md": "# A\n\nA deployment seam.\n"},
            ["--report-only", "--fail-on", "register"],
            1,
        ),
        (
            {"dfe-ui/a.md": "# A\n\nOld; line.\n"},
            ["--report-only", "--fail-on", "register"],
            0,
        ),
        (
            {
                "dfe-ui/a.md": "# A\n\nSign in with Seam. <!-- docs-gate: allow register -- the vendor's name -->\n"
            },
            ["--report-only", "--fail-on", "register"],
            0,
        ),
    ],
)
def test_a_planted_register_word_fails_the_gate(
    tmp_path: Path, pages: dict[str, str], args: list[str], exit_code: int
) -> None:
    """A register word fails a pull request as new, and --fail-on fails it on main too."""
    content = write_content(tmp_path / "pr", pages)
    assert gate.main(["--content", str(content), *args]) == exit_code


SCOPED = ["--report-only", "--fail-on", "register", "--fail-on-build", "next,newest"]


@pytest.mark.parametrize(
    ("seam_in", "args", "outcome"),
    [
        ("2.2.1", SCOPED, 0),
        ("2.2.2", SCOPED, 1),
        ("next", SCOPED, 1),
        # A library is read at its newest tag so its words come with no commit here.
        ("2.2.2/scalo-rs", SCOPED, 0),
        ("next/scalo-rs", SCOPED, 1),
        ("2.2.1", ["--report-only", "--fail-on", "register"], 1),
        ("2.2.1", [*SCOPED[:-1], "2.2.1"], 1),
        ("2.2.1", [*SCOPED[:-1], "next,2.2.9"], "not a build"),
    ],
    ids=[
        "old-release",
        "newest",
        "next",
        "newest-library",
        "next-library",
        "unscoped",
        "named",
        "unknown-build",
    ],
)
def test_fail_on_build_reads_only_the_builds_named(
    tmp_path: Path, seam_in: str, args: list[str], outcome: int | str
) -> None:
    members = [
        {"name": name, "repo": f"o/{name}", "path": name}
        for name in ("dfe-ui", "scalo-rs")
    ]
    names = ["2.2.2", "2.2.1", "next"]
    site = {
        "newest": "2.2.2",
        "own_search": ["scalo-rs"],
        "builds": [
            {"name": n, "listed": n != "next", "members": members, "openapi": None}
            for n in names
        ],
    }
    pages = {f"{n}/{m['path']}/a.md": "# A\n" for n in names for m in members}
    build, _, member = seam_in.partition("/")
    pages[f"{build}/{member or 'dfe-ui'}/a.md"] = "# A\n\nA deployment seam.\n"
    content = tmp_path / "content"
    write_tree(content, {"site.json": json.dumps(site), **pages})
    if isinstance(outcome, str):
        with pytest.raises(SystemExit, match=outcome):
            gate.main(["--content", str(content), *args])
    else:
        assert gate.main(["--content", str(content), *args]) == outcome


def test_fail_on_refuses_an_unknown_rule(tmp_path: Path) -> None:
    content = write_content(tmp_path / "pr", {"dfe-ui/a.md": "# A\n"})
    with pytest.raises(SystemExit, match="unknown rule"):
        gate.main(["--content", str(content), "--fail-on", "registr"])


def test_the_gate_reads_named_files_without_a_build(tmp_path: Path) -> None:
    page = tmp_path / "docs" / "aws.md"
    write_tree(tmp_path, {"docs/aws.md": "# AWS\n\nGo; now.\n", "docs/x.txt": "a; b"})
    assert gate.main([str(tmp_path / "docs"), "--report-only"]) == 0
    assert gate.main([str(page)]) == 1


def test_a_local_member_is_served_from_its_working_tree(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    members = [aggregate.Member("dfe-infra", "o/dfe-infra", "toolchain", 10)]
    local = aggregate.parse_local([f"dfe-infra={tmp_path}"], members)
    fetcher = aggregate.Fetcher(tmp_path / "work", local=local)
    checkout = fetcher.fetch("o/dfe-infra", "2.2.1")
    assert (checkout.path, checkout.commit) == (tmp_path.resolve(), "local")


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("dfe-infra", id="no_path"),
        pytest.param("not-a-member=.", id="unknown_member"),
        pytest.param("dfe-infra={missing}", id="no_docs_dir"),
    ],
)
def test_a_bad_local_value_is_refused(tmp_path: Path, value: str) -> None:
    members = [aggregate.Member("dfe-infra", "o/dfe-infra", "toolchain", 10)]
    with pytest.raises(SystemExit):
        aggregate.parse_local([value.format(missing=tmp_path / "none")], members)


QUICKSTART = {
    "schema": 1,
    "kind": "compose",
    "min_engine": "27.0",
    "min_compose": "2.26.0",
    "console_url": "http://localhost:3000",
    "profiles": [{"name": "single-kafka", "default": True}],
    "up": {
        "latest": ["docker compose -f oci://img:latest up -d"],
        "pinned": ["docker compose -f oci://img:1.0.5 up -d"],
    },
    "demo": {
        "latest": ["docker compose -f oci://img-demo:latest up -d"],
        "pinned": ["docker compose -f oci://img-demo:1.0.5 up -d"],
    },
    "notes": {
        "up": "Then point your browser to http://localhost:3000.",
        "demo": "Demo note.",
    },
}
QUICKSTART_PACKS = [
    {
        "name": "theatre",
        "title": "Theatre and battlespace",
        "use_case": "/solutions/theatre-and-battlespace/",
        "latest": ["docker compose -f oci://img:demo-theatre up -d"],
        "pinned": ["docker compose -f oci://img:demo-theatre-1.0.6 up -d"],
    }
]
QUICKSTART_PAGE = (
    "Intro.\n\n<!-- docker-quickstart: up -->\nYou need make.\n\n<!-- landing -->\n```bash\nmake up\n```\n"
    "<!-- /docker-quickstart -->\n\nAfter.\n"
)
THEATRE = "- [Theatre and battlespace](https://hyperi.io/solutions/theatre-and-battlespace/): "


@pytest.mark.parametrize(
    ("kind", "form", "packs", "login", "region"),
    [
        (
            "up",
            "latest",
            [],
            False,
            "```bash\ndocker compose -f oci://img:latest up -d\n```\n\n"
            "Then point your browser to http://localhost:3000.\n",
        ),
        (
            "up",
            "pinned",
            QUICKSTART_PACKS,
            False,
            "```bash\ndocker compose -f oci://img:1.0.5 up -d\n```\n\n"
            "Then point your browser to http://localhost:3000.\n",
        ),
        (
            "demo",
            "latest",
            [],
            False,
            "```bash\ndocker compose -f oci://img-demo:latest up -d\n```\n\nDemo note.\n",
        ),
        (
            "demo",
            "pinned",
            QUICKSTART_PACKS,
            False,
            f"```bash\ndocker compose -f oci://img-demo:1.0.5 up -d\n```\n\nDemo note.\n"
            "\nOther demo use cases:\n\n"
            f"{THEATRE}`docker compose -f oci://img:demo-theatre-1.0.6 up -d`\n",
        ),
        (
            "up",
            "pinned",
            [],
            True,
            "```bash\ndocker compose -f oci://img:1.0.5 up -d\n```\n\n"
            "Then point your browser to http://localhost:3000.\n\n"
            "`docker compose -f oci://img:1.0.5 down -v` deletes the stack's data as well, "
            "the secrets it minted included.\n",
        ),
        (
            "demo",
            "latest",
            [],
            True,
            "```bash\ndocker compose -f oci://img-demo:latest up -d\n```\n\nDemo note.\n\n"
            "`docker compose -f oci://img-demo:latest down -v` removes the demo and its data. "
            "A demo pack takes its own tag in place of `demo`, and plain `down` stops it "
            "and keeps the data.\n",
        ),
    ],
    ids=[
        "up",
        "up-ignores-packs",
        "demo-schema-1",
        "demo-schema-2-packs",
        "up-login-pinned-removal",
        "demo-login-removal",
    ],
)
def test_a_compose_release_replaces_the_pages_make_region(
    kind: str, form: str, packs: list, login: bool, region: str
) -> None:
    page = QUICKSTART_PAGE.replace(
        "docker-quickstart: up", f"docker-quickstart: {kind}"
    )
    release = {**QUICKSTART, "packs": packs, "form": form}
    if login:
        release["login"] = "printed by the second command in up and demo"
    text = aggregate.fill_quickstart(page, release)
    assert text == (
        f"Intro.\n\n<!-- docker-quickstart: {kind} -->\n<!-- landing -->\n{region}"
        "<!-- /docker-quickstart -->\n\nAfter.\n"
    )


def test_a_build_without_a_release_keeps_the_page_as_written() -> None:
    assert aggregate.fill_quickstart(QUICKSTART_PAGE, None) == QUICKSTART_PAGE


OLD_QUICKSTART = {
    "schema": 1,
    "min_compose": "2.26.0",
    "console_url": "http://localhost:3000",
    "login": "docker run --rm img login",
    "up": {
        "latest": ['docker run --rm -v "${PWD}:/dfe" img init', "docker compose up -d"]
    },
    "demo": {
        "latest": ["docker run -v /var/run/docker.sock:/var/run/docker.sock img demo"]
    },
}


@pytest.mark.parametrize(
    ("served", "outcome"),
    [
        (QUICKSTART, "compose"),
        (OLD_QUICKSTART, None),
        ({**QUICKSTART, "notes": {"up": "x"}}, "without up and demo notes"),
        ({k: v for k, v in QUICKSTART.items() if k != "min_engine"}, "compose"),
        ({**QUICKSTART, "schema": 2, "packs": QUICKSTART_PACKS}, "compose"),
        ({**QUICKSTART, "schema": 2, "packs": [{"name": "x"}]}, "a pack without"),
        ({**QUICKSTART, "schema": 2, "packs": "cyber"}, "a pack without"),
        ({**QUICKSTART, "schema": 3}, "not a schema 1 or 2"),
        ({**QUICKSTART, "docs_ref": True}, "compose"),
    ],
    ids=[
        "compose",
        "init-and-docker-run",
        "no-demo-note",
        "no-engine-minimum-is-fine",
        "schema-2",
        "schema-2-bad-pack",
        "schema-2-packs-not-a-list",
        "schema-3",
        "docs-ref-wins-over-the-stack-pin",
    ],
)
def test_only_a_compose_release_fills_the_install_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: dict, outcome: str | None
) -> None:
    write_tree(tmp_path, {"download/v1.0.5/quickstart.json": json.dumps(served)})
    monkeypatch.setattr(aggregate, "DOCKER_RELEASES", tmp_path.as_uri())
    # Only v1.0.5 is served, so a docs_refs row passes only when the docs pin wins.
    pins = {"refs": {"dfe-docker": "v1.0.4"}, "docs_refs": {"dfe-docker": "v1.0.5"}}
    build = aggregate.Build(
        name="2.2.3",
        base_url="/v/2.2.3/",
        listed=True,
        **(pins if served.get("docs_ref") else {"refs": {"dfe-docker": "v1.0.5"}}),
    )
    if outcome is None:
        assert aggregate.docker_quickstart(build, "2.2.3") is None
    elif outcome == "compose":
        assert aggregate.docker_quickstart(build, "2.2.3")["form"] == "latest"
    else:
        with pytest.raises(aggregate.FetchError, match=outcome):
            aggregate.docker_quickstart(build, "2.2.3")


@pytest.mark.parametrize(
    "ref", ["bbf19bf1251aab1062276d2683baefdd894e4d7e", "main", ""]
)
def test_only_a_release_tag_pin_fetches_a_quickstart(ref: str) -> None:
    build = aggregate.Build(
        name="2.2.1",
        base_url="/v/2.2.1/",
        listed=True,
        refs={"dfe-docker": ref} if ref else {},
    )
    assert aggregate.docker_quickstart(build, "2.2.1") is None


@pytest.mark.parametrize(
    ("name", "listed", "outcome"),
    [
        (
            "next",
            [("v1.0.6", True, True), ("v1.0.5", False, False), ("v1.0.4", False, True)],
            "v1.0.4",
        ),
        ("next", [("v1.0.5", False, False)], "no recent release carries"),
        ("2.2.3", [("v1.0.4", False, True)], "no quickstart.json asset"),
    ],
    ids=[
        "next-falls-back-past-draft-and-bare",
        "next-none-left",
        "pinned-never-falls-back",
    ],
)
def test_next_falls_back_when_the_latest_release_has_no_quickstart(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    listed: list[tuple[str, bool, bool]],
    outcome: str,
) -> None:
    seen: list[str] = []

    class Releases(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.path)
            asset = [{"name": "quickstart.json", "url": f"{base}/assets/1"}]
            if self.path.startswith("/releases?"):
                body = [
                    {"tag_name": tag, "draft": draft, "assets": asset if has else []}
                    for tag, draft, has in listed
                ]
            elif self.path in ("/releases/latest", "/releases/tags/v1.0.5"):
                body = {"assets": []}
            elif self.path.startswith("/releases/tags/"):
                body = {"assets": asset}
            else:
                body = QUICKSTART
            payload = json.dumps(body).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Releases)
    base = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(aggregate, "DOCKER_API", f"{base}/releases")
    monkeypatch.setenv("GH_TOKEN", "t")
    build = aggregate.Build(
        name=name, base_url="/", listed=True, refs={"dfe-docker": "v1.0.5"}
    )
    try:
        if outcome.startswith("v"):
            assert aggregate.docker_quickstart(build, "2.2.3")["form"] == "latest"
            assert f"/releases/tags/{outcome}" in seen
            assert f"so /next/ shows {outcome}'s" in capsys.readouterr().out
        else:
            with pytest.raises(aggregate.FetchError, match=outcome):
                aggregate.docker_quickstart(build, "2.2.3")
            listing = any(path.startswith("/releases?") for path in seen)
            assert listing == (name == "next")
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("name", "assets", "outcome"),
    [
        ("2.2.3", ["quickstart.json"], "/releases/tags/v1.0.5"),
        ("next", ["quickstart.json"], "/releases/latest"),
        ("2.2.3", ["other.json"], "no quickstart.json asset"),
    ],
    ids=["tag", "latest", "no-asset"],
)
def test_a_token_reads_the_quickstart_through_the_api_and_keeps_it_off_the_redirect(
    monkeypatch: pytest.MonkeyPatch, name: str, assets: list[str], outcome: str
) -> None:
    seen: dict[str, str | None] = {}

    class Releases(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen[self.path] = self.headers.get("Authorization")
            if self.path.startswith("/releases/"):
                listed = [{"name": a, "url": f"{base}/assets/1"} for a in assets]
                body, status = json.dumps({"assets": listed}).encode(), 200
            elif self.path == "/assets/1":
                self.send_response(302)
                self.send_header("Location", f"{base}/storage")
                self.end_headers()
                return
            else:
                body, status = json.dumps(QUICKSTART).encode(), 200
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Releases)
    base = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(aggregate, "DOCKER_API", f"{base}/releases")
    monkeypatch.setenv("GH_TOKEN", "t")
    build = aggregate.Build(
        name=name, base_url="/", listed=True, refs={"dfe-docker": "v1.0.5"}
    )
    try:
        if outcome.startswith("/"):
            assert aggregate.docker_quickstart(build, "2.2.3")["form"] == "latest"
            assert seen == {
                outcome: "Bearer t",
                "/assets/1": "Bearer t",
                "/storage": None,
            }
        else:
            with pytest.raises(aggregate.FetchError, match=outcome):
                aggregate.docker_quickstart(build, "2.2.3")
    finally:
        server.shutdown()
        server.server_close()


def test_only_a_refused_fetch_counts_as_a_refused_member() -> None:
    results = [
        BuildResult(
            Build("2.2.3", "/v/2.2.3/", True, {}),
            findings=[
                Finding("b", "", Rule.REFUSED),
                Finding("c", "", Rule.NO_PIN),
                Finding("d", "docs/X.md", Rule.CASE),
            ],
        ),
        BuildResult(
            Build("next", "/next/", False, {}),
            findings=[Finding("a", "", Rule.REFUSED), Finding("b", "", Rule.REFUSED)],
        ),
    ]
    assert aggregate.refused_members(results) == ["a", "b"]
    assert aggregate.refused_members([BuildResult(Build("x", "/", True, {}))]) == []


CLI_RENDERED = (
    "# `dfe`\n\ndfe - the CLI.\n\n**Options**:\n\n"
    "* `--query <str>`: JMESPath applied to {answer}.\n"
    "* `--body <str>`: JSON, or `file://&lt;path&gt;`. The API&#x27;s body.\n\n"
    "## `dfe alerts apply`\n\nExample: dfe alerts apply <name>\n\n"
    "Calls PUT /api/v1/alerts/{name}.\n\n```console\n$ dfe alerts apply <name>\n```\n"
)


def fake_run(
    stdout: str = CLI_RENDERED,
    returncode: int = 0,
    stderr: str = "",
    tag: str = "v1.22.89",
) -> object:
    def run(cmd: list[str]) -> subprocess.CompletedProcess:
        assert cmd[:4] == ["docker", "run", "--rm", "--entrypoint"]
        assert cmd[5] == f"{cli_reference.IMAGE}:{tag}"
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    return run


DOCKER_STDERR = (
    "Unable to find image 'x' locally\n"
    "docker: Error response from daemon: manifest unknown\nRun 'docker run --help'"
)
OLD_ENGINE_STDERR = (
    "Traceback\nImportError: cannot import name 'build_cli' from 'dfe_engine.cli'"
)


@pytest.mark.parametrize(
    ("stdout", "returncode", "stderr", "error", "match"),
    [
        (CLI_RENDERED, 0, "", None, ""),
        (
            "",
            125,
            DOCKER_STDERR,
            cli_reference.ImageError,
            "Error response from daemon",
        ),
        (
            "",
            1,
            OLD_ENGINE_STDERR,
            cli_reference.RenderError,
            "ImportError: cannot import",
        ),
        (
            "usage: typer\n",
            0,
            "",
            cli_reference.RenderError,
            "no command group rendered",
        ),
    ],
    ids=["rendered", "docker-failed", "older-engine", "no-groups"],
)
def test_cli_render_tells_docker_failures_from_engine_ones(
    stdout: str, returncode: int, stderr: str, error: type[Exception] | None, match: str
) -> None:
    run = fake_run(stdout, returncode, stderr)
    if error is None:
        assert cli_reference.render("v1.22.89", run) == CLI_RENDERED
        return
    with pytest.raises(error, match=match) as raised:
        cli_reference.render("v1.22.89", run)
    assert isinstance(raised.value, cli_reference.ImageError) == (
        error is cli_reference.ImageError
    )


@pytest.mark.parametrize(
    ("ref", "tag"),
    [
        ("v1.22.89", "v1.22.89"),
        (aggregate.HEAD, cli_reference.HEAD_TAG),
        ("eb1d1d941e6c23816da97728dc1f61aa6e5fbb1c", cli_reference.HEAD_TAG),
    ],
    ids=["release", "head", "commit"],
)
def test_cli_page_is_rendered_from_the_pinned_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str, tag: str
) -> None:
    monkeypatch.setattr(aggregate, "_run", fake_run(tag=tag))
    root = tmp_path / "2.2.3"
    dest = root / "dfe-engine"
    write_tree(dest, {"reference/README.md": "# Reference\n"})
    findings: list[Finding] = []
    placed = place_cli(ref, root, dest, findings)
    assert placed == {
        "page": "dfe-engine/reference/cli.md",
        "image": f"{cli_reference.IMAGE}:{tag}",
    }
    assert findings == []
    text = (dest / "reference" / "cli.md").read_text(encoding="utf-8")
    assert text.startswith(
        f"# dfe CLI reference\n\nRendered from the `dfe` command tree of `{cli_reference.IMAGE}:{tag}`.\n"
    )
    assert "\n# `dfe`\n" not in text
    # Prose is made MDX-safe, code is left as written.
    assert "Example: dfe alerts apply &lt;name>" in text
    assert "Calls PUT /api/v1/alerts/&#123;name&#125;." in text
    assert "* `--query <str>`: JMESPath applied to &#123;answer&#125;." in text
    assert "$ dfe alerts apply <name>\n" in text
    # typer's own character references are decoded, so a code span shows the characters.
    assert "* `--body <str>`: JSON, or `file://<path>`. The API's body." in text


def test_cli_page_is_a_finding_without_docker_or_a_rendering_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "2.2.3"
    dest = root / "dfe-engine"
    write_tree(dest, {"reference/README.md": "# Reference\n"})
    findings: list[Finding] = []
    monkeypatch.setattr(aggregate, "_run", fake_run("", 1, OLD_ENGINE_STDERR))
    assert place_cli("v1.22.89", root, dest, findings) is None
    reason = f"{cli_reference.IMAGE}:v1.22.89: ImportError: cannot import name 'build_cli' from 'dfe_engine.cli'"
    assert findings == [Finding("dfe-engine", "reference/cli.md", Rule.NO_CLI, reason)]
    assert not (dest / "reference" / "cli.md").exists()
    monkeypatch.setattr(aggregate, "_run", fake_run("", 125, DOCKER_STDERR))
    with pytest.raises(
        aggregate.FetchError, match="Error response from daemon: manifest unknown"
    ):
        place_cli("v1.22.89", root, dest, [])
    monkeypatch.setattr(aggregate.shutil, "which", lambda name: None)
    findings = []
    assert place_cli("v1.22.89", root, dest, findings) is None
    assert findings == [Finding("dfe-engine", "reference/cli.md", Rule.NO_DOCKER)]
    write_tree(dest, {"reference/cli.md": "# A committed copy\n"})
    with pytest.raises(SystemExit, match="generated CLI page"):
        place_cli("v1.22.89", root, dest, [])


KEDA_PAGE = (
    "Intro.\n\n<!-- dfe-keda-table -->\n| old |\n<!-- /dfe-keda-table -->\n\nAfter.\n"
)
KEDA_TABLE = "| App | Profile |\n|---|---|\n| `dfe-loader` | `scale` |\n"
KEDA_FILLED = f"Intro.\n\n<!-- dfe-keda-table -->\n{KEDA_TABLE}<!-- /dfe-keda-table -->\n\nAfter.\n"
KEDA_UNCLOSED = "Intro.\n\n<!-- dfe-keda-table -->\n| old |\n\nAfter.\n"


@pytest.mark.parametrize(
    ("page", "tables", "expected"),
    [
        (KEDA_PAGE, {"dfe-keda-table": KEDA_TABLE}, KEDA_FILLED),
        (KEDA_PAGE, {"dfe-keda-table": KEDA_TABLE.rstrip("\n")}, KEDA_FILLED),
        (KEDA_PAGE, {}, KEDA_PAGE),
        ("No region here.\n", {"dfe-keda-table": KEDA_TABLE}, "No region here.\n"),
        (KEDA_UNCLOSED, {"dfe-keda-table": KEDA_TABLE}, KEDA_UNCLOSED),
        (
            KEDA_PAGE,
            {"dfe-keda-table": "a \\1 b\n"},
            "Intro.\n\n<!-- dfe-keda-table -->\na \\1 b\n<!-- /dfe-keda-table -->\n\nAfter.\n",
        ),
    ],
    ids=["fills", "adds-newline", "no-tables", "no-region", "unclosed", "backslash"],
)
def test_a_generated_table_fills_only_a_closed_region(
    page: str, tables: dict[str, str], expected: str
) -> None:
    assert aggregate.fill_generated(page, tables) == expected


@pytest.mark.parametrize(
    ("with_table", "expected"), [(True, KEDA_FILLED), (False, KEDA_PAGE)]
)
def test_a_member_page_takes_the_table_from_dfe_infra_at_the_builds_ref(
    remotes: tuple[Path, str], tmp_path: Path, with_table: bool, expected: str
) -> None:
    root, _ = remotes
    make_repo(root, "o/dfe-engine", {"docs/keda.md": KEDA_PAGE}, "v2.0.0")
    infra = {"docs/README.md": "# Infra\n"}
    if with_table:
        infra["docs-site/generated/keda-table.md"] = KEDA_TABLE
    make_repo(root, "o/dfe-infra", infra, "9.9.9")
    members = [
        Member("dfe-engine", "o/dfe-engine", "consumers", 10, "product"),
        Member("dfe-infra", "o/dfe-infra", "deploy", 11, "product"),
    ]
    build = Build(
        "9.9.9", "/v/9.9.9/", True, {"dfe-engine": "v2.0.0", "dfe-infra": "9.9.9"}
    )
    out = tmp_path / "content"
    out.mkdir()
    fetcher = aggregate.Fetcher(tmp_path / "work", f"file://{root}")
    aggregate.assemble(build, members, fetcher, out)
    assert (out / "9.9.9" / "dfe-engine" / "keda.md").read_text(
        encoding="utf-8"
    ) == expected


def test_a_dfe_infra_ref_older_than_a_table_fills_nothing(tmp_path: Path) -> None:
    assert aggregate.generated_tables(tmp_path) == {}
    write_tree(tmp_path, {"docs-site/generated/keda-table.md": KEDA_TABLE})
    assert aggregate.generated_tables(tmp_path) == {"dfe-keda-table": KEDA_TABLE}


def test_the_real_keda_table_is_in_the_sparse_fetch() -> None:
    assert "/docs-site/generated/keda-table.md" in aggregate.SPARSE_PATTERNS
    assert (aggregate.REPO_ROOT / "docs-site" / "generated" / "keda-table.md").is_file()


def test_a_checkout_made_with_other_sparse_paths_is_fetched_again(
    remotes: tuple[Path, str], tmp_path: Path
) -> None:
    root, _ = remotes
    work = tmp_path / "work"
    first = aggregate.Fetcher(work, f"file://{root}").fetch("o/app", "v1.0.0")
    (first.path / ".git" / "info" / "sparse-checkout").write_text(
        "/docs/\n", encoding="utf-8"
    )
    (root / "o" / "app.git").rename(root / "o" / "gone.git")
    with pytest.raises(aggregate.FetchError):
        aggregate.Fetcher(work, f"file://{root}").fetch("o/app", "v1.0.0")


def _pin(tmp_path: Path, fetched: dict[str, str]) -> list:
    site = {"builds": [{"name": "next", "members": [], "fetched": fetched}]}
    site_file = tmp_path / "site.json"
    site_file.write_text(json.dumps(site), encoding="utf-8")
    builds = [
        aggregate.Build(
            name="2.2.1", base_url="/v/2.2.1/", listed=True, refs={"x": "v1"}
        ),
        aggregate.Build(
            name="next",
            base_url="/next/",
            listed=False,
            refs={"x": "HEAD", "y": "HEAD"},
        ),
    ]
    return aggregate.pin_next(builds, site_file)


def test_pin_next_fetches_every_member_at_its_recorded_commit(tmp_path: Path) -> None:
    pinned = _pin(tmp_path, {"x": "a" * 40, "y": "b" * 40})
    assert dict(pinned[0].refs) == {"x": "v1"}
    assert dict(pinned[1].refs) == {"x": "a" * 40, "y": "b" * 40}


@pytest.mark.parametrize(
    "fetched",
    [{"x": "a" * 40}, {"x": "a" * 40, "y": "local"}, {}],
    ids=["member_missing", "not_a_commit", "nothing_recorded"],
)
def test_pin_next_refuses_a_member_with_no_recorded_commit(
    tmp_path: Path, fetched: dict[str, str]
) -> None:
    """A member left on HEAD is the race the pin exists to close, so it fails rather than floats."""
    with pytest.raises(SystemExit, match="recorded no commit for"):
        _pin(tmp_path, fetched)


def test_pin_next_refuses_a_site_json_with_no_next_build(tmp_path: Path) -> None:
    site_file = tmp_path / "site.json"
    site_file.write_text(json.dumps({"builds": []}), encoding="utf-8")
    with pytest.raises(SystemExit, match="records no next build"):
        aggregate.pin_next([], site_file)


def test_a_fix_release_sorts_above_the_stack_it_fixes() -> None:
    tree = {
        "stacks": {
            name: {"maturity": aggregate.RELEASE}
            for name in ("2.2.1", "2.2.2", "2.2.2-fix.1", "2.2.2-fix.2", "2.2.3-rc.1")
        }
    }
    assert aggregate.released_stacks(tree) == [
        "2.2.2-fix.2",
        "2.2.2-fix.1",
        "2.2.2",
        "2.2.1",
    ]
