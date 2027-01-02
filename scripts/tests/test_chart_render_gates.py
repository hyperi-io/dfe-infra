#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_chart_render_gates.py
#  Purpose:      Two render gates that were wrong in opposite directions -- one
#                refused a render that deploys nothing, one accepted a render that
#                drops half its input.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Rendered assertions for the two gates in dfe-infra #296 and #297.

**#296 -- one SecurityPolicy per route, not per provider.** The gateway chart
ranged its policies over `oidc.providers` inside the per-route range, so every
provider produced its own SecurityPolicy naming the SAME HTTPRoute with no
sectionName. Envoy Gateway calls that a conflict and resolves it by keeping the
oldest creationTimestamp, so a second provider stopped working the moment it
was added and nothing in the apply output said so. `spec.oidc` is a single
object rather than a list, so the policy now carries the designated provider's
login and every provider as a JWT issuer with an Allow rule of its own.

**#297 -- the Redpanda licence gate fired where no Redpanda deploys.** The
`fail` sat above the `mode: cluster` gate, keyed on the provider alone, so a
deployment that moved to `mode: external` and kept `provider: redpanda` could
not render a chart whose Redpanda body was switched off anyway. Single mode
keeps its own check, beside the StatefulSet it actually deploys.

Both are render-time, which is why they are asserted here: the first ships a
manifest that is quietly incomplete, the second refuses to ship at all.

    python3 scripts/tests/test_chart_render_gates.py

Needs `helm` on PATH. No test runner, matching the other checks here.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import yaml

from _expect import expect, standalone, summary

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHARTS = REPO_ROOT / "helm" / "charts"
# The gateway is an edge-module chart, not an app chart -- helm/edge/, not helm/charts/.
GATEWAY = REPO_ROOT / "helm" / "edge" / "gateway"
KAFKA = CHARTS / "kafka"
COMMON = REPO_ROOT / "argocd" / "values" / "common.yaml"

# Two providers on the same routes: the shape that used to render two policies
# per route and keep one of them.
TWO_PROVIDERS = [
    "oidc.enabled=true",
    "oidc.providers[0].name=okta",
    "oidc.providers[0].issuerUrl=https://okta.example.com",
    "oidc.providers[0].clientId=okta-client",
    "oidc.providers[1].name=entra",
    "oidc.providers[1].issuerUrl=https://entra.example.com",
    "oidc.providers[1].clientId=entra-client",
]


def render(
    chart: Path, *sets: str, values: Path | None = None, string: bool = False
) -> list[dict]:
    """Rendered docs. Raises with helm's own message when the chart refuses."""
    out = _helm(chart, *sets, values=values, string=string)
    if out.returncode != 0:
        raise SystemExit(f"helm template failed for {chart.name} {sets}:\n{out.stderr}")
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def render_error(chart: Path, *sets: str, values: Path | None = None) -> str:
    """helm's stderr when the chart refuses to render, or "" when it rendered."""
    out = _helm(chart, *sets, values=values)
    return out.stderr if out.returncode != 0 else ""


def _helm(
    chart: Path, *sets: str, values: Path | None, string: bool = False
) -> subprocess.CompletedProcess[str]:
    cmd = ["helm", "template", chart.name, str(chart)]
    if values is not None:
        cmd += ["-f", str(values)]
    for s in sets:
        # An object's parameters are strings, which --set would read as numbers.
        cmd += ["--set-string" if string and ".parameters." in s else "--set", s]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def policies(docs: list[dict]) -> list[dict]:
    return [d for d in docs if d.get("kind") == "SecurityPolicy"]


def target_names(policy: dict) -> list[str]:
    return [t["name"] for t in policy["spec"]["targetRefs"]]


# --- #296: one SecurityPolicy per route ------------------------------------


def test_two_providers_render_one_policy_per_route() -> None:
    """The defect: a second provider added a second policy on the same route."""
    docs = render(GATEWAY, *TWO_PROVIDERS, values=COMMON)
    targeted = [
        (p["metadata"]["namespace"], t) for p in policies(docs) for t in target_names(p)
    ]
    expect(
        "no HTTPRoute is targeted by more than one SecurityPolicy",
        len(targeted) == len(set(targeted)),
        f"got {sorted(targeted)}",
    )
    expect("the providers still produce policies", len(targeted) > 1, f"got {targeted}")


def test_the_designated_provider_owns_the_login() -> None:
    """spec.oidc takes one provider, so which one is a declaration, not list order."""
    docs = render(GATEWAY, *TWO_PROVIDERS, "oidc.loginProvider=entra", values=COMMON)
    issuers = {p["spec"]["oidc"]["provider"]["issuer"] for p in policies(docs)}
    expect(
        "every policy logs in through the designated provider",
        issuers == {"https://entra.example.com"},
        f"got {sorted(issuers)}",
    )
    clients = {p["spec"]["oidc"]["clientID"] for p in policies(docs)}
    expect(
        "and carries that provider's client",
        clients == {"entra-client"},
        f"got {clients}",
    )


def test_an_unset_designation_takes_the_first_provider() -> None:
    docs = render(GATEWAY, *TWO_PROVIDERS, values=COMMON)
    issuers = {p["spec"]["oidc"]["provider"]["issuer"] for p in policies(docs)}
    expect(
        "an empty loginProvider takes the first entry",
        issuers == {"https://okta.example.com"},
        f"got {sorted(issuers)}",
    )


def test_a_designation_naming_nothing_fails_the_render() -> None:
    """Silently falling back is what this whole issue is about."""
    err = render_error(
        GATEWAY, *TWO_PROVIDERS, "oidc.loginProvider=nosuch", values=COMMON
    )
    expect(
        "an unknown loginProvider refuses to render", "nosuch" in err, f"got {err!r}"
    )
    expect(
        "and the message names what is configured",
        "okta" in err and "entra" in err,
        f"got {err!r}",
    )


def test_every_provider_still_validates_on_the_infra_policy() -> None:
    """Folding the extras in is what stops the second provider being dropped."""
    docs = render(GATEWAY, *TWO_PROVIDERS, values=COMMON)
    admin = [p for p in policies(docs) if p["metadata"]["name"].endswith("-admin")]
    expect(
        "the infra routes render admin policies", len(admin) >= 1, f"got {len(admin)}"
    )
    for p in admin:
        name = p["metadata"]["name"]
        jwt_names = [j["name"] for j in p["spec"]["jwt"]["providers"]]
        expect(
            f"{name}: every provider is a JWT issuer",
            jwt_names == ["okta", "entra"],
            f"got {jwt_names}",
        )
        rule_providers = [
            r["principal"]["jwt"]["provider"]
            for r in p["spec"]["authorization"]["rules"]
        ]
        expect(
            f"{name}: every provider gets an Allow rule",
            rule_providers == ["okta", "entra"],
            f"got {rule_providers}",
        )
        expect(
            f"{name}: unmatched requests are still denied",
            p["spec"]["authorization"]["defaultAction"] == "Deny",
            f"got {p['spec']['authorization']['defaultAction']}",
        )


# --- #297: the Redpanda licence gate ---------------------------------------


def test_external_mode_renders_with_a_leftover_redpanda_provider() -> None:
    """mode: external deploys no broker, so the licence has nothing to cover."""
    docs = render(KAFKA, "kafka.mode=external", "kafka.provider=redpanda")
    kinds = {d.get("kind") for d in docs}
    expect(
        "external mode renders without acceptLicense",
        "Redpanda" not in kinds,
        f"got {kinds}",
    )
    expect(
        "and still renders its external credentials",
        "ExternalSecret" in kinds,
        f"got {kinds}",
    )


def test_cluster_mode_still_refuses_without_the_licence() -> None:
    err = render_error(KAFKA, "kafka.mode=cluster", "kafka.provider=redpanda")
    expect(
        "cluster mode refuses without acceptLicense",
        "acceptLicense" in err,
        f"got {err!r}",
    )


def test_single_mode_still_refuses_without_the_licence() -> None:
    """Single deploys the Redpanda StatefulSet from kafka-single.yaml, which owns this check."""
    err = render_error(KAFKA, "kafka.mode=single", "kafka.provider=redpanda")
    expect(
        "single mode refuses without acceptLicense",
        "acceptLicense" in err,
        f"got {err!r}",
    )


def test_accepting_the_licence_renders_the_redpanda_cluster() -> None:
    # The Redpanda User takes the same store-backed credential as the Strimzi
    # KafkaUser, which needs the namespace the appset passes.
    docs = render(
        KAFKA,
        "kafka.mode=cluster",
        "kafka.provider=redpanda",
        "kafka.redpanda.acceptLicense=true",
        "appNamespace=dfe-local",
    )
    expect(
        "cluster mode renders the Redpanda CR once accepted",
        any(d.get("kind") == "Redpanda" for d in docs),
        f"got {sorted({d.get('kind') for d in docs})}",
    )


REDPANDA_CLUSTER = (
    "kafka.mode=cluster",
    "kafka.provider=redpanda",
    "kafka.redpanda.acceptLicense=true",
    "appNamespace=dfe-local",
)


def test_the_redpanda_cluster_turns_off_both_enterprise_balancers() -> None:
    """Redpanda turns both on by default, and either in use at trial expiry blocks upgrades."""
    for rebalancing in ("true", "false"):
        docs = render(
            KAFKA, *REDPANDA_CLUSTER, f"kafka.rebalancing.enabled={rebalancing}"
        )
        cr = next(d for d in docs if d.get("kind") == "Redpanda")
        cluster = cr["spec"]["clusterSpec"]["config"]["cluster"]
        expect(
            f"rebalancing={rebalancing}: partition balancing is not continuous",
            cluster["partition_autobalancing_mode"] in ("node_add", "off"),
            f"got {cluster['partition_autobalancing_mode']!r}",
        )
        expect(
            f"rebalancing={rebalancing}: core balancing is off",
            cluster["core_balancing_continuous"] is False,
            f"got {cluster.get('core_balancing_continuous')!r}",
        )


def test_a_sized_volume_speed_renders_a_class_the_volume_names() -> None:
    """Redpanda's CR takes no VolumeAttributesClass, so its brokers get a StorageClass."""
    kafka = ("kafka.mode=cluster", "appNamespace=dfe-local")
    speed = {"iops": "6000", "throughput": "500"}
    # chart, values prefix, sets, the class's kind, its extra parameters, the claim's field
    cases = (
        (
            KAFKA,
            "kafka",
            kafka,
            "VolumeAttributesClass",
            {},
            lambda d: d["KafkaNodePool"]["spec"]["storage"]["volumes"][0].get(
                "volumeAttributesClass"
            ),
        ),
        (
            KAFKA,
            "kafka",
            REDPANDA_CLUSTER,
            "StorageClass",
            {"type": "gp3", "encrypted": "true"},
            lambda d: d["Redpanda"]["spec"]["clusterSpec"]["storage"][
                "persistentVolume"
            ].get("storageClass"),
        ),
        (
            CHARTS / "clickhouse-cluster",
            "clickhouse",
            ("clickhouse.mode=cluster",),
            "VolumeAttributesClass",
            {},
            lambda d: d["ClickHouseCluster"]["spec"]["dataVolumeClaimSpec"].get(
                "volumeAttributesClassName"
            ),
        ),
    )
    for chart, key, sets, kind, extra, claimed in cases:
        plain = {d["kind"]: d for d in render(chart, *sets)}
        expect(
            f"{chart.name} {kind}: no speed, no class",
            kind not in plain and not claimed(plain),
            sorted(plain),
        )
        at = f"{key}.storage.volumeAttributes"
        sized = {
            d["kind"]: d
            for d in render(
                chart,
                *sets,
                f"{at}.driverName=ebs.csi.aws.com",
                *(f"{at}.parameters.{k}={v}" for k, v in speed.items()),
                string=True,
            )
        }
        made = sized.get(kind, {})
        expect(
            f"{chart.name} {kind}: the volume names the class",
            made.get("metadata", {}).get("name") == claimed(sized),
            f"{made} against {claimed(sized)}",
        )
        expect(
            f"{chart.name} {kind}: it carries the speed",
            made.get("parameters") == speed | extra
            and made.get("driverName", made.get("provisioner")) == "ebs.csi.aws.com",
            made,
        )
        notes = made.get("metadata", {}).get("annotations", {})
        expect(
            f"{chart.name} {kind}: a class a re-size retires leaves the app Synced",
            notes.get("argocd.argoproj.io/compare-options") == "IgnoreExtraneous"
            and notes.get("argocd.argoproj.io/sync-options") == "Prune=false",
            notes,
        )


def test_the_chart_takes_a_set_partition_count() -> None:
    """The set count and the worked-out one render the same topic count and cap."""
    sized = ("kafka.mode=cluster", "appNamespace=dfe-local", "kafka.replicas=3")

    def config(*sets: str) -> tuple[int, int]:
        cr = next(d for d in render(KAFKA, *sized, *sets) if d["kind"] == "Kafka")
        got = cr["spec"]["kafka"]["config"]
        return int(got["num.partitions"]), int(got["log.retention.bytes"])

    worked_out = config("kafka.sizing.peakMbS=1170")
    assert worked_out[0] == 78
    # what is set, the count rendered
    cases = (
        (("kafka.topicPartitions=78",), 78),
        (("kafka.topicPartitions=78", "kafka.sizing.peakMbS=10"), 78),
        (("kafka.topicPartitions=90", "kafka.sizing.peakMbS=1170"), 90),
        (("kafka.sizing.peakMbS=10",), 12),
    )
    for sets, want in cases:
        got = config(*sets)
        expect(f"{sets}: num.partitions", got[0] == want, got)
        if want == worked_out[0]:
            expect(f"{sets}: the retention cap divides by it", got == worked_out, got)


def test_a_volume_class_is_named_for_all_it_carries() -> None:
    """The name moves with any parameter, and the object is valid and never pruned."""
    long = "arn:aws:kms:us-west-2:111122223333:key/0f0f0f0f-1111-2222-3333-"
    speed = {"iops": "6000", "throughput": "500"}
    # chart, values key, sets, the class's kind, the values that reach it
    charts = (
        (
            KAFKA,
            "kafka",
            ("kafka.mode=cluster", "appNamespace=dfe-local"),
            "VolumeAttributesClass",
        ),
        (KAFKA, "kafka", REDPANDA_CLUSTER, "StorageClass"),
        (
            CHARTS / "clickhouse-cluster",
            "clickhouse",
            ("clickhouse.mode=cluster",),
            "VolumeAttributesClass",
        ),
    )
    parameter_maps = (
        speed,
        speed | {"kmsKeyId": long + "aaaaaaaaaaaa"},
        speed | {"kmsKeyId": long + "bbbbbbbbbbbb"},
        speed | {"type": "io2", "encrypted": "false"},
        {},
    )
    for chart, key, sets, kind in charts:
        names = []
        for parameters in parameter_maps:
            sized = {"driverName": "ebs.csi.aws.com", "parameters": parameters}
            with tempfile.TemporaryDirectory() as tmp:
                values = Path(tmp) / "values.yaml"
                values.write_text(
                    json.dumps({key: {"storage": {"volumeAttributes": sized}}}),
                    encoding="utf-8",
                )
                out = _helm(chart, *sets, values=values)
            what = f"{chart.name} {kind} {sorted(parameters)}"
            expect(f"{what}: renders", out.returncode == 0, out.stderr)
            if out.returncode != 0:
                continue
            text = next(
                (t for t in out.stdout.split("\n---") if f"\nkind: {kind}\n" in t), ""
            )
            made = yaml.safe_load(text) or {}
            meta = made.get("metadata", {})
            names.append(meta.get("name", ""))
            got = made.get("parameters")
            expect(
                f"{what}: string parameters, as given",
                isinstance(got, dict)
                and parameters.items() <= got.items()
                and all(isinstance(v, str) for v in got.values()),
                got,
            )
            expect(
                f"{what}: no key twice",
                all(text.count(f"\n  {k}:") == 1 for k in (got or {})),
                text,
            )
            expect(
                f"{what}: a name Kubernetes takes",
                len(names[-1]) <= 63
                and names[-1][-1:].isalnum()
                and ":" not in names[-1],
                names[-1],
            )
            expect(
                f"{what}: Argo leaves it behind",
                meta.get("annotations", {}).get("argocd.argoproj.io/sync-options")
                == "Prune=false",
                meta,
            )
        expect(
            f"{chart.name} {kind}: one name a parameter map",
            len(set(names)) == len(parameter_maps),
            names,
        )


def test_an_explicit_storage_class_beats_the_sized_one() -> None:
    # chart, values prefix, sets, the claim, its class field
    cases = (
        (
            KAFKA,
            "kafka",
            REDPANDA_CLUSTER,
            lambda d: d["Redpanda"]["spec"]["clusterSpec"]["storage"][
                "persistentVolume"
            ],
            "storageClass",
        ),
        (
            KAFKA,
            "kafka",
            ("kafka.mode=cluster", "appNamespace=dfe-local"),
            lambda d: d["KafkaNodePool"]["spec"]["storage"]["volumes"][0],
            "class",
        ),
        (
            CHARTS / "clickhouse-cluster",
            "clickhouse",
            ("clickhouse.mode=cluster",),
            lambda d: d["ClickHouseCluster"]["spec"]["dataVolumeClaimSpec"],
            "storageClassName",
        ),
    )
    for chart, key, sets, claimed, field in cases:
        at = f"{key}.storage.volumeAttributes"
        docs = render(
            chart,
            *sets,
            f"{key}.storage.storageClass=fast",
            f"{at}.driverName=ebs.csi.aws.com",
            f"{at}.parameters.iops=6000",
            string=True,
        )
        made = {d["kind"]: d for d in docs}
        claim = claimed(made)
        expect(
            f"{chart.name}: the volume takes the class it was given",
            claim[field] == "fast"
            and not [name for name in claim if name.startswith("volumeAttributes")],
            claim,
        )
        expect(
            f"{chart.name}: and no unused class is made",
            not {"StorageClass", "VolumeAttributesClass"} & set(made),
            sorted(made),
        )


def test_the_redpanda_user_finds_its_cluster_by_name() -> None:
    """Given addresses instead, a user made before the brokers waits out the operator's backoff."""
    docs = render(KAFKA, *REDPANDA_CLUSTER)
    user = next(d for d in docs if d["kind"] == "User")
    cluster = next(d for d in docs if d["kind"] == "Redpanda")
    name = cluster["metadata"]["name"]
    assert user["spec"]["cluster"] == {"clusterRef": {"name": name}}
    # Force and Replace would drop the apps' login on every sync of the chart.
    assert "annotations" not in user["metadata"]


def test_the_redpanda_cluster_asks_for_no_privileged_container() -> None:
    """The namespace enforces baseline, which refuses the whole broker pod for one."""
    docs = render(KAFKA, *REDPANDA_CLUSTER)
    spec = next(d for d in docs if d.get("kind") == "Redpanda")["spec"]["clusterSpec"]
    pod = spec["statefulset"]["podTemplate"]["spec"]
    named = [c["name"] for c in pod["initContainers"]]
    expect(
        "the tuning container is off, and the pod template doesn't bring it back",
        spec["tuning"] == {"tune_aio_events": False} and "tuning" not in named,
        f"got {spec.get('tuning')!r} and {named}",
    )


def test_continuous_partition_balancing_is_refused() -> None:
    err = render_error(
        KAFKA,
        *REDPANDA_CLUSTER,
        "kafka.rebalancing.redpanda.partitionAutobalancingMode=continuous",
    )
    expect(
        "continuous partition balancing fails the render",
        "Enterprise feature" in err,
        f"got {err!r}",
    )


def test_single_redpanda_turns_both_off_on_every_start_and_checks() -> None:
    """.bootstrap.yaml reaches only a new volume, so the start script sets them live."""
    docs = render(
        KAFKA,
        "kafka.mode=single",
        "kafka.provider=redpanda",
        "kafka.redpanda.acceptLicense=true",
        "appNamespace=dfe-local",
    )
    sts = next(d for d in docs if d.get("kind") == "StatefulSet")
    script = sts["spec"]["template"]["spec"]["containers"][0]["args"][0]
    for line in (
        "rpk cluster config set partition_autobalancing_mode node_add",
        "rpk cluster config set core_balancing_continuous false",
        "rpk cluster license info --format json",
        '"enterprise_features_in_use":[]',
    ):
        expect(f"the start script runs {line!r}", line in script, "missing")


LICENSED = (
    "kafka.redpanda.enterprise.licenseSecretRef.name=redpanda-license",
    "kafka.rebalancing.redpanda.partitionAutobalancingMode=continuous",
)


def test_a_licensed_cluster_keeps_redpandas_enterprise_defaults() -> None:
    """Beta: naming a licence Secret hands it to the operator and stops forcing the features off."""
    docs = render(KAFKA, *REDPANDA_CLUSTER, *LICENSED)
    spec = next(d for d in docs if d.get("kind") == "Redpanda")["spec"]["clusterSpec"]
    expect(
        "the operator gets the licence Secret",
        spec.get("enterprise", {}).get("licenseSecretRef")
        == {"name": "redpanda-license", "key": "license"},
        str(spec.get("enterprise")),
    )
    cluster = spec["config"]["cluster"]
    expect(
        "core balancing keeps Redpanda's default and continuous partition balancing renders",
        "core_balancing_continuous" not in cluster
        and cluster["partition_autobalancing_mode"] == "continuous",
        str(cluster),
    )


def test_a_licensed_single_broker_applies_the_licence_and_checks_for_a_violation() -> (
    None
):
    docs = render(
        KAFKA,
        "kafka.mode=single",
        "kafka.provider=redpanda",
        "kafka.redpanda.acceptLicense=true",
        "appNamespace=dfe-local",
        LICENSED[0],
    )
    container = next(d for d in docs if d.get("kind") == "StatefulSet")["spec"][
        "template"
    ]["spec"]["containers"][0]
    script = container["args"][0]
    env = {e["name"]: e for e in container["env"]}
    expect(
        "the licence reaches the broker from its Secret",
        env.get("REDPANDA_LICENSE", {}).get("valueFrom", {}).get("secretKeyRef")
        == {"name": "redpanda-license", "key": "license"},
        str(env.get("REDPANDA_LICENSE")),
    )
    expect(
        "the script applies the licence, checks for a violation and forces nothing off",
        "rpk cluster license set --path" in script
        and '"license_violation":false' in script
        and "core_balancing_continuous" not in script,
        script,
    )


def test_the_kafka_provider_is_untouched_by_the_gate() -> None:
    """The gate is Redpanda's licence, not a mode check: Strimzi must be unaffected."""
    # The Strimzi path renders a KafkaUser credential, which needs the namespace
    # the appset passes; the gate under test is upstream of that.
    docs = render(
        KAFKA, "kafka.mode=cluster", "kafka.provider=strimzi", "appNamespace=dfe-local"
    )
    kinds = {d.get("kind") for d in docs}
    expect(
        "a strimzi cluster renders with no licence value",
        "Redpanda" not in kinds,
        f"got {kinds}",
    )


def test_every_packaged_dfe_common_matches_its_source() -> None:
    """A chart renders the archive committed under charts/ so a stale one ships old templates."""
    source = REPO_ROOT / "helm" / "library" / "dfe-common" / "templates"
    want = {f.name: f.read_bytes() for f in source.iterdir()}
    archives = sorted(REPO_ROOT.glob("helm/*/*/charts/dfe-common-*.tgz"))
    expect("charts package dfe-common", bool(archives), "no archive found")
    for archive in archives:
        with tarfile.open(archive) as tar:
            got = {
                Path(m.name).name: tar.extractfile(m).read()
                for m in tar.getmembers()
                if "/templates/" in m.name and m.isfile()
            }
        stale = sorted(f for f in want.keys() | got.keys() if want.get(f) != got.get(f))
        expect(
            f"{archive.relative_to(REPO_ROOT)} holds the library's templates",
            not stale,
            f"run `helm dependency update` in the chart: {stale}",
        )


def main() -> int:
    with standalone():
        for name, fn in sorted(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn()
        return summary()


if __name__ == "__main__":
    sys.exit(main())
