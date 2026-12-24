#  Project:      dfe-infra
#  File:         scripts/dfe_suite/rebuild.py
#  Purpose:      Move one consumer onto a new producer version and release it.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Rebuilding a consumer: bump the pin, regenerate what the pin feeds, gate, land.

Two shapes, one story. A Rust consumer takes a precise ``cargo update`` and
re-emits the Dockerfile its deployment contract owns; a Python
consumer moves the constraint floor, relocks, and proves the lock resolved the
version that was asked for rather than a stale one a ``>=`` floor still admits.

Both take the ``package`` to bump, defaulting to scalo so the compatibility
CLI is unchanged. A caller that has the graph passes the producer node's own
``package``: the rebuilds are otherwise a scalo-shaped hole that would rewrite
scalo's pin whichever producer released.

Both end the same way: a staged change lands through
:func:`hyperi_ai.suite.landing.land_via_pr`, and the release is followed to a
moved artefact. A caller that passes ``on_landed`` takes the release instead:
the change lands with no trailer and the caller gets the command that releases it.

A Rust consumer with ``build.skip_optimize`` set cannot release through the
merge: hyperi-ci refuses a stable build with its optimisation stage skipped
unless the run carries the per-run ``release-unoptimized`` input, and a push
event carries no inputs. So when the consumer's ``.hyperi-ci.yaml`` sets it, or
``release_unoptimized`` forces it, the change lands with no trailer and is
released through one consented ``workflow_dispatch`` instead.

No chart is regenerated: hyperi-ci assembles the published one from the
deployment contract when the release is cut.

The local Rust gate builds every feature, less any the consumer's suite.yaml
node lists under ``local_gate_exclude_features`` -- a feature that links a
system library the host may lack -- and every feature that turns one on.

The release run is followed for the node's ``release_timeout_minutes``, else
the language default, because one consumer's optimised build outlasts the
default by hours.

Cargo builds into the checkout's own ``target/`` unless
``SCALO_REBUILD_TARGET`` names another directory. Every cargo call that compiles
runs on the host hyperi-ai's ``remote.host`` names, through ``hyperi-ai remote
run``, so a workstation never builds a Rust app itself.
"""

import base64
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from dfe_suite.artefacts import Artefact
from dfe_suite.graph import load_graph
from dfe_suite.landing import (
    CI_WORKFLOW_FILE,
    _slugify,
    dispatch_release,
    follow_release,
    land_via_pr,
)
from dfe_suite.proc import (
    DEFAULT_ORG,
    RUN_TIMEOUT_PYTHON,
    RUN_TIMEOUT_RUST,
    FleetError,
    require_tools,
    run,
    say,
)
from dfe_suite.repos import (
    git,
    has_staged_changes,
    repo_slug,
    sync_main,
)


def _offload_host() -> str:
    """The host hyperi-ai sends builds to (its ``remote.host``), empty when there is none."""
    if shutil.which("hyperi-ai") is None:
        return ""
    found = run(["hyperi-ai", "config", "get", "remote.host"], check=False)
    host = found.stdout.strip() if found.returncode == 0 else ""
    return "" if host in ("", "self") else host


def _offloaded(argv: list[str]) -> list[str]:
    """``argv`` run through ``hyperi-ai remote run`` when an offload host is set."""
    return ["hyperi-ai", "remote", "run", "--", *argv] if _offload_host() else argv


def _cargo(
    argv: list[str], *, repo: Path, check: bool = True, capture: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run a cargo command that compiles, on the offload host when there is one."""
    return run(_offloaded(["cargo", *argv]), cwd=repo, check=check, capture=capture)


def _cargo_line(
    line: str, *, repo: Path, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run a shell line whose stdout is its result, so it comes back from an offload host too."""
    return run(_offloaded(["sh", "-c", line]), cwd=repo, check=check)


def _emit_dockerfile(repo: Path, app: str, against: str = "its new pins") -> None:
    """Regenerate the committed Dockerfile from the app's deployment contract.

    Three spellings are tried because the fleet has not standardised on one;
    collapse this to a single call once every app emits to stdout. ``--bin``
    disambiguates the apps that ship a second binary (pgo-driver). Each one's
    Dockerfile arrives on stdout, so a half-failed run cannot truncate the
    committed one.

    Args:
        repo: The consumer checkout.
        app: The binary that emits the Dockerfile.
        against: What the app was just moved to, e.g. ``scalo 2.14.37``, named
            when the app fails to compile.

    Raises:
        FleetError: If no spelling produced a Dockerfile. It quotes the tail of
            the first spelling's stderr, and says the app does not compile when
            cargo exits 101 over a rustc error.
    """
    base = shlex.join(["cargo", "run", "--quiet", "--bin", app, "--"])
    scratch = "f=$(mktemp) && trap 'rm -f \"$f\"' EXIT &&"
    failures: list[subprocess.CompletedProcess[str]] = []
    for line in (
        f"{base} emit-dockerfile",
        f'{scratch} {base} --emit-dockerfile "$f" >&2 && cat "$f"',
        f'{scratch} {base} emit-dockerfile "$f" >&2 && cat "$f"',
    ):
        emitted = _cargo_line(line, repo=repo, check=False)
        if emitted.returncode == 0 and emitted.stdout.strip():
            (repo / "Dockerfile").write_text(
                emitted.stdout, encoding="utf-8", newline="\n"
            )
            return
        failures.append(emitted)
    first = failures[0]
    tail = "\n".join(first.stderr.strip().splitlines()[-_STDERR_TAIL_LINES:])
    if first.returncode == 101 and _RUSTC_ERROR.search(first.stderr):
        raise FleetError(f"{app} does not compile against {against}:\n{tail}")
    raise FleetError(
        f"cannot regenerate the Dockerfile for {app}: every emit spelling failed,"
        f" the first exiting {first.returncode}:\n{tail or '(no stderr)'}"
    )


_STDERR_TAIL_LINES = 40

_RUSTC_ERROR = re.compile(r"^error\[E\d{4}\]", re.MULTILINE)

# cargo names the package it could not fit as `name` or `name = "req"`.
_CARGO_CONFLICT = re.compile(
    r"failed to select a version for (?:the requirement )?`([\w-]+)"
)


def _relock(repo: Path, package: str, version: str) -> None:
    """Move ``package`` to exactly ``version`` in Cargo.lock.

    ``-p package --precise`` holds every other locked package, so it fails when
    the new version raises a transitive floor above the lock. Each package cargo
    names as the conflict is updated within its declared ranges, then the
    precise update runs again. cargo rejects ``--recursive`` beside
    ``--precise``.

    Raises:
        FleetError: If the update still fails, or names a package already lifted.
    """
    precise = ["cargo", "update", "-p", package, "--precise", version]
    if run(precise, cwd=repo, check=False).returncode == 0:
        return
    # The lock may still pin the crate as a PATH source from a local
    # verification build, and --precise then fails with "did not match any
    # packages". `cargo fetch` re-resolves it from crates.io first.
    run(["cargo", "fetch"], cwd=repo, capture=False)
    lifted: set[str] = set()
    while True:
        tried = run(precise, cwd=repo, check=False)
        if tried.returncode == 0:
            return
        conflict = _CARGO_CONFLICT.search(tried.stderr)
        if conflict is None or conflict.group(1) in lifted:
            raise FleetError(
                f"cannot lock {package} {version}:\n{tried.stderr.strip()}"
            )
        lifted.add(conflict.group(1))
        say(f"update {conflict.group(1)} so {package} {version} fits the lock")
        run(["cargo", "update", "-p", conflict.group(1)], cwd=repo)


def _relock_detached(repo: Path, package: str, version: str) -> None:
    """Move every tracked Cargo.lock below the root, such as fuzz/'s.

    Each belongs to a manifest outside the workspace, which the bump doesn't reach.

    Raises:
        FleetError: If ``package`` cannot be locked, or a lock cannot be resolved.
    """
    for tracked in git("ls-files", "--", "*/Cargo.lock", cwd=repo).splitlines():
        lock = repo / tracked
        say(f"refresh {tracked}")
        if f'name = "{package}"\n' in lock.read_text(encoding="utf-8"):
            _relock(lock.parent, package, version)
        else:
            run(["cargo", "metadata", "--format-version", "1"], cwd=lock.parent)


def _config_schema(repo: Path, app: str) -> None:
    """Write the app's config-schema.* and capability-catalog.* into docs/.

    An offload host writes them into its own copy of the tree, so they come back
    as a tar on stdout.
    """
    argv = ["run", "--quiet", "--bin", app, "--", "config-schema", "--dir", "docs"]
    if not _offload_host():
        _cargo(argv, repo=repo, capture=False)
        return
    line = f"{shlex.join(['cargo', *argv])} >&2 && tar -C docs -cf - . | base64 -w0"
    packed = base64.b64decode(_cargo_line(line, repo=repo).stdout)
    with tarfile.open(fileobj=io.BytesIO(packed)) as docs:
        docs.extractall(repo / "docs", filter="data")


# Where a Rust rebuild's clippy and tests run: here, or in the PR's own CI.
GATE_LOCAL = "local"
GATE_PR_CI = "pr-ci"
GATES = (GATE_LOCAL, GATE_PR_CI)

# The suite.yaml node key naming the features the local gate leaves out.
_GATE_EXCLUDE_KEY = "local_gate_exclude_features"

# The suite.yaml node key giving how many minutes a release run is followed.
_RELEASE_TIMEOUT_KEY = "release_timeout_minutes"

# The dfe-infra checkout this module ships in, so the gate reads the suite.yaml
# that matches the tool reading it.
_SUITE_CHECKOUT = Path(__file__).resolve().parents[2]


def _suite_node(app: str) -> dict:
    """The consumer's suite.yaml node, or an empty one when it is not a member.

    Args:
        app: The consumer's node name, which is its checkout directory name.

    Raises:
        FleetError: If the graph cannot be read.
    """
    nodes = load_graph(dfe_infra=_SUITE_CHECKOUT).get("nodes")
    node = nodes.get(app) if isinstance(nodes, dict) else None
    return node if isinstance(node, dict) else {}


def _gate_exclusions(app: str) -> list[str]:
    """The features the consumer's suite.yaml node keeps out of the local gate.

    Args:
        app: The consumer's node name, which is its checkout directory name.

    Returns:
        ``package/feature`` entries; empty when the app is not a suite member
        or its node excludes nothing.

    Raises:
        FleetError: If the graph cannot be read, or the key holds anything but
            a list of ``package/feature`` entries.
    """
    excluded = _suite_node(app).get(_GATE_EXCLUDE_KEY, [])
    well_formed = isinstance(excluded, list) and all(
        isinstance(entry, str) and "/" in entry for entry in excluded
    )
    if not well_formed:
        raise FleetError(
            f"suite.yaml node {app}: {_GATE_EXCLUDE_KEY} is {excluded!r}, not a "
            f"list of package/feature entries"
        )
    return excluded


def _release_timeout(node: dict, app: str, default: int) -> int:
    """Seconds to follow the consumer's release run before giving up on it.

    Args:
        node: The consumer's suite.yaml node, from :func:`_suite_node`.
        app: The consumer's node name, for the refusal message.
        default: Seconds to wait when the node sets no ``release_timeout_minutes``,
            which includes an app that is not a suite member.

    Returns:
        The node's ``release_timeout_minutes`` in seconds, else ``default``.

    Raises:
        FleetError: If the key holds anything but a positive whole number of
            minutes, as a quoted string.
    """
    minutes = node.get(_RELEASE_TIMEOUT_KEY)
    if minutes is None:
        return default
    text = minutes if isinstance(minutes, str) else ""
    if not re.fullmatch(r"[1-9][0-9]*", text):
        raise FleetError(
            f"suite.yaml node {app}: {_RELEASE_TIMEOUT_KEY} is {minutes!r}, not a "
            f"positive whole number of minutes in double quotes"
        )
    return int(text) * 60


def _gate_features(repo: Path, excluded: Sequence[str]) -> list[str]:
    """The cargo feature flags the local gate builds with.

    ``--all-features``, unless the node excludes some. Then every feature of
    every workspace member is named instead, less each excluded one and each
    feature that turns one on, so an umbrella such as ``full`` cannot bring it
    back; ``--no-default-features`` stops a ``default`` doing the same.

    Args:
        repo: The consumer checkout.
        excluded: ``package/feature`` entries, from :func:`_gate_exclusions`.

    Returns:
        The flags that follow ``--workspace``.

    Raises:
        FleetError: If ``cargo metadata`` does not describe the workspace, or an
            entry names a feature no workspace member has.
    """
    if not excluded:
        return ["--all-features"]
    argv = ["cargo", "metadata", "--format-version", "1", "--no-deps"]
    try:
        packages = json.loads(run(argv, cwd=repo).stdout)["packages"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise FleetError(
            f"{shlex.join(argv)} in {repo} did not describe the workspace: {exc}"
        ) from exc

    features: dict[str, dict[str, list[str]]] = {}
    # A feature names a dependency by its key in Cargo.toml, which a rename changes.
    members_by_key: dict[str, dict[str, str]] = {}
    for package in packages:
        features[package["name"]] = package.get("features") or {}
        members_by_key[package["name"]] = {
            dep.get("rename") or dep["name"]: dep["name"]
            for dep in package.get("dependencies") or []
        }
    for entry in excluded:
        member, _, feature = entry.partition("/")
        if feature not in features.get(member, {}):
            raise FleetError(
                f"suite.yaml keeps {entry} out of the {repo.name} gate, but no "
                f"workspace member of {repo} has that feature"
            )

    dropped = set(excluded)

    def turns_on_dropped(member: str, feature: str, seen: set[str]) -> bool:
        name = f"{member}/{feature}"
        if name in dropped:
            return True
        if name in seen:
            return False
        seen.add(name)
        for value in features[member].get(feature, []):
            if value.startswith("dep:"):
                continue
            key, slash, target = value.partition("/")
            if not slash:
                if turns_on_dropped(member, value, seen):
                    return True
                continue
            other = members_by_key[member].get(key.removesuffix("?"))
            if other in features and turns_on_dropped(other, target, seen):
                return True
        return False

    kept: list[str] = []
    for member in sorted(features):
        for feature in sorted(features[member]):
            if not turns_on_dropped(member, feature, set()):
                kept.append(f"{member}/{feature}")
    return ["--no-default-features", "--features", ",".join(kept)]


# The per-run consent hyperi-ci needs before it releases a build whose
# optimisation stage was skipped. Neither has a repo variable or config key.
_CONSENT_INPUTS = ("skip-optimize", "release-unoptimized")

_EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)


# Releases main's HEAD, run from a checkout of the consumer.
HYPERI_CI_RELEASE = ["hyperi-ci", "release"]


def _unoptimized_dispatch(slug: str) -> list[str]:
    """The ``gh workflow run`` that releases main's HEAD with the consent set."""
    argv = ["gh", "workflow", "run", CI_WORKFLOW_FILE, "-R", slug, "--ref", "main"]
    argv.extend(["-f", "from-head=true"])
    for name in _CONSENT_INPUTS:
        argv.extend(["-f", f"{name}=true"])
    return argv


def _forwards(value: object, name: str) -> bool:
    """True when a ``with:`` value passes the dispatch input ``name`` through.

    A constant does not count, because ``'true'`` would make the consent
    permanent, and neither does a reference to any other input name.
    """
    if not isinstance(value, str):
        return False
    reference = re.compile(r"(?<![\w-])inputs\." + re.escape(name) + r"(?![\w-])")
    return any(reference.search(expr) for expr in _EXPRESSION.findall(value))


def _consent_gaps(doc: object) -> list[str]:
    """Every piece of the consent a parsed caller workflow is missing.

    Args:
        doc: The parsed ``ci.yml``.

    Returns:
        One line per missing piece; empty when the caller declares both inputs
        and at least one job that calls a reusable workflow forwards both.
    """
    workflow = doc if isinstance(doc, dict) else {}
    triggers = workflow.get("on")
    dispatch = triggers.get("workflow_dispatch") if isinstance(triggers, dict) else None
    inputs = dispatch.get("inputs") if isinstance(dispatch, dict) else None
    declared = inputs if isinstance(inputs, dict) else {}
    gaps = [
        f"on.workflow_dispatch.inputs.{name} is not declared"
        for name in _CONSENT_INPUTS
        if name not in declared
    ]

    jobs = workflow.get("jobs")
    callers: dict[str, dict] = {}
    if isinstance(jobs, dict):
        for job_id, job in jobs.items():
            if isinstance(job, dict) and job.get("uses"):
                callers[str(job_id)] = job
    if not callers:
        gaps.append("no job calls a reusable workflow (jobs.<id>.uses)")
        return gaps

    unforwarded: list[str] = []
    for job_id, job in callers.items():
        passed = job.get("with")
        passed = passed if isinstance(passed, dict) else {}
        job_gaps = [
            f"jobs.{job_id}.with.{name} does not pass inputs.{name}"
            for name in _CONSENT_INPUTS
            if not _forwards(passed.get(name), name)
        ]
        if not job_gaps:
            return gaps
        unforwarded.extend(job_gaps)
    return gaps + unforwarded


def _load_yaml(path: Path) -> object:
    """Parse one YAML file, so a commented-out line reads as absent.

    Raises:
        FleetError: If ruamel.yaml is missing or the file does not parse.
    """
    # Imported here so a path that reads no YAML stays stdlib-only.
    try:
        from ruamel.yaml import YAML
        from ruamel.yaml.error import YAMLError
    except ImportError as exc:
        raise FleetError(
            f"ruamel.yaml is required to read {path} (scripts/tests/requirements-ci.txt pins it)"
        ) from exc
    try:
        return YAML(typ="safe").load(path.read_text(encoding="utf-8", errors="replace"))
    except YAMLError as exc:
        raise FleetError(f"{path} does not parse as YAML: {exc}") from exc


def _skip_optimize(repo: Path) -> bool:
    """Whether the consumer's ``.hyperi-ci.yaml`` sets ``build.skip_optimize: true``.

    Only a YAML boolean counts: the consented dispatch skips optimisation for
    the release it cuts, so a value that merely reads as true must not choose it.

    Raises:
        FleetError: If the file is there and cannot be read as YAML.
    """
    config = repo / ".hyperi-ci.yaml"
    if not config.is_file():
        return False
    doc = _load_yaml(config)
    build = doc.get("build") if isinstance(doc, dict) else None
    return isinstance(build, dict) and build.get("skip_optimize") is True


def _release_path(*, forced: bool, configured: bool) -> str:
    """Which release path a Rust rebuild takes, and why, as one log line."""
    config = ".hyperi-ci.yaml sets build.skip_optimize: true"
    if forced and configured:
        return (
            f"consented workflow_dispatch -- --release-unoptimized given, and {config}"
        )
    if configured:
        return (
            f"consented workflow_dispatch -- {config}, and hyperi-ci refuses a "
            f"stable release of that build without the per-run consent"
        )
    if forced:
        return (
            "consented workflow_dispatch -- --release-unoptimized given, though "
            ".hyperi-ci.yaml does not set build.skip_optimize, so this release "
            "skips optimisation by choice"
        )
    return "publish trailer on the squash merge -- .hyperi-ci.yaml does not set build.skip_optimize"


def _check_unoptimized_caller(repo: Path) -> Path:
    """Prove the caller workflow can carry the per-run consent to hyperi-ci.

    Reads the WORKING TREE: the caller is edited in place before the run, and
    ``git add -u`` folds that edit into the release commit. The file is parsed,
    never grepped, so a commented-out line counts as absent.

    Args:
        repo: The consumer checkout.

    Returns:
        The caller workflow that passed.

    Raises:
        FleetError: Naming the file and every missing piece, when the caller
            cannot carry the consent or does not parse.
    """
    workflow = repo / ".github" / "workflows" / CI_WORKFLOW_FILE
    if not workflow.is_file():
        raise FleetError(
            f"{workflow} is not there -- nothing to dispatch the release through"
        )
    gaps = _consent_gaps(_load_yaml(workflow))
    if gaps:
        raise FleetError(
            f"{workflow} cannot carry the consent for an unoptimised release: "
            f"{'; '.join(gaps)}. Declare {' and '.join(_CONSENT_INPUTS)} as "
            f"workflow_dispatch inputs and pass each to the reusable workflow's "
            f"with: as its own inputs.<name>."
        )
    return workflow


def _local_gate(repo: Path, features: Sequence[str], *, run_tests: bool) -> None:
    """Run clippy, and nextest unless ``run_tests`` is False, on the checkout."""
    say("gate: clippy (all targets, gate features, -D warnings)")
    _cargo(
        ["clippy", "--workspace", "--all-targets", *features, "--", "-D", "warnings"],
        repo=repo,
        capture=False,
    )
    if run_tests:
        # nextest, not `cargo test`: these apps hold process-global state (the
        # metrics recorder, the config registry) that cross-talks under cargo
        # test's in-process parallelism and produces false failures.
        say("gate: tests (nextest, gate features)")
        if not _offload_host():
            require_tools("cargo-nextest")
        _cargo(["nextest", "run", "--workspace", *features], repo=repo, capture=False)
    else:
        # dfe-loader's integration and e2e suites are Docker-bound (ClickHouse
        # and Redpanda via testcontainers), so the local gate fails on a
        # Docker-less box for infra reasons rather than code ones. CI runs the
        # full suite as the publish gate.
        say("gate: tests SKIPPED (--no-tests) -- CI runs the suite as the publish gate")


def rebuild_rust(
    repo: Path,
    version: str,
    *,
    package: str = "scalo",
    subject: str = "",
    run_tests: bool = True,
    watch: bool = True,
    dry_run: bool = False,
    org: str = DEFAULT_ORG,
    release_unoptimized: bool = False,
    gate_lock: AbstractContextManager[object] | None = None,
    gate: str = GATE_LOCAL,
    sync: bool = True,
    on_landed: Callable[[list[str]], None] | None = None,
) -> int:
    """Move one Rust consumer onto a new producer release and ship it.

    Args:
        repo: The consumer's checkout.
        version: The producer version to move onto.
        package: The crate to bump, which is the producer's ``package`` in the
            graph. The default keeps the compatibility CLI on scalo.
        subject: Commit subject; defaults to a ``fix:`` rebuild line.
        run_tests: Run the local nextest gate. False for a Docker-bound suite,
            which CI runs as the publish gate instead.
        watch: Follow the release after the merge.
        dry_run: Say what would happen, touch nothing.
        org: GitHub org used when the remote cannot be read.
        gate_lock: Held for the local bump and gate, so concurrent rebuilds
            run one local build at a time while their CI runs overlap.
        release_unoptimized: Force the consented release, which a consumer
            whose ``.hyperi-ci.yaml`` sets ``build.skip_optimize: true`` takes
            anyway: check its caller workflow can carry the per-run consent
            before touching anything, land with no release trailer, then
            release main's HEAD through a ``workflow_dispatch`` that sets
            ``skip-optimize`` and ``release-unoptimized``.
        gate: ``local`` runs clippy (and nextest unless ``run_tests`` is False)
            here. ``pr-ci`` runs neither and takes the PR's CI Quality and Test
            as the gate, for a host without the memory for an all-features build.
        sync: Bring ``repo`` onto an up-to-date ``main`` first. False when the
            caller made ``repo`` a worktree at ``origin/main`` already.
        on_landed: Land with no release trailer and pass this the argv that
            releases the merge, rather than releasing it here. Called on a dry
            run too, with the argv a real run would pass.

    Returns:
        The process exit code -- non-zero means STOP.

    Raises:
        FleetError: If any step fails, including a caller workflow that cannot
            carry the consent.
    """
    if gate not in GATES:
        raise FleetError(f"unknown gate {gate!r}, expected one of {', '.join(GATES)}")
    require_tools("git", "gh", "cargo")
    gate_lock = gate_lock or nullcontext()
    repo = Path(repo).expanduser().resolve()
    if not (repo / ".git").exists():
        raise FleetError(f"{repo} is not a git checkout")
    slug = repo_slug(repo, org)
    app = slug.split("/", 1)[1]
    subject = subject or f"fix: rebuild on {package} {version}"

    # Unset leaves cargo on its own target dir; set, it goes in the env rather
    # than --target-dir because some tests find the built binary through it.
    target = os.environ.get("SCALO_REBUILD_TARGET", "")
    if target and not dry_run:
        os.environ["CARGO_TARGET_DIR"] = target

    say(
        f"{app} -> {package} {version} (repo {slug}, target {target or 'cargo default'})"
    )
    if dry_run:
        say("DRY RUN -- nothing will be changed or pushed")

    if sync:
        sync_main(repo, dry_run=dry_run)

    configured = _skip_optimize(repo)
    unoptimized = release_unoptimized or configured
    path = _release_path(forced=release_unoptimized, configured=configured)
    if on_landed is not None and not unoptimized:
        path = "hyperi-ci release after the merge, handed back to the caller"
    say(f"release path: {path}")

    dispatch: list[str] = []
    if unoptimized:
        # Before the bump and the build: a caller that cannot carry the consent
        # would otherwise merge, then have its release refused.
        caller = _check_unoptimized_caller(repo)
        say(
            f"preflight: {caller.relative_to(repo)} declares and forwards "
            f"{' and '.join(_CONSENT_INPUTS)}"
        )
        dispatch = _unoptimized_dispatch(slug)
    release = dispatch or HYPERI_CI_RELEASE

    # Resolved on a dry run too, so a stale suite.yaml entry fails before a real run.
    excluded = _gate_exclusions(app)
    features = _gate_features(repo, excluded)
    kept_out = f" (suite.yaml keeps {', '.join(excluded)} out)" if excluded else ""
    say(f"gate features: {' '.join(features)}{kept_out}")
    timeout = _release_timeout(_suite_node(app), app, RUN_TIMEOUT_RUST)
    say(f"release wait: up to {timeout // 60} minutes")

    if dry_run:
        if gate == GATE_PR_CI:
            gates = "fmt here, clippy and tests in the PR's CI"
        else:
            gates = "fmt, clippy, nextest" if run_tests else "fmt, clippy"
        say(f"[dry-run] would pin {package} to {version} and relock")
        say("[dry-run] would regenerate the Dockerfile and docs/ artefacts")
        say(f"[dry-run] would gate on {gates}, then commit '{subject}'")
        if on_landed is not None:
            say(
                f"[dry-run] would land it on {slug} main via a PR without the release "
                f"trailer, and hand back: {' '.join(release)}"
            )
            on_landed(release)
        elif unoptimized:
            say(
                f"[dry-run] would land it on {slug} main via a PR without the release trailer"
            )
            say(
                "[dry-run] would wait for the merge's push run, then dispatch the release:"
            )
            say(f"[dry-run]   {' '.join(dispatch)}")
            if watch:
                say(
                    "[dry-run] would follow the dispatched run until the GitHub release moves"
                )
            else:
                say("[dry-run] would return once the dispatch is sent (--no-watch)")
        else:
            say(
                f"[dry-run] would land it on {slug} main via a PR and follow the release"
            )
        say("dry run complete -- nothing changed, nothing pushed")
        return 0

    with gate_lock:
        say(f"bump {package} -> {version}")
        _relock(repo, package, version)
        _relock_detached(repo, package, version)

        say("regenerate the Dockerfile from the deployment contract")
        _emit_dockerfile(repo, app, f"{package} {version}")
        # config-schema is a scalo StandardCommand, so every app spells it the same
        # way. It writes into docs/, where the fleet commits config-schema.* and
        # capability-catalog.*.
        say("regenerate the committed config artefacts")
        _config_schema(repo, app)
        say("gate: fmt")
        run(["cargo", "fmt", "--all", "--", "--check"], cwd=repo, capture=False)
        if gate == GATE_PR_CI:
            say(
                "gate: clippy and tests SKIPPED (--gate pr-ci) -- the PR's CI Quality and Test gate the merge"
            )
        else:
            _local_gate(repo, features, run_tests=run_tests)

    # add -u folds in migration work already in the tree, while leaving
    # untracked legacy files (.releaserc.yaml, set-version.py) out.
    git("add", "-u", cwd=repo)
    if not has_staged_changes(repo):
        say(f"{app} already current on scalo {version} -- nothing to commit")
        return 0

    if on_landed is not None:
        merged = land_via_pr(
            repo=repo,
            slug=slug,
            branch=f"scalo/{_slugify(f'rebuild-{version}')}",
            subject=subject,
            note=f"Rebuild on {package} {version}.",
            publish=False,
            dry_run=False,
        )
        assert merged is not None
        say(f"merged {merged[:12]} -- release it with: {' '.join(release)}")
        on_landed(release)
        return 0

    artefact = Artefact(kind="ghrelease", name=slug)
    before = artefact.baseline()
    note = f"Rebuild on {package} {version}."
    if unoptimized:
        note = f"{note} Released unoptimised by a consented workflow_dispatch."
    merged = land_via_pr(
        repo=repo,
        slug=slug,
        branch=f"scalo/{_slugify(f'rebuild-{version}')}",
        subject=subject,
        note=note,
        publish=not unoptimized,
        dry_run=False,
    )
    assert merged is not None

    if unoptimized:
        dispatch_release(
            repo=repo,
            slug=slug,
            sha=merged,
            dispatch=dispatch,
            artefact=artefact,
            before=before,
            timeout=timeout,
            just_merged=True,
            watch=watch,
        )
        return 0

    if not watch:
        say(
            f"merged {merged[:12]} -- not watching (--no-watch). Check: gh run list -R {slug}"
        )
        return 0

    follow_release(
        slug=slug,
        sha=merged,
        artefact=artefact,
        before=before,
        timeout=timeout,
    )
    return 0


def _bump_py_constraint(repo: Path, version: str, *, package: str = "scalo") -> None:
    """Rewrite the version floor in pyproject.toml, preserving extras and any other specifier.

    The dep is an extras-carrying constraint, e.g.
    ``scalo[expression,http,metrics,opentelemetry]>=2.29.7,<3``. A plain
    ``uv add`` rewrites the whole specifier and can silently drop the extras,
    which fails at RUNTIME rather than at build -- so the gates below would
    never catch it. Only the ``>=`` floor moves; an upper bound such as ``<3``
    stays.

    Args:
        repo: The consumer's checkout.
        version: The version to raise the floor to.
        package: The distribution to rewrite.

    Raises:
        FleetError: If no constraint on that distribution is there to rewrite.
    """
    path = repo / "pyproject.toml"
    source = path.read_text(encoding="utf-8")
    pattern = re.compile(rf'("{re.escape(package)}(?:\[[^\]]*\])?)>=[0-9][^",;\s]*')
    updated, count = pattern.subn(lambda m: f"{m.group(1)}>={version}", source)
    if not count:
        raise FleetError(f"no '{package}...>=X.Y.Z' constraint found in pyproject.toml")
    if updated != source:
        path.write_text(updated, encoding="utf-8", newline="\n")
    say(f"rewrote {count} {package} constraint(s) to >={version}")


def _assert_locked(repo: Path, version: str, *, package: str = "scalo") -> None:
    """Prove uv.lock resolved the version we asked for.

    ``>=`` is a floor, not a pin: a stale cache or a yanked release can leave
    the lock behind, and that would sail through the gates and ship the wrong
    dependency.

    Args:
        repo: The consumer's checkout.
        version: The version the lock has to carry.
        package: The distribution to read out of the lock.

    Raises:
        FleetError: If the package is absent from the lock or resolved elsewhere.
    """
    lock = (repo / "uv.lock").read_text(encoding="utf-8")
    match = re.search(
        rf'name\s*=\s*"{re.escape(package)}"\s*\nversion\s*=\s*"([^"]+)"', lock
    )
    if not match:
        raise FleetError(f"{package} not found in uv.lock")
    if match.group(1) != version:
        raise FleetError(
            f"uv.lock resolved {package} {match.group(1)}, expected {version}"
        )
    say(f"lock confirms {package} {version}")


def rebuild_python(
    repo: Path,
    version: str,
    *,
    package: str = "scalo",
    subject: str = "",
    watch: bool = True,
    dry_run: bool = False,
    org: str = DEFAULT_ORG,
    gate_lock: AbstractContextManager[object] | None = None,
    sync: bool = True,
    on_landed: Callable[[list[str]], None] | None = None,
) -> int:
    """Move one Python consumer onto a new producer release and ship it.

    Args:
        repo: The consumer's checkout.
        version: The producer version to move onto.
        package: The distribution to bump, which is the producer's ``package``
            in the graph. The default keeps the compatibility CLI on scalo.
        subject: Commit subject; defaults to a ``fix:`` rebuild line.
        watch: Follow the release after the merge.
        dry_run: Say what would happen, touch nothing.
        org: GitHub org used when the remote cannot be read.
        gate_lock: Held for the local bump and gate, so concurrent rebuilds
            run one local build at a time while their CI runs overlap.
        sync: Bring ``repo`` onto an up-to-date ``main`` first. False when the
            caller made ``repo`` a worktree at ``origin/main`` already.
        on_landed: Land with no release trailer and pass this the argv that
            releases the merge, rather than releasing it here. Called on a dry
            run too.

    Returns:
        The process exit code -- non-zero means STOP.
    """
    require_tools("git", "gh", "uv", "hyperi-ci")
    gate_lock = gate_lock or nullcontext()
    repo = Path(repo).expanduser().resolve()
    if not (repo / ".git").exists():
        raise FleetError(f"{repo} is not a git checkout")
    slug = repo_slug(repo, org)
    app = slug.split("/", 1)[1]
    subject = subject or f"fix: rebuild on {package} {version}"

    say(f"{app} -> {package} {version} (repo {slug})")
    if dry_run:
        say("DRY RUN -- nothing will be changed or pushed")

    if sync:
        sync_main(repo, dry_run=dry_run)

    # Resolved on a dry run too, so a malformed suite.yaml entry fails before a real run.
    timeout = _release_timeout(_suite_node(app), app, RUN_TIMEOUT_PYTHON)
    say(f"release wait: up to {timeout // 60} minutes")

    if dry_run:
        say(f"[dry-run] would raise the {package} floor to >={version} and relock")
        say(f"[dry-run] would assert uv.lock resolved exactly {version}")
        say(f"[dry-run] would gate on `hyperi-ci check`, then commit '{subject}'")
        if on_landed is not None:
            say(
                f"[dry-run] would land it on {slug} main via a PR without the release "
                f"trailer, and hand back: {' '.join(HYPERI_CI_RELEASE)}"
            )
            on_landed(HYPERI_CI_RELEASE)
        else:
            say(
                f"[dry-run] would land it on {slug} main via a PR and follow the release"
            )
        say("dry run complete -- nothing changed, nothing pushed")
        return 0

    with gate_lock:
        say(f"bump the {package} constraint -> >={version}")
        _bump_py_constraint(repo, version, package=package)

        say(f"refresh the lock for {package} only")
        run(["uv", "lock", "--upgrade-package", package], cwd=repo, capture=False)
        _assert_locked(repo, version, package=package)

        say("gate: hyperi-ci check (quality + full test suite)")
        run(["hyperi-ci", "check"], cwd=repo, capture=False)

    git("add", "-u", cwd=repo)
    if not has_staged_changes(repo):
        say(f"{app} already current on scalo {version} -- nothing to commit")
        return 0

    artefact = Artefact(kind="ghrelease", name=slug)
    before = artefact.baseline()
    merged = land_via_pr(
        repo=repo,
        slug=slug,
        branch=f"scalo/{_slugify(f'rebuild-{version}')}",
        subject=subject,
        note=f"Rebuild on {package} {version}.",
        publish=on_landed is None,
        dry_run=False,
    )
    assert merged is not None
    if on_landed is not None:
        say(f"merged {merged[:12]} -- release it with: {' '.join(HYPERI_CI_RELEASE)}")
        on_landed(HYPERI_CI_RELEASE)
        return 0

    if not watch:
        say(
            f"merged {merged[:12]} -- not watching (--no-watch). Check: gh run list -R {slug}"
        )
        return 0

    follow_release(
        slug=slug,
        sha=merged,
        artefact=artefact,
        before=before,
        timeout=timeout,
    )
    return 0
