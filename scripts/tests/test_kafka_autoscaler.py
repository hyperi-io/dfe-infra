#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_kafka_autoscaler.py
#  Purpose:      Prove the KEDA broker-count autoscaler never renders with an
#                empty trigger list, nor over brokers that hold the controllers.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""At the shipped scale-profile defaults kafka.autoscaling.enabled is true and the
Prometheus trigger is off. KEDA's CRD marks `triggers` required, so the chart renders
the ScaledObject only with its trigger, and NOTES.txt says why nothing rendered.

    python3 scripts/tests/test_kafka_autoscaler.py

Needs `helm` on PATH. No test runner, matching the other checks here.
"""

import contextlib
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import yaml

from _expect import expect, standalone, summary

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHART = REPO_ROOT / "helm" / "charts" / "kafka"
VALUES = REPO_ROOT / "argocd" / "values"

# The cascade a real scale-tier deploy layers, minus the deploy-repo overlay.
BASE_CASCADE = [VALUES / "common.yaml", VALUES / "profile-scale.yaml"]


def render(*extra_values: Path) -> list[dict]:
    """Every manifest the chart renders under the scale cascade."""
    cmd = ["helm", "template", "kafka", str(CHART), "--set", "appNamespace=dfe"]
    for v in [*BASE_CASCADE, *extra_values]:
        cmd += ["-f", str(v)]
    out = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise SystemExit(f"helm template failed:\n{out.stderr}")
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def render_notes(*extra_values: Path) -> str:
    """NOTES.txt's rendered text. `helm template` never prints it -- NOTES
    lives in the release's `.Info.Notes`, a separate field from the manifest
    list `--show-only` filters over, not one of the documents `template`
    emits at all. `helm install --dry-run=client` does print it, appended
    after a `NOTES:` marker, so that is what this reads."""
    cmd = [
        "helm",
        "install",
        "kafka",
        str(CHART),
        "--dry-run=client",
        "--namespace",
        "default",
        "--set",
        "appNamespace=dfe",
    ]
    for v in [*BASE_CASCADE, *extra_values]:
        cmd += ["-f", str(v)]
    out = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise SystemExit(f"helm install --dry-run failed:\n{out.stderr}")
    return out.stdout.rsplit("NOTES:", 1)[-1]


def scaled_objects(docs: list[dict]) -> list[dict]:
    return [d for d in docs if d.get("kind") == "ScaledObject"]


PROMETHEUS = """\
  autoscaling:
    metrics:
      usePrometheus: true
      prometheusUrl: http://prometheus.monitoring:9090
"""
SPLIT = "  controllerPool:\n    enabled: true\n"


@contextlib.contextmanager
def kafka_overlay(body: str) -> Iterator[Path]:
    """A values file holding body under kafka."""
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "overlay.yaml"
        path.write_text(f"kafka:\n{body}", encoding="utf-8", newline="\n")
        yield path


def test_scale_defaults_render_no_autoscaler_and_say_why() -> None:
    """The shipped scale profile names no Prometheus endpoint."""
    docs = render()
    expect(
        "no ScaledObject at the shipped defaults",
        not scaled_objects(docs),
        scaled_objects(docs),
    )
    notes = render_notes()
    expect(
        "NOTES.txt explains autoscaling is armed but idle",
        "autoscaling.enabled is true, but no KEDA ScaledObject was rendered" in notes,
        notes,
    )


def test_the_prometheus_trigger_scales_on_each_brokers_share() -> None:
    """The query sums the cluster, so only AverageValue compares it with one broker's share."""
    with kafka_overlay(PROMETHEUS + SPLIT) as overlay:
        scaled = scaled_objects(render(overlay))
        notes = render_notes(overlay)
    expect("one ScaledObject renders", len(scaled) == 1, scaled)
    triggers = [(t["type"], t["metricType"]) for t in scaled[0]["spec"]["triggers"]]
    expect(
        "its one trigger is the cluster's total, averaged",
        triggers == [("prometheus", "AverageValue")],
        triggers,
    )
    expect(
        "NOTES.txt stays quiet",
        "no KEDA ScaledObject was rendered" not in notes,
        notes,
    )


def test_the_query_reads_one_cluster_at_one_level_of_series() -> None:
    """An unfiltered sum adds the all-topics series to the per-topic ones."""
    # the selector set, the matchers the query carries
    cases = (
        ("", 'topic!="",namespace="default"'),
        ("      selector: 'kube_ns=\"x\"'\n", 'topic!="",kube_ns="x"'),
        ('      selector: ""\n', 'topic!=""'),
    )
    for selector, matchers in cases:
        with kafka_overlay(PROMETHEUS + selector + SPLIT) as overlay:
            scaled = scaled_objects(render(overlay))
        query = scaled[0]["spec"]["triggers"][0]["metadata"]["query"]
        expect(
            f"selector {selector.strip() or 'default'}",
            query
            == "sum(rate(kafka_server_brokertopicmetrics_bytesin_total{"
            + matchers
            + "}[5m])) / 1000000",
            query,
        )


def test_an_autoscaler_over_combined_controllers_is_refused() -> None:
    """Strimzi can't scale a node pool whose nodes are controllers too."""
    with kafka_overlay(PROMETHEUS) as overlay:
        try:
            render(overlay)
        except SystemExit as refused:
            message = str(refused)
        else:
            message = ""
    expect(
        "the refusal names the value to set",
        "kafka.controllerPool.enabled=true" in message,
        message,
    )


REPLICAS_OWNER = "dfe.hyperi.io/replicas-owner"
APPSET = REPO_ROOT / "argocd" / "appsets" / "layer2-data.yaml"


def _pool_owners(docs: list[dict]) -> dict[str, str | None]:
    """Each KafkaNodePool's replicas-owner label, by pool name."""
    return {
        d["metadata"]["name"]: (d["metadata"].get("labels") or {}).get(REPLICAS_OWNER)
        for d in docs
        if d.get("kind") == "KafkaNodePool"
    }


def test_only_the_pool_keda_scales_is_marked_as_keda_owned() -> None:
    """layer2-data ignores spec.replicas only on a pool carrying the label, so a pool
    KEDA does not scale (no trigger, or the controller pool) still converges."""
    with kafka_overlay(SPLIT) as overlay:
        idle = _pool_owners(render(overlay))
    with kafka_overlay(SPLIT + PROMETHEUS) as overlay:
        scaled = _pool_owners(render(overlay))
    expect(
        "no pool is KEDA-owned while no ScaledObject renders",
        set(idle.values()) == {None},
        idle,
    )
    expect(
        "the broker pool is KEDA-owned once the ScaledObject renders",
        scaled.get("dfe-kafka-pool") == "keda",
        scaled,
    )
    expect(
        "the controller pool never is",
        scaled.get("dfe-kafka-controller") is None,
        scaled,
    )


def test_the_appset_ignores_replicas_only_on_a_keda_owned_pool() -> None:
    spec = yaml.safe_load(APPSET.read_text(encoding="utf-8"))["spec"]["template"][
        "spec"
    ]
    rules = [d for d in spec["ignoreDifferences"] if d.get("kind") == "KafkaNodePool"]
    expect("one KafkaNodePool rule", len(rules) == 1, rules)
    rule = rules[0] if rules else {}
    expect("no unconditional jsonPointer on replicas", "jsonPointers" not in rule, rule)
    expect(
        "the jq path selects on the replicas-owner label",
        rule.get("jqPathExpressions")
        == [f'select(.metadata.labels["{REPLICAS_OWNER}"] == "keda") | .spec.replicas'],
        rule,
    )


def main() -> int:
    with standalone():
        test_scale_defaults_render_no_autoscaler_and_say_why()
        test_the_prometheus_trigger_scales_on_each_brokers_share()
        test_the_query_reads_one_cluster_at_one_level_of_series()
        test_an_autoscaler_over_combined_controllers_is_refused()
        test_only_the_pool_keda_scales_is_marked_as_keda_owned()
        test_the_appset_ignores_replicas_only_on_a_keda_owned_pool()
        return summary()


if __name__ == "__main__":
    sys.exit(main())
