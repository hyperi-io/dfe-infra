#  Project:      dfe-infra
#  File:         test_aws_only.py
#  Purpose:      Hold aws_only's split of changed files into the ones only an
#                AWS run tests and the ones the k8s deploy tests too.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for scripts/aws_only.py.

python3 -m pytest scripts/tests/test_aws_only.py -q
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import aws_only

_TEMPLATE = """\
apiVersion: v1
kind: ConfigMap
data:
{{- if eq .Values.cloud "aws" }}
  region: {{ .Values.region }}
  {{- if .Values.extra }}
  extra: "1"
  {{- end }}
{{- end }}
  shared: "1"
aws:
  role: x
  # a comment about the role
other:
  key: v
"""


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("aws", True),
        ("awsRegion", True),
        ("EKSCluster", True),
        ("edge-aws.yaml", True),
        ("aws_load_balancer", True),
        ("Karpenter", True),
        ("eksctl", False),
        ("secret", False),
        ("laws", False),
        ("", False),
    ],
)
def test_names_aws_matches_a_word_and_no_substring(text, want):
    assert aws_only.names_aws(text) is want


@pytest.mark.parametrize(
    ("line", "want"),
    [
        (4, '{{- if eq .Values.cloud "aws" }}'),
        (5, 'under {{- if eq .Values.cloud "aws" }}'),
        (7, 'under {{- if eq .Values.cloud "aws" }}'),
        (10, None),
        (12, "under aws:"),
        (13, None),
        (15, None),
        (99, None),
    ],
)
def test_aws_line_reads_the_line_and_the_blocks_around_it(line, want):
    got = aws_only.aws_line(_TEMPLATE, [line - 1])
    if want is None:
        assert got is None
    else:
        assert got == f"{line}: {want}"


def test_aws_line_skips_a_binary_file():
    assert aws_only.aws_line("aws\x00", [0]) is None


def test_changed_lines_reads_hunks_new_files_and_deletions():
    diff = "\n".join(
        [
            "diff --git a/x.yaml b/x.yaml",
            "--- a/x.yaml",
            "+++ b/x.yaml",
            "@@ -3,2 +3 @@",
            "@@ -10,0 +9,3 @@",
            "diff --git a/new.yaml b/new.yaml",
            "--- /dev/null",
            "+++ b/new.yaml",
            "@@ -0,0 +1,2 @@",
            "diff --git a/gone.yaml b/gone.yaml",
            "--- a/gone.yaml",
            "+++ /dev/null",
            "@@ -1 +0,0 @@",
        ]
    )
    assert aws_only.changed_lines(diff) == {
        "x.yaml": ([2, 3], [2, 8, 9, 10]),
        "new.yaml": ([], [0, 1]),
        "gone.yaml": ([0], []),
    }


_TREE = {
    "terraform/environments/aws/main.tf": (
        'module "a" {\n  source = "../../modules/cluster/aws"\n}\n'
        "terraform {\n  required_providers {\n"
        '    aws = { source = "hashicorp/aws" }\n'
        '    random = { source = "hashicorp/random" }\n  }\n}\n'
    ),
    "terraform/modules/cluster/aws/main.tf": 'module "n" {\n  source = "../../naming"\n}\n',
    "terraform/modules/naming/main.tf": "",
    "terraform/modules/oidc/main.tf": "",
    "terraform/environments/local/main.tf": (
        'module "n" {\n  source = "../../modules/naming"\n}\n'
        "terraform {\n  required_providers {\n"
        '    random = { source = "hashicorp/random" }\n  }\n}\n'
    ),
}


def test_aws_tofu_follows_module_sources_and_keeps_aws_only_providers():
    dirs, providers = aws_only.aws_tofu(_TREE, _TREE.__getitem__)
    assert dirs == {
        "terraform/environments/aws",
        "terraform/environments/aws-state",
        "terraform/modules/cluster/aws",
        "terraform/modules/naming",
    }
    assert providers == {"hashicorp-aws"}


@pytest.mark.parametrize(
    ("path", "removed", "added", "want"),
    [
        ("terraform/modules/naming/main.tf", [], [], "an AWS root applies"),
        ("terraform/modules/oidc/main.tf", [], [], None),
        ("terraform/environments/aws/tests/a.tftest.hcl", [], [], None),
        ("bootstrap/templates/storageclass-aws.yaml.tpl", [], [], "path is AWS-only"),
        ("helm/charts/node-pools/Chart.yaml", [], [], "path is AWS-only"),
        ("sizing/targets/azure.yaml", [], [], None),
        ("scripts/render_dial.py", [], [], "outside the trees the k8s deploy reads"),
        ("helm/charts/x/templates/cm.yaml", [], [4], "line 5"),
        ("helm/charts/x/templates/cm.yaml", [9], [], None),
        ("helm/charts/x/templates/cm.yaml", [11], [], "line 12: under aws:"),
    ],
)
def test_aws_reason_splits_a_changed_path(path, removed, added, want):
    dirs, _ = aws_only.aws_tofu(_TREE, _TREE.__getitem__)

    def read(_path: str) -> str:
        return _TEMPLATE

    got = aws_only.aws_reason(path, dirs, removed, added, read, read)
    if want is None:
        assert got is None
    else:
        assert got is not None
        assert want in got
