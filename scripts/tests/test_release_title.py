#  Project:      dfe-infra
#  File:         test_release_title.py
#  Purpose:      Hold dfe-stack's release title to the one hyperi-ci prints.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A named release's title and notes line match `hyperi-ci release-title`.

release.yml takes both from dfe-stack, because its job can push tags and packages.
helm-lint.yml sets HYPERI_CI to the pinned command.
"""

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
HYPERI_CI = os.environ.get("HYPERI_CI") or shutil.which("hyperi-ci") or ""

_loader = importlib.machinery.SourceFileLoader(
    "dfe_stack_title", str(REPO_ROOT / "scripts" / "dfe-stack")
)
_spec = importlib.util.spec_from_loader("dfe_stack_title", _loader)
stack = importlib.util.module_from_spec(_spec)
_loader.exec_module(stack)

NAMED = {
    version: block
    for version, block in stack.load_root()["stacks"].items()
    if block.get("name") and block.get("maturity") == "release"
}


def _hyperi_ci_title(version: str, name: str, *flags: str) -> str:
    command = [HYPERI_CI, "release-title", "--product", "DFE"]
    command += ["--version", version, "--name", name, *flags]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def test_versions_yaml_names_a_release_and_a_hotfix() -> None:
    assert any("-fix." in version for version in NAMED)
    assert any("-" not in version for version in NAMED)


@pytest.mark.skipif(not HYPERI_CI, reason="hyperi-ci is not installed")
@pytest.mark.parametrize("version", sorted(NAMED))
def test_the_title_and_notes_match_hyperi_ci(version: str) -> None:
    name = str(NAMED[version]["name"])
    title = stack.release_title(version, NAMED[version])
    assert title == _hyperi_ci_title(version, name)
    # release.yml writes the notes line as "This is <title>."
    assert f"This is {title}." == _hyperi_ci_title(version, name, "--notes")
