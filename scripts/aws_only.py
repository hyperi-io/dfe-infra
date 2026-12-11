#  Project:      dfe-infra
#  File:         aws_only.py
#  Purpose:      Which changed files only an AWS cloud cycle tests, for
#                dfe-stack cloud-delta.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Which changed files in this repository only an AWS cloud cycle tests.

`dfe-stack cloud-delta` splits its reasons with these. A change the k8s deploy
and the docker VM cannot test makes the cloud cycle before GA mandatory. Standard
library only.
"""

import posixpath
import re
from collections.abc import Callable, Iterable, Sequence

# A word naming AWS or one of its services, lowercase, UPPER or Capitalised, so
# `awsRegion` and `EKSCluster` match and `eksctl` or `secret` do not.
_AWS = ("aws", "eks", "karpenter", "msk", "al2023", "irsa", "ebs", "ecr")
_OTHER_CLOUDS = ("gcp", "gke", "google", "azure", "aks", "entra")


def _word_re(words: Iterable[str]) -> re.Pattern[str]:
    spellings = sorted({s for w in words for s in (w, w.upper(), w.capitalize())})
    alternatives = "|".join(map(re.escape, spellings))
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alternatives})(?![a-z0-9])")


_AWS_RE = _word_re(_AWS)
_OTHER_RE = _word_re(_OTHER_CLOUDS)

# The roots a cloud run applies, and the ones it does not.
AWS_TOFU_ROOTS = ("terraform/environments/aws", "terraform/environments/aws-state")
TOFU_ENVIRONMENTS = "terraform/environments/"

# Paths only an AWS deploy reads, though they name no AWS service.
AWS_ONLY_PATHS = ("helm/charts/node-pools/",)

# Trees the k8s deploy and the docker VM deploy too, so only their AWS lines count.
SHARED_TREES = ("helm/", "argocd/", "bootstrap/")

_MODULE_SOURCE = re.compile(r'(?<![\w-])source\s*=\s*"(\.\.?/[^"]+)"')
_PROVIDER_SOURCE = re.compile(r'(?<![\w-])source\s*=\s*"([a-z0-9-]+)/([a-z0-9-]+)"')
_OPENER = re.compile(r"\{\{-?\s*(?:if|with|range|define|else)\b")
_END = re.compile(r"\{\{-?\s*end\b")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

type Reader = Callable[[str], str]


def names_aws(text: str) -> bool:
    """Return True when `text` names AWS or one of its services as a word."""
    return bool(_AWS_RE.search(text))


def names_other_cloud(text: str) -> bool:
    """Return True when `text` names GCP or Azure as a word."""
    return bool(_OTHER_RE.search(text))


def _is_comment(line: str) -> bool:
    return line.strip().startswith(("#", "//", "{{/*", "{{- /*"))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def line_context(lines: Sequence[str], i: int) -> list[str]:
    """Return the lines that decide when line `i` applies, nearest first.

    Those are its indentation parents and the template blocks still open above it.

    Args:
        lines: The file's lines.
        i: The 0-based line.

    Returns:
        The context lines.
    """
    found: list[str] = []
    threshold = _indent(lines[i]) if lines[i].strip() else 1 << 30
    depth = 0
    for line in reversed(lines[:i]):
        if not line.strip():
            continue
        depth += len(_END.findall(line))
        opens = len(_OPENER.findall(line))
        closed = min(depth, opens)
        depth -= closed
        if opens > closed:
            found.append(line)
        elif threshold and not _is_comment(line) and _indent(line) < threshold:
            found.append(line)
            threshold = _indent(line)
    return found


def changed_lines(diff: str) -> dict[str, tuple[list[int], list[int]]]:
    """Map each file in a `git diff -U0` to its removed and added 0-based lines.

    Args:
        diff: The diff, with git's a/ and b/ path prefixes.

    Returns:
        {path: (old lines removed, new lines added)}.
    """
    out: dict[str, tuple[list[int], list[int]]] = {}
    old_path = path = ""
    for line in diff.splitlines():
        if line.startswith("--- "):
            old_path = "" if line == "--- /dev/null" else line[6:]
        elif line.startswith("+++ "):
            path = old_path if line == "+++ /dev/null" else line[6:]
            out.setdefault(path, ([], []))
        elif m := _HUNK.match(line):
            old_start, old_n = int(m.group(1)), int(m.group(2) or 1)
            new_start, new_n = int(m.group(3)), int(m.group(4) or 1)
            removed, added = out[path]
            removed.extend(range(old_start - 1, old_start - 1 + old_n))
            added.extend(range(new_start - 1, new_start - 1 + new_n))
    return out


def aws_line(text: str, numbers: Iterable[int]) -> str | None:
    """Return the first of the 0-based lines that names AWS or sits under a block that does.

    Comment lines are skipped, and so is a binary file.

    Args:
        text: The file's text.
        numbers: The lines that changed.

    Returns:
        "<line number>: <the line or its block>", or None.
    """
    if "\x00" in text:
        return None
    lines = text.splitlines()
    for i in numbers:
        if i >= len(lines) or not lines[i].strip() or _is_comment(lines[i]):
            continue
        if names_aws(lines[i]):
            return f"{i + 1}: {lines[i].strip()[:90]}"
        for ctx in line_context(lines, i):
            if names_aws(ctx):
                return f"{i + 1}: under {ctx.strip()[:80]}"
    return None


def tofu_reach(
    roots: Iterable[str], files: Iterable[str], read: Reader
) -> tuple[set[str], set[str]]:
    """Follow `source = "./..."` from the roots.

    Args:
        roots: The root module directories.
        files: Every path in the tree.
        read: Reads one path's text.

    Returns:
        The directories reached, and the providers they declare as versions.yaml
        keys, `hashicorp/aws` as `hashicorp-aws`.
    """
    by_dir: dict[str, list[str]] = {}
    for f in files:
        if f.endswith(".tf"):
            by_dir.setdefault(posixpath.dirname(f), []).append(f)
    seen: set[str] = set()
    providers: set[str] = set()
    walk = list(roots)
    while walk:
        d = walk.pop()
        if d in seen:
            continue
        seen.add(d)
        for f in by_dir.get(d, []):
            text = read(f)
            for rel in _MODULE_SOURCE.findall(text):
                walk.append(posixpath.normpath(posixpath.join(d, rel)))
            for ns, name in _PROVIDER_SOURCE.findall(text):
                providers.add(f"{ns}-{name}")
    return seen, providers


def aws_tofu(files: Iterable[str], read: Reader) -> tuple[set[str], set[str]]:
    """Return the module directories the AWS roots reach, and the providers only they declare.

    Args:
        files: Every path in the tree.
        read: Reads one path's text.

    Returns:
        (directories, provider keys).
    """
    files = list(files)
    dirs, providers = tofu_reach(AWS_TOFU_ROOTS, files, read)
    others = {
        posixpath.dirname(f)
        for f in files
        if f.startswith(TOFU_ENVIRONMENTS) and f.endswith(".tf")
    } - set(AWS_TOFU_ROOTS)
    _, shared = tofu_reach(others, files, read)
    return dirs, providers - shared


def aws_reason(
    path: str,
    aws_dirs: set[str],
    removed: Iterable[int],
    added: Iterable[int],
    read_old: Reader,
    read_new: Reader,
) -> str | None:
    """Say why a changed file is one only AWS tests, or return None.

    Args:
        path: The file, on a cloud path.
        aws_dirs: Module directories the AWS roots reach.
        removed: Its 0-based lines removed, read at the base.
        added: Its 0-based lines added, read at the candidate.
        read_old: Reads a path at the base.
        read_new: Reads a path at the candidate.

    Returns:
        The reason, or None when the k8s deploy or the docker VM tests it too, or no
        cloud does.
    """
    if "/tests/" in path or path.startswith("tests/"):
        return None
    if path.startswith("terraform/"):
        home = next((d for d in sorted(aws_dirs) if path.startswith(d + "/")), None)
        return f"an AWS root applies {home}" if home else None
    if names_aws(path) or path.startswith(AWS_ONLY_PATHS):
        return "its path is AWS-only"
    if names_other_cloud(path):
        return None
    if not path.startswith(SHARED_TREES):
        return "on a cloud path outside the trees the k8s deploy reads"
    hit = aws_line(read_old(path), removed) or aws_line(read_new(path), added)
    return f"line {hit}" if hit else None
