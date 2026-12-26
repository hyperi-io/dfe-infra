#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         scripts/cycle_backend.py
#  Purpose:      Apply a managed-backend overlay to a cloud-cycle dial, so one
#                run picks its brokers, datastore and names without editing
#                the dial.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""cycle_backend -- which backend one guarded cloud cycle runs against.

    python3 scripts/cycle_backend.py --list
    python3 scripts/cycle_backend.py --dial "$RUNNER_TEMP/deployment.yaml" --backend msk

`default` leaves the dial as the e2e-runner environment wrote it. Every other
backend is a committed overlay, `scripts/cycle-backends/<backend>.yaml`, written
in the dial's own YAML subset: a key the overlay sets replaces the dial's, and a
map merges into the map below it. The overlay commits the SHAPE only. A value
written `env:<NAME>` is read from the environment, because an account-specific
value -- a host, a cluster id -- is an e2e-runner secret and this repository's
logs are public; an unset one refuses the run by name before anything renders.

`--run-name <name>` gives the run names of its own, so it can be up beside another:

    python3 scripts/cycle_backend.py --dial "$RUNNER_TEMP/deployment.yaml" --run-name r2

The dial is rewritten in place at mode 0600, since it can now hold those values.
What is printed is the dotted path of every key that changed, never a value.
"""

import argparse
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

import cloud_run
import private_file
import render_dial
from yaml_subset import YamlSubsetError, at
from yaml_subset import parse as parse_yaml_subset

OVERLAYS = Path(__file__).resolve().parent / "cycle-backends"
DEFAULT = "default"
ENV_PREFIX = "env:"

# One DNS label.
RUN_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,10}[a-z0-9])?$")
# Folders under the secrets path that dfe-engine writes and external-secrets pushes to. A teardown deletes all of each.
SECRET_FOLDERS = ("engine", "pki")
# ECR takes 30 characters of <namespace>/<upstream>.
REGISTRY_NAMESPACE_MAX = 29 - max(
    len(upstream)
    for upstream in (
        *render_dial.REGISTRY_CACHE_UPSTREAMS,
        *render_dial.REGISTRY_CACHE_CREDENTIALED,
    )
)
# The zones a deployment publishes in. dns.private_zone stays, because it answers in the run's own VPC alone.
ZONES = (
    ("dns", "public_zone"),
    ("k8s", "domain"),
    ("edge", "product", "domain"),
    ("edge", "aws", "public_zone"),
)

PUBLIC_ZONES = (("dns", "public_zone"), ("edge", "aws", "public_zone"))

type Tree = dict[str, object]


class BackendError(ValueError):
    """A backend, overlay or dial this script refuses to combine."""


def available() -> tuple[str, ...]:
    """Every backend a run may name: `default`, then each committed overlay."""
    return (DEFAULT, *sorted(path.stem for path in OVERLAYS.glob("*.yaml")))


def load_overlay(backend: str) -> Tree:
    """The overlay tree for `backend`, empty for `default`.

    Raises:
        BackendError: The backend has no overlay, or the overlay is outside the subset.
    """
    if backend == DEFAULT:
        return {}
    if backend not in available():
        raise BackendError(
            f"no backend {backend!r} -- choose one of {', '.join(available())}"
        )
    path = OVERLAYS / f"{backend}.yaml"
    try:
        return parse_yaml_subset(path.read_text(encoding="utf-8"), source=str(path))
    except YamlSubsetError as error:
        raise BackendError(str(error)) from error


def resolve(tree: Tree, env: Mapping[str, str]) -> Tree:
    """`tree` with every `env:<NAME>` value read from `env`.

    Raises:
        BackendError: Naming every referenced variable that is unset or empty.
    """
    missing: list[str] = []

    def walk(node: Tree, path: tuple[str, ...]) -> Tree:
        out: Tree = {}
        for key, value in node.items():
            here = (*path, key)
            if isinstance(value, dict):
                out[key] = walk(value, here)
            elif isinstance(value, str) and value.startswith(ENV_PREFIX):
                name = value.removeprefix(ENV_PREFIX)
                if not env.get(name):
                    missing.append(f"{name} (for {'.'.join(here)})")
                out[key] = env.get(name, "")
            else:
                out[key] = value
        return out

    resolved = walk(tree, ())
    if missing:
        raise BackendError(
            "the e2e-runner environment does not set " + ", ".join(missing)
        )
    return resolved


def _run_zones(zones: set[str], run: str) -> dict[str, str]:
    """Each of a dial's zones to the run's own, which sits beside it and never under it.

    A resolver holding the dial's zone would ask its name servers for a name under it. A zone
    inside another of the dial's moves with that one.
    """
    moved: dict[str, str] = {}
    for zone in sorted(zones, key=len):
        parent = next((held for held in moved if zone.endswith(f".{held}")), None)
        if parent:
            moved[zone] = zone.removesuffix(parent) + moved[parent]
        else:
            moved[zone] = f"{run}-{zone}"
    return moved


def name_overlay(dial: Tree, run: str) -> Tree:
    """The overlay that gives `dial` names no other run of it holds.

    Raises:
        BackendError: `run` is not a short DNS label, names a folder every deployment keeps
            secrets in, or makes a registry cache name ECR rejects, or the dial names no
            deployment.
    """
    if not RUN_NAME.match(run):
        raise BackendError(
            f"run name {run!r} must be 1 to 12 lower-case letters, digits or '-', "
            "starting and ending with a letter or digit"
        )

    if run in SECRET_FOLDERS:
        raise BackendError(
            f"run name {run!r} is a folder every deployment keeps secrets in -- choose another"
        )

    def text(*path: str) -> str:
        value = at(dial, path)
        return value.strip() if isinstance(value, str) else ""

    name = text("metadata", "name")
    if not name:
        raise BackendError("the dial sets no metadata.name")
    # Beside the dial's own path, never under it, where that deployment's roles would reach.
    secrets = text("secrets", "ref") or cloud_run.SECRETS_PROJECT
    env = text("k8s", "env")
    if env and cloud_run.secrets_path(f"{secrets}/{run}", env).startswith(
        f"{cloud_run.secrets_path(text('secrets', 'ref'), env)}/"
    ):
        raise BackendError(
            f"run name {run!r} puts the run's secrets inside the dial's own -- choose another"
        )
    folder, _, state = text("state", "key").rpartition("/")
    cache = f"{text('registry_cache', 'namespace') or name}-{run}"
    caches = text("registry_cache", "enabled") != "false"
    if caches and len(cache) > REGISTRY_NAMESPACE_MAX:
        raise BackendError(
            f"run name {run!r} makes the registry cache {cache!r}, {len(cache)} characters, and "
            f"ECR takes {REGISTRY_NAMESPACE_MAX} -- choose a shorter run name or a shorter "
            "registry_cache.namespace"
        )
    for path in PUBLIC_ZONES:
        zone = text(*path)
        # The run's zone sits beside this one so the parent has to be a zone somebody owns.
        if zone and zone.count(".") < 2:
            raise BackendError(
                f"{'.'.join(path)} is {zone}, a registered domain, so run {run!r} would get "
                f"{run}-{zone}, a domain nobody registered -- give the dial a subdomain"
            )
    zones = _run_zones({text(*zone) for zone in ZONES if text(*zone)}, run)
    moved = {
        ("metadata", "name"): f"{name}-{run}",
        ("secrets", "ref"): f"{secrets}/{run}",
        ("state", "key"): "/".join(part for part in (folder, run, state) if part),
        **{zone: zones[text(*zone)] for zone in ZONES if text(*zone)},
    }
    if text("registry_cache", "namespace"):
        moved["registry_cache", "namespace"] = cache
    overlay: Tree = {}
    for path, value in moved.items():
        node = overlay
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
    return overlay


def _is_empty_map(value: object) -> bool:
    """The subset writes an empty map as `{}` or leaves it blank."""
    return value == {} or (isinstance(value, str) and value.strip() in ("", "{}"))


def merge(dial: Tree, overlay: Tree, under: tuple[str, ...] = ()) -> list[str]:
    """Merge `overlay` into `dial` in place; return the dotted path of each key changed.

    Raises:
        BackendError: The overlay puts a scalar over a map, or a map over a scalar
            that is not an empty map -- either would drop part of the dial silently.
    """
    changed: list[str] = []
    for key, value in overlay.items():
        here = (*under, key)
        label = ".".join(here)
        current = dial.get(key)
        if isinstance(value, dict):
            if isinstance(current, dict):
                changed += merge(current, value, here)
                continue
            if current is not None and not _is_empty_map(current):
                raise BackendError(
                    f"the overlay makes {label} a map, and the dial holds a value there"
                )
            branch: Tree = {}
            dial[key] = branch
            changed += merge(branch, value, here)
            continue
        if isinstance(current, dict):
            raise BackendError(
                f"the overlay makes {label} a value, and the dial holds a map there"
            )
        if current != value:
            dial[key] = value
            changed.append(label)
    return changed


def _quoted(value: str, label: str) -> str:
    """One scalar in the quoting the subset reads back unchanged."""
    if "\n" in value:
        raise BackendError(
            f"{label} holds a line break, which the dial's YAML subset cannot carry"
        )
    if '"' not in value:
        return f'"{value}"'
    if "'" not in value:
        return f"'{value}'"
    raise BackendError(
        f"{label} holds both quote characters, which the dial's YAML subset cannot carry"
    )


def dump(tree: Tree, under: tuple[str, ...] = (), indent: int = 0) -> str:
    """`tree` in the dial's YAML subset, every scalar quoted."""
    lines: list[str] = []
    pad = "  " * indent
    for key, value in tree.items():
        here = (*under, key)
        if isinstance(value, dict):
            if value:
                lines.append(f"{pad}{key}:")
                lines.append(dump(value, here, indent + 1).rstrip("\n"))
            else:
                lines.append(f"{pad}{key}: {{}}")
        else:
            lines.append(f"{pad}{key}: {_quoted(str(value), '.'.join(here))}")
    return "\n".join(lines) + "\n"


def apply(
    dial_path: Path, backend: str, env: Mapping[str, str], run_name: str = ""
) -> list[str]:
    """Rewrite the dial at `dial_path` for `backend` and `run_name` and return the keys changed."""
    overlay = resolve(load_overlay(backend), env)
    if not overlay and not run_name:
        return []
    try:
        dial = parse_yaml_subset(
            dial_path.read_text(encoding="utf-8"), source=str(dial_path)
        )
    except YamlSubsetError as error:
        raise BackendError(str(error)) from error
    changed = merge(dial, overlay)
    if run_name:
        changed += merge(dial, name_overlay(dial, run_name))
    private_file.write_private(dial_path, dump(dial))
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="cycle_backend.py",
        description="Apply a managed-backend overlay to a cloud-cycle dial, in place.",
    )
    parser.add_argument("--dial", type=Path, help="the dial to rewrite")
    parser.add_argument(
        "--backend", default=DEFAULT, help=f"one of {', '.join(available())}"
    )
    parser.add_argument(
        "--run-name",
        default="",
        help="give this run names of its own, so it can be up beside another",
    )
    parser.add_argument(
        "--list", action="store_true", help="print every backend and stop"
    )
    args = parser.parse_args()

    if args.list:
        print("\n".join(available()))
        return 0
    if args.dial is None:
        parser.error("--dial is required unless --list is given")
    try:
        changed = apply(args.dial, args.backend, os.environ, args.run_name)
    except (BackendError, OSError) as error:
        print(f"cycle_backend: {error}. Nothing was created.", file=sys.stderr)
        return 1
    if args.backend == DEFAULT and not args.run_name:
        print(
            "cycle_backend: default -- the dial runs as the e2e-runner environment wrote it",
            file=sys.stderr,
        )
    else:
        print(
            f"cycle_backend: {args.backend} {args.run_name}".rstrip()
            + f" set {len(changed)} dial key(s): "
            + (", ".join(changed) or "none, the dial already matched"),
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
