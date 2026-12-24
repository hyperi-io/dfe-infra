#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_managed_kafka_mode.py
#  Purpose:      Prove a managed Kafka provider reaches kafka.mode external and
#                the broker endpoint from the cluster secret alone, and that the
#                network policies open the broker ports for that case.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""kafka.mode on a managed broker -- the path with no deploy-repo overlay.

profile-scale.yaml declares kafka.mode cluster, which is right for Strimzi and
wrong for MSK, Confluent Cloud and Redpanda Cloud. A deploy repo can move it,
but a deployment that supplies none has nothing layered after the profile, so
the mode stays cluster: the MSK bootstrap Job never renders and the baseline
default-deny egress keeps every pod off the broker ports.

The facts are already on the cluster secret, so the fix is the appsets reading
them back. Three things are checked here: the profile default is untouched for
an in-cluster broker, the annotation-driven overlay reaches every chart that
resolves a broker, and bootstrap.sh sets the annotation for exactly the three
managed providers. The protocol travels the same way: all three serve TLS only,
so bootstrap.sh derives SASL_SSL for them and the cluster secret carries it.

The apps render through scripts/dfe-weave, which executes layer2-apps' values
block for the cluster secret's annotations; the loader needs the scalo-service
library (_weave.library), the engine's env renders from dfe-extras offline.

    python3 scripts/tests/test_managed_kafka_mode.py

Needs `helm` on PATH. No test runner, matching the other checks here.
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from _expect import expect, standalone, summary
from _gate import effective_env, golden, object_id
from _weave import render_app, render_extras

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHARTS = REPO_ROOT / "helm" / "charts"
VALUES = REPO_ROOT / "argocd" / "values"
APPSETS = REPO_ROOT / "argocd" / "appsets"
BOOTSTRAP = REPO_ROOT / "bootstrap" / "bootstrap.sh"
CLUSTER_SECRET = REPO_ROOT / "bootstrap" / "templates" / "cluster-secret.yaml.tpl"
AWS_ROOT = REPO_ROOT / "terraform" / "environments" / "aws"

# The valueFiles order every layer2 appset uses, before any overlay.
BASE_CASCADE = [
    VALUES / "common.yaml",
    VALUES / "aws.yaml",
    VALUES / "profile-scale.yaml",
]

# What the appsets render into their `values` block when the cluster secret
# carries a managed broker's facts. A placeholder endpoint (RFC 2606), never a
# real estate address: this repo ships publicly.
MANAGED_BOOTSTRAP = "b-1.example.invalid:9096,b-2.example.invalid:9096"
MANAGED_IAM = "b-1.example.invalid:9098"

MANAGED_OVERLAY = (
    "kafka:\n"
    "  mode: external\n"
    f"  bootstrapServers: {MANAGED_BOOTSTRAP!r}\n"
    "  external:\n"
    "    provider: msk\n"
    f"    bootstrap: {MANAGED_BOOTSTRAP!r}\n"
    "    msk:\n"
    f"      bootstrapIam: {MANAGED_IAM!r}\n"
)

MANAGED_PROVIDERS = ("msk", "confluent-cloud", "redpanda-cloud")
IN_CLUSTER_PROVIDERS = ("strimzi", "redpanda")

# The cluster secret bootstrap.sh writes for an MSK broker, as layer2-apps reads it.
MANAGED_ANNOTATIONS = {
    "dfe.hyperi.io/kafka_mode": "external",
    "dfe.hyperi.io/kafka_provider": "msk",
    "dfe.hyperi.io/kafka_bootstrap": MANAGED_BOOTSTRAP,
    "dfe.hyperi.io/kafka_bootstrap_iam": MANAGED_IAM,
    "dfe.hyperi.io/kafka_security_protocol": "SASL_SSL",
}

# Where the apps render: the scale tier on aws, the cascade BASE_CASCADE names.
APP_CELL = ("scale", "aws")


def render(
    chart: str, *, values: list[Path] | None = None, sets: tuple[str, ...] = ()
) -> list[dict]:
    cmd = ["helm", "template", chart, str(CHARTS / chart)]
    for path in values or BASE_CASCADE:
        cmd += ["-f", str(path)]
    cmd += ["--set", "appNamespace=dfe-aws"]
    for item in sets:
        cmd += ["--set", item]
    out = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise SystemExit(f"helm template failed for {chart}:\n{out.stderr}")
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def with_managed(chart: str) -> list[dict]:
    """The chart as Argo renders it once the annotation-driven block is layered."""
    with tempfile.TemporaryDirectory() as tmp:
        overlay = Path(tmp) / "managed.yaml"
        overlay.write_text(MANAGED_OVERLAY, encoding="utf-8", newline="\n")
        return render(chart, values=[*BASE_CASCADE, overlay])


def kinds(docs: list[dict]) -> set[str]:
    return {d.get("kind", "") for d in docs}


def kafka_egress(docs: list[dict]) -> list[dict]:
    return [
        d
        for d in docs
        if d.get("kind") == "NetworkPolicy"
        and d["metadata"]["name"].startswith("allow-external-kafka-egress-")
    ]


def test_the_profile_default_stays_cluster_for_an_in_cluster_broker() -> None:
    """Nothing here moves a Strimzi deployment: it still gets the Kafka CR."""
    docs = render("kafka")
    expect(
        "the scale profile still renders the Strimzi Kafka CR",
        "Kafka" in kinds(docs),
        f"got {sorted(kinds(docs))}",
    )
    expect(
        "and no MSK bootstrap Job",
        "Job" not in kinds(docs),
        f"got {sorted(kinds(docs))}",
    )
    expect(
        "and the network policies open no broker egress",
        kafka_egress(render("network-policies")) == [],
    )


def test_the_managed_overlay_renders_the_msk_bootstrap_job() -> None:
    """mode external plus provider msk plus an IAM endpoint is the Job's gate."""
    docs = with_managed("kafka")
    expect(
        "a managed broker renders the bootstrap Job",
        "Job" in kinds(docs),
        f"got {sorted(kinds(docs))}",
    )
    expect(
        "and no in-cluster Kafka CR",
        "Kafka" not in kinds(docs),
        f"got {sorted(kinds(docs))}",
    )
    job = next(d for d in docs if d.get("kind") == "Job")
    script = job["spec"]["template"]["spec"]["containers"][0]["command"][-1]
    expect(
        "the Job bootstraps against the IAM endpoint",
        MANAGED_IAM in script,
        "the IAM endpoint never reached the Job's command",
    )


def kafka_tls(env: dict) -> list[str]:
    """The env names that set Kafka TLS: ClickHouse and telemetry have their own."""
    others = ("CLICKHOUSE", "OTEL")
    return sorted(k for k in env if "__TLS__" in k and not any(o in k for o in others))


def test_the_managed_overlay_points_the_apps_at_the_broker() -> None:
    """The profile's bootstrapServers names a Service a managed deploy never creates."""
    rendered = yaml.safe_load(
        (VALUES / "profile-scale.yaml").read_text(encoding="utf-8")
    )
    expect(
        "the profile still defaults to the in-cluster bootstrap",
        rendered["kafka"]["mode"] == "cluster"
        and rendered["kafka"]["bootstrapServers"].endswith(".svc.cluster.local:9092"),
        f"got {rendered['kafka']}",
    )
    docs = render_app("dfe-loader", *APP_CELL, annotations=MANAGED_ANNOTATIONS)
    env = effective_env(docs, "Deployment/dfe-loader")
    brokers = [v for k, v in env.items() if "BROKER" in k or "BOOTSTRAP" in k]
    expect(
        "the loader dials the managed broker",
        MANAGED_BOOTSTRAP in brokers,
        f"got {brokers}",
    )
    expect(
        "and trusts the OS store for it, never the in-cluster cluster CA",
        not kafka_tls(env),
        f"got {kafka_tls(env)}",
    )
    in_cluster = effective_env(golden("dfe-loader", *APP_CELL), "Deployment/dfe-loader")
    expect(
        "and an in-cluster deploy keeps the profile's TLS listener",
        in_cluster.get("DFE_LOADER_KAFKA_BROKERS")
        == rendered["kafka"]["tls"]["bootstrapServers"],
        f"got {in_cluster.get('DFE_LOADER_KAFKA_BROKERS')!r}",
    )


def test_the_managed_overlay_opens_the_broker_egress() -> None:
    """The half the live cycle proved missing: policy, not an AWS control."""
    policies = kafka_egress(with_managed("network-policies"))
    expect(
        "a managed broker opens the broker egress", policies != [], "no policy rendered"
    )
    namespaces = {p["metadata"]["namespace"] for p in policies}
    expect(
        "including the namespace the bootstrap Job runs in",
        "strimzi" in namespaces,
        f"got {sorted(namespaces)}",
    )
    ports = {
        port["port"]
        for p in policies
        for rule in p["spec"]["egress"]
        for port in rule.get("ports", [])
    }
    expect(
        "on the SCRAM and IAM listeners both",
        {9096, 9098} <= ports,
        f"got {sorted(ports)}",
    )


def test_the_engine_reaches_a_managed_broker() -> None:
    """The engine dials the broker for its topic set and holds readiness on the
    dead-letter topics, so an egress list without it leaves every app in Init."""
    env = next(
        d
        for d in render_extras("dfe-engine", *APP_CELL, annotations=MANAGED_ANNOTATIONS)
        if object_id(d) == "ConfigMap/dfe-engine-env"
    )["data"]
    expect(
        "the engine is pointed at the managed broker",
        env.get("DFE_ENGINE_KAFKA_BOOTSTRAP_SERVERS") == MANAGED_BOOTSTRAP,
        f"got {env.get('DFE_ENGINE_KAFKA_BOOTSTRAP_SERVERS')!r}",
    )
    engine = [
        p
        for p in kafka_egress(with_managed("network-policies"))
        if p["spec"]["podSelector"].get("matchLabels", {}).get("app.kubernetes.io/name")
        == "dfe-engine"
    ]
    ports = {
        port["port"]
        for p in engine
        for rule in p["spec"]["egress"]
        for port in rule["ports"]
    }
    expect(
        "so the network policies open the SCRAM listener to the engine",
        9096 in ports,
        f"engine policies: {[p['metadata']['name'] for p in engine]}",
    )


def test_bootstrap_sets_external_for_exactly_the_managed_providers() -> None:
    """The mode is derived from the provider, never asked for twice."""
    script = BOOTSTRAP.read_text(encoding="utf-8")
    case = re.search(r'case "\$\{DFE_KAFKA_PROVIDER\}" in\n(.*?)\nesac', script, re.S)
    expect("bootstrap.sh derives kafka.mode from the provider", case is not None)
    body = case.group(1) if case else ""
    arm = re.search(r'^\s*([a-z|-]+)\)\s*DFE_KAFKA_MODE="external"', body, re.M)
    named = set(arm.group(1).split("|")) if arm else set()
    expect(
        "exactly the managed providers resolve to external",
        named == set(MANAGED_PROVIDERS),
        f"got {sorted(named)}",
    )
    for provider in IN_CLUSTER_PROVIDERS:
        expect(
            f"{provider} keeps the profile's own mode",
            provider not in named,
            f"named in: {sorted(named)}",
        )


PROTOCOL_ENV = "DFE_KAFKA_SECURITY_PROTOCOL"
PROTOCOL_ANNOTATION = "dfe.hyperi.io/kafka_security_protocol"


def derived(provider: str) -> tuple[str, str] | None:
    """bootstrap.sh's own mode and protocol derivation, run for one provider.

    Executes the script's text from the mode's reset to the protocol's export,
    so a changed case arm or condition is what gets tested. None when either
    end is missing.
    """
    script = BOOTSTRAP.read_text(encoding="utf-8")
    start = script.find('DFE_KAFKA_MODE=""')
    end = script.find(f"export {PROTOCOL_ENV}\n")
    bash = shutil.which("bash")
    if start < 0 or end < start or bash is None:
        return None
    snippet = (
        script[start:end]
        + f'printf "%s|%s" "$DFE_KAFKA_MODE" "${{{PROTOCOL_ENV}:-}}"\n'
    )
    out = subprocess.run(
        [bash, "-c", snippet],
        env={"DFE_KAFKA_PROVIDER": provider},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if out.returncode != 0:
        raise SystemExit(
            f"bootstrap.sh's derivation failed for {provider!r}:\n{out.stderr}"
        )
    mode, _, protocol = out.stdout.partition("|")
    return mode, protocol


def test_bootstrap_derives_tls_for_exactly_the_managed_providers() -> None:
    """Every managed provider serves TLS only, and common.yaml names the in-cluster
    brokers' plain listener -- so a managed deploy left on it cannot connect."""
    for provider in MANAGED_PROVIDERS:
        got = derived(provider)
        expect(
            f"bootstrap.sh derives external + SASL_SSL for {provider}",
            got == ("external", "SASL_SSL"),
            f"got {got!r}",
        )
    for provider in (*IN_CLUSTER_PROVIDERS, ""):
        got = derived(provider)
        expect(
            f"{provider or 'no provider'} derives no protocol, so common.yaml's stands",
            got == ("", ""),
            f"got {got!r}",
        )


def test_the_cluster_secret_carries_the_protocol() -> None:
    template = CLUSTER_SECRET.read_text(encoding="utf-8")
    expect(
        f"the cluster secret carries {PROTOCOL_ANNOTATION}",
        f'{PROTOCOL_ANNOTATION}: "${{{PROTOCOL_ENV}}}"' in template,
        "annotation missing from the cluster-secret template",
    )


def test_the_redpanda_operator_selector_matches_a_label_bootstrap_sets() -> None:
    """layer-scale installs the Redpanda operator by cluster LABEL, which bootstrap must write."""
    appset = (APPSETS / "layer-scale.yaml").read_text(encoding="utf-8")
    expect(
        "the Redpanda operator appset selects on the provider label",
        "dfe.hyperi.io/kafka-provider: redpanda" in appset,
        "selector changed: update the label this test checks",
    )
    labels = CLUSTER_SECRET.read_text(encoding="utf-8").split("  annotations:")[0]
    expect(
        "the cluster secret labels the provider",
        'dfe.hyperi.io/kafka-provider: "${DFE_KAFKA_PROVIDER}"' in labels,
        "label missing from the cluster-secret template's labels block",
    )


def test_every_appset_reads_the_mode_back() -> None:
    """A fact on the cluster secret that no appset reads is a fact nothing uses."""
    for name in ("layer2-apps.yaml", "layer2-data.yaml", "layer2-platform.yaml"):
        body = (APPSETS / name).read_text(encoding="utf-8")
        expect(
            f"{name} reads the kafka_mode annotation",
            "dfe.hyperi.io/kafka_mode" in body,
            f"not found in {name}",
        )
        expect(
            f"{name} lands it on kafka.mode",
            re.search(r"kafka:\n\s+(\{\{-.*\n\s+)*mode: ", body) is not None,
            f"no kafka.mode block in {name}",
        )
    for name in ("layer2-apps.yaml", "layer2-data.yaml"):
        body = (APPSETS / name).read_text(encoding="utf-8")
        expect(
            f"{name} reads the broker endpoint too",
            'dfe.hyperi.io/kafka_bootstrap"' in body,
            f"not found in {name}",
        )


MESSAGE_SIZE_ENV = "DFE_KAFKA_MESSAGE_MAX_BYTES"
MESSAGE_SIZE_ANNOTATION = "dfe.hyperi.io/kafka_message_max_bytes"


def test_the_root_hands_on_the_size_each_managed_body_was_given() -> None:
    """The engine creates every topic at the size the brokers were built for, so the
    output reads the same variable the root passes a body that takes one, never a
    second copy. redpanda-cloud takes none: the output is the only reader there."""
    main_tf = (AWS_ROOT / "main.tf").read_text(encoding="utf-8")
    outputs = (AWS_ROOT / "outputs.tf").read_text(encoding="utf-8")
    block = re.search(rf'output "{MESSAGE_SIZE_ENV}" \{{\n(.*?)\n\}}', outputs, re.S)
    expect(
        f"the aws root emits {MESSAGE_SIZE_ENV}", block is not None, "no such output"
    )
    body = block.group(1) if block else ""
    for module, source in (
        ("kafka", "var.kafka.msk.message_max_bytes"),
        ("confluent", "var.kafka.message_max_bytes"),
    ):
        module_block = re.search(rf'module "{module}" \{{\n(.*?)\n\}}', main_tf, re.S)
        passed = module_block is not None and re.search(
            rf"^\s*message_max_bytes\s*=\s*{re.escape(source)}\s*$",
            module_block.group(1),
            re.M,
        )
        expect(
            f"module {module} is given {source}",
            bool(passed),
            "the root passes something else",
        )
        expect(f"and the output reads {source}", source in body, body)
    expect(
        "the output reads var.kafka.message_max_bytes for redpanda-cloud too",
        '"redpanda-cloud"' in body and "var.kafka.message_max_bytes" in body,
        body,
    )
    expect(
        "an in-cluster broker gets an empty value",
        re.search(r':\s*""\s*\)', body) is not None,
        body,
    )


def test_the_size_travels_bootstrap_to_the_engine_chart() -> None:
    """Each hop spells the fact on its own, and a miss renders empty: the engine
    then creates its topics at its own default, above a managed ceiling."""
    script = BOOTSTRAP.read_text(encoding="utf-8")
    expect(
        f"bootstrap.sh defaults {MESSAGE_SIZE_ENV} empty",
        f'export {MESSAGE_SIZE_ENV}="${{{MESSAGE_SIZE_ENV}:-}}"' in script,
    )
    template = CLUSTER_SECRET.read_text(encoding="utf-8")
    expect(
        f"the cluster secret carries {MESSAGE_SIZE_ANNOTATION}",
        f'{MESSAGE_SIZE_ANNOTATION}: "${{{MESSAGE_SIZE_ENV}}}"' in template,
    )
    doc = yaml.safe_load((APPSETS / "layer2-apps.yaml").read_text(encoding="utf-8"))
    values_block = doc["spec"]["template"]["spec"]["sources"][0]["helm"]["values"]
    expect(
        "layer2-apps reads the annotation",
        f'$kafkaMessageMaxBytes := index .metadata.annotations "{MESSAGE_SIZE_ANNOTATION}"'
        in values_block,
        values_block,
    )
    expect(
        "and lands it on kafka.messageMaxBytes under the managed block",
        "messageMaxBytes: {{ $kafkaMessageMaxBytes | quote }}" in values_block
        and len(re.findall(r"^kafka:", values_block, re.M)) == 1,
        values_block,
    )


def test_the_managed_overlay_gives_the_engine_the_topic_size() -> None:
    """What the appset renders for a managed broker, as the engine's env carries it.

    dfe-extras writes the engine's env into dfe-engine-env, which the engine's
    thin chart reads through envFrom.
    """
    facts = {**MANAGED_ANNOTATIONS, MESSAGE_SIZE_ANNOTATION: "8388608"}
    docs = render_extras("dfe-engine", *APP_CELL, annotations=facts)
    env = next(d for d in docs if object_id(d) == "ConfigMap/dfe-engine-env")["data"]
    expect(
        "the engine creates its topics at the managed size",
        env.get("DFE_ENGINE_KAFKA_TOPIC_MAX_MESSAGE_BYTES") == "8388608",
        f"got {env.get('DFE_ENGINE_KAFKA_TOPIC_MAX_MESSAGE_BYTES')!r}",
    )


RETENTION_ENV = "DFE_KAFKA_RETENTION_MS"
RETENTION_ANNOTATION = "dfe.hyperi.io/kafka_retention_ms"


def test_the_root_hands_on_the_dials_retention() -> None:
    """A SaaS broker's default retention is the vendor's, so the output hands the
    engine the dial's, from the same variable each provider's dial fills."""
    outputs = (AWS_ROOT / "outputs.tf").read_text(encoding="utf-8")
    block = re.search(rf'output "{RETENTION_ENV}" \{{\n(.*?)\n\}}', outputs, re.S)
    expect(f"the aws root emits {RETENTION_ENV}", block is not None, "no such output")
    body = block.group(1) if block else ""
    expect("msk reads its own block", "var.kafka.msk.log_retention_ms" in body, body)
    expect(
        "both SaaS bodies read the top-level value",
        '"confluent-cloud", "redpanda-cloud"' in body
        and "var.kafka.log_retention_ms" in body,
        body,
    )
    expect(
        "an in-cluster broker gets an empty value",
        re.search(r':\s*""\s*\)', body) is not None,
        body,
    )


def test_the_retention_travels_bootstrap_to_the_engine_chart() -> None:
    """Each hop spells the fact on its own, and a miss renders empty: the engine
    then leaves its topics at the broker's default retention."""
    script = BOOTSTRAP.read_text(encoding="utf-8")
    expect(
        f"bootstrap.sh defaults {RETENTION_ENV} empty",
        f'export {RETENTION_ENV}="${{{RETENTION_ENV}:-}}"' in script,
    )
    template = CLUSTER_SECRET.read_text(encoding="utf-8")
    expect(
        f"the cluster secret carries {RETENTION_ANNOTATION}",
        f'{RETENTION_ANNOTATION}: "${{{RETENTION_ENV}}}"' in template,
    )
    doc = yaml.safe_load((APPSETS / "layer2-apps.yaml").read_text(encoding="utf-8"))
    values_block = doc["spec"]["template"]["spec"]["sources"][0]["helm"]["values"]
    expect(
        "layer2-apps reads the annotation",
        f'$kafkaRetentionMs := index .metadata.annotations "{RETENTION_ANNOTATION}"'
        in values_block,
        values_block,
    )
    expect(
        "and lands it on kafka.topicRetentionMs",
        "topicRetentionMs: {{ $kafkaRetentionMs | quote }}" in values_block,
        values_block,
    )


def test_the_managed_overlay_gives_the_engine_the_topic_retention() -> None:
    """What the appset renders for a managed broker, as the engine's env carries it."""
    facts = {**MANAGED_ANNOTATIONS, RETENTION_ANNOTATION: "259200000"}
    docs = render_extras("dfe-engine", *APP_CELL, annotations=facts)
    env = next(d for d in docs if object_id(d) == "ConfigMap/dfe-engine-env")["data"]
    expect(
        "the engine creates its topics with the dial's retention",
        env.get("DFE_ENGINE_KAFKA_TOPIC_RETENTION_MS") == "259200000",
        f"got {env.get('DFE_ENGINE_KAFKA_TOPIC_RETENTION_MS')!r}",
    )
    in_cluster = effective_env(golden("dfe-engine", *APP_CELL), "Deployment/dfe-engine")
    expect(
        "an in-cluster broker leaves the engine's default",
        "DFE_ENGINE_KAFKA_TOPIC_MAX_MESSAGE_BYTES" not in in_cluster,
        "the variable was rendered",
    )


TOPIC_RF_ENV = "DFE_ENGINE_KAFKA_TOPIC_REPLICATION_FACTOR"
MANAGED_TOPIC_RF = "3"


def test_a_managed_broker_gets_source_topics_at_three_replicas() -> None:
    """Confluent Cloud and Redpanda Cloud refuse a topic below 3 replicas, and MSK's
    min.insync.replicas of 2 refuses acks=all on fewer, so the engine is handed 3.

    Rendered on the single tier, which hands the engine no factor of its own, so
    the 3 can only have come from the managed block.
    """
    for provider in MANAGED_PROVIDERS:
        facts = {**MANAGED_ANNOTATIONS, "dfe.hyperi.io/kafka_provider": provider}
        docs = render_extras("dfe-engine", "single", "aws", annotations=facts)
        env = next(d for d in docs if object_id(d) == "ConfigMap/dfe-engine-env")[
            "data"
        ]
        expect(
            f"{provider}: the engine creates source topics at {MANAGED_TOPIC_RF} replicas",
            env.get(TOPIC_RF_ENV) == MANAGED_TOPIC_RF,
            f"got {env.get(TOPIC_RF_ENV)!r}",
        )
    in_cluster = effective_env(
        golden("dfe-engine", "single", "aws"), "Deployment/dfe-engine"
    )
    expect(
        "one in-cluster broker leaves the factor to the engine",
        TOPIC_RF_ENV not in in_cluster,
        f"got {in_cluster.get(TOPIC_RF_ENV)!r}",
    )


def test_the_managed_factor_rides_the_managed_block_alone() -> None:
    """Under kafka_mode external, beside the endpoint, so an in-cluster deploy never gets it."""
    doc = yaml.safe_load((APPSETS / "layer2-apps.yaml").read_text(encoding="utf-8"))
    for index, source in enumerate(doc["spec"]["template"]["spec"]["sources"][:2]):
        block = source["helm"]["values"]
        managed = re.search(
            r'\{\{- if eq \$kafkaMode "external" \}\}\n(?:\s*#.*\n)*\s*topicReplicationFactor: 3\n',
            block,
        )
        expect(
            f"source {index} sets the factor under kafka_mode external",
            managed is not None,
            "no topicReplicationFactor under the managed block",
        )


TLS_POLICY_ENV = "DFE_KAFKA_TLS_POLICY"
TLS12_ENV = "DFE_KAFKA_TLS12"
TLS12_ANNOTATION = "dfe.hyperi.io/kafka_tls12"
MSK_POLICIES = ("MSK-TLS1.2-Default-2026", "MSK-TLSv1.3-2026", "MSK-TLSv1.3-Only-2026")


def tls12(provider: str, policy: str) -> str | None:
    """bootstrap.sh's TLS 1.2 switch for one provider and policy; None when it refuses."""
    script = BOOTSTRAP.read_text(encoding="utf-8")
    start = script.find(f'export {TLS_POLICY_ENV}="${{{TLS_POLICY_ENV}:-}}"')
    end = script.find(f"export {TLS12_ENV}\n")
    bash = shutil.which("bash")
    if start < 0 or end < start or bash is None:
        raise SystemExit("bootstrap.sh's TLS 1.2 switch was not found")
    out = subprocess.run(
        [bash, "-c", script[start:end] + f'printf "%s" "${TLS12_ENV}"\n'],
        env={"DFE_KAFKA_PROVIDER": provider, TLS_POLICY_ENV: policy},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return out.stdout if out.returncode == 0 else None


def test_bootstrap_turns_the_floor_off_only_for_msk_without_tls13() -> None:
    """MSK serves TLS 1.2 alone on no policy or the TLS 1.2 default, and every other
    provider serves TLS 1.3, so only those two take the TLS 1.2 exception."""
    cases = [
        ("msk", "", "true"),
        ("msk", "MSK-TLS1.2-Default-2026", "true"),
        ("msk", "MSK-TLSv1.3-2026", ""),
        ("msk", "MSK-TLSv1.3-Only-2026", ""),
        *(
            (p, "", "")
            for p in ("confluent-cloud", "redpanda-cloud", *IN_CLUSTER_PROVIDERS, "")
        ),
        ("msk", "MSK-TLSv1.3-Only", None),
        ("confluent-cloud", "MSK-TLSv1.3-Only-2026", None),
    ]
    for provider, policy, want in cases:
        got = tls12(provider, policy)
        expect(
            f"{provider or 'no provider'} on {policy or 'no policy'} gives {want!r}",
            got == want,
            f"got {got!r}",
        )


def test_the_policy_travels_root_to_the_cluster_secret() -> None:
    outputs = (AWS_ROOT / "outputs.tf").read_text(encoding="utf-8")
    block = re.search(rf'output "{TLS_POLICY_ENV}" \{{\n(.*?)\n\}}', outputs, re.S)
    expect(
        f"the aws root emits {TLS_POLICY_ENV} from the msk dial",
        block is not None and "var.kafka.msk.tls_security_policy" in block.group(1),
        block.group(1) if block else "no such output",
    )
    template = CLUSTER_SECRET.read_text(encoding="utf-8")
    expect(
        f"the cluster secret carries {TLS12_ANNOTATION}",
        f'{TLS12_ANNOTATION}: "${{{TLS12_ENV}}}"' in template,
    )


def apps_values(service: str, annotations: dict[str, str], source: int) -> dict:
    """layer2-apps' `values` block of one source, executed for one service and cluster secret."""
    doc = yaml.safe_load((APPSETS / "layer2-apps.yaml").read_text(encoding="utf-8"))
    block = doc["spec"]["template"]["spec"]["sources"][source]["helm"]["values"]
    facts = {
        "metadata": {"annotations": annotations, "labels": {}},
        "deploy": {"service": service, "instance": "default"},
    }
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(tmp) / "appset"
        (chart / "templates").mkdir(parents=True)
        (chart / "Chart.yaml").write_text(
            "apiVersion: v2\nname: appset\nversion: 0.0.0\n", encoding="utf-8"
        )
        (chart / "templates" / "_block.tpl").write_text(
            '{{- define "block" -}}{{- with .Values }}\n'
            + block
            + "\n{{- end }}{{- end -}}\n",
            encoding="utf-8",
        )
        (chart / "templates" / "out.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: appset\ndata:\n"
            '  values.yaml: |\n{{ include "block" . | trim | indent 4 }}\n',
            encoding="utf-8",
        )
        (Path(tmp) / "facts.yaml").write_text(yaml.safe_dump(facts), encoding="utf-8")
        out = subprocess.run(
            [
                "helm",
                "template",
                "appset",
                str(chart),
                "-f",
                str(Path(tmp) / "facts.yaml"),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    if out.returncode != 0:
        raise SystemExit(
            f"layer2-apps' values block failed for {service}:\n{out.stderr}"
        )
    configmap = next(d for d in yaml.safe_load_all(out.stdout) if d)
    return yaml.safe_load(configmap["data"]["values.yaml"] or "") or {}


# Where each app's config file holds a Kafka connection's TLS settings.
EXCEPTION_PATHS = {
    "dfe-receiver": [("kafka", "tls")],
    "dfe-loader": [("kafka", "tls")],
    "dfe-fetcher": [("kafka", "tls")],
    "dfe-archiver": [("kafka", "tls")],
    "dfe-transform-elastic": [("kafka", "tls")],
    "dfe-transform-vrl": [("source", "tls"), ("sink", "tls")],
    "dfe-transform-vector": [("source", "tls"), ("sink", "tls")],
}


def _exceptions(values: dict, service: str) -> list[object]:
    found = []
    for path in EXCEPTION_PATHS[service]:
        node: object = values.get("configOverrides") or {}
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        found.append(node.get("exception") if isinstance(node, dict) else None)
    return found


# bootstrap.sh writes the ConfigMap, and each Kafka client's values mount it here.
OPERATOR_OPENSSL_CONF = "/etc/dfe-kafka-openssl/openssl.cnf"


def _secret(provider: str, tls12: str = "") -> dict[str, str]:
    if provider in IN_CLUSTER_PROVIDERS:
        return {"dfe.hyperi.io/kafka_provider": provider}
    return {
        **MANAGED_ANNOTATIONS,
        "dfe.hyperi.io/kafka_provider": provider,
        "dfe.hyperi.io/kafka_message_max_bytes": "4194304",
        TLS12_ANNOTATION: tls12,
    }


def test_every_kafka_client_takes_the_managed_exception() -> None:
    """public_pki on every connection of every app that reads a config file, the
    TLS 1.2 version and the mounted operator OPENSSL_CONF only where the broker has
    no TLS 1.3, and nothing on an in-cluster broker."""
    scenarios = [
        (
            "msk",
            "true",
            {"name": "msk", "signatures": "public_pki", "versions": "tls12"},
            OPERATOR_OPENSSL_CONF,
        ),
        ("msk", "", {"name": "msk", "signatures": "public_pki"}, None),
        (
            "confluent-cloud",
            "",
            {"name": "confluent-cloud", "signatures": "public_pki"},
            None,
        ),
        (
            "redpanda-cloud",
            "",
            {"name": "redpanda-cloud", "signatures": "public_pki"},
            None,
        ),
        ("strimzi", "", None, None),
    ]
    for source in (0, 1):
        for provider, flag, want, openssl in scenarios:
            for service in EXCEPTION_PATHS:
                values = apps_values(service, _secret(provider, flag), source)
                got = [
                    {k: v for k, v in e.items() if k != "reason"}
                    if isinstance(e, dict)
                    else e
                    for e in _exceptions(values, service)
                ]
                reasons = [
                    e.get("reason")
                    for e in _exceptions(values, service)
                    if isinstance(e, dict)
                ]
                expect(
                    f"source {source}: {service} on {provider} tls12={flag!r} takes {want}",
                    got == [want] * len(got) and all(reasons),
                    f"got {_exceptions(values, service)!r}",
                )
                env = values.get("extraEnv") or {}
                expect(
                    f"source {source}: {service} on {provider} tls12={flag!r} sets OPENSSL_CONF {openssl!r}",
                    env.get("OPENSSL_CONF") == openssl
                    and ("OPENSSL_CONF" in env) == (openssl is not None),
                    f"got {env!r}",
                )
            engine = apps_values("dfe-engine", _secret(provider, flag), source)
            kafka = ((engine.get("engineTls") or {}).get("exceptions") or {}).get(
                "kafka"
            )
            got_kafka = (
                {k: v for k, v in kafka.items() if k != "reason"}
                if isinstance(kafka, dict)
                else kafka
            )
            expect(
                f"source {source}: dfe-engine on {provider} tls12={flag!r} takes {want}",
                got_kafka == want and (kafka is None or bool(kafka.get("reason"))),
                f"got {engine!r}",
            )
            engine_env = engine.get("extraEnv") or {}
            expect(
                f"source {source}: dfe-engine on {provider} tls12={flag!r} keeps its config file and sets OPENSSL_CONF {openssl!r}",
                "configOverrides" not in engine
                and engine_env.get("OPENSSL_CONF") == openssl
                and ("OPENSSL_CONF" in engine_env) == (openssl is not None),
                f"got {engine!r}",
            )


OPENSSL_TEMPLATE = REPO_ROOT / "bootstrap" / "templates" / "kafka-openssl-tls12.yaml"


def test_bootstrap_writes_the_operator_config_only_for_tls12() -> None:
    """The ConfigMap admits TLS 1.2 and keeps TLS 1.3 to the CNSA suite scalo checks for.

    bootstrap.sh applies it before the cluster secret that rolls the clients onto it,
    only where the broker has no TLS 1.3, and deletes it otherwise.
    """
    cm = yaml.safe_load(OPENSSL_TEMPLATE.read_text(encoding="utf-8"))
    conf = cm["data"]["openssl.cnf"]
    expect(
        "the template is ConfigMap dfe-kafka-openssl-tls12 with the TLS 1.2 floor and the CNSA suite",
        object_id(cm) == "ConfigMap/dfe-kafka-openssl-tls12"
        and "MinProtocol = TLSv1.2" in conf
        and "Ciphersuites = TLS_AES_256_GCM_SHA384" in conf,
        f"got {cm!r}",
    )
    script = BOOTSTRAP.read_text(encoding="utf-8")
    guarded = re.search(
        r'if \[\[ "\$\{DFE_KAFKA_TLS12\}" == "true" \]\]; then\n'
        r'[^\n]*apply -f "\$\{TEMPLATES_DIR\}/kafka-openssl-tls12\.yaml"\n'
        r"[^\n]*\n"
        r"else\n"
        r"[^\n]*delete configmap dfe-kafka-openssl-tls12 --ignore-not-found\n",
        script,
    )
    expect(
        "bootstrap.sh applies it under DFE_KAFKA_TLS12 alone and deletes it otherwise",
        guarded is not None and script.count("kafka-openssl-tls12.yaml") == 1,
        "no guarded apply and delete found",
    )
    expect(
        "the ConfigMap lands before the cluster secret that rolls the clients",
        guarded is not None
        and guarded.start() < script.index("cluster-secret.yaml.tpl"),
        "the apply comes after the cluster secret",
    )


def test_every_kafka_client_reads_the_mounted_operator_config() -> None:
    """Each Kafka client mounts the ConfigMap as a file in a root-owned directory, since
    scalo rejects a config whose directory others can write, and on tls12 names it."""
    annotations = {
        **_secret("msk", "true"),
        "dfe.hyperi.io/kafka_message_max_bytes": "8388608",
    }
    for service in [*EXCEPTION_PATHS, "dfe-engine"]:
        docs = render_app(service, *APP_CELL, annotations=annotations)
        workload = next(
            d
            for d in docs
            if d.get("kind") in ("Deployment", "StatefulSet", "DaemonSet")
            and d["metadata"]["name"] == service
        )
        pod = workload["spec"]["template"]["spec"]
        volume = next(
            (v for v in pod.get("volumes", []) if v["name"] == "dfe-kafka-openssl"), {}
        )
        mounts = [
            m
            for c in pod["containers"]
            for m in c.get("volumeMounts", [])
            if m["name"] == "dfe-kafka-openssl"
        ]
        expect(
            f"{service} mounts the optional ConfigMap's openssl.cnf at {OPERATOR_OPENSSL_CONF}",
            volume.get("configMap")
            == {"name": "dfe-kafka-openssl-tls12", "optional": True}
            and len(mounts) == 1
            and mounts[0]["mountPath"] == OPERATOR_OPENSSL_CONF
            and mounts[0].get("subPath") == "openssl.cnf"
            and mounts[0].get("readOnly") is True,
            f"volume {volume!r}, mounts {mounts!r}",
        )
        ca = next((v for v in pod["volumes"] if v["name"] == "dfe-kafka-ca"), {})
        expect(
            f"{service} waits for no broker CA, which a managed deploy never creates",
            "emptyDir" in ca and "secret" not in ca,
            f"got {ca!r}",
        )
        env = effective_env(docs, object_id(workload))
        expect(
            f"{service} on msk tls12 sets OPENSSL_CONF to it",
            env.get("OPENSSL_CONF") == OPERATOR_OPENSSL_CONF,
            f"got {env.get('OPENSSL_CONF')!r}",
        )


def test_the_engine_env_carries_the_managed_kafka_exception() -> None:
    """The appset's entry reaches DFE_ENGINE_TLS_EXCEPTIONS through dfe-extras, and
    an in-cluster broker leaves the engine with none."""
    scenarios = [
        (
            "msk",
            "true",
            {"name": "msk", "signatures": "public_pki", "versions": "tls12"},
        ),
        (
            "confluent-cloud",
            "",
            {"name": "confluent-cloud", "signatures": "public_pki"},
        ),
        ("strimzi", "", None),
    ]
    for provider, flag, want in scenarios:
        docs = render_extras(
            "dfe-engine", *APP_CELL, annotations=_secret(provider, flag)
        )
        env = next(d for d in docs if object_id(d) == "ConfigMap/dfe-engine-env")
        raw = env["data"].get("DFE_ENGINE_TLS_EXCEPTIONS")
        kafka = (json.loads(raw) if raw else {}).get("kafka")
        got = (
            {k: v for k, v in kafka.items() if k != "reason"}
            if isinstance(kafka, dict)
            else kafka
        )
        expect(
            f"dfe-engine on {provider} tls12={flag!r} reads kafka {want}",
            got == want and (kafka is None or bool(kafka.get("reason"))),
            f"got DFE_ENGINE_TLS_EXCEPTIONS={raw!r}",
        )


def main() -> int:
    with standalone():
        for name, fn in sorted(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn()
        return summary()


if __name__ == "__main__":
    sys.exit(main())
