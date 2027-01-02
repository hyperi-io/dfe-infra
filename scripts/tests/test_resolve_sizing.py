#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_resolve_sizing.py
#  Purpose:      Guard the sizing resolver: the deployment matrix IS the test
#                matrix, so a ratio change shows every deployment it moves.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for scripts/resolve_sizing.py.

The matrix below is cloud x tier x focus x estimate band, snapshotted against
`fixtures/sizing/golden-matrix.json`. A change to any ratio in `sizing.yaml`, to
a shape in `compute-shapes.yaml`, or to a formula in the resolver MOVES those
snapshots -- which is the point: it shows every deployment the change touches
before anyone deploys one.

    python3 -m pytest scripts/tests/test_resolve_sizing.py -q

REGENERATING THE SNAPSHOTS IS A DELIBERATE ACT, never a way past a red test.
Read the failing diff first and satisfy yourself the new numbers are the ones you
meant to change, then:

    RESOLVE_SIZING_GOLDEN=write python3 -m pytest scripts/tests/test_resolve_sizing.py

and commit the golden file in the SAME commit as the ratio that moved it, so the
review sees the cause and the effect together.

The cloud answers come from `fixtures/sizing/aws-catalogue-us-west-2.json`,
captured once from the live EC2 and Pricing APIs in us-west-2 and scrubbed.
Re-capture with `python3 scripts/resolve_sizing.py capture --region us-west-2
--fixtures scripts/tests/fixtures/sizing`.
"""

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO_ROOT / "scripts"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sizing"
CATALOGUE = FIXTURES / "aws-catalogue-us-west-2.json"
GOLDEN = FIXTURES / "golden-matrix.json"

sys.path.insert(0, str(SCRIPTS))
import render_dial  # noqa: E402
import resolve_sizing  # noqa: E402
from yaml_subset import parse as parse_dial  # noqa: E402

WRITE_GOLDEN = os.environ.get("RESOLVE_SIZING_GOLDEN") == "write"

# cloud x tier x focus x estimate band. slim and single carry fixed shapes and
# must be REFUSED; 150,000 GB/day is above the generator cap and must be refused
# too, with the professional-services message rather than an extrapolation.
BANDS = (None, 1000, 10000, 50000)
FOCUSES = ("economy", "balanced", "performance")
CLOUDS = ("aws", "onprem")

# Read once, from sizing.yaml itself, rather than hardcoded here -- a test
# call site that does not care about the root volume's own demand still has
# to pass SOMETHING, and the real ratio is what select_shape and
# select_msk_shape actually thread through in production.
_SIZING = resolve_sizing._load(resolve_sizing.SIZING_FILE)
ROOT_VOLUME_DEMAND_MIB_S = resolve_sizing._ratio(
    _SIZING, "floors", "root_volume_demand_mib_s"
).number
ROOT_VOLUME_DEMAND_IOPS = int(
    resolve_sizing._ratio(_SIZING, "floors", "root_volume_demand_iops").number
)


def _dial(
    tmp_path: Path,
    *,
    tier: str = "scale",
    cloud: str = "aws",
    focus: str = "economy",
    estimate: int | None = 10000,
    provider: str = "strimzi",
    controller_pool: str | None = None,
    broker_type: str = "express",
    extra: str = "",
    kafka: dict[str, str] | None = None,
    clickhouse_external: bool = False,
) -> Path:
    """Write one deployment dial and answer its path.

    ``controller_pool`` is left OUT of the kafka block unless a caller names
    one, so the matrix keeps proving what a dial that omits the field resolves
    to -- which is the case every committed deployment is in.
    """
    lines = [
        "apiVersion: dfe.hyperi.io/v1",
        "kind: DeployContext",
        "platform: k8s",
        "metadata:",
        "  name: dfe-test",
        "target:",
        "  provision:",
        f"    cloud: {cloud}",
        "    region: us-west-2",
        f"profile: {tier}",
        "kafka:",
        f"  provider: {provider}",
    ]
    if controller_pool is not None:
        lines.append(f"  controller_pool: {controller_pool}")
    if provider == "msk":
        lines += ["  msk:", f"    broker_type: {broker_type}"]
    lines += [f"  {key}: {value}" for key, value in (kafka or {}).items()]
    if clickhouse_external:
        lines += ["clickhouse:", "  mode: external"]
    lines += [
        "sizing:",
        f"  focus: {focus}",
    ]
    if estimate is not None:
        lines.append(f"  ingest_gb_per_day: {estimate}")
    if extra:
        lines.extend(extra.splitlines())
    lines.append("  spend_warn_usd_month: 5000")
    lines += [
        "retention:",
        "  default_ttl_days: 90",
        "k8s:",
        "  env: test",
        f"  cloud: {cloud}",
    ]
    if tier in resolve_sizing.FIXED_TIERS:
        # Small and Medium are refused without the managed pool.
        sizes = {"min_size": 2, "max_size": 3, "desired_size": 2, "disk_gb": 40}
        lines += ["node_pools:", "  system:", "    shape_ref: eks-system"]
        lines += [f"    {name}: {value}" for name, value in sizes.items()]
    path = tmp_path / "deployment.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _run(
    dial: Path,
    out: Path,
    cloud: str | None = None,
    target: str | None = None,
    previous: Path | None = None,
    migrate: bool = False,
) -> int:
    argv = ["--dial", str(dial), "--fixtures", str(FIXTURES), "--out", str(out)]
    if cloud:
        argv += ["--cloud", cloud]
    if target:
        argv += ["--target", target]
    if previous is not None:
        argv += ["--previous", str(previous)]
    if migrate:
        argv += ["--migrate"]
    return resolve_sizing.main(argv)


def _summary(out: Path, status: int, tier: str = "scale") -> dict[str, object]:
    """The snapshot: the numbers a ratio change would move, and nothing else."""
    values = (out / "sizing" / f"{tier}.values.yaml").read_text(encoding="utf-8")
    report = (out / "sizing" / f"{tier}.report.md").read_text(encoding="utf-8")
    snapshot: dict[str, object] = {
        # 0 clean, 1 a fatal assertion. A4 is fatal only at focus performance, so
        # this is where the warn-versus-fatal split shows up in the diff.
        "status": status,
        "values": [
            line for line in values.splitlines() if line and not line.startswith("##")
        ],
        "partitions": re.search(r"Partitions: \*\*(\d+)\*\*", report)[1],
        "assertions": sorted(
            f"{rule} {use_case}"
            for rule, use_case in re.findall(
                r"^\| (A\d+)(?: \(warn\))? \| ([\w-]+) \|", report, re.M
            )
        ),
    }
    tfvars = out / "sizing.auto.tfvars.json"
    if tfvars.is_file():
        doc = json.loads(tfvars.read_text(encoding="utf-8"))
        snapshot["shapes"] = {
            name: body["instance_types"][0]
            for name, body in doc["resolved_shapes"].items()
        }
        snapshot["pool_sizes"] = {
            name: body["desired_size"] for name, body in doc["node_pools"].items()
        }
    return snapshot


# One case carries deployer overrides, so a change to how they are applied moves
# a snapshot like any other change.
OVERRIDE_CASE = "aws-scale-economy-10000-overridden"
# Every event through a transform, so Kafka holds the _load copy beside _land.
TRANSFORMED_CASE = "aws-scale-economy-10000-transformed"
# More data than three brokers carry, so the scale-out is the resolver's own.
SCALED_OUT_CASE = "aws-scale-economy-50000-scaled-out"
OVERRIDE_BLOCK = """  overrides:
    kafka-broker:
      cpu: 32
      replicas: 6
      instance_type: m9g.8xlarge
      throughput_mibs: 700
    clickhouse:
      memory: 128"""


def _cases() -> list[tuple[str, str, int | None]]:
    return [
        (cloud, focus, band) for cloud in CLOUDS for focus in FOCUSES for band in BANDS
    ]


def _case_name(cloud: str, focus: str, band: int | None) -> str:
    return f"{cloud}-scale-{focus}-{band if band is not None else 'no-estimate'}"


# A kafka.provider AXIS, alongside the cloud x focus x band cross-product --
# not multiplied through it, same reasoning as MSK_CI_BURST_CASE further down:
# provider is orthogonal, and a full cross-product would be disproportionate
# to what these need to prove. msk already gets its own dedicated fixture
# (msk_case) with its own tests, so these are the other two managed tokens.
PROVIDER_AXIS_CASES = {
    "aws-scale-economy-10000-confluent-cloud": "confluent-cloud",
    "aws-scale-economy-10000-redpanda-cloud": "redpanda-cloud",
}


def _matrix_cases() -> dict[str, dict[str, object]]:
    """Every case the matrix snapshots, name -> the _dial keywords that build it.

    test_node_pools_golden.py renders the pool chart from the same cases, so a
    case added here reaches both snapshots.
    """
    cases: dict[str, dict[str, object]] = {
        _case_name(cloud, focus, band): {
            "cloud": cloud,
            "focus": focus,
            "estimate": band,
        }
        for cloud, focus, band in _cases()
    }
    cases[OVERRIDE_CASE] = {"cloud": "aws", "estimate": 10000, "extra": OVERRIDE_BLOCK}
    cases[TRANSFORMED_CASE] = {
        "cloud": "aws",
        "estimate": 10000,
        "extra": "  transformed_share: 1",
    }
    cases[SCALED_OUT_CASE] = {
        "cloud": "aws",
        "estimate": 50000,
        "controller_pool": "separate",
        "extra": "  overrides:\n    kafka-broker:\n      replicas: 6",
    }
    for name, provider in PROVIDER_AXIS_CASES.items():
        cases[name] = {
            "cloud": "aws",
            "focus": "economy",
            "estimate": 10000,
            "provider": provider,
        }
    return cases


@pytest.fixture(scope="module")
def matrix(tmp_path_factory) -> dict[str, object]:
    """Resolve every case in the matrix once, and answer the snapshots."""
    built: dict[str, object] = {}
    for name, dial in _matrix_cases().items():
        out = tmp_path_factory.mktemp(name)
        status = _run(_dial(out, **dial), out, cloud=dial["cloud"])
        built[name] = _summary(out, status)
    return built


def test_the_matrix_matches_its_snapshots(matrix: dict[str, object]) -> None:
    """The deployment matrix IS the test matrix -- see the module docstring."""
    if WRITE_GOLDEN:
        GOLDEN.write_text(
            json.dumps(matrix, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        pytest.skip("golden matrix rewritten -- review the diff before committing it")
    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert matrix == expected


def test_every_case_in_the_matrix_produced_a_snapshot(
    matrix: dict[str, object],
) -> None:
    assert sorted(matrix) == sorted(
        [
            *(_case_name(*case) for case in _cases()),
            OVERRIDE_CASE,
            TRANSFORMED_CASE,
            SCALED_OUT_CASE,
            *PROVIDER_AXIS_CASES,
        ]
    )


@pytest.mark.parametrize("tier", ["slim", "single"])
def test_the_fixed_tiers_are_refused_on_prem(tmp_path: Path, tier: str, capsys) -> None:
    """On-prem has no machines to choose, so slim and single have no answer there."""
    dial = _dial(tmp_path, tier=tier)
    args = ["resolve", "--dial", str(dial), "--cloud", "onprem", "--out", str(tmp_path)]
    assert resolve_sizing.main(args) == 1
    assert "scale tier only" in capsys.readouterr().err


def test_above_the_cap_the_resolver_refuses_rather_than_extrapolating(
    tmp_path: Path, capsys
) -> None:
    dial = _dial(tmp_path, estimate=150000)
    assert _run(dial, tmp_path) == resolve_sizing.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "professional-services" in err
    assert "100,000 GB/day" in err


@pytest.mark.parametrize(
    ("provider", "kafka", "estimate", "way_out"),
    [
        ("redpanda-cloud", None, 12000, None),
        ("redpanda-cloud", None, 13000, "dedicated or byoc"),
        ("redpanda-cloud", {"redpanda_tier": "dedicated"}, 49000, None),
        ("redpanda-cloud", {"redpanda_tier": "dedicated"}, 50000, "byoc"),
        ("redpanda-cloud", {"redpanda_tier": "byoc"}, 100000, None),
        ("confluent-cloud", {"confluent_tier": "basic"}, 30000, None),
        (
            "confluent-cloud",
            {"confluent_tier": "basic"},
            31000,
            "enterprise or freight",
        ),
        ("confluent-cloud", {"confluent_tier": "enterprise"}, 74000, None),
        ("confluent-cloud", {"confluent_tier": "enterprise"}, 75000, "freight"),
        ("confluent-cloud", {"confluent_tier": "freight"}, 100000, None),
    ],
)
def test_a_managed_kafka_refuses_above_what_its_tier_takes(
    tmp_path: Path,
    capsys,
    provider: str,
    kafka: dict[str, str] | None,
    estimate: int,
    way_out: str | None,
) -> None:
    """A tier's limit is in compressed MB/s and the sized rate carries headroom."""
    dial = _dial(
        tmp_path,
        estimate=estimate,
        provider=provider,
        kafka=kafka,
        clickhouse_external=True,
    )
    status = _run(dial, tmp_path)
    err = capsys.readouterr().err
    assert status == (resolve_sizing.EXIT_REFUSED if way_out else 0), err
    if way_out:
        vendor = provider.removesuffix("-cloud")
        assert f"Set kafka.{vendor}_tier to {way_out}." in err


@pytest.mark.parametrize(
    ("focus", "estimate", "share", "fits"),
    [
        ("economy", 50000, 0, True),
        ("economy", 50001, 0, False),
        ("performance", 50000, 0, True),
        ("economy", 50000, 1, True),
        ("balanced", 50000, 1, True),
        ("performance", 37000, 1, True),
        ("performance", 38000, 1, False),
    ],
)
def test_one_clickhouse_shard_stops_at_its_sized_volume(
    tmp_path: Path, capsys, focus: str, estimate: int, share: int, fits: bool
) -> None:
    extra = f"  transformed_share: {share}"
    status = _run(
        _dial(tmp_path, estimate=estimate, focus=focus, extra=extra), tmp_path
    )
    err = capsys.readouterr().err
    assert (status != resolve_sizing.EXIT_REFUSED) is fits, err
    assert ("clickhouse.mode: external" in err) is not fits


def test_an_external_clickhouse_builds_no_clickhouse_nodes(tmp_path: Path) -> None:
    """ClickHouse Cloud runs the datastore, so only Kafka is left to size."""
    _run(_dial(tmp_path, estimate=100000, clickhouse_external=True), tmp_path)
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert not {"clickhouse", "keeper"} & set(doc["node_pools"])
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "4 replicas of 58 vCPU and 232 GiB" in report


def test_no_estimate_reports_the_carried_throughput_rather_than_targeting_it(
    tmp_path: Path,
) -> None:
    dial = _dial(tmp_path, estimate=None)
    _run(dial, tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "No estimate" in report
    assert "REPORTED, not targeted" in report


def test_the_floor_holds_the_broker_count_at_three(tmp_path: Path) -> None:
    dial = _dial(tmp_path, estimate=None)
    _run(dial, tmp_path)
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert doc["node_pools"]["kafka-broker"]["desired_size"] == 3


def test_the_broker_count_grows_with_the_estimate(tmp_path: Path) -> None:
    """Brokers grow to 16 vCPU before another three are added."""
    sized = []
    for band, share in ((1000, 0), (50000, 0), (50000, 1)):
        out = tmp_path / f"{band}-{share}"
        out.mkdir()
        extra = f"  transformed_share: {share}"
        dial = _dial(out, estimate=band, extra=extra, clickhouse_external=share == 1)
        _run(dial, out)
        doc = json.loads((out / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
        sized.append(
            (
                doc["node_pools"]["kafka-broker"]["desired_size"],
                doc["resolved_shapes"]["kafka-broker"]["instance_types"][0],
            )
        )
    assert sized == [(3, "m9g.xlarge"), (3, "m9g.4xlarge"), (6, "m9g.4xlarge")]


@pytest.mark.parametrize("focus", ["economy", "balanced", "performance"])
@pytest.mark.parametrize(
    ("provider", "broker_type"),
    [
        ("strimzi", "express"),
        ("redpanda", "express"),
        ("msk", "standard"),
        ("msk", "express"),
    ],
)
def test_nothing_shrinks_as_the_data_grows(
    tmp_path: Path, provider: str, broker_type: str, focus: str
) -> None:
    sizing = resolve_sizing._load(resolve_sizing.SIZING_FILE)
    before: dict[str, float] = {}
    # Transformed, 37,000 GB a day is the most performance focus fits on one machine.
    for estimate in (1, 300, *range(1000, 37001, 1000)):
        dial = resolve_sizing.read_dial(
            _dial(
                tmp_path,
                estimate=estimate,
                provider=provider,
                broker_type=broker_type,
                focus=focus,
                extra="  transformed_share: 1",
            )
        )
        core = resolve_sizing.size_core(sizing, dial)
        now: dict[str, float] = {"partitions": core.partitions}
        for name, node in core.nodes.items():
            now[f"{name} count"] = node.count
            now[f"{name} vcpu"] = node.count * node.vcpu
            now[f"{name} ram"] = node.count * node.ram_gib
            now[f"{name} disk"] = node.count * node.disk_gib
        shrunk = {k: (before[k], v) for k, v in now.items() if v < before.get(k, 0)}
        assert not shrunk, estimate
        before = now


def test_partitions_divide_evenly_by_the_broker_count(tmp_path: Path) -> None:
    """Every broker count must divide the partitions, or leadership is uneven."""
    for band in BANDS:
        out = tmp_path / str(band)
        out.mkdir()
        _run(_dial(out, estimate=band), out)
        report = (out / "sizing" / "scale.report.md").read_text(encoding="utf-8")
        partitions = int(re.search(r"Partitions: \*\*(\d+)\*\*", report)[1])
        doc = json.loads((out / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
        brokers = doc["node_pools"]["kafka-broker"]["desired_size"]
        assert partitions % brokers == 0, (band, partitions, brokers)


def test_economy_never_trades_the_durability_floor(tmp_path: Path) -> None:
    """The cheapest deployment still runs three brokers, three replicas, three
    controllers. The dial asks for a separate controller pool because that is
    the only mode with a controller pool to count -- a combined quorum runs on
    those same three brokers."""
    _run(
        _dial(tmp_path, focus="economy", estimate=None, controller_pool="separate"),
        tmp_path,
    )
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    for pool in ("kafka-broker", "kraft-controller", "clickhouse", "keeper"):
        assert doc["node_pools"][pool]["desired_size"] >= 3


def test_headroom_rises_with_focus(tmp_path: Path) -> None:
    required: list[float] = []
    for focus in FOCUSES:
        out = tmp_path / focus
        out.mkdir()
        _run(_dial(out, focus=focus), out)
        report = (out / "sizing" / "scale.report.md").read_text(encoding="utf-8")
        required.append(
            float(re.search(r"built for ([\d,.]+) MB/s", report)[1].replace(",", ""))
        )
    assert required == sorted(required)


# ---------------------------------------------------------------------------
# The silent-cap assertions
# ---------------------------------------------------------------------------


def _choice(**overrides) -> resolve_sizing.Choice:
    base = {
        "use_case": "kafka-broker",
        "instance_type": "m9g.8xlarge",
        "fallbacks": [],
        "vcpu": 32,
        "memory_gib": 128.0,
        "generation": 9,
        "generation_policy": "newest",
        "price_policy": "newest",
        "price_usd_hour": 1.5,
        "physical_processor": "AWS Graviton5 Processor",
        "instance_store_gb": 0,
        "baseline_iops": 60000,
        "baseline_throughput_mib_s": 2500.0,
        "maximum_iops": 60000,
        "maximum_throughput_mib_s": 2500.0,
        "volumes": {},
        "count": 3,
    }
    base.update(overrides)
    return resolve_sizing.Choice(**base)


@pytest.fixture(scope="module")
def catalogue() -> resolve_sizing.Catalogue:
    return resolve_sizing.fetch_fixtures(FIXTURES, "us-west-2")


def test_fetch_fixtures_refuses_an_uncaptured_region_by_name() -> None:
    with pytest.raises(
        resolve_sizing.ResolveError, match="capture --region ap-southeast-2"
    ):
        resolve_sizing.fetch_fixtures(FIXTURES, "ap-southeast-2")


def test_a_resolve_writes_the_resolved_shapes_file_keyed_by_region(
    tmp_path: Path,
) -> None:
    """One region's Graviton availability is never committed under another's name."""
    _run(_dial(tmp_path), tmp_path)
    resolved = tmp_path / "shapes" / "resolved"
    assert (resolved / "aws-us-west-2.json").is_file()
    assert not (resolved / "aws.json").is_file()


def test_a1_catches_iops_above_what_the_volume_size_allows(catalogue) -> None:
    """gp3 gives 500 IOPS a GiB; asking past it is rejected at CreateVolume."""
    choice = _choice(
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 20,
                "iops": 16000,
                "throughput_mib_s": 125,
            }
        }
    )
    rules = {
        f.rule
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 0, gp3_usd_per_gib_month=0.08
        )
    }
    assert "A1" in rules


def test_a2_catches_throughput_the_provisioned_iops_cannot_carry(catalogue) -> None:
    """gp3 gives 0.25 MiB/s an IOPS, so 1,000 MiB/s needs 4,000 provisioned IOPS."""
    choice = _choice(
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 4000,
                "iops": 3000,
                "throughput_mib_s": 1000,
            }
        }
    )
    rules = {
        f.rule
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 0, gp3_usd_per_gib_month=0.08
        )
    }
    assert "A2" in rules


def test_a3_catches_the_workloads_demand_summed_past_the_instance_baseline(
    catalogue,
) -> None:
    """The attached instance caps every volume behind it, and says nothing.

    A3 sums `demand_iops` / `demand_throughput_mib_s`, never the plain
    `iops` / `throughput_mib_s` a volume is provisioned for (see
    test_a3_ignores_a_provisioned_ceiling_the_workload_never_demands below).
    """
    choice = _choice(
        baseline_iops=12000,
        maximum_iops=12000,
        volumes={
            "root": {
                "type": "gp3",
                "size_gib": 40,
                "iops": 3000,
                "throughput_mib_s": 125,
                "demand_iops": 3000,
                "demand_throughput_mib_s": 125,
            },
            "data": {
                "type": "gp3",
                "size_gib": 2000,
                "iops": 20000,
                "throughput_mib_s": 500,
                "demand_iops": 20000,
                "demand_throughput_mib_s": 500,
            },
        },
    )
    findings = resolve_sizing.assert_caps(
        choice, {}, catalogue, 0, gp3_usd_per_gib_month=0.08
    )
    assert any(f.rule == "A3" for f in findings)
    assert any("the instance is the ceiling" in f.message for f in findings)


def test_a3_ignores_a_provisioned_ceiling_the_workload_never_demands(catalogue) -> None:
    """Two idle gp3 volumes at gp3's own free minimum must never force a
    bigger instance on their own. A sum of what each is PROVISIONED for,
    3,000 IOPS / 125 MiB/s, is 6,000 / 250 and fails against any instance
    below m9g.2xlarge, even at zero ingest. Root's demand is
    its own mandatory floor (nothing ever asks less of it than that), but
    the data volume's provisioned 500 MiB/s ceiling here is money the
    deployer has not asked to spend, so it must not count.
    """
    choice = _choice(
        baseline_iops=6000,
        baseline_throughput_mib_s=187.5,
        volumes={
            "root": {
                "type": "gp3",
                "size_gib": 40,
                "iops": 3000,
                "throughput_mib_s": 125,
                "demand_iops": 3000,
                "demand_throughput_mib_s": 125,
            },
            "data": {
                "type": "gp3",
                "size_gib": 20,
                "iops": 3000,
                "throughput_mib_s": 500,
                "demand_iops": 0,
                "demand_throughput_mib_s": 0,
            },
        },
    )
    findings = [
        f
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 0, gp3_usd_per_gib_month=0.08
        )
        if f.rule == "A3"
    ]
    assert not findings, findings


@pytest.mark.parametrize(
    ("throughput", "warns"),
    [
        pytest.param(125, False, id="the-gp3-minimum"),
        pytest.param(750, False, id="what-the-instance-sustains"),
        pytest.param(1000, True, id="more-than-the-instance-sustains"),
    ],
)
def test_a4_warns_when_the_volumes_outrun_the_instance(
    catalogue, throughput: int, warns: bool
) -> None:
    choice = _choice(
        instance_type="m9g.4xlarge",
        baseline_iops=24000,
        baseline_throughput_mib_s=750.0,
        maximum_iops=48000,
        maximum_throughput_mib_s=1500.0,
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 400,
                "iops": 6000,
                "throughput_mib_s": throughput,
            }
        },
    )
    findings = [
        f
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 0, gp3_usd_per_gib_month=0.08
        )
        if f.rule == "A4"
    ]
    assert bool(findings) is warns
    for finding in findings:
        assert "m9g.8xlarge" in finding.message
        assert not finding.fatal


def test_a4_leaves_a_burstable_size_alone_when_the_workload_is_not_sustained(
    catalogue,
) -> None:
    choice = _choice(
        use_case="ci-burst",
        instance_type="c9g.4xlarge",
        baseline_iops=24000,
        baseline_throughput_mib_s=750.0,
        maximum_iops=48000,
        volumes={
            "root": {
                "type": "gp3",
                "size_gib": 40,
                "iops": 3000,
                "throughput_mib_s": 1000,
            }
        },
    )
    assert not [
        f
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 0, gp3_usd_per_gib_month=0.08
        )
        if f.rule == "A4"
    ]


def test_a4_honours_a_sustained_field_on_the_shape_entry(catalogue) -> None:
    """When compute-shapes.yaml declares `sustained`, the entry's answer wins."""
    choice = _choice(
        use_case="ci-burst",
        instance_type="c9g.4xlarge",
        baseline_iops=24000,
        baseline_throughput_mib_s=750.0,
        maximum_iops=48000,
        volumes={
            "root": {
                "type": "gp3",
                "size_gib": 40,
                "iops": 3000,
                "throughput_mib_s": 1000,
            }
        },
    )
    findings = resolve_sizing.assert_caps(
        choice, {"sustained": "true"}, catalogue, 0, gp3_usd_per_gib_month=0.08
    )
    assert any(f.rule == "A4" for f in findings)


def test_a5_warns_on_spend_without_failing_the_resolve(catalogue) -> None:
    choice = _choice(
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 100000,
                "iops": 3000,
                "throughput_mib_s": 500,
            }
        }
    )
    findings = [
        f
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 1000, gp3_usd_per_gib_month=0.08
        )
        if f.rule == "A5"
    ]
    assert findings
    assert not findings[0].fatal


def test_a5_prices_storage_at_the_regions_own_rate_not_a_flat_08(catalogue) -> None:
    """A different region's gp3 price must move the same warning threshold.

    The finding's text states no amount any more, so the proof is which side of
    one threshold each region lands on rather than two messages differing.
    """
    choice = _choice(
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 100000,
                "iops": 3000,
                "throughput_mib_s": 500,
            }
        }
    )
    cheap = resolve_sizing.assert_caps(
        choice, {}, catalogue, 10000, gp3_usd_per_gib_month=0.01
    )
    dear = resolve_sizing.assert_caps(
        choice, {}, catalogue, 10000, gp3_usd_per_gib_month=1.00
    )
    assert not [f for f in cheap if f.rule == "A5"]
    assert [f for f in dear if f.rule == "A5"]


def test_a5_states_no_amount_at_all(catalogue) -> None:
    """The report carries no cost figure, the deployer's own threshold included."""
    choice = _choice(
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 100000,
                "iops": 3000,
                "throughput_mib_s": 500,
            }
        }
    )
    finding = next(
        f
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 1000, gp3_usd_per_gib_month=0.08
        )
        if f.rule == "A5"
    )
    assert "$" not in finding.message
    assert "1,000" not in finding.message


def test_gp3_price_per_gib_month_reads_the_regions_own_value() -> None:
    shapes = resolve_sizing._load(resolve_sizing.SHAPES_FILE)
    assert resolve_sizing._gp3_price_per_gib_month(shapes, "aws", "us-west-2") == 0.08


@pytest.mark.parametrize("warns_at", [None, 1])
@pytest.mark.parametrize("tier", ["scale", "single"])
def test_a_region_with_no_storage_price_resolves_without_the_spend_line(
    tmp_path: Path, tier: str, warns_at: int | None
) -> None:
    """Only the spend warning needs the price, and the report says when it's unchecked."""
    region = "ap-southeast-2"
    captured = CATALOGUE.read_text(encoding="utf-8").replace("us-west-2", region)
    (tmp_path / f"aws-catalogue-{region}.json").write_text(captured, encoding="utf-8")
    dial = _dial(tmp_path, tier=tier)
    text = dial.read_text(encoding="utf-8").replace("us-west-2", region)
    dial.write_text(
        text.replace("month: 5000", f"month: {warns_at or ''}"), encoding="utf-8"
    )
    argv = ["--dial", str(dial), "--fixtures", str(tmp_path), "--out", str(tmp_path)]
    assert resolve_sizing.main(argv) == 0
    report = (tmp_path / "sizing" / f"{tier}.report.md").read_text(encoding="utf-8")
    assert "A5" not in report
    assert (f"storage_pricing.{region}" in report) is (warns_at is not None)


@pytest.mark.parametrize("tier", ["scale", "single"])
def test_a_spend_above_the_dials_figure_warns(tmp_path: Path, tier: str) -> None:
    dial = _dial(tmp_path, tier=tier)
    text = dial.read_text(encoding="utf-8").replace("month: 5000", "month: 1")
    dial.write_text(text, encoding="utf-8")
    assert _run(dial, tmp_path) == 0
    report = (tmp_path / "sizing" / f"{tier}.report.md").read_text(encoding="utf-8")
    assert "A5" in report


def test_a7_catches_a_demand_above_what_the_volume_is_provisioned_for(
    catalogue,
) -> None:
    """A demand above the provisioned ceiling is refused BY NAME, never
    silently raised: it names the exact override the deployer has to raise."""
    choice = _choice(
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 2000,
                "iops": 3000,
                "throughput_mib_s": 500,
                "demand_iops": 0,
                "demand_throughput_mib_s": 900,
            }
        }
    )
    findings = [
        f
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 0, gp3_usd_per_gib_month=0.08
        )
        if f.rule == "A7"
    ]
    assert findings
    assert findings[0].fatal
    assert "sizing.overrides.kafka-broker.throughput_mibs" in findings[0].message


def test_an_override_above_demand_lifts_the_demand(catalogue) -> None:
    """The deployer asked for it: raising a volume's provisioned ceiling
    above what the workload was going to demand anyway raises the DEMAND to
    match, so A3's instance-baseline check sees what was actually asked
    for, and A7 does not turn straight around and refuse the same number."""
    choice = _choice(
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 2000,
                "iops": 3000,
                "throughput_mib_s": 500,
                "demand_iops": 0,
                "demand_throughput_mib_s": 200,
            }
        }
    )
    core = resolve_sizing.Core(
        tier="scale",
        focus="economy",
        headroom=0.0,
        estimated=True,
        ingest_gb_per_day=0.0,
        avg_mb_s=0.0,
        peak_mb_s=0.0,
        peak_factor=1.0,
        required_mb_s=0.0,
        carried_mb_s=0.0,
    )
    resolve_sizing._apply_shape_overrides(
        choice, {"kafka-broker": {"throughput_mibs": "900"}}, core, catalogue
    )
    assert choice.volumes["data"]["throughput_mib_s"] == 900
    assert choice.volumes["data"]["demand_throughput_mib_s"] == 900
    assert not [
        f
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 0, gp3_usd_per_gib_month=0.08
        )
        if f.rule == "A7"
    ]


def test_a6_catches_a_storage_class_that_leaves_throughput_unset(catalogue) -> None:
    """Unset, the EBS CSI driver takes 125 MiB/s whatever the volume size."""
    choice = _choice(
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 500,
                "iops": 3000,
                "throughput_mib_s": 0,
            }
        }
    )
    rules = {
        f.rule
        for f in resolve_sizing.assert_caps(
            choice, {}, catalogue, 0, gp3_usd_per_gib_month=0.08
        )
    }
    assert "A6" in rules


def test_the_emitted_storage_classes_never_use_iops_per_gb(tmp_path: Path) -> None:
    """iopsPerGB is silently clamped and allowAutoIOPSPerGBIncrease is silently dearer."""
    _run(_dial(tmp_path), tmp_path)
    body = (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
        encoding="utf-8"
    )
    assert "iopsPerGB" not in body
    assert "allowAutoIOPSPerGBIncrease" not in body
    doc = json.loads(body)
    for use_case, entry in doc.items():
        if use_case.startswith("_"):
            continue
        for name, storage_class in entry["storage_classes"].items():
            assert storage_class["throughput"], (use_case, name)
            assert "iops" in storage_class


# ---------------------------------------------------------------------------
# Selection, prices and the fail-safe
# ---------------------------------------------------------------------------


def test_a_candidate_with_no_price_fails_the_selection(
    catalogue, tmp_path: Path
) -> None:
    """An unpriced candidate must fail loudly rather than win by default."""
    stripped = resolve_sizing.Catalogue(
        region=catalogue.region,
        azs=catalogue.azs,
        types={
            name: resolve_sizing.InstanceType(**{**vars_of(t), "price_usd_hour": None})
            for name, t in catalogue.types.items()
        },
        offerings=catalogue.offerings,
        msk_families=catalogue.msk_families,
        msk_prices=catalogue.msk_prices,
        unparsed=0,
        seen=catalogue.seen,
        source="test",
        captured=catalogue.captured,
    )
    entry = {
        "family": "m",
        "modifiers": "",
        "generation_policy": "newest",
        "generation_pin": "",
        "price_policy": "newest",
        "price_step_max_pct": "",
        "price_generations": "",
        "size": "large",
        "volumes": {},
    }
    demand = resolve_sizing.Node("general", 1, 2, 4, 0, 0, 0, "test")
    with pytest.raises(resolve_sizing.ResolveError, match="no on-demand price"):
        resolve_sizing.select_shape(
            "general",
            entry,
            demand,
            stripped,
            "newest",
            [],
            ROOT_VOLUME_DEMAND_MIB_S,
            ROOT_VOLUME_DEMAND_IOPS,
        )


def vars_of(instance: resolve_sizing.InstanceType) -> dict[str, object]:
    """Field values of an InstanceType, which carries slots and so no __dict__."""
    return {field: getattr(instance, field) for field in instance.__slots__}


def test_too_many_unreadable_type_names_fail_the_selection_loudly(catalogue) -> None:
    """A naming change must not downgrade a pool by silently skipping candidates."""
    broken = resolve_sizing.Catalogue(
        region=catalogue.region,
        azs=catalogue.azs,
        types=catalogue.types,
        offerings=catalogue.offerings,
        msk_families=(),
        msk_prices={},
        unparsed=100,
        seen=400,
        source="test",
        captured=catalogue.captured,
    )
    demand = resolve_sizing.Node("general", 1, 2, 4, 0, 0, 0, "test")
    with pytest.raises(resolve_sizing.ResolveError, match="could not be parsed"):
        resolve_sizing.select_shape(
            "general",
            {"family": "m", "size": "large"},
            demand,
            broken,
            "newest",
            [],
            ROOT_VOLUME_DEMAND_MIB_S,
            ROOT_VOLUME_DEMAND_IOPS,
        )


def test_the_chosen_type_is_offered_in_every_availability_zone(
    tmp_path: Path, catalogue
) -> None:
    """AZs diverge inside one region, and a type missing from one cannot place."""
    _run(_dial(tmp_path), tmp_path)
    doc = json.loads(
        (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )
    for use_case, entry in doc.items():
        if use_case.startswith("_"):
            continue
        for name in entry["instance_types"]:
            assert catalogue.offered_everywhere(name), (use_case, name)


def test_the_resolved_answer_records_the_generation_the_pricing_api_names(
    tmp_path: Path,
) -> None:
    """EC2's ProcessorInfo carries no generation; physicalProcessor is the only source."""
    _run(_dial(tmp_path), tmp_path)
    doc = json.loads(
        (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )
    assert "Graviton" in doc["kafka-broker"]["physical_processor"]
    # The Pricing API supplies the rate as well as the generation, and only the
    # generation is written down.
    assert "price_usd_hour" not in doc["kafka-broker"]


def test_the_clickhouse_shape_keeps_its_local_nvme(tmp_path: Path) -> None:
    """The cache wants local NVMe, so the generation policy may not drop the d modifier."""
    _run(_dial(tmp_path), tmp_path)
    doc = json.loads(
        (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )
    assert "d" in doc["clickhouse"]["instance_types"][0].split(".")[0]
    assert doc["clickhouse"]["instance_store_gb"] > 0


def _clickhouse_core() -> resolve_sizing.Core:
    """The minimal Core build_values needs to reach its clickhouse branch."""
    core = resolve_sizing.Core(
        tier="scale",
        focus="economy",
        headroom=1.0,
        estimated=True,
        ingest_gb_per_day=0.0,
        avg_mb_s=0.0,
        peak_mb_s=0.0,
        peak_factor=1.0,
        required_mb_s=0.0,
        carried_mb_s=0.0,
    )
    core.nodes["clickhouse"] = resolve_sizing.Node(
        "clickhouse", 3, 8, 32, 200, 0, 0, "test"
    )
    return core


def test_the_cache_volume_follows_the_shapes_instance_store() -> None:
    """An r9gd-class choice puts the cache on its own local NVMe, at the size
    the shape resolved; a choice with no instance store (no populated cloud
    does this for clickhouse today, but a future one might) falls back to the
    chart's own pvc default rather than presenting a large gp3 cache as one."""
    core = _clickhouse_core()

    r9gd = _choice(
        use_case="clickhouse",
        instance_type="r9gd.2xlarge",
        instance_store_gb=474,
        volumes={
            "cache": {
                "type": "nvme-instance-store",
                "size_gib": 474,
                "source": "instance-provided",
            }
        },
    )
    values = resolve_sizing.build_values(core, "strimzi", {"clickhouse": r9gd}, None)
    assert values["clickhouse"]["objectStore"] == {
        "cache": {"volume": "instance-store"},
        "cacheSize": "474Gi",
    }

    ebs_only = _choice(
        use_case="clickhouse",
        instance_type="r9g.2xlarge",
        instance_store_gb=0,
        volumes={},
    )
    values = resolve_sizing.build_values(
        core, "strimzi", {"clickhouse": ebs_only}, None
    )
    assert values["clickhouse"]["objectStore"] == {"cache": {"volume": "pvc"}}


def test_the_cache_takes_its_share_of_the_instance_store() -> None:
    """RAID0 puts containerd and the kubelet on the same array, so the cache leaves them room."""
    core = _clickhouse_core()
    core.instance_store_cache_share = 0.8
    r9gd = _choice(
        use_case="clickhouse",
        instance_type="r9gd.2xlarge",
        instance_store_gb=474,
        volumes={
            "cache": {
                "type": "nvme-instance-store",
                "size_gib": 474,
                "source": "instance-provided",
            }
        },
    )
    values = resolve_sizing.build_values(core, "strimzi", {"clickhouse": r9gd}, None)
    assert values["clickhouse"]["objectStore"]["cacheSize"] == "379Gi"


@pytest.mark.parametrize(
    ("vcpu", "reserved"), [(1, 60), (2, 70), (4, 80), (8, 90), (16, 110)]
)
def test_kube_reserved_cpu_follows_nodeadm(vcpu: int, reserved: int) -> None:
    """6% of the first core, 1% of the second, 0.5% of the next two, 0.25% above."""
    assert resolve_sizing._kube_reserved_cpu_m(vcpu) == reserved


def test_a_clickhouse_request_the_size_of_its_node_is_held_to_what_schedules() -> None:
    """r8gd.large has 2 vCPU and a 2-vCPU request: the kubelet's own 70m alone stops it landing."""
    core = _clickhouse_core()
    core.nodes["clickhouse"].vcpu = 2
    core.daemonset_cpu_m = 300
    r8gd = _choice(
        use_case="clickhouse", instance_type="r8gd.large", vcpu=2, memory_gib=16.0
    )
    resources = resolve_sizing.build_values(
        core, "strimzi", {"clickhouse": r8gd}, None
    )["clickhouse"]["resources"]
    assert resources["requests"]["cpu"] == "1630m"
    assert resources["limits"]["cpu"] == "2"


def test_a_clickhouse_request_that_fits_its_node_is_left_whole() -> None:
    core = _clickhouse_core()
    core.daemonset_cpu_m = 300
    big = _choice(
        use_case="clickhouse", instance_type="r8gd.4xlarge", vcpu=16, memory_gib=128.0
    )
    resources = resolve_sizing.build_values(core, "strimzi", {"clickhouse": big}, None)[
        "clickhouse"
    ]["resources"]
    assert resources["requests"]["cpu"] == "8"


def test_an_unresolved_shape_leaves_the_request_at_the_sized_vcpu() -> None:
    """On-prem the resolver chose no shape, so there is no node to hold the request to."""
    resources = resolve_sizing.build_values(_clickhouse_core(), "strimzi", None, None)[
        "clickhouse"
    ]["resources"]
    assert resources["requests"]["cpu"] == "8"


def test_only_a_decided_storage_rides_the_cluster_secret() -> None:
    """A pvc cache is the chart's default, not a decision, so a deploy-repo overlay may still place it."""
    instance_store = {
        "objectStore": {"cache": {"volume": "instance-store"}, "cacheSize": "87Gi"}
    }
    assert resolve_sizing.clickhouse_storage({"clickhouse": instance_store}) == {
        **instance_store,
        "storageModel": "cached-object",
    }
    explicit = {**instance_store, "storageModel": "cached-object"}
    assert resolve_sizing.clickhouse_storage({"clickhouse": explicit}) == explicit
    pvc = {"objectStore": {"cache": {"volume": "pvc"}}}
    assert resolve_sizing.clickhouse_storage({"clickhouse": pvc}) == {}
    local = {"storageModel": "local", "objectStore": {"cache": {"volume": "pvc"}}}
    assert resolve_sizing.clickhouse_storage({"clickhouse": local}) == {
        "storageModel": "local"
    }
    assert resolve_sizing.clickhouse_storage({}) == {}


def test_a_shape_that_wants_its_instance_store_tells_its_node_group(
    tmp_path: Path,
) -> None:
    """Both node paths read one predicate, so a managed group and a Karpenter pool agree."""
    _run(_dial(tmp_path), tmp_path)
    shapes = json.loads(
        (tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8")
    )["resolved_shapes"]
    pools = _pools(tmp_path)
    for use_case, shape in shapes.items():
        node_class = (pools.get(use_case) or {}).get("aws", {}).get("nodeClass", {})
        assert shape.get("instance_store_policy") == node_class.get(
            "instanceStorePolicy"
        ), use_case
    assert shapes["clickhouse"]["instance_store_policy"] == "RAID0"


# ---------------------------------------------------------------------------
# The storage_model dial. auto is the default and omits the chart key
# entirely; cached-object and local are explicit overrides, and only they
# reach the values fragment.
# ---------------------------------------------------------------------------


def test_storage_model_auto_omits_the_key_regardless_of_the_cache_choice() -> None:
    core = _clickhouse_core()
    no_cache = _choice(
        use_case="clickhouse",
        instance_type="r9g.2xlarge",
        instance_store_gb=0,
        volumes={},
    )
    values = resolve_sizing.build_values(
        core, "strimzi", {"clickhouse": no_cache}, None, "auto"
    )
    assert "storageModel" not in values["clickhouse"]

    r9gd = _choice(
        use_case="clickhouse",
        instance_type="r9gd.2xlarge",
        instance_store_gb=474,
        volumes={
            "cache": {
                "type": "nvme-instance-store",
                "size_gib": 474,
                "source": "instance-provided",
            }
        },
    )
    values = resolve_sizing.build_values(
        core, "strimzi", {"clickhouse": r9gd}, None, "auto"
    )
    assert "storageModel" not in values["clickhouse"]
    assert values["clickhouse"]["objectStore"]["cache"]["volume"] == "instance-store"


def test_storage_model_explicit_cached_object_is_written_through() -> None:
    core = _clickhouse_core()
    no_cache = _choice(
        use_case="clickhouse",
        instance_type="r9g.2xlarge",
        instance_store_gb=0,
        volumes={},
    )
    values = resolve_sizing.build_values(
        core, "strimzi", {"clickhouse": no_cache}, None, "cached-object"
    )
    assert values["clickhouse"]["storageModel"] == "cached-object"


def test_storage_model_explicit_local_overrides_an_nvme_cache_choice() -> None:
    """The explicit opt-out wins even on a shape that would otherwise get an
    instance-store cache -- forcing the cache onto the pvc too, so the two
    never disagree (instance-store needs storageBulk object, _storage.tpl)."""
    core = _clickhouse_core()
    r9gd = _choice(
        use_case="clickhouse",
        instance_type="r9gd.2xlarge",
        instance_store_gb=474,
        volumes={
            "cache": {
                "type": "nvme-instance-store",
                "size_gib": 474,
                "source": "instance-provided",
            }
        },
    )
    values = resolve_sizing.build_values(
        core, "strimzi", {"clickhouse": r9gd}, None, "local"
    )
    assert values["clickhouse"]["storageModel"] == "local"
    assert values["clickhouse"]["objectStore"] == {"cache": {"volume": "pvc"}}


def test_dial_storage_model_defaults_to_auto(tmp_path: Path) -> None:
    dial = resolve_sizing.read_dial(_dial(tmp_path))
    assert dial.storage_model == "auto"


@pytest.mark.parametrize("value", ["cached-object", "local", "AUTO"])
def test_dial_storage_model_reads_an_explicit_value(tmp_path: Path, value: str) -> None:
    dial = resolve_sizing.read_dial(_dial(tmp_path, extra=f"  storage_model: {value}"))
    assert dial.storage_model == value.lower()


def test_dial_storage_model_refuses_an_unknown_value(tmp_path: Path, capsys) -> None:
    dial = _dial(tmp_path, extra="  storage_model: glacier")
    assert _run(dial, tmp_path) == 1
    err = capsys.readouterr().err
    assert "sizing.storage_model must be auto, cached-object or local" in err
    assert "'glacier'" in err


# ---------------------------------------------------------------------------
# The controller_pool dial. combined is the default and writes no chart key at
# all, so the kafka chart's own default decides and syncing a fragment onto a
# live cluster cannot move its metadata quorum; separate is the explicit opt-in
# that sizes a controller pool and turns it on.
# ---------------------------------------------------------------------------


def _controller_core() -> resolve_sizing.Core:
    """The minimal Core build_values needs to reach its controller branch.

    The broker node is here because a controller is only ever sized beside
    one -- without it the whole kafka fragment is absent and the controller
    branch proves nothing.
    """
    core = resolve_sizing.Core(
        tier="scale",
        focus="economy",
        headroom=1.0,
        estimated=True,
        ingest_gb_per_day=0.0,
        avg_mb_s=0.0,
        peak_mb_s=0.0,
        peak_factor=1.0,
        required_mb_s=0.0,
        carried_mb_s=0.0,
        partitions=12,
    )
    core.nodes["kafka-broker"] = resolve_sizing.Node(
        "kafka-broker", 3, 2, 8, 100, 0, 0, "test"
    )
    core.nodes["kraft-controller"] = resolve_sizing.Node(
        "kraft-controller", 3, 1, 4, 64, 0, 0, "test"
    )
    return core


def test_controller_pool_combined_writes_no_chart_key_at_all() -> None:
    core = _controller_core()
    values = resolve_sizing.build_values(
        core, "strimzi", None, None, "auto", "combined"
    )
    assert "controllerPool" not in values["kafka"]


def test_controller_pool_separate_enables_the_pool_and_sizes_it() -> None:
    core = _controller_core()
    values = resolve_sizing.build_values(
        core, "strimzi", None, None, "auto", "separate"
    )
    pool = values["kafka"]["controllerPool"]
    assert pool["enabled"] is True
    assert pool["replicas"] == 3
    assert pool["storage"] == {"size": "64Gi"}
    assert pool["resources"]["requests"] == {"cpu": "1", "memory": "4Gi"}


def test_the_charts_own_default_is_what_combined_falls_back_to() -> None:
    """Omitting the key only means combined while the chart's default says so,
    and the chart is a different file in a different language."""
    chart = REPO_ROOT / "helm" / "charts" / "kafka" / "values.yaml"
    body = chart.read_text(encoding="utf-8")
    block = body[body.index("  controllerPool:") :]
    enabled = re.search(r"^\s+enabled:\s*(\S+)", block, re.MULTILINE)
    assert enabled is not None, "the kafka chart declares no controllerPool.enabled"
    assert enabled.group(1) == "false"


def test_dial_controller_pool_defaults_to_combined(tmp_path: Path) -> None:
    dial = resolve_sizing.read_dial(_dial(tmp_path))
    assert dial.controller_pool == "combined"


@pytest.mark.parametrize(
    ("scale_in", "expected"),
    [(None, None), (1800, {"enabled": True, "cooldownSeconds": 1800})],
    ids=["off-writes-no-key", "on-writes-the-window"],
)
def test_broker_scale_in_reaches_the_chart_only_when_on(
    scale_in: int | None, expected: dict | None
) -> None:
    values = resolve_sizing.build_values(
        _controller_core(), "strimzi", None, None, "auto", "combined", None, scale_in
    )
    assert values["kafka"]["autoscaling"].get("scaleIn") == expected


def test_the_charts_own_scale_in_default_is_off() -> None:
    """A fragment with no scaleIn key leaves scale-in off only while the chart says so."""
    body = (REPO_ROOT / "helm" / "charts" / "kafka" / "values.yaml").read_text(
        encoding="utf-8"
    )
    block = body[body.index("    scaleIn:") :]
    enabled = re.search(r"^\s+enabled:\s*(\S+)", block, re.MULTILINE)
    assert enabled is not None
    assert enabled.group(1) == "false"


@pytest.mark.parametrize(
    ("extra", "provider", "expected"),
    [
        ("", "strimzi", None),
        ("  broker_scale_in:\n    enabled: false", "strimzi", None),
        ("  broker_scale_in:\n    enabled: true", "strimzi", 1800),
        (
            "  broker_scale_in:\n    enabled: true\n    cooldown_seconds: 600",
            "strimzi",
            600,
        ),
        ("  broker_scale_in:\n    enabled: yes", "strimzi", "true or false"),
        (
            "  broker_scale_in:\n    enabled: true\n    cooldown_seconds: 3601",
            "strimzi",
            "1 to 3600",
        ),
        (
            "  broker_scale_in:\n    enabled: true\n    cooldown_seconds: 0",
            "strimzi",
            "1 to 3600",
        ),
        ("  broker_scale_in:\n    enabled: true", "msk", "strimzi only"),
    ],
    ids=[
        "absent",
        "off",
        "on-default-window",
        "on-own-window",
        "not-a-bool",
        "window-over-hpa-cap",
        "window-zero",
        "not-strimzi",
    ],
)
def test_dial_broker_scale_in(
    tmp_path: Path, extra: str, provider: str, expected: int | str | None
) -> None:
    path = _dial(tmp_path, provider=provider)
    text = path.read_text(encoding="utf-8").replace(
        f"  provider: {provider}\n",
        f"  provider: {provider}\n{extra}\n" if extra else f"  provider: {provider}\n",
    )
    path.write_text(text, encoding="utf-8")
    if isinstance(expected, str):
        with pytest.raises(resolve_sizing.ResolveError, match=expected):
            resolve_sizing.read_dial(path)
    else:
        assert resolve_sizing.read_dial(path).broker_scale_in == expected


@pytest.mark.parametrize("value", ["combined", "separate", "SEPARATE"])
def test_dial_controller_pool_reads_an_explicit_value(
    tmp_path: Path, value: str
) -> None:
    dial = resolve_sizing.read_dial(_dial(tmp_path, controller_pool=value))
    assert dial.controller_pool == value.lower()


def test_dial_controller_pool_refuses_an_unknown_value(tmp_path: Path, capsys) -> None:
    dial = _dial(tmp_path, controller_pool="dedicated")
    assert _run(dial, tmp_path) == 1
    err = capsys.readouterr().err
    assert "kafka.controller_pool must be one of combined, separate" in err
    assert "'dedicated'" in err


def test_combined_sizes_no_controller_node_pool_or_shape(tmp_path: Path) -> None:
    """A combined quorum runs on the brokers, so a controller node group, a
    Karpenter pool and a resolved shape would all be capacity no pod can land
    on -- and a report row for a node this deployment does not have."""
    assert _run(_dial(tmp_path, estimate=1000), tmp_path) == 0
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert "kraft-controller" not in doc["node_pools"]
    assert "kraft-controller" not in doc["resolved_shapes"]
    assert "kraft-controller" not in _pools(tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "| kraft-controller |" not in report
    assert "the quorum runs on the brokers themselves" in report


def test_separate_sizes_the_controller_node_pool_and_shape(tmp_path: Path) -> None:
    """The opt-in is what makes the controller a real node class, so every
    artefact the combined dial leaves out is back."""
    assert (
        _run(_dial(tmp_path, estimate=1000, controller_pool="separate"), tmp_path) == 0
    )
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert doc["node_pools"]["kraft-controller"]["desired_size"] == 3
    assert doc["resolved_shapes"]["kraft-controller"]["instance_types"]
    assert "kraft-controller" in _pools(tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "| kraft-controller |" in report


def test_combined_refuses_a_node_override_on_the_controller(
    tmp_path: Path, capsys
) -> None:
    """The override has nothing to replace once the node is gone, so it is
    refused by name rather than accepted and silently dropped."""
    extra = "  overrides:\n    kraft-controller:\n      cpu: 8"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 1
    err = capsys.readouterr().err
    assert "sizing.overrides.kraft-controller" in err
    assert "no derived node to override" in err


def test_a_controller_pool_change_is_refused_without_migrate(
    tmp_path: Path, capsys
) -> None:
    """find_locked_changes compares resolved.yaml entries, so the lock fires
    only on a field the resolve itself records."""
    first = tmp_path / "first"
    first.mkdir()
    _run(_dial(first, estimate=1000), first)
    previous = first / "sizing" / "resolved.yaml"

    second = tmp_path / "second"
    second.mkdir()
    status = _run(
        _dial(second, estimate=1000, controller_pool="separate"),
        second,
        previous=previous,
    )

    assert status == resolve_sizing.EXIT_LOCKED_CHANGE
    err = capsys.readouterr().err
    assert "LOCKED controller_mode: combined -> separate" in err
    assert "re-forms the metadata quorum" in err


def test_a_resolve_preserves_an_entry_it_did_not_size(tmp_path: Path) -> None:
    """The file is committed and diffed, so one resolve must not delete another's work."""
    resolved = tmp_path / "shapes" / "resolved"
    resolved.mkdir(parents=True)
    (resolved / "aws-us-west-2.json").write_text(
        json.dumps(
            {
                "_provenance": "hand-written",
                "msk-broker": {"instance_types": ["express.m7g.large"]},
            }
        ),
        encoding="utf-8",
    )
    _run(_dial(tmp_path), tmp_path)
    doc = json.loads((resolved / "aws-us-west-2.json").read_text(encoding="utf-8"))
    assert doc["msk-broker"]["instance_types"] == ["express.m7g.large"]
    assert "kafka-broker" in doc


# ---------------------------------------------------------------------------
# The emitted artefacts
# ---------------------------------------------------------------------------


def test_the_tfvars_names_only_variables_the_root_declares(tmp_path: Path) -> None:
    """A key the root does not declare is an error there, so it never gets emitted."""
    _run(_dial(tmp_path), tmp_path)
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    declared = set(
        re.findall(
            r'^variable "([a-z_]+)"',
            (
                REPO_ROOT / "terraform" / "environments" / "aws" / "variables.tf"
            ).read_text(encoding="utf-8"),
            re.M,
        )
    )
    assert set(doc) <= declared


def test_the_node_pool_objects_carry_every_attribute_the_variable_type_demands(
    tmp_path: Path,
) -> None:
    _run(_dial(tmp_path), tmp_path)
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    demanded = {
        "shape_ref",
        "min_size",
        "max_size",
        "desired_size",
        "capacity_type",
        "disk_gb",
        "labels",
        "taints",
    }
    for pool in doc["node_pools"].values():
        assert set(pool) == demanded
    for shape in doc["resolved_shapes"].values():
        assert (
            {"instance_types", "arch"}
            <= set(shape)
            <= {
                "instance_types",
                "arch",
                "root_volume",
                "instance_store_policy",
            }
        )
        assert set(shape.get("root_volume", {"type": "", "size_gib": 0})) == {
            "type",
            "size_gib",
        }


def test_every_shape_with_a_root_volume_carries_its_type_and_size(
    tmp_path: Path,
) -> None:
    """The toolbox and the forwarder size their root volume from this, never from a literal."""
    shapes = resolve_sizing._load(resolve_sizing.SHAPES_FILE)
    _run(_dial(tmp_path), tmp_path)
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    for use_case, shape in doc["resolved_shapes"].items():
        root = shapes["clouds"]["aws"]["use_cases"][use_case]["volumes"].get("root")
        if root is None:
            assert "root_volume" not in shape, use_case
            continue
        assert shape["root_volume"] == {
            "type": root["type"],
            "size_gib": int(root["size_gib"]),
        }, use_case


def test_the_toolbox_resolves_into_resolved_shapes_and_nowhere_else(
    tmp_path: Path,
) -> None:
    """An on-demand instance is a shape tofu reads, never a pool that stands up nodes."""
    assert _run(_dial(tmp_path), tmp_path) == 0
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert doc["resolved_shapes"]["toolbox"]["instance_types"][0].startswith("t")
    assert "toolbox" not in doc["node_pools"]
    assert "toolbox" not in _pools(tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "| toolbox |" not in report
    resolved = json.loads(
        (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )
    assert (
        resolved["toolbox"]["instance_types"]
        == doc["resolved_shapes"]["toolbox"]["instance_types"]
    )


def test_a_toolbox_override_is_the_type_tofu_launches(tmp_path: Path) -> None:
    extra = "  overrides:\n    toolbox:\n      instance_type: t4g.medium"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 0
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert doc["resolved_shapes"]["toolbox"]["instance_types"] == ["t4g.medium"]


def test_expected_fail_a_toolbox_override_absent_from_the_region_is_refused(
    tmp_path: Path, capsys
) -> None:
    extra = "  overrides:\n    toolbox:\n      instance_type: t99g.small"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 1
    assert "sizing.overrides.toolbox.instance_type" in capsys.readouterr().err


# node-pools' own values.yaml documents its per-class fields in a COMMENT
# above `classes: {}` (empty on purpose -- every field is filled by the
# resolver), so those names never appear as literal `key:` lines there the way
# kafka's and clickhouse-cluster's own defaults do. Checked against this fixed
# contract instead, which mirrors the render guards in
# helm/charts/node-pools/templates/_pools.tpl and templates/karpenter/_karpenter.tpl.
# The keys of a VolumeAttributesClass, which the charts default to an empty map.
VOLUME_ATTRIBUTE_FIELDS = {"driverName", "parameters", "iops", "throughput"}
# The ApplicationSet passes these to every app that KEDA scales.
APP_SCALING_FIELDS = {"keda", "maxReplicaCount"}
POOL_VALUES_FIELDS = {
    "pools",
    "renderer",
    "classes",
    "minVcpu",
    "minMemoryGib",
    # The karpenter-aws renderer's own block in each class, and what it holds.
    "aws",
    "families",
    "arch",
    "capacityTypes",
    "consolidation",
    "policy",
    "after",
    # The disruption budget list, and the four fields one budget is made of.
    "budgets",
    "nodes",
    "reasons",
    "schedule",
    "duration",
    "expireAfter",
    "labels",
    "limits",
    "cpu",
    "memory",
    "weight",
    "nodeClass",
    "rootVolume",
    "sizeGi",
    "type",
    "iops",
    "throughputMibS",
    "instanceStorePolicy",
    "generationGt",
    "generationIn",
    # The NoSchedule taint a dedicated pool carries, and the three fields one
    # taint entry is made of.
    "taints",
    "key",
    "value",
    "effect",
    # The pool label every workload carries, matching build_tfvars' own
    # node_pools labels convention.
    "dfe.hyperi.io/workload",
}


def test_the_values_overlay_names_only_keys_the_charts_declare(tmp_path: Path) -> None:
    """A values key the chart does not read is a number nobody applies."""
    _run(_dial(tmp_path), tmp_path)
    emitted = (tmp_path / "sizing" / "scale.values.yaml").read_text(encoding="utf-8")
    charts = "\n".join(
        (REPO_ROOT / "helm" / "charts" / chart / "values.yaml").read_text(
            encoding="utf-8"
        )
        for chart in ("kafka", "clickhouse-cluster", "dfe-extras")
    )
    declared = set(re.findall(r"^\s*([A-Za-z][A-Za-z0-9]*):", charts, re.M))
    for line in emitted.splitlines():
        stripped = line.strip()
        # A list ITEM (Karpenter's families, capacityTypes, generationIn) has
        # no key of its own -- it belongs to the key the line above it named.
        # A list ITEM opener carries no key of its own -- a scalar item is
        # `- <value>`, and a map item is a bare `-` with its keys below.
        if not stripped or stripped == "-" or stripped.startswith(("##", "- ")):
            continue
        key = line.split(":", 1)[0].strip()
        if key in VOLUME_ATTRIBUTE_FIELDS | APP_SCALING_FIELDS:
            continue
        # Under pools.classes, the key IS the use case (eks-system,
        # kafka-broker, ...) -- a map keyed by name, not a chart-declared field.
        assert (
            key in declared
            or key in POOL_VALUES_FIELDS
            or key in resolve_sizing.USE_CASES
        ), key


def _classes(values: str) -> str:
    """The `pools.classes` block of a values overlay, as text."""
    return values.split("\npools:", 1)[1].split("\n  classes:", 1)[1]


def test_every_pool_class_carries_every_field_the_chart_guard_requires(
    tmp_path: Path,
) -> None:
    """Mirrors the render guard in helm/charts/node-pools/templates/karpenter/_karpenter.tpl."""
    _run(_dial(tmp_path), tmp_path)
    values = (tmp_path / "sizing" / "scale.values.yaml").read_text(encoding="utf-8")
    assert '\npools:\n  renderer: "karpenter-aws"\n' in values
    classes = _classes(values)
    for required in (
        "families:",
        "arch:",
        "capacityTypes:",
        "consolidation:",
        "policy:",
        "after:",
        "budgets:",
        "expireAfter:",
        "limits:",
    ):
        assert required in classes, required
    # Every class names a generation floor or a pin under aws -- never neither,
    # and never both -- exactly as the chart's guard demands.
    for class_body in re.split(r"^    \S+:$", classes, flags=re.M)[1:]:
        aws = class_body.split("\n      aws:\n", 1)[1]
        assert ("generationGt:" in aws) != ("generationIn:" in aws)


def test_every_aws_only_field_sits_under_the_class_aws_block(tmp_path: Path) -> None:
    """The chart refuses an AWS field beside the shared ones, so the resolver never writes one there."""
    _run(_dial(tmp_path), tmp_path)
    for name, body in _pools(tmp_path).items():
        assert not {"families", "generationGt", "generationIn", "nodeClass"} & set(
            body
        ), name
        assert set(body["aws"]) <= {
            "families",
            "generationGt",
            "generationIn",
            "nodeClass",
        }, name


def test_the_dedicated_node_groups_are_tainted_and_the_shared_ones_are_not(
    tmp_path: Path,
) -> None:
    """An untainted dedicated group is what let cnpg, dfe-ui and forgejo take the
    CPU ClickHouse and Kafka were sized for. The dial asks for a separate
    controller pool so every dedicated use case has a group to check."""
    _run(_dial(tmp_path, controller_pool="separate"), tmp_path)
    pools = json.loads(
        (tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8")
    )["node_pools"]
    for use_case in resolve_sizing.DEDICATED_USE_CASES:
        assert pools[use_case]["taints"] == [
            {
                "key": resolve_sizing.WORKLOAD_LABEL,
                "value": use_case,
                "effect": "NO_SCHEDULE",
            }
        ], use_case
        assert pools[use_case]["labels"] == {resolve_sizing.WORKLOAD_LABEL: use_case}, (
            use_case
        )
    for use_case, body in pools.items():
        if use_case not in resolve_sizing.DEDICATED_USE_CASES:
            assert body["taints"] == [], use_case


def test_every_dedicated_karpenter_pool_carries_the_same_taint(tmp_path: Path) -> None:
    """Karpenter takes NoSchedule where the managed group takes NO_SCHEDULE, so
    a node the pool adds refuses what the managed group refuses. The dial asks
    for a separate controller pool so every dedicated use case has one to
    check."""
    _run(_dial(tmp_path, controller_pool="separate"), tmp_path)
    pools = _pools(tmp_path)
    for use_case in resolve_sizing.DEDICATED_USE_CASES:
        assert pools[use_case]["taints"] == [
            {
                "key": resolve_sizing.WORKLOAD_LABEL,
                "value": use_case,
                "effect": "NoSchedule",
            }
        ], use_case
    for use_case, body in pools.items():
        if use_case not in resolve_sizing.DEDICATED_USE_CASES:
            assert "taints" not in body, use_case


@pytest.mark.parametrize(
    ("estimate", "extra", "floors"),
    [
        (1000, "", {"kafka-broker": (4, 16), "clickhouse": (2, 16)}),
        (10000, "", {"kafka-broker": (4, 16), "clickhouse": (32, 256)}),
        # A smaller node than the one asked for sustains less volume speed.
        (
            1000,
            "  overrides:\n    kafka-broker:\n      instance_type: m9g.4xlarge",
            {"kafka-broker": (16, 64), "clickhouse": (2, 16)},
        ),
    ],
)
def test_each_pool_holds_its_nodes_to_a_size_its_pod_fits(
    tmp_path: Path, estimate: int, extra: str, floors: dict[str, tuple[int, int]]
) -> None:
    dial = _dial(tmp_path, estimate=estimate, controller_pool="separate", extra=extra)
    assert _run(dial, tmp_path) == 0
    held = {
        name: (body["minVcpu"], body["minMemoryGib"])
        for name, body in _pools(tmp_path).items()
        if "minVcpu" in body
    }
    assert held == floors | {"keeper": (2, 8), "kraft-controller": (2, 8)}


def test_the_pool_classes_are_written_where_bootstrap_can_read_them(
    tmp_path: Path,
) -> None:
    """bootstrap.sh ships no YAML parser, and the values overlay only reaches a
    cluster through a deploy repo -- so the renderer and classes are written
    again as one line of JSON for the cluster-secret annotation."""
    _run(_dial(tmp_path), tmp_path)
    body = (tmp_path / "sizing" / "scale.pools.json").read_text(encoding="utf-8")
    assert body.count("\n") == 1, "the annotation takes one line"
    pools = json.loads(body)
    assert set(pools) == {"renderer", "classes"}
    assert pools["renderer"] == resolve_sizing.POOL_RENDERER
    values = (tmp_path / "sizing" / "scale.values.yaml").read_text(encoding="utf-8")
    for name in pools["classes"]:
        assert f"\n    {name}:\n" in _classes(values), name
    assert "'" not in body, "a single quote would break the annotation's own quoting"


def test_the_data_chart_sizing_covers_both_data_charts(tmp_path: Path) -> None:
    """The scale profile requires the file."""
    _run(_dial(tmp_path), tmp_path)
    path = tmp_path / "sizing" / "scale.data-charts.values.yaml"
    sized = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(sized) == {"clickhouse", "kafka", "keda"}


def test_the_report_cites_a_source_and_a_confidence_for_every_ratio(
    tmp_path: Path,
) -> None:
    """A number nobody can check later is how a wrong cluster gets built confidently."""
    _run(_dial(tmp_path), tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| `([\w.]+)` \| .+ \| ([\w-]+) \| (\S+) ", report, re.M)
    assert len(rows) > 20
    for path, confidence, source in rows:
        assert confidence in resolve_sizing.__dict__.get(
            "CONFIDENCE", ()
        ) or confidence in (
            "vendor-documented",
            "benchmark-named-hardware",
            "rule-of-thumb",
            "dfe-core-evidence",
            "measured",
            "measure-only",
        ), path
        assert source.startswith(
            ("http", "sizing/", "shapes/", "helm/", "docs/", "dfe-")
        ), (
            path,
            source,
        )


def test_the_report_states_where_the_ceiling_is(tmp_path: Path) -> None:
    _run(_dial(tmp_path), tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "100,000 GB/day" in report
    assert "professional-services" in report


# ---------------------------------------------------------------------------
# On-prem: demand, and the refusal that validates it
# ---------------------------------------------------------------------------


def test_onprem_emits_the_node_requirements_table(tmp_path: Path) -> None:
    _run(_dial(tmp_path, cloud="onprem"), tmp_path, cloud="onprem")
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "On-prem node requirements" in report
    assert "Bootstrap REFUSES" in report
    assert "| kafka-broker |" in report


def test_onprem_states_the_override_and_its_warning(tmp_path: Path) -> None:
    dial = _dial(tmp_path, cloud="onprem", extra='  allow_undersized: "true"')
    _run(dial, tmp_path, cloud="onprem")
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "OVERRIDES the refusal" in report
    assert "THE WARNING STANDS" in report


def test_onprem_resolves_no_instance_type(tmp_path: Path) -> None:
    """We do not create these nodes, so there is no shape to pick -- only a demand."""
    _run(_dial(tmp_path, cloud="onprem"), tmp_path, cloud="onprem")
    assert not (tmp_path / "shapes" / "resolved" / "onprem.json").exists()
    assert (tmp_path / "sizing" / "scale.values.yaml").is_file()


# ---------------------------------------------------------------------------
# Deployer overrides
# ---------------------------------------------------------------------------


def test_an_override_replaces_the_derived_value_and_says_so(tmp_path: Path) -> None:
    _run(_dial(tmp_path, extra=OVERRIDE_BLOCK), tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "Overridden by the deployer" in report
    assert "| kafka-broker | `replicas` | 3 | **6** |" in report
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert doc["node_pools"]["kafka-broker"]["desired_size"] == 6
    assert doc["resolved_shapes"]["kafka-broker"]["instance_types"] == ["m9g.8xlarge"]


def test_an_override_still_runs_through_the_assertions(tmp_path: Path) -> None:
    """An override is a different answer, never an exemption from a ceiling."""
    extra = "  overrides:\n    kafka-broker:\n      iops: 90000"
    _run(_dial(tmp_path, extra=extra), tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "| A1" in report
    assert "90,000 IOPS" in report


def test_an_override_naming_a_type_a_zone_does_not_offer_is_refused(
    tmp_path: Path, capsys
) -> None:
    """AZs diverge inside one region, and a node pool cannot place in the gap."""
    extra = "  overrides:\n    kafka-broker:\n      instance_type: a1.xlarge"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 1
    assert "missing from at least one" in capsys.readouterr().err


def test_an_override_naming_a_type_the_region_has_never_heard_of_is_refused(
    tmp_path: Path, capsys
) -> None:
    extra = "  overrides:\n    kafka-broker:\n      instance_type: m99g.4xlarge"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 1
    assert "is not offered in" in capsys.readouterr().err


def test_an_unknown_override_field_is_refused(tmp_path: Path, capsys) -> None:
    extra = "  overrides:\n    kafka-broker:\n      cores: 8"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 1
    assert "not a field" in capsys.readouterr().err


def test_an_override_on_an_unknown_use_case_is_refused(tmp_path: Path, capsys) -> None:
    extra = "  overrides:\n    kafka-brokers:\n      cpu: 8"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 1
    assert "not a use case" in capsys.readouterr().err


def test_the_committed_dial_template_parses_with_no_overrides(tmp_path: Path) -> None:
    """`overrides: {}` in the shipped template must not read as a broken map."""
    dial = resolve_sizing.read_dial(REPO_ROOT / "deployment.example.yaml")
    assert dial.overrides == {}


# ---------------------------------------------------------------------------
# MSK, whose broker types are not EC2 types
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("broker_type", "namespace"),
    [("express", "express.m7g."), ("standard", "kafka.m7g.")],
)
def test_the_msk_path_resolves_a_broker_shape(
    tmp_path: Path, broker_type: str, namespace: str
) -> None:
    _run(
        _dial(tmp_path, provider="msk", broker_type=broker_type, estimate=1000),
        tmp_path,
    )
    doc = json.loads(
        (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )
    entry = doc["msk-broker"]
    assert entry["instance_types"][0].startswith(namespace)
    assert "price_usd_hour" not in entry


@pytest.mark.parametrize(("provider", "stated"), [("strimzi", True), ("msk", False)])
def test_the_report_states_byte_retention_only_where_the_broker_sets_it(
    tmp_path: Path, provider: str, stated: bool
) -> None:
    """The MSK module sets time retention alone."""
    _run(_dial(tmp_path, provider=provider, broker_type="standard"), tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "log.retention.ms" in report
    assert ("log.retention.bytes" in report) is stated


@pytest.mark.parametrize("broker_type", ["", "serverless"])
def test_expected_fail_an_msk_dial_without_a_broker_type_is_refused(
    tmp_path: Path, broker_type: str, capsys
) -> None:
    dial = _dial(tmp_path, provider="msk", broker_type=broker_type, estimate=1000)
    assert _run(dial, tmp_path) != 0
    assert "kafka.msk.broker_type" in capsys.readouterr().err


def test_an_msk_family_with_no_price_fails_the_selection(catalogue) -> None:
    """The broker namespace is its own, so an unpriced family must fail by name."""
    unpriced = resolve_sizing.Catalogue(
        region=catalogue.region,
        azs=catalogue.azs,
        types=catalogue.types,
        offerings=catalogue.offerings,
        msk_families=catalogue.msk_families,
        msk_prices={},
        unparsed=0,
        seen=catalogue.seen,
        source="test",
        captured=catalogue.captured,
    )
    demand = resolve_sizing.Node("msk-broker", 3, 2, 8, 0, 0, 0, "test")
    with pytest.raises(resolve_sizing.ResolveError, match=r"lists no express\.m7g"):
        resolve_sizing.select_msk_shape(
            "msk-broker",
            {"family": "m", "generation_pin": "7", "size": "large", "volumes": {}},
            demand,
            unpriced,
            ROOT_VOLUME_DEMAND_MIB_S,
            ROOT_VOLUME_DEMAND_IOPS,
        )


MSK_NEWEST = {
    "family": "m",
    "generation_policy": "newest",
    "generation_pin": "",
    "size": "large",
    "volumes": {},
}


def _msk_catalogue(
    catalogue: resolve_sizing.Catalogue,
    generation: int,
    sizes: tuple[str, ...],
    *,
    express: bool = True,
    suffix: str = "g",
) -> resolve_sizing.Catalogue:
    """`catalogue` with MSK also offering `m<generation><suffix>` at `sizes`.

    The EC2 type of the same name is added too, cloned from m7g, since that is where
    a size's vCPU and memory come from. `express=False` adds the provisioned broker
    type, which the Pricing API lists with no `express.` prefix.
    """
    types = dict(catalogue.types)
    prices = dict(catalogue.msk_prices)
    for size in sizes:
        name = f"m{generation}{suffix}.{size}"
        types[name] = dataclasses.replace(
            catalogue.types[f"m7g.{size}"], name=name, generation=generation
        )
        prices[f"express.{name}" if express else name] = catalogue.msk_prices[
            f"express.m7g.{size}"
        ]
    return dataclasses.replace(
        catalogue, types=types, msk_prices=prices, msk_families=tuple(sorted(prices))
    )


def _select_msk(
    catalogue: resolve_sizing.Catalogue,
    entry: dict[str, object],
    vcpu: int = 2,
    *,
    standard: bool = False,
) -> resolve_sizing.Choice:
    demand = resolve_sizing.Node("msk-broker", 3, vcpu, 8, 640, 0, 0, "test")
    return resolve_sizing.select_msk_shape(
        "msk-broker",
        entry,
        demand,
        catalogue,
        ROOT_VOLUME_DEMAND_MIB_S,
        ROOT_VOLUME_DEMAND_IOPS,
        standard=standard,
    )


def test_newest_takes_a_standard_generation_the_day_msk_prices_it(catalogue) -> None:
    """Standard reads the unprefixed Pricing name and names it kafka.*, with the core's disk as its volume."""
    both = _msk_catalogue(catalogue, 8, ("large", "xlarge"), express=False)
    chosen = _select_msk(both, MSK_NEWEST, standard=True)
    assert (chosen.instance_type, chosen.generation) == ("kafka.m8g.large", 8)
    assert chosen.volumes["data"]["size_gib"] == 640


def test_standard_does_not_mistake_an_express_generation_for_its_own(catalogue) -> None:
    express_only = _msk_catalogue(catalogue, 8, ("large", "xlarge"))
    chosen = _select_msk(express_only, MSK_NEWEST, standard=True)
    assert chosen.instance_type == "kafka.m7g.large"


def test_newest_resolves_the_msk_broker_to_the_generation_the_pricing_api_lists(
    catalogue,
) -> None:
    """The captured catalogue prices Express at m7g only, as the live Pricing API does in every region."""
    chosen = _select_msk(catalogue, MSK_NEWEST)
    assert (chosen.instance_type, chosen.generation) == ("express.m7g.large", 7)
    assert chosen.generation_policy == "newest"


def test_newest_takes_an_express_generation_the_day_msk_prices_it(catalogue) -> None:
    both = _msk_catalogue(catalogue, 8, ("large", "xlarge", "2xlarge", "4xlarge"))
    chosen = _select_msk(both, MSK_NEWEST)
    assert (chosen.instance_type, chosen.generation) == ("express.m8g.large", 8)
    assert chosen.fallbacks == ["express.m8g.xlarge", "express.m8g.2xlarge"]


def test_newest_does_not_mistake_a_provisioned_generation_for_an_express_one(
    catalogue,
) -> None:
    """MSK Provisioned lists m8g.large with no `express.` prefix, and builds a Standard cluster."""
    provisioned = _msk_catalogue(catalogue, 8, ("large",), express=False)
    assert _select_msk(provisioned, MSK_NEWEST).instance_type == "express.m7g.large"


def test_newest_skips_an_express_generation_that_is_not_graviton(catalogue) -> None:
    x86 = _msk_catalogue(catalogue, 8, ("large",), suffix="i")
    assert "express.m8i.large" in x86.msk_prices
    assert _select_msk(x86, MSK_NEWEST).instance_type == "express.m7g.large"


def test_newest_does_not_undersize_a_demand_the_new_generation_cannot_yet_carry(
    catalogue,
) -> None:
    """A generation priced for its small sizes first would otherwise cap a 16 vCPU broker at its largest."""
    partial = _msk_catalogue(catalogue, 8, ("large", "xlarge"))
    assert _select_msk(partial, MSK_NEWEST, vcpu=2).instance_type == "express.m8g.large"
    assert (
        _select_msk(partial, MSK_NEWEST, vcpu=16).instance_type == "express.m7g.4xlarge"
    )


def test_a_pinned_msk_shape_stays_on_its_generation_when_a_newer_one_is_priced(
    catalogue,
) -> None:
    both = _msk_catalogue(catalogue, 8, ("large",))
    pinned = {**MSK_NEWEST, "generation_policy": "pinned", "generation_pin": "7"}
    assert _select_msk(both, pinned).instance_type == "express.m7g.large"


def test_an_msk_shape_names_the_pin_it_cannot_find_and_refuses_a_policy_it_cannot_apply(
    catalogue,
) -> None:
    with pytest.raises(resolve_sizing.ResolveError, match=r"lists no express\.m9g"):
        _select_msk(
            catalogue,
            {**MSK_NEWEST, "generation_policy": "pinned", "generation_pin": "9"},
        )
    with pytest.raises(resolve_sizing.ResolveError, match="newest or pinned"):
        _select_msk(
            catalogue, {**MSK_NEWEST, "generation_policy": "newest-with-modifiers"}
        )


def test_the_shipped_msk_broker_follows_the_newest_generation_in_every_cloud() -> None:
    """A generation written into the data file goes stale the day MSK sells the next one."""
    shapes = resolve_sizing._load(resolve_sizing.SHAPES_FILE)
    for cloud in ("aws", "gcp", "azure", "onprem"):
        entry = resolve_sizing._at(shapes, "clouds", cloud, "use_cases", "msk-broker")
        assert (entry["generation_policy"], str(entry["generation_pin"])) == (
            "newest",
            "",
        ), cloud


def test_the_msk_broker_reads_the_same_demand_the_self_hosted_broker_would(
    tmp_path: Path,
) -> None:
    """A managed broker is the same requirement, asked of a vendor."""
    for band, smallest in ((1000, "express.m7g.large"), (10000, "express.m7g.xlarge")):
        out = tmp_path / str(band)
        out.mkdir()
        _run(_dial(out, provider="msk", estimate=band), out)
        doc = json.loads(
            (out / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
                encoding="utf-8"
            )
        )
        assert doc["msk-broker"]["instance_types"][0] == smallest, band


def test_a_managed_broker_is_never_a_kubernetes_node_pool(tmp_path: Path) -> None:
    """AWS runs those brokers, so no node group of ours creates them."""
    _run(_dial(tmp_path, provider="msk", estimate=10000), tmp_path)
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert "msk-broker" not in doc["node_pools"]
    assert "msk-broker" in doc["resolved_shapes"]


@pytest.mark.parametrize(
    ("share", "size"),
    [
        pytest.param(None, "3105Gi", id="no-transform-keeps-the-land-copy-alone"),
        pytest.param("0", "3105Gi", id="a-stated-zero-is-the-same"),
        pytest.param("0.5", "5402Gi", id="half-transformed"),
        pytest.param("1", "7699Gi", id="all-transformed-holds-both-copies"),
    ],
)
def test_the_broker_disk_holds_a_load_copy_only_for_what_a_transform_rewrites(
    tmp_path: Path, share: str | None, size: str
) -> None:
    """A transformed event sits in Kafka twice for the retention window: raw on
    <source>_land and, 1.48 times larger, on <source>_load. The default path has no
    transform and no _load topic. 10,000 GB/day, compressed 4 times, over 24h on three
    brokers at RF3 and 0.75 headroom is 3105 GiB for the land copy alone."""
    extra = f"  transformed_share: {share}" if share is not None else ""
    _run(_dial(tmp_path, estimate=10000, extra=extra), tmp_path)
    values = yaml.safe_load(
        (tmp_path / "sizing" / "scale.values.yaml").read_text(encoding="utf-8")
    )
    assert values["kafka"]["replicas"] == 3
    assert values["kafka"]["storage"]["size"] == size


@pytest.mark.parametrize("share", ["-0.1", "1.5"])
def test_expected_fail_a_transformed_share_outside_0_and_1_is_refused(
    tmp_path: Path, share: str, capsys
) -> None:
    assert (
        _run(
            _dial(tmp_path, estimate=10000, extra=f"  transformed_share: {share}"),
            tmp_path,
        )
        != 0
    )
    assert "sizing.transformed_share" in capsys.readouterr().err


@pytest.mark.parametrize(("estimate", "brokers"), [(1000, 3), (50000, 3)])
def test_the_msk_broker_count_reaches_tofu_with_its_shape(
    tmp_path: Path, estimate: int, brokers: int
) -> None:
    """The broker size is chosen for a broker count, so that count is what MSK must build."""
    _run(_dial(tmp_path, provider="msk", estimate=estimate), tmp_path)
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert doc["resolved_shapes"]["msk-broker"]["count"] == brokers
    assert "data_volume" not in doc["resolved_shapes"]["msk-broker"]
    assert all(
        "count" not in shape
        for name, shape in doc["resolved_shapes"].items()
        if name != "msk-broker"
    )


@pytest.mark.parametrize(
    ("estimate", "retention_h", "brokers", "volume"),
    [
        (1000, None, 3, {"size_gib": 311}),
        (10000, None, 3, {"size_gib": 3105}),
        (10000, 72, 3, {"size_gib": 9314}),
        (50000, None, 3, {"size_gib": 15523, "throughput_mib_s": 400}),
        (50000, 72, 9, {"size_gib": 15523}),
    ],
)
def test_a_standard_broker_volume_reaches_tofu_with_its_shape(
    tmp_path: Path,
    estimate: int,
    retention_h: int | None,
    brokers: int,
    volume: dict[str, int],
) -> None:
    """The disk holds the topics' retention, and a broker's volume stops at 16,384 GiB."""
    dial = _dial(tmp_path, provider="msk", broker_type="standard", estimate=estimate)
    if retention_h:
        text = dial.read_text(encoding="utf-8").replace(
            "    broker_type: standard\n",
            "    broker_type: standard\n"
            f"    log_retention_ms: {retention_h * 3_600_000}\n",
        )
        dial.write_text(text, encoding="utf-8")
    _run(dial, tmp_path)
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    broker = doc["resolved_shapes"]["msk-broker"]
    assert broker["count"] == brokers
    assert broker["data_volume"] == volume


def test_an_express_to_standard_change_is_locked(tmp_path: Path, capsys) -> None:
    first = tmp_path / "first"
    first.mkdir()
    _run(_dial(first, provider="msk", estimate=1000), first)
    second = tmp_path / "second"
    second.mkdir()
    dial = _dial(second, provider="msk", broker_type="standard", estimate=1000)
    status = _run(dial, second, previous=first / "sizing" / "resolved.yaml")
    assert status == resolve_sizing.EXIT_LOCKED_CHANGE
    assert (
        "LOCKED kafka_provider: msk-express -> msk-standard" in capsys.readouterr().err
    )


@pytest.mark.parametrize("broker_type", ["express", "standard"])
def test_the_msk_path_sizes_no_broker_pvc_or_controller_pool(
    tmp_path: Path, broker_type: str
) -> None:
    """MSK runs the brokers and their metadata quorum, so the chart sizes neither."""
    _run(
        _dial(tmp_path, provider="msk", broker_type=broker_type, estimate=1000),
        tmp_path,
    )
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert "kraft-controller" not in doc["resolved_shapes"]
    values = (tmp_path / "sizing" / "scale.values.yaml").read_text(encoding="utf-8")
    assert "replicas" not in values.split("clickhouse:")[0]


# ---------------------------------------------------------------------------
# Sizing up, rather than reporting a volume the instance cannot carry
# ---------------------------------------------------------------------------


def test_the_instance_steps_up_until_it_sustains_its_own_volumes(
    tmp_path: Path,
) -> None:
    """A3 fires only when no size in the family can carry the DEMANDED IO.

    A volume's provisioned ceiling (clickhouse's data volume asks for
    500 MiB/s at every scale) is money the deployer is free to leave unused,
    not traffic the instance has to carry. The persisted file has no demand
    in it (see _shape_volumes), so this derives it as the resolver does and
    checks every chosen instance's own _volumes_fit against it.
    """
    dial_path = _dial(tmp_path)
    _run(dial_path, tmp_path)
    doc = json.loads(
        (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )

    sizing = resolve_sizing._load(resolve_sizing.SIZING_FILE)
    shapes = resolve_sizing._load(resolve_sizing.SHAPES_FILE)
    dial = resolve_sizing.read_dial(dial_path, cloud="aws")
    core = resolve_sizing.size_core(sizing, dial)
    live_catalogue = resolve_sizing.fetch_fixtures(FIXTURES, "us-west-2")

    for use_case, entry in doc.items():
        if use_case.startswith("_") or use_case == "msk-broker":
            continue
        chosen_name = entry["instance_types"][0]
        chosen = live_catalogue.types[chosen_name]
        shape_entry = resolve_sizing._at(shapes, "clouds", "aws", "use_cases", use_case)
        demand = core.nodes.get(
            resolve_sizing.BROKER_DEMAND.get(use_case, use_case)
        ) or resolve_sizing.Node(use_case, 1, 0, 0, 0, 0, 0, "cluster overhead")
        built = resolve_sizing._resolve_volumes(
            shape_entry,
            demand,
            chosen,
            core.root_volume_demand_mib_s,
            core.root_volume_demand_iops,
        )
        assert resolve_sizing._volumes_fit(built, chosen), use_case


def test_the_step_up_is_reported_with_its_price_delta(catalogue) -> None:
    """A demand no size in the family can carry at its own floor size steps up
    within the family, and the note says by how much and at what price.

    Built from a synthetic demand and a hand-shaped entry rather than a dial
    band, so the step-up path stays covered whatever sizing.yaml's own ratios
    resolve to -- Keeper's fixed 6,000-IOPS target used to be the one thing in
    the whole golden matrix that forced this path, and scaling it to the
    resolved ingest means nothing in that matrix triggers it any more.
    """
    entry = {
        "family": "m",
        "modifiers": "",
        "generation_policy": "newest",
        "generation_pin": "",
        "price_policy": "newest",
        "price_step_max_pct": "",
        "price_generations": "",
        "size": "large",
        "volumes": {
            "root": {
                "type": "gp3",
                "size_gib": "40",
                "size_formula": "fixed",
                "iops": "3000",
                "throughput_mib_s": "125",
                "throughput_policy": "instance-baseline",
            },
            "data": {
                "type": "gp3",
                "size_gib": "",
                "size_formula": "iops-derived",
                "iops": "6000",
                "throughput_mib_s": "125",
            },
        },
    }
    # m9g.large's own baseline is 3,600 IOPS; m9g.xlarge's is 6,000. 5,000
    # demanded plus root's 300 is 5,300 -- above large, comfortably under
    # xlarge, so exactly one step.
    demand = resolve_sizing.Node(
        "keeper", 3, 1, 3, 20, 5000, 0, "test demand above the floor size's baseline"
    )
    notes: list[str] = []
    choice = resolve_sizing.select_shape(
        "keeper",
        entry,
        demand,
        catalogue,
        "newest",
        notes,
        ROOT_VOLUME_DEMAND_MIB_S,
        ROOT_VOLUME_DEMAND_IOPS,
    )
    assert choice.instance_type == "m9g.xlarge", choice.instance_type
    assert any("stepped up from" in note for note in notes), notes
    assert any("an hour a node" in note for note in notes), notes


def test_a_root_volume_takes_what_the_instance_has_left_to_give(tmp_path: Path) -> None:
    """A fixed 125 MiB/s root on a size whose baseline is 95 is a silent clamp."""
    _run(_dial(tmp_path), tmp_path)
    doc = json.loads(
        (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )
    root = doc["kafka-broker"]["volumes"]["root"]
    assert root["source"] == "instance-baseline"
    assert root["throughput_mib_s"] >= 125


# ---------------------------------------------------------------------------
# The fixture itself
# ---------------------------------------------------------------------------


def test_the_captured_fixture_carries_nothing_account_specific() -> None:
    """dfe-infra goes public at GA, so a committed fixture holds no account detail."""
    assert not resolve_sizing._scrub_findings(CATALOGUE.read_text(encoding="utf-8"))


def test_a_live_answer_is_read_in_the_fixtures_unit(catalogue) -> None:
    """AWS answers c6g.large with 630 Mbit/s as 78.75 MB/s."""
    live = resolve_sizing._instance_from_api(
        {
            "InstanceType": "c6g.large",
            "EbsInfo": {"EbsOptimizedInfo": {"BaselineThroughputInMBps": 78.75}},
        }
    )
    assert live is not None
    held = catalogue.types["c6g.large"].baseline_throughput_mib_s
    assert live.baseline_throughput_mib_s == held == 75.1


def test_the_fixture_parsed_every_type_name_it_was_given() -> None:
    """The fail-safe guard is only meaningful while the parser reads what AWS returns."""
    doc = json.loads(CATALOGUE.read_text(encoding="utf-8"))
    assert doc["unparsed"] / doc["seen"] <= resolve_sizing.MAX_UNPARSED_FRACTION


# ---------------------------------------------------------------------------
# The locked-change classifier
# ---------------------------------------------------------------------------


def test_locked_change_detection_skips_a_field_missing_from_either_document() -> None:
    """A resolved.yaml written before a field was recorded carries no entry for
    it, so there is nothing to diff it against and it is skipped rather than
    reported as a change."""
    sizing = {
        "locked": {
            "controller_mode": "the quorum re-forms",
            "cloud_token": "a new deployment",
        }
    }
    previous = {"locked": {"cloud_token": "aws"}}
    resolved = {"locked": {"controller_mode": "combined", "cloud_token": "gcp"}}
    changes = resolve_sizing.find_locked_changes(sizing, previous, resolved)
    assert [c.field for c in changes] == ["cloud_token"]
    assert changes[0].old == "aws"
    assert changes[0].new == "gcp"
    assert changes[0].reason == "a new deployment"


def test_the_storage_model_is_recorded_so_the_lock_on_it_can_fire(
    tmp_path: Path,
) -> None:
    """The resolver derives clickhouse.storageModel from sizing.storage_model, so
    the field sizing.yaml locks has to appear in resolved.yaml to be compared --
    moving parts between the PVC and the object store is a data migration."""
    dial = _dial(tmp_path, provider="strimzi", estimate=1000)
    assert _run(dial, tmp_path) == 0
    doc = resolve_sizing._load(tmp_path / "sizing" / "resolved.yaml")
    assert doc["locked"]["storage_model"] == "auto"


def test_a_storage_model_change_is_refused_without_migrate(
    tmp_path: Path, capsys
) -> None:
    first = tmp_path / "first"
    first.mkdir()
    _run(_dial(first, provider="strimzi", estimate=1000), first)
    previous = first / "sizing" / "resolved.yaml"

    second = tmp_path / "second"
    second.mkdir()
    dial = _dial(
        second, provider="strimzi", estimate=1000, extra="  storage_model: local"
    )
    status = _run(dial, second, previous=previous)

    assert status == resolve_sizing.EXIT_LOCKED_CHANGE
    err = capsys.readouterr().err
    assert "LOCKED storage_model: auto -> local" in err
    assert "--migrate" in err


def test_the_compute_bucket_is_the_reports_own_total_row(tmp_path: Path) -> None:
    """One bucket, two readers: the banner reads this field and an operator
    reads the table, so the two may never disagree."""
    dial = _dial(tmp_path, provider="msk", estimate=1000)
    assert _run(dial, tmp_path) == 0
    doc = resolve_sizing._load(tmp_path / "sizing" / "resolved.yaml")
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")

    total_row = next(
        line for line in report.splitlines() if "**total compute**" in line
    )
    assert total_row.split("|")[-2].strip().strip("*") == doc["compute_bucket"]
    assert doc["compute_bucket"] in {"XS", "S", "M", "L", "XL"}
    assert "compute_usd_per_hour" not in doc


def _priced_choice(
    use_case: str, price: float, count: int, vcpu: int = 2
) -> resolve_sizing.Choice:
    return resolve_sizing.Choice(
        use_case=use_case,
        instance_type=f"{use_case}.large",
        fallbacks=[],
        vcpu=vcpu,
        memory_gib=8.0,
        generation=9,
        generation_policy="floor",
        price_policy="on-demand",
        price_usd_hour=price,
        physical_processor="Graviton",
        instance_store_gb=0,
        baseline_iops=3000,
        baseline_throughput_mib_s=125.0,
        maximum_iops=48000,
        maximum_throughput_mib_s=1500.0,
        volumes={},
        count=count,
    )


def test_a_shape_resolving_to_zero_adds_nothing_to_the_compute_bucket(
    tmp_path: Path,
) -> None:
    """A Karpenter pool holding no node stands up no vCPU, so it must not push
    the deployment a rung up the ladder."""
    core = resolve_sizing.Core(
        tier="scale",
        focus="economy",
        headroom=0.0,
        estimated=True,
        ingest_gb_per_day=0.0,
        avg_mb_s=0.0,
        peak_mb_s=0.0,
        peak_factor=1.0,
        required_mb_s=0.0,
        carried_mb_s=0.0,
    )
    dial = resolve_sizing.read_dial(_dial(tmp_path))
    choices = {
        "kafka-broker": _priced_choice("kafka-broker", 0.5, 3),
        "ci-burst": _priced_choice("ci-burst", 4.0, 0, vcpu=32),
    }
    doc = resolve_sizing.build_resolved(core, dial, None, choices)
    assert doc["compute_bucket"] == "XS"
    # The rung the empty pool would have crossed, had its one node been counted.
    assert resolve_sizing._vcpu_bucket(3 * 2 + 32) == "S"


def test_an_unchanged_previous_behaves_exactly_as_today(tmp_path: Path) -> None:
    """Re-resolving the same dial against its own committed resolved.yaml changes nothing."""
    dial = _dial(tmp_path, provider="strimzi", estimate=1000)
    first_status = _run(dial, tmp_path)
    previous = tmp_path / "sizing" / "resolved.yaml"
    assert previous.is_file()

    second_status = _run(dial, tmp_path, previous=previous)
    assert second_status == first_status == 0
    assert (tmp_path / "sizing" / "scale.report.md").is_file()
    assert (tmp_path / "sizing" / "resolved.yaml").is_file()


def test_a_locked_change_is_refused_without_migrate(tmp_path: Path, capsys) -> None:
    """kafka.provider moving from strimzi to msk is kafka_provider -- LOCKED."""
    first = tmp_path / "first"
    first.mkdir()
    _run(_dial(first, provider="strimzi", estimate=1000), first)
    previous = first / "sizing" / "resolved.yaml"
    assert previous.is_file()

    second = tmp_path / "second"
    second.mkdir()
    dial = _dial(second, provider="msk", estimate=1000)
    status = _run(dial, second, previous=previous)

    assert status == resolve_sizing.EXIT_LOCKED_CHANGE
    assert not (second / "sizing").exists()
    err = capsys.readouterr().err
    assert "LOCKED kafka_provider: strimzi -> msk-express" in err
    assert "cluster replacement plus a client cutover" in err
    assert "--migrate" in err


def test_a_locked_change_is_accepted_and_written_with_migrate(
    tmp_path: Path, capsys
) -> None:
    first = tmp_path / "first"
    first.mkdir()
    _run(_dial(first, provider="strimzi", estimate=1000), first)
    previous = first / "sizing" / "resolved.yaml"

    second = tmp_path / "second"
    second.mkdir()
    dial = _dial(second, provider="msk", estimate=1000)
    status = _run(dial, second, previous=previous, migrate=True)

    assert status == 0
    assert (second / "sizing" / "resolved.yaml").is_file()
    assert (second / "sizing" / "scale.report.md").is_file()
    assert (second / "sizing.auto.tfvars.json").is_file()
    err = capsys.readouterr().err
    assert "MIGRATING kafka_provider: strimzi -> msk-express" in err
    assert "cluster replacement plus a client cutover" in err


def test_migrate_without_previous_is_an_argparse_error(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        resolve_sizing.main(["--dial", "deployment.yaml", "--migrate"])
    assert excinfo.value.code == 2
    assert "--migrate requires --previous" in capsys.readouterr().err


def test_an_old_resolved_carrying_msk_broker_type_does_not_trip_the_renamed_lock(
    tmp_path: Path, capsys
) -> None:
    """find_locked_changes only compares a field present on BOTH sides, so a
    resolved.yaml written before the msk_broker_type -> kafka_provider rename
    (carrying the old key) must not refuse even though the provider moved."""
    previous = tmp_path / "old-resolved.yaml"
    previous.write_text(
        "locked:\n  msk_broker_type: strimzi\nsized:\n", encoding="utf-8"
    )

    second = tmp_path / "second"
    second.mkdir()
    dial = _dial(second, provider="msk", estimate=1000)
    status = _run(dial, second, previous=previous)

    assert status == 0
    assert (second / "sizing" / "resolved.yaml").is_file()
    err = capsys.readouterr().err
    assert "LOCKED" not in err


# ---------------------------------------------------------------------------
# Target overlays -- the per-target dial matrix
# ---------------------------------------------------------------------------

TARGET_OVERLAY_NAMES = (
    "onprem",
    "aws",
    "gcp",
    "azure",
    "msk",
    "confluent-cloud",
    "redpanda-cloud",
    "clickhouse-cloud",
)


@pytest.mark.parametrize("name", TARGET_OVERLAY_NAMES)
def test_every_target_overlay_parses_and_every_dial_carries_a_state_and_reason(
    name: str,
) -> None:
    path = resolve_sizing.TARGETS_DIR / f"{name}.yaml"
    assert path.is_file(), path
    tree = resolve_sizing._load(path)
    dials = {key: value for key, value in tree.items() if isinstance(value, dict)}
    assert dials, f"{name}.yaml carries no dials"
    for dial, body in dials.items():
        assert body.get("state") in resolve_sizing.TARGET_DIAL_STATES, (name, dial)
        assert body.get("reason", "").strip(), (name, dial)


def test_the_report_renders_the_aws_overlay_matrix(tmp_path: Path) -> None:
    _run(_dial(tmp_path), tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "sizing/targets/aws.yaml" in report
    assert "`node_shapes`" in report
    assert "managed" in report


def test_an_unbuilt_target_overlay_states_its_stub_status(tmp_path: Path) -> None:
    """target and cloud resolve independently -- an aws dial may still report
    against an unbuilt target's overlay when --target names one."""
    _run(_dial(tmp_path), tmp_path, target="gcp")
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "validated-stub" in report
    assert "target not built yet" in report


def test_an_unrecognised_target_states_there_is_no_matrix(tmp_path: Path) -> None:
    _run(_dial(tmp_path), tmp_path, target="a-target-nobody-built")
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert "There is none for `a-target-nobody-built`" in report


# ---------------------------------------------------------------------------
# Karpenter -- rendered from the same shape entries the resolver chose
# ---------------------------------------------------------------------------


def test_karpenter_admits_only_the_chosen_family_not_the_older_fallbacks() -> None:
    """Karpenter launches the cheapest family a pool allows, and the oldest is
    the cheapest, so a fallback on the list is the family it launches."""
    choice = _choice(
        use_case="general",
        instance_type="m9g.8xlarge",
        fallbacks=["m8g.8xlarge", "m7g.8xlarge", "m6g.8xlarge"],
    )
    pools = resolve_sizing.build_pool_classes({"general": choice}, {})
    assert pools["general"]["aws"]["families"] == ["m9g"]
    assert pools["general"]["aws"]["generationGt"] == "8"


def test_karpenter_admits_the_older_family_newest_within_chose() -> None:
    """A price step too steep has the resolver take the older generation, and the pool follows it."""
    choice = _choice(
        use_case="general",
        instance_type="m8g.large",
        fallbacks=["m9g.large", "m7g.large"],
        price_policy="newest-within",
    )
    pools = resolve_sizing.build_pool_classes({"general": choice}, {})
    assert pools["general"]["aws"]["families"] == ["m8g"]
    assert pools["general"]["aws"]["generationGt"] == "7"


def test_karpenter_admits_the_window_cheapest_of_compared() -> None:
    """cheapest-of already compares that many generations on price, which is Karpenter's own choice."""
    choice = _choice(
        use_case="ci-burst",
        instance_type="c8gd.4xlarge",
        fallbacks=["c9gd.4xlarge", "c7gd.4xlarge"],
        price_policy="cheapest-of",
    )
    cloud_entry = {
        "use_cases": {
            "ci-burst": {"price_policy": "cheapest-of", "price_generations": 2}
        }
    }
    pool = resolve_sizing.build_pool_classes({"ci-burst": choice}, cloud_entry)[
        "ci-burst"
    ]
    assert pool["aws"]["families"] == ["c8gd", "c9gd"]
    assert pool["aws"]["generationGt"] == "7"


def test_expected_fail_a_family_with_no_generation_digit_is_refused() -> None:
    choice = _choice(use_case="general", instance_type="mac.large", fallbacks=[])
    with pytest.raises(resolve_sizing.ResolveError, match="no generation digit"):
        resolve_sizing.build_pool_classes({"general": choice}, {})


def test_pool_generation_floor_with_one_family_is_its_own_generation_minus_one() -> (
    None
):
    choice = _choice(use_case="clickhouse", instance_type="r9gd.2xlarge", fallbacks=[])
    pools = resolve_sizing.build_pool_classes({"clickhouse": choice}, {})
    assert pools["clickhouse"]["aws"]["families"] == ["r9gd"]
    assert pools["clickhouse"]["aws"]["generationGt"] == "8"


def test_karpenter_places_nothing_for_msk_broker() -> None:
    """MSK runs its own brokers -- there is no EC2 instance to place."""
    choice = _choice(
        use_case="msk-broker", instance_type="express.m7g.large", fallbacks=[]
    )
    assert resolve_sizing.build_pool_classes({"msk-broker": choice}, {}) == {}


def test_karpenter_ci_burst_pool_is_spot_first() -> None:
    choice = _choice(
        use_case="ci-burst", instance_type="c9gd.4xlarge", fallbacks=["c8gd.4xlarge"]
    )
    pool = resolve_sizing.build_pool_classes({"ci-burst": choice}, {})["ci-burst"]
    assert pool["capacityTypes"] == ["spot", "on-demand"]
    assert pool["budgets"] == [{"nodes": "100%"}]


# ---------------------------------------------------------------------------
# Disruption budgets -- one per reason, and a drift hold outside the window
# ---------------------------------------------------------------------------

# Karpenter's three budget reasons, in the order every pool lists them.
BUDGET_REASONS = ("Underutilized", "Empty", "Drifted")
DAILY_0200_4H = render_dial.MaintenanceWindow(
    minute=0, hour=2, weekday=None, minutes=240
)


def _budgets(
    use_case: str, disruption: render_dial.Disruption | None = None
) -> list[dict]:
    """The budgets build_pool_classes gives one pool of `use_case`."""
    choice = _choice(use_case=use_case, instance_type="m9g.large", fallbacks=[])
    pools = resolve_sizing.build_pool_classes({use_case: choice}, {}, None, disruption)
    return pools[use_case]["budgets"]


def _per_reason(budgets: list[dict]) -> dict[str, str]:
    """reason -> nodes for the always-on budgets, the ones with no schedule."""
    return {b["reasons"][0]: b["nodes"] for b in budgets if "schedule" not in b}


@pytest.mark.parametrize("use_case", resolve_sizing.STATEFUL_USE_CASES)
def test_a_stateful_pool_never_consolidates_and_moves_one_node_at_a_time(
    use_case: str,
) -> None:
    assert _budgets(use_case) == [
        {"nodes": "0", "reasons": ["Underutilized"]},
        {"nodes": "1", "reasons": ["Empty"]},
        {"nodes": "1", "reasons": ["Drifted"]},
    ]


@pytest.mark.parametrize("use_case", ["eks-system", "general"])
def test_an_elastic_pool_drifts_slower_than_it_consolidates(use_case: str) -> None:
    assert _budgets(use_case) == [
        {"nodes": "25%", "reasons": ["Underutilized"]},
        {"nodes": "25%", "reasons": ["Empty"]},
        {"nodes": "10%", "reasons": ["Drifted"]},
    ]


@pytest.mark.parametrize("posture", render_dial.DISRUPTION_POSTURES)
@pytest.mark.parametrize("window", [None, DAILY_0200_4H])
def test_ci_burst_keeps_one_budget_for_every_reason_whatever_the_dial(
    posture: str, window: render_dial.MaintenanceWindow | None
) -> None:
    assert _budgets("ci-burst", render_dial.Disruption(posture, window)) == [
        {"nodes": "100%"}
    ]


@pytest.mark.parametrize("use_case", ["clickhouse", "keeper", "general", "eks-system"])
@pytest.mark.parametrize("posture", render_dial.DISRUPTION_POSTURES)
@pytest.mark.parametrize("window", [None, DAILY_0200_4H])
def test_every_pool_names_every_reason_in_an_always_on_budget(
    use_case: str, posture: str, window: render_dial.MaintenanceWindow | None
) -> None:
    """A reason no active budget names is unlimited, so a scheduled budget alone never covers one."""
    budgets = _budgets(use_case, render_dial.Disruption(posture, window))
    assert tuple(_per_reason(budgets)) == BUDGET_REASONS


@pytest.mark.parametrize(
    ("window", "schedule", "duration"),
    [
        (DAILY_0200_4H, "0 6 * * *", "20h"),
        (
            render_dial.MaintenanceWindow(minute=0, hour=22, weekday=None, minutes=240),
            "0 2 * * *",
            "20h",
        ),
        (
            render_dial.MaintenanceWindow(minute=30, hour=22, weekday=6, minutes=210),
            "0 2 * * 0",
            "164h30m",
        ),
        (
            render_dial.MaintenanceWindow(minute=0, hour=0, weekday=0, minutes=60),
            "0 1 * * 0",
            "167h",
        ),
        (
            render_dial.MaintenanceWindow(minute=45, hour=23, weekday=None, minutes=1),
            "46 23 * * *",
            "23h59m",
        ),
    ],
)
def test_a_window_adds_a_drift_hold_from_its_close_to_its_next_open(
    window: render_dial.MaintenanceWindow, schedule: str, duration: str
) -> None:
    hold = {
        "nodes": "0",
        "reasons": ["Drifted"],
        "schedule": schedule,
        "duration": duration,
    }
    for use_case in ("clickhouse", "general"):
        budgets = _budgets(use_case, render_dial.Disruption("balanced", window))
        assert budgets[-1] == hold, use_case
        assert budgets[:-1] == _budgets(use_case), use_case


def _karpenter_active(schedule: str, duration: str, minute: int) -> bool:
    """Budget.IsActive in karpenter v1 (pkg/apis/v1/nodepool.go), for the cron forms the dial admits.

    Active when a schedule hit lands in (minute - duration, minute]. Minute 0 is a
    Sunday 00:00 UTC, and hits are laid out three weeks either side of the sweep.
    """
    at_minute, at_hour, _dom, _month, weekday = schedule.split()
    start = int(at_hour) * 60 + int(at_minute)
    days = range(-21, 35) if weekday == "*" else range(int(weekday) - 21, 35, 7)
    lookback = _seconds(duration) // 60
    return any(minute - lookback < day * 1440 + start <= minute for day in days)


@pytest.mark.parametrize(
    "window",
    [
        DAILY_0200_4H,
        render_dial.MaintenanceWindow(minute=0, hour=22, weekday=None, minutes=240),
        render_dial.MaintenanceWindow(minute=30, hour=22, weekday=6, minutes=210),
        render_dial.MaintenanceWindow(minute=0, hour=0, weekday=0, minutes=1),
        render_dial.MaintenanceWindow(minute=59, hour=23, weekday=0, minutes=10079),
    ],
)
def test_the_drift_hold_is_active_exactly_when_the_window_is_closed(
    window: render_dial.MaintenanceWindow,
) -> None:
    """Swept minute by minute over two weeks against Karpenter's own activity rule."""
    hold = _budgets("clickhouse", render_dial.Disruption("balanced", window))[-1]
    opens = f"{window.minute} {window.hour} * * {'*' if window.weekday is None else window.weekday}"
    length = f"{window.minutes}m"
    wrong = [
        minute
        for minute in range(2 * 7 * 1440)
        if _karpenter_active(hold["schedule"], hold["duration"], minute)
        == _karpenter_active(opens, length, minute)
    ]
    assert not wrong, (
        f"{len(wrong)} minutes where the hold and the window agree, first at {wrong[0]}"
    )


def test_conservative_halves_elastic_consolidation_and_nothing_else_there() -> None:
    conservative = _per_reason(
        _budgets("general", render_dial.Disruption("conservative", None))
    )
    assert conservative == {"Underutilized": "12%", "Empty": "25%", "Drifted": "10%"}


def test_conservative_with_no_window_holds_stateful_drift_altogether() -> None:
    """With no window there is no inside, so a stateful node only moves when an operator moves it."""
    held = _per_reason(
        _budgets("kafka-broker", render_dial.Disruption("conservative", None))
    )
    assert held == {"Underutilized": "0", "Empty": "1", "Drifted": "0"}


def test_conservative_with_a_window_lets_stateful_drift_inside_it() -> None:
    budgets = _budgets(
        "kafka-broker", render_dial.Disruption("conservative", DAILY_0200_4H)
    )
    assert budgets == _budgets(
        "kafka-broker", render_dial.Disruption("balanced", DAILY_0200_4H)
    )
    assert _per_reason(budgets)["Drifted"] == "1"


def _with_disruption(dial: Path, block: str) -> Path:
    """Append a k8s.disruption block -- k8s is the last section `_dial` writes."""
    dial.write_text(
        dial.read_text(encoding="utf-8") + "  disruption:\n" + block, encoding="utf-8"
    )
    return dial


def test_the_dial_window_and_posture_reach_the_pools_bootstrap_carries(
    tmp_path: Path,
) -> None:
    block = '    posture: conservative\n    maintenance_window:\n      schedule: "0 2 * * 6"\n      duration: "4h"\n'
    assert _run(_with_disruption(_dial(tmp_path), block), tmp_path) == 0
    pools = _pools(tmp_path)
    hold = {
        "nodes": "0",
        "reasons": ["Drifted"],
        "schedule": "0 6 * * 6",
        "duration": "164h",
    }
    assert pools["clickhouse"]["budgets"][-1] == hold
    assert _per_reason(pools["general"]["budgets"])["Underutilized"] == "12%"
    assert pools["ci-burst"]["budgets"] == [{"nodes": "100%"}]


def test_expected_fail_a_disruption_block_the_dial_refuses_fails_the_resolve(
    tmp_path: Path, capsys
) -> None:
    assert _run(_with_disruption(_dial(tmp_path), "    posture: fast\n"), tmp_path) == 1
    assert "k8s.disruption.posture must be one of" in capsys.readouterr().err


def test_karpenter_a_pinned_policy_emits_generation_in_not_generation_gt() -> None:
    choice = _choice(
        use_case="general",
        instance_type="m7g.large",
        fallbacks=[],
        generation=7,
        generation_policy="pinned",
    )
    cloud_entry = {
        "use_cases": {
            "general": {
                "generation_policy": "pinned",
                "generation_pin": "7",
                "arch": "arm64",
            }
        }
    }
    pool = resolve_sizing.build_pool_classes({"general": choice}, cloud_entry)[
        "general"
    ]
    assert pool["aws"]["generationIn"] == ["7"]
    assert "generationGt" not in pool["aws"]


def test_karpenter_a_pinned_pool_follows_an_instance_type_override_off_the_pin() -> (
    None
):
    """The chart refuses a family outside generationIn, so the pin alone would leave the pool unrenderable."""
    choice = _choice(
        use_case="kafka-broker",
        instance_type="m9g.8xlarge",
        fallbacks=[],
        generation=9,
        generation_policy="pinned",
    )
    cloud_entry = {
        "use_cases": {
            "kafka-broker": {
                "generation_policy": "pinned",
                "generation_pin": "8",
                "arch": "arm64",
            }
        }
    }
    pool = resolve_sizing.build_pool_classes({"kafka-broker": choice}, cloud_entry)[
        "kafka-broker"
    ]
    assert pool["aws"]["families"] == ["m9g"]
    assert pool["aws"]["generationIn"] == ["9"]


def test_the_tofu_descriptions_name_the_graviton4_pin_only_while_the_shapes_carry_it() -> (
    None
):
    """The resolved_shapes descriptions state the pin's reason, so lifting it must lift them too."""
    reason = "aws-network-policy-agent #686"
    pinned = reason in resolve_sizing.SHAPES_FILE.read_text(encoding="utf-8")
    for path in (
        REPO_ROOT / "terraform" / "environments" / "aws" / "variables.tf",
        REPO_ROOT
        / "terraform"
        / "modules"
        / "kubernetes-cluster"
        / "aws"
        / "variables.tf",
    ):
        assert (reason in path.read_text(encoding="utf-8")) == pinned, path


def test_karpenter_root_volume_carries_raid0_only_where_the_shape_asks_for_it() -> None:
    choice = _choice(
        use_case="clickhouse",
        instance_type="r9gd.2xlarge",
        fallbacks=[],
        volumes={
            "root": {
                "type": "gp3",
                "size_gib": 40,
                "iops": 3000,
                "throughput_mib_s": 250,
            }
        },
    )
    cloud_entry = {
        "use_cases": {
            "clickhouse": {"volumes": {"cache": {"instance_store": "required"}}},
        }
    }
    pool = resolve_sizing.build_pool_classes({"clickhouse": choice}, cloud_entry)[
        "clickhouse"
    ]
    assert pool["aws"]["nodeClass"]["instanceStorePolicy"] == "RAID0"
    assert pool["aws"]["nodeClass"]["rootVolume"]["sizeGi"] == 40


def test_karpenter_a_pool_demand_above_the_sized_fleet_raises_both_limits() -> None:
    """Karpenter stops buying at whichever limit binds first, so a cpu ceiling
    raised without its memory ceiling is still capped at the old node count."""
    choice = _choice(
        use_case="general", instance_type="m9g.xlarge", vcpu=4, memory_gib=16.0, count=1
    )
    sized_only = resolve_sizing.build_pool_classes({"general": choice}, {})["general"]
    assert sized_only["limits"] == {"cpu": "8", "memory": "32Gi"}
    # 11.2 vCPU is three 4-vCPU nodes, and the pool may hold twice that.
    demanded = resolve_sizing.build_pool_classes(
        {"general": choice}, {}, {"general": 11.2}
    )
    assert demanded["general"]["limits"] == {"cpu": "24", "memory": "96Gi"}
    # A demand the sized fleet already covers changes nothing.
    small = resolve_sizing.build_pool_classes({"general": choice}, {}, {"general": 2.0})
    assert small["general"]["limits"] == sized_only["limits"]


# ---------------------------------------------------------------------------
# ci-burst -- joins every populated resolve, Karpenter-only
# ---------------------------------------------------------------------------

# A dedicated case alongside the cloud x focus x band matrix above: provider is
# orthogonal to that cross-product, and multiplying it just to cover
# ci-burst-plus-msk together would be disproportionate to what this one case
# needs to prove.
MSK_CI_BURST_CASE = "aws-scale-economy-10000-msk"


@pytest.fixture(scope="module")
def msk_case(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp(MSK_CI_BURST_CASE)
    dial = _dial(out, cloud="aws", focus="economy", estimate=10000, provider="msk")
    status = _run(dial, out, cloud="aws")
    assert status == 0
    return out


def test_ci_burst_is_not_a_dial(tmp_path: Path) -> None:
    """Every populated resolve gets one -- there is no sizing field that opts out."""
    _run(_dial(tmp_path), tmp_path)
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert "ci-burst" in doc["resolved_shapes"]
    # A fixed EKS managed node group cannot express "spot, 100% disruption
    # budget" -- ci-burst is Karpenter-only.
    assert "ci-burst" not in doc["node_pools"]


def test_msk_plus_ci_burst_carries_exactly_five_pool_classes(msk_case: Path) -> None:
    values = (msk_case / "sizing" / "scale.values.yaml").read_text(encoding="utf-8")
    class_names = set(re.findall(r"^    (\S+):$", _classes(values), re.M))
    assert class_names == {"eks-system", "general", "clickhouse", "keeper", "ci-burst"}


def test_msk_broker_keeps_its_ec2_shape_out_of_the_pools(msk_case: Path) -> None:
    doc = json.loads(
        (msk_case / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )
    assert doc["msk-broker"]["instance_types"][0].startswith("express.")
    values = (msk_case / "sizing" / "scale.values.yaml").read_text(encoding="utf-8")
    assert "msk-broker" not in values.split("\npools:", 1)[1]


# ---------------------------------------------------------------------------
# The sixth artefact -- the machine-readable on-prem node demand
# ---------------------------------------------------------------------------


def test_onprem_writes_the_nodes_json_artefact(tmp_path: Path) -> None:
    _run(_dial(tmp_path, cloud="onprem"), tmp_path, cloud="onprem")
    doc = json.loads(
        (tmp_path / "sizing" / "scale.nodes.json").read_text(encoding="utf-8")
    )
    assert set(doc) == {"kafka-broker", "clickhouse", "keeper", "general"}
    assert doc.pop("general")["cpu"] > 0
    for use_case, body in doc.items():
        assert set(body) == {"count", "cpu", "memory_gib", "disk_gb"}, use_case
        assert body["count"] >= 3, use_case


def test_a_populated_cloud_never_writes_a_nodes_json(tmp_path: Path) -> None:
    """The demand-only artefact is on-prem's alone -- a cloud creates its own nodes."""
    _run(_dial(tmp_path), tmp_path)
    assert not (tmp_path / "sizing" / "scale.nodes.json").exists()


# ---------------------------------------------------------------------------
# Fragment-to-chart render: nothing else runs `helm template` against the
# resolver's own output.
# ---------------------------------------------------------------------------

HELM_BIN = shutil.which("helm")
CHARTS_DIR = REPO_ROOT / "helm" / "charts"

# The minimal values a REAL AWS deploy's OTHER overlays supply -- the S3
# endpoint (a bucket only terraform knows), the Karpenter cluster facts (the
# kubernetes-cluster module's own output) -- so the render is judged on the
# UNION argocd actually applies, never the resolver's fragment alone. Never
# the resolver's job to fill in: it derives sizing, not bucket URLs or IAM
# ARNs.
CHART_RENDER_BASES: dict[str, dict[str, object]] = {
    "kafka": {
        "appNamespace": "dfe",
        "kafka": {"mode": "cluster", "provider": "strimzi"},
    },
    "clickhouse-cluster": {
        "appNamespace": "dfe",
        "clickhouse": {
            "mode": "cluster",
            "replicas": 3,
            "shardsCount": 1,
            "objectStore": {
                "endpoint": "https://s3.us-west-2.amazonaws.com/dfe-clickhouse-test/"
            },
        },
    },
    "node-pools": {
        "pools": {
            "aws": {
                "cluster": {
                    "discoveryTag": "dfe-test",
                    "instanceProfile": "dfe-test-karpenter",
                    "kmsKeyId": "arn:aws:kms:us-west-2:000000000000:key/00000000-0000-0000-0000-000000000000",
                }
            }
        }
    },
}
CHART_RENDER_CHARTS = tuple(CHART_RENDER_BASES)


@pytest.fixture(scope="module")
def aws_golden_outputs(tmp_path_factory) -> dict[str, Path]:
    """The output directory for every AWS golden-matrix case (cloud x focus x
    band, strimzi), so the chart render tests below have the same
    `scale.values.yaml` fragment the golden snapshot already covers."""
    outputs: dict[str, Path] = {}
    for focus in FOCUSES:
        for band in BANDS:
            name = _case_name("aws", focus, band)
            out = tmp_path_factory.mktemp("render-" + name.replace("-", "_"))
            _run(_dial(out, cloud="aws", focus=focus, estimate=band), out, cloud="aws")
            outputs[name] = out
    return outputs


def _helm_template(
    chart: str,
    base: dict[str, object],
    fragment: Path,
    overlay: dict[str, object] | None = None,
) -> subprocess.CompletedProcess:
    """`helm template` of `chart` over `base`, then the resolver's `fragment`, then `overlay`."""
    base_path = fragment.with_name(f"_render_base_{chart}.json")
    # JSON is valid YAML, so this needs no writer beyond the stdlib's own.
    base_path.write_text(json.dumps(base), encoding="utf-8")
    cmd = ["helm", "template", "t", str(CHARTS_DIR / chart), "-f", str(base_path)]
    cmd += ["-f", str(fragment)]
    if overlay is not None:
        overlay_path = fragment.with_name(f"_render_overlay_{chart}.json")
        overlay_path.write_text(json.dumps(overlay), encoding="utf-8")
        cmd += ["-f", str(overlay_path)]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


@pytest.mark.parametrize("chart", CHART_RENDER_CHARTS)
@pytest.mark.parametrize(
    "case", [_case_name(*case) for case in _cases() if case[0] == "aws"]
)
def test_the_resolved_fragment_renders_against_its_chart(
    aws_golden_outputs: dict[str, Path], chart: str, case: str
) -> None:
    """The values fragment resolve_sizing.py writes must not break the chart
    it targets. `helm lint` never catches this class of bug -- it has no
    notion of what the resolver derives -- so this is the one place the two
    halves actually meet. P1-1: the resolver used to emit
    clickhouse.objectStore.cache.volume: instance-store with no
    clickhouse.storageModel beside it, which _storage.tpl's own guard
    refuses outright.
    """
    if HELM_BIN is None:
        pytest.skip("helm is not on PATH")
    fragment = aws_golden_outputs[case] / "sizing" / "scale.values.yaml"
    result = _helm_template(chart, CHART_RENDER_BASES[chart], fragment)
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# The shared pools -- room for the default app set, and no node churn while a
# deploy is still converging
# ---------------------------------------------------------------------------

PROFILE_SCALE = REPO_ROOT / "argocd" / "values" / "profile-scale.yaml"
READINESS_GATE = REPO_ROOT / "bootstrap" / "smoke-test-readiness.sh"
# The pools nothing taints, so every DFE service can land on them.
SHARED_ELASTIC_POOLS = ("eks-system", "general")


def _profile() -> dict:
    return yaml.safe_load(PROFILE_SCALE.read_text(encoding="utf-8"))


def _cpu(quantity: object) -> float:
    """A Kubernetes CPU quantity (`500m`, `2`) in vCPU."""
    text = str(quantity)
    return int(text[:-1]) / 1000 if text.endswith("m") else float(text)


def _scale_app_set_vcpu() -> float:
    """What the scale tier's default app set requests at its replica floor, off the profile."""
    profile = _profile()
    replicas = max(profile["replicaCount"], profile["keda"]["minReplicaCount"])
    request = _cpu(profile["resources"]["requests"]["cpu"])
    return len(profile["deployRepo"]["seedApps"]) * replicas * request


def _seconds(duration: str) -> int:
    """A Karpenter duration (`60s`, `5m`, `1h30m`) in seconds."""
    units = {"s": 1, "m": 60, "h": 3600}
    return sum(int(n) * units[u] for n, u in re.findall(r"(\d+)([smh])", duration))


def _readiness_timeout_s() -> int:
    """The deploy readiness gate's own default bound, read off the gate."""
    text = READINESS_GATE.read_text(encoding="utf-8")
    match = re.search(r'TIMEOUT="\$\{READINESS_TIMEOUT:-(\d+)\}"', text)
    assert match, (
        "bootstrap/smoke-test-readiness.sh no longer states its READINESS_TIMEOUT default"
    )
    return int(match[1])


def _pools(out: Path) -> dict:
    """The pool classes bootstrap carries onto the cluster secret, by name."""
    return json.loads(
        (out / "sizing" / "scale.pools.json").read_text(encoding="utf-8")
    )["classes"]


def test_the_app_set_figures_match_the_scale_profile() -> None:
    """The resolver carries the profile's numbers, so a profile edit has to move them too."""
    profile = _profile()
    defaults = resolve_sizing.CHART_DEFAULTS
    assert defaults["app_deployments"][0] == len(profile["deployRepo"]["seedApps"])
    # Engine and hyperdx run replicaCount, the KEDA-scaled apps their floor.
    assert defaults["app_replicas"][0] == profile["replicaCount"]
    assert defaults["app_replicas"][0] == profile["keda"]["minReplicaCount"]
    assert defaults["app_vcpu_request"][0] == _cpu(
        profile["resources"]["requests"]["cpu"]
    )


def test_the_general_pool_holds_the_default_app_set_twice_over(tmp_path: Path) -> None:
    """At no estimate the pool stopped at 8 vCPU, which the eight default apps
    at two 500m replicas fill on their own, so the rest overflowed onto pools
    built for other work and were churned off them."""
    _run(_dial(tmp_path, estimate=None), tmp_path)
    limits = _pools(tmp_path)["general"]["limits"]
    floor = _scale_app_set_vcpu()
    assert int(limits["cpu"]) >= 2 * floor, (limits, floor)


def test_the_general_memory_limit_follows_its_cpu_limit(
    tmp_path: Path, catalogue
) -> None:
    _run(_dial(tmp_path, estimate=None), tmp_path)
    limits = _pools(tmp_path)["general"]["limits"]
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    shape = catalogue.types[doc["resolved_shapes"]["general"]["instance_types"][0]]
    nodes = int(limits["cpu"]) / shape.vcpu
    assert limits["memory"] == f"{round(shape.memory_gib * nodes)}Gi", (
        limits,
        shape.name,
    )


@pytest.mark.parametrize("focus", ["balanced", "performance"])
def test_the_focus_dial_moves_the_general_limit(tmp_path: Path, focus: str) -> None:
    """More headroom asked of the deployment is more headroom on the pool its services run on."""
    economy, other = tmp_path / "economy", tmp_path / focus
    economy.mkdir()
    other.mkdir()
    _run(_dial(economy, focus="economy", estimate=None), economy)
    _run(_dial(other, focus=focus, estimate=None), other)
    assert int(_pools(other)["general"]["limits"]["cpu"]) > int(
        _pools(economy)["general"]["limits"]["cpu"]
    )


def test_shared_pools_hold_still_through_a_deploys_readiness_window(
    tmp_path: Path,
) -> None:
    """consolidateAfter restarts on every pod bind or removal, so a node the
    deploy filled is replaceable that long after its last pod landed. Inside
    the readiness bound, that replacement evicts pods the gate is waiting on."""
    _run(_dial(tmp_path), tmp_path)
    pools = _pools(tmp_path)
    bound = _readiness_timeout_s()
    for name in SHARED_ELASTIC_POOLS:
        after = pools[name]["consolidation"]["after"]
        assert _seconds(after) > bound, (name, after, bound)


def test_the_general_nodepool_renders_its_sized_limit_and_consolidation_delay(
    aws_golden_outputs: dict[str, Path],
) -> None:
    """The two halves meet here: what the resolver sized is what the NodePool carries."""
    if HELM_BIN is None:
        pytest.skip("helm is not on PATH")
    out = aws_golden_outputs[_case_name("aws", "economy", None)]
    fragment = out / "sizing" / "scale.values.yaml"
    result = _helm_template("node-pools", CHART_RENDER_BASES["node-pools"], fragment)
    assert result.returncode == 0, result.stderr
    docs = [d for d in yaml.safe_load_all(result.stdout) if d]
    nodepool = next(
        d
        for d in docs
        if d["kind"] == "NodePool" and d["metadata"]["name"] == "general"
    )
    assert nodepool["spec"]["limits"] == _pools(out)["general"]["limits"]
    assert int(nodepool["spec"]["limits"]["cpu"]) >= 2 * _scale_app_set_vcpu()
    after = nodepool["spec"]["disruption"]["consolidateAfter"]
    assert _seconds(after) > _readiness_timeout_s(), after


def test_every_nodepool_renders_the_budgets_the_resolver_wrote(tmp_path: Path) -> None:
    """The window's drift hold has to survive the values overlay and the chart to reach Karpenter."""
    if HELM_BIN is None:
        pytest.skip("helm is not on PATH")
    block = '    maintenance_window:\n      schedule: "30 22 * * 6"\n      duration: "3h30m"\n'
    assert _run(_with_disruption(_dial(tmp_path), block), tmp_path) == 0
    fragment = tmp_path / "sizing" / "scale.values.yaml"
    result = _helm_template("node-pools", CHART_RENDER_BASES["node-pools"], fragment)
    assert result.returncode == 0, result.stderr
    rendered = {
        d["metadata"]["name"]: d["spec"]["disruption"]["budgets"]
        for d in yaml.safe_load_all(result.stdout)
        if d and d["kind"] == "NodePool"
    }
    pools = _pools(tmp_path)
    assert rendered == {name: pool["budgets"] for name, pool in pools.items()}
    assert rendered["keeper"][-1] == {
        "nodes": "0",
        "reasons": ["Drifted"],
        "schedule": "0 2 * * 0",
        "duration": "164h30m",
    }


# ---------------------------------------------------------------------------
# P1-3 -- the two tfvars producers must not collide on the same variable
# ---------------------------------------------------------------------------

# The same shape scripts/tests/test_render_dial_tofu.py's own fixture dial
# uses, trimmed to what _tofu_vars needs -- render_dial.py is a sibling's
# file and is called here AS IT IS, never edited, so this test proves (or
# disproves) the composition rather than asserting a behaviour of its own.
RENDER_DIAL_TOFU_FIXTURE = """
platform: k8s
metadata:
  name: dfe-example
profile: scale
registry: ghcr.io/hyperi-io
target:
  provision:
    cloud: aws
    account: "000000000000"
    region: us-west-2
    cidr: 10.90.0.0/16
kubernetes_version: "1.36"
network:
  nat: single
endpoint:
  public: "false"
  allowed_cidrs: ""
dns:
  private_zone: dfe-example.internal
  public_zone: ""
node_pools:
  system:
    shape_ref: eks-system
    min_size: 2
    max_size: 3
    desired_size: 2
    capacity_type: ON_DEMAND
    disk_gb: 40
telemetry:
  aws:
    sink: otel
    retention_days: 2
kafka:
  provider: strimzi
state:
  bucket: example-tfstate
  key: dfe/test/aws.tfstate
  region: us-west-2
tags:
  service-name: dfe
  service-namespace: example
  environment: test
  owner: owner@example.com
  cost-center: experiments
  lifecycle: ephemeral
secrets:
  backend: aws-sm
  ref: dfe
k8s:
  env: test
  storage_class: gp3
  repo_url: https://github.com/example/dfe-infra.git
  target_revision: main
endpoints:
  clickhouse_host: ""
  kafka_bootstrap: ""
"""


def _render_dial_tofu_vars() -> dict[str, object]:
    """The variables render_dial.py --tofu produces today, called directly --
    it reads shapes/resolved/aws-us-west-2.json, the same committed file this
    script's own resolve merges into."""
    tree = parse_dial(RENDER_DIAL_TOFU_FIXTURE, source="test-tofu-fixture")
    _, variables = render_dial._tofu_vars(tree)
    return variables


def _required_tf_variables(path: Path) -> set[str]:
    """Every `variable` this root declares with no `default` -- OpenTofu
    prompts (or fails outright, unattended) on a plan that leaves one of
    these unset, so the two tfvars producers together have to cover all of
    them. Brace-matched per variable block, not a flat regex over the whole
    file, because `type = object({...})` nests its own braces and an
    `optional(type, value)` default inside one is not a `default =` line."""
    text = path.read_text(encoding="utf-8")
    required: set[str] = set()
    for match in re.finditer(r'variable\s+"([^"]+)"\s*\{', text):
        name = match.group(1)
        depth = 1
        i = match.end()
        while depth > 0 and i < len(text):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
            i += 1
        body = text[match.end() : i]
        if not re.search(r"^\s*default\s*=", body, re.MULTILINE):
            required.add(name)
    return required


def test_the_two_tfvars_producers_compose_with_no_variable_defined_twice(
    tmp_path: Path,
) -> None:
    """OpenTofu auto-loads every *.auto.tfvars.json in the root directory in
    ALPHABETICAL ORDER, and a later file replaces a top-level key WHOLESALE
    rather than merging it, so node_pools declared in two files loses the
    groups of whichever sorts first. resolve_sizing.py writes
    sizing.auto.tfvars.json at the root of --out, beside dial.auto.tfvars.json
    ('d' before 's'), and merges the dial's own node_pools.system into what it
    derives -- so it is the SINGLE writer of that variable and there is
    nothing left for the two files to collide on there.

    `_dial()` writes no `node_pools:` block, so this appends the one
    RENDER_DIAL_TOFU_FIXTURE has after everything `_dial()` writes, never
    through its own `extra` splice: that lands mid-`sizing:`,
    and a `node_pools:` block deep enough to carry disk_gb re-dents back to
    2 spaces, which is exactly where `_dial()` places its own next line
    (`spend_warn_usd_month`), so it would read as a sixth node_pools.system
    FIELD rather than a sizing one.
    """
    dial_path = _dial(tmp_path, cloud="aws", estimate=10000)
    with dial_path.open("a", encoding="utf-8") as f:
        f.write(
            "node_pools:\n"
            "  system:\n"
            "    shape_ref: eks-system\n"
            "    min_size: 2\n"
            "    max_size: 3\n"
            "    desired_size: 2\n"
            "    capacity_type: ON_DEMAND\n"
            "    disk_gb: 40\n"
        )
    dial_vars = _render_dial_tofu_vars()
    _run(dial_path, tmp_path, cloud="aws")
    sizing_vars = json.loads(
        (tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8")
    )

    overlap = set(dial_vars) & set(sizing_vars)
    assert not overlap, (
        f"dial.auto.tfvars.json and sizing.auto.tfvars.json both declare {sorted(overlap)} -- "
        "tofu's later-file-wins load order silently drops whichever one lost"
    )
    assert "system" in sizing_vars["node_pools"], sizing_vars["node_pools"]
    assert sizing_vars["node_pools"]["system"]["shape_ref"] == "eks-system"

    # The two producers TOGETHER have to cover every variable the root
    # declares with no default -- a gap here is an unattended plan prompting
    # for a value neither file ever supplies.
    required = _required_tf_variables(
        REPO_ROOT / "terraform" / "environments" / "aws" / "variables.tf"
    )
    covered = set(dial_vars) | set(sizing_vars)
    missing = required - covered
    assert not missing, (
        f"variables.tf declares {sorted(missing)} with no default, and neither "
        "dial.auto.tfvars.json nor sizing.auto.tfvars.json writes it"
    )


# ---------------------------------------------------------------------------
# P1-4 -- the no-estimate floor must not size up on a fixed volume profile
# ---------------------------------------------------------------------------


def test_the_no_estimate_floor_does_not_size_up_on_a_fixed_volume_profile(
    tmp_path: Path,
) -> None:
    """Q27/Q29: 3 brokers, 3 ClickHouse replicas plus Keeper, economy, the
    smallest shape that does not OOM.

    Root's demand is sizing.yaml's floors.root_volume_demand_mib_s / _iops,
    10 MiB/s / 300 IOPS, what a quiet root disk asks of the instance. gp3's
    free minimum of 125 MiB/s is above m9g.large's and r9gd.large's baseline
    (95 MiB/s), so counting it as demand would force every use case to
    xlarge. Each one lands on its own floor instead:

    - eks-system lands on `m9g.large` (2 vCPU / 8 GiB). kafka-broker takes
      `m9g.xlarge` (4 vCPU / 16 GiB): sizing.yaml's kafka_broker_ram_gib floor
      of 8 GiB is more than an `m9g.large` leaves a pod once the kernel, the
      kubelet and the DaemonSets have their share.
    - kraft-controller takes `m9g.large` for the same reason: its 4 GiB
      ram_gib_floor is more than an `m9g.medium` leaves a pod.
    - clickhouse lands on `r9gd.large` (2 vCPU / 16 GiB) for the same reason
      as kafka-broker.
    - keeper lands on `m9g.large` too: its IOPS demand tracks the
      resolved ingest instead of a flat target independent of it -- parts a
      second (ingest over the loader's flush size) times the measured
      appends a part (sizing.yaml's keeper.raft_appends_per_part), floored
      at floors.keeper_idle_iops for what an idle quorum still asks for. At
      no estimate that is 100 IOPS plus root's 300 -- 400 against large's
      3,600 baseline.
    - general and ci-burst each declare a `size:` floor (`xlarge`,
      `4xlarge`).

    Verified against the fixture catalogue: total compute S, the shape table
    reading eks-system XS, general S, kafka-broker M, kraft-controller S,
    keeper S, clickhouse M and ci-burst M. The dial asks
    for a separate controller pool because the controller line is one of the
    seven above, and a combined quorum sizes no controller shape at all.
    """
    _run(
        _dial(tmp_path, estimate=None, controller_pool="separate"),
        tmp_path,
        cloud="aws",
    )
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    rows = re.findall(r"\| \*\*total compute\*\* \| .*?\*\*([A-Z]{1,2})\*\* \|", report)
    assert rows, report
    # The verified honest floor, not a hint: every line's bucket, so a
    # regression that moves any one of them shows up as a failing assertion
    # rather than a silent pass inside a total.
    assert rows[0] == "S", report
    assert dict(
        re.findall(r"^\| ([a-z-]+) \| `[\w.]+` \|.*\| ([A-Z]{1,2}) \|$", report, re.M)
    ) == {
        "eks-system": "XS",
        "general": "S",
        "kafka-broker": "M",
        "kraft-controller": "S",
        "clickhouse": "M",
        "keeper": "S",
        "ci-burst": "M",
    }, report

    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    shapes = {
        name: body["instance_types"][0] for name, body in doc["resolved_shapes"].items()
    }
    assert shapes["kafka-broker"] == "m9g.xlarge", shapes
    assert shapes["kraft-controller"] == "m9g.large", shapes
    assert shapes["clickhouse"] == "r9gd.large", shapes
    # Keeper's IOPS demand now scales with ingest: at the floor that is the
    # idle floor (100) plus root's 300, comfortably under m9g.large's 3,600
    # baseline, so nothing forces a step past compute-shapes.yaml's own
    # keeper floor size (large -- 2 vCPU / 8 GiB, above the 1 vCPU / 3 GiB
    # sizing.yaml itself would ask for).
    assert shapes["keeper"] == "m9g.large", shapes


# ---------------------------------------------------------------------------
# P2-4 -- the instance-store cache size is decimal GB at the read, GiB
# everywhere else, and the two must not be mixed
# ---------------------------------------------------------------------------


def test_the_instance_store_cache_converts_gb_to_gib(catalogue) -> None:
    """InstanceStorageInfo.TotalSizeInGB is AWS's own decimal GB. A 950 GB
    device is an 884 GiB device, and the resolver's own `size_gib` field name
    promises GiB -- copying the GB number in unconverted told ClickHouse's
    filesystem cache it had 7.5% more room than the device holds."""
    entry = {
        "volumes": {
            "cache": {
                "type": "nvme-instance-store",
                "size_gib": "",
                "size_formula": "instance-provided",
                "iops": "",
                "throughput_mib_s": "",
            }
        }
    }
    chosen = resolve_sizing.InstanceType(
        name="r9gd.2xlarge",
        family="r",
        generation=9,
        modifiers="d",
        size="2xlarge",
        vcpu=8,
        memory_gib=64.0,
        baseline_iops=12000,
        baseline_throughput_mib_s=375.0,
        maximum_iops=48000,
        maximum_throughput_mib_s=1500.0,
        instance_store_gb=950,
        price_usd_hour=0.64072,
        physical_processor="AWS Graviton5 Processor",
    )
    demand = resolve_sizing.Node("clickhouse", 3, 8, 64, 0, 0, 0, "test")
    volumes = resolve_sizing._resolve_volumes(
        entry, demand, chosen, ROOT_VOLUME_DEMAND_MIB_S, ROOT_VOLUME_DEMAND_IOPS
    )
    assert volumes["cache"]["size_gib"] == 884


# ---------------------------------------------------------------------------
# P2-6 -- a node-field override on a use case size_core derives no node for
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "use_case", ["eks-system", "general", "ci-burst", "msk-broker", "toolbox"]
)
def test_a_node_override_on_a_nodeless_use_case_is_refused_by_name(
    tmp_path: Path, use_case: str, capsys
) -> None:
    """size_core derives a Node for only kafka-broker, kraft-controller,
    clickhouse and keeper -- a cpu/memory/disk_gb/replicas override for one of
    the other five use cases had nothing to replace and was silently dropped,
    absent from the report's own 'Overridden by the deployer' table."""
    extra = f"  overrides:\n    {use_case}:\n      cpu: 8"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 1
    err = capsys.readouterr().err
    assert use_case in err
    assert "no derived node to override" in err


def test_a_shape_override_still_applies_to_a_nodeless_use_case(tmp_path: Path) -> None:
    """instance_type, iops and throughput_mibs act on the CHOICE, not a Node,
    so they still apply to eks-system, general, ci-burst, msk-broker and
    toolbox -- only the node-field overrides above are refused."""
    extra = "  overrides:\n    eks-system:\n      instance_type: m9g.2xlarge"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 0
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert doc["resolved_shapes"]["eks-system"]["instance_types"][0] == "m9g.2xlarge"


# ---------------------------------------------------------------------------
# P2-7 -- network.az_count must reach the resolver
# ---------------------------------------------------------------------------


def test_az_count_reaches_the_catalogues_own_zone_slice(tmp_path: Path) -> None:
    """The catalogue fixture carries 3 zones; asking for 2 must slice down to
    2, not silently keep 3 -- proving the dial's az_count is read at all."""
    extra = "network:\n  az_count: 2"
    _run(_dial(tmp_path, extra=extra), tmp_path, cloud="aws")
    doc = json.loads(
        (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )
    assert doc["_provenance"]["availability_zones"] == ["us-west-2a", "us-west-2b"]


def test_az_count_above_the_fixtures_own_zone_count_is_refused_by_name(
    tmp_path: Path, capsys
) -> None:
    """The committed fixture carries 3 zones; a dial asking for 4 cannot be
    validated against a zone the fixture never captured."""
    extra = "network:\n  az_count: 4"
    assert _run(_dial(tmp_path, extra=extra), tmp_path, cloud="aws") == 1
    err = capsys.readouterr().err
    assert "fewer than the 4" in err


def test_az_count_out_of_the_tofu_roots_own_range_is_refused(
    tmp_path: Path, capsys
) -> None:
    extra = "network:\n  az_count: 7"
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 1
    assert "network.az_count must be between 2 and 6" in capsys.readouterr().err


def test_the_broker_count_multiple_follows_az_count(tmp_path: Path) -> None:
    """A deployment spread over more zones than the floor's 3 brokers gets a
    broker count that actually spreads one-per-zone, not the floor's own
    multiple regardless of how many zones the VPC spans."""
    extra = "network:\n  az_count: 5"
    _run(_dial(tmp_path, cloud="onprem", extra=extra), tmp_path, cloud="onprem")
    doc = json.loads(
        (tmp_path / "sizing" / "scale.nodes.json").read_text(encoding="utf-8")
    )
    assert doc["kafka-broker"]["count"] == 5


# ---------------------------------------------------------------------------
# P2-10 -- a fallback instance type must never be smaller than the chosen one
# ---------------------------------------------------------------------------


def test_fallbacks_never_undercut_the_volume_step_up(tmp_path: Path) -> None:
    """select_shape's fallback ladder used to list the smallest type PER
    GENERATION that met the raw demand, built BEFORE the volume step-up
    replaced the chosen type with a bigger one -- so EKS's own capacity
    fallback could silently halve the node the step-up existed to avoid. Every
    fallback in the committed answer must carry at least the chosen type's own
    vCPU and memory."""
    _run(_dial(tmp_path), tmp_path, cloud="aws")
    doc = json.loads(
        (tmp_path / "shapes" / "resolved" / "aws-us-west-2.json").read_text(
            encoding="utf-8"
        )
    )
    live_catalogue = resolve_sizing.fetch_fixtures(FIXTURES, "us-west-2")
    for use_case, entry in doc.items():
        if use_case.startswith("_") or use_case == "msk-broker":
            continue
        chosen_name, *fallbacks = entry["instance_types"]
        chosen_type = live_catalogue.types[chosen_name]
        for name in fallbacks:
            candidate = live_catalogue.types[name]
            assert candidate.vcpu >= chosen_type.vcpu, (use_case, name)
            assert candidate.memory_gib >= chosen_type.memory_gib, (use_case, name)

    # The direct unit-level proof: a family whose older generation's smallest
    # size is BELOW the volume-stepped-up chosen type must not appear.
    catalogue_obj = resolve_sizing.fetch_fixtures(FIXTURES, "us-west-2")
    entry = {
        "family": "m",
        "modifiers": "",
        "generation_policy": "newest",
        "generation_pin": "",
        "price_policy": "newest",
        "price_step_max_pct": "",
        "price_generations": "",
        "size": "large",
        "volumes": {
            "root": {
                "type": "gp3",
                "size_gib": "40",
                "size_formula": "fixed",
                "iops": "3000",
                "throughput_mib_s": "125",
                "throughput_policy": "instance-baseline",
            },
            "data": {
                "type": "gp3",
                "size_gib": "",
                "size_formula": "fixed",
                "iops": "3000",
                "throughput_mib_s": "500",
            },
        },
    }
    demand = resolve_sizing.Node("kafka-broker", 3, 2, 8, 40, 0, 0, "test")
    choice = resolve_sizing.select_shape(
        "kafka-broker",
        entry,
        demand,
        catalogue_obj,
        "newest",
        [],
        ROOT_VOLUME_DEMAND_MIB_S,
        ROOT_VOLUME_DEMAND_IOPS,
    )
    for name in choice.fallbacks:
        candidate = catalogue_obj.types[name]
        assert candidate.vcpu >= choice.vcpu, (name, candidate.vcpu, choice.vcpu)
        assert candidate.memory_gib >= choice.memory_gib, (
            name,
            candidate.memory_gib,
            choice.memory_gib,
        )


# ---------------------------------------------------------------------------
# A fallback list stops one generation back from the newest
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("family", "modifiers", "policy", "pin", "generations"),
    [
        ("m", "", "newest", "", {9, 8}),
        ("r", "d", "newest-with-modifiers", "6", {9, 8}),
        ("m", "", "pinned", "8", {8}),
    ],
)
def test_a_fallback_list_holds_the_newest_generation_and_one_step_back(
    catalogue, family, modifiers, policy, pin, generations
) -> None:
    """EKS lands on any type in instance_types, so a generation two back would be one it can launch."""
    entry = {
        "family": family,
        "modifiers": modifiers,
        "generation_policy": policy,
        "generation_pin": pin,
        "price_policy": "newest",
        "price_step_max_pct": "",
        "price_generations": "",
        "size": "large",
        "volumes": {
            "root": {
                "type": "gp3",
                "size_gib": "40",
                "size_formula": "fixed",
                "iops": "3000",
                "throughput_mib_s": "125",
                "throughput_policy": "instance-baseline",
            },
        },
    }
    demand = resolve_sizing.Node("eks-system", 3, 2, 8, 40, 0, 0, "test")
    choice = resolve_sizing.select_shape(
        "eks-system",
        entry,
        demand,
        catalogue,
        "newest",
        [],
        ROOT_VOLUME_DEMAND_MIB_S,
        ROOT_VOLUME_DEMAND_IOPS,
    )
    listed = {
        catalogue.types[name].generation
        for name in (choice.instance_type, *choice.fallbacks)
    }
    assert listed == generations, [choice.instance_type, *choice.fallbacks]


# ---------------------------------------------------------------------------
# P2-5 -- --migrate accepts the locked diff, never the caps
# ---------------------------------------------------------------------------


def test_migrate_still_fails_on_a_fatal_assertion(tmp_path: Path, capsys) -> None:
    """A locked-field change plus a fatal A1 (an override past the size-derived
    IOPS ceiling) must exit 1 even with --migrate -- migrating the locked diff
    is not the same thing as the caps having passed."""
    first = tmp_path / "first"
    first.mkdir()
    _run(_dial(first, provider="strimzi", estimate=1000), first)
    previous = first / "sizing" / "resolved.yaml"

    second = tmp_path / "second"
    second.mkdir()
    extra = "  overrides:\n    clickhouse:\n      iops: 60000"
    dial = _dial(second, provider="msk", estimate=1000, extra=extra)
    status = _run(dial, second, previous=previous, migrate=True)

    assert status == 1
    err = capsys.readouterr().err
    assert "MIGRATING kafka_provider" in err
    assert "A1 clickhouse" in err


# ---------------------------------------------------------------------------
# P3 -- the dead A6 check, checked against the shape entry it can actually see
# ---------------------------------------------------------------------------


def test_a6_catches_iops_per_gb_on_the_raw_shape_entry(catalogue) -> None:
    """_resolve_volumes only ever copies type/size_gib/iops/throughput_mib_s/
    demand_iops/demand_throughput_mib_s/source into the built volume dict, so
    a check against THAT dict can never see iopsPerGB or
    allowAutoIOPSPerGBIncrease -- checked against the shape entry
    compute-shapes.yaml declares instead, which is where a future mistaken
    field name would actually appear."""
    choice = _choice(
        volumes={
            "data": {
                "type": "gp3",
                "size_gib": 500,
                "iops": 3000,
                "throughput_mib_s": 500,
            }
        }
    )
    entry = {"volumes": {"data": {"iopsPerGB": "50"}}}
    findings = resolve_sizing.assert_caps(
        choice, entry, catalogue, 0, gp3_usd_per_gib_month=0.08
    )
    assert any(f.rule == "A6" and "iopsPerGB" in f.message for f in findings)


# ---------------------------------------------------------------------------
# P2-12 -- k8s.cloud: local maps onto the onprem shape key
# ---------------------------------------------------------------------------


def test_k8s_cloud_local_resolves_as_onprem(tmp_path: Path) -> None:
    """compute-shapes.yaml has no `local` key, only `onprem` -- deployment
    .example.yaml's own default (k8s.cloud: local) failed the resolve outright
    unless the operator knew to pass --cloud onprem by hand."""
    dial = _dial(tmp_path, cloud="local")
    dial_obj = resolve_sizing.read_dial(dial)
    assert dial_obj.cloud == "onprem"


# ---------------------------------------------------------------------------
# A live cluster, whose last resolve is a floor
# ---------------------------------------------------------------------------


def _overrides(**use_cases: dict[str, object]) -> str:
    """A sizing.overrides block, use_case -> its fields, `_` standing for `-`."""
    lines = ["  overrides:"]
    for use_case, fields in use_cases.items():
        lines.append(f"    {use_case.replace('_', '-')}:")
        lines += [f"      {name}: {value}" for name, value in fields.items()]
    return "\n".join(lines)


def _step(
    tmp_path: Path, name: str, previous: Path | None = None, **dial: object
) -> tuple[int, Path]:
    """Resolve one dial in its own directory, answering its status and resolved.yaml."""
    out = tmp_path / name
    out.mkdir()
    cloud = dial.get("cloud")
    status = _run(_dial(out, **dial), out, cloud=cloud, previous=previous)
    return status, out / "sizing" / "resolved.yaml"


LIVE_CLUSTERS = {
    "strimzi": {"controller_pool": "separate"},
    "strimzi-onprem": {"controller_pool": "separate", "cloud": "onprem"},
    "redpanda": {"provider": "redpanda"},
    "msk-standard": {"provider": "msk", "broker_type": "standard"},
    "msk-express": {"provider": "msk"},
}


@pytest.mark.parametrize("focus", FOCUSES)
@pytest.mark.parametrize("cluster", LIVE_CLUSTERS)
def test_a_live_cluster_gives_nothing_back(
    tmp_path: Path, cluster: str, focus: str
) -> None:
    """Every recorded figure holds as the estimate goes up and comes down again."""
    before: dict[str, int] = {}
    previous = None
    for number, estimate in enumerate((1000, 20000, 28000, 10000, 1000)):
        _, previous = _step(
            tmp_path,
            f"step-{number}",
            previous,
            estimate=estimate,
            focus=focus,
            extra="  transformed_share: 1",
            **LIVE_CLUSTERS[cluster],
        )
        doc = resolve_sizing._load(previous)
        now = {name: int(value) for name, value in doc["sized"].items()}
        now["partition_count"] = int(doc["locked"]["partition_count"])
        assert set(before) <= set(now)
        shrunk = {k: (v, now[k]) for k, v in before.items() if now[k] < v}
        assert not shrunk, estimate
        before = now


LIVE_BIG = {
    "estimate": 50000,
    "controller_pool": "separate",
    "extra": _overrides(
        kafka_broker={
            "replicas": 6,
            "cpu": 16,
            "memory": 32,
            "iops": 4000,
            "throughput_mibs": 600,
        },
        kraft_controller={"disk_gb": 50},
        clickhouse={"replicas": 5},
        keeper={"replicas": 5, "disk_gb": 50},
    ),
}


@pytest.mark.parametrize(
    ("use_case", "field", "value"),
    [
        ("kafka-broker", "replicas", 3),
        ("kafka-broker", "cpu", 12),
        ("kafka-broker", "memory", 8),
        ("kafka-broker", "disk_gb", 1000),
        ("kafka-broker", "iops", 3000),
        ("kafka-broker", "throughput_mibs", 500),
        ("kraft-controller", "replicas", 5),
        ("kraft-controller", "disk_gb", 20),
        ("clickhouse", "replicas", 3),
        ("clickhouse", "disk_gb", 50),
        # Above the 572 GiB the data needs, under what its whole node gave the pod.
        ("clickhouse", "memory", 600),
        ("keeper", "replicas", 3),
        ("keeper", "disk_gb", 20),
    ],
)
def test_an_override_a_live_cluster_cannot_take_is_refused(
    tmp_path: Path, capsys, use_case: str, field: str, value: int
) -> None:
    status, previous = _step(tmp_path, "live", **LIVE_BIG)
    assert status == 0
    capsys.readouterr()
    extra = _overrides(**{use_case.replace("-", "_"): {field: value}})
    status, _ = _step(
        tmp_path,
        "next",
        previous,
        estimate=10000,
        controller_pool="separate",
        extra=extra,
    )
    err = capsys.readouterr().err
    assert status == 1
    assert f"sizing.overrides.{use_case}.{field}" in err
    assert "run" in err
    assert not (tmp_path / "next" / "sizing").exists()


def test_an_msk_volume_speed_below_the_live_one_is_refused(
    tmp_path: Path, capsys
) -> None:
    standard = {"provider": "msk", "broker_type": "standard"}
    status, previous = _step(
        tmp_path,
        "live",
        extra=_overrides(msk_broker={"throughput_mibs": 400}),
        **standard,
    )
    assert status == 0
    status, _ = _step(
        tmp_path,
        "next",
        previous,
        extra=_overrides(msk_broker={"throughput_mibs": 300}),
        **standard,
    )
    assert status == 1
    assert "msk-broker.throughput_mibs: 300 is under the 400" in capsys.readouterr().err


@pytest.mark.parametrize(("live", "vcpu"), [(False, 9), (True, 16)])
def test_only_a_live_broker_keeps_its_size_when_the_count_steps_up(
    tmp_path: Path, live: bool, vcpu: int
) -> None:
    dial = {"controller_pool": "separate", "extra": "  transformed_share: 1"}
    previous = None
    if live:
        _, previous = _step(tmp_path, "three", estimate=30000, **dial)
        sized = resolve_sizing._load(previous)["sized"]
        assert (int(sized["broker_replicas"]), int(sized["broker_vcpu"])) == (3, 16)
    _, resolved = _step(tmp_path, "six", previous, estimate=32000, **dial)
    sized = resolve_sizing._load(resolved)["sized"]
    assert (int(sized["broker_replicas"]), int(sized["broker_vcpu"])) == (6, vcpu)


def test_a_combined_quorum_warns_then_refuses_another_broker(
    tmp_path: Path, capsys
) -> None:
    status, previous = _step(tmp_path, "live", estimate=1000)
    assert status == 0
    assert "none can be added later" in capsys.readouterr().err
    status, _ = _step(
        tmp_path, "next", previous, extra=_overrides(kafka_broker={"replicas": 6})
    )
    assert status == 1
    assert "3 brokers become 6" in capsys.readouterr().err
    written = [p.name for p in (tmp_path / "next").rglob("*") if p.is_file()]
    assert sorted(written) == ["deployment.yaml", "scale.report.md"]


def test_a_live_redpanda_keeps_its_volume_class(tmp_path: Path, capsys) -> None:
    """A claim can't change StorageClass, so the speed holds and the report says so."""
    redpanda = {"provider": "redpanda"}
    _, previous = _step(tmp_path, "live", estimate=1000, **redpanda)
    status, resolved = _step(tmp_path, "next", previous, estimate=20000, **redpanda)
    sized = resolve_sizing._load(resolved)["sized"]
    assert (status, int(sized["broker_volume_mib_s"])) == (0, 125)
    report = (tmp_path / "next" / "sizing" / "scale.report.md").read_text()
    assert "Redpanda's volumes stay at 125 throughput_mibs" in report
    capsys.readouterr()
    status, _ = _step(
        tmp_path,
        "by-hand",
        previous,
        estimate=1000,
        extra=_overrides(kafka_broker={"throughput_mibs": 500}),
        **redpanda,
    )
    assert status == 1
    assert "can't change on a live cluster" in capsys.readouterr().err


@pytest.mark.parametrize("migrate", [False, True])
def test_going_to_an_external_clickhouse_needs_migrate(
    tmp_path: Path, capsys, migrate: bool
) -> None:
    _, previous = _step(tmp_path, "live", estimate=1000)
    capsys.readouterr()
    dial = _dial(tmp_path, estimate=1000, clickhouse_external=True)
    status = _run(dial, tmp_path, previous=previous, migrate=migrate)
    assert status == (0 if migrate else resolve_sizing.EXIT_LOCKED_CHANGE)
    assert "clickhouse_mode: in_cluster -> external" in capsys.readouterr().err


@pytest.mark.parametrize("migrate", [False, True])
@pytest.mark.parametrize(
    ("dial", "overrides"),
    [
        pytest.param(
            {"controller_pool": "separate", "estimate": 50000}, {}, id="estimate"
        ),
        pytest.param(
            {"controller_pool": "separate"},
            {
                "kafka_broker": {
                    "instance_type": "m9g.4xlarge",
                    "iops": 6000,
                    "throughput_mibs": 600,
                    "memory": 24,
                },
                "kraft_controller": {"cpu": 4, "memory": 12},
                "clickhouse": {
                    "instance_type": "r9gd.8xlarge",
                    "iops": 6000,
                    "throughput_mibs": 600,
                },
                "keeper": {"memory": 12},
            },
            id="overrides",
        ),
        pytest.param(
            {"provider": "msk", "broker_type": "standard"},
            {
                "msk_broker": {
                    "instance_type": "kafka.m7g.4xlarge",
                    "throughput_mibs": 400,
                }
            },
            id="msk-standard",
        ),
        pytest.param({"cloud": "onprem", "estimate": 50000}, {}, id="onprem"),
    ],
)
def test_only_migrate_makes_a_running_workload_smaller(
    tmp_path: Path, dial: dict, overrides: dict, migrate: bool
) -> None:
    """Disks and counts hold either way, and the report names each figure it holds."""
    extra = _overrides(**overrides) if overrides else ""
    status, previous = _step(tmp_path, "live", **dial, extra=extra)
    assert status == 0
    out = tmp_path / "next"
    out.mkdir()
    lower = _dial(out, **{**dial, "estimate": 1000})
    assert (
        _run(lower, out, cloud=dial.get("cloud"), previous=previous, migrate=migrate)
        == 0
    )
    before, after = (
        {k: int(v) for k, v in resolve_sizing._load(path)["sized"].items()}
        for path in (previous, out / "sizing" / "resolved.yaml")
    )
    shrunk = {name for name, value in before.items() if after.get(name, 0) < value}
    assert not {name for name in shrunk if name.endswith(("replicas", "disk_gib"))}
    assert bool(shrunk) is migrate, shrunk
    report = (out / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert ("only --migrate makes a running cluster smaller" in report) is not migrate


def test_a_smaller_machine_by_hand_needs_migrate(tmp_path: Path, capsys) -> None:
    big = _overrides(kafka_broker={"instance_type": "m9g.4xlarge"})
    _, previous = _step(tmp_path, "live", extra=big)
    small = _overrides(kafka_broker={"instance_type": "m9g.xlarge"})
    assert _step(tmp_path, "next", previous, extra=small)[0] == 1
    assert "instance_type: 4 is under the 16" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("body", "said"),
    [
        ("locked:\n  cloud_token: aws\n", "has no sized section"),
        (
            "name: dfe-other\nsized:\n  broker_replicas: 3\n",
            "sizes deployment 'dfe-other', and this dial is for 'dfe-test'",
        ),
    ],
)
def test_a_previous_file_that_cannot_say_what_runs_is_refused(
    tmp_path: Path, capsys, body: str, said: str
) -> None:
    previous = tmp_path / "old.yaml"
    previous.write_text(body, encoding="utf-8")
    assert _step(tmp_path, "next", previous)[0] == 1
    assert said in capsys.readouterr().err


def test_a_deployment_with_nothing_of_ours_to_size_resolves_again(
    tmp_path: Path,
) -> None:
    bought = {"provider": "confluent-cloud", "clickhouse_external": True}
    _, previous = _step(tmp_path, "live", **bought)
    assert _step(tmp_path, "next", previous, **bought)[0] == 0


@pytest.mark.parametrize("focus", FOCUSES)
@pytest.mark.parametrize("estimate", [10000, 40000])
def test_the_clickhouse_pod_fits_every_node_its_pool_launches(
    tmp_path: Path, estimate: int, focus: str
) -> None:
    """A type's ENIs set its pod count, and the kubelet keeps 11 MiB back for each."""
    _run(_dial(tmp_path, estimate=estimate, focus=focus), tmp_path)
    values = yaml.safe_load((tmp_path / "sizing" / "scale.values.yaml").read_text())
    asks = values["clickhouse"]["resources"]["requests"]["memory"]
    pool = values["pools"]["classes"]["clickhouse"]
    family = pool["aws"]["families"][0]
    types = resolve_sizing.fetch_fixtures(FIXTURES, "us-west-2").types.values()
    launches = [
        t
        for t in types
        if t.name.startswith(f"{family}.")
        and t.vcpu >= pool["minVcpu"]
        and t.memory_gib >= pool["minMemoryGib"]
    ]
    assert launches
    for t in launches:
        pods = 737 if t.vcpu >= 64 else 234 if t.vcpu >= 16 else 110
        room = int(t.memory_gib * 1024 * 0.925) - 11 * pods - 255 - 100 - 512
        assert int(asks.removesuffix("Gi")) * 1024 <= room, t.name


@pytest.mark.parametrize("provider", ["strimzi", "redpanda"])
@pytest.mark.parametrize("estimate", [1000, 30000, 50000])
def test_the_scale_out_threshold_is_one_the_volume_can_reach(
    tmp_path: Path, provider: str, estimate: int
) -> None:
    _run(_dial(tmp_path, provider=provider, estimate=estimate), tmp_path)
    kafka = yaml.safe_load((tmp_path / "sizing" / "scale.values.yaml").read_text())[
        "kafka"
    ]
    speed = int(kafka["storage"]["volumeAttributes"]["parameters"]["throughput"])
    threshold = kafka["autoscaling"]["bytesInPerBrokerThresholdMBs"]
    assert threshold * 3 <= speed * 1.048576


def test_a_floor_with_nothing_of_ours_claims_no_rate(tmp_path: Path) -> None:
    dial = _dial(
        tmp_path, estimate=None, provider="confluent-cloud", clickhouse_external=True
    )
    assert _run(dial, tmp_path) == 0
    report = (tmp_path / "sizing" / "scale.report.md").read_text()
    assert "It carries about" not in report
    assert "theirs is the limit" in report


@pytest.mark.parametrize("provider", ["msk", "confluent-cloud", "redpanda-cloud"])
def test_onprem_refuses_a_managed_kafka(tmp_path: Path, capsys, provider: str) -> None:
    assert _run(_dial(tmp_path, cloud="onprem", provider=provider), tmp_path) == 1
    assert f"kafka.provider {provider} is a managed Kafka" in capsys.readouterr().err


def test_a_managed_kafka_reports_the_dials_message_size(tmp_path: Path) -> None:
    dial = _dial(
        tmp_path,
        provider="confluent-cloud",
        kafka={"confluent_tier": "basic", "msk": "\n    message_max_bytes: 8388608"},
    )
    _run(dial, tmp_path)
    assert "8,388,608 bytes" in (tmp_path / "sizing" / "scale.report.md").read_text()


def test_a_capture_takes_every_zone_a_region_has(monkeypatch) -> None:
    def answer(args: list[str]) -> object:
        if "describe-availability-zones" in args:
            return ["a", "b", "c"]
        return {"InstanceTypes": []} if "describe-instance-types" in args else []

    monkeypatch.setattr(resolve_sizing, "_aws", answer)
    monkeypatch.setattr(resolve_sizing, "_fetch_ec2_prices", lambda _: ({}, {}))
    monkeypatch.setattr(resolve_sizing, "_fetch_msk_prices", lambda _: ((), {}))
    assert resolve_sizing.fetch_live("r", None).azs == ("a", "b", "c")
    with pytest.raises(resolve_sizing.ResolveError, match="only 3"):
        resolve_sizing.fetch_live("r", 4)


# ---------------------------------------------------------------------------
# An override, worked through every sum it changes
# ---------------------------------------------------------------------------


REFUSED_OVERRIDES = {
    "a fraction": ({}, "kafka-broker", {"replicas": 3.8}, "not a whole number"),
    "a zero": ({}, "clickhouse", {"replicas": 0}, "not a whole number"),
    "two brokers": ({}, "kafka-broker", {"replicas": 2}, "can't hold the 3 copies"),
    "slow iops": ({}, "kafka-broker", {"iops": 2000}, "under the 3,000"),
    "slow volume": ({}, "kafka-broker", {"throughput_mibs": 100}, "under the 125"),
    "keeper cpu": ({}, "keeper", {"cpu": 4}, "keeper.cpu: the chart fixes"),
    "keeper iops": ({}, "keeper", {"iops": 6000}, "keeper.iops: the chart fixes"),
    "controller speed": (
        {"controller_pool": "separate"},
        "kraft-controller",
        {"throughput_mibs": 250},
        "kraft-controller.throughput_mibs: a controller's volume",
    ),
    "a small clickhouse": (
        {},
        "clickhouse",
        {"instance_type": "r8gd.large"},
        "r8gd.large has 2",
    ),
    "a clickhouse with no cache": (
        {},
        "clickhouse",
        {"instance_type": "r8g.8xlarge"},
        "no NVMe for the object-store cache",
    ),
    "msk disk": (
        {"provider": "msk", "broker_type": "standard"},
        "kafka-broker",
        {"disk_gb": 20000},
        "6 brokers would fit it",
    ),
    "msk type too small": (
        {"provider": "msk", "broker_type": "standard"},
        "msk-broker",
        {"throughput_mibs": 300, "instance_type": "kafka.m7g.xlarge"},
        "on kafka.m7g.xlarge",
    ),
    "msk iops": (
        {"provider": "msk", "broker_type": "standard"},
        "msk-broker",
        {"iops": 6000},
        "sets its IOPS itself",
    ),
    "express volume": (
        {"provider": "msk"},
        "msk-broker",
        {"throughput_mibs": 300},
        "msk-broker.throughput_mibs: an MSK Express broker has no volume",
    ),
    "an ec2 name on msk": (
        {"provider": "msk"},
        "msk-broker",
        {"instance_type": "m7g.xlarge"},
        "isn't an MSK type",
    ),
    "a standard type on express": (
        {"provider": "msk"},
        "msk-broker",
        {"instance_type": "kafka.m7g.xlarge"},
        "isn't an MSK type",
    ),
}


@pytest.mark.parametrize("case", REFUSED_OVERRIDES)
def test_an_override_nothing_can_deliver_is_refused(
    tmp_path: Path, capsys, case: str
) -> None:
    """The refusal names the reason, and no deployable file is written."""
    dial, use_case, fields, reason = REFUSED_OVERRIDES[case]
    extra = _overrides(**{use_case.replace("-", "_"): fields})
    status, _ = _step(tmp_path, "out", extra=extra, **dial)
    assert status == 1
    assert reason in capsys.readouterr().err
    written = {p.name for p in (tmp_path / "out").rglob("*") if p.is_file()}
    assert written <= {"deployment.yaml", "scale.report.md"}


def _shapes_of(tmp_path: Path, **dial: object) -> dict[str, dict[str, object]]:
    status = _run(_dial(tmp_path, **dial), tmp_path)
    assert status == 0
    text = (tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8")
    return json.loads(text)["resolved_shapes"]


def test_more_clickhouse_replicas_each_take_less_of_the_query_load(
    tmp_path: Path,
) -> None:
    cpus = []
    for replicas in (3, 6):
        extra = _overrides(clickhouse={"replicas": replicas})
        dial = _dial(tmp_path, estimate=20000, extra=extra)
        core = resolve_sizing.size_core(_SIZING, resolve_sizing.read_dial(dial))
        cpus.append((core.nodes["clickhouse"].count, core.nodes["clickhouse"].vcpu))
    assert cpus == [(3, 34), (6, 29)]


def test_an_override_equal_to_the_derived_figure_is_still_the_operators(
    tmp_path: Path,
) -> None:
    dial = _dial(tmp_path, extra=_overrides(clickhouse={"memory": 68}))
    core = resolve_sizing.size_core(_SIZING, resolve_sizing.read_dial(dial))
    assert [(o.derived, o.applied) for o in core.overridden] == [("68", "68")]
    assert resolve_sizing._clickhouse_memory_gib(core, _choice(memory_gib=512.0)) == 68


def test_a_replaced_clickhouse_type_brings_its_own_memory_and_cache(
    tmp_path: Path, catalogue
) -> None:
    """The node's memory sizes the data volume, and its NVMe is the cache."""
    disks = []
    for name in ("r8gd.8xlarge", "r8gd.16xlarge"):
        out = tmp_path / name
        out.mkdir()
        extra = _overrides(clickhouse={"instance_type": name})
        assert _run(_dial(out, extra=extra), out) == 0
        resolved = out / "shapes" / "resolved" / "aws-us-west-2.json"
        shapes = json.loads(resolved.read_text(encoding="utf-8"))
        volumes = shapes["clickhouse"]["volumes"]
        store = catalogue.types[name].instance_store_gb
        assert volumes["cache"]["size_gib"] == store * 10**9 // 1024**3
        sized = resolve_sizing._load(out / "sizing" / "resolved.yaml")["sized"]
        disks.append(int(sized["clickhouse_disk_gib"]))
    assert disks[0] < disks[1]


def test_partitions_never_fall_as_brokers_are_added() -> None:
    """97 rounds to 102 on 6 brokers, so 9 brokers can't take it back to 99."""
    for wanted in (12, 97, 241, 1000):
        counts = [
            resolve_sizing._partitions_for(wanted, brokers, 3, 60)
            for brokers in range(3, 61, 3)
        ]
        assert counts == sorted(counts), wanted


# ---------------------------------------------------------------------------
# What a supplier takes, and the figures that reach it
# ---------------------------------------------------------------------------


def test_an_msk_broker_steps_up_to_a_type_that_carries_its_volume(
    tmp_path: Path,
) -> None:
    """MSK provisions throughput from 2xlarge, and the faster volume needs more fetchers."""
    terraform = REPO_ROOT / "terraform"
    module = terraform / "modules" / "managed-kafka" / "msk"
    read = re.search(
        r"num\.replica\.fetchers=\$\{var\.resolved_shapes\[var\.broker_shape_ref\]\.(\w+)\}",
        (module / "main.tf").read_text(encoding="utf-8"),
    )
    assert read is not None
    key = read[1]
    # OpenTofu drops an attribute the variable's object type does not declare.
    for folder in (module, terraform / "environments" / "aws"):
        declared = (folder / "variables.tf").read_text(encoding="utf-8")
        assert re.search(rf"\b{key}\s*=\s*optional\(number\)", declared), folder
    standard = {"provider": "msk", "broker_type": "standard"}
    plain = tmp_path / "plain"
    plain.mkdir()
    shape = _shapes_of(plain, **standard)["msk-broker"]
    assert shape["instance_types"][0] == "kafka.m7g.xlarge"
    assert key not in shape
    fast = tmp_path / "fast"
    fast.mkdir()
    extra = _overrides(msk_broker={"throughput_mibs": 300})
    shape = _shapes_of(fast, extra=extra, **standard)["msk-broker"]
    assert shape["instance_types"][0] == "kafka.m7g.2xlarge"
    assert shape["data_volume"]["throughput_mib_s"] == 300
    assert shape[key] == 4


@pytest.mark.parametrize(
    ("broker_type", "zones", "brokers"),
    [
        ("standard", 2, 4),
        ("standard", 3, 3),
        ("standard", 4, None),
        ("express", 2, None),
    ],
)
def test_msk_brokers_are_a_multiple_of_the_zones(
    tmp_path: Path, capsys, broker_type: str, zones: int, brokers: int | None
) -> None:
    dial = _dial(tmp_path, provider="msk", broker_type=broker_type, estimate=1000)
    with dial.open("a", encoding="utf-8") as handle:
        handle.write(f"network:\n  az_count: {zones}\n")
    status = _run(dial, tmp_path)
    if brokers is None:
        assert status == 1
        assert "network.az_count" in capsys.readouterr().err
        return
    doc = json.loads((tmp_path / "sizing.auto.tfvars.json").read_text(encoding="utf-8"))
    assert doc["resolved_shapes"]["msk-broker"]["count"] == brokers


@pytest.mark.parametrize(
    ("provider", "tier", "warned"),
    [
        ("redpanda-cloud", "serverless", False),
        ("redpanda-cloud", "dedicated", True),
        ("redpanda-cloud", "byoc", True),
        ("confluent-cloud", "basic", False),
        ("confluent-cloud", "enterprise", False),
        ("confluent-cloud", "freight", False),
    ],
)
def test_every_managed_tier_resolves_and_says_what_this_repo_builds(
    tmp_path: Path, capsys, provider: str, tier: str, warned: bool
) -> None:
    field = f"{provider.removesuffix('-cloud')}_tier"
    status = _run(_dial(tmp_path, provider=provider, kafka={field: tier}), tmp_path)
    err = capsys.readouterr().err
    assert status == 0, err
    assert ("Redpanda's console" in err) is warned
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert f"{provider.removesuffix('-cloud')}-{tier}` takes" in report


def test_a_controller_pool_is_refused_for_redpanda(tmp_path: Path, capsys) -> None:
    dial = _dial(tmp_path, provider="redpanda", controller_pool="separate")
    assert _run(dial, tmp_path) == 1
    assert "kafka.controller_pool separate is Strimzi's" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("field", "value", "fits"),
    [
        ("ingest_gb_per_day", "nan", False),
        ("ingest_gb_per_day", "inf", False),
        ("ingest_gb_per_day", "-1", False),
        ("ingest_gb_per_day", "", True),
        ("peak_factor", "0", False),
        ("compression_ratio", "0", False),
        ("hunt_window_days", "-7", False),
        ("archiver_lag_hours", "soon", False),
        ("archiver_lag_hours", "-72", False),
    ],
)
def test_a_dial_number_is_checked_by_name(
    tmp_path: Path, capsys, field: str, value: str, fits: bool
) -> None:
    dial = _dial(tmp_path, estimate=None, extra=f"  {field}: {value}")
    assert (_run(dial, tmp_path) == 0) is fits
    assert (f"sizing.{field} must be" in capsys.readouterr().err) is not fits


def test_a_broker_count_past_the_msk_quota_warns(tmp_path: Path, capsys) -> None:
    """A huge peak is arithmetic, not a loop, and the scaler never asks for more."""
    shape = _shapes_of(
        tmp_path,
        provider="msk",
        broker_type="standard",
        estimate=100000,
        clickhouse_external=True,
        extra="  transformed_share: 1\n  peak_factor: 30",
    )["msk-broker"]
    assert shape["count"] > 60
    assert shape["max_brokers"] == shape["count"]
    assert "`Brokers per cluster`" in capsys.readouterr().err
    assert resolve_sizing._brokers_for(3, 3, (1e15, 16)) == 62500000000002


# Each estimate sits where the same figure read in MiB would take a vCPU off a broker.
@pytest.mark.parametrize(
    ("provider", "estimate", "figure", "vcpu"),
    [("redpanda", 14000, 12.3, 4), ("strimzi", 15000, 13, 4)],
)
def test_a_broker_takes_the_vcpu_its_benchmarked_rate_needs(
    tmp_path: Path, provider: str, estimate: int, figure: float, vcpu: int
) -> None:
    dial = _dial(tmp_path, provider=provider, estimate=estimate)
    core = resolve_sizing.size_core(_SIZING, resolve_sizing.read_dial(dial))
    broker = core.nodes["kafka-broker"]
    assert core.broker_mb_s_per_vcpu == figure
    assert (broker.count, broker.vcpu) == (3, vcpu)


@pytest.mark.parametrize("focus", FOCUSES)
def test_the_scaler_waits_for_more_than_the_sized_peak(
    tmp_path: Path, focus: str
) -> None:
    small = _overrides(kafka_broker={"replicas": 3, "cpu": 2})
    for cloud, extra in (("aws", ""), ("aws", small), ("onprem", small)):
        out = tmp_path / f"{cloud}-{bool(extra)}"
        out.mkdir()
        dial = _dial(out, estimate=40000, focus=focus, extra=extra, cloud=cloud)
        _run(dial, out)
        core = resolve_sizing.size_core(_SIZING, resolve_sizing.read_dial(dial))
        text = (out / "sizing" / "scale.values.yaml").read_text(encoding="utf-8")
        threshold = re.search(r"bytesInPerBrokerThresholdMBs: (\d+)", text)
        assert threshold is not None
        assert int(threshold[1]) >= core.broker_share_mb_s


def test_onprem_clickhouse_gets_memory_for_its_cpu_and_a_volume_warning(
    tmp_path: Path, capsys
) -> None:
    _run(_dial(tmp_path, cloud="onprem", estimate=50000), tmp_path, cloud="onprem")
    assert "Set sizing.storage_model to cached-object" in capsys.readouterr().err
    nodes = json.loads((tmp_path / "sizing" / "scale.nodes.json").read_text())
    assert nodes["clickhouse"]["memory_gib"] >= 4 * nodes["clickhouse"]["cpu"]
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    general = nodes["general"]
    assert f"| general | {general['count']} | {general['cpu']} | -- | -- |" in report


def test_an_onprem_cached_object_store_reaches_the_chart_with_no_endpoint(
    tmp_path: Path,
) -> None:
    """The chart's own check stops a missing endpoint, so it has to see the model."""
    dial = _dial(tmp_path, cloud="onprem", extra="  storage_model: cached-object")
    _run(dial, tmp_path, cloud="onprem")
    text = (tmp_path / "sizing" / "scale.data-charts.values.yaml").read_text()
    assert yaml.safe_load(text)["clickhouse"]["storageModel"] == "cached-object"


@pytest.mark.parametrize(("focus", "queries"), [("economy", 1), ("performance", 3)])
@pytest.mark.parametrize("external", [False, True])
def test_the_report_names_the_query_load_it_assumed(
    tmp_path: Path, focus: str, queries: int, external: bool
) -> None:
    dial = _dial(tmp_path, focus=focus, clickhouse_external=external)
    _run(dial, tmp_path)
    report = (tmp_path / "sizing" / "scale.report.md").read_text(encoding="utf-8")
    assert f"ClickHouse is sized for {queries} queries a second" in report
    assert "our assumption" in report


def test_the_templates_override_example_resolves_as_written(tmp_path: Path) -> None:
    """An operator takes the example by uncommenting it."""
    example: list[str] = []
    for line in (REPO_ROOT / "deployment.example.yaml").read_text().splitlines():
        if line == "  # overrides:" or (example and line.startswith("  #   ")):
            example.append(line.replace("# ", "", 1))
        elif example:
            break

    status, previous = _step(
        tmp_path, "example", estimate=10000, extra="\n".join(example)
    )

    assert len(example) > 1
    assert status == 0, (previous.parent / "scale.report.md").read_text()


def _core(
    tmp_path: Path, previous: dict[str, object] | None = None, **dial: object
) -> resolve_sizing.Core:
    """The sized core of one dial, over a last resolve where one is given."""
    read = resolve_sizing.read_dial(_dial(tmp_path, **dial))
    return resolve_sizing.size_core(_SIZING, read, previous)


@pytest.mark.parametrize("estimate", [1000, 50000])
def test_an_onprem_cache_holds_the_hunt_window_in_its_share(
    tmp_path: Path, estimate: int
) -> None:
    extra = "  storage_model: cached-object"
    core = _core(tmp_path, cloud="onprem", estimate=estimate, extra=extra)
    node = core.nodes["clickhouse"]
    share = resolve_sizing.CHART_DEFAULTS["clickhouse_cache_share"][0]
    assert node.disk_gib * share >= core.clickhouse_frequent_gib
    assert (
        node.disk_gib * (1 - share)
        >= node.ram_gib * core.clickhouse_volume_ram_multiple
    )


def test_clickhouse_is_sized_for_the_transformed_event_alone(tmp_path: Path) -> None:
    share = "  storage_model: local\n  transformed_share: 1"
    transformed = _core(tmp_path, estimate=1000, extra=share)
    same_bytes = _core(tmp_path, estimate=1480, extra="  storage_model: local")
    ours, theirs = (core.nodes["clickhouse"] for core in (transformed, same_bytes))
    assert (ours.vcpu, ours.ram_gib, ours.disk_gib, ours.throughput_mib_s) == (
        theirs.vcpu,
        theirs.ram_gib,
        theirs.disk_gib,
        theirs.throughput_mib_s,
    )


@pytest.mark.parametrize("focus", FOCUSES)
@pytest.mark.parametrize("estimate", [None, 40000])
def test_clickhouse_cpu_follows_the_average_and_never_the_peak(
    tmp_path: Path, focus: str, estimate: int | None
) -> None:
    flat, peaky = (
        _core(
            tmp_path,
            estimate=estimate,
            focus=focus,
            provider="confluent-cloud",
            extra=f"  peak_factor: {peak}",
        )
        for peak in (1, 2)
    )
    assert flat.nodes["clickhouse"].vcpu == peaky.nodes["clickhouse"].vcpu
    assert flat.carried_mb_s == peaky.carried_mb_s


@pytest.mark.parametrize(
    ("dial", "limit"),
    [
        ({"cloud": "onprem"}, "ClickHouse's volumes"),
        ({"provider": "msk"}, "ClickHouse's CPU"),
        ({"provider": "confluent-cloud"}, "ClickHouse's CPU"),
        ({"clickhouse_external": True}, "the brokers' volumes"),
    ],
)
def test_the_floor_reports_the_rate_of_its_slowest_part(
    tmp_path: Path, dial: dict[str, object], limit: str
) -> None:
    core = _core(tmp_path, estimate=None, **dial)
    assert f"as much as {limit} can take" in core.notes[0]
    assert 0 < core.carried_mb_s < 20


@pytest.mark.parametrize("vcpu", [2, 4])
def test_a_redpanda_broker_gets_every_core_it_is_sized_for(
    tmp_path: Path, capsys, vcpu: int
) -> None:
    extra = _overrides(kafka_broker={"cpu": vcpu})
    assert _run(_dial(tmp_path, provider="redpanda", extra=extra), tmp_path) == 0
    values = yaml.safe_load((tmp_path / "sizing" / "scale.values.yaml").read_text())
    assert values["kafka"]["resources"]["requests"]["cpu"] == str(vcpu)
    extra = _overrides(kafka_broker={"cpu": 2, "instance_type": "r9g.large"})
    assert _run(_dial(tmp_path, provider="redpanda", extra=extra), tmp_path) == 1
    assert "Redpanda needs 2 whole cores" in capsys.readouterr().err


def test_a_standard_cluster_that_grows_sizes_its_disks_for_the_live_brokers(
    tmp_path: Path,
) -> None:
    live = {
        "locked": {"kafka_provider": "msk-standard", "partition_count": "12"},
        "sized": {"broker_replicas": "3", "broker_disk_gib": "1553"},
    }
    dial = {"provider": "msk", "broker_type": "standard"}
    dial["extra"] = _overrides(kafka_broker={"replicas": 6})
    fresh = _core(tmp_path, **dial).nodes["kafka-broker"].disk_gib
    grown = _core(tmp_path, live, **dial).nodes["kafka-broker"].disk_gib
    assert (fresh, grown) == (1553, 3105)


def test_more_partitions_never_lower_the_bytes_each_one_keeps(tmp_path: Path) -> None:
    status, previous = _step(tmp_path, "live", estimate=7776)
    assert status == 0
    before = resolve_sizing._load(previous)
    live = _core(tmp_path, estimate=7776)
    grown = _core(tmp_path, before, estimate=7777)
    assert grown.partitions > live.partitions
    assert grown.retention_bytes >= live.retention_bytes
    disk_gb = live.nodes["kafka-broker"].disk_gib
    by_hand = _overrides(kafka_broker={"disk_gb": disk_gb})
    held = _core(tmp_path, before, estimate=7777, extra=by_hand)
    assert any(f"disk_gb is set to {disk_gb:,}" in note for note in held.notes)


def test_provisioned_msk_speed_needs_a_volume_msk_takes(tmp_path: Path, capsys) -> None:
    extra = _overrides(kafka_broker={"disk_gb": 5}, msk_broker={"throughput_mibs": 300})
    dial = _dial(
        tmp_path, estimate=1, provider="msk", broker_type="standard", extra=extra
    )
    assert _run(dial, tmp_path) == 1
    assert "on a volume of 10 GiB or more, got 5" in capsys.readouterr().err


def test_an_express_broker_is_never_sized_on_a_volume_speed(tmp_path: Path) -> None:
    core = _core(tmp_path, provider="msk")
    demand = core.nodes["kafka-broker"]
    demand.throughput_mib_s = 2000
    dial = resolve_sizing.read_dial(tmp_path / "deployment.yaml")
    assert resolve_sizing._msk_volume_speed(dial, demand, core, None) == 0


def test_an_msk_override_takes_its_own_sizes_fetchers(tmp_path: Path) -> None:
    extra = _overrides(
        msk_broker={"throughput_mibs": 300, "instance_type": "kafka.m7g.8xlarge"}
    )
    shape = _shapes_of(tmp_path, provider="msk", broker_type="standard", extra=extra)[
        "msk-broker"
    ]
    fetchers = _SIZING["kafka"]["msk-standard"]["replica_fetchers"]["8xlarge"]["value"]
    assert shape["replica_fetchers"] == int(fetchers)


def test_a_small_volume_takes_gp3s_free_iops(tmp_path: Path) -> None:
    extra = _overrides(keeper={"disk_gb": 5})
    assert _run(_dial(tmp_path, extra=extra), tmp_path) == 0
