#  Project:      dfe-infra
#  File:         test_yaml_subset.py
#  Purpose:      Prove yaml_subset reads the files it is used on as PyYAML does
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for scripts/yaml_subset.py against PyYAML, on the repo's own files.

python3 -m pytest scripts/tests/test_yaml_subset.py -q
"""

import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import yaml_subset  # noqa: E402

SUBSET_FILES = [
    REPO_ROOT / "versions.yaml",
    REPO_ROOT / "upgrade-order.yaml",
    *sorted((REPO_ROOT / "constraints").glob("*.yaml")),
]
VALUES_FILES = sorted((REPO_ROOT / "argocd" / "values").glob("*.yaml"))


def _as_text(node: object) -> object:
    """A tree with its quoted keys bare and each empty branch as an empty string."""
    if isinstance(node, dict):
        return {key.strip('"'): _as_text(value) for key, value in node.items()} or ""
    return "" if node == "{}" else node


def _pyyaml(text: str) -> object:
    """The text PyYAML reads each scalar as, before it gives any a type."""
    return yaml.load(text, Loader=yaml.BaseLoader)  # noqa: S506


@pytest.mark.parametrize("path", SUBSET_FILES, ids=lambda path: path.name)
def test_parse_reads_a_file_as_pyyaml_does(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert _as_text(yaml_subset.parse(text)) == _as_text(_pyyaml(text))


def test_a_key_with_only_a_comment_opens_a_map() -> None:
    text = 'gates: # one a run\n  first: ""\nlts:   # none yet\nname: x # y\n'
    assert yaml_subset.parse(text) == {"gates": {"first": ""}, "lts": {}, "name": "x"}


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("a:\n  - one\n", "line 2: cannot parse '- one'"),
        ("a: 1\nb: 2\na: 3\n", "line 3: duplicate key 'a'"),
        ("just words\n", "line 1: cannot parse 'just words'"),
    ],
    ids=["a list", "a repeated key", "no key"],
)
def test_parse_rejects_what_it_cannot_represent(text: str, problem: str) -> None:
    with pytest.raises(yaml_subset.YamlSubsetError) as raised:
        yaml_subset.parse(text, source="pins.yaml")
    assert str(raised.value) == f"pins.yaml {problem}"


def _scalars(node: object, path: tuple[str, ...] = ()) -> dict[tuple[str, ...], str]:
    """Every scalar under a map at its path. Lists are left out."""
    if isinstance(node, dict):
        return {
            where: value
            for key, child in node.items()
            for where, value in _scalars(child, (*path, key)).items()
        }
    return {path: node} if isinstance(node, str) else {}


@pytest.mark.parametrize("path", VALUES_FILES, ids=lambda path: path.name)
def test_values_tree_reads_the_images_and_switches_pyyaml_does(path: Path) -> None:
    """The callers read image, tag, mode and enabled keys out of a values file."""
    text = path.read_text(encoding="utf-8")
    wanted = {"repository", "tag", "digest", "image", "mode", "enabled"}
    tree = yaml_subset.values_tree(text)
    for where, value in _scalars(_pyyaml(text)).items():
        if where[-1] in wanted:
            assert yaml_subset.at(tree, where) == value, where


def test_values_tree_nests_a_key_and_leaves_an_unset_one_empty() -> None:
    text = "image:\n  repository: a/b\n  tag: # unset\n  pullSecrets:\n    - one\nother: x\n"
    assert yaml_subset.values_tree(text) == {
        "image": {"repository": "a/b", "tag": "", "pullSecrets": ""},
        "other": "x",
    }
