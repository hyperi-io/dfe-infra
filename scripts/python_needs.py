#  Project:      dfe-infra
#  File:         scripts/python_needs.py
#  Purpose:      Name the Python and packages the repo's tools need, on a Python
#                too old to run them
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The Python that dfe-ops and bootstrap.sh need, and what this one lacks.

ruff.toml holds this file, scripts/dfe-ops and bootstrap/check_tools.py to
Python 3.9 syntax, because a SyntaxError in any of them would reach the operator
before the sentence `problem` returns.
"""

from __future__ import annotations

import importlib.util
import sys

MINIMUM = (3, 14)
# Each package's name on PyPI, and what a script imports.
PACKAGES = (("PyYAML", "yaml"), ("ruamel.yaml", "ruamel.yaml"))


def _installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:
        # What a dotted name raises when its parent is absent.
        return False


def problem() -> str:
    """What this interpreter lacks, as a sentence each for the need and the finding, or empty."""
    lacks = [name for name, module in PACKAGES if not _installed(module)]
    if sys.version_info >= MINIMUM and not lacks:
        return ""
    version = ".".join(str(part) for part in sys.version_info[:3])
    packages = f", without {' and '.join(lacks)}" if lacks else ""
    return (
        "DFE needs Python 3.14 or later with PyYAML and ruamel.yaml. "
        f"{sys.executable} is Python {version}{packages}."
    )
