#  Project:      dfe-infra
#  File:         scripts/tests/test_fixed_tiers.py
#  Purpose:      Small and Medium on AWS: the machines, the pools file and the
#                pod requests they are sized from.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Hold the slim and single resolve to the charts, the bootstrap and the AWS root.

The request sums are rendered with `helm`, which has to be on PATH.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import resolve_sizing  # noqa: E402

from _weave import data_application, render_data  # noqa: E402

FIXTURES = REPO_ROOT / "scripts" / "tests" / "fixtures" / "sizing"
VALUES = REPO_ROOT / "argocd" / "values"
CHARTS = REPO_ROOT / "helm" / "charts"
# What terraform/environments/aws/tests/fixed_tiers.tftest.hcl plans on.
TOFU_FIXTURES = REPO_ROOT / "terraform/environments/aws/tests/fixtures"
WRITE_GOLDEN = os.environ.get("RESOLVE_SIZING_GOLDEN") == "write"
# Each tier's profile with the broker it runs, and the machine it takes on the fixture.
CASES = [
    ("slim", "strimzi", "m9g.xlarge", (4, 16)),
    ("single", "strimzi", "m9g.2xlarge", (8, 32)),
    ("single", "redpanda", "m9g.2xlarge", (8, 32)),
    ("single", "msk", "m9g.2xlarge", (8, 32)),
]


# Dial lines that set an in-cluster broker's volume by hand, and lengthen its retention.
BROKER_20_GIB = (
    "  overrides: {}",
    "  overrides:\n    kafka-broker:\n      disk_gb: 20",
)
LAG = '  archiver_lag_hours: ""'
DAY_OF_LAG = (LAG, "  archiver_lag_hours: 24")
EXTERNAL = ("  mode: in_cluster", "  mode: external")
ALL_TRANSFORMED = ('  transformed_share: ""', "  transformed_share: 1")


def _machine(use_case: str, name: str) -> tuple[str, str]:
    """The dial line that sets one machine's type by hand."""
    fields = f"  overrides:\n    {use_case}:\n      instance_type: {name}"
    return "  overrides: {}", fields


def _resolve(
    tmp_path: Path,
    tier: str,
    provider: str,
    gb: str = "",
    msk: dict | None = None,
    line: tuple[str, str] | None = None,
    more: tuple[tuple[str, str], ...] = (),
) -> Path:
    text = (REPO_ROOT / "deployment.example.yaml").read_text(encoding="utf-8")
    for key, value in (
        ("profile", tier),
        ("  provider", provider),
        ("  ingest_gb_per_day", gb or '""'),
    ):
        pattern = rf"(?m)^{key}: [^#\n]*"
        if key == "  provider":
            pattern = r"(?m)(?<=^kafka:\n)((?:(?:  .*|#.*)?\n)*?)  provider: [^#\n]*"
            text, count = re.subn(pattern, rf"\g<1>  provider: {value} ", text)
        else:
            text, count = re.subn(pattern, f"{key}: {value} ", text)
        assert count == 1, key
    if provider == "redpanda":
        text = text.replace("controller_pool: separate", "controller_pool: combined")
    for key, value in (msk or {}).items():
        text, count = re.subn(
            rf"(?m)^    (?:# )?{key}: [^#\n]*", f"    {key}: {value} ", text
        )
        assert count == 1, key
    for old, new in (*((line,) if line else ()), *more):
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    dial = tmp_path / "deployment.yaml"
    dial.write_text(text, encoding="utf-8")
    out = tmp_path / "out"
    status = resolve_sizing.main(
        [
            *("resolve", "--dial", str(dial), "--cloud", "aws", "--out", str(out)),
            *("--fixtures", str(FIXTURES), "--region", "us-west-2"),
        ]
    )
    assert status == 0
    return out


def _quantity(raw: object, units: dict[str, float]) -> float:
    number, unit = re.fullmatch(r"([\d.]+)([A-Za-z]*)", str(raw)).groups()
    return float(number) * units[unit]


def _requests(raw: dict) -> tuple[float, float]:
    """One container's CPU in millicores and memory in MiB."""
    return (
        _quantity(raw.get("cpu", 0), {"": 1000, "m": 1}),
        _quantity(raw.get("memory", 0), {"": 2**-20, "Mi": 1, "Gi": 1024}),
    )


def _pod(spec: dict) -> tuple[float, float]:
    """A pod's request: its containers together, or its largest init container."""

    def asked(kind: str) -> list[tuple[float, float]]:
        return [
            _requests(c.get("resources", {}).get("requests", {}))
            for c in spec.get(kind) or []
        ]

    mains, inits = asked("containers"), asked("initContainers")
    return tuple(
        max(sum(m[i] for m in mains), max((n[i] for n in inits), default=0))
        for i in (0, 1)
    )


def _render(chart: Path, *values: Path) -> list[dict]:
    command = ["helm", "template", "dfe", str(chart), "--namespace", "dfe"]
    for path in values:
        if path.is_file():
            command += ["-f", str(path)]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return [doc for doc in yaml.safe_load_all(done.stdout) if doc]


def _objects(docs: list[dict]) -> tuple[float, float]:
    """What one chart's pods request on the machine, DaemonSets left to their own floor."""
    total = [0.0, 0.0]
    for doc in docs:
        spec = doc.get("spec") or {}
        if doc["kind"] in ("Deployment", "StatefulSet"):
            pod, count = _pod(spec["template"]["spec"]), spec.get("replicas", 1)
        elif doc["kind"] == "DocumentDB":
            # The pod envelope, which the operator splits between PostgreSQL and the gateway.
            pod = _requests(spec["resource"])
            count = spec["nodeCount"] * spec["instancesPerNode"]
        else:
            continue
        total = [total[i] + pod[i] * count for i in (0, 1)]
    return total[0], total[1]


def _rendered_requests(tier: str, tmp_path: Path) -> dict[str, tuple[float, float]]:
    """Each chart's requests on `tier`, from the values files the appsets layer."""
    stack = [VALUES / f"{name}.yaml" for name in ("common", "aws", f"profile-{tier}")]
    appset = (REPO_ROOT / "argocd/appsets/layer2-data.yaml").read_text(encoding="utf-8")
    # The AWS root's outputs turn the provider's own logs on, under the default otel sink.
    logs = {"flavour": "aws", "aws": {"region": "r", "eksAuditLogGroup": "g"}}
    facts = tmp_path / "facts.yaml"
    facts.write_text(json.dumps({"clusterTelemetry": {"providerLogs": logs}}))
    stack.append(facts)
    charts = re.findall(r"^ +- app: ([a-z-]+)$", appset, re.MULTILINE)
    assert {"clickhouse-cluster", "kafka", "documentdb"} <= set(charts)
    found = {
        chart: _objects(_render(CHARTS / chart, *stack))
        for chart in [*charts, "dfe-toolbox", "forgejo"]
    }
    # An app's own chart comes from a registry, so a stand-in renders its merged values.
    stand_in = tmp_path / "app"
    (stand_in / "templates").mkdir(parents=True)
    (stand_in / "Chart.yaml").write_text("apiVersion: v2\nname: app\nversion: 0.0.1\n")
    (stand_in / "templates" / "app.yaml").write_text(
        "apiVersion: apps/v1\nkind: Deployment\nspec:\n"
        "  replicas: {{ .Values.replicaCount }}\n  template:\n    spec:\n"
        "      containers:\n"
        "        - resources: {{ toJson .Values.resources }}\n"
        "        {{- with .Values.extraContainers }}{{ toYaml . | nindent 8 }}{{ end }}\n"
        "      initContainers: {{ toJson .Values.initContainers }}\n"
    )
    profile = yaml.safe_load(stack[2].read_text(encoding="utf-8"))
    for app in profile["deployRepo"]["seedApps"]:
        own = VALUES / "apps" / app
        layers = [VALUES / "apps" / "_common.yaml", own / "values.yaml"]
        layers += [own / "aws.yaml", own / f"profile-{tier}.yaml"]
        found[app] = _objects(_render(stand_in, *stack, *layers))
    return found


def _floor(tier: str, name: str) -> float:
    sizing = yaml.safe_load(resolve_sizing.SIZING_FILE.read_text(encoding="utf-8"))
    return sizing["floors"]["fixed_tiers"][tier][name]["value"]


@pytest.mark.parametrize("tier", ["slim", "single"])
def test_the_general_machine_holds_what_the_charts_request(
    tmp_path: Path, tier: str
) -> None:
    """The floors are the render's sum, and the machine holds it with the add-ons."""
    found = _rendered_requests(tier, tmp_path)
    broker = found.pop("kafka")
    pods = [sum(one[i] for one in found.values()) for i in (0, 1)]
    names = ("pods_cpu_millicores", "pods_memory_mib")
    assert pods == [_floor(tier, name) for name in names], found
    figures = resolve_sizing.CHART_DEFAULTS
    assert found["clickhouse-cluster"] == (
        figures["clickhouse_request_cpu_m"][0],
        figures["clickhouse_request_memory_mib"][0],
    )
    if tier == "single":
        names = ("broker_cpu_millicores", "broker_memory_mib")
        assert list(broker) == [_floor(tier, name) for name in names]
    else:
        assert broker == (0, 0)

    addons = (REPO_ROOT / "argocd/appsets/layer1-addons.yaml").read_text("utf-8")
    blocks = re.findall(r"requests:\n +cpu: (\S+)\n +memory: (\S+)", addons)
    assert blocks
    asked = [_requests({"cpu": cpu, "memory": memory}) for cpu, memory in blocks]
    out = _resolve(tmp_path, tier, "strimzi")
    general = json.loads((out / "sizing" / f"{tier}.pools.json").read_text())
    smallest = general["classes"]["general"]
    sizing = resolve_sizing._load(resolve_sizing.SIZING_FILE)
    dial = resolve_sizing.read_dial(tmp_path / "deployment.yaml", cloud="aws")
    core = resolve_sizing._fixed_core(sizing, dial)
    room = (
        resolve_sizing._pod_cpu_room_m(smallest["minVcpu"], core),
        resolve_sizing._allocatable_memory_mib(
            smallest["minMemoryGib"], smallest["minVcpu"], core
        ),
    )
    for i in (0, 1):
        assert pods[i] + broker[i] + sum(one[i] for one in asked) <= room[i]


@pytest.mark.parametrize(("tier", "provider", "general", "floor"), CASES)
def test_a_fixed_tier_resolves_every_machine_it_runs(
    tmp_path: Path, tier: str, provider: str, general: str, floor: tuple[int, int]
) -> None:
    """The tfvars hold the system pool alone, and every shape the root reads."""
    out = _resolve(tmp_path, tier, provider)
    tfvars = json.loads((out / "sizing.auto.tfvars.json").read_text())
    shapes = tfvars["resolved_shapes"]
    assert set(tfvars["node_pools"]) == {"system"}
    managed = {"msk-broker"} if provider == "msk" else set()
    assert set(shapes) == {"eks-system", "general", "toolbox"} | managed
    assert shapes["general"]["instance_types"][0] == general
    assert {shape["arch"] for shape in shapes.values()} == {"arm64"}
    if managed:
        assert set(shapes["msk-broker"]) == {"instance_types", "arch", "data_volume"}

    pool = json.loads((out / "sizing" / f"{tier}.pools.json").read_text())
    assert set(pool["classes"]) == {"general"}
    body = pool["classes"]["general"]
    assert (body["minVcpu"], body["minMemoryGib"]) == floor
    assert body["limits"] == {"cpu": str(floor[0] * 2), "memory": f"{floor[1] * 2}Gi"}
    assert body["consolidation"]["policy"] == "WhenEmpty"
    assert body["expireAfter"] == "Never"
    # Large's ClickHouse pool has the same three.
    assert body["budgets"] == [
        {"nodes": "0", "reasons": ["Underutilized"]},
        {"nodes": "1", "reasons": ["Empty"]},
        {"nodes": "1", "reasons": ["Drifted"]},
    ]


def test_a_general_type_set_by_hand_is_the_size_karpenter_launches(
    tmp_path: Path,
) -> None:
    """The rate and the volume are worked out on that machine, so nothing smaller will do."""
    line = _machine("general", "m9g.8xlarge")
    out = _resolve(tmp_path, "single", "strimzi", line=line)
    pool = json.loads((out / "sizing" / "single.pools.json").read_text())
    body = pool["classes"]["general"]
    assert (body["minVcpu"], body["minMemoryGib"]) == (32, 128)


@pytest.mark.parametrize(
    ("chart", "provider", "limit"),
    [
        ("clickhouse-cluster", "strimzi", "clickhouse_cpu_limit"),
        ("kafka", "strimzi", "strimzi_cpu_limit"),
        ("kafka", "redpanda", "redpanda_cpu_limit"),
    ],
)
def test_the_cpu_limits_are_what_the_charts_render(
    tmp_path: Path, chart: str, provider: str, limit: str
) -> None:
    """Redpanda's is its --smp, which is under its pod's own limit."""
    values = tmp_path / "broker.yaml"
    licence = {"acceptLicense": True}
    kafka = {"provider": provider, "redpanda": licence}
    values.write_text(json.dumps({"kafka": kafka}))
    stack = [VALUES / f"{name}.yaml" for name in ("common", "aws", "profile-single")]
    pods = [
        doc["spec"]["template"]["spec"]["containers"][0]
        for doc in _render(CHARTS / chart, *stack, values)
        if doc["kind"] == "StatefulSet"
    ]
    assert len(pods) == 1
    threads = re.search(r"--smp (\d+)", yaml.safe_dump(pods[0], width=9999))
    found = threads.group(1) if threads else pods[0]["resources"]["limits"]["cpu"]
    assert float(found) == resolve_sizing.CHART_DEFAULTS[limit][0]


@pytest.mark.parametrize(
    ("tier", "provider"),
    [("slim", "strimzi"), ("single", "strimzi"), ("single", "msk")],
)
def test_the_tofu_plans_run_on_what_a_resolve_writes(
    tmp_path: Path, tier: str, provider: str
) -> None:
    """RESOLVE_SIZING_GOLDEN=write rewrites the committed tfvars."""
    fresh = (_resolve(tmp_path, tier, provider) / "sizing.auto.tfvars.json").read_text()
    committed = TOFU_FIXTURES / f"{tier}-{provider}.json"
    if WRITE_GOLDEN:
        committed.parent.mkdir(exist_ok=True)
        committed.write_text(fresh, encoding="utf-8")
        pytest.skip(f"{committed.name} rewritten -- review the diff")
    assert fresh == committed.read_text(encoding="utf-8")


@pytest.mark.parametrize("tier", ["slim", "single"])
def test_bootstrap_reads_the_pools_file_the_resolver_writes(
    tmp_path: Path, tier: str
) -> None:
    """Bootstrap's own path finds the file, and the node-pools chart renders its keys."""
    script = (REPO_ROOT / "bootstrap" / "bootstrap.sh").read_text(encoding="utf-8")
    named = re.search(r'^DFE_NODE_POOLS_FILE="(.+)"$', script, re.MULTILINE).group(1)
    out = _resolve(tmp_path, tier, "strimzi")
    path = named.replace("${DFE_SIZING_DIR}", str(out)).replace("${DFE_PROFILE}", tier)
    pools = json.loads(Path(path).read_text(encoding="utf-8"))
    cluster = {"discoveryTag": "t", "instanceProfile": "p", "kmsKeyId": "k"}
    values = tmp_path / "pools.yaml"
    values.write_text(json.dumps({"pools": {**pools, "aws": {"cluster": cluster}}}))
    docs = _render(
        CHARTS / "node-pools", VALUES / "common.yaml", VALUES / "aws.yaml", values
    )
    rendered = [doc for doc in docs if doc["kind"] == "NodePool"]
    assert [doc["metadata"]["name"] for doc in rendered] == ["general"]
    assert rendered[0]["spec"]["limits"] == pools["classes"]["general"]["limits"]
    assert rendered[0]["spec"]["disruption"]["consolidationPolicy"] == "WhenEmpty"


def _carried(out: Path, tier: str) -> tuple[int, str]:
    """The GB a day the report states, and what sets it."""
    report = (out / "sizing" / f"{tier}.report.md").read_text(encoding="utf-8")
    found = re.search(r"carries about ([\d,]+) GB/day, set by (.+)\.", report)
    return int(found.group(1).replace(",", "")), found.group(2)


@pytest.mark.parametrize(
    ("tier", "provider", "dial", "disk", "rate", "bound"),
    [
        ("slim", "strimzi", {}, None, 169, "ClickHouse"),
        ("single", "strimzi", {}, 180, 580, "ClickHouse"),
        ("single", "redpanda", {}, 180, 580, "ClickHouse"),
        ("single", "strimzi", {"line": DAY_OF_LAG}, 360, 580, "ClickHouse"),
        # ClickHouse's pod stops at 4 CPUs, however many the machine has.
        (
            *("single", "strimzi", {"line": _machine("general", "m9g.8xlarge")}),
            *(448, 1440, "ClickHouse"),
        ),
        # An event a transform rewrites is stored once, enriched.
        ("single", "strimzi", {"line": ALL_TRANSFORMED}, 302, 392, "ClickHouse"),
        # Each focus has its own query load.
        (
            *("single", "msk", {"line": ("  focus: economy", "  focus: performance")}),
            *(243, 260, "ClickHouse"),
        ),
        # An external ClickHouse leaves the volume to the estimate, or the chart's 20 GiB.
        (
            *("single", "strimzi", {"line": EXTERNAL}),
            *(20, 64, "the broker's volume"),
        ),
        (
            *("single", "strimzi", {"line": EXTERNAL, "gb": "1000"}),
            *(311, 1002, "the broker's volume"),
        ),
        (
            *("single", "msk", {"line": EXTERNAL, "msk": {"broker_type": "express"}}),
            *(None, 5784, "the broker"),
        ),
        # Twice the broker's vCPU carries twice the rate.
        (
            *("single", "msk"),
            {
                "line": EXTERNAL,
                "msk": {"broker_type": "express"},
                "more": (_machine("msk-broker", "express.m7g.xlarge"),),
            },
            *(None, 11568, "the broker"),
        ),
        # 20 GiB at 75% full holds a day of batches compressed 4 to 1.
        ("single", "strimzi", {"line": BROKER_20_GIB}, 20, 64, "the broker's volume"),
        # Three brokers keep a copy each of the dial's three days.
        ("single", "msk", {}, 708, 760, "ClickHouse"),
        ("single", "msk", {"msk": {"broker_count": 6}}, 354, 760, "ClickHouse"),
        (
            *("single", "msk", {"msk": {"broker_storage_gib": 200}}),
            *(200, 215, "the broker's volume"),
        ),
        # Ninety days needs more than the largest volume MSK gives a broker.
        (
            *("single", "msk", {"msk": {"log_retention_ms": 90 * 86_400_000}}),
            *(16384, 586, "the broker's volume"),
        ),
        (
            *("single", "msk", {"msk": {"broker_type": "express"}}),
            *(None, 760, "ClickHouse"),
        ),
    ],
)
def test_the_broker_volume_holds_what_clickhouse_carries(
    tmp_path: Path,
    tier: str,
    provider: str,
    dial: dict,
    disk: int | None,
    rate: int,
    bound: str,
) -> None:
    """A volume the dial sets, or MSK's largest, lowers the rate to what it holds."""
    out = _resolve(tmp_path, tier, provider, **dial)
    assert _carried(out, tier) == (rate, bound)
    shapes = json.loads((out / "sizing.auto.tfvars.json").read_text())
    volume = shapes["resolved_shapes"].get("msk-broker", {}).get("data_volume", {})
    charts = out / "sizing" / f"{tier}.data-charts.values.yaml"
    if charts.is_file():
        size = yaml.safe_load(charts.read_text())["kafka"]["storage"]["size"]
        volume = {"size_gib": int(size.removesuffix("Gi"))}
    assert volume.get("size_gib") == disk


@pytest.mark.parametrize(
    ("line", "disk", "hours"),
    [
        (None, "180Gi", 24),
        (DAY_OF_LAG, "360Gi", 48),
        (BROKER_20_GIB, "20Gi", 24),
        # The chart takes whole hours.
        ((LAG, "  archiver_lag_hours: 1.5"), "195Gi", 26),
    ],
)
def test_the_resolved_volume_reaches_the_rendered_broker(
    tmp_path: Path, line: tuple[str, str] | None, disk: str, hours: int
) -> None:
    """layer2-data's own value files, over a deploy repo holding the resolve's sizing/."""
    out = _resolve(tmp_path, "single", "strimzi", line=line)
    docs = render_data("kafka", "single", "aws", out)
    claims = [
        claim["spec"]["resources"]["requests"]["storage"]
        for doc in docs
        if doc["kind"] == "StatefulSet"
        for claim in doc["spec"]["volumeClaimTemplates"]
    ]
    assert claims == [disk]
    assert f"log.retention.ms={hours * 3_600_000}" in yaml.safe_dump(docs, width=9999)


@pytest.mark.parametrize("app", ["kafka", "clickhouse-cluster"])
def test_argo_never_hides_a_changed_claim_template(app: str) -> None:
    """Hidden, a broker takes a longer retention on a disk that hasn't grown."""
    spec = data_application(app, "single", "aws")[0]["spec"]
    assert "StatefulSet" not in {rule["kind"] for rule in spec["ignoreDifferences"]}


@pytest.mark.parametrize("tier", ["slim", "single"])
def test_external_services_leave_a_tier_no_rate_or_clickhouse_requests(
    tmp_path: Path, tier: str
) -> None:
    """ClickHouse's 500m and 2,048 MiB come out of the sum."""
    provider = {"slim": "strimzi", "single": "confluent-cloud"}[tier]
    out = _resolve(tmp_path, tier, provider, line=EXTERNAL)
    report = (out / "sizing" / f"{tier}.report.md").read_text(encoding="utf-8")
    cpu, memory = _floor(tier, "pods_cpu_millicores"), _floor(tier, "pods_memory_mib")
    assert f"request {cpu - 500:,}m CPU and {memory - 2048:,} MiB" in report
    limit = {"slim": "what your external ClickHouse takes", "single": "about"}[tier]
    assert f"carries {limit}" in report
    assert ("set by confluent-cloud" in report) == (tier == "single")


@pytest.mark.parametrize(
    ("tier", "provider", "dial", "refusal"),
    [
        (
            *("single", "strimzi"),
            {"line": ("  storage_model: auto", "  storage_model: local")},
            "sizing.storage_model local: Medium keeps",
        ),
        ("slim", "msk", {}, "kafka.provider msk: Small runs no Kafka"),
        (
            *("single", "strimzi"),
            {"line": ("node_pools:\n  system:", "unread:\n  system:")},
            "node_pools is empty",
        ),
        (
            *("single", "strimzi", {"line": (LAG, "  archiver_lag_hours: 168.5")}),
            "sizing.archiver_lag_hours goes up to 168, a week, got 168.5",
        ),
        (
            *("single", "strimzi"),
            {"line": (BROKER_20_GIB[0], BROKER_20_GIB[1].replace("20", "65537"))},
            "65,537 GiB is above the 65,536 GiB a gp3 volume holds",
        ),
        (
            *("single", "msk", {"msk": {"broker_storage_gib": 16385}}),
            "16,385 GiB a broker is above the 16,384 GiB MSK holds",
        ),
    ],
)
def test_what_a_tier_cannot_build_is_refused_by_name(
    tmp_path: Path, tier: str, provider: str, dial: dict, refusal: str, capsys
) -> None:
    """The plan, the chart or the cloud would refuse each of these later."""
    with pytest.raises(AssertionError):
        _resolve(tmp_path, tier, provider, **dial)
    assert refusal in capsys.readouterr().err


def test_the_spend_warning_counts_every_system_machine(tmp_path: Path, capsys) -> None:
    """Three machines pass a figure that one is well under."""
    three = ("    desired_size: 2", "    desired_size: 3")
    warn = ('  spend_warn_usd_month: ""', "  spend_warn_usd_month: 160")
    _resolve(tmp_path, "slim", "strimzi", more=(three, warn))
    assert "A5 eks-system: 3 x " in capsys.readouterr().err


@pytest.mark.parametrize(
    ("tier", "provider", "field"),
    [
        ("single", "strimzi", "cpu"),
        ("single", "msk", "disk_gb"),
        ("slim", "strimzi", "disk_gb"),
    ],
)
def test_a_broker_override_the_tier_cannot_carry_is_refused(
    tmp_path: Path, tier: str, provider: str, field: str, capsys
) -> None:
    """MSK's volume is set in kafka.msk, and Small runs no broker."""
    line = (BROKER_20_GIB[0], BROKER_20_GIB[1].replace("disk_gb", field))
    with pytest.raises(AssertionError):
        _resolve(tmp_path, tier, provider, line=line)
    assert f"sizing.overrides.kafka-broker.{field}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("tier", "provider", "dial", "advice"),
    [
        ("slim", "strimzi", {}, "Medium (profile: single)\n"),
        ("single", "strimzi", {}, "Large (profile: scale)\n"),
        ("single", "msk", {}, "Large (profile: scale)\n"),
        (
            *("single", "strimzi", {"line": BROKER_20_GIB}),
            "(profile: scale), or raise sizing.overrides.kafka-broker.disk_gb\n",
        ),
        (
            *("single", "msk", {"msk": {"broker_storage_gib": 200}}),
            "(profile: scale), or raise kafka.msk.broker_storage_gib\n",
        ),
    ],
)
def test_an_estimate_above_the_rate_warns_and_names_the_next_tier(
    tmp_path: Path, tier: str, provider: str, dial: dict, advice: str, capsys
) -> None:
    """The warning starts just above the rate the report states."""
    out = _resolve(tmp_path, tier, provider, **dial)
    rate, _ = _carried(out, tier)
    capsys.readouterr()
    _resolve(tmp_path, tier, provider, str(rate - 1), **dial)
    assert "RATE" not in capsys.readouterr().err
    _resolve(tmp_path, tier, provider, str(rate + 1), **dial)
    assert advice in capsys.readouterr().err


@pytest.mark.parametrize(
    ("gb", "advice"),
    [
        (
            "50001",
            "(profile: scale) with ClickHouse Cloud (clickhouse.mode: external)\n",
        ),
        ("100001", "DFE recommends a professional-services engagement"),
    ],
)
def test_an_estimate_large_refuses_is_not_sent_to_large(
    tmp_path: Path, gb: str, advice: str, capsys
) -> None:
    """Large stops at 50,000 GB/day in its own ClickHouse, and at 100,000 in any."""
    _resolve(tmp_path, "single", "strimzi", gb)
    said = capsys.readouterr().err
    assert advice in said
    assert ("Take Large" in said) == (gb == "50001")
