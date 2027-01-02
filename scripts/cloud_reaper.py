#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         scripts/cloud_reaper.py
#  Purpose:      The scheduled reaper's logic, driven by environment variables
#                so the workflow that schedules it carries no value of its
#                own: destroy every expired run's per-run state, then sweep
#                every expired run-tagged resource left behind. `reap --run`
#                does the same for one named run now.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""cloud_reaper -- remove what an expired cloud test run left behind.

    python3 scripts/cloud_reaper.py plan    # validate, write account= and region= to $GITHUB_OUTPUT
    python3 scripts/cloud_reaper.py reap    # destroy expired runs, then sweep expired resources
    python3 scripts/cloud_reaper.py reap --run RUN_ID [--force]   # reap that one run now

Configuration is environment only:

    DFE_REAPER_AWS_ROLE       role ARN the workflow assumes by OIDC. Unset is a
                              notice and exit 0, so a fork or another
                              organisation's copy of this repository does nothing.
    DFE_REAPER_AWS_REGIONS    comma-separated regions to sweep; required with a role.
    DFE_REAPER_AWS_ACCOUNT    the account --delete must land in; defaults to the
                              account in the role ARN.
    DFE_REAPER_STATE_BUCKET   the bucket holding per-run state; unset skips the
                              tofu destroys and sweeps only. `reap --run` needs
                              it, because it holds the run's record.
    DFE_REAPER_STATE_REGION   that bucket's region; defaults to the first region.
    DFE_RUN_STATE_PREFIX      per-run state prefix (default dfe-e2e-runs).
    DFE_RUN_TAG_KEY / DFE_RUN_EXPIRY_KEY   the run convention's keys (cloud_run.py).
    CONFLUENT_CLOUD_API_KEY / CONFLUENT_CLOUD_API_SECRET   Confluent Cloud's
                              organisation credential, read by the confluent
                              provider; required to destroy a run whose
                              kafka.provider is confluent-cloud.
    REDPANDA_CLIENT_ID / REDPANDA_CLIENT_SECRET   Redpanda Cloud's client
                              credential, read by the redpanda provider;
                              required to destroy a run whose kafka.provider is
                              redpanda-cloud. Any other run gets a placeholder,
                              because the root configures that provider on
                              every destroy.
    TF_VAR_clickhouse_external_password   read by a run whose clickhouse.mode is
                              external; a placeholder stands in when unset,
                              since the store keeps the value it was created with.
    DFE_CYCLE_CH_SERVICE_ID / DFE_CYCLE_CH_API_KEY_ID / DFE_CYCLE_CH_API_KEY_SECRET
                              the ClickHouse Cloud service runs open their
                              addresses on; set, `reap` also removes every
                              expired run entry from its IP access list
                              (scripts/clickhouse_cloud_access.py sweep), and
                              `reap --run` removes that run's entries.

`reap` works in two passes, both with a grace of 0. First every run record
under the prefix: one that fails `cloud_run.record_problems` is reported and
left alone, an unexpired one is left alone, an expired one holding a SaaS broker
whose vendor credential is unset is reported and kept for the next schedule, and
any other expired one gets `tofu destroy` against its own per-run state, from a copy of this checkout's
terraform/ tree so no run sees another's overlay. That overlay is the record's stored
tfvars with anything today's root requires and the record predates filled in beneath
them (`destroy_tfvars`). A secret Secrets Manager no
longer holds is dropped from that state first, since the reaper's tag-scoped
read cannot refresh it. A successful destroy removes the record, and so does a
failed one after which a refresh finds nothing of the run left, since the sweep
can win the race for the last resource. Then `cloud_sweep.py --expired --grace 0 --delete` in every region,
with the state bucket excluded. Exit 0 means nothing expired remains; exit 1
names what does, so the scheduled run goes red; exit 2 is a configuration error.

`reap --run RUN_ID` reaps that run alone, whatever its expiry, for a run cancelled
before its own teardown finished. It reads the run's record, checks it as `reap`
does, and destroys the run against its own state. It then sweeps every region
with `cloud_sweep.py --tag-filter <run tag>=RUN_ID --delete`, the filter a guarded
cycle's own teardown uses, and removes that run's ClickHouse Cloud access entries.
No other run is touched. A run whose record says its expires-at is still ahead is
live, and is refused with exit 2 unless `--force` is given. A cancelled() CI step
passes --force, because the GitHub run it cancels has no conclusion yet. An id
with no run record exits 3, which is also what a run that already tore itself
down leaves behind. The tag-filtered sweep cannot take the untagged security
group EKS leaves in a VPC, so a run whose destroy fails stays on its record for
the scheduled `reap` once it has expired.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import clickhouse_cloud_access
import cloud_run
import cloud_sweep
import render_dial
import yaml_subset

REPO_ROOT = Path(__file__).resolve().parent.parent
TERRAFORM = REPO_ROOT / "terraform"
# The one file the AWS root reads outside terraform/.
SIZING_FILE = Path("sizing") / "sizing.yaml"
OVERLAY_NAME = "zz-dfe-run.auto.tfvars.json"
SHAPES_FILE = REPO_ROOT / "shapes" / "compute-shapes.yaml"
# Run facts the example dial leaves blank or that pick the render's shape: (tfvars path, dial path).
RUN_FACTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("provision", "account"), ("target", "provision", "account")),
    (("provision", "region"), ("target", "provision", "region")),
    (("provision", "cidr"), ("target", "provision", "cidr")),
    (("state", "bucket"), ("state", "bucket")),
    (("state", "region"), ("state", "region")),
    (("repo_url",), ("k8s", "repo_url")),
    (("storage_class",), ("k8s", "storage_class")),
    (("network", "az_count"), ("network", "az_count")),
    (("kafka", "provider"), ("kafka", "provider")),
    (("kafka", "msk", "broker_type"), ("kafka", "msk", "broker_type")),
    (("clickhouse", "mode"), ("clickhouse", "mode")),
)
# Where the root names a resolved shape, and where an older record keeps the instance type it now carries.
LEGACY_SHAPE_TYPES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("toolbox", "aws", "shape_ref"), ("toolbox", "aws", "instance_type")),
    (
        ("edge", "tunnel", "address", "shape_ref"),
        ("edge", "tunnel", "address", "instance_type"),
    ),
)
NOTICE_UNCONFIGURED = "::notice::cloud reaper not configured for this repository (DFE_REAPER_AWS_ROLE is unset); nothing to do."
# The credential each SaaS broker's provider reads from the environment; the values come from the runner's secrets.
VENDOR_PROVIDER_ENV: dict[str, tuple[str, ...]] = {
    "confluent-cloud": ("CONFLUENT_CLOUD_API_KEY", "CONFLUENT_CLOUD_API_SECRET"),
    "redpanda-cloud": ("REDPANDA_CLIENT_ID", "REDPANDA_CLIENT_SECRET"),
}
# Providers a root configures whether or not the dial selects them; a placeholder satisfies their check.
PLACEHOLDER_PROVIDER_ENV = VENDOR_PROVIDER_ENV["redpanda-cloud"]
PLACEHOLDER_VALUE = "unused-placeholder"
CLICKHOUSE_PASSWORD_ENV = "TF_VAR_clickhouse_external_password"
NOTICE_NO_CLICKHOUSE = "::notice::no ClickHouse Cloud service configured (DFE_CYCLE_CH_* unset); no access list to sweep."
# Exit codes beyond 0 (done) and 1 (something remains). A named run that is refused exits 2, and one with no record exits 3 so a caller can tell "already reaped".
EXIT_REFUSED = 2
EXIT_NO_RECORD = 3


class ReaperConfigError(ValueError):
    """The reaper is configured, but not well enough to act."""


@dataclass(frozen=True, slots=True)
class ReaperConfig:
    """What the reaper acts on, from the environment."""

    role: str
    account: str
    regions: tuple[str, ...]
    state_bucket: str
    state_region: str
    state_prefix: str
    keys: cloud_run.RunTagKeys


def load_config(env: Mapping[str, str]) -> ReaperConfig | None:
    """The reaper's configuration, or None when no role is set (the no-op case).

    Raises:
        ReaperConfigError: A role is set but the rest cannot be used.
    """
    role = env.get("DFE_REAPER_AWS_ROLE", "").strip()
    if not role:
        return None
    parts = role.split(":")
    if len(parts) < 6 or parts[2] != "iam" or not parts[5].startswith("role/"):
        raise ReaperConfigError(f"DFE_REAPER_AWS_ROLE {role!r} is not an IAM role ARN")
    account = env.get("DFE_REAPER_AWS_ACCOUNT", "").strip() or parts[4]
    if not (account.isdigit() and len(account) == 12):
        raise ReaperConfigError(f"account {account!r} is not a 12-digit AWS account id")
    regions = tuple(
        r.strip() for r in env.get("DFE_REAPER_AWS_REGIONS", "").split(",") if r.strip()
    )
    if not regions:
        raise ReaperConfigError(
            "DFE_REAPER_AWS_REGIONS names no region; set it beside DFE_REAPER_AWS_ROLE"
        )
    try:
        keys = cloud_run.RunTagKeys.from_env(env)
        prefix = cloud_run.validate_state_prefix(
            env.get(cloud_run.STATE_PREFIX_ENV, "").strip()
            or cloud_run.DEFAULT_STATE_PREFIX
        )
    except cloud_run.RunTagError as exc:
        raise ReaperConfigError(str(exc)) from exc
    return ReaperConfig(
        role=role,
        account=account,
        regions=regions,
        state_bucket=env.get("DFE_REAPER_STATE_BUCKET", "").strip(),
        state_region=env.get("DFE_REAPER_STATE_REGION", "").strip() or regions[0],
        state_prefix=prefix,
        keys=keys,
    )


# --- per-run state ---------------------------------------------------------------


def state_exists(config: ReaperConfig, key: str) -> bool:
    try:
        cloud_sweep.run_aws(
            ["s3api", "head-object", "--bucket", config.state_bucket, "--key", key],
            config.state_region,
        )
    except cloud_sweep.CloudSweepError as exc:
        if "Not Found" in str(exc) or "404" in str(exc) or "NoSuchKey" in str(exc):
            return False
        raise
    return True


def delete_record(config: ReaperConfig, key: str) -> None:
    cloud_sweep.run_aws(
        ["s3api", "delete-object", "--bucket", config.state_bucket, "--key", key],
        config.state_region,
    )


def run_tofu(args: list[str], cwd: Path, env: Mapping[str, str]) -> int:
    """One tofu command, live output, in `cwd`."""
    print(f"==> tofu {' '.join(args)}  (in {cwd})", file=sys.stderr)
    return subprocess.run(
        [shutil.which("tofu") or "tofu", *args], cwd=cwd, env=dict(env), check=False
    ).returncode


def state_json(cwd: Path, env: Mapping[str, str]) -> dict:
    """`tofu show -json` of the initialised root, held in memory only: it carries secret values.

    Empty when tofu cannot answer, which leaves the destroy to report its own failure.
    """
    try:
        done = subprocess.run(
            [shutil.which("tofu") or "tofu", "show", "-json"],
            cwd=cwd,
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return {}
    if done.returncode != 0:
        return {}
    try:
        return json.loads(done.stdout)
    except json.JSONDecodeError:
        return {}


# The state's secret resources, and the attribute naming the secret each belongs to.
_SECRET_ARN_ATTRIBUTE = {
    "aws_secretsmanager_secret": "arn",
    "aws_secretsmanager_secret_version": "secret_id",
}


def _mapping(value: object) -> Mapping[str, object]:
    """`value` when it is a mapping, else an empty one: `tofu show -json` omits a key that holds nothing."""
    return value if isinstance(value, Mapping) else {}


def _mappings(value: object) -> list[Mapping[str, object]]:
    """The mappings in `value` when it is a list, else none."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _root_module(state: Mapping[str, object]) -> Mapping[str, object]:
    """The root module of a `tofu show -json` body, empty when the state holds no values."""
    return _mapping(_mapping(state.get("values")).get("root_module"))


def _state_resources(module: Mapping[str, object]) -> list[Mapping[str, object]]:
    """Every resource in one `tofu show -json` module and the modules below it."""
    found = _mappings(module.get("resources"))
    for child in _mappings(module.get("child_modules")):
        found += _state_resources(child)
    return found


def _secret_gone(arn: str) -> bool:
    """True when Secrets Manager no longer has the secret, or has it scheduled for deletion."""
    region = arn.split(":")[3] if arn.count(":") >= 6 else ""
    if not region:
        return False
    try:
        body = cloud_sweep.run_aws(
            ["secretsmanager", "describe-secret", "--secret-id", arn], region
        )
    except cloud_sweep.CloudSweepError as exc:
        if "ResourceNotFoundException" in str(exc):
            return True
        raise
    return bool(body.get("DeletedDate"))


def stale_state_addresses(state: Mapping[str, object]) -> list[str]:
    """State addresses of secrets, and their versions, that the account no longer holds.

    The reaper may read a secret's value only while the secret carries the run tag, so a
    secret removed outside tofu answers its refresh with AccessDenied rather than NotFound,
    and the provider keeps it in state: every destroy then fails on the same two reads.
    DescribeSecret is not tag-conditioned, so it tells the two cases apart.
    """
    held = [
        r
        for r in _state_resources(_root_module(state))
        if str(r.get("type")) in _SECRET_ARN_ATTRIBUTE
    ]
    gone = {arn for arn in {_owning_arn(r) for r in held} if arn and _secret_gone(arn)}
    # The address is read off the resource itself, never off its values, which hold the secret.
    return [str(r["address"]) for r in held if _owning_arn(r) in gone]


def _owning_arn(resource: Mapping[str, object]) -> str:
    """The ARN of the secret a secret or secret-version resource belongs to."""
    attribute = _SECRET_ARN_ATTRIBUTE[str(resource.get("type"))]
    return str(_mapping(resource.get("values")).get(attribute, ""))


def kafka_provider(record: Mapping[str, object]) -> str:
    """The kafka.provider a run applied with, or "" for a record whose tfvars name none."""
    tfvars = record.get("tfvars")
    kafka = tfvars.get("kafka") if isinstance(tfvars, Mapping) else None
    provider = kafka.get("provider") if isinstance(kafka, Mapping) else None
    return provider if isinstance(provider, str) else ""


def missing_vendor_credentials(
    record: Mapping[str, object], env: Mapping[str, str]
) -> list[str]:
    """The vendor credential names a run's destroy needs that `env` leaves unset or blank.

    A runner passes an undefined secret through as an empty string, so blank counts as unset.
    """
    return [
        name
        for name in VENDOR_PROVIDER_ENV.get(kafka_provider(record), ())
        if not env.get(name, "").strip()
    ]


def clickhouse_mode(record: Mapping[str, object]) -> str:
    """The clickhouse.mode a run applied with, or "" for a record whose tfvars name none."""
    tfvars = record.get("tfvars")
    clickhouse = tfvars.get("clickhouse") if isinstance(tfvars, Mapping) else None
    mode = clickhouse.get("mode") if isinstance(clickhouse, Mapping) else None
    return mode if isinstance(mode, str) else ""


def destroy_env(record: Mapping[str, object]) -> dict[str, str]:
    """The environment one run's tofu commands get: this process's, plus a placeholder where nothing reads it."""
    env = dict(os.environ)
    if kafka_provider(record) != "redpanda-cloud":
        for name in PLACEHOLDER_PROVIDER_ENV:
            if not env.get(name, "").strip():
                env[name] = PLACEHOLDER_VALUE
    # The root refuses an external run with no password, and the store already holds the one it was created with.
    if (
        clickhouse_mode(record) == "external"
        and not env.get(CLICKHOUSE_PASSWORD_ENV, "").strip()
    ):
        env[CLICKHOUSE_PASSWORD_ENV] = PLACEHOLDER_VALUE
    return env


# --- the destroy's tfvars ----------------------------------------------------------


def merge_under(
    defaults: Mapping[str, object], stored: Mapping[str, object]
) -> dict[str, object]:
    """`stored`, with each key it lacks taken from `defaults` at every depth; a stored value always wins."""
    merged = dict(defaults)
    for key, value in stored.items():
        below = defaults.get(key)
        if isinstance(below, Mapping) and isinstance(value, Mapping):
            merged[key] = merge_under(below, value)
        else:
            merged[key] = value
    return merged


def _set_fact(dial: dict[str, object], path: tuple[str, ...], value: object) -> None:
    """Write one run fact into the parsed dial as the scalar string the dial holds; a blank fact is skipped."""
    if isinstance(value, bool) or not isinstance(value, str | int) or str(value) == "":
        return
    node = dial
    for key in path[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    node[path[-1]] = str(value)


def run_dial(tfvars: Mapping[str, object], cloud: str) -> dict[str, object]:
    """The committed example dial, provisioning `cloud` with the run's own account, state, broker and datastore.

    Raises:
        yaml_subset.YamlSubsetError: The example dial is outside the subset.
    """
    template = render_dial.DIAL_TEMPLATE
    dial = yaml_subset.parse(template.read_text(encoding="utf-8"), source=str(template))
    _set_fact(dial, ("target", "provision", "cloud"), cloud)
    for source, target in RUN_FACTS:
        _set_fact(dial, target, yaml_subset.at(tfvars, source))
    # The example dial's TLS policy is Standard's, and the module refuses one on Express.
    if yaml_subset.at(tfvars, ("kafka", "msk", "broker_type")) == "express":
        del dial["kafka"]["msk"]["tls_security_policy"]
    # An external server travels on endpoints.clickhouse_host, and the render refuses the mode without it.
    if yaml_subset.at(tfvars, ("clickhouse", "mode")) == "external":
        _set_fact(
            dial,
            ("clickhouse", "host"),
            yaml_subset.at(tfvars, ("endpoints", "clickhouse_host")),
        )
    return dial


def _catalogue_shape(
    catalogue: Mapping[str, object], cloud: str, name: str
) -> dict[str, object]:
    """The arch and fixed root volume shapes/compute-shapes.yaml gives one use case, as resolved_shapes holds them."""
    entry = yaml_subset.at(catalogue, ("clouds", cloud, "use_cases", name))
    if not isinstance(entry, dict):
        return {}
    shape: dict[str, object] = {}
    if entry.get("arch"):
        shape["arch"] = entry["arch"]
    root = yaml_subset.at(entry, ("volumes", "root"))
    size = str(root.get("size_gib", "")) if isinstance(root, dict) else ""
    if isinstance(root, dict) and root.get("type") and size.isdigit() and int(size) > 0:
        shape["root_volume"] = {"type": root["type"], "size_gib": int(size)}
    return shape


def shape_defaults(
    catalogue: Mapping[str, object],
    cloud: str,
    tfvars: Mapping[str, object],
    stored: Mapping[str, object],
) -> dict[str, object]:
    """Catalogue entries for every shape the stored record resolved, plus any shape it names by a legacy instance type.

    resolve_sizing.py writes resolved_shapes from live EC2 answers, so a destroy takes the
    record's own instance types and only the arch and root volume the catalogue fixes.
    """
    resolved = stored.get("resolved_shapes")
    names = list(resolved) if isinstance(resolved, Mapping) else []
    defaults: dict[str, object] = {
        name: _catalogue_shape(catalogue, cloud, name) for name in names
    }
    for ref_path, legacy_path in LEGACY_SHAPE_TYPES:
        name = yaml_subset.at(tfvars, ref_path)
        legacy = yaml_subset.at(stored, legacy_path)
        if (
            isinstance(name, str)
            and name not in defaults
            and isinstance(legacy, str)
            and legacy
        ):
            defaults[name] = {
                "instance_types": [legacy],
                **_catalogue_shape(catalogue, cloud, name),
            }
    return defaults


def destroy_tfvars(record: Mapping[str, object]) -> dict[str, object]:
    """The record's stored tfvars, with whatever today's root needs and the record predates filled in under them.

    The fill is today's renderer answering for the run's own cloud, account, state, broker
    and datastore on the committed example dial, plus the shape catalogue's root volumes.
    Every value the record holds is kept as stored, so the names, region, state and run id
    a destroy acts on are the run's own. A render that refuses leaves the record unfilled.

    Raises:
        TypeError: The record's tfvars is not an object, which record_problems refuses first.
    """
    stored = record["tfvars"]
    if not isinstance(stored, Mapping):
        raise TypeError(f"run {record['run_id']}: tfvars is not an object")
    cloud = str(
        yaml_subset.at(stored, ("provision", "cloud"))
        or Path(str(record["tf_root"])).name
    )
    try:
        _cloud, rendered = render_dial._tofu_vars(run_dial(stored, cloud))
        catalogue = yaml_subset.parse(
            SHAPES_FILE.read_text(encoding="utf-8"), source=str(SHAPES_FILE)
        )
    except (
        render_dial.DialError,
        yaml_subset.YamlSubsetError,
        KeyError,
        OSError,
    ) as exc:
        print(
            f"run {record['run_id']}: today's renderer cannot fill its tfvars, so they go as stored: {exc}",
            file=sys.stderr,
        )
        return dict(stored)
    filled = merge_under(rendered, stored)
    # The msk module checks the scaler's figures only when it is on, and a teardown needs no scaler.
    autoscaling = yaml_subset.at(filled, ("kafka", "msk", "autoscaling"))
    if isinstance(autoscaling, dict):
        autoscaling["enabled"] = False
    shapes = shape_defaults(catalogue, cloud, filled, stored)
    if shapes:
        resolved = stored.get("resolved_shapes")
        filled["resolved_shapes"] = merge_under(
            shapes, resolved if isinstance(resolved, Mapping) else {}
        )
    added = sorted(key for key in filled if filled[key] != stored.get(key))
    if added:
        print(
            f"run {record['run_id']}: filled what today's root needs under its stored tfvars: {', '.join(added)}",
            file=sys.stderr,
        )
    return filled


def destroy_run(record: Mapping[str, object]) -> int:
    """`tofu destroy` one run against its own state, from a private copy of what its root reads."""
    tf_root = str(record["tf_root"])
    env = destroy_env(record)
    with tempfile.TemporaryDirectory(prefix="dfe-reaper-tf-") as scratch:
        copy = Path(scratch) / "terraform"
        shutil.copytree(
            TERRAFORM,
            copy,
            ignore=shutil.ignore_patterns(
                ".terraform", "*.tfstate", "*.tfstate.*", "*.tfvars", "*.tfvars.json"
            ),
        )
        (Path(scratch) / SIZING_FILE).parent.mkdir()
        shutil.copyfile(REPO_ROOT / SIZING_FILE, Path(scratch) / SIZING_FILE)
        root = Path(scratch) / tf_root
        if not root.is_dir():
            print(
                f"run {record['run_id']}: {tf_root} is not a root in this checkout",
                file=sys.stderr,
            )
            return 1
        (root / OVERLAY_NAME).write_text(
            json.dumps(destroy_tfvars(record)), encoding="utf-8", newline="\n"
        )
        returncode = run_tofu(["init", "-input=false", "-reconfigure"], root, env)
        if returncode == 0:
            try:
                gone = stale_state_addresses(state_json(root, env))
            except cloud_sweep.CloudSweepError as exc:
                print(
                    f"run {record['run_id']}: could not check its secrets, destroying as is: {exc}",
                    file=sys.stderr,
                )
                gone = []
            for address in gone:
                returncode = run_tofu(["state", "rm", address], root, env)
                if returncode != 0:
                    return returncode
            returncode = run_tofu(
                ["destroy", "-auto-approve", "-input=false"], root, env
            )
            if returncode != 0 and nothing_left(root, env):
                print(
                    f"run {record['run_id']}: destroy failed, but a refresh finds nothing of the run left",
                    file=sys.stderr,
                )
                returncode = 0
        return returncode


def nothing_left(root: Path, env: Mapping[str, str]) -> bool:
    """True when a refresh-only apply leaves no managed resource in the run's state.

    The sweep can delete a resource between the destroy's refresh and its delete call. EC2 then
    answers the delete of the vanished object with UnauthorizedOperation, because a tag-fenced
    allow cannot match a resource that no longer exists, and the state still lists it. A refresh
    drops whatever the account no longer holds. A refresh or a state read that fails counts as
    something left, so a real failure is never reported as reaped.
    """
    if (
        run_tofu(["apply", "-refresh-only", "-auto-approve", "-input=false"], root, env)
        != 0
    ):
        return False
    state = state_json(root, env)
    if not state:
        return False
    return not [
        r
        for r in _state_resources(_root_module(state))
        if r.get("mode", "managed") == "managed"
    ]


class RunRecordError(ValueError):
    """A run record the reaper cannot read or must not act on."""


class ReapRefusedError(ValueError):
    """A request to reap a named run that is refused, with the exit code that reports it."""

    def __init__(self, message: str, code: int = EXIT_REFUSED) -> None:
        super().__init__(message)
        self.code = code


def load_record(config: ReaperConfig, key: str) -> dict:
    """The run record at `key`, once it is known to name its own state.

    Raises:
        RunRecordError: The record is unreadable, or `record_problems` refuses it.
    """
    try:
        record = cloud_sweep.read_run_record(
            config.state_bucket, config.state_region, key
        )
    except (cloud_sweep.CloudSweepError, ValueError) as exc:
        raise RunRecordError(f"{key}: unreadable run record: {exc}") from exc
    if not isinstance(record, dict):
        raise RunRecordError(f"{key}: unreadable run record: not a JSON object")
    refused = cloud_run.record_problems(
        record, bucket=config.state_bucket, prefix=config.state_prefix
    )
    if refused or key != cloud_run.record_key(
        config.state_prefix, str(record["run_id"])
    ):
        raise RunRecordError(
            f"{key}: refused, not acted on: {'; '.join(refused) or 'key does not match run_id'}"
        )
    return record


def run_expired(config: ReaperConfig, record: dict, now: float) -> bool:
    """True once the run's expires-at is in the past, with no grace."""
    tags = cloud_run.run_tags(
        str(record["run_id"]), int(record["expires_at"]), config.keys
    )
    return (
        cloud_run.classify(tags, now=now, grace=0, keys=config.keys)
        is cloud_run.ExpiryState.EXPIRED
    )


def reap_run(config: ReaperConfig, record: dict, key: str) -> str | None:
    """Destroy one run against its own state, then remove its record.

    Returns:
        The reason the run was left for the next schedule, or None once it is reaped.
    """
    run_id = str(record["run_id"])
    state = cloud_run.state_key(config.state_prefix, run_id)
    if state_exists(config, state):
        # Without its vendor credential tofu cannot reach the SaaS broker, so name what is missing first.
        missing = missing_vendor_credentials(record, os.environ)
        if missing:
            return (
                f"run {run_id}: holds {kafka_provider(record)} resources and its destroy needs "
                f"{', '.join(missing)}, which the environment leaves unset; retried on the next schedule"
            )
        if destroy_run(record) != 0:
            return f"run {run_id}: tofu destroy failed; retried on the next schedule"
    delete_record(config, key)
    print(f"run {run_id}: destroyed and its record removed", file=sys.stderr)
    return None


def reap_runs(config: ReaperConfig, now: float) -> list[str]:
    """Destroy every expired run with state; one message per run left behind."""
    problems: list[str] = []
    for key in cloud_sweep.list_run_record_keys(
        config.state_bucket, config.state_region, config.state_prefix
    ):
        try:
            record = load_record(config, key)
        except RunRecordError as exc:
            problems.append(str(exc))
            continue
        if not run_expired(config, record, now):
            print(f"run {record['run_id']}: not expired, left alone", file=sys.stderr)
            continue
        problem = reap_run(config, record, key)
        if problem:
            problems.append(problem)
    return problems


def find_named_run(
    config: ReaperConfig, run_id: str, now: float, *, force: bool
) -> tuple[dict, str]:
    """The record of the run a caller named, and its key.

    A run is live while its record's expires_at is still ahead, which is the only
    liveness the record holds. `force` reaps a live run anyway.

    Raises:
        ReapRefusedError: `run_id` is not a run id, no record exists for it (code
            EXIT_NO_RECORD), or the run is live and `force` is unset.
        RunRecordError: The record is unreadable or refused.
        cloud_sweep.CloudSweepError: The state bucket could not be asked.
    """
    try:
        key = cloud_run.record_key(config.state_prefix, run_id)
    except cloud_run.RunTagError as exc:
        raise ReapRefusedError(str(exc)) from exc
    if not state_exists(config, key):
        raise ReapRefusedError(
            f"run {run_id}: no run record at {key}: never written, or already reaped",
            EXIT_NO_RECORD,
        )
    record = load_record(config, key)
    if not force and not run_expired(config, record, now):
        raise ReapRefusedError(
            f"run {run_id}: has not expired (expires "
            f"{cloud_run.format_expiry(int(record['expires_at']))}); "
            "pass --force to reap a live run"
        )
    return record, key


# --- the sweep -----------------------------------------------------------------


def sweep_region(config: ReaperConfig, region: str, run_id: str | None = None) -> int:
    """Sweep one region: every expired run's resources, or `run_id`'s alone whatever its expiry.

    The named run is selected by its run tag, which is the filter the guarded cycle's
    own teardown uses. --expired cannot be scoped to one run, and it judges expiry.
    """
    if run_id is None:
        selection = ["--expired", "--grace", "0"]
    else:
        run_tag = f"{config.keys.run}={cloud_run.validate_run_id(run_id)}"
        selection = ["--tag-filter", run_tag]
    argv = [
        "--provider",
        "aws",
        "--region",
        region,
        *selection,
        "--delete",
        "--yes",
        "--account",
        config.account,
    ]
    if config.state_bucket:
        argv += ["--exclude-bucket", config.state_bucket]
    return cloud_sweep.main(argv)


def sweep_clickhouse_access(
    env: Mapping[str, str], now: float, run_id: str | None = None
) -> list[str]:
    """Remove every expired run entry from the ClickHouse Cloud service's access list.

    With `run_id`, remove that run's entries instead, whatever their expiry.
    Every DFE_CYCLE_CH_* setting unset is a notice: the account runs no external
    ClickHouse. Some set and some not is a problem, and so is an API failure.
    """
    named = [
        name
        for name in clickhouse_cloud_access.REQUIRED_ENV
        if env.get(name, "").strip()
    ]
    if not named:
        print(NOTICE_NO_CLICKHOUSE)
        return []
    try:
        api = clickhouse_cloud_access.api_from_env(env)
        if run_id is None:
            removed = clickhouse_cloud_access.sweep(api, now)
        else:
            removed = clickhouse_cloud_access.close_access(api, run_id)
    except clickhouse_cloud_access.AccessError as exc:
        return [f"ClickHouse Cloud access list not swept: {exc}"]
    owner = (
        "expired run address(es)" if run_id is None else f"address(es) of run {run_id}"
    )
    print(
        f"cloud reaper: removed {removed} {owner} from the ClickHouse Cloud access list"
    )
    return []


# --- CLI -----------------------------------------------------------------------


def _write_outputs(values: Mapping[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def cmd_plan(env: Mapping[str, str]) -> int:
    """Validate the configuration and publish what the credential step needs."""
    try:
        config = load_config(env)
    except ReaperConfigError as exc:
        print(f"::error::cloud reaper misconfigured: {exc}")
        return 2
    if config is None:
        print(NOTICE_UNCONFIGURED)
        _write_outputs({"enabled": "false"})
        return 0
    _write_outputs(
        {"enabled": "true", "account": config.account, "region": config.regions[0]}
    )
    print(
        f"cloud reaper: account {config.account}, regions {', '.join(config.regions)}"
    )
    return 0


def cmd_reap(env: Mapping[str, str]) -> int:
    """Destroy expired runs, then sweep expired resources, in every region."""
    try:
        config = load_config(env)
    except ReaperConfigError as exc:
        print(f"::error::cloud reaper misconfigured: {exc}")
        return 2
    if config is None:
        print(NOTICE_UNCONFIGURED)
        return 0
    problems: list[str] = []
    if config.state_bucket:
        try:
            problems += reap_runs(config, time.time())
        except cloud_sweep.CloudSweepError as exc:
            problems.append(f"run records could not be listed: {exc}")
    for region in config.regions:
        if sweep_region(config, region) != 0:
            problems.append(
                f"{region}: expired run resources remain (see the sweep above)"
            )
    problems += sweep_clickhouse_access(env, time.time())
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


def cmd_reap_run(env: Mapping[str, str], run_id: str, *, force: bool) -> int:
    """Reap one named run now, whatever its expiry, and nothing else.

    The run is destroyed from its own state and its record removed. Every region
    is swept for what carries the run's tag, and the run's ClickHouse Cloud
    access entries are removed.

    Args:
        env: The environment the reaper is configured by.
        run_id: The run to reap.
        force: Reap the run even though its record says it has not expired.

    Returns:
        0 once nothing of the run remains, 1 when something does, EXIT_REFUSED
        for a misconfiguration, a bad id or a live run without `force`, and
        EXIT_NO_RECORD when the state bucket holds no record for the id.
    """
    try:
        config = load_config(env)
    except ReaperConfigError as exc:
        print(f"::error::cloud reaper misconfigured: {exc}")
        return EXIT_REFUSED
    if config is None:
        print(NOTICE_UNCONFIGURED)
        return 0
    if not config.state_bucket:
        print(
            "::error::cloud reaper cannot reap a named run: DFE_REAPER_STATE_BUCKET is unset, "
            "and it holds the run record"
        )
        return EXIT_REFUSED
    now = time.time()
    try:
        record, key = find_named_run(config, run_id, now, force=force)
    except ReapRefusedError as exc:
        print(f"::error::{exc}")
        return exc.code
    except RunRecordError as exc:
        print(f"::error::{exc}")
        return 1
    except cloud_sweep.CloudSweepError as exc:
        print(f"::error::run {run_id}: its record could not be read: {exc}")
        return 1
    problems: list[str] = []
    try:
        problem = reap_run(config, record, key)
    except cloud_sweep.CloudSweepError as exc:
        problem = f"run {run_id}: the state bucket could not be read or changed: {exc}"
    if problem:
        problems.append(problem)
    for region in config.regions:
        if sweep_region(config, region, run_id) != 0:
            problems.append(
                f"{region}: resources of run {run_id} remain (see the sweep above)"
            )
    problems += sweep_clickhouse_access(env, now, run_id)
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


def build_parser() -> argparse.ArgumentParser:
    """The cloud_reaper CLI: plan, reap, and reap one named run."""
    parser = argparse.ArgumentParser(
        prog="cloud_reaper.py",
        description="Remove what an expired cloud test run left behind. "
        "Configured by environment; see the module docstring.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="plan|reap")
    commands.add_parser(
        "plan",
        help="validate the configuration, write account= and region= to $GITHUB_OUTPUT",
    )
    reap = commands.add_parser(
        "reap", help="destroy expired runs, then sweep expired resources"
    )
    reap.add_argument(
        "--run",
        metavar="RUN_ID",
        help="reap only this run, now, whatever its expiry. Exits 2 for a run that has "
        "not expired unless --force is given, and 3 when the id has no run record",
    )
    reap.add_argument(
        "--force",
        action="store_true",
        help="with --run: reap the run even though its record says it has not expired. "
        "A cancelled() CI step passes this",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
        if args.command == "reap" and args.force and args.run is None:
            parser.error("--force only applies with --run")
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_REFUSED
    if args.command == "plan":
        return cmd_plan(os.environ)
    if args.run is None:
        return cmd_reap(os.environ)
    return cmd_reap_run(os.environ, args.run, force=args.force)


if __name__ == "__main__":
    sys.exit(main())
