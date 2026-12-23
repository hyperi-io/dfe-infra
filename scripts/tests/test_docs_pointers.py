#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_docs_pointers.py
#  Purpose:      Fail when a config or code comment names a docs page or section
#                that does not exist.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Every `docs/<page>.md` pointer outside docs/ names a real page, and a real section when it gives one.

A section is written `docs/page.md#anchor`, or `docs/page.md, Section name.` in the
older comments. Another repo's page is written with the repo in front, as in
`dfe-engine/docs/page.md`, and is not checked.

    python3 -m pytest scripts/tests/test_docs_pointers.py -q

Needs `git` on PATH.
"""

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# docs/ and docs-site/ links are the docs build's to check, and a test may name a page that is not there.
SKIPPED = ("docs/", "docs-site/", "scripts/tests/", "bootstrap/tests/")
POINTER = re.compile(
    r"(?<![\w/-])(?P<page>docs/[\w./-]+?\.md)"
    r"(?:#(?P<anchor>[\w-]+)|\)?`?, \"?(?P<section>[A-Z][^.\")]{3,60}))?"
)
HEADING = re.compile(r"#+\s+(.*)")
LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def headings(text: str) -> dict[str, str]:
    """Each heading in *text* outside a code fence, lower-cased, by the anchor GitHub gives it."""
    found: dict[str, str] = {}
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        match = None if fenced else HEADING.match(line)
        if match:
            title = LINK.sub(r"\1", match[1]).replace("`", "").strip().lower()
            found[re.sub(r"[^\w\- ]", "", title).replace(" ", "-")] = title
    return found


def broken(text: str, root: Path = REPO_ROOT) -> list[str]:
    """Each pointer in *text* to a page or section *root* does not have, as `line: pointer`."""
    bad = []
    for number, line in enumerate(text.splitlines(), 1):
        for match in POINTER.finditer(line):
            page = root / match["page"]
            if page.is_file():
                known = headings(page.read_text(encoding="utf-8"))
                section = (match["section"] or "").strip().lower()
                if match["anchor"]:
                    ok = match["anchor"] in known
                else:
                    # Prose can follow the section name after a comma.
                    ok = not section or bool(
                        {section, section.split(",")[0]} & set(known.values())
                    )
                if ok:
                    continue
            bad.append(f"{number}: {match[0]}")
    return bad


def tracked() -> list[str]:
    done = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return [p for p in done.stdout.split("\0") if p and not p.startswith(SKIPPED)]


def test_every_docs_pointer_names_a_real_page_and_section() -> None:
    bad = []
    for name in tracked():
        path = REPO_ROOT / name
        # A page's own links are relative to it, and the docs build checks them.
        if path.suffix == ".md" or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        bad += [f"{name}:{one}" for one in broken(text)]
    assert not bad, "docs pointers to nothing:\n" + "\n".join(bad)


@pytest.mark.parametrize(
    ("line", "ok"),
    [
        ("# docs/page.md", True),
        ("# docs/page.md#the-job----acls", True),
        ("# docs/page.md, The job -- ACLs.", True),
        ('# (docs/page.md, "The job -- ACLs").', True),
        ("# (docs/page.md), The job -- ACLs, and more", True),
        ("# docs/page.md, which says more", True),
        ("# dfe-engine/docs/gone.md", True),
        ("# docs/gone.md", False),
        ("# docs/page.md#gone", False),
        ("# docs/page.md#not-a-heading", False),
        ("# docs/page.md, Gone.", False),
    ],
)
def test_a_pointer_is_judged_by_the_page_it_names(
    tmp_path: Path, line: str, ok: bool
) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "page.md").write_text(
        "# Page\n\n## The job -- ACLs\n\n```\n# not a heading\n```\n", encoding="utf-8"
    )
    assert (broken(line, tmp_path) == []) is ok
