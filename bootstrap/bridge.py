#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         bridge.py
#  Purpose:      Read OpenTofu outputs and invoke bootstrap.sh with correct env vars
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Bridge from OpenTofu outputs to bootstrap.sh environment variables.

Usage:
    # From repo root after `tofu apply` in environments/local:
    python3 bootstrap/bridge.py --tf-dir terraform/environments/local

    # Dry-run (shows env vars, runs bootstrap in DFE_DRY_RUN=true mode):
    python3 bootstrap/bridge.py --tf-dir terraform/environments/local --dry-run
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from shutil import which


class TerraformOutputError(RuntimeError):
    """A root's outputs could not be read; the message says why."""


def _find_tf_binary() -> str | None:
    """`tofu`, or None -- a missing one has a fallback, so it is not fatal."""
    return "tofu" if which("tofu") else None


def _outputs_from_state(tf_dir: str) -> dict[str, tuple[str, bool]]:
    """Read outputs straight out of terraform.tfstate.

    The binary is the right reader when it is present -- it honours remote state
    and workspaces. This is for the machine that has the state file but no tofu
    installed, where the alternative is being unable to deploy at all. Local
    state only, and it says so rather than silently reading a stale file.

    Returns each output as (value, sensitive) -- state carries the same
    per-output `sensitive` flag `-json` does, so main()'s summary print can
    mask by that flag rather than guess from the key's name.

    Raises:
        TerraformOutputError: There is no state file, or it cannot be read.
    """
    state = Path(tf_dir) / "terraform.tfstate"
    if not state.is_file():
        raise TerraformOutputError(
            f"tofu is not on PATH, and there is no "
            f"local state to fall back on at {state}"
        )
    try:
        raw = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TerraformOutputError(f"could not read {state}: {exc}") from exc

    outputs = {
        k: (str(v.get("value", "")), bool(v.get("sensitive", False)))
        for k, v in (raw.get("outputs") or {}).items()
        if v.get("value") is not None
    }
    print(
        f"NOTE: no tofu on PATH -- read {len(outputs)} output(s) from "
        f"the LOCAL state file {state}. If this environment uses remote state, "
        f"that file may be stale; install tofu to read authoritatively.",
        file=sys.stderr,
    )
    return outputs


def _required_vars(env_vars: dict[str, str]) -> set[str]:
    """The DFE_* outputs bootstrap.sh cannot run without.

    This mirrors bootstrap.sh's own `required_vars` array and its two backend
    branches, because the two disagreeing turns an early gate into a false
    refusal or a miss that surfaces later and worse.

    DFE_VAULT_ADDR and DFE_VAULT_ROLE_ID are openbao-only: the aws root never
    emits them, and sets DFE_SECRETS_BACKEND=aws-sm instead, where ESO
    authenticates through EKS Pod Identity and needs neither. aws-sm takes
    DFE_SECRETS_REGION in their place -- ESO has no store address to resolve
    without it. none creates no store and takes none of the three.
    """
    required = {
        "DFE_ENV",
        "DFE_CLOUD",
        "DFE_REGION",
        "DFE_DOMAIN",
        "DFE_PROFILE",
        "DFE_REPO_URL",
        "DFE_TARGET_REVISION",
        "DFE_NAMESPACE",
        # Every root emits this one, empty on a brokerless (slim/mesh) profile,
        # which is why its PRESENCE is required here where bootstrap.sh leaves
        # its VALUE optional.
        "DFE_KAFKA_BOOTSTRAP",
    }
    # Blank on any other cloud means the cluster's default StorageClass.
    if env_vars.get("DFE_CLOUD") == "aws":
        required.add("DFE_STORAGE_CLASS")
    # Read only on an external server: an in-cluster ClickHouse is the charts' own service.
    if env_vars.get("DFE_CLICKHOUSE_MODE") == "external":
        required.add("DFE_CLICKHOUSE_HOST")
    # An empty value takes bootstrap.sh's own default: Secrets Manager on aws and
    # openbao elsewhere. `.get(..., default)` alone would read a present-but-empty
    # output as none of the three and drop every check.
    backend = env_vars.get("DFE_SECRETS_BACKEND") or (
        "aws-sm" if env_vars.get("DFE_CLOUD") == "aws" else "openbao"
    )
    if backend == "openbao":
        required |= {"DFE_VAULT_ADDR", "DFE_VAULT_ROLE_ID"}
    elif backend == "aws-sm":
        required |= {"DFE_SECRETS_REGION"}
    return required


def get_tf_outputs(tf_dir: str) -> dict[str, tuple[str, bool]]:
    """Run `tofu output -json` and return name -> (value, sensitive).

    `-json` does not redact a sensitive output -- only the human-readable,
    no-flag `tofu output` display does that (it prints `<sensitive>`).
    The `sensitive` field survives into the JSON right alongside the real
    value, so this reads it there rather than making a second `-raw` call per
    sensitive key that would only ever re-fetch the value this already has.
    Carrying the flag through, rather than discarding it once the value is in
    hand, is what lets main()'s summary print mask by the real flag instead of
    a guess from the key's name.

    With no tofu installed, falls back to reading terraform.tfstate.

    Raises:
        TerraformOutputError: `output -json` failed or printed something that is
            not its JSON, or the state-file fallback could not be read.
    """
    tf_bin = _find_tf_binary()
    if tf_bin is None:
        return _outputs_from_state(tf_dir)
    try:
        result = subprocess.run(
            [tf_bin, "output", "-json"],
            cwd=tf_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise TerraformOutputError(
            f"could not run {tf_bin} output in {tf_dir}: {exc}"
        ) from exc
    if result.returncode != 0:
        raise TerraformOutputError(f"{tf_bin} output failed:\n{result.stderr}")
    try:
        raw = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise TerraformOutputError(
            f"{tf_bin} output -json printed no JSON: {exc}"
        ) from exc
    return {
        k: (str(v["value"]), bool(v.get("sensitive", False))) for k, v in raw.items()
    }


def summary_value(key: str, value: str, sensitive_keys: set[str]) -> str:
    """``value`` as the summary prints it: nothing of a sensitive output."""
    return "[CREDENTIAL_FIELD_REDACTED]" if key in sensitive_keys else value


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bridge OpenTofu outputs to bootstrap.sh"
    )
    parser.add_argument(
        "--tf-dir",
        default="terraform/environments/local",
        help="Path to the OpenTofu root (default: terraform/environments/local)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run bootstrap.sh with DFE_DRY_RUN=true (shows commands without executing)",
    )
    args = parser.parse_args()

    # Resolve paths
    repo_root = Path(__file__).resolve().parent.parent
    tf_dir = (repo_root / args.tf_dir).resolve()
    bootstrap_sh = repo_root / "bootstrap" / "bootstrap.sh"

    if not tf_dir.is_dir():
        print(f"ERROR: OpenTofu root not found: {tf_dir}", file=sys.stderr)
        sys.exit(1)

    if not bootstrap_sh.is_file():
        print(f"ERROR: bootstrap.sh not found: {bootstrap_sh}", file=sys.stderr)
        sys.exit(1)

    print(f"Reading OpenTofu outputs from {tf_dir}...")
    try:
        outputs = get_tf_outputs(str(tf_dir))
    except TerraformOutputError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    # Filter to DFE_* keys only, keeping the sensitive flag tofu reported
    # for each one -- the summary print below masks by that, not by a guess
    # from the key's name.
    env_vars = {k: v for k, (v, _sensitive) in outputs.items() if k.startswith("DFE_")}
    sensitive_keys = {k for k, (_v, sensitive) in outputs.items() if sensitive}

    if not env_vars:
        print("ERROR: No DFE_* outputs found in OpenTofu state.", file=sys.stderr)
        print("Did you run `tofu apply` first?", file=sys.stderr)
        sys.exit(1)

    # Validate required vars
    required = _required_vars(env_vars)
    missing = required - set(env_vars.keys())
    if missing:
        print(
            f"ERROR: Missing required outputs: {', '.join(sorted(missing))}",
            file=sys.stderr,
        )
        sys.exit(1)

    # Show env vars summary
    print(f"\n  {len(env_vars)} DFE_* variables loaded from OpenTofu")
    for k in sorted(env_vars.keys()):
        v = env_vars[k]
        # Masked by tofu's own `sensitive` flag, not by matching the key's
        # name against TOKEN/SECRET/ROLE_ID -- a sensitive output named
        # anything else would otherwise print in the clear here.
        print(f"    {k}={summary_value(k, v, sensitive_keys)}")

    # Merge with current env
    full_env = {**os.environ, **env_vars}

    if args.dry_run:
        full_env["DFE_DRY_RUN"] = "true"
        print("\n  [DRY-RUN mode: bootstrap.sh will print commands without executing]")

    # Execute bootstrap.sh
    print(f"\nExecuting {bootstrap_sh}...\n")
    result = subprocess.run(
        ["bash", str(bootstrap_sh)],
        env=full_env,
    )
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
