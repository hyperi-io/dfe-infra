#  Project:      dfe-infra
#  File:         test_otel_batching.py
#  Purpose:      Hold batching in every collector exporter's own queue, bounded by
#                the container's memory.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The collectors batch in their exporters, never in the deprecated batch processor.

python3 -m pytest scripts/tests/test_otel_batching.py
"""

import pytest
import yaml
from test_otel_collector_starts import CASES, render

# A log line of about 1 KiB, so 1024 records are about a MiB.
RECORDS_PER_MIB = 1024
OTLP = {"sizer": "bytes", "min_size": 1024**2, "max_size": 3 * 1024**2}
QUEUED = {"clickhouse": {"min_size": 8192}, "otlp/hyperdx": OTLP, "otlp/gateway": OTLP}


def configs(sets: list[str]) -> dict[str, dict]:
    """Every collector config the chart renders, keyed by its ConfigMap file."""
    found = {}
    for doc in render(sets):
        if doc["kind"] != "ConfigMap":
            continue
        for name, body in doc["data"].items():
            tree = yaml.safe_load(body)
            if isinstance(tree, dict) and "service" in tree:
                found[f"{doc['metadata']['name']}/{name}"] = tree
    return found


@pytest.mark.parametrize("case", CASES)
def test_every_exporter_batches_in_its_own_queue(case: str) -> None:
    sets = [
        *CASES[case],
        "exporters.hyperdx.enabled=true",
        "exporters.hyperdx.endpoint=hyperdx.example.com:4317",
    ]
    rendered = configs(sets)
    assert len(rendered) == (2 if case == "default" else 3), sorted(rendered)
    batched = set()
    for name, tree in rendered.items():
        assert "batch" not in tree["processors"], name
        for pipeline, spec in tree["service"]["pipelines"].items():
            assert "batch" not in spec["processors"], (name, pipeline)
        for exporter in QUEUED.keys() & tree["exporters"].keys():
            queue = tree["exporters"][exporter]["sending_queue"]
            assert queue["sizer"] == "items", (name, exporter)
            assert queue["batch"] == {
                "flush_timeout": "5s",
                **QUEUED[exporter],
            }, (name, exporter)
            assert queue["queue_size"] >= 8192, (name, exporter)
            batched.add(exporter)
    assert batched == QUEUED.keys()


@pytest.mark.parametrize(
    "sinks",
    [
        ["exporters.hyperdx.enabled=false"],
        ["exporters.hyperdx.enabled=true", "exporters.hyperdx.endpoint=x:4317"],
    ],
    ids=["one", "two"],
)
@pytest.mark.parametrize(("limit", "mib"), [("1Gi", 1024), ("8Gi", 8192)])
def test_the_gateways_queues_share_half_its_memory_limit(
    sinks: list[str], limit: str, mib: int
) -> None:
    tree = configs([*sinks, f"gateway.resources.limits.memory={limit}"])
    (gateway,) = [t for n, t in tree.items() if n.endswith("gateway-config.yaml")]
    depths = [
        gateway["exporters"][name]["sending_queue"]["queue_size"]
        for name in QUEUED.keys() & gateway["exporters"].keys()
    ]
    assert sum(depths) == mib // 2 * RECORDS_PER_MIB, depths


def test_the_node_agents_queue_is_a_quarter_of_its_memory_limit() -> None:
    for limit, mib in (("512Mi", 512), ("1Gi", 1024)):
        tree = configs([f"daemonset.resources.limits.memory={limit}"])
        (agent,) = [t for n, t in tree.items() if n.endswith("daemonset-config.yaml")]
        depth = agent["exporters"]["otlp/gateway"]["sending_queue"]["queue_size"]
        assert depth == mib // 4 * RECORDS_PER_MIB
