#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         envfile.py
#  Purpose:      Shared KEY=VALUE env-file reader for the repo's tools, so
#                dfe-ops and its subcommands parse an operator's env file the
#                same way instead of each carrying its own copy.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""envfile -- read a flat KEY=VALUE file the way the DFE tools expect.

Deliberately NOT a shell interpreter: no ``$VAR`` expansion and no command
substitution. These are pin/credential files read by automation, not scripts, so
anything that could execute is out of scope by design.

The shape it accepts (matching bootstrap/local.env.example):

  * ``KEY=value``, with an optional ``export `` prefix
  * ``#`` comment lines, blank lines, and a comment after a space at a value's end
  * one layer of surrounding single or double quotes stripped off the value
  * a line with no ``=`` is skipped rather than raising

    from pathlib import Path
    import envfile

    envfile.parse_env_file(Path("bootstrap/.env"))
    # {'DFE_NAMESPACE': 'dfe', 'DFE_PROFILE': 'single'}

    # Several files, later wins:
    envfile.load_env_files(["bootstrap/.env", "local.env"])

A shell script takes a file's values as defaults, leaving what is already set:

    defaults="$(python3 scripts/envfile.py .env)" && eval "${defaults}"

A missing file raises FileNotFoundError -- a tool told to read an env file that
is not there has been mis-invoked, and silently returning {} would show up much
later as a confusing failure.

stdlib only.
"""

import os
import re
import shlex
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

QUOTED = re.compile(r"""(["'])(?P<value>.*?)\1\s*(?:#.*)?""")


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a flat KEY=VALUE env file into a dict.

    Args:
        path: Path to the env file.

    Returns:
        Mapping of variable name to value, in file order.

    Raises:
        FileNotFoundError: The file does not exist.
    """
    out: dict[str, str] = {}
    for raw in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip()
        if quoted := QUOTED.fullmatch(val):
            val = quoted["value"]
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0]
        out[key.strip()] = val
    return out


def load_env_files(
    paths: Iterable[str | Path], into: dict[str, str] | None = None
) -> dict[str, str]:
    """Merge several env files into one mapping, later files winning.

    Args:
        paths: Env files to read, in precedence order (last wins).
        into: Existing mapping to merge into, updated in place. A new dict when
            omitted.

    Returns:
        The merged mapping (``into`` itself when one was given).

    Raises:
        FileNotFoundError: Any of the files does not exist.
    """
    merged = {} if into is None else into
    for path in paths:
        merged.update(parse_env_file(Path(path)))
    return merged


def export_lines(values: Mapping[str, str], environ: Mapping[str, str]) -> list[str]:
    """The ``export`` commands that fill in what ``environ`` leaves unset or empty.

    Args:
        values: Variables read from an env file.
        environ: The environment the file must not overwrite.

    Returns:
        One shell-quoted ``export`` command for each variable to set.

    Raises:
        ValueError: A name is not a shell identifier.
    """
    lines = []
    for key, value in values.items():
        if not (key.isascii() and key.isidentifier()):
            # The text before the = may be part of a secret that ran onto a second line.
            raise ValueError("a line has no variable name before its =")
        if not environ.get(key):
            lines.append(f"export {key}={shlex.quote(value)}")
    return lines


if __name__ == "__main__":
    try:
        print("\n".join(export_lines(parse_env_file(Path(sys.argv[1])), os.environ)))
    except (OSError, ValueError) as exc:
        sys.exit(f"ERROR: {sys.argv[1]}: {exc}")
