#  Project:      dfe-infra
#  File:         scripts/dfe_suite/runners.py
#  Purpose:      Which runners a consumer's CI lands on, which sets how many rebuilds overlap.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A consumer's runner mode, picked from repo visibility as hyperi-ci picks it.

A public repo runs free on GitHub-hosted runners and any other repo
self-hosted. A repo whose visibility cannot be read counts as self-hosted, the
mode with the cap.
"""

from dfe_suite.proc import run

FREE = "free"
SELF_HOSTED = "self-hosted"

# A Rust rebuild peaks at about 6 CI jobs on ARC, which fits three 16x32
# runners a node, so self-hosted consumers rebuild this many at a time.
SELF_HOSTED_JOBS = 6


def runner_mode(slug: str) -> tuple[str, str]:
    """The runner mode a consumer's CI resolves to, and why.

    Args:
        slug: ``owner/name`` on GitHub.

    Returns:
        ``(mode, reason)``, the mode :data:`FREE` or :data:`SELF_HOSTED`.
    """
    proc = run(
        ["gh", "repo", "view", slug, "--json", "visibility", "--jq", ".visibility"],
        check=False,
    )
    visibility = proc.stdout.strip().lower() if proc.returncode == 0 else ""
    if visibility == "public":
        return FREE, "a public repo"
    if visibility:
        return SELF_HOSTED, f"a {visibility} repo"
    return SELF_HOSTED, "visibility unreadable, so self-hosted"
