#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_required_values.py
#  Purpose:      Every layer 2 Application fails its sync on a missing required file or cluster fact
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The required-values source each layer 2 ApplicationSet carries.

python3 -m pytest scripts/tests/test_required_values.py -q
"""

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import dfe_ops_upgrade as upgrade  # noqa: E402

CHART = REPO_ROOT / "helm" / "charts" / "required-values"
APPSETS = REPO_ROOT / "argocd" / "appsets"
PROFILES = REPO_ROOT / "argocd" / "values"
# The appsets whose Applications read the deploy repo's values with ignoreMissingValueFiles.
SOURCES = {"apps": 1, "data": 1, "edge": 2, "platform": 1}
FACTS = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))[
    "requiredFacts"
]


def _required_sources(name: str) -> list[dict]:
    """The required-values sources in one layer 2 appset file."""
    text = (APPSETS / f"layer2-{name}.yaml").read_text(encoding="utf-8")
    return [
        source
        for doc in yaml.safe_load_all(text)
        if doc and doc["kind"] == "ApplicationSet"
        for source in doc["spec"]["template"]["spec"].get("sources", [])
        if source.get("path") == "helm/charts/required-values"
    ]


@pytest.mark.parametrize("name", SOURCES)
def test_each_appset_carries_the_source_and_hands_it_every_fact(name: str) -> None:
    sources = _required_sources(name)
    assert len(sources) == SOURCES[name]
    for source in sources:
        assert "ignoreMissingValueFiles" not in source["helm"]
        # Helm refuses a release name past 53, and Argo CD would use the Application's
        assert source["helm"]["releaseName"] == "required-values"
        handed = dict(
            re.findall(
                r'"(\w+)" \(index \$a "dfe\.hyperi\.io/(\w+)"\)',
                source["helm"]["values"],
            )
        )
        assert handed == {fact: fact for fact in FACTS}


# The appsets that read a profile's required files: apps for the engine's topic partitions.
@pytest.mark.parametrize("name", ["apps", "data"])
@pytest.mark.parametrize(
    "path", sorted(PROFILES.glob("profile-*.yaml")), ids=lambda p: p.stem
)
def test_an_appset_names_each_file_its_profile_requires(path: Path, name: str) -> None:
    profile = path.stem.removeprefix("profile-")
    required = yaml.safe_load(path.read_text(encoding="utf-8"))["requiredFiles"]
    assert upgrade.required_files(profile) == required
    (source,) = _required_sources(name)
    named = [
        file
        for entry in source["helm"]["valueFiles"]
        for file in re.findall(
            r'if eq \(index \.metadata\.annotations "dfe\.hyperi\.io/profile"\) '
            rf'"{profile}" }}}}\$values/([^{{]+){{{{',
            entry,
        )
    ]
    assert named == required


@pytest.mark.requires_tool("helm")
@pytest.mark.parametrize("blank", [None, *FACTS])
def test_the_chart_emits_nothing_and_names_a_blank_fact(blank: str | None) -> None:
    # An annotation the cluster secret lacks reaches the chart as an empty string.
    facts = {fact: "" if fact == blank else "x" for fact in FACTS}
    done = subprocess.run(
        ["helm", "template", "x", str(CHART), "-f", "-"],
        input=yaml.safe_dump({"facts": facts}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if blank is None:
        assert done.returncode == 0, done.stderr
        assert not any(yaml.safe_load_all(done.stdout))
    else:
        assert done.returncode != 0
        assert f"no value for dfe.hyperi.io/{blank} --" in done.stderr
