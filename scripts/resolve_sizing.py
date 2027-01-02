#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         scripts/resolve_sizing.py
#  Purpose:      Turn a deployment dial into a sized deployment -- node counts,
#                CPU, RAM, disk, IOPS, partitions and retention -- from the two
#                sizing SSoT files plus the cloud's live API.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Resolve a deployment's size from one throughput estimate and one focus dial.

The operator turns two dials -- ``sizing.ingest_gb_per_day`` (or nothing, and the
tyre-kick floor applies) and ``sizing.focus`` -- and everything else is derived
here. Tofu and the charts RECEIVE numbers; they never compute them.

Two stages, because the ratios are target-agnostic and the shapes are not:

    core      sizing/sizing.yaml + the dial -> brokers, per-broker vCPU / RAM /
              disk / IOPS / MB/s, partitions, retention, ClickHouse replicas /
              RAM / disk, Keeper, the KRaft controller floor. No cloud in sight.
    target    shapes/compute-shapes.yaml + the cloud's live API -> the concrete
              instance type, its generation and the silent caps it imposes,
              asserted against the volume profile. Prices choose the shape and
              are never printed -- costs report as T-shirt buckets.

Five artefacts come out, all under ``--out`` (the repo root by default), plus
``sizing/<tier>.pools.json`` wherever there are node pools to place,
``sizing/<tier>.clickhouse-storage.json`` wherever the storage is decided,
``sizing/<tier>.data-charts.values.yaml`` wherever Kafka or ClickHouse is sized,
and ``sizing/<tier>.nodes.json`` on a ``cloud: onprem`` dial:

    shapes/resolved/<cloud>-<region>.json   the committed shape answer, merged
                                   over what is already there so another
                                   resolve's entries survive; an API change is
                                   a reviewed diff. Keyed by region -- instance
                                   generation availability differs by region,
                                   so one region's answer is never another's.
    sizing.auto.tfvars.json        the tofu inputs, only keys the root declares.
                                   At the ROOT of --out, beside
                                   render_dial.py --tofu's own
                                   dial.auto.tfvars.json -- tofu auto-loads
                                   *.auto.tfvars.json only from the root
                                   module directory, never a subdirectory.
                                   This script is the single writer of
                                   node_pools: it merges the dial's own
                                   node_pools.system with what it derives, so
                                   the two producers never collide on it.
    sizing/<tier>.values.yaml      the chart values overlay
    sizing/<tier>.pools.json       the pools half of that overlay -- the renderer
                                   and the pool classes -- on one line, for
                                   bootstrap.sh to carry onto the cluster
                                   secret. Written only where there are pools
                                   to place.
    sizing/<tier>.clickhouse-storage.json
                                   clickhouse.storageModel and the instance-store
                                   cache placement from that overlay, on one
                                   line for the cluster secret. Written only
                                   where the dial or the shape decided one.
    sizing/<tier>.data-charts.values.yaml
                                   the Kafka and ClickHouse keys of that overlay
                                   a later edit may move, which layer2-data
                                   reads from the deploy repo's sizing/ under
                                   its infra/ overlays.
    sizing/<tier>.report.md        what was sized, from which ratio, at which
                                   confidence, in which cost bucket, and where
                                   the ceiling is
    sizing/resolved.yaml           the machine-comparable state a re-resolve
                                   diffs against -- see --previous below. Only
                                   carries a value for the locked fields this
                                   script itself derives (partition_count,
                                   cloud_token, kafka_provider, storage_model,
                                   controller_mode, and az_count on a populated
                                   cloud).
    sizing/<tier>.nodes.json       on-prem only: the same node demand as the
                                   report's own table, machine-readable for
                                   scripts/check_node_capacity.py to check
                                   against a live cluster before bootstrap
                                   converges.

A deployment repo commits ``sizing/resolved.yaml``, so a re-size can be checked
against what is already live. Pass the committed copy back with ``--previous``
and a field named in ``sizing.yaml``'s ``locked:`` section that moved between
the two runs is a LOCKED CHANGE: the resolver refuses to write anything and
exits 3, naming the field, the old and new value, and the reason, unless
``--migrate`` is also passed -- which accepts the change and writes the
artefacts as normal. ``--migrate`` with no ``--previous`` is a usage error, and
a ``--previous`` file with no locked-field difference resolves exactly as
without one.

    python3 scripts/resolve_sizing.py --dial deployment.yaml --live
    python3 scripts/resolve_sizing.py --dial deployment.yaml \
        --fixtures scripts/tests/fixtures/sizing --cloud aws --out /tmp/out
    python3 scripts/resolve_sizing.py --dial deployment.yaml \
        --fixtures scripts/tests/fixtures/sizing --cloud aws \
        --previous sizing/resolved.yaml --migrate
    python3 scripts/resolve_sizing.py capture --region us-west-2 \
        --fixtures scripts/tests/fixtures/sizing
    python3 scripts/resolve_sizing.py images --dial deployment.yaml

``images`` resolves the node images on any profile, separately from the sizing,
because it reads the live provider wherever a resolve reads fixtures. On aws
each image is the newest that clears the release gates in versions.yaml's
``node-images`` block. Three artefacts come out under ``--out`` (the cloud's
tofu root by default): ``node-images.auto.tfvars.json`` for tofu, and under
``sizing/`` the record ``node-images.json`` and Karpenter's alias as the
node-pools overlay ``node-pools.values.yaml``, both of which the deploy repo
commits beside ``resolved.yaml``. When a lookup fails or no image clears the
gates, the value ``--previous`` (default the record under ``--out``) carries
holds. With nothing recorded the key is left out and warned, so tfvars applies
or the plan refuses by name, and ``node_image.pin: "true"`` in the dial skips the lookups altogether
and empties the tfvars file, ``--only`` or not. ``--only <key>`` resolves that
key and keeps the file's others, which is how ``dfe-ops bastion up`` refreshes
the toolbox's AMI without moving the node groups' release or the forwarder's
AMI. scripts/node_images.py carries the gates and the sources.

``slim`` and ``single`` take no sizing from GB a day. On a cloud with shapes, a
resolve writes the system pool, one Karpenter ``general`` pool whose smallest
machine holds ``floors.fixed_tiers``' pod requests, the toolbox and, on MSK, the
broker's type and volume. Out come ``sizing.auto.tfvars.json``, the shape answer,
``sizing/<tier>.pools.json``, the report and, for an in-cluster broker,
``sizing/single.data-charts.values.yaml`` with its volume and retention.

At economy focus on AWS, ``slim`` (Small) carries 169 GB a day on 4 vCPU and
16 GiB. ``single`` (Medium) has 8 vCPU and 32 GiB, and carries 580 with its broker
on the same machine or 760 on MSK. ClickHouse's CPU is the limit on each, as the
broker's volume is sized to keep that rate for its whole retention. A smaller one
set in the dial lowers the rate. An estimate above it is a warning that names the
next tier, Medium and then Large (``scale``).

Exit status is 0 on a resolve, 1 on a bad dial or a failed assertion, 2 when
the estimate is above the generator cap -- a refusal, not a failure, and it
prints the professional-services message with the cap and the provider named
-- and 3 when ``--previous`` finds a locked field changed and ``--migrate``
was not passed.

UNITS, stated once because mixing them is how a sizing goes quietly wrong. GB and
MB are decimal (10^9 and 10^6 bytes), which is what the vendors quote throughput
and daily volume in. GiB is 2^30 bytes, which is what Kubernetes, EBS and the
charts take. Every field name says which.

Stdlib only, like every other script here: the SSoT files are read through
scripts/yaml_subset.py, and the AWS API is reached by shelling out to the `aws`
CLI the operator already has.
"""

import argparse
import itertools
import json
import math
import re
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import node_images
from aws_cli import run_aws
from render_dial import (
    CONTROLLER_POOLS,
    MINUTES_PER_DAY,
    MSK_BROKER_TYPES,
    TOFU_ROOTS,
    DialError,
    Disruption,
    MaintenanceWindow,
    _kubernetes_version,
    read_disruption,
)
from yaml_subset import YamlSubsetError, at
from yaml_subset import parse as parse_yaml_subset

REPO_ROOT = Path(__file__).resolve().parent.parent
SIZING_FILE = REPO_ROOT / "sizing" / "sizing.yaml"
SHAPES_FILE = REPO_ROOT / "shapes" / "compute-shapes.yaml"
VERSIONS_FILE = REPO_ROOT / "versions.yaml"

# Only the scale tier is sized from a data rate.
SCALE_TIER = "scale"
# One node of everything, each with the tier to take above the rate it carries.
FIXED_TIERS = {"slim": "single", "single": "scale"}
TIER_NAMES = {"slim": "Small", "single": "Medium", "scale": "Large"}
# What a fixed tier's report names when the broker's disk sets the rate.
VOLUME_BOUND = "the broker's volume"
TIER_REFUSAL = (
    "sizing resolves the scale tier only on a cloud with no shapes -- {tier} is one node of "
    "everything, and its machines come from the cloud's shape entries"
)

# An estimate above the generator cap is refused rather than extrapolated, and a
# refusal is not a crash: it is the product boundary, so it gets its own status.
EXIT_REFUSED = 2

# A locked field moved between --previous and this run and --migrate was not
# passed: also a refusal, not a failure, and its own status so a caller can
# tell a cap breach (2) from a locked-field change (3) without parsing stderr.
EXIT_LOCKED_CHANGE = 3

# Where a per-target dial matrix (blocked / renamed / managed, each with its
# reason) is read from when one exists. Absent, the report says so and prints the
# locked fields sizing.yaml already carries instead of implying nothing was
# dropped.
TARGETS_DIR = REPO_ROOT / "sizing" / "targets"

# Which Kafka provider key in sizing.yaml a dial's kafka.provider selects.
# confluent-cloud and redpanda-cloud keep their own dial spelling: neither
# derives a shape (see SAAS_KAFKA_PROVIDERS below), so there is no sizing.yaml
# section to alias them onto the way msk aliases onto msk-standard or
# msk-express. msk maps to None because kafka.msk.broker_type picks which.
KAFKA_PROVIDERS: dict[str, str | None] = {
    "strimzi": "strimzi",
    "redpanda": "redpanda",
    "msk": None,
    "msk-standard": "msk-standard",
    "msk-express": "msk-express",
    "confluent-cloud": "confluent-cloud",
    "redpanda-cloud": "redpanda-cloud",
}

# The two fully vendor-managed Kafka bodies: no broker count, memory or disk is
# ours to derive, so size_core skips both the kafka-broker and kraft-controller
# nodes and run_resolve never asks a cloud's shape entries for either -- there
# is no EC2 (or equivalent) instance to select at all, unlike msk-express,
# which still picks a broker size from MSK's own compute-family namespace.
SAAS_KAFKA_PROVIDERS = ("confluent-cloud", "redpanda-cloud")

# The two MSK broker types as sizing.yaml keys. Both take the msk-broker shape
# and neither runs a broker pod or a controller pool of ours.
MSK_PROVIDERS = ("msk-standard", "msk-express")
MANAGED_PROVIDERS = (*MSK_PROVIDERS, *SAAS_KAFKA_PROVIDERS)

# render_dial.py's own, for a dial that names no tier.
CONFLUENT_DEFAULT_TIER = "freight"
REDPANDA_DEFAULT_TIER = "serverless"

# Values the charts declare and the resolver needs as INPUTS to a derivation.
# They live in the chart because that is where they are consumed; each one is
# overridable from the dial, and the report prints the figure it used with this
# source beside it.
#
# The source cites the VALUES KEY PATH, never a line number: a line number
# drifts the moment a comment above it grows or shrinks, and nothing re-checks
# it against the file, so a stale citation reads as evidence while pointing at
# an unrelated comment. The key path is what the test in
# test_resolve_sizing.py can actually assert exists in the chart's values.yaml.
CHART_DEFAULTS = {
    # kafka.sizing.consumerCeiling -- a classic consumer group assigns at
    # most one consumer per partition, so partitions never go below this.
    "consumer_ceiling": (
        10,
        "helm/charts/kafka/values.yaml#kafka.sizing.consumerCeiling",
    ),
    "clickhouse_cache_share": (
        0.6,
        "helm/charts/clickhouse-cluster/values.yaml#"
        "clickhouse.objectStore.cache.maxSizeRatioToTotalSpace",
    ),
    # kafka.sizing.minPartitionsPerBroker -- 3 brokers give 12, which 3, 6 and
    # 12 brokers all divide evenly.
    "min_partitions_per_broker": (
        4,
        "helm/charts/kafka/values.yaml#kafka.sizing.minPartitionsPerBroker",
    ),
    # kafka.sizing.perPartitionCapMbS -- one partition has one leader, so this
    # is what a single partition can absorb. Used where sizing.yaml states no
    # per-provider cap of its own.
    "per_partition_cap_mb_s": (
        15,
        "helm/charts/kafka/values.yaml#kafka.sizing.perPartitionCapMbS",
    ),
    # kafka.retention.usableFraction -- the rest of the PVC is index,
    # snapshot and in-flight segment space.
    "usable_fraction": (
        0.85,
        "helm/charts/kafka/values.yaml#kafka.retention.usableFraction",
    ),
    # kafka.broker.networkMbS -- broker NIC throughput in MB/s, full
    # duplex, and what stops Cruise Control filling the NIC during a rebalance.
    "broker_network_mb_s": (
        1250,
        "helm/charts/kafka/values.yaml#kafka.broker.networkMbS",
    ),
    # kafka.storage.size -- the floor a broker PVC never goes
    # below, so a deployment with no estimate still asks for a real volume.
    "kafka_broker_disk_gib": (20, "helm/charts/kafka/values.yaml#kafka.storage.size"),
    # clickhouse.storage.size -- the same floor for a ClickHouse replica.
    "clickhouse_disk_gib": (
        50,
        "helm/charts/clickhouse-cluster/values.yaml#clickhouse.storage.size",
    ),
    # The single-node ClickHouse pod, in millicores, MiB and whole CPUs.
    "clickhouse_request_cpu_m": (
        500,
        "helm/charts/clickhouse-cluster/values.yaml#clickhouse.resources.requests.cpu",
    ),
    "clickhouse_request_memory_mib": (
        2048,
        "helm/charts/clickhouse-cluster/values.yaml#clickhouse.resources.requests.memory",
    ),
    "clickhouse_cpu_limit": (
        4,
        "helm/charts/clickhouse-cluster/values.yaml#clickhouse.resources.limits.cpu",
    ),
    "strimzi_cpu_limit": (
        2,
        "helm/charts/kafka/values.yaml#kafka.resources.limits.cpu",
    ),
    # The --smp it starts with.
    "redpanda_cpu_limit": (1, "helm/charts/kafka/templates/kafka-single.yaml"),
    # The default app set the general pool carries -- deployments seeded,
    # replicas each, vCPU a replica requests -- held equal to the profile by
    # test_resolve_sizing.py.
    "app_deployments": (8, "argocd/values/profile-scale.yaml#deployRepo.seedApps"),
    "app_replicas": (
        2,
        "argocd/values/profile-scale.yaml#replicaCount,keda.minReplicaCount",
    ),
    "app_vcpu_request": (
        0.5,
        "argocd/values/profile-scale.yaml#resources.requests.cpu",
    ),
}

# A week, the longest sizing.archiver_lag_hours takes.
ARCHIVER_LAG_MAX_H = 168

# The kafka chart's own kafka.autoscaling.scaleIn.cooldownSeconds default.
BROKER_SCALE_IN_COOLDOWN_S = 1800

# Use cases whose IO is CONTINUOUS, so a burstable instance size cannot carry
# them. A shape entry that declares `sustained` of its own overrides this.
SUSTAINED_USE_CASES = ("kafka-broker", "clickhouse", "keeper")

# Which use cases a scale deployment sizes. msk-broker joins them only when the
# dial names a managed provider, and kraft-controller drops out unless
# kafka.controller_pool asks for a separate quorum.
CORE_USE_CASES = (
    "eks-system",
    "general",
    "kafka-broker",
    "kraft-controller",
    "clickhouse",
    "keeper",
)

# Every workload class compute-shapes.yaml declares, which is what a deployer may
# name in an override.
USE_CASES = (
    "eks-system",
    "general",
    "kafka-broker",
    "kraft-controller",
    "clickhouse",
    "keeper",
    "ci-burst",
    "msk-broker",
    "toolbox",
)

# Which core requirement a shape entry reads when it is not its own name.
BROKER_DEMAND = {"msk-broker": "kafka-broker"}

# Instances tofu launches on demand (the toolbox, and the tunnel forwarder on its
# shape): resolved for their type and root volume only, never a node pool, a
# Karpenter pool, a cost row or compute-bucket vCPU.
STANDALONE_USE_CASES = ("toolbox",)

# Workloads that never become a FIXED-size EKS managed node group: msk-broker
# because the vendor runs it and tofu asks for it by the vendor's own unit;
# eks-system, general and ci-burst because they take Karpenter's dynamic
# capacity instead -- ci-burst most of all, since a fixed node group cannot
# express "spot, with a 100% disruption budget" the way a Karpenter NodePool
# can (see compute-shapes.yaml's ci-burst entry).
NOT_A_NODE_POOL = ("eks-system", "general", "msk-broker", "ci-burst")

# Shapes whose instance count no node pool carries: the resolver chose the size
# for this many instances, so build_tfvars hands tofu the count with the shape.
COUNTED_SHAPES = ("msk-broker",)

# The label every derived pool carries and the key its taint uses -- the same
# key argocd/values/local.yaml's toleration already names.
WORKLOAD_LABEL = "dfe.hyperi.io/workload"

# The pools a generic workload must stay off, each matched by a toleration in
# the chart that owns it. Every other pool stays untainted, because the
# cluster's own controllers tolerate nothing.
DEDICATED_USE_CASES = ("kafka-broker", "kraft-controller", "clickhouse", "keeper")


def _workload_taints(use_case: str, effect: str) -> list[dict[str, str]]:
    """This pool's NoSchedule taint, or none when it is a shared pool.

    Args:
        use_case: The workload class the pool exists for.
        effect: The spelling the consumer takes -- an EKS managed node group
            wants NO_SCHEDULE, a Karpenter NodePool wants NoSchedule.

    Returns:
        A one-entry taint list, or an empty list for a shared pool.
    """
    if use_case not in DEDICATED_USE_CASES:
        return []
    return [{"key": WORKLOAD_LABEL, "value": use_case, "effect": effect}]


# The one local-storage strategy Karpenter's instanceStorePolicy accepts, and so
# the one a managed node group's NodeConfig is given too.
INSTANCE_STORE_POLICY = "RAID0"


def _instance_store_policy(entry: dict[str, object]) -> str | None:
    """RAID0 where a shape's own volume profile asks for its instance store, else None.

    One answer for both paths a shape launches through: the Karpenter pool's
    EC2NodeClass and the managed node group's NodeConfig.

    Args:
        entry: The use case's compute-shapes.yaml entry.

    Returns:
        INSTANCE_STORE_POLICY, or None for a shape that leaves its NVMe alone.
    """
    volumes = entry.get("volumes")
    if not isinstance(volumes, dict):
        return None
    stores = {
        str(v.get("instance_store", ""))
        for v in volumes.values()
        if isinstance(v, dict)
    }
    return INSTANCE_STORE_POLICY if stores & {"raid0", "required"} else None


# nodeadm's kube-reserved CPU: basis points of each core range in turn
# (amazon-eks-ami nodeadm/internal/kubelet/config.go, getCPUMillicoresToReserve).
KUBE_RESERVED_CPU_BOUNDS_M = (0, 1000, 2000, 4000)
KUBE_RESERVED_CPU_BASIS_POINTS = (600, 100, 50, 25)


def _kube_reserved_cpu_m(vcpu: int) -> int:
    """The millicores an EKS AL2023 kubelet keeps back on a node of ``vcpu`` cores."""
    total = vcpu * 1000
    bounds = (*KUBE_RESERVED_CPU_BOUNDS_M, max(total, KUBE_RESERVED_CPU_BOUNDS_M[-1]))
    reserved = 0
    ranges = itertools.pairwise(bounds)
    for (start, end), basis in zip(ranges, KUBE_RESERVED_CPU_BASIS_POINTS, strict=True):
        if total > start:
            reserved += (min(total, end) - start) * basis // 10000
    return reserved


# nodeadm's kube-reserved memory, 11 MiB a pod plus 255 MiB, and its hard eviction
# threshold (amazon-eks-ami nodeadm/internal/kubelet/config.go,
# getMemoryMebibytesToReserve and evictionHard memory.available).
KUBE_RESERVED_MEMORY_MIB_PER_POD = 11
KUBE_RESERVED_MEMORY_BASE_MIB = 255
EVICTION_HARD_MEMORY_MIB = 100
# Karpenter's published allocatable memory sits this far under its own formula.
NODE_MEMORY_MARGIN_MIB = 59


# An instance type name: family letters, generation digits, the processor and
# modifier letters, then the size -- m9g.large, r8gd.2xlarge, c8g.metal-24xl.
# A name this cannot read is skipped and counted, never guessed at, and too many
# skips fail the selection loudly rather than downgrading a pool quietly.
TYPE_NAME = re.compile(
    r"^(?P<family>[a-z]+)(?P<generation>\d+)(?P<suffix>[a-z]*)\.(?P<size>[a-z0-9-]+)$"
)
MAX_UNPARSED_FRACTION = 0.05

# A fallback list holds at most the two newest generations a policy admits. EKS
# launches any listed type and Karpenter admits any listed family, so a third
# generation is one the pool can land on.
FALLBACK_GENERATIONS = 2

# The Pricing API's physicalProcessor is the ONLY field that names the Graviton
# generation; EC2's ProcessorInfo does not carry it. The parsed name is what
# ranks, and this cross-checks it.
GRAVITON_PROCESSOR = re.compile(r"AWS Graviton(?P<generation>\d+)?")

# gp3's size-derived maxima, from the EBS volume-type documentation. There is no
# describe-volume-types API, so these are doc-sourced constants with provenance
# rather than a live read -- the one place in the resolver that is true.
GP3_MAX_IOPS = 80000
GP3_IOPS_PER_GIB = 500
GP3_MAX_THROUGHPUT_MIB_S = 2000
GP3_MAX_GIB = 65536
# What an MSK Standard broker's volume does with nothing provisioned:
# https://docs.aws.amazon.com/msk/latest/developerguide/msk-provision-throughput-management.html
MSK_DEFAULT_THROUGHPUT_MIB_S = 250
# The smallest volume MSK provisions throughput on, in the table's own source.
MSK_PROVISIONED_MIN_GIB = 10
GP3_MIB_S_PER_IOPS = 0.25
# The free baseline, and the lowest gp3 can be provisioned at -- so an instance
# whose own baseline is under this cannot carry a gp3 volume at its rated speed.
GP3_MIN_THROUGHPUT_MIB_S = 125
GP3_MIN_IOPS = 3000
GP3_SOURCE = "https://docs.aws.amazon.com/ebs/latest/userguide/general-purpose.html"

# On-demand monthly hours. The gp3 storage price is NOT here: it is per region
# (compute-shapes.yaml's clouds.<cloud>.storage_pricing), read by
# _gp3_price_per_gib_month below, alongside the live per-region compute price
# the A5 spend guard already uses.
HOURS_PER_MONTH = 730

# The cost vocabulary docs/deployment/aws.md#how-costs-are-described defines: a
# bucket is relative to the deployment's own compute, never to a currency.

# Percent of the deployment's compute total, for one line of the shape table.
COST_SHARE_BUCKETS: tuple[tuple[float, str], ...] = (
    (5.0, "XS"),
    (15.0, "S"),
    (35.0, "M"),
    (60.0, "L"),
)

# vCPU across the whole deployment, because a share of itself is 100 percent for
# every deployment and would bucket them all alike.
COMPUTE_VCPU_BUCKETS: tuple[tuple[int, str], ...] = (
    (16, "XS"),
    (64, "S"),
    (256, "M"),
    (1024, "L"),
)

BYTES_PER_GIB = 1024**3
BYTES_PER_GB = 10**9
BYTES_PER_MB = 10**6
BYTES_PER_MIB = 1024**2
MS_PER_HOUR = 3_600_000
SECONDS_PER_DAY = 86400
SECONDS_PER_HOUR = 3600


class ResolveError(ValueError):
    """A dial, a fixture or an API answer the resolver cannot size from."""


class AboveCapError(ValueError):
    """The estimate is above the generator cap. A product boundary, not a fault."""


# ---------------------------------------------------------------------------
# Reading the SSoT files
# ---------------------------------------------------------------------------


def _load(path: Path) -> dict[str, object]:
    """Parse one restricted-YAML SSoT file, naming the file in any error."""
    try:
        return parse_yaml_subset(path.read_text(encoding="utf-8"), source=str(path))
    except OSError as err:
        raise ResolveError(f"cannot read {path}: {err}") from err
    except YamlSubsetError as err:
        raise ResolveError(str(err)) from err


def _at(tree: object, *path: str) -> object:
    """Walk a parsed tree, answering None rather than raising on a missing key."""
    return at(tree, path)


def _scalar(tree: object, *path: str) -> str | None:
    """The non-empty scalar at `path`, else None."""
    node = _at(tree, *path)
    return node.strip() if isinstance(node, str) and node.strip() else None


@dataclass(frozen=True, slots=True)
class Ratio:
    """One sizing ratio, carried with the provenance the report prints."""

    path: str
    value: str
    unit: str
    source: str
    read: str
    confidence: str

    @property
    def number(self) -> float:
        """The ratio as a number, refusing the ones that carry an expression."""
        try:
            return float(self.value)
        except ValueError as err:
            raise ResolveError(f"{self.path}: {self.value!r} is not a number") from err


def _ratio(sizing: dict[str, object], *path: str) -> Ratio:
    """Read one ratio and its provenance, refusing a half-written entry."""
    node = _at(sizing, *path)
    if not isinstance(node, dict) or "value" not in node:
        raise ResolveError(f"sizing.yaml has no ratio at {'.'.join(path)}")
    return Ratio(
        path=".".join(path),
        value=str(node["value"]),
        unit=str(node.get("unit", "")),
        source=str(node.get("source", "")),
        read=str(node.get("read", "")),
        confidence=str(node.get("confidence", "")),
    )


# ---------------------------------------------------------------------------
# The dial
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Dial:
    """The fields the resolver reads out of a deployment dial."""

    path: Path
    tier: str
    cloud: str
    region: str
    target: str
    kafka_provider: str
    ingest_gb_per_day: float | None
    focus: str
    peak_factor: float | None
    compression_ratio: float | None
    # The share of ingest a transform rewrites onto <source>_load, 0 to 1. None is
    # the default path, which has no transform and so no _load topic.
    transformed_share: float | None
    retention_ttl_days: float | None
    hunt_window_days: float | None
    archiver_lag_hours: float | None
    spend_warn_usd_month: float | None
    allow_undersized: bool
    # auto (the default) leaves clickhouse.storageModel out of the values
    # fragment entirely, so the chart derives it from whatever objectStore
    # endpoint the deployment actually carries. cached-object and local are
    # explicit overrides -- see build_values below and
    # docs/deployment/storage.md.
    storage_model: str
    # Where the KRaft metadata quorum runs. combined (the default) leaves the
    # kafka chart's controllerPool key out of the values fragment entirely, so
    # the chart's own combined default holds; separate writes the sized
    # controller pool and enables it -- see build_values below.
    controller_pool: str
    name: str
    # How many AZs the VPC spans (network.az_count, 2-6). Feeds the catalogue's
    # own zone slice (fetch_live/fetch_fixtures) and the broker-count multiple,
    # so a 4- or 5-AZ deployment gets a cluster that actually spreads across
    # them rather than the 3 every deployment got regardless of the dial.
    az_count: int = 3
    overrides: dict[str, dict[str, str]] = field(default_factory=dict)
    # The dial's own `node_pools:` block (e.g. `system`) -- groups a deployer
    # sizes directly rather than a ratio deriving. render_dial.py no longer
    # writes these into tofu; this script merges them with what it derives, so
    # there is a single writer of the `node_pools` tofu variable.
    node_pools: dict[str, dict[str, object]] = field(default_factory=dict)
    # k8s.disruption -- the posture and maintenance window every Karpenter pool's budgets follow.
    disruption: Disruption = field(default_factory=Disruption)
    # kafka.broker_scale_in: the HPA scale-down window in seconds when on, None when off.
    broker_scale_in: int | None = None
    # kafka.msk.log_retention_ms in hours on a managed Kafka, and None on one we run.
    managed_retention_hours: float | None = None
    # kafka.confluent_tier or kafka.redpanda_tier, which names the service's ceiling.
    kafka_tier: str = ""
    # clickhouse.mode external: somebody else runs ClickHouse, so no node is ours.
    clickhouse_external: bool = False
    message_max_bytes: int = 0


def _dial_number(
    tree: object, *path: str, above_zero: bool = False, whole: bool = False
) -> float | None:
    """A numeric dial field, or None where it's blank.

    Args:
        tree: The parsed dial.
        path: The field's path, which every error names.
        above_zero: Refuse 0 as well, for a figure something is divided by.
        whole: Refuse a fraction, for a count.

    Raises:
        ResolveError: The field isn't a finite number in the range it takes.
    """
    raw = _scalar(tree, *path)
    if raw is None:
        return None
    name = ".".join(path)
    try:
        value = float(raw)
    except ValueError as err:
        raise ResolveError(f"{name} must be a number, got {raw!r}") from err
    if not math.isfinite(value) or value < 0 or (above_zero and value == 0):
        wanted = "above 0" if above_zero else "0 or more"
        raise ResolveError(f"{name} must be a number {wanted}, got {raw!r}")
    if whole and not value.is_integer():
        raise ResolveError(f"{name} must be a whole number, got {raw!r}")
    return value


def _broker_scale_in(tree: object, provider: str) -> int | None:
    """kafka.broker_scale_in: its cooldown in seconds when enabled, None when off.

    Raises:
        ResolveError: enabled is not true or false, the cooldown is outside
            1-3600 (the HPA API's cap), or the provider is not strimzi.
    """
    enabled = (_scalar(tree, "kafka", "broker_scale_in", "enabled") or "false").lower()
    if enabled not in ("true", "false"):
        raise ResolveError(
            f"kafka.broker_scale_in.enabled must be true or false, got {enabled!r}"
        )
    raw = _dial_number(tree, "kafka", "broker_scale_in", "cooldown_seconds", whole=True)
    cooldown = int(raw) if raw is not None else BROKER_SCALE_IN_COOLDOWN_S
    if not 1 <= cooldown <= 3600:
        raise ResolveError(
            "kafka.broker_scale_in.cooldown_seconds must be 1 to 3600, the HPA "
            f"scale-down window's range, got {cooldown}"
        )
    if enabled == "false":
        return None
    if provider != "strimzi":
        raise ResolveError(
            f"kafka.broker_scale_in applies to strimzi only, not {provider}"
        )
    return cooldown


def _archiver_lag_hours(tree: object) -> float | None:
    """sizing.archiver_lag_hours rounded up, as the chart's retention takes whole hours."""
    lag = _dial_number(tree, "sizing", "archiver_lag_hours")
    if lag is None:
        return None
    if lag > ARCHIVER_LAG_MAX_H:
        raise ResolveError(
            f"sizing.archiver_lag_hours goes up to {ARCHIVER_LAG_MAX_H}, a week, got {lag:g}"
        )
    return float(math.ceil(lag))


def _transformed_share(tree: object) -> float | None:
    """sizing.transformed_share, refused outside 0 to 1."""
    share = _dial_number(tree, "sizing", "transformed_share")
    if share is not None and not 0 <= share <= 1:
        raise ResolveError(
            f"sizing.transformed_share is a share of ingest, 0 to 1, got {share:g}"
        )
    return share


def _msk_provider(tree: object) -> str:
    """msk-standard or msk-express, from the dial's kafka.msk.broker_type."""
    broker_type = (_scalar(tree, "kafka", "msk", "broker_type") or "").lower()
    if broker_type not in MSK_BROKER_TYPES:
        raise ResolveError(
            f"kafka.msk.broker_type must be {' or '.join(MSK_BROKER_TYPES)} for kafka.provider msk, "
            f"got {broker_type or 'nothing'!r}"
        )
    return f"msk-{broker_type}"


def _kafka_tier(tree: object, provider: str) -> str:
    """The managed service's tier, render_dial.py's default where the dial names none."""
    if provider == "confluent-cloud":
        return (
            _scalar(tree, "kafka", "confluent_tier") or CONFLUENT_DEFAULT_TIER
        ).lower()
    if provider == "redpanda-cloud":
        return (
            _scalar(tree, "kafka", "redpanda_tier") or REDPANDA_DEFAULT_TIER
        ).lower()
    return ""


def read_dial(path: Path, cloud: str | None = None, target: str | None = None) -> Dial:
    """Read the dial's sizing slice, with the two test overrides applied over it."""
    if not path.is_file():
        raise ResolveError(f"no deployment dial at {path}")
    tree = _load(path)
    provision_cloud = _scalar(tree, "target", "provision", "cloud") or _scalar(
        tree, "k8s", "cloud"
    )
    allow = (_scalar(tree, "sizing", "allow_undersized") or "false").lower()
    if allow not in ("true", "false"):
        raise ResolveError(
            f"sizing.allow_undersized must be true or false, got {allow!r}"
        )
    provider = (_scalar(tree, "kafka", "provider") or "strimzi").lower()
    if provider not in KAFKA_PROVIDERS:
        raise ResolveError(
            f"kafka.provider {provider!r} is not one of {', '.join(sorted(KAFKA_PROVIDERS))}"
        )
    kafka_provider = KAFKA_PROVIDERS[provider] or _msk_provider(tree)
    storage_model = (_scalar(tree, "sizing", "storage_model") or "auto").lower()
    if storage_model not in ("auto", "cached-object", "local"):
        raise ResolveError(
            f"sizing.storage_model must be auto, cached-object or local, got {storage_model!r}"
        )
    controller_pool = (_scalar(tree, "kafka", "controller_pool") or "combined").lower()
    if controller_pool not in CONTROLLER_POOLS:
        raise ResolveError(
            f"kafka.controller_pool must be one of {', '.join(CONTROLLER_POOLS)}, "
            f"got {controller_pool!r}"
        )
    # k8s.cloud's own token for an unprovisioned/existing cluster is `local`
    # (deployment.example.yaml's default); compute-shapes.yaml has no `local`
    # key, only `onprem`, so the resolve fails outright unless the operator
    # knows to pass --cloud onprem by hand. Map it here so the default
    # invocation produces the on-prem node-requirements file the preflight in
    # bootstrap.sh looks for.
    resolved_cloud = cloud or provision_cloud or "onprem"
    if resolved_cloud == "local":
        resolved_cloud = "onprem"
    if resolved_cloud == "onprem" and kafka_provider in MANAGED_PROVIDERS:
        raise ResolveError(
            f"kafka.provider {provider} is a managed Kafka, and on-prem runs its own brokers. "
            "Set it to strimzi or redpanda"
        )
    # The target overlay defaults to the cloud's own key -- what we run on AWS
    # is the aws overlay -- EXCEPT when Kafka itself is a fully vendor-managed
    # SaaS body: confluent-cloud.yaml and redpanda-cloud.yaml carry the dials
    # that govern the BROKER, which is what a re-size actually needs to see
    # when there is no cloud-side shape to report on for it.
    default_target = (
        kafka_provider if kafka_provider in SAAS_KAFKA_PROVIDERS else resolved_cloud
    )
    az_count_raw = _dial_number(tree, "network", "az_count", whole=True)
    az_count = int(az_count_raw) if az_count_raw is not None else 3
    if not 2 <= az_count <= 6:
        raise ResolveError(
            f"network.az_count must be between 2 and 6 -- below 2 there is no redundancy to speak "
            f"of, and no AWS region offers more than 6 -- got {az_count}"
        )
    if kafka_provider in MSK_PROVIDERS and az_count > 3:
        raise ResolveError(
            f"network.az_count is {az_count}, and MSK spreads its brokers over 2 or 3 zones"
        )
    if kafka_provider == "msk-express" and az_count != 3:
        raise ResolveError(
            f"network.az_count is {az_count}, and MSK Express takes 3 zones. Set it to 3, or "
            "kafka.msk.broker_type to standard"
        )
    if kafka_provider == "redpanda" and controller_pool == "separate":
        raise ResolveError(
            "kafka.controller_pool separate is Strimzi's. Redpanda runs its own quorum on its "
            "brokers, so take the field out"
        )
    try:
        disruption = read_disruption(tree)
    except DialError as err:
        raise ResolveError(str(err)) from err
    broker_scale_in = _broker_scale_in(tree, kafka_provider)
    managed = kafka_provider in MANAGED_PROVIDERS
    retention_ms = _dial_number(
        tree, "kafka", "msk", "log_retention_ms", above_zero=True
    )
    clickhouse_mode = (_scalar(tree, "clickhouse", "mode") or "in_cluster").lower()
    return Dial(
        path=path,
        tier=_scalar(tree, "profile") or "single",
        cloud=resolved_cloud,
        region=_scalar(tree, "target", "provision", "region")
        or _scalar(tree, "k8s", "region")
        or "",
        target=target or default_target,
        kafka_provider=kafka_provider,
        ingest_gb_per_day=_dial_number(tree, "sizing", "ingest_gb_per_day"),
        focus=_scalar(tree, "sizing", "focus") or "economy",
        peak_factor=_dial_number(tree, "sizing", "peak_factor", above_zero=True),
        compression_ratio=_dial_number(
            tree, "sizing", "compression_ratio", above_zero=True
        ),
        transformed_share=_transformed_share(tree),
        retention_ttl_days=_dial_number(tree, "retention", "default_ttl_days"),
        hunt_window_days=_dial_number(tree, "sizing", "hunt_window_days"),
        archiver_lag_hours=_archiver_lag_hours(tree),
        spend_warn_usd_month=_dial_number(tree, "sizing", "spend_warn_usd_month"),
        allow_undersized=allow == "true",
        storage_model=storage_model,
        controller_pool=controller_pool,
        name=_scalar(tree, "metadata", "name") or "dfe",
        az_count=az_count,
        overrides=_read_overrides(tree),
        node_pools=_read_node_pools(tree),
        disruption=disruption,
        broker_scale_in=broker_scale_in,
        managed_retention_hours=retention_ms / MS_PER_HOUR
        if managed and retention_ms
        else None,
        kafka_tier=_kafka_tier(tree, kafka_provider),
        message_max_bytes=_whole_or_zero(tree, "kafka", "msk", "message_max_bytes"),
        clickhouse_external=clickhouse_mode == "external",
    )


# What a deployer may set by hand, per use case, over whatever the ratios derive.
# cpu, memory, disk_gb and replicas replace the abstract requirement, so the
# shape selection sees the deployer's number; instance_type, iops and
# throughput_mibs replace the target's answer after it is picked.
NODE_OVERRIDES = ("cpu", "memory", "disk_gb", "replicas")
SHAPE_OVERRIDES = ("instance_type", "iops", "throughput_mibs")


def _read_overrides(tree: dict[str, object]) -> dict[str, dict[str, str]]:
    """Read sizing.overrides, refusing a field or a use case nothing acts on."""
    node = _at(tree, "sizing", "overrides")
    if node is None:
        return {}
    if isinstance(node, str):
        # The committed dial writes an empty map as `{}`, which the restricted
        # YAML reader hands back as that scalar.
        if node.strip() in ("", "{}"):
            return {}
        raise ResolveError(f"sizing.overrides is a map keyed by use case, not {node!r}")
    if not isinstance(node, dict):
        raise ResolveError("sizing.overrides is a map keyed by use case")
    known = set(NODE_OVERRIDES) | set(SHAPE_OVERRIDES)
    out: dict[str, dict[str, str]] = {}
    for use_case, fields in node.items():
        if use_case not in USE_CASES:
            raise ResolveError(
                f"sizing.overrides.{use_case}: not a use case -- one of {', '.join(USE_CASES)}"
            )
        if not isinstance(fields, dict):
            raise ResolveError(
                f"sizing.overrides.{use_case}: a map of fields, not a scalar"
            )
        for name, value in fields.items():
            if name not in known:
                raise ResolveError(
                    f"sizing.overrides.{use_case}.{name}: not a field -- one of "
                    f"{', '.join(sorted(known))}"
                )
            if not isinstance(value, str) or not value.strip():
                raise ResolveError(f"sizing.overrides.{use_case}.{name}: empty")
        out[use_case] = {name: str(value).strip() for name, value in fields.items()}
    return out


# The fields render_dial.py's own _node_pools used to read from the dial's
# node_pools block, ported here so this script can merge them with the pools
# it derives -- see build_tfvars and P1-3 in the correctness review.
_NODE_POOL_FIELDS = ("min_size", "max_size", "desired_size", "disk_gb")


def _read_node_pools(tree: dict[str, object]) -> dict[str, dict[str, object]]:
    """Read the dial's own node_pools block -- groups a deployer sizes by hand.

    `system` is the one every cloud dial carries today (the cluster needs
    something to run before Karpenter's own controller can), but nothing here
    assumes the name: whatever the deployer declares is merged with what
    build_tfvars derives, keyed by pool name.
    """
    node = _at(tree, "node_pools")
    if node is None:
        return {}
    if not isinstance(node, dict):
        raise ResolveError("node_pools is a map keyed by pool name")
    out: dict[str, dict[str, object]] = {}
    for name, body in node.items():
        if not isinstance(body, dict):
            raise ResolveError(f"node_pools.{name}: a map of fields, not a scalar")
        shape_ref = _scalar(body, "shape_ref")
        if not shape_ref:
            raise ResolveError(f"node_pools.{name}.shape_ref is required")
        capacity_type = _scalar(body, "capacity_type") or "ON_DEMAND"
        pool: dict[str, object] = {
            "shape_ref": shape_ref,
            "capacity_type": capacity_type,
        }
        for field_name in _NODE_POOL_FIELDS:
            raw = _scalar(body, field_name)
            if raw is None:
                raise ResolveError(f"node_pools.{name}.{field_name} is required")
            try:
                pool[field_name] = int(float(raw))
            except ValueError as err:
                raise ResolveError(
                    f"node_pools.{name}.{field_name} must be a number, got {raw!r}"
                ) from err
        pool["labels"] = {}
        pool["taints"] = []
        out[name] = pool
    return out


# ---------------------------------------------------------------------------
# Core -- target-agnostic requirements
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Node:
    """One node class's abstract requirement, before any cloud names a shape."""

    use_case: str
    count: int
    vcpu: int
    ram_gib: int
    disk_gib: int
    iops: int
    throughput_mib_s: int
    why: str
    # Redpanda runs one thread for each whole core it requests.
    whole_cores: bool = False


@dataclass(slots=True)
class Core:
    """Everything the ratios derive, with the provenance of what drove each one."""

    tier: str
    focus: str
    headroom: float
    estimated: bool
    ingest_gb_per_day: float
    avg_mb_s: float
    peak_mb_s: float
    peak_factor: float
    required_mb_s: float
    carried_mb_s: float
    nodes: dict[str, Node] = field(default_factory=dict)
    partitions: int = 0
    # What one broker of the sized class takes in per vCPU, sustained.
    broker_mb_s_per_vcpu: float = 0.0
    # What one broker takes in at the sized peak.
    broker_share_mb_s: float = 0.0
    # How many times a byte taken in is written across the cluster.
    broker_copies: float = 1.0
    # The most brokers AWS gives one KRaft cluster before a quota increase.
    broker_quota: int = 0
    # GiB of volume a GiB of pod memory needs, 0 where the volume holds the parts.
    clickhouse_volume_ram_multiple: float = 0.0
    retention_hours: float = 0.0
    # The two components retention_hours sums -- carried separately so
    # build_values can emit them the way the chart adds them itself, rather
    # than double-counting archiver_lag_hours if a deploy-repo overlay ever
    # sets kafka.retention.archiverLagH on its own.
    consumer_downtime_hours: float = 0.0
    archiver_lag_hours: float = 0.0
    retention_ms: int = 0
    retention_bytes: int = 0
    message_chain_bytes: int = 0
    clickhouse_compressed_gib: float = 0.0
    clickhouse_frequent_gib: float = 0.0
    clickhouse_ram_long_band_gib: float = 0.0
    clickhouse_memory_ratio: float = 0.8
    # The share of a node's instance store the ClickHouse cache may fill, and the
    # CPU every node's DaemonSets request -- sizing.yaml's
    # clickhouse.instance_store_cache_share and floors.daemonset_cpu_millicores.
    instance_store_cache_share: float = 1.0
    daemonset_cpu_m: int = 0
    # What a node's memory loses before a pod sees it -- sizing.yaml's
    # floors.daemonset_memory_mib, node_memory_overhead_fraction and node_max_pods.
    daemonset_memory_mib: int = 0
    node_memory_overhead: float = 0.0
    node_max_pods: dict[int, int] = field(default_factory=dict)
    keeper_parts_per_s: float = 0.0
    # What a quiet root volume asks of the instance -- not what gp3's own free
    # minimum provisions it at. See sizing.yaml's floors.root_volume_demand_*
    # and _resolve_volumes.
    root_volume_demand_mib_s: float = 0.0
    root_volume_demand_iops: int = 0
    # vCPU a shared pool's own workloads request, keyed by use case -- the
    # demand build_pool_classes sizes a pool from when no Node carries it.
    pool_vcpu: dict[str, float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    used: list[Ratio] = field(default_factory=list)
    overridden: list[Override] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)


@dataclass(slots=True)
class Override:
    """One value the deployer replaced, and what the ratios had derived for it."""

    use_case: str
    what: str
    derived: str
    applied: str


def _ceil_to_multiple(value: int, multiple: int) -> int:
    """Round up to a whole multiple, which is what keeps RF3 even across AZs."""
    return max(multiple, math.ceil(value / multiple) * multiple)


def _brokers_for(least: int, step: int, *shares: tuple[float, float]) -> int:
    """The fewest brokers, in whole zones, with no broker past a CPU, write or disk limit.

    Args:
        least: The fewest brokers the cluster may have.
        step: The zone count, which the answer is a multiple of.
        shares: Each thing the brokers split, as (the cluster's total, the most
            one broker carries).

    Returns:
        The broker count.
    """
    needed = [math.ceil(total / most) for total, most in shares]
    return _ceil_to_multiple(max(least, *needed), step)


def _partitions_for(wanted: int, brokers: int, step: int, quota: int) -> int:
    """The partition count, a multiple of the brokers that never falls as brokers are added."""
    for count in range(step, min(brokers, quota) + 1, step):
        wanted = _ceil_to_multiple(wanted, count)
    return _ceil_to_multiple(wanted, brokers)


def _whole_or_zero(tree: object, *path: str) -> int:
    """A whole number out of a previous resolve, 0 where it holds none."""
    raw = _scalar(tree, *path)
    return int(float(raw)) if raw else 0


@dataclass(frozen=True, slots=True)
class BrokerLog:
    """What a broker's volume is sized from.

    Attributes:
        hours: How long the topics keep a batch.
        wire_share: Compressed MB on the volume per MB ingested, copies included.
        replicas: How many brokers hold each batch.
        disk_headroom: The share of the volume the log may fill.
    """

    hours: float
    wire_share: float
    replicas: float
    disk_headroom: float

    def held_gib(self, avg_mb_s: float) -> float:
        """Return the GiB the cluster's volumes need for a daily average rate."""
        return (
            self.hours
            * avg_mb_s
            * self.wire_share
            * SECONDS_PER_HOUR
            * self.replicas
            / self.disk_headroom
            * BYTES_PER_MB
            / BYTES_PER_GIB
        )

    def carried_mb_s(self, cluster_gib: float) -> float:
        """Return the daily average rate the cluster's volumes hold."""
        held_mb = cluster_gib * BYTES_PER_GIB * self.disk_headroom / BYTES_PER_MB
        seconds = self.hours * SECONDS_PER_HOUR
        return held_mb / self.replicas / self.wire_share / seconds


def _msk_volume_finding(gib: int, max_gib: float, way_out: str) -> Finding:
    """A9 for an MSK broker's volume."""
    return Finding(
        "A9",
        "msk-broker",
        f"{gib:,} GiB a broker is above the {max_gib:,.0f} GiB MSK holds, and {way_out}",
        True,
    )


def _clickhouse_vcpu_per_mb_s(
    take: Callable[..., float], focus: str, headroom: float, replicas: int
) -> float:
    """Return the vCPU a ClickHouse replica needs for each MB/s, its queries included."""
    ingest = 1 / take("clickhouse", "ingest_mb_s_per_vcpu")
    queries = take("focus", focus, "queries_per_second") * take(
        "clickhouse", "query_to_ingest_vcpu"
    )
    return ingest + queries * ingest * (1 + headroom) / replicas


def size_core(
    sizing: dict[str, object], dial: Dial, previous: dict[str, object] | None = None
) -> Core:
    """Derive every target-agnostic number from the ratios and the two dials.

    Args:
        sizing: The parsed sizing SSoT.
        dial: The deployment dial.
        previous: The last resolve's resolved.yaml, whose sizes are floors because
            a running cluster can't lose them.

    Returns:
        The core requirement, carrying the ratios it used so the report can cite
        each number's source and confidence.

    Raises:
        AboveCapError: The estimate is above the generator cap or the provider
            ceiling, so the resolver refuses rather than extrapolating.
        ResolveError: A ratio the derivation needs is missing.
    """
    if dial.tier != SCALE_TIER:
        raise ResolveError(TIER_REFUSAL.format(tier=dial.tier))

    used: list[Ratio] = []
    overridden: list[Override] = []

    nodes: dict[str, Node] = {}
    notes: list[str] = []
    found: list[Finding] = []

    def take(*path: str) -> float:
        ratio = _ratio(sizing, *path)
        used.append(ratio)
        return ratio.number

    def settle(use_case: str, what: str, derived: int, say: bool = True) -> int:
        """The deployer's figure, else the derived one, and never under the live one."""
        held = _live(previous, dial, use_case, what)
        raw = dial.overrides.get(use_case, {}).get(what)
        if raw is None:
            return _hold(notes if say else [], use_case, what, derived, held)
        applied = _whole(use_case, what, raw)
        if (use_case, what) == ("clickhouse", "memory"):
            # Its pod was given the whole node, which is more than the data needed.
            held = max(held, _live(previous, dial, use_case, "pod_memory"))
        _refuse_under_live(use_case, what, applied, held)
        overridden.append(Override(use_case, what, str(derived), str(applied)))
        return applied

    if not _same_cluster(previous, dial, "cloud_token"):
        previous = None

    focus = dial.focus
    if _at(sizing, "focus", focus) is None:
        raise ResolveError(
            f"sizing.focus {focus!r} is not a level sizing.yaml declares"
        )
    headroom = take("focus", focus, "headroom")

    provider = dial.kafka_provider
    cap = take("ceilings", "generator_cap")
    professional_services = str(
        _at(sizing, "ceilings", "professional_services_message") or ""
    )

    peak_factor = (
        dial.peak_factor
        if dial.peak_factor is not None
        else take("event", "peak_factor")
    )
    estimated = dial.ingest_gb_per_day is not None

    if estimated:
        gb_per_day = float(dial.ingest_gb_per_day)
        if gb_per_day > cap:
            raise AboveCapError(
                f"{gb_per_day:,.0f} GB/day is above the {cap:,.0f} GB/day the generator "
                f"sizes. {professional_services}"
            )
    else:
        # No estimate means the tyre-kick floor, never a throughput band. What it
        # happens to carry is reported below, never targeted.
        gb_per_day = 0.0

    avg_mb_s = gb_per_day * BYTES_PER_GB / SECONDS_PER_DAY / BYTES_PER_MB
    peak_mb_s = avg_mb_s * peak_factor

    # A transform writes the share it rewrites a second time, enriched, onto <source>_load.
    copies = 1.0
    # The loader reads <source>_load alone where there is one, so ClickHouse stores one copy.
    stored_share = 1.0
    if dial.transformed_share:
        growth = take("event", "enrichment_growth_factor")
        copies += dial.transformed_share * growth
        stored_share += dial.transformed_share * (growth - 1)
    ch_gb_per_day = gb_per_day * stored_share
    ch_avg_mb_s = avg_mb_s * stored_share
    # Producers compress each batch and the broker stores it as it came, so brokers
    # are sized on those bytes and never on the JSON inside them.
    wire_share = copies / take("event", "kafka_wire_compression")
    broker_peak_mb_s = peak_mb_s * wire_share
    required_mb_s = broker_peak_mb_s * (1 + headroom)

    if not math.isfinite(required_mb_s):
        raise ResolveError("sizing.peak_factor is too large to size from")

    in_cluster_gb_per_day = take("ceilings", "clickhouse_in_cluster_gb_per_day")
    if gb_per_day > in_cluster_gb_per_day and not dial.clickhouse_external:
        raise AboveCapError(
            f"{gb_per_day:,.0f} GB/day is above the {in_cluster_gb_per_day:,.0f} GB/day one "
            "in-cluster ClickHouse shard is sized for. Use ClickHouse Cloud (clickhouse.mode: "
            "external)."
        )

    if provider in SAAS_KAFKA_PROVIDERS:
        notes.append(
            _buy_from_service(
                sizing, used, dial, required_mb_s, gb_per_day, professional_services
            )
        )
        if provider == "redpanda-cloud" and dial.kafka_tier != REDPANDA_DEFAULT_TIER:
            found.append(
                Finding(
                    "A11",
                    "kafka-broker",
                    f"kafka.redpanda_tier is {dial.kafka_tier}, and this repo builds "
                    f"{REDPANDA_DEFAULT_TIER} clusters alone: tofu refuses the rest at plan. "
                    "Create the cluster in Redpanda's console and size it from this report",
                    False,
                )
            )

    floor_brokers = int(take("floors", "kafka_brokers"))
    floor_broker_vcpu = int(take("floors", "kafka_broker_vcpu"))
    floor_broker_ram = int(take("floors", "kafka_broker_ram_gib"))
    # Every use case carries a mandatory gp3 root volume nothing here ever
    # sizes from a workload -- see _resolve_volumes for why its DEMAND is this
    # small, honest guess rather than gp3's own free minimum.
    root_volume_demand_mib_s = take("floors", "root_volume_demand_mib_s")
    root_volume_demand_iops = int(take("floors", "root_volume_demand_iops"))
    # network.az_count feeds the broker-count multiple as well as the
    # catalogue's own zone slice (see fetch_live/fetch_fixtures): a deployment
    # spanning 4-6 AZs gets a cluster that spreads one-per-zone, rather than
    # always rounding to a multiple of 3 whatever the dial's az_count says.
    broker_count_multiple = max(floor_brokers, dial.az_count)
    least_brokers = broker_count_multiple
    broker_quota = int(take("ceilings", "msk_brokers_per_cluster"))
    if provider in MSK_PROVIDERS:
        # MSK takes a multiple of its zones, so two zones start at 4 brokers.
        broker_count_multiple = dial.az_count
        least_brokers = _ceil_to_multiple(floor_brokers, dial.az_count)

    # --- Kafka retention -----------------------------------------------------
    # Two components, carried SEPARATELY into the values overlay, because the
    # kafka chart adds them itself (assumedConsumerDowntimeH + archiverLagH).
    consumer_downtime_hours = take("retention", "assumed_consumer_downtime_hours")
    archiver_lag_hours = (
        dial.archiver_lag_hours if dial.archiver_lag_hours is not None else 0.0
    )
    if dial.managed_retention_hours is not None:
        # A managed Kafka's topics keep what the dial says, so its disk is sized for that.
        consumer_downtime_hours = dial.managed_retention_hours
        archiver_lag_hours = 0.0
    retention_hours = consumer_downtime_hours + archiver_lag_hours

    # --- Kafka brokers -------------------------------------------------------
    rf_disk = (
        3.0
        if provider in SAAS_KAFKA_PROVIDERS
        else take("kafka", provider, "replication_disk_factor")
    )
    # A broker writes what it leads and what it follows, so RF3 is three writes a byte.
    cluster_write_mib_s = (
        broker_peak_mb_s * rf_disk * (1 + headroom) * BYTES_PER_MB / BYTES_PER_MIB
    )
    we_size_the_disk = provider not in ("msk-express", *SAAS_KAFKA_PROVIDERS)
    cluster_disk_gib = 0.0
    if we_size_the_disk:
        broker_log = BrokerLog(
            retention_hours,
            wire_share,
            rf_disk,
            take("kafka", provider, "disk_headroom"),
        )
        # From the daily volume, not the peak: a retention window of a day or more
        # spans the whole daily curve, so the peak would count the evening twice.
        cluster_disk_gib = broker_log.held_gib(avg_mb_s)

    if provider in SAAS_KAFKA_PROVIDERS:
        # Confluent Cloud and Redpanda Cloud sell throughput, not instances, so
        # only partitions and what to buy are ours to derive.
        mb_s_per_vcpu = 0.0
        vcpu_cap = 0
        brokers = least_brokers
        broker_vcpu = 0
    else:
        if provider == "msk-express":
            notes.append(
                "MSK Express manages broker memory and storage, so only the broker count and "
                "size are ours to derive -- sizing.yaml records both formulas as provider-managed."
            )
        mb_s_per_vcpu = take("kafka", provider, "mb_s_per_vcpu")
        # A broker grows to this size first, and only then does the cluster add brokers.
        vcpu_cap = int(take("kafka", provider, "scale_out_above_vcpu"))
        cpu_by_hand = dial.overrides.get("kafka-broker", {}).get("cpu")
        if cpu_by_hand is not None:
            vcpu_cap = _whole("kafka-broker", "cpu", cpu_by_hand)

        total_broker_vcpu = max(
            least_brokers * floor_broker_vcpu, math.ceil(required_mb_s / mb_s_per_vcpu)
        )
        shares = [(total_broker_vcpu, vcpu_cap)]
        if we_size_the_disk:
            volume_max_gib = take("kafka", provider, "volume_max_gib")
            shares += [
                (cluster_write_mib_s, take("kafka", provider, "volume_max_mib_s")),
                (cluster_disk_gib, volume_max_gib),
            ]
        brokers = settle(
            "kafka-broker",
            "replicas",
            _brokers_for(least_brokers, broker_count_multiple, *shares),
        )
        if brokers < floor_brokers:
            raise ResolveError(
                f"sizing.overrides.kafka-broker.replicas: {brokers} can't hold the "
                f"{floor_brokers} copies the {SCALE_TIER} profile keeps of every topic"
            )
        if provider in MSK_PROVIDERS and brokers % dial.az_count:
            raise ResolveError(
                "sizing.overrides.kafka-broker.replicas: MSK takes a multiple of its "
                f"{dial.az_count} zones, got {brokers}"
            )
        if provider in MSK_PROVIDERS and brokers > broker_quota:
            found.append(
                Finding(
                    "A12",
                    "msk-broker",
                    f"{brokers} brokers is above the {broker_quota} AWS gives a KRaft cluster "
                    "until you raise `Brokers per cluster` in Service Quotas",
                    False,
                )
            )
        broker_vcpu = settle(
            "kafka-broker",
            "cpu",
            max(floor_broker_vcpu, math.ceil(total_broker_vcpu / brokers)),
        )
    broker_write_mb_s = broker_peak_mb_s * rf_disk / brokers

    # Partitions come BEFORE broker memory, because Redpanda's RAM formula counts
    # partition replicas and a JVM broker's does not.
    consumer_ceiling, consumer_source = CHART_DEFAULTS["consumer_ceiling"]
    min_per_broker, per_broker_source = CHART_DEFAULTS["min_partitions_per_broker"]
    usable_fraction, usable_source = CHART_DEFAULTS["usable_fraction"]
    if _at(sizing, "kafka", provider, "per_partition_mb_s_cap") is not None:
        per_partition_cap = take("kafka", provider, "per_partition_mb_s_cap")
        cap_source = f"sizing.kafka.{provider}.per_partition_mb_s_cap"
    else:
        per_partition_cap, cap_source = CHART_DEFAULTS["per_partition_cap_mb_s"]
    default_partitions = int(take("partitions", "default_count"))

    terms = [consumer_ceiling, brokers * min_per_broker, default_partitions]
    if per_partition_cap:
        # On the unpacked rate, because the consumer that owns the partition unpacks it.
        terms.append(math.ceil(peak_mb_s / per_partition_cap))
    partitions = _ceil_to_multiple(
        max(
            _partitions_for(max(terms), brokers, broker_count_multiple, broker_quota),
            _whole_or_zero(previous, "locked", "partition_count"),
        ),
        brokers,
    )
    partitions_per_broker = max(1, math.ceil(partitions * rf_disk / brokers))

    if provider == "strimzi":
        heap_gb = take("kafka", provider, "heap_gb")
        page_cache_s = take("kafka", provider, "page_cache_seconds")
        broker_ram = max(
            floor_broker_ram,
            math.ceil(heap_gb + broker_write_mb_s * page_cache_s / 1024),
        )
    elif provider == "redpanda":
        # Redpanda bypasses the page cache and carries per-replica state instead,
        # so its memory grows with PARTITIONS as well as with cores.
        ram_per_core = take("kafka", provider, "ram_gb_per_core")
        ram_mb_per_replica = take("kafka", provider, "ram_mb_per_partition_replica")
        broker_ram = max(
            floor_broker_ram,
            math.ceil(
                broker_vcpu * ram_per_core
                + partitions_per_broker * ram_mb_per_replica / 1024
            ),
        )
    else:
        broker_ram = 0
    if broker_ram:
        broker_ram = settle("kafka-broker", "memory", broker_ram)

    broker_disk_gib = 0
    if we_size_the_disk:
        needed_gib = max(
            CHART_DEFAULTS["kafka_broker_disk_gib"][0],
            math.ceil(cluster_disk_gib / brokers),
        )
        wanted_gib, reason = needed_gib, ""
        live_brokers = _live(previous, dial, "kafka-broker", "replicas")
        live_partitions = _whole_or_zero(previous, "locked", "partition_count")
        if provider == "msk-standard" and 0 < live_brokers < brokers:
            wanted_gib = min(
                int(volume_max_gib), math.ceil(cluster_disk_gib / live_brokers)
            )
            reason = (
                f"the {live_brokers} live brokers hold every partition until you reassign "
                "some to the new ones"
            )
        elif (
            provider not in MANAGED_PROVIDERS
            and live_brokers
            and partitions > live_partitions
        ):
            live_share = max(1, math.ceil(live_partitions * rf_disk / live_brokers))
            live_disk = _live(previous, dial, "kafka-broker", "disk_gb")
            wanted_gib = math.ceil(live_disk * partitions_per_broker / live_share)
            reason = "adding partitions doesn't lower the bytes each one keeps"
        if wanted_gib > needed_gib and "disk_gb" not in dial.overrides.get(
            "kafka-broker", {}
        ):
            notes.append(
                f"kafka-broker disk_gb is {wanted_gib:,} where the data needs {needed_gib:,}, so "
                f"{reason}."
            )
        broker_disk_gib = settle("kafka-broker", "disk_gb", max(needed_gib, wanted_gib))
        if reason and broker_disk_gib < wanted_gib:
            notes.append(
                f"kafka-broker disk_gb is set to {broker_disk_gib:,}, and it takes "
                f"{wanted_gib:,} to keep what each partition holds now, because {reason}."
            )
        if provider in MSK_PROVIDERS and broker_disk_gib > volume_max_gib:
            fits = _brokers_for(
                least_brokers,
                broker_count_multiple,
                (brokers * broker_disk_gib, volume_max_gib),
            )
            found.append(
                _msk_volume_finding(
                    broker_disk_gib,
                    volume_max_gib,
                    f"{fits} brokers would fit it: set "
                    f"sizing.overrides.kafka-broker.replicas to {fits} and take out any disk_gb",
                )
            )

    # No EC2 (or equivalent) instance exists for a fully vendor-managed body,
    # so there is no broker Node to size -- run_resolve never asks a cloud's
    # shape entries for kafka-broker either, and build_tfvars emits no pool.
    if provider not in SAAS_KAFKA_PROVIDERS:
        nodes["kafka-broker"] = Node(
            use_case="kafka-broker",
            count=brokers,
            vcpu=broker_vcpu,
            ram_gib=broker_ram,
            disk_gib=broker_disk_gib,
            iops=0,
            throughput_mib_s=math.ceil(cluster_write_mib_s / brokers),
            why=(
                f"{required_mb_s:,.0f} MB/s of compressed batches required at {peak_factor:g}x peak and {headroom:.0%} "
                f"headroom, over {mb_s_per_vcpu:g} MB/s per vCPU, up to {vcpu_cap} vCPU a broker"
            ),
            whole_cores=provider == "redpanda",
        )

    if provider == "msk-standard":
        notes.append(
            "MSK Standard runs Apache Kafka on EBS, so broker throughput and disk take strimzi's "
            "AWS-benchmarked figures. MSK sets the broker memory, and the resolver sizes the volume."
        )

    # --- KRaft controllers ---------------------------------------------------
    if provider in MSK_PROVIDERS:
        notes.append(
            "MSK runs its own metadata quorum; no controller pool is ours to size."
        )
    elif provider in SAAS_KAFKA_PROVIDERS:
        notes.append(
            f"{provider} runs its own metadata quorum; no controller pool is ours to size."
        )
    elif provider == "redpanda":
        notes.append("Redpanda runs its own quorum on its brokers.")
    elif dial.controller_pool != "separate":
        # Combined mode runs the quorum on the brokers, so there are no
        # controller pods for a controller node to carry.
        notes.append(
            "kafka.controller_pool is combined, so the quorum runs on the brokers themselves; no "
            "controller node or pool is sized."
        )
    else:
        live_controllers = _live(previous, dial, "kraft-controller", "replicas")
        controllers = settle(
            "kraft-controller",
            "replicas",
            int(take("floors", "kraft_controllers")),
        )
        if live_controllers and controllers != live_controllers:
            raise ResolveError(
                f"sizing.overrides.kraft-controller.replicas: {live_controllers} controllers run "
                f"now, and Strimzi can't make them {controllers}"
            )
        nodes["kraft-controller"] = Node(
            use_case="kraft-controller",
            count=controllers,
            vcpu=settle(
                "kraft-controller", "cpu", int(take("kraft_controller", "vcpu_floor"))
            ),
            ram_gib=settle(
                "kraft-controller",
                "memory",
                int(take("kraft_controller", "ram_gib_floor")),
            ),
            disk_gib=settle(
                "kraft-controller",
                "disk_gb",
                int(take("kraft_controller", "disk_gib_floor")),
            ),
            iops=0,
            throughput_mib_s=0,
            why="sized by PARTITION COUNT, not throughput -- the floor holds until partitions grow",
        )

    # --- ClickHouse ----------------------------------------------------------
    compression = (
        dial.compression_ratio
        if dial.compression_ratio is not None
        else take("compression", "wire_to_disk_default")
    )
    ttl_days = dial.retention_ttl_days if dial.retention_ttl_days is not None else 90.0
    if ttl_days <= 0:
        ttl_days = 365.0
        notes.append(
            "retention.default_ttl_days is 0, so nothing expires and the data grows for good. "
            "ClickHouse is sized for its first year."
        )
    hunt_days = (
        dial.hunt_window_days
        if dial.hunt_window_days is not None
        else take("clickhouse", "hunt_window_days")
    )
    gib_per_gb = BYTES_PER_GB / BYTES_PER_GIB
    compressed_gib = ch_gb_per_day / compression * ttl_days * gib_per_gb
    frequent_gib = ch_gb_per_day / compression * hunt_days * gib_per_gb

    # RAM sizes from the FREQUENT-ACCESS band over the hunt window, because DFE's
    # hunts run over recent data. The long-retention band over the whole dataset
    # is printed beside it (sizing/README.md, "Reading the ratios").
    frequent_ratio = take("clickhouse", "ram_to_compressed_frequent_access_max")
    long_ratio = take("clickhouse", "ram_to_compressed_long_retention_min")
    memory_usable = take("clickhouse", "server_memory_usage_to_ram_ratio")
    ch_replicas = settle(
        "clickhouse",
        "replicas",
        int(take("floors", "clickhouse_replicas")),
    )
    floor_ch_ram = int(take("floors", "clickhouse_ram_gib"))
    floor_ch_vcpu = int(take("floors", "clickhouse_vcpu"))

    ram_long_band = compressed_gib / long_ratio

    # Every replica writes or fetches and merges each part, so only queries divide
    # between replicas.
    vcpu_per_mb_s = 1 / take("clickhouse", "ingest_mb_s_per_vcpu")
    queries_per_s = take("focus", focus, "queries_per_second")
    notes.append(
        f"ClickHouse is sized for {queries_per_s:g} queries a second. That load is our "
        f"assumption for {focus} focus, not a measurement."
    )
    # Ingest at the average, because Kafka holds what a peak leaves behind.
    ch_vcpu_per_mb_s = _clickhouse_vcpu_per_mb_s(take, focus, headroom, ch_replicas)
    ch_vcpu = settle(
        "clickhouse",
        "cpu",
        max(floor_ch_vcpu, math.ceil(ch_avg_mb_s * ch_vcpu_per_mb_s)),
    )
    ch_ram = settle(
        "clickhouse",
        "memory",
        max(
            floor_ch_ram,
            math.ceil(frequent_gib / frequent_ratio / memory_usable),
            math.ceil(ch_vcpu * take("clickhouse", "ram_gib_per_vcpu_general")),
        ),
    )
    shard_vcpu = int(take("ceilings", "clickhouse_shard_vcpu"))
    if ch_vcpu > shard_vcpu and not dial.clickhouse_external:
        raise AboveCapError(
            f"{gb_per_day:,.0f} GB/day needs {ch_vcpu} vCPU in every ClickHouse replica, and the "
            f"largest machine has {shard_vcpu}. DFE runs ClickHouse as one shard, so more "
            "machines don't help. Use ClickHouse Cloud (clickhouse.mode: external). "
            f"{professional_services}"
        )
    if ch_vcpu > int(take("ceilings", "clickhouse_shard_proven_vcpu")):
        notes.append(
            f"{ch_vcpu} vCPU a ClickHouse replica is past every published run we found. Load "
            "test it before you depend on it."
        )

    instance_store_cache_share = take("clickhouse", "instance_store_cache_share")
    daemonset_cpu_m = int(take("floors", "daemonset_cpu_millicores"))
    daemonset_memory_mib = int(take("floors", "daemonset_memory_mib"))
    node_memory_overhead = take("floors", "node_memory_overhead_fraction")
    node_max_pods = _max_pods(take)

    ch_headroom = take("clickhouse", "disk_headroom")
    in_object_store = dial.storage_model == "cached-object" or (
        dial.storage_model == "auto" and dial.cloud != "onprem"
    )
    ch_volume_ram_multiple = 0.0
    if in_object_store:
        # With the parts in the bucket, the volume holds their metadata and what a
        # large query or merge spills.
        ch_volume_ram_multiple = take("clickhouse", "object_store_volume_ram_multiple")
        ch_held_gib = ch_ram * ch_volume_ram_multiple
        if dial.cloud == "onprem":
            # No instance store, so the cache takes the chart's share of the volume.
            cache_share = CHART_DEFAULTS["clickhouse_cache_share"][0]
            ch_held_gib = max(
                frequent_gib / cache_share, ch_held_gib / (1 - cache_share)
            )
        ch_write_mib_s = 0
    else:
        ch_held_gib = compressed_gib / ch_headroom
        ch_write_mib_s = math.ceil(
            ch_avg_mb_s
            / compression
            * take("clickhouse", "merge_write_amplification")
            * (1 + headroom)
            * BYTES_PER_MB
            / BYTES_PER_MIB
        )
    ch_disk_gib = settle(
        "clickhouse",
        "disk_gb",
        max(CHART_DEFAULTS["clickhouse_disk_gib"][0], math.ceil(ch_held_gib)),
        # On a cloud the chosen node settles it, in _fit_clickhouse_volume.
        say=not in_object_store or dial.cloud == "onprem",
    )
    if (
        dial.cloud == "onprem"
        and not in_object_store
        and not dial.clickhouse_external
        and ch_disk_gib > GP3_MAX_GIB
    ):
        found.append(
            Finding(
                "A13",
                "clickhouse",
                f"{ch_disk_gib:,} GiB a replica is more than most volumes hold. Set "
                "sizing.storage_model to cached-object to keep the parts in a bucket",
                False,
            )
        )
    if dial.cloud == "onprem" and dial.storage_model == "auto":
        notes.append(
            "sizing.storage_model is auto, so each ClickHouse volume is sized to hold all the "
            "data. With an object store, set it to cached-object for a cache-sized volume."
        )
    if dial.clickhouse_external:
        notes.append(
            _external_clickhouse_note(sizing, used, focus, ch_avg_mb_s, vcpu_per_mb_s)
        )
    else:
        nodes["clickhouse"] = Node(
            use_case="clickhouse",
            count=ch_replicas,
            vcpu=ch_vcpu,
            ram_gib=ch_ram,
            disk_gib=ch_disk_gib,
            iops=0,
            throughput_mib_s=ch_write_mib_s,
            why=(
                f"{ch_avg_mb_s:,.0f} MB/s on average written by every replica, queries shared by {ch_replicas}, "
                f"RAM for a {hunt_days:g}-day hunt window"
            ),
        )
    if estimated and not dial.clickhouse_external:
        where = (
            f"the bucket, which holds a copy a replica, {compressed_gib * ch_replicas:,.0f} GiB "
            "in all"
            if in_object_store
            else "each replica's own volume"
        )
        notes.append(
            f"One shard, {ch_replicas} replicas: {compressed_gib:,.0f} GiB compressed over "
            f"{ttl_days:g} days at {compression:g}:1, in {where}. ClickHouse's own guide would "
            f"give a replica that reads all of it often {ram_long_band:,.0f} GiB of RAM."
        )

    # --- Keeper --------------------------------------------------------------
    flush_bytes = take("keeper", "loader_flush_bytes")
    raft_appends_per_part = take("keeper", "raft_appends_per_part")
    keeper_idle_iops = int(take("floors", "keeper_idle_iops"))
    parts_per_s = (ch_avg_mb_s * BYTES_PER_MB / flush_bytes) if flush_bytes else 0.0
    # IOPS tracks the resolved ingest, not a flat target: parts a second times
    # the measured appends a part, floored at what an idle Keeper still asks
    # for (keeper_idle_iops) so a no-estimate deployment resolves to a real,
    # small demand rather than a formula-derived zero.
    keeper_iops = max(keeper_idle_iops, math.ceil(parts_per_s * raft_appends_per_part))
    if not dial.clickhouse_external:
        nodes["keeper"] = Node(
            use_case="keeper",
            count=settle(
                "keeper",
                "replicas",
                int(take("floors", "keeper_replicas")),
            ),
            vcpu=1,
            ram_gib=settle("keeper", "memory", int(take("floors", "keeper_ram_gib"))),
            disk_gib=settle(
                "keeper",
                "disk_gb",
                max(20, math.ceil(keeper_iops / GP3_IOPS_PER_GIB)),
            ),
            iops=keeper_iops,
            throughput_mib_s=0,
            # Keeper fsyncs every Raft append and appends track PARTS CREATED, so
            # the loader's flush size and Keeper's storage profile are one decision.
            why=(
                f"{parts_per_s:,.1f} parts a second at a {flush_bytes / 1024 / 1024:g} MiB loader flush, "
                f"{raft_appends_per_part:g} Keeper packets a part, each taken as one synced write -- {keeper_iops:,} IOPS, floored at "
                f"{keeper_idle_iops:,} idle; capacity is irrelevant and IOPS is everything"
            ),
        )

    # --- The general pool ----------------------------------------------------
    # No Node carries it, so its demand is the default app set at its replica
    # floor plus what the data costs it, never its one floor-size node.
    app_deployments, apps_source = CHART_DEFAULTS["app_deployments"]
    app_replicas, replicas_source = CHART_DEFAULTS["app_replicas"]
    app_vcpu, vcpu_source = CHART_DEFAULTS["app_vcpu_request"]
    data_vcpu = peak_mb_s * (
        take("apps", "vcpu_per_mb_s")
        + (dial.transformed_share or 0.0) * take("apps", "transform_vcpu_per_mb_s")
    )
    general_vcpu = (app_deployments * app_replicas * app_vcpu + data_vcpu) * (
        1 + headroom
    )
    notes.append(
        f"The general pool carries {app_deployments} app deployments [{apps_source}] x "
        f"{app_replicas} replicas [{replicas_source}] x {app_vcpu:g} vCPU [{vcpu_source}], and "
        f"{data_vcpu:,.0f} vCPU for the data at peak, plus {headroom:.0%} headroom: "
        f"{general_vcpu:,.1f} vCPU."
    )

    # --- Retention -----------------------------------------------------------
    retention_ms = int(retention_hours * 3600 * 1000)
    retention_bytes = (
        int(broker_disk_gib * BYTES_PER_GIB * usable_fraction / partitions_per_broker)
        if broker_disk_gib
        else 0
    )
    message_chain_bytes = (
        dial.message_max_bytes
        if provider in MANAGED_PROVIDERS and dial.message_max_bytes
        else int(take("event", "message_chain_bytes"))
    )

    # What the floor happens to carry, reported and never targeted.
    carried: dict[str, float] = {}
    if mb_s_per_vcpu:
        broker_mb_s = brokers * broker_vcpu * mb_s_per_vcpu
        carried["the brokers' CPU"] = (
            broker_mb_s / (1 + headroom) / peak_factor / wire_share
        )
    if broker_disk_gib:
        carried["the brokers' volumes"] = broker_log.carried_mb_s(
            brokers * broker_disk_gib
        )
    if not dial.clickhouse_external:
        mb_s_per_gib = (
            compression / gib_per_gb * BYTES_PER_GB / BYTES_PER_MB / SECONDS_PER_DAY
        ) / stored_share
        carried["ClickHouse's CPU"] = ch_vcpu / ch_vcpu_per_mb_s / stored_share
        if hunt_days:
            hunt_gib = ch_ram * memory_usable * frequent_ratio
            carried["ClickHouse's memory"] = hunt_gib * mb_s_per_gib / hunt_days
        if not in_object_store:
            carried["ClickHouse's volumes"] = (
                ch_disk_gib * ch_headroom * mb_s_per_gib / ttl_days
            )
    carried_by = min(carried, key=carried.__getitem__, default="")
    carried_mb_s = carried.get(carried_by, 0.0)

    core = Core(
        tier=dial.tier,
        focus=focus,
        headroom=headroom,
        estimated=estimated,
        ingest_gb_per_day=gb_per_day,
        avg_mb_s=avg_mb_s,
        peak_mb_s=peak_mb_s,
        peak_factor=peak_factor,
        required_mb_s=required_mb_s,
        carried_mb_s=carried_mb_s,
        nodes=nodes,
        partitions=partitions,
        retention_hours=retention_hours,
        consumer_downtime_hours=consumer_downtime_hours,
        archiver_lag_hours=archiver_lag_hours,
        retention_ms=retention_ms,
        retention_bytes=retention_bytes,
        message_chain_bytes=message_chain_bytes,
        clickhouse_compressed_gib=compressed_gib,
        clickhouse_frequent_gib=frequent_gib,
        clickhouse_ram_long_band_gib=ram_long_band,
        clickhouse_memory_ratio=memory_usable,
        instance_store_cache_share=instance_store_cache_share,
        daemonset_cpu_m=daemonset_cpu_m,
        daemonset_memory_mib=daemonset_memory_mib,
        node_memory_overhead=node_memory_overhead,
        node_max_pods=node_max_pods,
        keeper_parts_per_s=parts_per_s,
        root_volume_demand_mib_s=root_volume_demand_mib_s,
        root_volume_demand_iops=root_volume_demand_iops,
        pool_vcpu={"general": general_vcpu},
        broker_mb_s_per_vcpu=mb_s_per_vcpu,
        broker_share_mb_s=broker_peak_mb_s / brokers,
        broker_copies=rf_disk,
        broker_quota=broker_quota,
        clickhouse_volume_ram_multiple=ch_volume_ram_multiple,
        findings=found,
        notes=notes,
        used=used,
        overridden=overridden,
    )
    if not estimated:
        core.notes.insert(
            0,
            "NO ESTIMATE: the tyre-kick floor applies -- 3 brokers, 3 ClickHouse replicas plus "
            "Keeper at economy. "
            + (
                f"It carries about {carried_mb_s:,.1f} MB/s "
                f"({carried_mb_s * SECONDS_PER_DAY * BYTES_PER_MB / BYTES_PER_GB:,.0f} GB/day), "
                f"as much as {carried_by} can take. That is REPORTED, not targeted."
                if carried
                else "Managed services hold the brokers and ClickHouse, so theirs is the limit."
            ),
        )
    _refuse_stray_overrides(core, dial)
    core.notes.append(
        f"Partitions {partitions} = max(consumer ceiling {consumer_ceiling} [{consumer_source}], "
        f"{brokers} brokers x {min_per_broker} [{per_broker_source}], default {default_partitions}"
        + (
            f", peak / {per_partition_cap:g} MB/s a partition [{cap_source}]"
            if per_partition_cap
            else ""
        )
        + f") rounded up to a multiple of {brokers}. Retention bytes use "
        f"{usable_fraction:g} of the PVC [{usable_source}]."
    )
    return core


def _external_clickhouse_note(
    sizing: dict[str, object],
    used: list[Ratio],
    focus: str,
    avg_mb_s: float,
    vcpu_per_mb_s: float,
) -> str:
    """What to buy from ClickHouse Cloud, which splits ingest between replicas that share storage."""
    queries = _ratio(sizing, "focus", focus, "queries_per_second")
    per_query = _ratio(sizing, "clickhouse", "query_to_ingest_vcpu")
    largest = _ratio(sizing, "clickhouse", "cloud_replica_vcpu_max")
    used.append(largest)
    total = avg_mb_s * vcpu_per_mb_s * (1 + queries.number * per_query.number)
    replicas = max(3, math.ceil(total / largest.number))
    each = min(int(largest.number), max(2, 2 * math.ceil(total / replicas / 2)))
    return (
        "clickhouse.mode is external, so no ClickHouse or Keeper node is sized. On ClickHouse "
        f"Cloud start at {replicas} replicas of {each} vCPU and {each * 4} GiB, and let it scale."
    )


def _same_cluster(previous: dict[str, object] | None, dial: Dial, *fields: str) -> bool:
    """Whether the last resolve sized the cluster this dial names, going by these locks."""
    now = {
        "cloud_token": dial.cloud,
        "kafka_provider": dial.kafka_provider,
        "controller_mode": dial.controller_pool,
    }
    return previous is not None and all(
        _scalar(previous, "locked", name) in (None, now[name]) for name in fields
    )


# How build_resolved names each workload and figure under ``sized``.
_LIVE_WORKLOADS = {
    "kafka-broker": "broker",
    "msk-broker": "broker",
    "kraft-controller": "controller",
    "clickhouse": "clickhouse",
    "keeper": "keeper",
}
_LIVE_FIGURES = {
    "replicas": "replicas",
    "disk_gb": "disk_gib",
    "cpu": "vcpu",
    "memory": "memory_gib",
    "pod_memory": "pod_memory_gib",
    "iops": "volume_iops",
    "throughput_mibs": "volume_mib_s",
    "machine_vcpu": "machine_vcpu",
    "machine_gib": "machine_gib",
}
# --migrate lifts every floor but these two.
_NEVER_LIFTED = ("replicas", "disk_gb")


def _live(
    previous: dict[str, object] | None, dial: Dial, use_case: str, what: str
) -> int:
    """What the last resolve gave this workload, 0 where that was another cluster."""
    workload = _LIVE_WORKLOADS[use_case]
    locks = ["cloud_token"]
    if workload in ("broker", "controller"):
        locks.append("kafka_provider")
    if workload == "controller":
        locks.append("controller_mode")
    if not _same_cluster(previous, dial, *locks):
        return 0
    return _whole_or_zero(previous, "sized", f"{workload}_{_LIVE_FIGURES[what]}")


def _lift_floors(
    previous: dict[str, object] | None, dial: Dial
) -> dict[str, object] | None:
    """The last resolve with only the floors --migrate leaves standing."""
    sized = _at(previous, "sized")
    if not isinstance(sized, dict):
        return previous
    kept = tuple(f"_{_LIVE_FIGURES[what]}" for what in _NEVER_LIFTED)
    if dial.kafka_provider == "redpanda":
        # A live claim can't change StorageClass.
        kept += ("broker_volume_iops", "broker_volume_mib_s")
    return {**previous, "sized": {k: v for k, v in sized.items() if k.endswith(kept)}}


def _way_down(what: str) -> str:
    """Why a live figure holds, and what lets it go where anything does."""
    if what in _NEVER_LIFTED:
        return "a running cluster can't give it back"
    return "only --migrate makes a running cluster smaller"


def _hold(notes: list[str], use_case: str, what: str, derived: int, held: int) -> int:
    """The larger of what the data needs and what the cluster has, noted if it's the latter."""
    if held > derived:
        notes.append(
            f"{use_case} {what} stays at {held:,}. The data needs {derived:,}, and "
            f"{_way_down(what)}."
        )
    return max(derived, held)


def _refuse_under_live(use_case: str, what: str, applied: int, held: int) -> None:
    """Refuse an override below what the running cluster has."""
    if applied < held:
        raise ResolveError(
            f"sizing.overrides.{use_case}.{what}: {applied:,} is under the {held:,} the running "
            f"cluster was sized at, and {_way_down(what)}"
        )


def _service_ceiling(sizing: dict[str, object], provider: str, tier: str) -> float:
    """The MB/s in one tier of a managed Kafka takes."""
    path = ("kafka", provider, tier)
    if provider == "confluent-cloud":
        per_unit = _ratio(sizing, *path, "ingress_mb_s_per_ecku").number
        return per_unit * _ratio(sizing, *path, "ecku_max").number
    return _ratio(sizing, *path, "ingress_max_mb_s").number


def _buy_from_service(
    sizing: dict[str, object],
    used: list[Ratio],
    dial: Dial,
    required_mb_s: float,
    gb_per_day: float,
    professional_services: str,
) -> str:
    """What to buy from Confluent Cloud or Redpanda Cloud.

    Raises:
        AboveCapError: The tier doesn't take the sized rate, headroom included.
        ResolveError: sizing.yaml has no such tier.
    """
    provider, tier = dial.kafka_provider, dial.kafka_tier
    vendor = provider.removesuffix("-cloud")
    tiers = _at(sizing, "kafka", provider)
    if not isinstance(tiers, dict) or tier not in tiers:
        raise ResolveError(f"kafka.{vendor}_tier {tier!r} isn't a tier sizing.yaml has")
    used.extend(_ratio(sizing, "kafka", provider, tier, name) for name in tiers[tier])
    ceiling = _service_ceiling(sizing, provider, tier)
    if required_mb_s > ceiling:
        larger = [
            name
            for name in tiers
            if _service_ceiling(sizing, provider, name) >= required_mb_s
        ]
        way_out = (
            f"Set kafka.{vendor}_tier to {' or '.join(larger)}"
            if larger
            else "Use another Kafka"
        )
        raise AboveCapError(
            f"{gb_per_day:,.0f} GB/day needs {math.ceil(required_mb_s):,} MB/s of compressed batches, "
            f"headroom included, and {vendor}-{tier} takes {ceiling:,.0f}. {way_out}. "
            f"{professional_services}"
        )
    units = ""
    if provider == "confluent-cloud":
        per_unit = _ratio(sizing, "kafka", provider, tier, "ingress_mb_s_per_ecku")
        floor = _ratio(sizing, "kafka", provider, tier, "ecku_floor")
        ecku = max(int(floor.number), math.ceil(required_mb_s / per_unit.number))
        units = (
            f" Confluent sells that as eCKUs: let the cluster grow to at least {ecku}."
        )
    return (
        f"{provider} runs its own brokers, so nothing of ours holds them. It has to take "
        f"{required_mb_s:,.0f} MB/s of compressed batches in, at peak and with headroom.{units}"
    )


def _whole(use_case: str, what: str, raw: str) -> int:
    """A whole-number override above 0, refusing anything else by name."""
    try:
        value = float(raw)
    except ValueError as err:
        raise ResolveError(
            f"sizing.overrides.{use_case}.{what}: {raw!r} is not a number"
        ) from err
    if not value.is_integer() or value < 1:
        raise ResolveError(
            f"sizing.overrides.{use_case}.{what}: {raw!r} is not a whole number above 0"
        )
    return int(value)


_KEEPER_FIXED = "the chart fixes Keeper's CPU, and its volume takes gp3's free speed"
_CONTROLLER_FIXED = "a controller's volume takes gp3's free speed"
# Overrides nothing in a chart or in tofu can carry.
UNDELIVERED_OVERRIDES = {
    ("keeper", "cpu"): _KEEPER_FIXED,
    ("keeper", "iops"): _KEEPER_FIXED,
    ("keeper", "throughput_mibs"): _KEEPER_FIXED,
    ("kraft-controller", "iops"): _CONTROLLER_FIXED,
    ("kraft-controller", "throughput_mibs"): _CONTROLLER_FIXED,
    ("msk-broker", "iops"): "MSK takes a volume's throughput and sets its IOPS itself",
}


def _refuse_stray_overrides(core: Core, dial: Dial) -> None:
    """Refuse by name an override nothing acts on, as cpu is with no derived node."""
    for use_case, fields in dial.overrides.items():
        for what in fields:
            reason = UNDELIVERED_OVERRIDES.get((use_case, what))
            if reason:
                raise ResolveError(f"sizing.overrides.{use_case}.{what}: {reason}")
        node_fields = sorted(name for name in fields if name in NODE_OVERRIDES)
        node = core.nodes.get(use_case)
        if node is None and node_fields:
            raise ResolveError(
                f"sizing.overrides.{use_case}: {', '.join(node_fields)} -- this use case has no "
                "derived node to override (only kafka-broker, clickhouse, keeper and, on a "
                "separate kafka.controller_pool, kraft-controller do); instance_type, iops and "
                "throughput_mibs still apply here"
            )
        if use_case == "kafka-broker" and node is not None:
            for what, sized in (("memory", node.ram_gib), ("disk_gb", node.disk_gib)):
                if what in fields and not sized:
                    raise ResolveError(
                        f"sizing.overrides.kafka-broker.{what}: {dial.kafka_provider} sets that "
                        "itself"
                    )


# ---------------------------------------------------------------------------
# The AWS catalogue -- live or from fixtures
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class InstanceType:
    """One candidate type, with everything the selection and the assertions need."""

    name: str
    family: str
    generation: int
    modifiers: str
    size: str
    vcpu: int
    memory_gib: float
    baseline_iops: int
    baseline_throughput_mib_s: float
    maximum_iops: int
    maximum_throughput_mib_s: float
    instance_store_gb: int
    price_usd_hour: float | None = None
    physical_processor: str = ""


@dataclass(slots=True)
class Catalogue:
    """The cloud's answers, however they were fetched."""

    region: str
    azs: tuple[str, ...]
    types: dict[str, InstanceType]
    offerings: dict[str, set[str]]
    msk_families: tuple[str, ...]
    msk_prices: dict[str, float]
    unparsed: int
    seen: int
    source: str
    captured: str

    def offered_everywhere(self, name: str) -> bool:
        """Whether every AZ the VPC will use offers this type.

        AZs diverge inside one region -- us-west-2d offers 327 of 403 ARM types --
        so a type offered in three of four is a node group that cannot place.
        """
        return all(name in self.offerings.get(az, set()) for az in self.azs)


def _aws(args: list[str]) -> object:
    """Run one aws CLI call and parse its JSON, naming the call on failure."""
    try:
        done = run_aws([*args, "--output", "json"], timeout=600)
    except FileNotFoundError as err:
        raise ResolveError(
            "the aws CLI is not on PATH -- resolve from fixtures instead"
        ) from err
    if done.returncode != 0:
        tail = done.stderr.strip().splitlines()[-1:] or ["no stderr"]
        raise ResolveError(f"aws {' '.join(args[:2])} failed: {tail[0]}")
    return json.loads(done.stdout or "{}")


def _parse_name(name: str) -> tuple[str, int, str, str] | None:
    """Split a type name into family, generation, modifiers and size, or None.

    None is the fail-safe answer: the caller skips and counts it rather than
    guessing a generation. A readable name with no Graviton letter -- the a1
    family -- keeps its whole suffix as its modifiers and is excluded later by
    the family filter, so it is not a skip.
    """
    match = TYPE_NAME.match(name)
    if not match:
        return None
    suffix = match["suffix"]
    modifiers = suffix.replace("g", "", 1) if "g" in suffix else suffix
    return match["family"], int(match["generation"]), modifiers, match["size"]


def _mib_s(mb_s: object) -> float:
    """AWS's decimal MB/s in MiB/s, to two places so no fraction reads as an account id."""
    return round(float(str(mb_s or 0)) * BYTES_PER_MB / BYTES_PER_MIB, 2)


def _instance_from_api(body: dict[str, object]) -> InstanceType | None:
    """Build one InstanceType from a describe-instance-types entry."""
    name = str(body.get("InstanceType", ""))
    parsed = _parse_name(name)
    if parsed is None:
        return None
    family, generation, modifiers, size = parsed
    ebs_info = body.get("EbsInfo")
    ebs = ebs_info.get("EbsOptimizedInfo", {}) if isinstance(ebs_info, dict) else {}
    store = body.get("InstanceStorageInfo")
    return InstanceType(
        name=name,
        family=family,
        generation=generation,
        modifiers=modifiers,
        size=size,
        vcpu=int(body.get("VCpuInfo", {}).get("DefaultVCpus", 0)),
        memory_gib=float(body.get("MemoryInfo", {}).get("SizeInMiB", 0)) / 1024,
        baseline_iops=int(ebs.get("BaselineIops", 0) or 0),
        baseline_throughput_mib_s=_mib_s(ebs.get("BaselineThroughputInMBps")),
        maximum_iops=int(ebs.get("MaximumIops", 0) or 0),
        maximum_throughput_mib_s=_mib_s(ebs.get("MaximumThroughputInMBps")),
        instance_store_gb=int(store.get("TotalSizeInGB", 0) or 0)
        if isinstance(store, dict)
        else 0,
    )


def fetch_live(region: str, az_count: int | None) -> Catalogue:
    """Read the EC2, offerings and Pricing answers straight from AWS.

    Args:
        region: The AWS region to read.
        az_count: How many zones to keep, None for all, in the API's own order -- the VPC
            takes `slice(data.aws_availability_zones.available.names, 0,
            var.network.az_count)` (terraform/modules/kubernetes-cluster/aws/
            vpc.tf:15), so the resolver asserts the chosen type is offered in
            exactly those zones, in that same order, never a sorted one.
    """
    zones = _aws(
        [
            "ec2",
            "describe-availability-zones",
            "--region",
            region,
            "--filters",
            "Name=state,Values=available",
            "--query",
            "AvailabilityZones[].ZoneName",
        ]
    )
    all_azs = tuple(str(z) for z in zones)
    if az_count and len(all_azs) < az_count:
        raise ResolveError(
            f"{region} offers only {len(all_azs)} availability zones, fewer than the "
            f"{az_count} network.az_count asks for"
        )
    azs = all_azs[:az_count]

    raw = _aws(
        [
            "ec2",
            "describe-instance-types",
            "--region",
            region,
            # SINGULAR. The plural processor-info.supported-architectures is
            # rejected outright, and a rejected filter reads like an empty
            # result rather than a mistake.
            "--filters",
            "Name=processor-info.supported-architecture,Values=arm64",
        ]
    )
    types: dict[str, InstanceType] = {}
    seen = unparsed = 0
    for body in raw.get("InstanceTypes", []) if isinstance(raw, dict) else []:
        seen += 1
        built = _instance_from_api(body)
        if built is None:
            unparsed += 1
            continue
        types[built.name] = built

    offerings: dict[str, set[str]] = {}
    for az in azs:
        answer = _aws(
            [
                "ec2",
                "describe-instance-type-offerings",
                "--region",
                region,
                "--location-type",
                "availability-zone",
                "--filters",
                f"Name=location,Values={az}",
                "--query",
                "InstanceTypeOfferings[].InstanceType",
            ]
        )
        offerings[az] = (
            {str(name) for name in answer} if isinstance(answer, list) else set()
        )

    prices, processors = _fetch_ec2_prices(region)
    for name, price in prices.items():
        if name in types:
            current = types[name]
            types[name] = InstanceType(
                name=current.name,
                family=current.family,
                generation=current.generation,
                modifiers=current.modifiers,
                size=current.size,
                vcpu=current.vcpu,
                memory_gib=current.memory_gib,
                baseline_iops=current.baseline_iops,
                baseline_throughput_mib_s=current.baseline_throughput_mib_s,
                maximum_iops=current.maximum_iops,
                maximum_throughput_mib_s=current.maximum_throughput_mib_s,
                instance_store_gb=current.instance_store_gb,
                price_usd_hour=price,
                physical_processor=processors.get(name, ""),
            )

    msk_families, msk_prices = _fetch_msk_prices(region)
    return Catalogue(
        region=region,
        azs=azs,
        types=types,
        offerings=offerings,
        msk_families=msk_families,
        msk_prices=msk_prices,
        unparsed=unparsed,
        seen=seen,
        source="aws-api",
        captured=datetime.now(UTC).date().isoformat(),
    )


def _price_from_product(product: dict[str, object]) -> tuple[str, float, str] | None:
    """Pull (instance type, on-demand USD/hour, physicalProcessor) from a product."""
    attributes = product.get("product", {}).get("attributes", {})
    name = str(attributes.get("instanceType", ""))
    if not name:
        return None
    on_demand = product.get("terms", {}).get("OnDemand", {})
    for term in on_demand.values():
        for dimension in term.get("priceDimensions", {}).values():
            usd = dimension.get("pricePerUnit", {}).get("USD")
            if usd is None:
                continue
            price = float(usd)
            if price > 0:
                return name, price, str(attributes.get("physicalProcessor", ""))
    return None


def _fetch_ec2_prices(region: str) -> tuple[dict[str, float], dict[str, str]]:
    """On-demand Linux prices and the physicalProcessor that names the generation.

    The Pricing API lives in us-east-1 whatever region is being priced, and its
    physicalProcessor is the ONLY field that says `AWS Graviton5 Processor`.
    """
    raw = _aws(
        [
            "pricing",
            "get-products",
            "--region",
            "us-east-1",
            "--service-code",
            "AmazonEC2",
            "--filters",
            f"Type=TERM_MATCH,Field=regionCode,Value={region}",
            "Type=TERM_MATCH,Field=operatingSystem,Value=Linux",
            "Type=TERM_MATCH,Field=tenancy,Value=Shared",
            "Type=TERM_MATCH,Field=preInstalledSw,Value=NA",
            "Type=TERM_MATCH,Field=capacitystatus,Value=Used",
            "Type=TERM_MATCH,Field=marketoption,Value=OnDemand",
        ]
    )
    prices: dict[str, float] = {}
    processors: dict[str, str] = {}
    for blob in raw.get("PriceList", []) if isinstance(raw, dict) else []:
        product = json.loads(blob) if isinstance(blob, str) else blob
        found = _price_from_product(product)
        if found is None:
            continue
        name, price, processor = found
        prices[name] = price
        processors[name] = processor
    return prices, processors


def _fetch_msk_prices(region: str) -> tuple[tuple[str, ...], dict[str, float]]:
    """MSK broker types, which live in MSK's own computeFamily namespace."""
    raw = _aws(
        [
            "pricing",
            "get-products",
            "--region",
            "us-east-1",
            "--service-code",
            "AmazonMSK",
            "--filters",
            f"Type=TERM_MATCH,Field=regionCode,Value={region}",
        ]
    )
    prices: dict[str, float] = {}
    for blob in raw.get("PriceList", []) if isinstance(raw, dict) else []:
        product = json.loads(blob) if isinstance(blob, str) else blob
        attributes = product.get("product", {}).get("attributes", {})
        family = str(
            attributes.get("computeFamily", "") or attributes.get("instanceType", "")
        )
        if not family:
            continue
        for term in product.get("terms", {}).get("OnDemand", {}).values():
            for dimension in term.get("priceDimensions", {}).values():
                usd = dimension.get("pricePerUnit", {}).get("USD")
                if usd is None:
                    continue
                price = float(usd)
                if price > 0:
                    prices.setdefault(family, price)
    return tuple(sorted(prices)), prices


def fetch_fixtures(directory: Path, region: str, az_count: int = 3) -> Catalogue:
    """Read the captured answers for one region instead of calling AWS.

    The fixture's own `azs` list is kept in whatever order it was captured
    in (fetch_live no longer sorts it), sliced to `az_count` -- a fixture
    captured with fewer zones than a dial's network.az_count asks for cannot
    validate offerings for a zone it never recorded, so that is refused by
    name rather than silently resolving against too few zones.
    """
    path = directory / f"aws-catalogue-{region}.json"
    if not path.is_file():
        raise ResolveError(
            f"no captured catalogue at {path} -- run 'python3 scripts/resolve_sizing.py capture "
            f"--region {region} --fixtures {directory}' first"
        )
    doc = json.loads(path.read_text(encoding="utf-8"))
    types = {name: InstanceType(**body) for name, body in doc["types"].items()}
    all_azs = tuple(doc["azs"])
    if len(all_azs) < az_count:
        raise ResolveError(
            f"{path} carries only {len(all_azs)} availability zones, fewer than the {az_count} "
            "network.az_count asks for -- recapture with more zones before resolving here"
        )
    return Catalogue(
        region=doc["region"],
        azs=all_azs[:az_count],
        types=types,
        offerings={az: set(names) for az, names in doc["offerings"].items()},
        msk_families=tuple(doc.get("msk_families", ())),
        msk_prices=dict(doc.get("msk_prices", {})),
        unparsed=int(doc.get("unparsed", 0)),
        seen=int(doc.get("seen", len(types))),
        source=doc.get("source", "fixture"),
        captured=doc.get("captured", ""),
    )


# An account id, an ARN or a private address in a committed fixture is a leak
# when the repo goes public, so the capture refuses to write one rather than
# trusting a later pass to find it.
ACCOUNT_ID = re.compile(r"(?<!\d)\d{12}(?!\d)")
ARN = re.compile(r"arn:aws[a-z-]*:")
PRIVATE_IP = re.compile(r"\b(?:10|192\.168)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")


def _scrub_findings(body: str) -> list[str]:
    """Everything in a fixture that must not reach a public repo."""
    found: list[str] = []
    checks = (
        (ACCOUNT_ID, "an account id"),
        (ARN, "an ARN"),
        (PRIVATE_IP, "a private address"),
    )
    for pattern, what in checks:
        match = pattern.search(body)
        if match:
            found.append(f"{what} ({match.group(0)})")
    return found


def write_fixture(catalogue: Catalogue, directory: Path) -> Path:
    """Write the catalogue as a fixture, scrubbed of anything account-specific.

    Named by region, so a fixtures directory can carry more than one captured
    region and a resolve picks the one the dial asks for.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"aws-catalogue-{catalogue.region}.json"
    doc = {
        "_provenance": (
            f"captured from the AWS EC2 and Pricing APIs in {catalogue.region} on "
            f"{catalogue.captured} by scripts/resolve_sizing.py capture; scrubbed"
        ),
        "region": catalogue.region,
        "azs": list(catalogue.azs),
        "captured": catalogue.captured,
        "source": "aws-api",
        "seen": catalogue.seen,
        "unparsed": catalogue.unparsed,
        "types": {name: asdict(body) for name, body in sorted(catalogue.types.items())},
        "offerings": {
            az: sorted(names) for az, names in sorted(catalogue.offerings.items())
        },
        "msk_families": list(catalogue.msk_families),
        "msk_prices": dict(sorted(catalogue.msk_prices.items())),
    }
    body = json.dumps(doc, indent=2, sort_keys=False)
    leaked = _scrub_findings(body)
    if leaked:
        raise ResolveError(
            f"the capture carries {leaked[0]} -- scrub it before committing"
        )
    path.write_text(body + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Target -- picking the concrete shape
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Choice:
    """One use case's resolved shape, with the price and the policy that chose it."""

    use_case: str
    instance_type: str
    fallbacks: list[str]
    vcpu: int
    memory_gib: float
    generation: int
    generation_policy: str
    price_policy: str
    price_usd_hour: float
    physical_processor: str
    instance_store_gb: int
    baseline_iops: int
    baseline_throughput_mib_s: float
    maximum_iops: int
    maximum_throughput_mib_s: float
    volumes: dict[str, dict[str, object]]
    count: int
    # vCPU and GiB of the smallest size in the family that holds the pool's pod.
    pod_floor: tuple[int, int] | None = None


def _focus_policies(sizing: dict[str, object], focus: str) -> tuple[str, str]:
    """The generation and storage policies this focus level asks for."""
    generation = str(
        _at(sizing, "focus", focus, "generation_policy", "value") or "newest"
    )
    storage = str(_at(sizing, "focus", focus, "storage_profile", "value") or "baseline")
    return generation, storage


def _max_pods(take: Callable[..., float]) -> dict[int, int]:
    """The pods a node holds, by the vCPU the count starts at."""
    return {
        0: int(take("floors", "node_max_pods")),
        16: int(take("floors", "node_max_pods_from_16_vcpu")),
        32: int(take("floors", "node_max_pods_from_32_vcpu")),
        48: int(take("floors", "node_max_pods_from_48_vcpu")),
        64: int(take("floors", "node_max_pods_from_64_vcpu")),
        96: int(take("floors", "node_max_pods_from_96_vcpu")),
    }


def _allocatable_memory_mib(memory_gib: float, vcpu: int, core: Core) -> int:
    """The MiB a node of ``memory_gib`` leaves its pods: less the kernel's share,
    the kubelet's reserve, the hard eviction threshold and the DaemonSets."""
    capacity = math.floor(memory_gib * 1024 * (1 - core.node_memory_overhead))
    kube_reserved = (
        KUBE_RESERVED_MEMORY_MIB_PER_POD
        * max(
            (p for least, p in core.node_max_pods.items() if vcpu >= least), default=0
        )
        + KUBE_RESERVED_MEMORY_BASE_MIB
    )
    return (
        capacity
        - kube_reserved
        - EVICTION_HARD_MEMORY_MIB
        - NODE_MEMORY_MARGIN_MIB
        - core.daemonset_memory_mib
    )


def select_shape(
    use_case: str,
    entry: dict[str, object],
    demand: Node,
    catalogue: Catalogue,
    focus_generation: str,
    notes: list[str],
    root_volume_demand_mib_s: float,
    root_volume_demand_iops: int,
    *,
    core: Core | None = None,
    least: tuple[int, int] = (0, 0),
) -> Choice:
    """Pick the concrete type for one use case, from the YAML plus the live API.

    Args:
        use_case: The workload class.
        entry: Its compute-shapes entry.
        demand: The core requirement it has to meet.
        catalogue: The cloud's answers.
        focus_generation: The focus level's generation policy.
        notes: Selection notes, appended to in place for the report.
        root_volume_demand_mib_s: What a quiet root volume asks of the
            instance -- sizing.yaml's floors.root_volume_demand_mib_s.
        root_volume_demand_iops: Its IOPS counterpart.
        core: The sized core, whose node reserve the demanded memory has to fit
            inside. None compares the demand with the type's whole memory.

    Returns:
        The chosen type, its fallback ladder and the price that chose it.

    Raises:
        ResolveError: No candidate meets the demand, a candidate carries no
            price, or too many type names could not be parsed to rank.
    """
    family = str(entry.get("family", ""))
    modifiers = tuple(
        m for m in str(entry.get("modifiers", "")).split(",") if m.strip()
    )
    policy = str(entry.get("generation_policy", "newest"))
    pin = str(entry.get("generation_pin", "")).strip()
    price_policy = str(entry.get("price_policy", "newest"))
    step_max = str(entry.get("price_step_max_pct", "")).strip()
    price_generations = str(entry.get("price_generations", "")).strip()
    floor_size = str(entry.get("size", ""))

    if catalogue.seen and catalogue.unparsed / catalogue.seen > MAX_UNPARSED_FRACTION:
        raise ResolveError(
            f"{catalogue.unparsed} of {catalogue.seen} instance-type names could not be parsed "
            f"({catalogue.unparsed / catalogue.seen:.0%}, threshold {MAX_UNPARSED_FRACTION:.0%}) -- "
            "the naming scheme moved, and ranking on a guessed generation would downgrade a pool"
        )

    # The floor size sets the minimum shape whatever the demand says, so a
    # tyre-kick deploy still gets a broker that runs the canonical profile.
    floor = [
        t
        for t in catalogue.types.values()
        if t.family == family and t.size == floor_size
    ]
    floor_vcpu = min((t.vcpu for t in floor), default=0)
    floor_memory = min((t.memory_gib for t in floor), default=0.0)

    want_vcpu = max(demand.vcpu, floor_vcpu, least[0])
    want_memory = max(float(demand.ram_gib), floor_memory, float(least[1]))

    # The memory request equals the limit, so it schedules only where the node
    # leaves that much after the kernel, the kubelet and the DaemonSets.
    def leaves_room(t: InstanceType) -> bool:
        if core is None or not demand.ram_gib:
            return True
        if demand.whole_cores and _pod_cpu_room_m(t.vcpu, core) < demand.vcpu * 1000:
            return False
        return (
            _allocatable_memory_mib(t.memory_gib, t.vcpu, core) >= demand.ram_gib * 1024
        )

    sized = [
        t
        for t in catalogue.types.values()
        if t.family == family
        and all(m in t.modifiers for m in modifiers)
        and t.vcpu >= want_vcpu
        and t.memory_gib >= want_memory
        and catalogue.offered_everywhere(t.name)
    ]
    candidates = [t for t in sized if leaves_room(t)]
    if not candidates:
        raise ResolveError(
            f"{use_case}: no {family}-family type with modifiers {modifiers or '()'} carries "
            f"{want_vcpu} vCPU and {want_memory:.0f} GiB a pod can use in every one of "
            f"{', '.join(catalogue.azs)}"
        )

    # The generation policy first, then the size, then the price policy across
    # the generations that remain. Focus only widens a `newest`: a pinned or
    # modifier-bound policy is a hard requirement and wins.
    generations = sorted({t.generation for t in candidates}, reverse=True)
    if policy == "pinned":
        if not pin:
            raise ResolveError(
                f"{use_case}: generation_policy pinned with no generation_pin"
            )
        generations = [g for g in generations if g == int(pin)]
    elif policy == "newest-with-modifiers":
        floor_generation = int(pin) if pin else 0
        generations = [g for g in generations if g >= floor_generation] or generations
    elif policy == "newest" and focus_generation.startswith("newest-within"):
        price_policy = "newest-within"
        step_max = (
            focus_generation.split(":", 1)[1] if ":" in focus_generation else step_max
        )

    if not generations:
        raise ResolveError(f"{use_case}: generation policy {policy} left no candidate")

    # One size across the generations, so a price step compares like with like.
    def smallest_at(generation: int) -> InstanceType | None:
        at_generation = [t for t in candidates if t.generation == generation]
        return min(
            at_generation, key=lambda t: (t.vcpu, t.memory_gib, t.name), default=None
        )

    ladder = [t for t in (smallest_at(g) for g in generations) if t is not None]
    unpriced = [t.name for t in ladder if t.price_usd_hour is None]
    if unpriced:
        raise ResolveError(
            f"{use_case}: {', '.join(unpriced)} has no on-demand price in the Pricing API -- "
            "a candidate without a price is not a candidate, and it must not win by default"
        )

    chosen = ladder[0]
    if price_policy == "newest-within" and len(ladder) > 1 and step_max:
        step = float(step_max)
        older = ladder[1]
        rise = (
            (chosen.price_usd_hour - older.price_usd_hour) / older.price_usd_hour * 100
        )
        if rise > step:
            notes.append(
                f"{use_case}: {chosen.name} is {rise:.1f}% dearer than {older.name}, above the "
                f"{step:g}% step -- took {older.name}"
            )
            chosen = older
    elif price_policy == "cheapest-of" and price_generations:
        window = ladder[: int(price_generations)]
        chosen = min(window, key=lambda t: t.price_usd_hour)

    _cross_check_generation(use_case, chosen, notes)
    chosen, volumes = _size_up_to_carry_the_volumes(
        use_case,
        entry,
        demand,
        chosen,
        candidates,
        notes,
        root_volume_demand_mib_s,
        root_volume_demand_iops,
    )

    chosen_prefix = chosen.name.split(".", 1)[0]
    passed_over = [
        t
        for t in sized
        if t.name.split(".", 1)[0] == chosen_prefix
        and t.vcpu < chosen.vcpu
        and not leaves_room(t)
    ]
    if core is not None and passed_over:
        tight = max(passed_over, key=lambda t: (t.vcpu, t.memory_gib, t.name))
        notes.append(
            f"{use_case}: {demand.ram_gib} GiB is more than {tight.name} leaves a pod "
            f"({_allocatable_memory_mib(tight.memory_gib, tight.vcpu, core):,} MiB after the kernel, the "
            f"kubelet and the DaemonSets), so it takes {chosen.name}"
        )

    # `ladder` is the smallest type PER GENERATION that meets the raw demand,
    # built before the volume step-up above ran. A fallback smaller than the
    # (possibly stepped-up) chosen type -- or one whose own baseline cannot
    # sustain the same volume profile -- would let EKS place the pool on a
    # size the step-up existed to avoid the moment the chosen type is short of
    # capacity, silently halving the node the step-up just bought.
    fallbacks = [
        t.name
        for t in ladder[:FALLBACK_GENERATIONS]
        if t.name != chosen.name
        and t.vcpu >= chosen.vcpu
        and t.memory_gib >= chosen.memory_gib
        and _volumes_fit(
            _resolve_volumes(
                entry, demand, t, root_volume_demand_mib_s, root_volume_demand_iops
            ),
            t,
        )
    ]

    return Choice(
        use_case=use_case,
        instance_type=chosen.name,
        fallbacks=fallbacks,
        vcpu=chosen.vcpu,
        memory_gib=chosen.memory_gib,
        generation=chosen.generation,
        generation_policy=policy,
        price_policy=price_policy,
        price_usd_hour=float(chosen.price_usd_hour or 0.0),
        physical_processor=chosen.physical_processor,
        instance_store_gb=chosen.instance_store_gb,
        baseline_iops=chosen.baseline_iops,
        baseline_throughput_mib_s=chosen.baseline_throughput_mib_s,
        maximum_iops=chosen.maximum_iops,
        maximum_throughput_mib_s=chosen.maximum_throughput_mib_s,
        volumes=volumes,
        count=demand.count,
    )


# A broker type as the Pricing API's computeFamily spells it: express.m7g.large for Express,
# m7g.large for Standard, which MSK's API calls kafka.m7g.large. The `g` closing the
# processor is Graviton, so a name without it is not arm64 and is not read.
MSK_EXPRESS_TYPE = re.compile(
    r"^express\.(?P<family>[a-z]+)(?P<generation>\d+)g\.(?P<size>[a-z0-9-]+)$"
)
MSK_STANDARD_TYPE = re.compile(
    r"^(?P<family>[a-z]+)(?P<generation>\d+)g\.(?P<size>[a-z0-9-]+)$"
)


def _msk_ladders(
    family: str, catalogue: Catalogue, standard: bool = False
) -> dict[int, list[tuple[int, str, float]]]:
    """Each MSK generation of `family` the Pricing API prices, as (vCPU, size, price) smallest first.

    A size counts when EC2 also describes the same-named Graviton type, which is where
    its vCPU and memory come from: express.m7g.large and kafka.m7g.large are the m7g.large shape.
    """
    pattern = MSK_STANDARD_TYPE if standard else MSK_EXPRESS_TYPE
    ladders: dict[int, list[tuple[int, str, float]]] = {}
    for name, price in catalogue.msk_prices.items():
        parsed = pattern.match(name)
        if not parsed or parsed["family"] != family:
            continue
        generation, size = int(parsed["generation"]), parsed["size"]
        reference = catalogue.types.get(f"{family}{generation}g.{size}")
        if reference is not None:
            ladders.setdefault(generation, []).append((reference.vcpu, size, price))
    return {generation: sorted(ladder) for generation, ladder in ladders.items()}


def _msk_speed_limit(sizing: dict[str, object] | None, name: str) -> float:
    """The MiB/s MSK provisions on a broker of this type, 0 where it provisions none."""
    path = ("kafka", "msk-standard", "provisioned_throughput_max_mib_s", name)
    if sizing is None or _at(sizing, *path) is None:
        return 0.0
    return _ratio(sizing, *path).number


def _msk_fetchers(sizing: dict[str, object] | None, size: str) -> int:
    """num.replica.fetchers for a broker size, which provisioned throughput needs raised."""
    return int(
        _ratio(sizing or {}, "kafka", "msk-standard", "replica_fetchers", size).number
    )


def _msk_volume_speed(
    dial: Dial, demand: Node, core: Core, previous: dict[str, object] | None
) -> int:
    """The throughput to provision on a Standard broker's volume, 0 for MSK's default.

    Raises:
        ResolveError: The deployer's figure is one MSK, the live cluster or the
            data rules out.
    """
    if dial.kafka_provider != "msk-standard":
        if "throughput_mibs" in dial.overrides.get("msk-broker", {}):
            raise ResolveError(
                "sizing.overrides.msk-broker.throughput_mibs: an MSK Express broker has no "
                "volume to set"
            )
        return 0
    held = _live(previous, dial, "msk-broker", "throughput_mibs")
    derived = _round_up_25(demand.throughput_mib_s)
    raw = dial.overrides.get("msk-broker", {}).get("throughput_mibs")
    speed = _hold(
        core.notes if raw is None else [],
        "msk-broker",
        "throughput_mibs",
        derived,
        held,
    )
    if raw is not None:
        where = "sizing.overrides.msk-broker.throughput_mibs"
        speed = _whole("msk-broker", "throughput_mibs", raw)
        _refuse_under_live("msk-broker", "throughput_mibs", speed, held)
        least = max(MSK_DEFAULT_THROUGHPUT_MIB_S, demand.throughput_mib_s)
        if speed < least:
            raise ResolveError(
                f"{where}: {speed:,} is under the {least:,} MiB/s a broker needs"
            )
        core.overridden.append(
            Override("msk-broker", "throughput_mibs", str(derived), str(speed))
        )
    if speed <= MSK_DEFAULT_THROUGHPUT_MIB_S:
        return 0
    if demand.disk_gib < MSK_PROVISIONED_MIN_GIB:
        raise ResolveError(
            f"sizing.overrides.kafka-broker.disk_gb: MSK provisions {speed:,} MiB/s on a volume "
            f"of {MSK_PROVISIONED_MIN_GIB} GiB or more, got {demand.disk_gib}"
        )
    return speed


def select_msk_shape(
    use_case: str,
    entry: dict[str, object],
    demand: Node,
    catalogue: Catalogue,
    root_volume_demand_mib_s: float,
    root_volume_demand_iops: int,
    standard: bool = False,
    speed_mib_s: int = 0,
    sizing: dict[str, object] | None = None,
    least: tuple[int, int] = (0, 0),
) -> Choice:
    """Pick the MSK broker type, which lives in MSK's own compute-family namespace.

    `express.m7g.large` is not an EC2 type: it lags the EC2 family of the same
    letters, it has its own price line, and storage and memory are the provider's.
    So the smallest size that carries the demanded vCPU is chosen from the Pricing
    API's computeFamily list rather than from EC2.

    `newest` takes the newest Express generation of the family that has a size
    carrying the demand, so a generation MSK starts selling is picked up with no
    edit, and a new generation priced for only its small sizes does not undersize
    a large demand. `pinned` stays on `generation_pin`.

    `standard` picks a kafka.* Standard type instead of express.*, and gives it
    a data volume of the broker disk the core sized, which tofu reads as the
    EBS size per broker. `speed_mib_s` is that volume's provisioned throughput,
    0 for MSK's own default, and a type sizing.yaml doesn't show carrying it is
    passed over for a larger one.
    """
    family = str(entry.get("family", "m"))
    policy = str(entry.get("generation_policy", "pinned"))
    pin = str(entry.get("generation_pin", "")).strip()
    floor_size = str(entry.get("size", "large"))
    if policy not in ("newest", "pinned"):
        raise ResolveError(
            f"{use_case}: an msk-computefamily shape takes generation_policy newest or pinned, "
            f"not {policy}"
        )
    ladders = _msk_ladders(family, catalogue, standard)
    namespace = "kafka." if standard else "express."
    if policy == "newest":
        generations = sorted(ladders, reverse=True)
        wanted = f"{namespace}{family}<generation>g."
    else:
        generations = [int(pin)] if pin.isdigit() and int(pin) in ladders else []
        wanted = f"{namespace}{family}{pin}g."
    if not generations:
        raise ResolveError(
            f"{use_case}: the Pricing API lists no {wanted}* compute family -- MSK's broker "
            f"namespace is its own, and an unpriced broker type is not a candidate"
        )
    chosen = generations[0]
    fit: list[tuple[int, str, float]] = []
    for generation in generations:
        ladder = ladders[generation]
        floor_vcpu = next(
            (vcpu for vcpu, size, _ in ladder if size == floor_size), ladder[0][0]
        )
        want = max(demand.vcpu, floor_vcpu, least[0])
        fit = [
            rung
            for rung in ladder
            if rung[0] >= want
            and speed_mib_s
            <= _msk_speed_limit(sizing, f"{family}{generation}g.{rung[1]}")
        ]
        if fit:
            chosen = generation
            break
    else:
        raise ResolveError(
            f"{use_case}: no {wanted}* broker has {demand.vcpu} vCPU"
            + (f" and writes {speed_mib_s:,} MiB/s" if speed_mib_s else "")
            + " -- set sizing.overrides.kafka-broker.replicas to spread it over more brokers"
        )
    prefix = f"{namespace}{family}{chosen}g."
    vcpu, size, price = fit[0]
    reference = catalogue.types[f"{family}{chosen}g.{size}"]
    volumes = _resolve_volumes(
        entry, demand, reference, root_volume_demand_mib_s, root_volume_demand_iops
    )
    if standard:
        volumes["data"] = {
            "type": "msk-ebs",
            "size_gib": demand.disk_gib,
            "source": "sizing.kafka.msk-standard.disk_formula",
        }
        if speed_mib_s:
            volumes["data"]["throughput_mib_s"] = speed_mib_s
    return Choice(
        use_case=use_case,
        instance_type=f"{prefix}{size}",
        fallbacks=[f"{prefix}{other}" for _, other, _ in fit[1:3]],
        vcpu=vcpu,
        memory_gib=reference.memory_gib,
        generation=chosen,
        generation_policy=policy,
        price_policy=str(entry.get("price_policy", "newest")),
        price_usd_hour=price,
        physical_processor=reference.physical_processor,
        instance_store_gb=0,
        # MSK owns the broker's storage path, so it publishes no EBS ceiling of
        # ours to assert against and the volume half of the assertions has
        # nothing to read.
        baseline_iops=0,
        baseline_throughput_mib_s=0.0,
        maximum_iops=0,
        maximum_throughput_mib_s=0.0,
        volumes=volumes,
        count=demand.count,
    )


def _replacement_type(
    choice: Choice, name: str, catalogue: Catalogue
) -> tuple[InstanceType, float]:
    """The type an override names and its price.

    Raises:
        ResolveError: The region or a zone doesn't offer it, or it's an EC2 name
            where MSK's own is wanted.
    """
    where = f"sizing.overrides.{choice.use_case}.instance_type"
    if choice.use_case == "msk-broker":
        kind = f"{choice.instance_type.split('.', 1)[0]}."
        # The Pricing API spells a Standard type without its kafka. prefix.
        priced = name.removeprefix("kafka.")
        replacement = catalogue.types.get(name.removeprefix(kind))
        if (
            not name.startswith(kind)
            or replacement is None
            or priced not in catalogue.msk_prices
        ):
            raise ResolveError(
                f"{where}: {name!r} isn't an MSK type this cluster takes in "
                f"{catalogue.region}, which are named like {choice.instance_type}"
            )
        return replacement, catalogue.msk_prices[priced]
    replacement = catalogue.types.get(name)
    if replacement is None:
        raise ResolveError(f"{where}: {name!r} is not offered in {catalogue.region}")
    if not catalogue.offered_everywhere(name):
        raise ResolveError(
            f"{where}: {name!r} is missing from at least one of {', '.join(catalogue.azs)}, "
            "so a node pool cannot place"
        )
    return replacement, float(replacement.price_usd_hour or 0.0)


def _apply_shape_overrides(
    choice: Choice,
    overrides: dict[str, dict[str, str]],
    core: Core,
    catalogue: Catalogue,
    entry: dict[str, object] | None = None,
    demand: Node | None = None,
) -> None:
    """Replace the resolved type, IOPS or throughput with the deployer's answer.

    An overridden instance type takes that type's real vCPU, memory, price and
    ceilings from the API, so the assertions still run against what AWS will
    actually give -- an override is a different answer, never an exemption.
    `entry` and `demand` are what the volumes are worked out from again, because
    a root volume and an NVMe cache both follow the type.
    """
    fields = overrides.get(choice.use_case)
    if not fields:
        return
    # The type first, because the other two change a volume the type rebuilds.
    for what in sorted(fields, key=lambda name: name != "instance_type"):
        raw = fields[what]
        if what not in SHAPE_OVERRIDES:
            continue
        if what == "instance_type":
            replacement, price = _replacement_type(choice, raw, catalogue)
            core.overridden.append(
                Override(choice.use_case, "instance_type", choice.instance_type, raw)
            )
            choice.instance_type = raw
            choice.fallbacks = []
            choice.vcpu = replacement.vcpu
            choice.memory_gib = replacement.memory_gib
            choice.generation = replacement.generation
            choice.price_usd_hour = price
            choice.physical_processor = replacement.physical_processor
            if choice.use_case != "msk-broker":
                choice.instance_store_gb = replacement.instance_store_gb
                choice.baseline_iops = replacement.baseline_iops
                choice.baseline_throughput_mib_s = replacement.baseline_throughput_mib_s
                choice.maximum_iops = replacement.maximum_iops
                choice.maximum_throughput_mib_s = replacement.maximum_throughput_mib_s
            if entry is not None and demand is not None:
                choice.volumes = _resolve_volumes(
                    entry,
                    demand,
                    replacement,
                    core.root_volume_demand_mib_s,
                    core.root_volume_demand_iops,
                ) | {
                    name: volume
                    for name, volume in choice.volumes.items()
                    if volume.get("type") == "msk-ebs"
                }
            continue
        key = "iops" if what == "iops" else "throughput_mib_s"
        demand_key = "demand_iops" if what == "iops" else "demand_throughput_mib_s"
        for name, volume in choice.volumes.items():
            if volume.get("type") != "gp3" or name != "data":
                continue
            core.overridden.append(
                Override(choice.use_case, what, str(volume.get(key)), raw)
            )
            applied = _whole(choice.use_case, what, raw)
            volume[key] = applied
            # They asked for it: an override above what the workload was going
            # to demand anyway RAISES the demand to match, so A3's baseline
            # check and A7's own-ceiling check both see what the deployer
            # actually wants provisioned, not what size_core quietly derived.
            volume[demand_key] = max(
                float(volume.get(demand_key, 0) or 0), float(applied)
            )


def _hold_live_machine(
    pick: Callable[..., Choice],
    use_case: str,
    dial: Dial,
    previous: dict[str, object] | None,
    notes: list[str],
) -> Choice:
    """The machine the data needs, or one no smaller than the live cluster's."""
    mark = len(notes)
    choice = pick()
    by_hand = "instance_type" in dial.overrides.get(use_case, {})
    if by_hand or use_case not in _LIVE_WORKLOADS:
        return choice
    # Only ClickHouse is given all of its node's memory.
    held = (
        _live(previous, dial, use_case, "machine_vcpu"),
        _live(previous, dial, use_case, "machine_gib")
        if use_case == "clickhouse"
        else 0,
    )
    if choice.vcpu >= held[0] and choice.memory_gib >= held[1]:
        return choice
    del notes[mark:]
    kept = pick(least=held)
    notes.append(
        f"{use_case} stays on {kept.instance_type}. The data needs {choice.instance_type}, and "
        f"{_way_down('machine_vcpu')}."
    )
    return kept


def _hold_live_shape(
    choice: Choice, dial: Dial, core: Core, previous: dict[str, object] | None
) -> None:
    """Never slow a live volume, change Redpanda's, or take a smaller machine by hand.

    Raises:
        ResolveError: An override asks for less, or for any change on Redpanda.
    """
    if choice.use_case not in _LIVE_WORKLOADS:
        return
    overrides = dial.overrides.get(choice.use_case, {})
    if "instance_type" in overrides:
        held = _live(previous, dial, choice.use_case, "machine_vcpu")
        _refuse_under_live(choice.use_case, "instance_type", choice.vcpu, held)
    volume = choice.volumes.get("data", {})
    if volume.get("type") != "gp3":
        return
    fixed = choice.use_case == "kafka-broker" and dial.kafka_provider == "redpanda"
    for what, key in (("iops", "iops"), ("throughput_mibs", "throughput_mib_s")):
        held = _live(previous, dial, choice.use_case, what)
        wanted = int(float(str(volume.get(key) or 0)))
        if not held or wanted == held:
            continue
        if fixed and what in overrides:
            raise ResolveError(
                f"sizing.overrides.{choice.use_case}.{what}: Redpanda's volume class can't "
                f"change on a live cluster, which runs at {held:,}. Change the volumes by hand"
            )
        if what in overrides:
            _refuse_under_live(choice.use_case, what, wanted, held)
        if fixed:
            core.notes.append(
                f"Redpanda's volumes stay at {held:,} {what}, because a live claim can't change "
                f"class. This sizing wants {wanted:,}: change each volume by hand."
            )
            volume["held"] = True
            volume[key] = held
        else:
            volume[key] = _hold(core.notes, choice.use_case, what, wanted, held)


def _clickhouse_memory_gib(core: Core, choice: Choice | None) -> int:
    """What the ClickHouse pod is given: its dedicated node's memory, unless set by hand."""
    sized = core.nodes["clickhouse"].ram_gib
    by_hand = any(
        o.use_case == "clickhouse" and o.what == "memory" for o in core.overridden
    )
    if choice is None or by_hand:
        return sized
    return max(
        sized, _allocatable_memory_mib(choice.memory_gib, choice.vcpu, core) // 1024
    )


def _fit_clickhouse_volume(choice: Choice, core: Core) -> None:
    """Size the object-store volume for the memory the pod really gets, unless set by hand."""
    if not core.clickhouse_volume_ram_multiple or any(
        o.use_case == "clickhouse" and o.what == "disk_gb" for o in core.overridden
    ):
        return
    node = core.nodes["clickhouse"]
    wanted = _clickhouse_memory_gib(core, choice) * core.clickhouse_volume_ram_multiple
    node.disk_gib = max(node.disk_gib, math.ceil(wanted))
    if "data" in choice.volumes:
        choice.volumes["data"]["size_gib"] = node.disk_gib


def _size_up_to_carry_the_volumes(
    use_case: str,
    entry: dict[str, object],
    demand: Node,
    chosen: InstanceType,
    candidates: list[InstanceType],
    notes: list[str],
    root_volume_demand_mib_s: float,
    root_volume_demand_iops: int,
) -> tuple[InstanceType, dict[str, dict[str, object]]]:
    """Step up within the family until the instance sustains the DEMANDED IO.

    An instance caps the real traffic to every volume behind it, and the cloud
    clamps silently, so a profile the instance cannot sustain is fixed by
    taking a bigger instance rather than by reporting it. A3 then fires only
    when no size in the family can carry the demand at all. What a volume is
    merely provisioned for -- gp3's own free ceiling, or a bigger one the
    deployer asked for -- is not traffic the instance ever has to carry at
    once, so it plays no part in this step-up; see _resolve_volumes and A7.
    """
    ladder = sorted(
        (
            t
            for t in candidates
            if t.generation == chosen.generation and t.vcpu >= chosen.vcpu
        ),
        key=lambda t: (t.vcpu, t.memory_gib, t.name),
    )
    volumes = _resolve_volumes(
        entry, demand, chosen, root_volume_demand_mib_s, root_volume_demand_iops
    )
    for candidate in ladder:
        built = _resolve_volumes(
            entry, demand, candidate, root_volume_demand_mib_s, root_volume_demand_iops
        )
        if _volumes_fit(built, candidate):
            if candidate.name != chosen.name:
                rise = (candidate.price_usd_hour or 0) - (chosen.price_usd_hour or 0)
                notes.append(
                    f"{use_case}: stepped up from {chosen.name} to {candidate.name} so the "
                    f"instance sustains the volume profile -- "
                    f"{chosen.baseline_iops:,} IOPS / {chosen.baseline_throughput_mib_s:,.0f} MiB/s "
                    f"becomes {candidate.baseline_iops:,} / "
                    f"{candidate.baseline_throughput_mib_s:,.0f}, at "
                    f"${rise:+.5f} an hour a node"
                )
            return candidate, built
    return chosen, volumes


def _volumes_fit(
    volumes: dict[str, dict[str, object]], candidate: InstanceType
) -> bool:
    """Whether the instance's sustained baseline carries the node's DEMANDED IO.

    Sums `demand_iops` / `demand_throughput_mib_s`, never the provisioned
    `iops` / `throughput_mib_s` -- a volume's own ceiling is not traffic the
    workload drives, and summing every volume's ceiling as though it were is
    what put a tyre-kick deployment on an instance sized for nothing anyone
    asked for. See _resolve_volumes for where a volume's demand comes from.
    """
    total_iops = sum(
        int(v.get("demand_iops", 0) or 0)
        for v in volumes.values()
        if v.get("type") == "gp3"
    )
    total_throughput = sum(
        float(v.get("demand_throughput_mib_s", 0) or 0)
        for v in volumes.values()
        if v.get("type") == "gp3"
    )
    if candidate.baseline_iops and total_iops > candidate.baseline_iops:
        return False
    return not (
        candidate.baseline_throughput_mib_s
        and total_throughput > candidate.baseline_throughput_mib_s
    )


def _cross_check_generation(
    use_case: str, chosen: InstanceType, notes: list[str]
) -> None:
    """Check the parsed generation against the Pricing API's physicalProcessor.

    EC2's ProcessorInfo carries no generation, so the name is what ranks and this
    is the only cross-check there is. A disagreement is reported, never silently
    preferred one way or the other.
    """
    match = GRAVITON_PROCESSOR.search(chosen.physical_processor or "")
    if not match or not match["generation"]:
        notes.append(
            f"{use_case}: {chosen.name} has no Graviton generation in its physicalProcessor "
            f"({chosen.physical_processor!r}) -- ranked on the name alone"
        )
        return
    if int(match["generation"]) < 1:
        notes.append(
            f"{use_case}: {chosen.name} reports an implausible Graviton generation"
        )


def _round_up_25(mib_s: float) -> int:
    """A volume speed in steps of 25, so a small change in data moves no volume."""
    return math.ceil(mib_s / 25) * 25


def _resolve_volumes(
    entry: dict[str, object],
    demand: Node,
    chosen: InstanceType,
    root_volume_demand_mib_s: float,
    root_volume_demand_iops: int,
) -> dict[str, dict[str, object]]:
    """Turn the shape's volume profiles into concrete sizes, IOPS and throughput.

    Every gp3 volume carries two figures, kept apart on purpose:

    `iops` / `throughput_mib_s` is what gets PROVISIONED -- the CreateVolume
    numbers a StorageClass actually sets, and the ceiling A1/A2 check the
    volume against. It is the shape's own literal, the deployer's override
    (_apply_shape_overrides), or the demand itself where the profile's
    throughput_policy is `demand`.

    `demand_iops` / `demand_throughput_mib_s` is what the WORKLOAD actually
    asks of the volume -- what A3 sums against the instance's sustained
    baseline. The "data" volume is the one Node.iops / Node.throughput_mib_s
    targets, so its demand is that real, workload-derived figure, decoupled
    from whatever it is provisioned for; a demand above the provisioned
    ceiling is refused by name (A7), never silently raised the way sizing
    used to. Every OTHER gp3 volume -- root, always, since nothing here ever
    sizes root from a workload -- carries `root_volume_demand_mib_s` /
    `root_volume_demand_iops` instead: sizing.yaml's own small, honest guess
    at what a quiet root disk actually asks of the instance (the OS,
    container images and logs, never data), never gp3's own free 3,000 IOPS /
    125 MiB/s minimum -- that free minimum is what CreateVolume provisions
    the volume at, not traffic the instance has to carry, and treating it as
    demand is the same counting error the "data" volume's own A3 fix already
    corrected. The volume's own provisioned figure still caps it (`min`
    below): the floor can never claim a demand above what the volume is
    actually provisioned for.
    """
    out: dict[str, dict[str, object]] = {}
    volumes = entry.get("volumes")
    if not isinstance(volumes, dict):
        return out
    for name, profile in volumes.items():
        if not isinstance(profile, dict):
            continue
        disk_type = str(profile.get("type", ""))
        formula = str(profile.get("size_formula", ""))
        if disk_type == "nvme-instance-store":
            out[name] = {
                "type": disk_type,
                # InstanceStorageInfo.TotalSizeInGB is AWS's own DECIMAL GB, not
                # GiB -- the field this dict carries is size_gib, so convert at
                # the read rather than copy a GB number under a GiB name. A
                # 950 GB device becomes 884Gi, which is the device's real GiB
                # capacity -- see build_values' clickhouse.objectStore.cacheSize.
                "size_gib": int(
                    chosen.instance_store_gb * BYTES_PER_GB / BYTES_PER_GIB
                ),
                "source": "instance-provided",
            }
            continue
        if disk_type == "managed":
            out[name] = {"type": disk_type, "source": "provider-managed"}
            continue
        size = str(profile.get("size_gib", "")).strip()
        if formula == "fixed" and size:
            size_gib = int(float(size))
        elif name == "data":
            size_gib = demand.disk_gib
        else:
            size_gib = int(float(size)) if size else 0
        iops = int(float(str(profile.get("iops", "") or GP3_MIN_IOPS)))
        throughput = float(
            str(profile.get("throughput_mib_s", "") or GP3_MIN_THROUGHPUT_MIB_S)
        )
        if str(profile.get("throughput_policy", "")) == "demand":
            # Provisioned for the workload's writes up to gp3's limit, past which A7
            # fires.
            throughput = float(
                min(
                    GP3_MAX_THROUGHPUT_MIB_S,
                    max(throughput, _round_up_25(demand.throughput_mib_s)),
                )
            )
            iops = max(iops, math.ceil(throughput / GP3_MIB_S_PER_IOPS))
        out[name] = {
            "type": disk_type,
            "size_gib": size_gib,
            "iops": iops,
            "throughput_mib_s": throughput,
            "demand_iops": int(demand.iops) if name == "data" else 0,
            "demand_throughput_mib_s": float(demand.throughput_mib_s)
            if name == "data"
            else 0.0,
            "source": formula,
        }
    _derive_baseline_throughput(volumes, out, chosen)
    for name, volume in out.items():
        # AFTER the instance-baseline derivation above, which is the one thing
        # that can still move a non-data volume's own provisioned throughput
        # (root's) -- the demand floor is capped at whatever ended up
        # provisioned, never above it, so A7 can never fire on the floor
        # itself.
        if volume.get("type") == "gp3" and name != "data":
            volume["demand_iops"] = min(
                root_volume_demand_iops, int(volume.get("iops", 0) or 0)
            )
            volume["demand_throughput_mib_s"] = min(
                root_volume_demand_mib_s, float(volume.get("throughput_mib_s", 0) or 0)
            )
    return out


def _derive_baseline_throughput(
    profiles: dict[str, object],
    built: dict[str, dict[str, object]],
    chosen: InstanceType,
) -> None:
    """Give every `instance-baseline` volume what the instance has left to give.

    A volume with this policy takes the instance's sustained baseline less what
    the other volumes already claim, floored at gp3's own 125 MiB/s minimum --
    which is why a size whose baseline is below 125 cannot carry a gp3 root at
    all, and why the step-up above exists.
    """
    claimed = sum(
        float(volume.get("throughput_mib_s", 0) or 0)
        for name, volume in built.items()
        if volume.get("type") == "gp3"
        and str((profiles.get(name) or {}).get("throughput_policy", ""))
        != "instance-baseline"
    )
    spare = max(0.0, chosen.baseline_throughput_mib_s - claimed)
    for name, volume in built.items():
        profile = profiles.get(name)
        if not isinstance(profile, dict):
            continue
        if str(profile.get("throughput_policy", "")) != "instance-baseline":
            continue
        # The volume's own ratio still binds: gp3 gives 0.25 MiB/s per
        # provisioned IOPS, so spare instance bandwidth it cannot reach is not
        # bandwidth this volume has.
        ceiling = min(
            GP3_MAX_THROUGHPUT_MIB_S,
            GP3_MIB_S_PER_IOPS * int(volume.get("iops", 0) or 0),
        )
        volume["throughput_mib_s"] = float(
            max(GP3_MIN_THROUGHPUT_MIB_S, min(math.floor(spare), ceiling))
        )
        volume["source"] = "instance-baseline"


# ---------------------------------------------------------------------------
# The findings that refuse or warn on a sizing
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Finding:
    """One assertion result -- the rule, what it was about, and what it said."""

    rule: str
    use_case: str
    message: str
    fatal: bool


def _gp3_price_per_gib_month(
    shapes: dict[str, object], cloud: str, region: str
) -> float | None:
    """The gp3 USD/GiB-month for one region, None where compute-shapes.yaml names none.

    AWS has no describe-price API for EBS, so the file carries a documented figure
    per region, and another region's figure is never borrowed.

    Raises:
        ResolveError: The region's entry isn't a number.
    """
    price = _at(
        shapes, "clouds", cloud, "storage_pricing", region, "gp3_usd_per_gib_month"
    )
    if price is None:
        return None
    try:
        return float(str(price))
    except ValueError as err:
        raise ResolveError(
            f"clouds.{cloud}.storage_pricing.{region}.gp3_usd_per_gib_month is not a number"
        ) from err


def _spend_check(
    shapes: dict[str, object], dial: Dial, region: str, notes: list[str]
) -> tuple[float, float | None]:
    """Return the spend to warn at and the gp3 price, noting a region that has none."""
    if not dial.spend_warn_usd_month:
        return 0.0, None
    price = _gp3_price_per_gib_month(shapes, dial.cloud, region)
    if price is None:
        notes.append(
            f"`sizing.spend_warn_usd_month` isn't checked, as compute-shapes.yaml has no "
            f"clouds.{dial.cloud}.storage_pricing.{region}"
        )
    return dial.spend_warn_usd_month, price


def assert_caps(
    choice: Choice,
    entry: dict[str, object],
    catalogue: Catalogue,
    spend_warn_usd_month: float,
    *,
    gp3_usd_per_gib_month: float | None,
) -> list[Finding]:
    """Assert the volume profile against every cap the cloud will not mention.

    A1 size-derived IOPS, A2 throughput from IOPS, A3 the workload's DEMANDED
    IO against the instance BASELINE, A4 the burst cliff, A5 the spend guard,
    A6 the StorageClass parameters, A7 a demand above what a volume is
    provisioned for. The cloud clamps or bursts silently; these do not.

    A3 sums `demand_iops` / `demand_throughput_mib_s`, never what a volume is
    merely provisioned for: a gp3 ceiling is money the deployer is free to
    leave unused, and treating every volume's ceiling as traffic the instance
    must carry AT ONCE is what put a tyre-kick deployment (near-zero real
    demand) on an instance sized for two idle volumes' free minimums rather
    than for anything it does. See _resolve_volumes for where a volume's
    demand comes from -- sizing.yaml's small root-volume floor for a volume
    nothing here ever asks a workload about, the real Node figure for "data".

    A4 only warns, and names the smallest size that sustains its maximum: A3
    already holds the DEMAND to the instance's baseline, whatever the focus.
    """
    findings: list[Finding] = []
    total_demand_iops = 0
    total_demand_throughput = 0.0
    provisioned_iops = 0
    provisioned_throughput = 0.0
    above_minimum = False

    for name, volume in choice.volumes.items():
        if volume.get("type") != "gp3":
            continue
        size_gib = int(volume.get("size_gib", 0) or 0)
        iops = int(volume.get("iops", 0) or 0)
        throughput = float(volume.get("throughput_mib_s", 0) or 0)
        demand_iops = int(volume.get("demand_iops", 0) or 0)
        demand_throughput = float(volume.get("demand_throughput_mib_s", 0) or 0)
        total_demand_iops += demand_iops
        total_demand_throughput += demand_throughput
        provisioned_iops += iops
        provisioned_throughput += throughput
        above_minimum |= iops > GP3_MIN_IOPS or throughput > GP3_MIN_THROUGHPUT_MIB_S

        if size_gib > GP3_MAX_GIB:
            findings.append(
                Finding(
                    "A9",
                    choice.use_case,
                    f"{name}: {size_gib:,} GiB is above the {GP3_MAX_GIB:,} GiB a gp3 volume "
                    f"holds ({GP3_SOURCE})"
                    + (
                        " -- set sizing.storage_model to cached-object"
                        if choice.use_case == "clickhouse"
                        else ""
                    ),
                    True,
                )
            )
        for rule, given, least, unit in (
            ("A1", iops, GP3_MIN_IOPS, "IOPS"),
            ("A2", throughput, GP3_MIN_THROUGHPUT_MIB_S, "MiB/s"),
        ):
            if 0 < given < least:
                findings.append(
                    Finding(
                        rule,
                        choice.use_case,
                        f"{name}: {given:,.0f} {unit} is under the {least:,.0f} every gp3 volume "
                        f"has ({GP3_SOURCE}) -- CreateVolume rejects it",
                        True,
                    )
                )
        size_ceiling = max(GP3_MIN_IOPS, min(GP3_MAX_IOPS, GP3_IOPS_PER_GIB * size_gib))
        if iops > size_ceiling:
            findings.append(
                Finding(
                    "A1",
                    choice.use_case,
                    f"{name}: {iops:,} IOPS on a {size_gib:,} GiB gp3 is above the size-derived "
                    f"ceiling of {size_ceiling:,} (min(80,000, 500 x GiB), {GP3_SOURCE}) -- "
                    f"CreateVolume rejects it",
                    True,
                )
            )
        throughput_ceiling = min(GP3_MAX_THROUGHPUT_MIB_S, GP3_MIB_S_PER_IOPS * iops)
        if throughput > throughput_ceiling:
            findings.append(
                Finding(
                    "A2",
                    choice.use_case,
                    f"{name}: {throughput:,.0f} MiB/s needs "
                    f"{math.ceil(throughput / GP3_MIB_S_PER_IOPS):,} provisioned IOPS; the profile "
                    f"asks for {iops:,}, which caps it at {throughput_ceiling:,.0f} MiB/s",
                    True,
                )
            )
        # A workload that wants more of a volume than it is provisioned for is
        # a deployer decision, not the resolver's to make quietly: name the
        # override that raises the ceiling to match, rather than raising it
        # on their behalf and hiding what actually got provisioned.
        if demand_iops > iops:
            findings.append(
                Finding(
                    "A7",
                    choice.use_case,
                    f"{name}: the workload demands {demand_iops:,} IOPS, above the {iops:,} "
                    f"provisioned -- raise sizing.overrides.{choice.use_case}.iops",
                    True,
                )
            )
        if demand_throughput > throughput and not volume.get("held"):
            findings.append(
                Finding(
                    "A7",
                    choice.use_case,
                    f"{name}: the workload demands {demand_throughput:,.0f} MiB/s, above the "
                    f"{throughput:,.0f} provisioned -- raise "
                    f"sizing.overrides.{choice.use_case}.throughput_mibs",
                    True,
                )
            )

    if choice.baseline_iops and total_demand_iops > choice.baseline_iops:
        findings.append(
            Finding(
                "A3",
                choice.use_case,
                f"the workload demands {total_demand_iops:,} IOPS and {choice.instance_type} "
                f"sustains {choice.baseline_iops:,} (it reaches {choice.maximum_iops:,} for 30 "
                f"minutes once a day) -- the instance is the ceiling, not the volume",
                True,
            )
        )
    if (
        choice.baseline_throughput_mib_s
        and total_demand_throughput > choice.baseline_throughput_mib_s
    ):
        findings.append(
            Finding(
                "A3",
                choice.use_case,
                f"the workload demands {total_demand_throughput:,.0f} MiB/s and "
                f"{choice.instance_type} sustains {choice.baseline_throughput_mib_s:,.0f} (it "
                f"reaches {choice.maximum_throughput_mib_s:,.0f} for 30 minutes once a day)",
                True,
            )
        )

    declared = str(entry.get("sustained", "")).strip().lower()
    is_sustained = (
        declared == "true" if declared else choice.use_case in SUSTAINED_USE_CASES
    )
    bursts = choice.maximum_iops > choice.baseline_iops > 0
    over_baseline = above_minimum and (
        provisioned_iops > choice.baseline_iops
        or provisioned_throughput > choice.baseline_throughput_mib_s
    )
    if is_sustained and bursts and over_baseline:
        smallest = _smallest_sustained(catalogue, choice)
        findings.append(
            Finding(
                "A4",
                choice.use_case,
                f"the volumes have {provisioned_iops:,} IOPS / {provisioned_throughput:,.0f} MiB/s "
                f"and {choice.instance_type} sustains {choice.baseline_iops:,} / "
                f"{choice.baseline_throughput_mib_s:,.0f}, more only for 30 minutes a day. "
                f"{choice.use_case} writes continuously, so the rest is never used. The smallest "
                f"size that sustains its maximum is {smallest or 'none in this family'}",
                False,
            )
        )

    storage_gib = sum(
        int(v.get("size_gib", 0) or 0)
        for v in choice.volumes.values()
        if v.get("type") == "gp3"
    )
    if spend_warn_usd_month and gp3_usd_per_gib_month is not None:
        compute = choice.price_usd_hour * HOURS_PER_MONTH
        monthly = (compute + storage_gib * gp3_usd_per_gib_month) * choice.count
        if monthly > spend_warn_usd_month:
            findings.append(
                Finding(
                    "A5",
                    choice.use_case,
                    f"{choice.count} x {choice.instance_type} plus {storage_gib:,} GiB of gp3 each "
                    "is over the monthly on-demand spend `sizing.spend_warn_usd_month` warns at",
                    False,
                )
            )

    for name, volume in choice.volumes.items():
        if volume.get("type") != "gp3":
            continue
        if not volume.get("throughput_mib_s"):
            findings.append(
                Finding(
                    "A6",
                    choice.use_case,
                    f"{name}: the StorageClass sets no throughput, so the EBS CSI driver takes its "
                    f"125 MiB/s default whatever the volume size",
                    True,
                )
            )
        # Checked against the SHAPE ENTRY compute-shapes.yaml declares, not the
        # built `volume` dict: _resolve_volumes only ever copies
        # type/size_gib/iops/throughput_mib_s/source into that dict, so it can
        # never carry either key and this check would never fire against it.
        # A future compute-shapes.yaml edit naming either field by mistake --
        # thinking it is a real EBS CSI StorageClass parameter -- is what this
        # is meant to catch.
        raw_profile = _at(entry, "volumes", name)
        if isinstance(raw_profile, dict) and (
            "iopsPerGB" in raw_profile or "allowAutoIOPSPerGBIncrease" in raw_profile
        ):
            findings.append(
                Finding(
                    "A6",
                    choice.use_case,
                    f"{name}: the StorageClass must set iops, never iopsPerGB, and never "
                    f"allowAutoIOPSPerGBIncrease -- both are silently clamped or silently dearer",
                    True,
                )
            )
    return findings


def assert_quorum_grows(
    dial: Dial, core: Core, previous: dict[str, object] | None
) -> list[Finding]:
    """A10: Strimzi can't scale controllers, so a combined cluster keeps its broker count.

    https://strimzi.io/docs/operators/0.51.0/deploying
    """
    broker = core.nodes.get("kafka-broker")
    if broker is None or dial.kafka_provider != "strimzi":
        return []
    if dial.controller_pool == "separate":
        return []
    started_at = 0
    if _same_cluster(
        previous, dial, "cloud_token", "kafka_provider", "controller_mode"
    ):
        started_at = _whole_or_zero(previous, "sized", "controller_replicas")
    grows = bool(started_at) and broker.count != started_at
    return [
        Finding(
            "A10",
            "kafka-broker",
            (
                f"{started_at} brokers become {broker.count}, and they also run the controllers, "
                "which Strimzi can't add to a running cluster. "
                if grows
                else f"{broker.count} brokers also run the controllers, so none can be added "
                "later. "
            )
            + "Set kafka.controller_pool to separate before the first deploy",
            grows,
        )
    ]


def assert_schedulable(
    choice: Choice, demand: Node | None, core: Core, needs_cache: bool = False
) -> list[Finding]:
    """A8: the sized CPU, memory and NVMe cache fit the chosen node.

    select_shape already sizes past a node too small, so this fires on a
    deployer's instance_type override, which takes the type it names.
    """
    if demand is None:
        return []
    short: list[str] = []
    if demand.vcpu > choice.vcpu:
        short.append(
            f"{demand.vcpu} vCPU is needed and {choice.instance_type} has {choice.vcpu}"
        )
    elif demand.whole_cores and _pod_cpu_room_m(choice.vcpu, core) < demand.vcpu * 1000:
        short.append(
            f"Redpanda needs {demand.vcpu} whole cores, and {choice.instance_type} leaves a pod "
            "less than that after the kubelet and the DaemonSets"
        )
    room = _allocatable_memory_mib(choice.memory_gib, choice.vcpu, core)
    # MSK sets a broker's own memory, so nothing here has a pod to fit.
    if choice.use_case != "msk-broker" and demand.ram_gib * 1024 > room:
        short.append(
            f"{demand.ram_gib} GiB is requested and {choice.instance_type} leaves a pod "
            f"{room:,} MiB after the kernel, the kubelet and the DaemonSets, so the pod never "
            "schedules"
        )
    if needs_cache and not choice.instance_store_gb:
        short.append(
            f"{choice.instance_type} has no NVMe for the object-store cache. Take one with a d "
            "in its family, or set sizing.storage_model to local"
        )
    return [Finding("A8", choice.use_case, message, True) for message in short]


def _smallest_sustained(catalogue: Catalogue, choice: Choice) -> str | None:
    """The smallest size in this family whose baseline IS its maximum."""
    family = choice.instance_type.split(".", 1)[0]
    same = [
        t
        for t in catalogue.types.values()
        if t.name.startswith(f"{family}.")
        and t.baseline_iops
        and t.baseline_iops >= t.maximum_iops
    ]
    if not same:
        return None
    return min(same, key=lambda t: t.vcpu).name


# ---------------------------------------------------------------------------
# Emitting the artefacts
# ---------------------------------------------------------------------------


def _storage_class(
    choice: Choice, name: str, volume: dict[str, object]
) -> dict[str, object]:
    """The StorageClass parameters for one volume -- A6's three rules, applied."""
    return {
        "name": f"dfe-{choice.use_case}-{name}",
        "type": volume.get("type"),
        # Both set explicitly: the EBS CSI driver's unset defaults are 125 MiB/s
        # and the baseline IOPS, whatever the volume's size allows.
        "iops": volume.get("iops"),
        "throughput": volume.get("throughput_mib_s"),
    }


def _shape_volumes(choice: Choice) -> dict[str, dict[str, object]]:
    """The volume profiles without the deployment's own sizes or demand.

    This file is committed and diffed to show API and policy drift, so a
    number derived from one customer's estimate does not belong in it -- that
    goes to the tfvars and the chart values. A fixed or instance-provided
    size is a property of the shape and stays; `demand_iops` /
    `demand_throughput_mib_s` are always deployment-specific (the workload's
    own Node figures, or root's derived floor for THIS instance choice) and
    never belong here either, the same as a formula-derived size_gib.
    """
    out: dict[str, dict[str, object]] = {}
    for name, volume in choice.volumes.items():
        kept = dict(volume)
        if volume.get("source") not in ("fixed", "instance-provided"):
            kept.pop("size_gib", None)
        kept.pop("demand_iops", None)
        kept.pop("demand_throughput_mib_s", None)
        out[name] = kept
    return out


def _without_price(entry: object) -> object:
    """An entry an older resolve wrote may still carry the rate this no longer writes."""
    if not isinstance(entry, dict):
        return entry
    return {key: value for key, value in entry.items() if key != "price_usd_hour"}


def merge_resolved(
    path: Path, choices: dict[str, Choice], catalogue: Catalogue, cloud: str
) -> dict[str, object]:
    """Merge this resolve into the committed answer, preserving what it did not size.

    The file is committed and diffed, so a resolve that only touched six use
    cases must not delete a seventh another resolve wrote.
    """
    existing: dict[str, object] = {}
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, object] = {
        key: _without_price(value)
        for key, value in existing.items()
        if not key.startswith("_")
    }
    for use_case, choice in choices.items():
        out[use_case] = {
            # render_dial.py reads these two and nothing else; everything below
            # is provenance for whoever reviews the diff.
            "instance_types": [choice.instance_type, *choice.fallbacks],
            "arch": "arm64",
            "generation": choice.generation,
            "generation_policy": choice.generation_policy,
            "price_policy": choice.price_policy,
            # The rate that chose this shape stays in memory: a figure committed
            # here is stale the day it lands and wrong for every account but the
            # one it was read on.
            "physical_processor": choice.physical_processor,
            "vcpu": choice.vcpu,
            "memory_gib": round(choice.memory_gib, 2),
            "instance_store_gb": choice.instance_store_gb,
            "ceilings": {
                "baseline_iops": choice.baseline_iops,
                "baseline_throughput_mib_s": choice.baseline_throughput_mib_s,
                "maximum_iops": choice.maximum_iops,
                "maximum_throughput_mib_s": choice.maximum_throughput_mib_s,
            },
            "volumes": _shape_volumes(choice),
            "storage_classes": {
                name: _storage_class(choice, name, volume)
                for name, volume in choice.volumes.items()
                if volume.get("type") == "gp3"
            },
        }
    ordered: dict[str, object] = {
        "_provenance": {
            "written_by": "scripts/resolve_sizing.py",
            "cloud": cloud,
            "region": catalogue.region,
            "availability_zones": list(catalogue.azs),
            "source": catalogue.source,
            "captured": catalogue.captured,
            "resolved": datetime.now(UTC).date().isoformat(),
        }
    }
    ordered.update(dict(sorted(out.items())))
    return ordered


def _root_volume(choice: Choice) -> dict[str, object] | None:
    """The type and size of a shape's root volume, or None for a shape with none."""
    root = choice.volumes.get("root")
    if not isinstance(root, dict) or not root.get("type") or not root.get("size_gib"):
        return None
    return {"type": str(root["type"]), "size_gib": int(root["size_gib"])}


def _resolved_shape(
    choice: Choice, entry: dict[str, object] | None = None
) -> dict[str, object]:
    """One resolved_shapes entry: types best-first, arch, root volume and instance-store policy."""
    shape: dict[str, object] = {
        "instance_types": [choice.instance_type, *choice.fallbacks],
        "arch": "arm64",
    }
    root_volume = _root_volume(choice)
    if root_volume is not None:
        shape["root_volume"] = root_volume
    policy = _instance_store_policy(entry) if entry is not None else None
    if policy is not None:
        shape["instance_store_policy"] = policy
    return shape


def build_tfvars(
    core: Core,
    choices: dict[str, Choice],
    dial: Dial,
    standalone: dict[str, Choice] | None = None,
    cloud_entry: dict[str, object] | None = None,
) -> dict[str, object]:
    """The tofu inputs -- only the two keys the AWS root's variables.tf declares.

    node_pools and resolved_shapes are the sizing answer; every other variable is
    the dial's, and a key the root does not declare is an error there.

    This script is the SINGLE writer of node_pools: it starts from the dial's
    own node_pools block (dial.node_pools, e.g. `system` -- a group a deployer
    sizes by hand rather than a ratio deriving) and adds the pools it derives
    on top. render_dial.py no longer emits node_pools at all, so there is
    exactly one place the two tfvars producers could otherwise collide on this
    variable, and this is it.

    `standalone` holds the STANDALONE_USE_CASES choices, which join
    resolved_shapes and never node_pools. `cloud_entry` is the cloud's
    compute-shapes.yaml map, read for each shape's instance-store policy.
    """
    pools: dict[str, object] = dict(dial.node_pools)
    for use_case, choice in choices.items():
        if use_case in NOT_A_NODE_POOL:
            continue
        root = choice.volumes.get("root", {})
        pools[use_case] = {
            "shape_ref": use_case,
            "min_size": choice.count,
            "max_size": choice.count,
            "desired_size": choice.count,
            "capacity_type": "ON_DEMAND",
            "disk_gb": int(root.get("size_gib", 40) or 40),
            "labels": {WORKLOAD_LABEL: use_case},
            # NO_SCHEDULE is the EKS managed node group spelling; the Karpenter
            # pool below states the same taint as NoSchedule.
            "taints": _workload_taints(use_case, "NO_SCHEDULE"),
        }
    shaped = {**choices, **(standalone or {})}
    resolved_shapes: dict[str, object] = {}
    for use_case, choice in shaped.items():
        entry = (
            _at(cloud_entry, "use_cases", use_case) if cloud_entry is not None else None
        )
        shape = _resolved_shape(choice, entry if isinstance(entry, dict) else None)
        if use_case in COUNTED_SHAPES:
            shape["count"] = choice.count
        data = choice.volumes.get("data") or {}
        size_gib = data.get("size_gib")
        if data.get("type") == "msk-ebs" and isinstance(size_gib, int):
            shape["data_volume"] = {"size_gib": size_gib}
            if "throughput_mib_s" in data:
                shape["data_volume"]["throughput_mib_s"] = data["throughput_mib_s"]
                shape["replica_fetchers"] = data.get("replica_fetchers")
        if use_case == "msk-broker":
            shape["num_partitions"] = core.partitions
            shape["broker_ingress_mb_s"] = round(
                choice.vcpu * core.broker_mb_s_per_vcpu, 1
            )
            shape["max_brokers"] = _scaler_ceiling(choice.count, core.broker_quota)
        resolved_shapes[use_case] = shape
    return {"node_pools": pools, "resolved_shapes": resolved_shapes}


def _scaler_ceiling(brokers: int, quota: int) -> int:
    """Twice the brokers, which keeps a multiple of the zones, within the quota."""
    return min(brokers * 2, max(quota, brokers))


def msk_floors(broker_type: str, az_count: int, brokers: int | None) -> dict:
    """The MSK figures a profile the resolver doesn't size takes from the floors."""
    sizing = _load(SIZING_FILE)

    def value(*path: str) -> float:
        return _ratio(sizing, *path).number

    least = _ceil_to_multiple(int(value("floors", "kafka_brokers")), az_count)
    count = brokers or least
    floors: dict[str, int | float] = {
        "broker_count": least,
        "num_partitions": _ceil_to_multiple(
            int(value("partitions", "default_count")), count
        ),
    }
    if broker_type == "standard":
        floors["broker_storage_gib"] = CHART_DEFAULTS["kafka_broker_disk_gib"][0]
        return floors
    floors["max_brokers"] = _scaler_ceiling(
        count, int(value("ceilings", "msk_brokers_per_cluster"))
    )
    floors["per_broker_capacity_mb_s"] = round(
        value("floors", "kafka_broker_vcpu")
        * value("kafka", "msk-express", "mb_s_per_vcpu"),
        1,
    )
    return floors


def build_node_requirements(core: Core, provider: str) -> dict[str, dict[str, int]]:
    """The on-prem node demand, machine-readable -- the same numbers the
    report's "On-prem node requirements" table prints, for a preflight to read
    without scraping markdown.

    Returns:
        `{use_case: {count, cpu, memory_gib, disk_gb}}`, one entry per node
        class this deployment sizes, and `general` for the apps, which are
        sized by CPU alone. On-prem nodes are never created by this
        resolver, so this is a DEMAND: something else (bootstrap.sh via
        scripts/check_node_capacity.py) refuses to converge when the
        cluster's real nodes fall short of it.
    """
    nodes = {
        node.use_case: {
            "count": node.count,
            "cpu": node.vcpu,
            "memory_gib": node.ram_gib,
            "disk_gb": node.disk_gib,
        }
        for node in core.nodes.values()
        # A managed Kafka's brokers run on none of these nodes.
        if node.use_case != "kafka-broker" or provider not in MANAGED_PROVIDERS
    }
    replicas = CHART_DEFAULTS["app_replicas"][0]
    nodes["general"] = {
        "count": replicas,
        "cpu": math.ceil(core.pool_vcpu.get("general", 0.0) / replicas),
        "memory_gib": 0,
        "disk_gb": 0,
    }
    return nodes


def _yaml_block(tree: dict[str, object], indent: int = 0) -> list[str]:
    """Render nested maps, scalars and lists -- real YAML, for Helm to read.

    The SSoT files this repo READS carry no lists (scripts/yaml_subset.py), but
    what this function WRITES is consumed by Helm, which needs a real sequence
    for a field like Karpenter's `families` -- a comma scalar there is not a
    list, and Go's `range` over a string walks its characters, not its items.
    """
    lines: list[str] = []
    pad = " " * indent
    for key, value in tree.items():
        if isinstance(value, dict):
            lines.append(f"{pad}{key}:")
            lines.extend(_yaml_block(value, indent + 2))
        elif isinstance(value, (list, tuple)):
            lines.append(f"{pad}{key}:")
            lines.extend(_yaml_list(value, indent + 2))
        elif isinstance(value, bool):
            lines.append(f"{pad}{key}: {str(value).lower()}")
        elif isinstance(value, str):
            lines.append(f'{pad}{key}: "{value}"')
        else:
            lines.append(f"{pad}{key}: {value}")
    return lines


def _yaml_list(items: tuple[object, ...] | list[object], indent: int) -> list[str]:
    """Render a YAML sequence -- the list half `_yaml_block` cannot do alone."""
    pad = " " * indent
    lines: list[str] = []
    for item in items:
        if isinstance(item, dict):
            rendered = _yaml_block(item, indent + 2)
            lines.append(f"{pad}-")
            lines.extend(rendered)
        elif isinstance(item, str):
            lines.append(f'{pad}- "{item}"')
        else:
            lines.append(f"{pad}- {item}")
    return lines


# ---------------------------------------------------------------------------
# Pool classes -- the dynamic node pools, rendered from the same shape entries
# ---------------------------------------------------------------------------

# The chart renderer the classes below are written for (pools.renderer), whose own
# fields sit under each class's `aws` key.
POOL_RENDERER = "karpenter-aws"

# Karpenter's own accepted capacity-type labels -- never a resolver invention.
CAPACITY_TYPE_ON_DEMAND = ("on-demand",)
CAPACITY_TYPE_SPOT_FIRST = ("spot", "on-demand")

# One consolidation posture per workload shape: a pet holds still, elastic
# infra waits out a deploy's convergence, and ci-burst matches the aggressive posture
# compute-shapes.yaml's own comment already commits to ("a 100% disruption
# budget with 60s consolidation is only safe here").
_STATEFUL_CONSOLIDATION = {"policy": "WhenEmpty", "after": "10m"}
# The clock restarts on every pod bind or removal, so twice the readiness gate's 900s
# bound keeps a node a converging deploy filled from being replaced before it is judged.
_ELASTIC_CONSOLIDATION = {"policy": "WhenEmptyOrUnderutilized", "after": "30m"}
_CI_BURST_CONSOLIDATION = {"policy": "WhenEmptyOrUnderutilized", "after": "60s"}

# The pets: a fixed EKS managed node group already carries their floor count
# (build_tfvars), and Karpenter's own budgets stay conservative to match --
# never more than one at a time, mirroring eks.tf's own max_unavailable = 1.
STATEFUL_USE_CASES = ("kafka-broker", "kraft-controller", "clickhouse", "keeper")

# How many nodes each disruption reason may have terminating, per pool class.
# Karpenter takes the most restrictive budget naming a reason and leaves a reason
# no active budget names unlimited, so each class names all three.
_STATEFUL_BUDGETS = {"Underutilized": "0", "Empty": "1", "Drifted": "1"}
_ELASTIC_BUDGETS = {"Underutilized": "25%", "Empty": "25%", "Drifted": "10%"}
# Half the elastic Underutilized budget, rounded down because the CRD takes whole percents.
_CONSERVATIVE_ELASTIC_UNDERUTILIZED = "12%"
# Retryable work, matching compute-shapes.yaml's ci-burst entry: every reason, every node.
_CI_BURST_BUDGETS = ({"nodes": "100%"},)


def _drift_hold(window: MaintenanceWindow) -> dict[str, object]:
    """A zero Drifted budget, active from the window's close until its next open.

    An inactive Karpenter budget allows everything, so drift is held outside the
    window rather than allowed inside it.
    """
    period = window.period_minutes
    opens = (window.weekday or 0) * MINUTES_PER_DAY + window.hour * 60 + window.minute
    closes = (opens + window.minutes) % period
    weekday = "*" if window.weekday is None else str(closes // MINUTES_PER_DAY)
    hours, minutes = divmod(period - window.minutes, 60)
    return {
        "nodes": "0",
        "reasons": ["Drifted"],
        "schedule": f"{closes % 60} {closes % MINUTES_PER_DAY // 60} * * {weekday}",
        "duration": (f"{hours}h" if hours else "") + (f"{minutes}m" if minutes else ""),
    }


def _disruption_budgets(
    use_case: str, disruption: Disruption
) -> list[dict[str, object]]:
    """One pool's Karpenter disruption budgets, per reason, then the drift hold a window adds.

    Args:
        use_case: The workload class the pool exists for.
        disruption: The dial's k8s.disruption posture and window.

    Returns:
        The budget list, in the shape the karpenter-aws NodePool template renders.
    """
    if use_case == "ci-burst":
        return [dict(budget) for budget in _CI_BURST_BUDGETS]
    stateful = use_case in STATEFUL_USE_CASES
    nodes = dict(_STATEFUL_BUDGETS if stateful else _ELASTIC_BUDGETS)
    if disruption.posture == "conservative":
        if not stateful:
            nodes["Underutilized"] = _CONSERVATIVE_ELASTIC_UNDERUTILIZED
        elif disruption.window is None:
            # Conservative replaces a stateful node for drift only inside a window, and there is none.
            nodes["Drifted"] = "0"
    budgets: list[dict[str, object]] = [
        {"nodes": value, "reasons": [reason]} for reason, value in nodes.items()
    ]
    if disruption.window is not None:
        budgets.append(_drift_hold(disruption.window))
    return budgets


_GENERATION_DIGIT = re.compile(r"\d+")


def _dedupe(items: list[str]) -> list[str]:
    """Items in first-seen order, once each.

    A resolved choice's own fallback ladder can repeat a family across sizes
    (the same generation at two vCPU counts never happens, but two different
    generations naming the same family letter can), and Karpenter's
    instance-family requirement wants each family named once.
    """
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _karpenter_families(
    use_case: str, choice: Choice, entry: dict[str, object]
) -> dict[str, int]:
    """The instance families a Karpenter pool admits, chosen family first, each with its generation.

    Karpenter launches the cheapest offering its requirements allow, so every
    family on the list is one it will prefer over the resolver's pick whenever
    it costs less -- an older generation almost always does. The pool admits
    the chosen family alone, and under `cheapest-of` the generations that
    policy compared on price, which is the same comparison Karpenter makes.
    select_shape only considers a type every target zone offers, so the chosen
    family needs no older fallback for a region that lacks it.

    Raises:
        ResolveError: A family carries no generation digit -- the same
            fail-safe select_shape applies to a name it cannot parse, rather
            than emitting a pool Karpenter's own render guard refuses.
    """
    ladder = _dedupe(
        [name.split(".", 1)[0] for name in (choice.instance_type, *choice.fallbacks)]
    )
    generation_of: dict[str, int] = {}
    for family in ladder:
        match = _GENERATION_DIGIT.search(family)
        if not match:
            raise ResolveError(
                f"{use_case}: resolved family {family!r} carries no generation digit -- "
                "a Karpenter pool cannot floor a generation it cannot read"
            )
        generation_of[family] = int(match.group())
    window = str(entry.get("price_generations", "")).strip()
    if choice.price_policy != "cheapest-of" or not window.isdigit():
        return {ladder[0]: generation_of[ladder[0]]}
    compared = sorted(set(generation_of.values()), reverse=True)[: int(window)]
    return {
        family: generation
        for family, generation in generation_of.items()
        if generation in compared
    }


def _karpenter_node_class(
    entry: dict[str, object], choice: Choice
) -> dict[str, object]:
    """This pool's own EC2NodeClass override -- its resolved root volume, and
    RAID0 where the shape's own volume profile asks for one.

    Every pool overrides the chart's own (empty) pools.aws.nodeClass.rootVolume
    default rather than sharing one: the root disk a workload actually carries is
    what select_shape and _size_up_to_carry_the_volumes resolved for IT, and a
    shared default would hide a real difference between pools.
    """
    root = choice.volumes.get("root")
    node_class: dict[str, object] = {}
    if isinstance(root, dict) and root.get("size_gib"):
        node_class["rootVolume"] = {
            "sizeGi": int(root.get("size_gib", 0) or 0),
            "type": str(root.get("type", "gp3")),
            "iops": int(root.get("iops", 0) or 0),
            "throughputMibS": int(root.get("throughput_mib_s", 0) or 0),
        }
    policy = _instance_store_policy(entry)
    if policy is not None:
        node_class["instanceStorePolicy"] = policy
    return node_class


def _pod_floor(choice: Choice, core: Core) -> tuple[int, int] | None:
    """The size a sized pod's pool starts at, because a smaller node sustains less volume speed."""
    if choice.use_case not in core.nodes:
        return None
    return choice.vcpu, math.floor(choice.memory_gib)


def build_pool_classes(
    choices: dict[str, Choice],
    cloud_entry: dict[str, object],
    pool_vcpu: dict[str, float] | None = None,
    disruption: Disruption | None = None,
) -> dict[str, object]:
    """One pool class per EC2-sourced choice, for the POOL_RENDERER renderer.

    A class carries the fields every renderer reads -- arch, capacity types,
    consolidation, the per-reason budgets, expiry, the workload label, taints
    and limits -- and its EC2 families, generation and EC2NodeClass override
    under `aws`. Each class renders from the shape the resolver chose and
    admits that family alone (_karpenter_families), so a new generation reaches
    the pools with the next resolve, as a reviewed diff. msk-broker is the one
    choice this does not cover: MSK runs its own brokers, and there is no EC2
    instance for Karpenter to place.

    Args:
        choices: Every use case this resolve picked a concrete shape for.
        cloud_entry: The cloud's shapes.clouds.<cloud> map, for each use
            case's generation policy and volume profiles.
        pool_vcpu: vCPU a pool's own workloads request (Core.pool_vcpu). A
            pool whose demand needs more of its chosen shape than the sized
            count gets limits for that many nodes instead.
        disruption: The dial's k8s.disruption, which shapes every pool's
            budgets (_disruption_budgets). None is the balanced posture with
            no window.

    Returns:
        `{name: class}`, ready to nest under `pools.classes`, or empty when
        there is nothing for Karpenter to place.

    Raises:
        ResolveError: A chosen instance type carries no generation digit -- the
            same fail-safe select_shape applies to a name it cannot parse,
            rather than emitting a pool Karpenter's own render guard refuses.
    """
    disruption = disruption if disruption is not None else Disruption()
    pools: dict[str, object] = {}
    for use_case, choice in choices.items():
        if use_case == "msk-broker":
            continue
        raw_entry = _at(cloud_entry, "use_cases", use_case)
        entry = raw_entry if isinstance(raw_entry, dict) else {}
        admitted = _karpenter_families(use_case, choice, entry)
        families = list(admitted)
        generations = list(admitted.values())
        policy = str(entry.get("generation_policy", choice.generation_policy))
        pin = str(entry.get("generation_pin", "")).strip()

        if use_case == "ci-burst":
            consolidation = dict(_CI_BURST_CONSOLIDATION)
            capacity_types = list(CAPACITY_TYPE_SPOT_FIRST)
            expire_after = "Never"
        elif use_case in STATEFUL_USE_CASES:
            consolidation = dict(_STATEFUL_CONSOLIDATION)
            capacity_types = list(CAPACITY_TYPE_ON_DEMAND)
            expire_after = "Never"
        else:
            consolidation = dict(_ELASTIC_CONSOLIDATION)
            capacity_types = list(CAPACITY_TYPE_ON_DEMAND)
            expire_after = "720h"

        nodes = max(choice.count, 1)
        demand = (pool_vcpu or {}).get(use_case, 0.0)
        if demand and choice.vcpu:
            # Rounded first, so a float product landing on a whole node is not one node more.
            nodes = max(nodes, math.ceil(round(demand / choice.vcpu, 6)))

        pool: dict[str, object] = {
            "arch": str(entry.get("arch") or "arm64"),
            "capacityTypes": capacity_types,
            "consolidation": consolidation,
            "budgets": _disruption_budgets(use_case, disruption),
            "expireAfter": expire_after,
            "labels": {WORKLOAD_LABEL: use_case},
            # Twice the nodes the sized fleet or the pool's own demand needs, in
            # cpu and memory both, since Karpenter stops at whichever binds first.
            "limits": {
                "cpu": str(int(choice.vcpu * nodes * 2)),
                "memory": f"{round(choice.memory_gib * nodes * 2)}Gi",
            },
        }
        # Karpenter takes the core Kubernetes effect spelling, not the EKS
        # managed node group's NO_SCHEDULE. Omitted on a shared pool, so the
        # chart's own `with $pool.taints` guard has nothing to skip over.
        taints = _workload_taints(use_case, "NoSchedule")
        if taints:
            pool["taints"] = taints
        if choice.pod_floor:
            pool["minVcpu"], pool["minMemoryGib"] = choice.pod_floor
        aws: dict[str, object] = {"families": families}
        if policy == "pinned" and pin:
            # The admitted families' own generations, as an instance_type override can sit off the pin.
            aws["generationIn"] = [str(g) for g in sorted(set(generations))]
        else:
            aws["generationGt"] = str(min(generations) - 1)
        node_class = _karpenter_node_class(entry, choice)
        if node_class:
            aws["nodeClass"] = node_class
        pool["aws"] = aws
        pools[use_case] = pool
    return pools


def _schedulable_cpu_request(vcpu: int, choice: Choice | None, core: Core) -> str:
    """A dedicated pool's CPU request, held to what its shape schedules.

    The kubelet keeps back a share of every core and each DaemonSet takes its own,
    so a request of the shape's whole vCPU never lands. The pod has the node to
    itself, so its limit stays at the sized vCPU and the request only admits it.

    Args:
        vcpu: The workload's sized vCPU.
        choice: The shape resolved for its pool, or None where nothing was resolved.
        core: The sized core, for the DaemonSet allowance.

    Returns:
        A Kubernetes CPU quantity: whole cores when they fit, millicores otherwise.
    """
    if choice is None or not choice.vcpu:
        return str(vcpu)
    schedulable_m = (
        choice.vcpu * 1000 - _kube_reserved_cpu_m(choice.vcpu) - core.daemonset_cpu_m
    )
    if vcpu * 1000 <= schedulable_m:
        return str(vcpu)
    return f"{schedulable_m}m"


def clickhouse_storage(values: dict[str, object]) -> dict[str, object]:
    """The storage model and cache placement a values overlay decided, or nothing.

    Both are fixed at first deploy, so they ride the cluster secret rather than
    wait for a deploy repo, and layer2-data lands them only beside a bucket. A
    cache left on the chart's own pvc default is no decision and is not carried.
    An instance-store cache carries the model with it, cached-object where the
    dial left it to derive, so no overlay can leave the cache with nothing to front.

    Args:
        values: What build_values returned.

    Returns:
        The ``clickhouse`` keys bootstrap.sh carries onto the cluster secret.
    """
    ch = values.get("clickhouse")
    if not isinstance(ch, dict):
        return {}
    out: dict[str, object] = {}
    if "storageModel" in ch:
        out["storageModel"] = ch["storageModel"]
    store = ch.get("objectStore")
    if isinstance(store, dict) and _at(store, "cache", "volume") == "instance-store":
        out["objectStore"] = store
        out.setdefault("storageModel", "cached-object")
    return out


# Keys the data-chart base leaves out. The storage keys are fixed at the first sync
# and ride the cluster secret. The message size is one chain with the apps, which
# never read the base.
DATA_CHART_EXCLUDED = {
    "clickhouse": ("objectStore", "storageModel"),
    "kafka": ("messageMaxBytes",),
}


def data_chart_values(values: dict[str, object]) -> dict[str, object]:
    """The sizing layer2-data reads as its lowest deploy-repo layer, or nothing.

    It sits under the deploy repo's own infra/ overlays, so a deployer's or the
    engine's edit to any key here wins over it.

    Args:
        values: What build_values returned.

    Returns:
        The ``kafka`` and ``clickhouse`` keys, without DATA_CHART_EXCLUDED, and
        ``keda``, which the apps read.
    """
    out: dict[str, object] = {}
    for chart_key, excluded in DATA_CHART_EXCLUDED.items():
        block = values.get(chart_key)
        if not isinstance(block, dict):
            continue
        kept = {key: value for key, value in block.items() if key not in excluded}
        if "pools" not in values and block.get("storageModel") == "cached-object":
            # On-prem may have no bucket yet, and only the chart's own check says so.
            kept["storageModel"] = "cached-object"
        if kept:
            out[chart_key] = kept
    if "keda" in values:
        out["keda"] = values["keda"]
    return out


def _volume_attributes(choice: Choice | None) -> dict[str, object] | None:
    """A bound data volume's VolumeAttributesClass figures, as its claim can't change class."""
    data = choice.volumes.get("data", {}) if choice else {}
    if data.get("type") != "gp3":
        return None
    return {
        "driverName": "ebs.csi.aws.com",
        "parameters": {
            "iops": str(int(float(str(data.get("iops") or 3000)))),
            "throughput": str(
                int(
                    float(str(data.get("throughput_mib_s") or GP3_MIN_THROUGHPUT_MIB_S))
                )
            ),
        },
    }


def _pod_cpu(sized: int, choice: Choice | None) -> str:
    """The CPU limit of a pod that has its node to itself: every core the node has."""
    return str(max(sized, choice.vcpu) if choice else sized)


def build_values(
    core: Core,
    provider: str,
    choices: dict[str, Choice] | None = None,
    cloud_entry: dict[str, object] | None = None,
    storage_model: str = "auto",
    controller_pool: str = "combined",
    disruption: Disruption | None = None,
    broker_scale_in: int | None = None,
) -> dict[str, object]:
    """The chart values overlay -- only keys the charts declare today.

    `choices` and `cloud_entry` are None on a cloud with no live shape
    resolution (onprem, or a stub cloud) -- Karpenter does not run there, and
    the overlay carries no `pools` key at all rather than an empty one.

    `storage_model` is the dial's own override (Dial.storage_model). auto
    writes no clickhouse.storageModel key at all, so the chart derives it from
    whatever objectStore.endpoint the deployment actually carries; an explicit
    cached-object or local is written straight through.

    `controller_pool` is the dial's own kafka.controller_pool. combined writes
    no kafka.controllerPool key at all, so the chart's own combined default
    holds and syncing this fragment onto a live cluster cannot move its
    metadata quorum; separate writes the sized pool with enabled true.

    `disruption` is the dial's own k8s.disruption, which every Karpenter pool's
    budgets follow (build_pool_classes).

    `broker_scale_in` is the dial's own kafka.broker_scale_in cooldown. None
    writes no kafka.autoscaling.scaleIn key, so the chart's own off default
    holds; a number turns scale-in on with that HPA scale-down window.
    """
    broker = core.nodes.get("kafka-broker")
    controller = core.nodes.get("kraft-controller")
    clickhouse = core.nodes.get("clickhouse")
    keeper = core.nodes.get("keeper")

    # The engine creates every topic, whoever runs the brokers.
    kafka: dict[str, object] = {"topicPartitions": core.partitions}
    if broker and provider not in MSK_PROVIDERS:
        kafka["replicas"] = broker.count
        kafka["messageMaxBytes"] = core.message_chain_bytes
        kafka["retention"] = {
            # Two SEPARATE fields, matching the chart's own
            # (assumedConsumerDowntimeH + archiverLagH) x 3600000 formula --
            # core.retention_hours is their SUM, used for the disk-sizing math
            # above, and emitting it under assumedConsumerDowntimeH alone would
            # double the archiver term the moment archiverLagH is ever also set.
            "assumedConsumerDowntimeH": int(core.consumer_downtime_hours),
            "archiverLagH": int(core.archiver_lag_hours),
            "usableFraction": CHART_DEFAULTS["usable_fraction"][0],
        }
        broker_choice = choices.get("kafka-broker") if choices else None
        # The limit is what the kafka chart's thread dials read, so a broker held
        # under its node's cores by the request keeps them.
        kafka["resources"] = {
            "requests": {
                "cpu": _schedulable_cpu_request(broker.vcpu, broker_choice, core),
                "memory": f"{broker.ram_gib}Gi",
            },
            "limits": {
                "cpu": _pod_cpu(broker.vcpu, broker_choice),
                "memory": f"{broker.ram_gib}Gi",
            },
        }
        kafka["storage"] = {"size": f"{broker.disk_gib}Gi"}
        attributes = _volume_attributes(broker_choice)
        if attributes:
            kafka["storage"]["volumeAttributes"] = attributes
        kafka["broker"] = {"networkMbS": CHART_DEFAULTS["broker_network_mb_s"][0]}
        # validate.yaml refuses a KEDA ceiling below kafka.replicas outright --
        # the chart's own static default (6) is right at the floor and wrong
        # the moment the resolved broker count passes it. Twice the resolved
        # count, same headroom convention build_pool_classes already uses
        # for its own NodePool limits, capped at the partition count so a
        # broker added at the ceiling still gets a share (partitions is always
        # a multiple of brokers, so it is never below broker.count either).
        autoscaling: dict[str, object] = {
            "maxBrokers": min(core.partitions, broker.count * 2)
        }
        if core.broker_mb_s_per_vcpu:
            # Never under the sized peak's own share, which would add a broker at the
            # load the cluster was sized for.
            given_vcpu = max(broker.vcpu, broker_choice.vcpu if broker_choice else 0)
            carries = max(
                given_vcpu * core.broker_mb_s_per_vcpu / (1 + core.headroom),
                core.broker_share_mb_s,
            )
            data = broker_choice.volumes.get("data", {}) if broker_choice else {}
            volume_mib_s = float(str(data.get("throughput_mib_s") or 0))
            if volume_mib_s:
                written = volume_mib_s * BYTES_PER_MIB / BYTES_PER_MB
                volume_carries = written / core.broker_copies / (1 + core.headroom)
                carries = min(carries, math.floor(volume_carries))
            autoscaling["bytesInPerBrokerThresholdMBs"] = math.ceil(carries)
        if broker_scale_in is not None:
            autoscaling["scaleIn"] = {
                "enabled": True,
                "cooldownSeconds": broker_scale_in,
            }
        kafka["autoscaling"] = autoscaling
    if controller and controller_pool == "separate":
        kafka["controllerPool"] = {
            # Written only for the dial that asked for a separate pool: the
            # chart's own default is combined, and a fragment that carries no
            # controllerPool key cannot move a live cluster's quorum.
            "enabled": True,
            "replicas": controller.count,
            "resources": {
                "requests": {
                    "cpu": _schedulable_cpu_request(
                        controller.vcpu,
                        choices.get("kraft-controller") if choices else None,
                        core,
                    ),
                    "memory": f"{controller.ram_gib}Gi",
                },
                "limits": {
                    "cpu": str(controller.vcpu * 2),
                    "memory": f"{controller.ram_gib}Gi",
                },
            },
            "storage": {"size": f"{controller.disk_gib}Gi"},
        }

    ch: dict[str, object] = {}
    if clickhouse:
        ch_choice = choices.get("clickhouse") if choices else None
        ch_memory_gib = _clickhouse_memory_gib(core, ch_choice)
        ch["replicas"] = clickhouse.count
        ch["resources"] = {
            "requests": {
                "cpu": _schedulable_cpu_request(clickhouse.vcpu, ch_choice, core),
                "memory": f"{ch_memory_gib}Gi",
            },
            "limits": {
                "cpu": _pod_cpu(clickhouse.vcpu, ch_choice),
                "memory": f"{ch_memory_gib}Gi",
            },
        }
        ch["storage"] = {"size": f"{clickhouse.disk_gib}Gi"}
        ch_attributes = _volume_attributes(ch_choice)
        if ch_attributes:
            ch["storage"]["volumeAttributes"] = ch_attributes
        # The same ratio the RAM above was sized with, so the server's own limit
        # and the container's cannot drift apart.
        ch["serverProfile"] = {
            "maxServerMemoryUsageToRamRatio": core.clickhouse_memory_ratio
        }
        # An r9gd-class AWS shape resolves a "cache" volume from
        # compute-shapes.yaml's clickhouse.volumes.cache (nvme-instance-store):
        # its local NVMe is what the chart's cache.volume: instance-store dial
        # mounts, so the expensive default -- a large gp3 cache on the data PVC
        # -- is never what a populated cloud emits. A choice with no such
        # volume (no populated cloud does this for clickhouse today) falls back
        # to the chart's own pvc default. See docs/deployment/storage.md.
        cache = ch_choice.volumes.get("cache") if ch_choice else None
        if storage_model == "local":
            # The explicit opt-out: keep local storage regardless of any NVMe
            # cache the shape would otherwise carry, so the cache placement
            # and storageModel never disagree -- instance-store needs an
            # object-store cache to place (_storage.tpl's own guard).
            ch["objectStore"] = {"cache": {"volume": "pvc"}}
            ch["storageModel"] = "local"
        elif isinstance(cache, dict) and cache.get("size_gib"):
            # An r9gd-class AWS shape resolves a "cache" volume from
            # compute-shapes.yaml's clickhouse.volumes.cache
            # (nvme-instance-store): its local NVMe is what the chart's
            # cache.volume: instance-store dial mounts, so the expensive
            # default -- a large gp3 cache on the data PVC -- is never what a
            # populated cloud emits. See docs/deployment/storage.md.
            # RAID0 puts containerd's images and the kubelet's own directory on
            # the same NVMe, which kubelet evicts from at 10% free.
            cache_gib = math.floor(
                int(cache["size_gib"]) * core.instance_store_cache_share
            )
            ch["objectStore"] = {
                "cache": {"volume": "instance-store"},
                "cacheSize": f"{cache_gib}Gi",
            }
            if storage_model == "cached-object":
                ch["storageModel"] = "cached-object"
            # auto leaves the key unset: the chart derives cached-object from
            # the endpoint, which a populated cloud carries unconditionally,
            # so the derivation lands on the same answer without the resolver
            # forcing it.
        else:
            # No NVMe cache to place -- the chart's own pvc default applies.
            ch["objectStore"] = {"cache": {"volume": "pvc"}}
            if storage_model == "cached-object":
                ch["storageModel"] = "cached-object"
            # auto leaves the key unset here too, so an on-prem MinIO
            # endpoint (or none) decides rather than the resolver forcing
            # local ahead of it -- the bug this dial fixes.
    if keeper:
        ch["keeper"] = {
            "replicas": keeper.count,
            "storage": {"size": f"{keeper.disk_gib}Gi"},
            "resources": {
                "requests": {"cpu": "500m", "memory": f"{keeper.ram_gib}Gi"},
                "limits": {"cpu": "1", "memory": f"{keeper.ram_gib}Gi"},
            },
        }

    out: dict[str, object] = {}
    if kafka:
        out["kafka"] = kafka
    if ch:
        out["clickhouse"] = ch
    # One consumer a partition, so an app gains nothing past this.
    out["keda"] = {"maxReplicaCount": core.partitions}
    if choices and cloud_entry is not None:
        classes = build_pool_classes(choices, cloud_entry, core.pool_vcpu, disruption)
        if classes:
            out["pools"] = {"renderer": POOL_RENDERER, "classes": classes}
    return out


def cost_bucket(share_pct: float) -> str:
    """One shape line's bucket, from its share of the deployment's compute total."""
    for ceiling, bucket in COST_SHARE_BUCKETS:
        if share_pct < ceiling:
            return bucket
    return "XL"


def compute_bucket(choices: dict[str, Choice]) -> str:
    """The whole deployment's bucket, from the vCPU every chosen shape stands up."""
    return _vcpu_bucket(sum(choice.vcpu * choice.count for choice in choices.values()))


def _vcpu_bucket(vcpu_total: int) -> str:
    for ceiling, bucket in COMPUTE_VCPU_BUCKETS:
        if vcpu_total < ceiling:
            return bucket
    return "XL"


def build_resolved(
    core: Core,
    dial: Dial,
    catalogue: Catalogue | None,
    choices: dict[str, Choice] | None = None,
) -> dict[str, object]:
    """The committed resolved-state document a re-resolve diffs against.

    Carries just enough identity to say what this run resolved -- tier, focus,
    cloud, region -- plus a ``locked`` section: a current value for every
    ``sizing.yaml`` ``locked:`` field this script itself derives.
    ``controller_mode`` is the dial's own ``kafka.controller_pool``, under the
    lock's own name, so a combined-to-separate move is refused without
    ``--migrate``. ``storage_model`` is derived here too, so it is recorded and
    a change to it is refused the same way.

    ``compute_bucket`` is the deployment's own size on the T-shirt scale
    docs/deployment/aws.md#how-costs-are-described defines, laddered by the vCPU
    every shape this resolve picked stands up at the count it picked. It is here
    as well as in the report because the report is prose an operator reads once,
    and this file is what a tool reads later. A deploy repo carries this file, so
    it carries a bucket and never a rate. Compute only: EBS and the managed
    broker's storage are usage-based, and the Karpenter-backed pools hold nodes
    only while they run, so the bucket is a sized ceiling and not an idle load.
    """
    locked: dict[str, object] = {
        "partition_count": core.partitions,
        "cloud_token": dial.cloud,
        "kafka_provider": dial.kafka_provider,
        "storage_model": dial.storage_model,
        "controller_mode": dial.controller_pool,
        "clickhouse_mode": "external" if dial.clickhouse_external else "in_cluster",
    }
    if catalogue is not None:
        locked["az_count"] = len(catalogue.azs)
    doc: dict[str, object] = {
        "name": dial.name,
        "tier": core.tier,
        "focus": core.focus,
        "cloud": dial.cloud,
        "region": catalogue.region if catalogue is not None else dial.region,
        "estimated": core.estimated,
        "ingest_gb_per_day": round(core.ingest_gb_per_day, 1),
        "resolved": datetime.now(UTC).date().isoformat(),
    }
    if choices:
        doc["compute_bucket"] = compute_bucket(choices)
    doc["locked"] = locked
    # Floors for the next resolve, because a running cluster can't give these back.
    sized: dict[str, object] = {}
    for use_case, node in core.nodes.items():
        choice = (choices or {}).get(use_case)
        if use_case == "kafka-broker":
            choice = (choices or {}).get("msk-broker", choice)
        data = choice.volumes.get("data", {}) if choice else {}
        figures = {
            "replicas": node.count,
            "disk_gb": node.disk_gib,
            "cpu": node.vcpu,
            "memory": node.ram_gib,
            "pod_memory": _clickhouse_memory_gib(core, choice)
            if use_case == "clickhouse"
            else 0,
            "iops": data.get("iops"),
            "throughput_mibs": data.get("throughput_mib_s"),
            "machine_vcpu": choice.vcpu if choice else 0,
            "machine_gib": choice.memory_gib if choice else 0,
        }
        for what, value in figures.items():
            if value:
                name = f"{_LIVE_WORKLOADS[use_case]}_{_LIVE_FIGURES[what]}"
                sized[name] = int(float(str(value)))
    broker = core.nodes.get("kafka-broker")
    combined = dial.controller_pool != "separate"
    if broker is not None and dial.kafka_provider == "strimzi" and combined:
        # The quorum runs on the brokers.
        sized["controller_replicas"] = broker.count
    doc["sized"] = sized
    return doc


@dataclass(frozen=True, slots=True)
class LockedChange:
    """One locked field whose value moved between a previous resolve and this one."""

    field: str
    old: str
    new: str
    reason: str


def find_locked_changes(
    sizing: dict[str, object], previous: dict[str, object], resolved: dict[str, object]
) -> list[LockedChange]:
    """Which of sizing.yaml's locked fields moved between two resolved documents.

    Only a field present in BOTH documents' ``locked`` section is compared: one
    absent from either side is a field this script does not derive (see
    ``build_resolved``) and there is nothing to diff it against, so it is
    skipped rather than reported as a change.
    """
    locked = _at(sizing, "locked")
    if not isinstance(locked, dict):
        return []
    previous_locked = _at(previous, "locked")
    resolved_locked = _at(resolved, "locked")
    if not isinstance(previous_locked, dict) or not isinstance(resolved_locked, dict):
        return []
    changes: list[LockedChange] = []
    for name, reason in locked.items():
        if name not in previous_locked or name not in resolved_locked:
            continue
        if name == "partition_count":
            # Growth is allowed, and size_core never goes under the previous count.
            continue
        old_value = str(previous_locked[name])
        new_value = str(resolved_locked[name])
        if old_value != new_value:
            changes.append(
                LockedChange(
                    field=name, old=old_value, new=new_value, reason=str(reason)
                )
            )
    return changes


def _ratio_table(core: Core) -> list[str]:
    """Every ratio the derivation used, with its confidence and its source."""
    lines = ["| Ratio | Value | Confidence | Source |", "|---|---|---|---|"]
    seen: set[str] = set()
    for ratio in core.used:
        if ratio.path in seen:
            continue
        seen.add(ratio.path)
        lines.append(
            f"| `{ratio.path}` | {ratio.value} {ratio.unit} | {ratio.confidence} | "
            f"{ratio.source} ({ratio.read}) |"
        )
    return lines


# The three states a target overlay may put a dial in -- see sizing/targets/.
TARGET_DIAL_STATES = ("blocked", "renamed", "managed")


def _target_overlay_section(overlay_path: Path, target: str) -> list[str]:
    """The per-target dial matrix, read from sizing/targets/<target>.yaml.

    Every dial a target's own provider or contract changes carries one of
    three states -- blocked, renamed or managed -- with the one-sentence
    reason a re-size and this report both trust. Absent, the section says so
    rather than implying nothing was dropped on that target's account.
    """
    if not overlay_path.is_file():
        return [
            "",
            "A per-target dial matrix -- `blocked` / `renamed` / `managed` with the reason for each"
            f" -- is read from `{overlay_path.relative_to(REPO_ROOT)}` when one exists. There is none"
            f" for `{target}`, so the locked fields above are the whole list and nothing was dropped"
            " on a target's account.",
        ]
    overlay = _load(overlay_path)
    status = str(overlay.get("status", "")).strip()
    lines = [
        "",
        f"Per-target dial matrix from `{overlay_path.relative_to(REPO_ROOT)}`"
        + (f" -- **{status}**." if status else "."),
        "",
    ]
    dials = {name: body for name, body in overlay.items() if isinstance(body, dict)}
    if not dials:
        lines.append("No dials recorded for this target.")
        return lines
    lines += ["| Dial | State | Reason |", "|---|---|---|"]
    for name, body in sorted(dials.items()):
        state = str(body.get("state", "")).strip() or "?"
        reason = str(body.get("reason", "")).strip()
        lines.append(f"| `{name}` | {state} | {reason} |")
    return lines


def build_report(
    core: Core,
    dial: Dial,
    choices: dict[str, Choice],
    findings: list[Finding],
    sizing: dict[str, object],
    catalogue: Catalogue | None,
) -> str:
    """The human-readable sizing report -- what was sized, and on what evidence."""
    lines = [
        f"# Sizing report -- {dial.name}, {core.tier} tier, {core.focus} focus",
        "",
        f"Resolved {datetime.now(UTC).date().isoformat()} from `sizing/sizing.yaml` and "
        f"`shapes/compute-shapes.yaml` for cloud `{dial.cloud}`"
        + (f", region `{catalogue.region}`" if catalogue else "")
        + ".",
        "",
        "## What it was sized for",
        "",
    ]
    if core.estimated:
        lines += [
            f"- Estimate: **{core.ingest_gb_per_day:,.0f} GB/day** (`sizing.ingest_gb_per_day`), "
            f"which is {core.avg_mb_s:,.1f} MB/s on average.",
            f"- Peak factor **{core.peak_factor:g}x** -- log volume is diurnal, so the "
            f"brokers are sized for {core.peak_mb_s:,.1f} MB/s, and ClickHouse and storage for the average.",
            f"- Focus **{core.focus}**: {core.headroom:.0%} headroom over the sized peak, so the "
            f"brokers are built for {core.required_mb_s:,.1f} MB/s of compressed batches.",
        ]
    else:
        lines += [
            "- **No estimate.** The tyre-kick floor applies: the smallest shape that runs the "
            "canonical profile without an OOM.",
        ]
        if core.carried_mb_s:
            lines.append(
                f"- It carries about **{core.carried_mb_s:,.1f} MB/s** "
                f"({core.carried_mb_s * SECONDS_PER_DAY * BYTES_PER_MB / BYTES_PER_GB:,.0f} GB/day). "
                "That is REPORTED, not targeted -- it is what the floor happens to do."
            )
    lines += [
        "",
        "The estimate sizes INGEST. It cannot size query capacity: hunts and engine queries are "
        "the other half of ClickHouse CPU, and the focus dial is what buys their headroom.",
        "",
        "## The nodes",
        "",
        "| Workload | Count | vCPU | RAM GiB | Disk GiB | Why |",
        "|---|---|---|---|---|---|",
    ]
    overridden_use_cases = {override.use_case for override in core.overridden}
    for node in core.nodes.values():
        why = node.why
        if node.use_case in overridden_use_cases:
            why = f"{why} -- overridden by the deployer, see below"
        lines.append(
            f"| {node.use_case} | {node.count} | {node.vcpu} | {node.ram_gib or '--'} | "
            f"{node.disk_gib or '--'} | {why} |"
        )

    if choices:
        lines += [
            "",
            "## The shapes, and what they cost",
            "",
            "| Workload | Type | vCPU | RAM GiB | Generation | Policy | Cost |",
            "|---|---|---|---|---|---|---|",
        ]
        monthly = {
            use_case: choice.price_usd_hour * HOURS_PER_MONTH * choice.count
            for use_case, choice in choices.items()
        }
        total = sum(monthly.values())
        for use_case, choice in choices.items():
            share = monthly[use_case] / total * 100 if total else 0.0
            lines.append(
                f"| {choice.use_case} | `{choice.instance_type}` | {choice.vcpu} | "
                f"{choice.memory_gib:,.0f} | {choice.generation} "
                f"({choice.physical_processor or 'unnamed'}) | {choice.generation_policy} / "
                f"{choice.price_policy} | {cost_bucket(share)} |"
            )
        lines.append(f"| **total compute** | | | | | | **{compute_bucket(choices)}** |")
        lines += [
            "",
            "Costs are T-shirt buckets on the scale "
            "`docs/deployment/aws.md#how-costs-are-described` defines, never figures: each shape "
            "line is its share of this deployment's compute, and the total row is the deployment "
            "itself on a vCPU ladder. On-demand Linux prices from the AWS Pricing API choose the "
            "shapes and are never printed -- that API is also the only source naming the Graviton "
            "generation, since EC2's `ProcessorInfo` does not, and a candidate with no price "
            "fails the selection rather than winning it silently.",
        ]

    lines += [
        "",
        "## Partitions and retention",
        "",
        f"- Partitions: **{core.partitions}**, a multiple of the broker count so 3, 6 and 12 "
        "brokers all divide it evenly. It only ever grows.",
        f"- Retention: **{core.retention_hours:g} hours** "
        f"(`log.retention.ms = {core.retention_ms:,}`), from how long a consumer may be down plus "
        "dfe-archiver's lag. Kafka is the buffer; the archive is object storage.",
    ]
    # The managed-Kafka modules set time retention alone.
    if core.retention_bytes and dial.kafka_provider not in MANAGED_PROVIDERS:
        lines.append(
            f"- `log.retention.bytes = {core.retention_bytes:,}` per partition, so time retention "
            "cannot overrun the PVC."
        )
    lines += [
        f"- The message chain is ONE number, **{core.message_chain_bytes:,} bytes**: broker, topic, "
        "producer and consumer move together or a large event is lost at whichever link stayed "
        "behind.",
        "",
        "## Where the ceiling is",
        "",
    ]
    cap = _ratio(sizing, "ceilings", "generator_cap")
    lines.append(
        f"- The generator is capped at **{float(cap.value):,.0f} GB/day**. Above it the resolver "
        "REFUSES and prints the professional-services message; it never extrapolates."
    )
    if dial.kafka_tier:
        service = f"{dial.kafka_provider.removesuffix('-cloud')}-{dial.kafka_tier}"
        limits = [
            ratio
            for ratio in core.used
            if ratio.path.startswith(f"kafka.{dial.kafka_provider}.")
        ]
        ceiling = _service_ceiling(sizing, dial.kafka_provider, dial.kafka_tier)
        lines.append(
            f"- `{service}` takes {ceiling:,.0f} MB/s of compressed batches in "
            f"({limits[0].source})."
        )
    if "clickhouse" in core.nodes:
        shard = _ratio(sizing, "ceilings", "clickhouse_shard_vcpu")
        lines.append(
            f"- ClickHouse is one shard, so its largest machine ({shard.number:,.0f} vCPU) is the "
            "top. ClickHouse Cloud goes past it."
        )
    lines.append(f"- {_at(sizing, 'ceilings', 'professional_services_message')}")

    lines += ["", "## The dials this target manages or locks", ""]
    locked = _at(sizing, "locked")
    if isinstance(locked, dict):
        lines += ["| Locked field | Why a re-size refuses it |", "|---|---|"]
        for name, reason in locked.items():
            lines.append(f"| `{name}` | {reason} |")
    overlay_path = TARGETS_DIR / f"{dial.target}.yaml"
    lines += _target_overlay_section(overlay_path, dial.target)

    if dial.cloud == "onprem":
        lines += ["", "## On-prem node requirements", ""]
        lines += [
            "We do not create these nodes, so this is a DEMAND. Bootstrap refuses to converge "
            "when the cluster's real nodes fall short of it.",
            "",
            "| Node class | How many | vCPU each | RAM GiB each | Disk GiB each |",
            "|---|---|---|---|---|",
        ]
        for use_case, node in build_node_requirements(
            core, dial.kafka_provider
        ).items():
            lines.append(
                f"| {use_case} | {node['count']} | {node['cpu']} | "
                f"{node['memory_gib'] or '--'} | {node['disk_gb'] or '--'} |"
            )
        lines += [
            "",
            (
                "`sizing.allow_undersized: true` OVERRIDES the refusal. THE WARNING STANDS: the "
                "deployment will run on nodes smaller than the ratios demand, and the first thing "
                "to give is the broker under peak, not a graceful degradation."
            )
            if dial.allow_undersized
            else (
                "Bootstrap REFUSES when a node falls short, with this table printed. "
                "`sizing.allow_undersized: true` overrides it, and the warning is stated in this "
                "report rather than buried in a log line."
            ),
        ]

    if core.overridden:
        lines += [
            "",
            "## Overridden by the deployer",
            "",
            "Set by hand in `sizing.overrides`, over what the ratios derived. Every one of these "
            "still went through the assertions below -- an override is a different answer, not an "
            "exemption from the ceilings.",
            "",
            "| Workload | Field | Derived | Applied |",
            "|---|---|---|---|",
        ]
        for override in core.overridden:
            lines.append(
                f"| {override.use_case} | `{override.what}` | {override.derived} | "
                f"**{override.applied}** |"
            )

    lines += ["", "## Assertions", ""]
    if findings:
        lines += ["| Rule | Workload | Finding |", "|---|---|---|"]
        for finding in findings:
            lines.append(
                f"| {finding.rule}{'' if finding.fatal else ' (warn)'} | {finding.use_case} | "
                f"{finding.message} |"
            )
    else:
        lines.append(
            "None. Every volume profile sits inside its size-derived ceiling and inside the "
            "instance's sustained baseline, and no sustained workload landed on a burstable size."
        )

    lines += ["", "## Every ratio this used", ""]
    lines += _ratio_table(core)
    lines += [
        "",
        "A ratio at `rule-of-thumb` or `benchmark-named-hardware` is a labelled estimate, not a "
        "measurement. `sizing.yaml` names the ten-minute spot test that would promote each one.",
        "",
    ]
    for note in core.notes:
        lines.append(f"> {note}")
        lines.append("")
    return "\n".join(lines) + "\n"


def _resolve_standalone(
    cloud_entry: dict[str, object],
    dial: Dial,
    core: Core,
    catalogue: Catalogue,
    focus_generation: str,
    notes: list[str],
) -> dict[str, Choice]:
    """Resolve each STANDALONE_USE_CASES entry against the cloud's API.

    One instance each, off the shape's own floor size, with the deployer's
    sizing.overrides applied. No cap assertion runs: the instance carries no
    sized workload for a volume or instance ceiling to starve.

    Args:
        cloud_entry: The cloud's shapes.clouds.<cloud> map.
        dial: The dial, for its overrides.
        core: The sized core, for the root-volume demand and the override record.
        catalogue: The cloud's answers.
        focus_generation: The focus level's generation policy.
        notes: Selection notes, appended to in place for the report.

    Returns:
        The chosen shape per use case; a use case the cloud names no EC2 source
        for is noted and left out.

    Raises:
        ResolveError: The cloud has no entry for a standalone use case, or no
            candidate meets its floor.
    """
    resolved: dict[str, Choice] = {}
    for use_case in STANDALONE_USE_CASES:
        entry = _at(cloud_entry, "use_cases", use_case)
        if not isinstance(entry, dict):
            raise ResolveError(f"{dial.cloud} has no {use_case} shape entry")
        source = str(entry.get("source", ""))
        if source != "ec2":
            notes.append(
                f"{use_case} resolves against {source}, not an API this resolver reads"
            )
            continue
        demand = Node(use_case, 1, 0, 0, 0, 0, 0, "one instance, launched on demand")
        choice = select_shape(
            use_case,
            entry,
            demand,
            catalogue,
            focus_generation,
            notes,
            core.root_volume_demand_mib_s,
            core.root_volume_demand_iops,
            core=core,
        )
        _apply_shape_overrides(choice, dial.overrides, core, catalogue)
        resolved[use_case] = choice
    return resolved


def _data_charts(out: Path, tier: str, values: dict[str, object]) -> tuple[Path, str]:
    """Return the path and text of the sizing layer2-data reads under infra/."""
    lines = [
        "## Written by scripts/resolve_sizing.py -- do not edit by hand.",
        "## layer2-data reads this under the deploy repo's infra/ overlays, which win over it.",
        "",
        *_yaml_block(values),
    ]
    path = out / "sizing" / f"{tier}.data-charts.values.yaml"
    return path, "\n".join(lines) + "\n"


def resolves(tier: str, cloud: str) -> bool:
    """Return True when `resolve` has an answer for this tier on this cloud."""
    if tier == SCALE_TIER:
        return True
    status = _scalar(_load(SHAPES_FILE), "clouds", cloud, "status")
    return tier in FIXED_TIERS and status == "populated"


def _runs_broker(dial: Dial) -> bool:
    """Return True when a fixed tier puts a broker pod on the general machine."""
    return dial.tier != "slim" and dial.kafka_provider in ("strimzi", "redpanda")


def _refuse_fixed(dial: Dial) -> None:
    """Refuse a dial the tier's charts or the AWS root can't build.

    Raises:
        ResolveError: The field, and what to set instead.
    """
    name = TIER_NAMES[dial.tier]
    if dial.storage_model == "local":
        raise ResolveError(
            f"sizing.storage_model local: {name} keeps ClickHouse's data in object storage on "
            f"{dial.cloud}. Set it to auto, or take {TIER_NAMES[SCALE_TIER]} "
            f"(profile: {SCALE_TIER})"
        )
    if dial.tier == "slim" and dial.kafka_provider in MSK_PROVIDERS:
        raise ResolveError(
            f"kafka.provider msk: {name} runs no Kafka. Set it to strimzi, which builds nothing "
            f"here, or take {TIER_NAMES['single']} (profile: single)"
        )
    if not dial.node_pools:
        raise ResolveError(
            "node_pools is empty, and the cluster starts on a managed pool. Copy "
            "node_pools.system from deployment.example.yaml"
        )


def _fixed_requests(sizing: dict[str, object], dial: Dial) -> tuple[int, int]:
    """Return the CPU in millicores and memory in MiB a fixed tier's pods request."""
    floors = ("floors", "fixed_tiers", dial.tier)
    cpu_m = _ratio(sizing, *floors, "pods_cpu_millicores").number
    memory_mib = _ratio(sizing, *floors, "pods_memory_mib").number
    if dial.clickhouse_external:
        cpu_m -= CHART_DEFAULTS["clickhouse_request_cpu_m"][0]
        memory_mib -= CHART_DEFAULTS["clickhouse_request_memory_mib"][0]
    if _runs_broker(dial):
        cpu_m += _ratio(sizing, *floors, "broker_cpu_millicores").number
        memory_mib += _ratio(sizing, *floors, "broker_memory_mib").number
    return int(cpu_m), int(memory_mib)


def _pod_cpu_room_m(vcpu: int, core: Core) -> int:
    """Return the millicores a node leaves for pods after the kubelet and DaemonSets."""
    return vcpu * 1000 - _kube_reserved_cpu_m(vcpu) - core.daemonset_cpu_m


def _fixed_core(sizing: dict[str, object], dial: Dial) -> Core:
    """Build a fixed tier's requirement: one general node for its pods, and any MSK broker."""

    def take(*path: str) -> float:
        return _ratio(sizing, *path).number

    gb_per_day = dial.ingest_gb_per_day or 0.0
    avg_mb_s = gb_per_day * BYTES_PER_GB / SECONDS_PER_DAY / BYTES_PER_MB
    peak_factor = dial.peak_factor or take("event", "peak_factor")
    headroom = take("focus", dial.focus, "headroom")
    downtime_hours = take("retention", "assumed_consumer_downtime_hours")
    lag_hours = dial.archiver_lag_hours or 0.0
    if dial.managed_retention_hours is not None:
        downtime_hours, lag_hours = dial.managed_retention_hours, 0.0
    core = Core(
        tier=dial.tier,
        focus=dial.focus,
        retention_hours=downtime_hours + lag_hours,
        consumer_downtime_hours=downtime_hours,
        archiver_lag_hours=lag_hours,
        headroom=headroom,
        estimated=dial.ingest_gb_per_day is not None,
        ingest_gb_per_day=gb_per_day,
        avg_mb_s=avg_mb_s,
        peak_mb_s=avg_mb_s * peak_factor,
        peak_factor=peak_factor,
        required_mb_s=avg_mb_s * peak_factor * (1 + headroom),
        carried_mb_s=0.0,
        daemonset_cpu_m=int(take("floors", "daemonset_cpu_millicores")),
        daemonset_memory_mib=int(take("floors", "daemonset_memory_mib")),
        node_memory_overhead=take("floors", "node_memory_overhead_fraction"),
        node_max_pods=_max_pods(take),
        root_volume_demand_mib_s=take("floors", "root_volume_demand_mib_s"),
        root_volume_demand_iops=int(take("floors", "root_volume_demand_iops")),
    )
    cpu_m, memory_mib = _fixed_requests(sizing, dial)
    vcpu = next(n for n in itertools.count(1) if _pod_cpu_room_m(n, core) >= cpu_m)
    core.nodes["general"] = Node(
        "general", 1, vcpu, math.ceil(memory_mib / 1024), 0, 0, 0, "one of everything"
    )
    if dial.kafka_provider in MSK_PROVIDERS:
        least = _ceil_to_multiple(int(take("floors", "kafka_brokers")), dial.az_count)
        core.nodes["kafka-broker"] = Node(
            "kafka-broker",
            _whole_or_zero(_load(dial.path), "kafka", "msk", "broker_count") or least,
            int(take("floors", "kafka_broker_vcpu")),
            int(take("floors", "kafka_broker_ram_gib")),
            0,
            0,
            0,
            "MSK's floor, with a broker in each zone",
        )
    return core


def _hand_set_disk(dial: Dial) -> tuple[str, int | None]:
    """Return the field that sets a fixed tier's broker volume, and its GiB if set."""
    if dial.kafka_provider in MSK_PROVIDERS:
        path = ("kafka", "msk", "broker_storage_gib")
        gib = _dial_number(_load(dial.path), *path, above_zero=True, whole=True)
        return ".".join(path), None if gib is None else int(gib)
    raw = dial.overrides.get("kafka-broker", {}).get("disk_gb")
    field = "sizing.overrides.kafka-broker.disk_gb"
    return field, None if raw is None else _whole("kafka-broker", "disk_gb", raw)


def _fixed_rates(
    sizing: dict[str, object], dial: Dial, core: Core, vcpus: dict[str, int]
) -> tuple[dict[str, float], int]:
    """Return the average MB/s each part of a fixed tier carries, and each broker's GiB.

    ClickHouse and an in-cluster broker are each rated on the CPU the general
    machine has left after every request, up to the pod's limit, an MSK broker on
    its own machines, and a bought Kafka by its tier's limit. The broker's volume
    holds ClickHouse's rate for the whole retention, or the estimate's where
    ClickHouse is external, unless the dial sets it, and is 0 where there is none
    to size. `vcpus` is by use case.
    """
    room_m = _pod_cpu_room_m(vcpus["general"], core) - _fixed_requests(sizing, dial)[0]
    spare = max(room_m, 0) / 1000
    carried: dict[str, float] = {}
    growth = _ratio(sizing, "event", "enrichment_growth_factor").number
    share = dial.transformed_share or 0.0
    if not dial.clickhouse_external:
        vcpu = min(spare, CHART_DEFAULTS["clickhouse_cpu_limit"][0])
        vcpu_per_mb_s = _clickhouse_vcpu_per_mb_s(
            lambda *path: _ratio(sizing, *path).number, core.focus, core.headroom, 1
        )
        # It stores an event once, enriched where a transform rewrote it.
        carried["ClickHouse"] = vcpu / vcpu_per_mb_s / (1 + share * (growth - 1))
    broker = core.nodes.get("kafka-broker")
    copies = 1 + share * growth
    wire_share = copies / _ratio(sizing, "event", "kafka_wire_compression").number
    peak = core.peak_factor * (1 + core.headroom)
    if not broker and not _runs_broker(dial):
        if dial.tier == "single" and dial.kafka_provider.endswith("-cloud"):
            ceiling = _service_ceiling(sizing, dial.kafka_provider, dial.kafka_tier)
            carried[dial.kafka_provider] = ceiling / peak / wire_share
        return carried, 0

    def rate(name: str) -> float:
        return _ratio(sizing, "kafka", dial.kafka_provider, name).number

    if broker:
        vcpu = broker.count * vcpus.get("msk-broker", broker.vcpu)
    else:
        vcpu = min(spare, CHART_DEFAULTS[f"{dial.kafka_provider}_cpu_limit"][0])
    carried["the broker"] = vcpu * rate("mb_s_per_vcpu") / peak / wire_share
    if dial.kafka_provider == "msk-express":
        return carried, 0
    brokers = broker.count if broker else 1
    log = BrokerLog(
        core.retention_hours,
        wire_share,
        # One in-cluster broker keeps one copy.
        rate("replication_disk_factor") if broker else 1,
        rate("disk_headroom"),
    )
    disk_gib = _hand_set_disk(dial)[1]
    if disk_gib is None:
        held = carried.get("ClickHouse", min(core.avg_mb_s, carried["the broker"]))
        disk_gib = max(
            CHART_DEFAULTS["kafka_broker_disk_gib"][0],
            math.ceil(log.held_gib(held) / brokers),
        )
        if broker:
            disk_gib = min(disk_gib, int(rate("volume_max_gib")))
    carried[VOLUME_BOUND] = log.carried_mb_s(brokers * disk_gib)
    return carried, disk_gib


def _slowest(tier: str, rates: dict[str, float]) -> tuple[str, float, str]:
    """Return the part that sets a fixed tier's rate, its GB a day, and the sentence."""
    name = TIER_NAMES[tier]
    if not rates:
        return "", math.inf, f"{name} carries what your external ClickHouse takes"
    slowest = min(rates, key=lambda part: rates[part])
    gb_per_day = rates[slowest] * SECONDS_PER_DAY * BYTES_PER_MB / BYTES_PER_GB
    return (
        slowest,
        gb_per_day,
        f"{name} carries about {gb_per_day:,.0f} GB/day, set by {slowest}",
    )


def fixed_tier_rate(dial_path: Path) -> str | None:
    """Return the sentence a fixed tier's report will state its rate in, before a resolve.

    None for Large, for a cloud with no shapes, and where the dial names the machine.

    Raises:
        ResolveError: The resolve would refuse the dial.
    """
    dial = read_dial(dial_path)
    if dial.tier not in FIXED_TIERS or not resolves(dial.tier, dial.cloud):
        return None
    _refuse_fixed(dial)
    if {"general", "msk-broker"} & set(dial.overrides):
        return None
    sizing = _load(SIZING_FILE)
    core = _fixed_core(sizing, dial)
    # A general-purpose machine's vCPU is a power of two.
    vcpu = 2 ** math.ceil(math.log2(core.nodes["general"].vcpu))
    return _slowest(dial.tier, _fixed_rates(sizing, dial, core, {"general": vcpu})[0])[
        2
    ]


def _above_the_rate(
    sizing: dict[str, object], dial: Dial, raise_field: str | None
) -> str:
    """Return what to take where the estimate is above a fixed tier's rate."""
    gb_per_day = dial.ingest_gb_per_day or 0.0
    if gb_per_day > _ratio(sizing, "ceilings", "generator_cap").number:
        return str(_scalar(sizing, "ceilings", "professional_services_message"))
    larger = FIXED_TIERS[dial.tier]
    advice = f"Take {TIER_NAMES[larger]} (profile: {larger})"
    shard = _ratio(sizing, "ceilings", "clickhouse_in_cluster_gb_per_day").number
    if gb_per_day > shard and not dial.clickhouse_external:
        advice += " with ClickHouse Cloud (clickhouse.mode: external)"
    return advice + (f", or raise {raise_field}" if raise_field else "")


def _with_broker_volume(
    sizing: dict[str, object], dial: Dial, general: Choice, disk_gib: int
) -> tuple[Choice, list[Finding]]:
    """Return the general machine with its broker's claim, and A9 for an MSK volume."""
    if disk_gib and _runs_broker(dial):
        claim = {
            "type": "gp3",
            "size_gib": disk_gib,
            "iops": GP3_MIN_IOPS,
            "throughput_mib_s": GP3_MIN_THROUGHPUT_MIB_S,
        }
        return replace(general, volumes=general.volumes | {"kafka-broker": claim}), []
    if disk_gib:
        max_gib = _ratio(sizing, "kafka", dial.kafka_provider, "volume_max_gib").number
        if disk_gib > max_gib:
            way_out = "kafka.msk.broker_count is what adds more"
            return general, [_msk_volume_finding(disk_gib, max_gib, way_out)]
    return general, []


def _fixed_pools(
    sizing: dict[str, object],
    general: Choice,
    cloud_entry: dict[str, object],
    disruption: Disruption,
) -> dict[str, object]:
    """Build a fixed tier's one Karpenter pool, disrupted the way a stateful pool is."""
    machines = _ratio(sizing, "floors", "fixed_tiers", "pool_limit_machines").number
    classes = build_pool_classes({"general": general}, cloud_entry, None, disruption)
    # The pool holds the only ClickHouse and broker, so it follows their pools' rule.
    classes["general"] = {
        **dict(classes["general"]),  # type: ignore[call-overload]
        "consolidation": dict(_STATEFUL_CONSOLIDATION),
        "budgets": _disruption_budgets("clickhouse", disruption),
        "expireAfter": "Never",
        "limits": {
            "cpu": str(int(general.vcpu * machines)),
            "memory": f"{round(general.memory_gib * machines)}Gi",
        },
    }
    return {"renderer": POOL_RENDERER, "classes": classes}


def _fixed_report(
    dial: Dial,
    machines: dict[str, Choice],
    requests: tuple[int, int],
    carried: str,
    lines: list[str],
) -> str:
    """Build a fixed tier's report: its machines, its pods' requests and its rate."""
    rows = [
        f"| {name} | {c.instance_type} | {c.vcpu} | {c.memory_gib:g} |"
        for name, c in machines.items()
    ]
    return "\n".join(
        [
            f"# {TIER_NAMES[dial.tier]} ({dial.tier}) on {dial.cloud}",
            "",
            "| Machine | Type | vCPU | GiB |",
            "|---|---|---|---|",
            *rows,
            "",
            f"- The general machine's pods request {requests[0]:,}m CPU and {requests[1]:,} MiB.",
            f"- {carried}.",
            *(f"- {line}" for line in lines),
            "",
        ]
    )


def _run_fixed(
    args: argparse.Namespace,
    sizing: dict[str, object],
    shapes: dict[str, object],
    dial: Dial,
) -> int:
    """Resolve slim or single: fixed pools through scale's own selection and writer."""
    cloud_entry = _at(shapes, "clouds", dial.cloud)
    if not isinstance(cloud_entry, dict) or cloud_entry.get("status") != "populated":
        raise ResolveError(TIER_REFUSAL.format(tier=dial.tier))
    _refuse_fixed(dial)
    for use_case, fields in dial.overrides.items():
        own_disk = use_case == "kafka-broker" and _runs_broker(dial)
        taken = "disk_gb" if own_disk else "instance_type"
        for name in set(fields) - {taken}:
            raise ResolveError(
                f"sizing.overrides.{use_case}.{name}: {dial.tier} takes {taken} alone"
            )
    region = args.region or dial.region or "us-west-2"
    if args.live:
        catalogue = fetch_live(region, dial.az_count)
    elif args.fixtures:
        catalogue = fetch_fixtures(args.fixtures, region, dial.az_count)
    else:
        raise ResolveError(
            f"{dial.cloud} is a populated cloud, so the resolve needs an API: pass --live or "
            f"--fixtures <dir>"
        )
    core = _fixed_core(sizing, dial)
    spend_warn, gp3_price = _spend_check(shapes, dial, catalogue.region, core.notes)
    generation, _storage = _focus_policies(sizing, core.focus)
    root_demand = (core.root_volume_demand_mib_s, core.root_volume_demand_iops)
    choices: dict[str, Choice] = {}
    findings: list[Finding] = []
    wanted = ["eks-system", "general"]
    if dial.kafka_provider in MSK_PROVIDERS:
        wanted.append("msk-broker")
    for use_case in wanted:
        entry = _at(cloud_entry, "use_cases", use_case)
        if not isinstance(entry, dict):
            raise ResolveError(f"{dial.cloud} has no {use_case} shape entry")
        node = core.nodes.get(BROKER_DEMAND.get(use_case, use_case))
        # The dial's own managed groups, which run the system machines.
        groups = [p for p in dial.node_pools.values() if p["shape_ref"] == use_case]
        count = sum(int(str(group["desired_size"])) for group in groups) or 1
        demand = node or Node(use_case, count, 0, 0, 0, 0, 0, "cluster overhead")
        if use_case == "msk-broker":
            choice = select_msk_shape(
                use_case,
                entry,
                demand,
                catalogue,
                *root_demand,
                standard=dial.kafka_provider == "msk-standard",
                sizing=sizing,
            )
        else:
            choice = select_shape(
                use_case,
                entry,
                demand,
                catalogue,
                generation,
                core.notes,
                *root_demand,
                core=core,
            )
        _apply_shape_overrides(choice, dial.overrides, core, catalogue, entry, demand)
        choice.pod_floor = _pod_floor(choice, core)
        choices[use_case] = choice
        findings += assert_schedulable(choice, node, core)
    standalone = _resolve_standalone(
        cloud_entry, dial, core, catalogue, generation, core.notes
    )
    machines = {**choices, **standalone}
    sized = {*machines, "kafka-broker"} if _runs_broker(dial) else set(machines)
    for use_case in set(dial.overrides) - sized:
        raise ResolveError(
            f"sizing.overrides.{use_case}: {dial.tier} builds no {use_case} machine"
        )

    vcpus = {use_case: choice.vcpu for use_case, choice in choices.items()}
    rates, disk_gib = _fixed_rates(sizing, dial, core, vcpus)
    if disk_gib and dial.clickhouse_external and not core.estimated:
        core.notes.append(
            "With an external ClickHouse the broker's volume follows "
            "`sizing.ingest_gb_per_day`, which is blank"
        )
    general, over = _with_broker_volume(sizing, dial, choices["general"], disk_gib)
    findings += over
    for use_case, choice in (choices | {"general": general}).items():
        findings += assert_caps(
            choice,
            _at(cloud_entry, "use_cases", use_case),
            catalogue,
            spend_warn,
            gp3_usd_per_gib_month=gp3_price,
        )
    slowest, carried_gb, carried = _slowest(dial.tier, rates)
    if core.ingest_gb_per_day > carried_gb:
        field, set_gib = _hand_set_disk(dial)
        grows = slowest == VOLUME_BOUND and set_gib is not None
        findings.append(
            Finding(
                "RATE",
                dial.tier,
                f"{carried}, and the estimate is {core.ingest_gb_per_day:,.0f}. "
                + _above_the_rate(sizing, dial, field if grows else None),
                False,
            )
        )

    out = args.out
    artefacts: dict[Path, str] = {}
    fatal = any(f.fatal for f in findings)
    if not fatal:
        tfvars = build_tfvars(core, choices, dial, standalone, cloud_entry)
        shaped = tfvars["resolved_shapes"]
        if isinstance(shaped, dict) and "msk-broker" in shaped:
            # The dial, filled by msk_floors, carries the count and partitions.
            shaped["msk-broker"] = _resolved_shape(choices["msk-broker"])
            if disk_gib:
                shaped["msk-broker"]["data_volume"] = {"size_gib": disk_gib}
        answer = out / "shapes" / "resolved" / f"{dial.cloud}-{catalogue.region}.json"
        merged = merge_resolved(answer, machines, catalogue, dial.cloud)
        artefacts[answer] = json.dumps(merged, indent=2) + "\n"
        artefacts[out / "sizing.auto.tfvars.json"] = json.dumps(tfvars, indent=2) + "\n"
        pools = _fixed_pools(sizing, choices["general"], cloud_entry, dial.disruption)
        artefacts[out / "sizing" / f"{dial.tier}.pools.json"] = (
            json.dumps(pools, sort_keys=True, separators=(",", ":")) + "\n"
        )
        if _runs_broker(dial):
            kafka = {
                "storage": {"size": f"{disk_gib}Gi"},
                "retention": {
                    "assumedConsumerDowntimeH": int(core.consumer_downtime_hours),
                    "archiverLagH": int(core.archiver_lag_hours),
                },
            }
            path, text = _data_charts(out, dial.tier, {"kafka": kafka})
            artefacts[path] = text
    volume = f"Each broker's volume is {disk_gib:,} GiB and keeps {core.retention_hours:g} hours."
    artefacts[out / "sizing" / f"{dial.tier}.report.md"] = _fixed_report(
        dial,
        machines,
        _fixed_requests(sizing, dial),
        carried,
        [
            *([volume] if disk_gib else []),
            *(f"{f.rule} {f.use_case}: {f.message}" for f in findings),
            *core.notes,
        ],
    )
    for path, body in artefacts.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        print(f"resolve_sizing: wrote {path}", file=sys.stderr)
    for finding in findings:
        print(
            f"resolve_sizing: {finding.rule} {finding.use_case}: {finding.message}",
            file=sys.stderr,
        )
    return 1 if fatal else 0


# ---------------------------------------------------------------------------
# The two subcommands
# ---------------------------------------------------------------------------


def run_resolve(args: argparse.Namespace) -> int:
    """Resolve one dial into the artefacts, or refuse an unmigrated locked change."""
    sizing = _load(args.sizing)
    shapes = _load(args.shapes)
    dial = read_dial(args.dial, cloud=args.cloud, target=args.target)
    if dial.tier in FIXED_TIERS:
        return _run_fixed(args, sizing, shapes, dial)

    previous_doc = _load(args.previous) if args.previous is not None else None
    if previous_doc is not None and "sized" not in previous_doc:
        raise ResolveError(
            f"{args.previous} has no sized section, so it can't say what the running cluster "
            "has. Resolve without --previous to write a file that does"
        )
    live_name = _scalar(previous_doc, "name")
    if live_name not in (None, dial.name):
        raise ResolveError(
            f"{args.previous} sizes deployment {live_name!r}, and this dial is for {dial.name!r}"
        )
    floors = _lift_floors(previous_doc, dial) if args.migrate else previous_doc
    core = size_core(sizing, dial, floors)

    cloud_entry = _at(shapes, "clouds", dial.cloud)
    if not isinstance(cloud_entry, dict):
        raise ResolveError(f"compute-shapes.yaml has no cloud key {dial.cloud!r}")
    populated = str(cloud_entry.get("status", "")) == "populated"

    catalogue: Catalogue | None = None
    choices: dict[str, Choice] = {}
    standalone: dict[str, Choice] = {}
    findings = [*core.findings, *assert_quorum_grows(dial, core, previous_doc)]
    notes: list[str] = []

    if populated:
        # The dial's own region wins: --region is a test/CI override, never the
        # normal path, and a dial naming no region at all falls back to the
        # captured default rather than refusing outright.
        region = args.region or dial.region or "us-west-2"
        if args.live:
            catalogue = fetch_live(region, dial.az_count)
        elif args.fixtures:
            catalogue = fetch_fixtures(args.fixtures, region, dial.az_count)
        else:
            raise ResolveError(
                f"{dial.cloud} is a populated cloud, so the resolve needs an API: pass --live or "
                f"--fixtures <dir>"
            )
        spend_warn, gp3_price = _spend_check(shapes, dial, catalogue.region, notes)
        focus_generation, _storage_profile = _focus_policies(sizing, core.focus)
        wanted = list(CORE_USE_CASES)
        if dial.kafka_provider in MSK_PROVIDERS:
            wanted = [
                u for u in wanted if u not in ("kafka-broker", "kraft-controller")
            ]
            wanted.append("msk-broker")
        elif dial.kafka_provider in SAAS_KAFKA_PROVIDERS:
            # No EC2 instance to select for a vendor-managed body -- neither
            # kafka-broker nor msk-broker (that name is MSK's own namespace)
            # -- so no broker node pool is emitted at all.
            wanted = [
                u for u in wanted if u not in ("kafka-broker", "kraft-controller")
            ]
        if dial.controller_pool != "separate":
            # A combined quorum runs on the brokers, so a controller pool would
            # be a node group and a Karpenter pool no pod can land on.
            wanted = [u for u in wanted if u != "kraft-controller"]
        if dial.clickhouse_external:
            wanted = [u for u in wanted if u not in ("clickhouse", "keeper")]
        # ci-burst is not a core requirement -- size_core derives no node for it,
        # so it always resolves off the shape's own floor size -- but every
        # populated cloud carries retryable build/test work, so it always joins
        # the resolve rather than needing a dial of its own.
        wanted.append("ci-burst")
        for use_case in wanted:
            entry = _at(cloud_entry, "use_cases", use_case)
            if not isinstance(entry, dict):
                raise ResolveError(f"{dial.cloud} has no {use_case} shape entry")
            # The core sizes ONE broker requirement, under the self-hosted name.
            # A managed broker is the same requirement asked of a vendor, so the
            # msk-broker shape reads it rather than falling back to the floor.
            demand = core.nodes.get(BROKER_DEMAND.get(use_case, use_case)) or Node(
                use_case, 1, 0, 0, 0, 0, 0, "cluster overhead"
            )
            source = str(entry.get("source", ""))
            if source == "msk-computefamily":
                pick = partial(
                    select_msk_shape,
                    use_case,
                    entry,
                    demand,
                    catalogue,
                    core.root_volume_demand_mib_s,
                    core.root_volume_demand_iops,
                    standard=dial.kafka_provider == "msk-standard",
                    speed_mib_s=_msk_volume_speed(dial, demand, core, floors),
                    sizing=sizing,
                )
            elif source == "ec2":
                pick = partial(
                    select_shape,
                    use_case,
                    entry,
                    demand,
                    catalogue,
                    focus_generation,
                    notes,
                    core.root_volume_demand_mib_s,
                    core.root_volume_demand_iops,
                    core=core,
                )
            else:
                notes.append(
                    f"{use_case} resolves against {source}, not an API this resolver reads -- its "
                    f"unit is the vendor's own and the target overlay carries it"
                )
                continue
            choice = _hold_live_machine(pick, use_case, dial, floors, notes)
            _apply_shape_overrides(
                choice, dial.overrides, core, catalogue, entry, demand
            )
            _hold_live_shape(choice, dial, core, floors)
            if use_case == "clickhouse":
                _fit_clickhouse_volume(choice, core)
            choice.pod_floor = _pod_floor(choice, core)
            choices[use_case] = choice
            findings.extend(
                assert_schedulable(
                    choice,
                    core.nodes.get(BROKER_DEMAND.get(use_case, use_case)),
                    core,
                    needs_cache=use_case == "clickhouse"
                    and dial.storage_model != "local",
                )
            )
            speed = choice.volumes.get("data", {}).get("throughput_mib_s", 0)
            if use_case == "msk-broker" and speed:
                limit = _msk_speed_limit(
                    sizing, choice.instance_type.removeprefix("kafka.")
                )
                if float(str(speed)) > limit:
                    findings.append(
                        Finding(
                            "A7",
                            use_case,
                            f"each broker's volume needs {speed:,} MiB/s and MSK provisions "
                            f"{limit:,.0f} on {choice.instance_type}. Take a larger "
                            "sizing.overrides.msk-broker.instance_type",
                            True,
                        )
                    )
                else:
                    choice.volumes["data"]["replica_fetchers"] = _msk_fetchers(
                        sizing, choice.instance_type.rsplit(".", 1)[-1]
                    )
            findings.extend(
                assert_caps(
                    choice,
                    entry,
                    catalogue,
                    spend_warn,
                    gp3_usd_per_gib_month=gp3_price,
                )
            )
        standalone = _resolve_standalone(
            cloud_entry, dial, core, catalogue, focus_generation, notes
        )
    for use_case, fields in dial.overrides.items():
        unused = sorted(set(fields) & set(SHAPE_OVERRIDES))
        if unused and use_case not in choices and use_case not in standalone:
            raise ResolveError(
                f"sizing.overrides.{use_case}.{unused[0]}: this deployment builds no "
                f"{use_case} machine to set it on"
            )

    core.notes.extend(notes)

    resolved_doc = build_resolved(core, dial, catalogue, choices if populated else None)
    locked_changes: list[LockedChange] = []
    if previous_doc is not None:
        locked_changes = find_locked_changes(sizing, previous_doc, resolved_doc)

    if locked_changes and not args.migrate:
        for change in locked_changes:
            print(
                f"resolve_sizing: LOCKED {change.field}: {change.old} -> {change.new} "
                f"({change.reason})",
                file=sys.stderr,
            )
        print(
            "resolve_sizing: pass --migrate to accept these changes and write the artefacts anyway",
            file=sys.stderr,
        )
        return EXIT_LOCKED_CHANGE
    if locked_changes:
        for change in locked_changes:
            print(
                f"resolve_sizing: MIGRATING {change.field}: {change.old} -> {change.new} "
                f"({change.reason})",
                file=sys.stderr,
            )

    out = args.out
    # Built whole before any is written, so a refused sizing leaves nothing to deploy.
    artefacts: dict[Path, str] = {}
    stale: list[Path] = []

    if catalogue is not None:
        resolved_path = (
            out / "shapes" / "resolved" / f"{dial.cloud}-{catalogue.region}.json"
        )
        merged = merge_resolved(
            resolved_path, {**choices, **standalone}, catalogue, dial.cloud
        )
        artefacts[resolved_path] = json.dumps(merged, indent=2) + "\n"

        # At the ROOT of --out, beside render_dial.py --tofu's own
        # dial.auto.tfvars.json -- OpenTofu auto-loads *.auto.tfvars* only
        # from the root module directory, never a subdirectory, and this is
        # the single writer of the node_pools variable the two files used to
        # collide on (build_tfvars merges dial.node_pools with what it
        # derives). Named sizing.auto.tfvars.json, never <tier>.auto.tfvars
        # .json, so tofu's own alphabetical load order is stable regardless
        # of which tier was resolved.
        artefacts[out / "sizing.auto.tfvars.json"] = (
            json.dumps(
                build_tfvars(core, choices, dial, standalone, cloud_entry), indent=2
            )
            + "\n"
        )

    values_path = out / "sizing" / f"{core.tier}.values.yaml"
    values = build_values(
        core,
        dial.kafka_provider,
        choices if populated else None,
        cloud_entry if populated else None,
        dial.storage_model,
        dial.controller_pool,
        dial.disruption,
        dial.broker_scale_in,
    )
    header = [
        "## Written by scripts/resolve_sizing.py -- do not edit by hand.",
        f"## {core.tier} tier, {core.focus} focus, "
        + (
            f"{core.ingest_gb_per_day:,.0f} GB/day."
            if core.estimated
            else "no estimate (the floor)."
        ),
        "## Every key here exists in the chart it names; the resolver emits no key it invented.",
        "",
    ]
    artefacts[values_path] = "\n".join([*header, *_yaml_block(values)]) + "\n"

    pools = values.get("pools")
    if isinstance(pools, dict) and pools.get("classes"):
        # The SAME renderer and classes the values overlay carries, written again
        # where bootstrap.sh can read them without a YAML parser -- it ships none,
        # and the overlay above only reaches a cluster through a deploy repo.
        # One line, because it lands verbatim in a cluster-secret annotation
        # the appset inlines as YAML flow (JSON is a subset of it).
        pools_path = out / "sizing" / f"{core.tier}.pools.json"
        artefacts[pools_path] = (
            json.dumps(pools, sort_keys=True, separators=(",", ":")) + "\n"
        )

    # The storage half, on one line for the same reason: a fresh deploy repo has
    # no overlay for it to arrive in, and it is fixed at the first sync.
    storage_path = out / "sizing" / f"{core.tier}.clickhouse-storage.json"
    storage = clickhouse_storage(values)
    if storage:
        artefacts[storage_path] = (
            json.dumps(storage, sort_keys=True, separators=(",", ":")) + "\n"
        )
    else:
        # A stale copy from an earlier resolve would reach the next bootstrap.
        stale.append(storage_path)

    base_path, base = _data_charts(out, core.tier, data_chart_values(values))
    artefacts[base_path] = base

    resolved_yaml_path = out / "sizing" / "resolved.yaml"
    resolved_yaml_header = [
        "## Written by scripts/resolve_sizing.py -- do not edit by hand.",
        "## The machine-comparable state a re-resolve diffs with --previous.",
        "",
    ]
    artefacts[resolved_yaml_path] = (
        "\n".join([*resolved_yaml_header, *_yaml_block(resolved_doc)]) + "\n"
    )

    if dial.cloud == "onprem":
        # We do not create these nodes, so this is a DEMAND --
        # scripts/check_node_capacity.py is the something-else that reads it
        # against a live `kubectl get nodes` and refuses bootstrap when the
        # cluster falls short (sizing.allow_undersized overrides the refusal,
        # same as the report's own on-prem section).
        nodes_path = out / "sizing" / f"{core.tier}.nodes.json"
        artefacts[nodes_path] = (
            json.dumps(
                build_node_requirements(core, dial.kafka_provider),
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )

    fatal = any(f.fatal for f in findings)
    if fatal:
        artefacts, stale = {}, []
    # The report deploys nothing, and it's where a refusal is explained.
    artefacts[out / "sizing" / f"{core.tier}.report.md"] = build_report(
        core, dial, choices, findings, sizing, catalogue
    )
    for path, body in artefacts.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    for path in stale:
        path.unlink(missing_ok=True)

    for path in artefacts:
        print(f"resolve_sizing: wrote {path}", file=sys.stderr)
    for finding in findings:
        print(
            f"resolve_sizing: {finding.rule} {finding.use_case}: {finding.message}",
            file=sys.stderr,
        )
    # --migrate (already printed MIGRATING above, and reported here as a
    # normal finding if it also happens to be fatal) accepts the LOCKED DIFF,
    # never the caps: a fatal A1/A2/A3 (a volume profile the cloud will
    # reject or silently clamp) still exits 1 on a migration run exactly as
    # it would on any other.
    return 1 if fatal else 0


def run_capture(args: argparse.Namespace) -> int:
    """Fetch the live AWS answers once, scrub them and write the fixture."""
    # Every zone, because fetch_fixtures takes only the ones a dial asks for.
    catalogue = fetch_live(args.region, az_count=None)
    path = write_fixture(catalogue, args.fixtures)
    print(
        f"resolve_sizing: captured {len(catalogue.types)} instance types "
        f"({catalogue.unparsed} unparsed of {catalogue.seen}), {len(catalogue.msk_prices)} MSK "
        f"families and {len(catalogue.azs)} zones into {path}",
        file=sys.stderr,
    )
    return 0


def _utc_instant(raw: str) -> datetime:
    """An ISO 8601 instant, read as UTC when it names no offset."""
    try:
        instant = datetime.fromisoformat(raw)
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 instant: {raw!r}") from err
    return instant if instant.tzinfo else instant.replace(tzinfo=UTC)


def _node_image_pin(tree: dict[str, object]) -> bool:
    """The dial's node_image.pin, refusing anything but true or false."""
    raw = (_scalar(tree, "node_image", "pin") or "false").lower()
    if raw not in ("true", "false"):
        raise ResolveError(f"node_image.pin must be true or false, got {raw!r}")
    return raw == "true"


def run_images(args: argparse.Namespace) -> int:
    """Resolve the dial's node images behind the release gates and write the three artefacts."""
    tree = _load(args.dial)
    cloud = _scalar(tree, "target", "provision", "cloud")
    if cloud is None:
        print(
            "resolve_sizing: the dial provisions no cloud, so there is no node image to resolve",
            file=sys.stderr,
        )
        return 0
    if cloud not in node_images.LOOKUPS:
        # On-prem nodes are supplied, and no provider publishes a recommended image for them.
        print(
            f"resolve_sizing: no provider publishes a node image for {cloud}, so tfvars and the "
            "variable default apply",
            file=sys.stderr,
        )
        return 0
    try:
        kubernetes_version = _kubernetes_version(tree, cloud)
    except DialError as err:
        raise ResolveError(str(err)) from err
    except ValueError as err:
        # A version render_dial.py cannot read as dotted integers stops by name, not as a traceback.
        raise ResolveError(
            f"cannot compare kubernetes_version with versions.yaml's platform floor for {cloud}: {err}"
        ) from err
    region = _scalar(tree, "target", "provision", "region")
    account = _scalar(tree, "target", "provision", "account")
    if region is None or account is None:
        raise ResolveError(
            "target.provision needs a region and an account to resolve node images"
        )
    arch = _scalar(_load(args.shapes), "clouds", cloud, "arch")
    if arch is None:
        raise ResolveError(f"compute-shapes.yaml declares no clouds.{cloud}.arch")
    out = args.out or TOFU_ROOTS / cloud
    if not out.is_dir():
        raise ResolveError(
            f"no tofu root at {out} -- pass --out to write the node images elsewhere"
        )

    pinned = _node_image_pin(tree)
    keys = frozenset(args.only) if args.only else None
    offered = {key for key, _lookup in node_images.LOOKUPS[cloud]}
    if keys is not None and not keys <= offered:
        raise ResolveError(
            f"--only {', '.join(sorted(keys - offered))}: {cloud} resolves only "
            f"{', '.join(sorted(offered))}"
        )
    try:
        policy = node_images.read_policy(args.versions)
    except node_images.GatePolicyError as err:
        raise ResolveError(str(err)) from err
    target = node_images.Target(cloud, region, account, kubernetes_version, arch)
    read = (
        node_images.fixture_reader(args.fixtures)
        if args.fixtures
        else node_images.live_reader()
    )
    sizing_dir = out / "sizing"
    previous_path = args.previous or sizing_dir / node_images.RECORD_NAME
    previous = node_images.read_record(previous_path)

    def warn(message: str) -> None:
        print(f"resolve_sizing: WARNING node image {message}", file=sys.stderr)

    def note(message: str) -> None:
        print(f"resolve_sizing: node image {message}", file=sys.stderr)

    resolution = node_images.resolve(
        target,
        pinned=pinned,
        read=read,
        warn=warn,
        note=note,
        policy=policy,
        now=args.now or datetime.now(UTC),
        recorded=previous,
        keys=keys,
    )
    tfvars_keys = node_images.tfvars_keys(cloud)
    tfvars = {
        key: value for key, value in resolution.values.items() if key in tfvars_keys
    }
    # A pin empties the file whatever --only names, or an earlier key would still beat terraform.tfvars.
    scope = None if pinned or keys is None else keys & tfvars_keys
    written = [node_images.write_tfvars(out, tfvars, keys=scope)]
    if pinned:
        print(
            "resolve_sizing: node_image.pin is true, so no lookup ran, the file is empty and the "
            "tfvars value holds",
            file=sys.stderr,
        )
    else:
        # A deploy repo commits the record and the chart overlay, so a pin leaves both alone.
        written.append(node_images.write_record(sizing_dir, resolution, previous))
        if keys is None or node_images.CHART_KEYS & keys:
            alias = node_images.read_record(sizing_dir / node_images.RECORD_NAME).get(
                "karpenter_ami_alias", {}
            )
            overlay = node_images.write_node_pools_values(
                sizing_dir, alias.get("value")
            )
            if overlay is not None:
                written.append(overlay)
    for key, value in sorted(resolution.values.items()):
        release = resolution.record.get(key, {}).get("release", "")
        source = f" ({release})" if release else ""
        print(
            f"resolve_sizing: node image {key} = {json.dumps(value, sort_keys=True)}{source}",
            file=sys.stderr,
        )
    for path in written:
        print(f"resolve_sizing: wrote {path}", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The CLI. `resolve` is the default, so the common call names no subcommand."""
    parser = argparse.ArgumentParser(
        prog="resolve_sizing.py",
        description="Size a deployment from one throughput estimate and one focus dial.",
    )
    sub = parser.add_subparsers(dest="command")

    resolve = sub.add_parser("resolve", help="resolve a dial into the artefacts")
    resolve.add_argument("--dial", type=Path, required=True, help="the deployment dial")
    resolve.add_argument(
        "--sizing", type=Path, default=SIZING_FILE, help="sizing.yaml to read"
    )
    resolve.add_argument(
        "--shapes", type=Path, default=SHAPES_FILE, help="compute-shapes.yaml to read"
    )
    resolve.add_argument(
        "--cloud", default=None, help="override the dial's target.provision.cloud"
    )
    resolve.add_argument(
        "--target", default=None, help="override the target overlay key"
    )
    resolve.add_argument("--region", default=None, help="override the dial's region")
    resolve.add_argument(
        "--live", action="store_true", help="resolve against the live cloud API"
    )
    resolve.add_argument(
        "--fixtures", type=Path, default=None, help="resolve against captured answers"
    )
    resolve.add_argument(
        "--out", type=Path, default=REPO_ROOT, help="where the artefacts are written"
    )
    resolve.add_argument(
        "--previous",
        type=Path,
        default=None,
        help="a prior sizing/resolved.yaml to diff locked fields against",
    )
    resolve.add_argument(
        "--migrate",
        action="store_true",
        help="accept a locked-field change against --previous and write the artefacts anyway",
    )
    resolve.set_defaults(func=run_resolve, _parser=resolve)

    capture = sub.add_parser(
        "capture", help="capture the live API answers into a fixtures directory"
    )
    capture.add_argument("--region", default="us-west-2", help="the region to capture")
    capture.add_argument(
        "--fixtures", type=Path, required=True, help="the fixtures directory"
    )
    capture.set_defaults(func=run_capture)

    images = sub.add_parser(
        "images",
        help="resolve each node image, the newest that clears the release gates",
    )
    images.add_argument("--dial", type=Path, required=True, help="the deployment dial")
    images.add_argument(
        "--shapes", type=Path, default=SHAPES_FILE, help="compute-shapes.yaml to read"
    )
    images.add_argument(
        "--out",
        type=Path,
        default=None,
        help="where node-images.auto.tfvars.json is written (default: the cloud's tofu root)",
    )
    images.add_argument(
        "--fixtures",
        type=Path,
        default=None,
        help="answer from recorded provider responses",
    )
    images.add_argument(
        "--only",
        action="append",
        default=None,
        help="resolve just this key and keep the file's others (repeatable), e.g. instance_ami_id",
    )
    images.add_argument(
        "--versions",
        type=Path,
        default=VERSIONS_FILE,
        help="versions.yaml holding the release gates",
    )
    images.add_argument(
        "--previous",
        type=Path,
        default=None,
        help="the deploy repo's sizing/node-images.json, whose values hold when a lookup fails "
        "or no image clears the gates (default: the one under --out)",
    )
    images.add_argument(
        "--now",
        type=_utc_instant,
        default=None,
        help="the UTC instant the release-age cooldown is measured from, ISO 8601 (default: now)",
    )
    images.set_defaults(func=run_images)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point.

    Args:
        argv: Command-line arguments, defaulting to sys.argv[1:].

    Returns:
        0 on a clean resolve, 1 on a bad dial or a failed assertion, 2 when the
        estimate is above the generator cap, 3 when --previous finds a locked
        field changed and --migrate was not passed.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0].startswith("-"):
        args.insert(0, "resolve")
    parsed = build_parser().parse_args(args)
    if not hasattr(parsed, "func"):
        build_parser().print_help(sys.stderr)
        return 1
    if getattr(parsed, "migrate", False) and not getattr(parsed, "previous", None):
        parsed._parser.error("--migrate requires --previous")
    try:
        return parsed.func(parsed)
    except AboveCapError as refusal:
        print(f"resolve_sizing: REFUSED -- {refusal}", file=sys.stderr)
        return EXIT_REFUSED
    except ResolveError as error:
        print(f"resolve_sizing: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
