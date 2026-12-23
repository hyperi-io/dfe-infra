#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_kafka_credential_chain.py
#  Purpose:      The Kafka credential chain end to end in a render: the keys the
#                apps read, the provider table they are derived from, and the
#                external-mode contract.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Rendered assertions for dfe-infra #187, #191, #10 and the chart half of #9.

**#187 -- two keys nothing wrote.** The scale profile turns the cross-namespace
credential projection off, because the broker namespace IS the app namespace
there. That also switched off the only template writing `username` and
`sasl.mechanism` into `dfe-kafka-user`, which have nothing to do with
namespaces. Four charts name those keys in a non-optional secretKeyRef, so every
one of their pods sat in CreateContainerConfigError with no container started.

**#191 and #10 -- the provider table.** kafbat asked for SASL_SSL against a
broker the same render served on SASL_PLAINTEXT, because the table had no key
for a DFE-owned broker on its TLS-off listener. The table lives in dfe-common
with both `-no-tls` keys, and everything that needs a protocol or a mechanism
derives from it rather than carrying a literal.

**#9 -- external mode.** Naming the supplied broker's provider gets the same
credential shape the DFE-owned tiers produce, so a Confluent Cloud target is
expressible: SASL_SSL with PLAIN, the one sanctioned exception to SCRAM-SHA-512.

**#446 -- a managed broker's credential in the app namespace.** On MSK,
Confluent Cloud and Redpanda Cloud the credential reached no namespace an app
reads from: layer2-data never named the provider, so the chart rendered a
password-only secret in its own namespace, keyed on a store path nothing seeds.
These tests render the appset's own values block for each broker and carry it
through the kafka chart, the way Argo does, and hold every property it reads to
a field the deploy layer seeds -- Confluent's API key is the username, so its
seed carries both.

**In-cluster Redpanda.** The operator writes the User's Secret into the broker
namespace with a password alone, so no client on the scale tier could start. It
takes the Strimzi path: the User reads the store's password, and the same
three-key copy lands in the app namespaces.

**The mechanism each client dials with.** A client handed no mechanism falls
back to its own SCRAM-SHA-512 default, which Confluent Cloud refuses at the
handshake. Each client that accepts librdkafka's spelling reads `sasl.mechanism`
from the Secret beside its credential, checked here against each broker's
rendered Secret.

The broker side of each tier is the kafka and kafbat charts under layer2-data's
value files and parameters; the app side is every component's golden under
fixtures/thin-renders, which test_thin_renders.py holds equal to what Argo deploys.

    python3 scripts/tests/test_kafka_credential_chain.py

Needs `helm` on PATH. No test runner, matching the other checks here.
"""

import copy
import importlib.machinery
import importlib.util
import itertools
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from _expect import expect, standalone, summary
from _gate import CLOUDS, COMPONENTS, effective_env, golden
from _weave import render_data

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CHARTS = REPO_ROOT / "helm" / "charts"
KAFKA = CHARTS / "kafka"
KAFBAT = CHARTS / "kafbat"
KAFBAT_EXAMPLE = (
    REPO_ROOT / "argocd" / "values" / "staging" / "kafbat-oidc-rbac.example.yaml"
)
LIBRARY_HARNESS = REPO_ROOT / "helm" / "library" / "dfe-common" / "tests" / "lint-test"
LAYER2_DATA = REPO_ROOT / "argocd" / "appsets" / "layer2-data.yaml"
ARGO_VALUES = REPO_ROOT / "argocd" / "values"

_loader = importlib.machinery.SourceFileLoader(
    "deploy_matrix", str(REPO_ROOT / "scripts" / "deploy_matrix.py")
)
_spec = importlib.util.spec_from_loader("deploy_matrix", _loader)
deploy_matrix = importlib.util.module_from_spec(_spec)
sys.modules["deploy_matrix"] = deploy_matrix
_loader.exec_module(deploy_matrix)

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import render_dial  # noqa: E402

# The DFE Kafka credential contract (dfe-engine#98) as this file expects to find
# it rendered: provider identity -> (security.protocol, sasl.mechanism).
CONTRACT_TABLE = {
    "plaintext": ("PLAINTEXT", ""),
    "strimzi-no-tls": ("SASL_PLAINTEXT", "SCRAM-SHA-512"),
    "redpanda-no-tls": ("SASL_PLAINTEXT", "SCRAM-SHA-512"),
    "strimzi": ("SASL_SSL", "SCRAM-SHA-512"),
    "redpanda": ("SASL_SSL", "SCRAM-SHA-512"),
    "msk": ("SASL_SSL", "SCRAM-SHA-512"),
    "redpanda-cloud": ("SASL_SSL", "SCRAM-SHA-512"),
    "confluent-cloud": ("SASL_SSL", "PLAIN"),
    "msk_iam": ("SASL_SSL", "OAUTHBEARER"),
}

# Providers that ship a schema registry, so kafbat only wires the URL where one
# exists to answer it.
WITH_REGISTRY = {"confluent-cloud", "redpanda", "redpanda-no-tls", "redpanda-cloud"}

# The components naming dfe-kafka-user keys in a non-optional secretKeyRef, on the
# bus tiers, beside kafbat.
SECRET_CONSUMERS = (
    "dfe-archiver",
    "dfe-engine",
    "dfe-fetcher",
    "dfe-loader",
    "dfe-receiver",
    "dfe-transform-elastic",
    "dfe-transform-vector",
    "dfe-transform-vrl",
)

# What layer2-data hands every chart for an in-cluster broker on its own cluster.
IN_CLUSTER_FACTS = ("appNamespace=dfe", "env=dev")

# The brokers this chart deploys itself at kafka.mode=cluster.
IN_CLUSTER = ("strimzi", "redpanda")


def licence(provider: str) -> tuple[str, ...]:
    """Redpanda is BSL, so its deployer sets the opt-in and the appset never does."""
    return ("kafka.redpanda.acceptLicense=true",) if provider == "redpanda" else ()


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _helm(
    chart: Path,
    *sets: str,
    values: tuple[Path, ...],
    show: str = "",
    namespace: str = "",
) -> subprocess.CompletedProcess[str]:
    cmd = ["helm", "template", chart.name, str(chart)]
    if namespace:
        cmd += ["--namespace", namespace]
    for path in values:
        cmd += ["-f", str(path)]
    if show:
        cmd += ["--show-only", show]
    for s in sets:
        cmd += ["--set", s]
    return _run(cmd)


def render(
    chart: Path,
    *sets: str,
    values: tuple[Path, ...] = (),
    show: str = "",
    namespace: str = "",
) -> list[dict]:
    """Rendered docs. Raises with helm's own message when the chart refuses."""
    out = _helm(chart, *sets, values=values, show=show, namespace=namespace)
    if out.returncode != 0:
        raise SystemExit(f"helm template failed for {chart.name} {sets}:\n{out.stderr}")
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def render_error(chart: Path, *sets: str, values: tuple[Path, ...] = ()) -> str:
    """helm's stderr when the chart refuses to render, or "" when it rendered."""
    out = _helm(chart, *sets, values=values)
    return out.stderr if out.returncode != 0 else ""


def build_deps(chart: Path) -> None:
    """Vendor a chart's dependencies once, where they are not committed."""
    if (chart / "charts").is_dir():
        return
    out = _run(["helm", "dependency", "build", str(chart)])
    if out.returncode != 0:
        raise SystemExit(
            f"helm dependency build failed for {chart.name}:\n{out.stderr}"
        )


def build_harness_deps() -> None:
    build_deps(LIBRARY_HARNESS)


def layer2_data(
    chart: Path,
    profile: str,
    cloud: str,
    infra: dict | None = None,
    provider: str = "strimzi",
) -> list[dict]:
    """One layer2-data chart as its Application renders it for an in-cluster broker.

    valueFiles in order -- the deployer's infra/<chart>.yaml last when given --
    then the parameters, which is Argo's own precedence. The appset's values block
    adds nothing for a broker no managed annotation names.
    """
    cascade = [
        ARGO_VALUES / "common.yaml",
        ARGO_VALUES / f"{cloud}.yaml",
        ARGO_VALUES / f"profile-{profile}.yaml",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        if infra is not None:
            overlay = Path(tmp) / f"{chart.name}.yaml"
            overlay.write_text(yaml.safe_dump(infra), encoding="utf-8", newline="\n")
            cascade.append(overlay)
        return render(
            chart,
            *IN_CLUSTER_FACTS,
            f"cloud={cloud}",
            f"kafka.provider={provider}",
            *licence(provider),
            values=tuple(cascade),
        )


def kafbat_infra(profile: str, cloud: str) -> dict:
    """The deployer's infra/kafbat.yaml naming the tier's broker.

    kafbat's cluster list is per deployment; argocd/values/staging carries the
    shape, which is taken from there with the tier's own bootstrap address.
    """
    example = yaml.safe_load(KAFBAT_EXAMPLE.read_text(encoding="utf-8"))
    clusters = [dict(c) for c in example["kafka"]["clusters"]]
    bootstrap = bootstrap_servers(profile, cloud)
    for cluster in clusters:
        cluster["bootstrapServers"] = bootstrap
    return {"kafka": {"clusters": clusters}}


def bootstrap_servers(profile: str, cloud: str) -> str:
    """The broker address the tier hands its apps, read off the archiver's render."""
    env = effective_env(
        golden("dfe-archiver", profile, cloud), "Deployment/dfe-archiver"
    )
    return str(env.get("DFE_ARCHIVER_KAFKA_BROKERS"))


def app_side(profile: str, cloud: str) -> list[dict]:
    """Every component's render on one tier and cloud, plus kafbat's."""
    docs = [doc for service in COMPONENTS for doc in golden(service, profile, cloud)]
    return docs + layer2_data(KAFBAT, profile, cloud, kafbat_infra(profile, cloud))


def derived(provider: str) -> dict[str, str]:
    """What the library table derives for one provider key."""
    build_harness_deps()
    docs = render(
        LIBRARY_HARNESS,
        f"kafka.provider={provider}",
        show="templates/kafka-configmap.yaml",
    )
    return docs[0]["data"]


def secret_key_refs(docs: list[dict], secret: str) -> set[str]:
    """Every key named on `secret` by a container env in these docs."""
    keys: set[str] = set()
    for doc in docs:
        spec = doc.get("spec", {})
        pod = spec.get("template", {}).get("spec") or spec.get("jobTemplate", {})
        for container in (pod or {}).get("containers", []):
            for env in container.get("env", []):
                ref = (env.get("valueFrom") or {}).get("secretKeyRef") or {}
                if ref.get("name") == secret:
                    keys.add(ref["key"])
    return keys


def written_keys(docs: list[dict], secret: str) -> set[str]:
    """Every key an ExternalSecret in these docs puts INTO `secret`."""
    keys: set[str] = set()
    fakes = {
        d["metadata"]["name"]: set(d["spec"].get("data", {}))
        for d in docs
        if d.get("kind") == "Fake"
    }
    for doc in docs:
        if doc.get("kind") == "ExternalSecret":
            spec = doc["spec"]
        elif doc.get("kind") == "ClusterExternalSecret":
            spec = doc["spec"]["externalSecretSpec"]
        else:
            continue
        if spec.get("target", {}).get("name") != secret:
            continue
        keys |= set(spec.get("target", {}).get("template", {}).get("data", {}))
        keys |= {d["secretKey"] for d in spec.get("data", [])}
        for source in spec.get("dataFrom", []):
            ref = source.get("sourceRef", {}).get("generatorRef", {})
            if ref.get("kind") == "Fake":
                keys |= fakes.get(ref.get("name"), set())
    return keys


# --- #187: the keys the apps read ------------------------------------------


def test_the_scale_profile_writes_the_keys_its_apps_read() -> None:
    """The defect: turning the projection off dropped username and the mechanism."""
    for provider in IN_CLUSTER:
        for cloud in CLOUDS:
            at = f"{provider}/{cloud}"
            docs = layer2_data(KAFKA, "scale", cloud, provider=provider)
            written = written_keys(docs, "dfe-kafka-user")
            expect(
                f"the scale render writes username into dfe-kafka-user [{at}]",
                "username" in written,
                f"got {sorted(written)}",
            )
            expect(
                f"and sasl.mechanism [{at}]",
                "sasl.mechanism" in written,
                f"got {sorted(written)}",
            )


def test_every_consumer_key_is_one_the_scale_render_supplies() -> None:
    """A secretKeyRef on a missing KEY starts no container and writes no log."""
    for cloud in CLOUDS:
        apps = app_side("scale", cloud)
        read = secret_key_refs(apps, "dfe-kafka-user")
        expect(
            f"the consumers do read that secret [{cloud}]",
            read,
            "nothing referenced dfe-kafka-user",
        )
        for service in SECRET_CONSUMERS:
            own = secret_key_refs(golden(service, "scale", cloud), "dfe-kafka-user")
            expect(
                f"{service} reads it on the scale tier [{cloud}]", own, "no reference"
            )
        for provider in IN_CLUSTER:
            docs = layer2_data(KAFKA, "scale", cloud, provider=provider)
            written = written_keys(docs, "dfe-kafka-user")
            expect(
                f"every key the apps read is written by the scale tier's {provider} broker [{cloud}]",
                read <= written,
                f"unwritten: {sorted(read - written)}",
            )


def test_the_keys_do_not_depend_on_the_projection_flag() -> None:
    """username and a mechanism have nothing to do with a cross-namespace copy."""
    for provider in IN_CLUSTER:
        for from_store in ("true", "false"):
            docs = render(
                KAFKA,
                "kafka.mode=cluster",
                f"kafka.provider={provider}",
                "appNamespace=dfe-local",
                f"user.password.fromSecretsStore={from_store}",
                *licence(provider),
            )
            written = written_keys(docs, "dfe-kafka-user")
            expect(
                f"{provider}: fromSecretsStore={from_store} still writes username",
                "username" in written,
                f"got {sorted(written)}",
            )
            expect(
                f"{provider}: fromSecretsStore={from_store} still writes sasl.mechanism",
                "sasl.mechanism" in written,
                f"got {sorted(written)}",
            )


def test_the_app_keys_merge_rather_than_claim_the_name() -> None:
    """The broker's operator owns dfe-kafka-user here, and a second owner would fight it."""
    for provider in IN_CLUSTER:
        docs = render(
            KAFKA,
            "kafka.mode=cluster",
            f"kafka.provider={provider}",
            "appNamespace=dfe-local",
            "user.password.fromSecretsStore=false",
            *licence(provider),
        )
        appkeys = [
            d
            for d in docs
            if d.get("kind") == "ExternalSecret"
            and d["metadata"]["name"].endswith("-appkeys")
        ]
        expect(
            f"{provider}: the app-keys ExternalSecret renders",
            len(appkeys) == 1,
            f"got {len(appkeys)}",
        )
        spec = appkeys[0]["spec"] if appkeys else {}
        policy = spec.get("target", {}).get("creationPolicy")
        expect(
            f"{provider}: it merges into the operator's Secret",
            policy == "Merge",
            f"got {policy}",
        )
        # The ESO admission webhook refuses an ExternalSecret with neither.
        expect(
            f"{provider}: it has data or dataFrom",
            bool(spec.get("data") or spec.get("dataFrom")),
            f"got keys {sorted(spec)}",
        )


def test_the_single_tier_still_carries_the_same_shape() -> None:
    """Both tiers present one credential shape, so clients are identical."""
    for cloud in CLOUDS:
        written = written_keys(layer2_data(KAFKA, "single", cloud), "dfe-kafka-user")
        expect(
            f"the single render writes all three keys [{cloud}]",
            {"username", "password", "sasl.mechanism"} <= written,
            f"got {sorted(written)}",
        )
        read = secret_key_refs(app_side("single", cloud), "dfe-kafka-user")
        expect(
            f"and every key the single tier's apps read [{cloud}]",
            bool(read) and read <= written,
            f"read {sorted(read)}",
        )


def test_the_single_credential_is_never_copied_into_the_brokers_namespace() -> None:
    """The chart's own ExternalSecret has that name there, so the copy never turns Ready."""
    cases: tuple[tuple[str, tuple[str, ...], set[str]], ...] = (
        ("apps", (), {"apps"}),
        ("broker", (), set()),
        ("broker", ("otel",), {"otel"}),
        ("apps", ("broker", "otel"), {"apps", "otel"}),
    )
    for app_namespace, extra, copied_to in cases:
        docs = render(
            KAFKA,
            "kafka.mode=single",
            f"appNamespace={app_namespace}",
            *(
                f"user.password.extraAppNamespaces[{i}]={n}"
                for i, n in enumerate(extra)
            ),
            namespace="broker",
        )
        case = f"broker in 'broker', apps in {app_namespace!r}, extra {extra}"
        copies = [namespaces(d) for d in docs if d["kind"] == "ClusterExternalSecret"]
        stores = [
            set(d["spec"]["conditions"][0]["namespaces"])
            for d in docs
            if d["kind"] == "ClusterSecretStore"
        ]
        want = [copied_to] if copied_to else []
        expect(f"{case}: the copy lands", copies == want, f"got {copies}")
        expect(f"{case}: the store serves", stores == want, f"got {stores}")
        own = {d["metadata"]["name"] for d in docs if d["kind"] == "ExternalSecret"}
        expect(
            f"{case}: the broker keeps its own", "dfe-kafka-user" in own, f"got {own}"
        )


# --- #191 and #10: the provider table ---------------------------------------


def test_the_table_derives_the_contract_pair_for_every_provider() -> None:
    for provider, (protocol, mechanism) in CONTRACT_TABLE.items():
        got = derived(provider)
        expect(
            f"{provider} derives {protocol}",
            got["securityProtocol"] == protocol,
            f"got {got['securityProtocol']}",
        )
        expect(
            f"{provider} derives {mechanism or 'no mechanism'}",
            got["saslMechanism"] == mechanism,
            f"got {got['saslMechanism']}",
        )


def test_plain_never_crosses_a_cleartext_transport() -> None:
    """The one hard floor: a PLAIN password rides SASL_SSL or it does not ride."""
    plain = [k for k, (_, mech) in CONTRACT_TABLE.items() if mech == "PLAIN"]
    expect(
        "confluent-cloud is the only PLAIN target",
        plain == ["confluent-cloud"],
        f"got {plain}",
    )
    for provider in plain:
        got = derived(provider)
        expect(
            f"{provider} carries PLAIN over SASL_SSL",
            got["securityProtocol"] == "SASL_SSL",
            f"got {got['securityProtocol']}",
        )


def test_the_registry_flag_follows_the_provider() -> None:
    for provider in CONTRACT_TABLE:
        got = derived(provider)["hasSchemaRegistry"]
        expect(
            f"{provider} schema registry is {provider in WITH_REGISTRY}",
            bool(got) is (provider in WITH_REGISTRY),
            f"got {got!r}",
        )


def test_an_unknown_provider_refuses_to_render() -> None:
    """Guessing a default here is how a deployment ends up in the clear."""
    build_harness_deps()
    err = render_error(LIBRARY_HARNESS, "kafka.provider=kinesis")
    expect("an unknown provider fails the render", "kinesis" in err, f"got {err!r}")
    expect(
        "and the message names the accepted keys",
        "strimzi-no-tls" in err and "confluent-cloud" in err,
        f"got {err!r}",
    )


def kafbat_clusters(docs: list[dict]) -> list[dict]:
    """The cluster list in kafbat's rendered application config."""
    config = next(
        d
        for d in docs
        if d.get("kind") == "ConfigMap"
        and d["metadata"]["name"].endswith("kafbat-config")
    )
    app = yaml.safe_load(config["data"]["application-local.yml"])
    return app["kafka"]["clusters"] or []


def test_kafbat_dials_the_tiers_broker_with_no_deployer_overlay() -> None:
    """kafbat shipped on single and scale with an empty cluster list, so it showed no broker."""
    for profile in ("single", "scale"):
        for cloud in CLOUDS:
            at = f"{profile}/{cloud}"
            docs = layer2_data(KAFBAT, profile, cloud)
            clusters = kafbat_clusters(docs)
            want = bootstrap_servers(profile, cloud)
            expect(
                f"{at}: one cluster, on the broker the tier's apps dial",
                [c["bootstrapServers"] for c in clusters] == [want],
                f"got {clusters}, apps dial {want}",
            )
            expect(
                f"{at}: signed in with the projected credential",
                secret_key_refs(docs, "dfe-kafka-user") == {"username", "password"},
                f"got {secret_key_refs(docs, 'dfe-kafka-user')}",
            )
    infra = kafbat_infra("scale", "local")
    infra["kafka"]["clusters"][0]["name"] = "deployer"
    named = [
        c["name"] for c in kafbat_clusters(layer2_data(KAFBAT, "scale", "local", infra))
    ]
    expect("a deployer's own list replaces it", named == ["deployer"], f"got {named}")
    with tempfile.TemporaryDirectory() as deploy:
        edge_off = render_data(
            "kafbat",
            "single",
            "local",
            Path(deploy),
            labels={"dfe.hyperi.io/edge": "false"},
        )
    clusters = kafbat_clusters(edge_off)
    expect(
        "with the edge module off it still takes the TLS listener, because the internal CA deploys anyway",
        [c["bootstrapServers"] for c in clusters]
        == [bootstrap_servers("single", "local")]
        and [c["bootstrapServers"].rsplit(":", 1)[-1] for c in clusters] == ["9093"],
        f"got {clusters}",
    )
    for profile, cloud in (("scale", "local"), ("single", "local")):
        reached = {
            frozenset(namespaces(d))
            for d in layer2_data(KAFKA, profile, cloud)
            if d.get("kind") == "ClusterExternalSecret"
        }
        expect(
            f"{profile}: the credential and the CA both reach kafbat's namespace",
            bool(reached) and all("kafka" in ns for ns in reached),
            f"got {reached}",
        )


def test_kafbat_matches_the_broker_in_its_own_render() -> None:
    """The defect: one tier carried both the wrong protocol and the right one."""
    for profile in ("single", "scale"):
        for cloud in CLOUDS:
            at = f"{profile}/{cloud}"
            docs = layer2_data(KAFBAT, profile, cloud)
            config = [
                d
                for d in docs
                if d.get("kind") == "ConfigMap"
                and d["metadata"]["name"].endswith("kafbat-config")
            ]
            mounted = set()
            for deployment in (d for d in docs if d.get("kind") == "Deployment"):
                volumes = deployment["spec"]["template"]["spec"]["volumes"]
                mounted |= {
                    v["secret"]["secretName"]
                    for v in volumes
                    if v["name"] == "kafka-ca-0"
                }
            expect(
                f"{at}: kafbat mounts the CA its cluster names",
                mounted == {"dfe-kafka-ca"},
                f"got {mounted}",
            )
            expect(
                f"{at}: kafbat renders a config", len(config) == 1, f"got {len(config)}"
            )
            if not config:
                continue
            clusters = yaml.safe_load(config[0]["data"]["application-local.yml"])[
                "kafka"
            ]
            cluster = clusters["clusters"][0]
            properties = cluster["properties"]
            expect(
                f"{at}: kafbat speaks SASL_SSL to the DFE-owned broker's 9093",
                properties["security.protocol"] == "SASL_SSL",
                f"got {properties['security.protocol']}",
            )
            expect(
                f"{at}: on the mechanism the broker serves",
                properties["sasl.mechanism"] == "SCRAM-SHA-512",
                f"got {properties['sasl.mechanism']}",
            )
            expect(
                f"{at}: and verifies it against the mounted CA as a PEM truststore",
                properties.get("ssl.truststore.type") == "PEM"
                and properties.get("ssl.truststore.location")
                == "/etc/kafbat-kafka-ca/0/ca.crt",
                f"got {properties!r}",
            )
            env = effective_env(
                golden("dfe-transform-vector", profile, cloud),
                "Deployment/dfe-transform-vector",
            )
            protocol = env.get("DFE_TRANSFORM_VECTOR_KAFKA_SECURITY_PROTOCOL")
            expect(
                f"{at}: the same protocol the tier's apps dial",
                properties["security.protocol"] == protocol,
                f"apps dial {protocol!r}",
            )


def test_the_broker_ca_is_copied_where_the_tls_listener_apps_mount_it() -> None:
    """The apps on kafka.tls trust the CA that signs 9093, never a Secret holding a key."""
    tls = yaml.safe_load(
        (ARGO_VALUES / "profile-scale.yaml").read_text(encoding="utf-8")
    )["kafka"]["tls"]
    for cloud in CLOUDS:
        docs = layer2_data(KAFKA, "scale", cloud)
        copy_ = next(
            (
                d
                for d in docs
                if d.get("kind") == "ClusterExternalSecret"
                and d["spec"]["externalSecretName"] == tls["caSecretName"]
            ),
            None,
        )
        expect(
            f"scale/{cloud}: the CA is copied as {tls['caSecretName']}",
            copy_ is not None,
        )
        if copy_ is None:
            continue
        spec = copy_["spec"]["externalSecretSpec"]
        expect(
            f"scale/{cloud}: from the CA-only Secret, key ca.crt",
            spec["data"]
            == [
                {
                    "secretKey": "ca.crt",
                    "remoteRef": {"key": "dfe-kafka-tls-ca", "property": "ca.crt"},
                }
            ],
            f"got {spec['data']}",
        )
        credential = next(
            d
            for d in docs
            if d.get("kind") == "ClusterExternalSecret"
            and d["spec"]["externalSecretName"] == "dfe-kafka-user"
        )
        expect(
            f"scale/{cloud}: into the namespaces the credential reaches, otel's collector included",
            namespaces(copy_) == namespaces(credential) and "otel" in namespaces(copy_),
            f"got {namespaces(copy_)}, credential {namespaces(credential)}",
        )
        readable = {
            name
            for d in docs
            if d.get("kind") == "Role"
            for rule in d["rules"]
            for name in rule.get("resourceNames", [])
            if "-ca" in name
        }
        expect(
            f"scale/{cloud}: no Role names a CA key's Secret",
            readable == {"dfe-kafka-tls-ca"},
            f"got {readable}",
        )
    for profile, cloud in itertools.product(("scale", "single"), CLOUDS):
        certificate = next(
            (
                d
                for d in layer2_data(KAFKA, profile, cloud)
                if d.get("kind") == "Certificate"
            ),
            {},
        ).get("spec", {})
        expect(
            f"{profile}/{cloud}: the broker's keypair is P-384 in PKCS8 from the internal CA",
            (certificate.get("privateKey") or {}).get("size") == 384
            and (certificate.get("privateKey") or {}).get("encoding") == "PKCS8"
            and (certificate.get("issuerRef") or {}).get("name") == "dfe-internal-ca",
            f"got {certificate}",
        )


def test_the_single_tier_opens_its_tls_listener_whatever_the_edge_label() -> None:
    """The internal CA runs on every cluster, so 9093 and its certificate render with the edge module off."""
    with tempfile.TemporaryDirectory() as deploy:
        for labels, want in (({}, True), ({"dfe.hyperi.io/edge": "false"}, True)):
            docs = render_data(
                "kafka", "single", "local", Path(deploy), labels=labels or None
            )
            ports = {
                p["port"]
                for d in docs
                if d.get("kind") == "Service" and d["metadata"]["name"] == "dfe-kafka"
                for p in d["spec"]["ports"]
            }
            certificates = [d for d in docs if d.get("kind") == "Certificate"]
            expect(
                f"edge {labels or 'default'}: 9093 and its certificate {'render' if want else 'stay off'}",
                (9093 in ports) is want and bool(certificates) is want,
                f"got ports {sorted(ports)}, {len(certificates)} certificate(s)",
            )


def test_the_matrix_expects_what_the_chart_derives() -> None:
    """deploy_matrix asserts the derivation, so its table must be the contract."""
    expect(
        "the matrix table is the contract table",
        deploy_matrix.PROVIDER_AUTH == CONTRACT_TABLE,
        f"got {deploy_matrix.PROVIDER_AUTH}",
    )
    for provider, (protocol, mechanism) in CONTRACT_TABLE.items():
        got = derived(provider)
        expect(
            f"the chart agrees with the matrix on {provider}",
            (got["securityProtocol"], got["saslMechanism"]) == (protocol, mechanism),
            f"got {got}",
        )


def test_the_matrix_catches_a_hand_set_mechanism() -> None:
    """A check that passes on anything is what #10 asks this to stop being."""
    cell = deploy_matrix.Cell("kafka", "cluster", "scale", ("kafka.provider=strimzi",))
    clean = "  security.protocol: SASL_PLAINTEXT\n  sasl.mechanism: SCRAM-SHA-512\n"
    expect(
        "a derived render passes", not deploy_matrix.assert_derived_auth(cell, clean)
    )
    handset = "  sasl.mechanism: PLAIN\n"
    expect(
        "a hand-set mechanism fails",
        "PLAIN" in deploy_matrix.assert_derived_auth(cell, handset),
        deploy_matrix.assert_derived_auth(cell, handset),
    )
    broker_own = "    sasl.mechanism.inter.broker.protocol=SCRAM-SHA-512\n"
    expect(
        "the broker's own listener keys are not read as client config",
        not deploy_matrix.assert_derived_auth(cell, broker_own),
        deploy_matrix.assert_derived_auth(cell, broker_own),
    )


# --- #9: the external-mode contract -----------------------------------------


def test_naming_the_external_provider_gives_the_shared_secret_shape() -> None:
    """Confluent Cloud's API key IS the username, so a password alone cannot express it."""
    docs = render(
        KAFKA,
        "kafka.mode=external",
        "kafka.external.bootstrap=pkc-1.ap-southeast-2.aws.confluent.cloud:9092",
        "kafka.external.provider=confluent-cloud",
    )
    written = written_keys(docs, "dfe-kafka-external")
    expect(
        "the external credential carries all three keys",
        {"username", "password", "sasl.mechanism"} <= written,
        f"got {sorted(written)}",
    )
    secrets = [d for d in docs if d.get("kind") == "ExternalSecret"]
    mechanism = secrets[0]["spec"]["target"]["template"]["data"]["sasl.mechanism"]
    expect(
        "with PLAIN derived for Confluent Cloud",
        mechanism == "PLAIN",
        f"got {mechanism}",
    )


def test_an_unnamed_external_provider_renders_the_pre_contract_shape() -> None:
    """A deployment that seeded only a password keeps resolving."""
    docs = render(KAFKA, "kafka.mode=external", "kafka.external.bootstrap=broker:9092")
    written = written_keys(docs, "dfe-kafka-external")
    expect(
        "only the password is read", written == {"password"}, f"got {sorted(written)}"
    )


def test_iam_stays_confined_to_external_mode() -> None:
    """msk_iam mints no static credential, so half-naming it renders a broken deploy."""
    err = render_error(
        KAFKA,
        "kafka.mode=external",
        "kafka.external.provider=msk_iam",
        "kafka.external.auth.type=scram",
    )
    expect(
        "provider msk_iam with a static auth type refuses",
        "msk_iam" in err,
        f"got {err!r}",
    )
    err = render_error(
        KAFKA,
        "kafka.mode=external",
        "kafka.external.provider=confluent-cloud",
        "kafka.external.auth.type=msk_iam",
    )
    expect("and the reverse mismatch refuses too", "msk_iam" in err, f"got {err!r}")


# --- #446: a managed broker's credential in the app namespace ---------------

# What bootstrap.sh writes on the Argo cluster secret, per broker. The hosts are
# placeholders (RFC 2606): this repo ships publicly.
CLUSTER = {
    "dfe.hyperi.io/dfe_namespace": "dfe-aws",
    "dfe.hyperi.io/env": "test",
    "dfe.hyperi.io/cloud": "aws",
}
BROKERS = {
    "strimzi": {"dfe.hyperi.io/kafka_provider": "strimzi"},
    "redpanda": {"dfe.hyperi.io/kafka_provider": "redpanda"},
    "msk": {
        "dfe.hyperi.io/kafka_provider": "msk",
        "dfe.hyperi.io/kafka_mode": "external",
        "dfe.hyperi.io/kafka_bootstrap": "b-1.example.invalid:9096,b-2.example.invalid:9096",
        "dfe.hyperi.io/kafka_bootstrap_iam": "b-1.example.invalid:9098,b-2.example.invalid:9098",
        "dfe.hyperi.io/kafka_credential_ref": (
            "arn:aws:secretsmanager:us-west-2:000000000000:secret:AmazonMSK_dfe-example-AbCdEf"
        ),
    },
    "confluent-cloud": {
        "dfe.hyperi.io/kafka_provider": "confluent-cloud",
        "dfe.hyperi.io/kafka_mode": "external",
        "dfe.hyperi.io/kafka_bootstrap": "pkc-1.example.invalid:9092",
    },
    "redpanda-cloud": {
        "dfe.hyperi.io/kafka_provider": "redpanda-cloud",
        "dfe.hyperi.io/kafka_mode": "external",
        "dfe.hyperi.io/kafka_bootstrap": "seed-1.example.invalid:9092",
    },
}
MANAGED = ("msk", "confluent-cloud", "redpanda-cloud")
# Every managed broker the store holds a seed for. MSK holds none: its own
# AmazonMSK_ secret is the one copy (test_msk_reads_the_one_copy_msk_holds).
SEEDED = ("confluent-cloud", "redpanda-cloud")

# Where apps read dfe-kafka-user: the app namespace, plus common.yaml's extraAppNamespaces.
APP_NAMESPACES = {
    "dfe-aws",
    *yaml.safe_load((ARGO_VALUES / "common.yaml").read_text(encoding="utf-8"))["user"][
        "password"
    ]["extraAppNamespaces"],
}


def appset_values(broker: str) -> dict:
    """layer2-data's `values:` block, rendered against one broker's cluster secret.

    helm evaluates it with the text/template engine and sprig functions Argo's
    goTemplate uses, and the block reads nothing but `.metadata.annotations`.
    """
    doc = yaml.safe_load(LAYER2_DATA.read_text(encoding="utf-8"))
    block = doc["spec"]["template"]["spec"]["sources"][0]["helm"]["values"]
    cluster = {"cluster": {"metadata": {"annotations": {**CLUSTER, **BROKERS[broker]}}}}
    with tempfile.TemporaryDirectory() as tmp:
        chart = Path(tmp) / "appset-values"
        (chart / "templates").mkdir(parents=True)
        (chart / "Chart.yaml").write_text(
            "apiVersion: v2\nname: appset-values\nversion: 0.0.0\n",
            encoding="utf-8",
            newline="\n",
        )
        template = "{{- with .Values.cluster }}\n" + block + "\n{{- end }}\n"
        (chart / "templates" / "values.yaml").write_text(
            template, encoding="utf-8", newline="\n"
        )
        facts = Path(tmp) / "cluster.yaml"
        facts.write_text(yaml.safe_dump(cluster), encoding="utf-8", newline="\n")
        docs = render(chart, values=(facts,))
    return docs[0] if docs else {}


def layer2_kafka(broker: str, *sets: str) -> list[dict]:
    """The kafka chart as the layer2-data Application renders it for one broker.

    valueFiles, then the appset's values block, then its parameters: Argo's own
    precedence, which `-f` in order followed by `--set` reproduces.
    """
    facts = {**CLUSTER, **BROKERS[broker]}
    with tempfile.TemporaryDirectory() as tmp:
        overlay = Path(tmp) / "appset.yaml"
        overlay.write_text(
            yaml.safe_dump(appset_values(broker)), encoding="utf-8", newline="\n"
        )
        cascade = (
            ARGO_VALUES / "common.yaml",
            ARGO_VALUES / "aws.yaml",
            ARGO_VALUES / "profile-scale.yaml",
            overlay,
        )
        return render(
            KAFKA,
            f"appNamespace={facts['dfe.hyperi.io/dfe_namespace']}",
            f"env={facts['dfe.hyperi.io/env']}",
            f"cloud={facts['dfe.hyperi.io/cloud']}",
            # layer2-data's kafka.provider parameter: a managed vendor is not a
            # broker DFE deploys, so it reaches the chart as external.provider.
            f"kafka.provider={facts['dfe.hyperi.io/kafka_provider'] if broker not in MANAGED else 'strimzi'}",
            *licence(broker),
            *sets,
            values=cascade,
        )


def app_credential(docs: list[dict]) -> dict:
    """The one ClusterExternalSecret writing dfe-kafka-user, or {} if not exactly one."""
    found = [
        d
        for d in docs
        if d.get("kind") == "ClusterExternalSecret"
        and d["spec"]["externalSecretSpec"]["target"]["name"] == "dfe-kafka-user"
    ]
    return found[0] if len(found) == 1 else {}


def template_data(doc: dict) -> dict:
    """The keys a ClusterExternalSecret templates into its target Secret, {} for no doc."""
    if not doc:
        return {}
    return doc["spec"]["externalSecretSpec"]["target"]["template"]["data"]


def namespaces(doc: dict) -> set[str]:
    selectors = doc.get("spec", {}).get("namespaceSelectors", [])
    return {s["matchLabels"]["kubernetes.io/metadata.name"] for s in selectors}


def store_reads(docs: list[dict]) -> set[tuple[str, str]]:
    """Every (store key, property) an ExternalSecret or ClusterExternalSecret reads."""
    reads: set[tuple[str, str]] = set()
    for doc in docs:
        if doc.get("kind") == "ExternalSecret":
            spec = doc["spec"]
        elif doc.get("kind") == "ClusterExternalSecret":
            spec = doc["spec"]["externalSecretSpec"]
        else:
            continue
        reads |= {
            (d["remoteRef"]["key"], d["remoteRef"]["property"])
            for d in spec.get("data", [])
        }
    return reads


def backend_docs(docs: list[dict]) -> list[dict]:
    """The docs minus ExternalSecrets that copy an in-cluster Secret through the chart's own stores."""
    copies = {
        d["metadata"]["name"]
        for d in docs
        if d.get("kind") in ("ClusterSecretStore", "SecretStore")
        and "kubernetes" in (d["spec"].get("provider") or {})
    }
    kept = []
    for doc in docs:
        spec = doc.get("spec") or {}
        if doc.get("kind") == "ClusterExternalSecret":
            spec = spec.get("externalSecretSpec") or {}
        if (spec.get("secretStoreRef") or {}).get("name") not in copies:
            kept.append(doc)
    return kept


def test_the_appset_names_a_managed_provider_to_the_chart() -> None:
    """The fact was on the cluster secret; nothing handed it to kafka.external."""
    for broker in MANAGED:
        got = appset_values(broker).get("kafka", {}).get("external", {}).get("provider")
        expect(
            f"{broker}: the appset sets kafka.external.provider",
            got == broker,
            f"got {got!r}",
        )
    got = appset_values("strimzi")
    expect(
        "an in-cluster broker gets no kafka block from the appset",
        "kafka" not in got,
        f"got {got}",
    )


def test_a_managed_broker_projects_its_credential_into_the_app_namespaces() -> None:
    """Every app chart and the otel gateway name dfe-kafka-user in a non-optional secretKeyRef."""
    for broker in MANAGED:
        docs = layer2_kafka(broker)
        doc = app_credential(docs)
        expect(
            f"{broker}: one ClusterExternalSecret writes dfe-kafka-user",
            bool(doc),
            "none rendered",
        )
        expect(
            f"{broker}: into the app namespace, otel and kafka",
            namespaces(doc) == APP_NAMESPACES,
            f"got {sorted(namespaces(doc))}",
        )
        written = written_keys(docs, "dfe-kafka-user")
        expect(
            f"{broker}: with every key the apps read",
            written == {"username", "password", "sasl.mechanism"},
            f"got {sorted(written)}",
        )
        # The detail names the expectation, never a value read out of an ExternalSecret spec.
        want = CONTRACT_TABLE[broker][1]
        expect(
            f"{broker}: on the mechanism the provider table derives",
            template_data(doc).get("sasl.mechanism") == want,
            f"want {want!r}",
        )


def test_a_managed_broker_reads_only_the_path_the_deploy_layer_seeds() -> None:
    """ESO reads <store prefix> + key, and tofu writes <ref>/<project>/<env>/<seed>.

    The store prefix is the ref alone (secrets/aws-sm store_config, asserted in
    that module's tftest), so every key read here must be <project>/<env>/<seed>:
    anything else is an ExternalSecret that never syncs.
    """
    for broker in SEEDED:
        seed = next(
            name for name in render_dial._seeds(broker) if name.startswith("kafka/")
        )
        keys = {key for key, _ in store_reads(layer2_kafka(broker))}
        expect(
            f"{broker}: the chart reads dfe/test/{seed} and nothing else",
            keys == {f"dfe/test/{seed}"},
            f"got {sorted(keys)}",
        )


def test_msk_reads_the_one_copy_msk_holds() -> None:
    """No kafka/msk seed exists, so the apps' copy reads MSK's own secret by ARN, through the
    store with no path prefix, for the password field scram.tf writes into it."""
    expect(
        "render_dial seeds no kafka entry for msk",
        not any(name.startswith("kafka/") for name in render_dial._seeds("msk")),
        f"got {sorted(render_dial._seeds('msk'))}",
    )
    doc = app_credential(layer2_kafka("msk"))
    arn = BROKERS["msk"]["dfe.hyperi.io/kafka_credential_ref"]
    expect(
        "the copy reads the AmazonMSK_ secret's password alone",
        store_reads([doc]) == {(arn, "password")},
        f"got {sorted(store_reads([doc]))}",
    )
    store = doc["spec"]["externalSecretSpec"]["secretStoreRef"]["name"] if doc else ""
    expect(
        "through the unprefixed store",
        store == "dfe-secret-store-unprefixed",
        f"got {store!r}",
    )
    scram = (
        REPO_ROOT / "terraform" / "modules" / "managed-kafka" / "msk" / "scram.tf"
    ).read_text(encoding="utf-8")
    expect(
        "and scram.tf writes a password field into that secret",
        re.search(r"^\s*password\s*=\s*var\.scram_password\s*$", scram, re.M)
        is not None,
        "no password field in the AmazonMSK_ secret_string",
    )


def test_bootstrap_creates_the_unprefixed_store_the_msk_copy_names() -> None:
    """The store prefix would turn an AmazonMSK_ ARN into a key that does not exist, so the
    copy reads through a second store with none, fenced to the namespaces the copy lands in."""
    template = (
        REPO_ROOT / "bootstrap" / "templates" / "eso-cluster-secret-store-aws.yaml.tpl"
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "DFE_NAMESPACE": "dfe-aws",
        "DFE_SECRETS_REGION": "us-west-2",
        "DFE_SECRETS_PREFIX_PATH": "org-secrets/",
    }
    out = subprocess.run(
        [sys.executable, str(REPO_ROOT / "bootstrap" / "render_env.py")],
        input=template.read_text(encoding="utf-8"),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout
    stores = {d["metadata"]["name"]: d for d in yaml.safe_load_all(out) if d}
    chart = yaml.safe_load((KAFKA / "values.yaml").read_text(encoding="utf-8"))
    name = chart["user"]["password"]["unprefixedStoreName"]
    expect(
        "bootstrap creates the store the chart names",
        name in stores,
        f"got {sorted(stores)}",
    )
    aws = stores.get(name, {}).get("spec", {}).get("provider", {}).get("aws", {})
    expect("with no prefix", "prefix" not in aws, f"got {aws}")
    allowed = {
        n
        for c in stores.get(name, {}).get("spec", {}).get("conditions", [])
        for n in c["namespaces"]
    }
    expect(
        "fenced to the namespaces the copy lands in",
        allowed == APP_NAMESPACES,
        f"got {sorted(allowed)}",
    )
    expect(
        "and the prefixed store keeps its prefix",
        stores["dfe-secret-store"]["spec"]["provider"]["aws"]["prefix"]
        == "org-secrets/",
        "",
    )


def test_a_managed_broker_seeds_every_property_its_chart_reads() -> None:
    """A property the store does not hold leaves the ExternalSecret unsynced and dfe-kafka-user absent."""
    for broker in SEEDED:
        seeds = render_dial._seeds(broker)
        seed = next(name for name in seeds if name.startswith("kafka/"))
        reads = {prop for _, prop in store_reads(layer2_kafka(broker))}
        expect(
            f"{broker}: {seed} holds every property the chart reads",
            bool(reads) and reads <= set(seeds[seed]),
            f"unseeded: {sorted(reads - set(seeds[seed]))}",
        )


def test_only_confluent_cloud_reads_its_username_from_the_store() -> None:
    """Confluent's API key IS the username; a SCRAM principal is a fixed name."""
    reads = {
        prop
        for _, prop in store_reads([app_credential(layer2_kafka("confluent-cloud"))])
    }
    expect(
        "confluent-cloud reads username and password",
        reads == {"username", "password"},
        f"got {sorted(reads)}",
    )
    for broker in ("msk", "redpanda-cloud"):
        doc = app_credential(layer2_kafka(broker))
        reads = {prop for _, prop in store_reads([doc])}
        expect(
            f"{broker} reads only the password",
            reads == {"password"},
            f"got {sorted(reads)}",
        )
        expect(
            f"{broker} authenticates as dfe-kafka-user",
            template_data(doc).get("username") == "dfe-kafka-user",
            "the templated username differs",
        )


def test_msk_authenticates_as_the_principal_its_acls_name() -> None:
    """The bootstrap Job writes ACLs for msk.scramUsername; the apps must log in as it."""
    doc = app_credential(
        layer2_kafka("msk", "kafka.external.msk.scramUsername=dfe-cloud")
    )
    expect(
        "the projected username follows kafka.external.msk.scramUsername",
        template_data(doc).get("username") == "dfe-cloud",
        "the templated username is not dfe-cloud",
    )


def test_the_in_cluster_credential_is_unchanged() -> None:
    """The Strimzi path already worked; this pins it exactly."""
    doc = app_credential(layer2_kafka("strimzi"))
    expected = {
        "externalSecretName": "dfe-kafka-user",
        "refreshTime": "1h",
        "namespaceSelectors": [
            {"matchLabels": {"kubernetes.io/metadata.name": "dfe-aws"}},
            {"matchLabels": {"kubernetes.io/metadata.name": "otel"}},
            {"matchLabels": {"kubernetes.io/metadata.name": "kafka"}},
        ],
        "externalSecretSpec": {
            "refreshInterval": "1h",
            "secretStoreRef": {
                "name": "dfe-secret-store",
                "kind": "ClusterSecretStore",
            },
            "target": {
                "name": "dfe-kafka-user",
                "creationPolicy": "Owner",
                "template": {
                    "engineVersion": "v2",
                    "data": {
                        "username": "dfe-kafka-user",
                        "password": "{{ .password }}",
                        "sasl.mechanism": "SCRAM-SHA-512",
                    },
                },
            },
            "data": [
                {
                    "secretKey": "password",
                    "remoteRef": {
                        "key": "dfe/test/kafka/strimzi",
                        "property": "password",
                    },
                },
            ],
        },
    }
    expect(
        "the Strimzi credential renders exactly as it did",
        doc.get("spec") == expected,
        f"got {doc.get('spec')}",
    )


def password_ref(docs: list[dict], kind: str) -> dict:
    """The Secret key the one broker user of `kind` takes its password from, {} if not one."""
    found = [d for d in docs if d.get("kind") == kind]
    if len(found) != 1:
        return {}
    return (
        found[0]["spec"]["authentication"]
        .get("password", {})
        .get("valueFrom", {})
        .get("secretKeyRef", {})
    )


def test_in_cluster_redpanda_projects_the_strimzi_credential() -> None:
    """The Redpanda operator's own Secret carries a password alone, so the apps read this copy."""
    seed = next(
        name for name in render_dial._seeds("redpanda") if name.startswith("kafka/")
    )
    want = copy.deepcopy(app_credential(layer2_kafka("strimzi")).get("spec", {}))
    if want:
        want["externalSecretSpec"]["data"][0]["remoteRef"]["key"] = f"dfe/test/{seed}"
    docs = layer2_kafka("redpanda")
    expect(
        "redpanda: dfe-kafka-user is the Strimzi credential, read from its own seed",
        bool(want) and app_credential(docs).get("spec") == want,
        f"want the Strimzi spec reading dfe/test/{seed}",
    )
    keys = {key for key, _ in store_reads(backend_docs(docs))}
    expect(
        f"redpanda: the chart reads dfe/test/{seed} and nothing else",
        keys == {f"dfe/test/{seed}"},
        f"got {sorted(keys)}",
    )
    reads = {prop for _, prop in store_reads(backend_docs(docs))}
    expect(
        f"redpanda: {seed} holds every property the chart reads",
        bool(reads) and reads <= set(render_dial._seeds("redpanda")[seed]),
        f"got {sorted(reads)}",
    )


def test_the_redpanda_user_takes_the_password_its_clients_are_given() -> None:
    """A User minting its own password would refuse the one the store hands every client."""
    docs = layer2_kafka("redpanda")
    ref = password_ref(docs, "User")
    strimzi = password_ref(layer2_kafka("strimzi"), "KafkaUser")
    expect(
        "the Redpanda User reads the Secret the Strimzi KafkaUser reads",
        bool(ref) and ref == strimzi,
        f"got {ref}, KafkaUser reads {strimzi}",
    )
    store = [
        d
        for d in docs
        if d.get("kind") == "ExternalSecret"
        and d["spec"].get("target", {}).get("name") == ref.get("name")
    ]
    expect(
        "an ExternalSecret in the broker namespace writes it",
        len(store) == 1,
        f"got {len(store)}",
    )
    expect(
        "with the key the User names",
        ref.get("key") in written_keys(store, ref.get("name", "")),
        f"got {sorted(written_keys(store, ref.get('name', '')))}",
    )
    expect(
        "from the store path and property the apps' copy reads",
        bool(store) and store_reads(store) == store_reads([app_credential(docs)]),
        f"got {sorted(store_reads(store))}",
    )


# --- the mechanism each client dials with -----------------------------------

# The env name each client reads its mechanism from, in librdkafka's spelling.
MECHANISM_ENV = {
    "dfe-archiver": "DFE_ARCHIVER_KAFKA_SASL_MECHANISM",
    "dfe-engine": "DFE_ENGINE_KAFKA_SASL_MECHANISM",
    "dfe-fetcher": "DFE_FETCHER_KAFKA_SASL_MECHANISM",
    "dfe-loader": "DFE_LOADER_KAFKA_SASL_MECHANISM",
    "dfe-receiver": "DFE_RECEIVER_KAFKA_SASL_MECHANISM",
    "dfe-transform-elastic": "KAFKA_SASL_MECHANISM",
    "dfe-transform-vector": "DFE_TRANSFORM_VECTOR_KAFKA_SASL_MECHANISM",
    "dfe-transform-vrl": "DFE_TRANSFORM_VRL_KAFKA_SASL_MECHANISM",
}

BUS_CELLS = [(profile, cloud) for profile in ("single", "scale") for cloud in CLOUDS]


def mechanism_read(env_value: object, secret: dict) -> object:
    """The mechanism an env entry resolves to against dfe-kafka-user's templated keys."""
    if isinstance(env_value, dict):
        ref = (env_value.get("valueFrom") or {}).get("secretKeyRef") or {}
        return (
            secret.get(ref.get("key")) if ref.get("name") == "dfe-kafka-user" else None
        )
    return env_value


def test_every_client_reads_the_mechanism_its_broker_serves() -> None:
    """A client left on its default speaks SCRAM-SHA-512 to a broker that serves PLAIN."""
    for broker in BROKERS:
        secret = template_data(app_credential(layer2_kafka(broker)))
        want = CONTRACT_TABLE[broker][1]
        for service, name in sorted(MECHANISM_ENV.items()):
            for profile, cloud in BUS_CELLS:
                env = effective_env(
                    golden(service, profile, cloud), f"Deployment/{service}"
                )
                got = mechanism_read(env.get(name), secret)
                expect(
                    f"{broker}: {service} reads {want} from {name} [{profile}/{cloud}]",
                    got == want,
                    f"got {got!r}",
                )


def test_every_credential_reader_is_handed_a_mechanism() -> None:
    """A new client would otherwise pass by being absent from the table."""
    expect(
        "every component reading dfe-kafka-user is handed a mechanism",
        set(MECHANISM_ENV) == set(SECRET_CONSUMERS),
        f"unaccounted {sorted(set(SECRET_CONSUMERS) - set(MECHANISM_ENV))}",
    )


def main() -> int:
    with standalone():
        for name, fn in sorted(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn()
        return summary()


if __name__ == "__main__":
    raise SystemExit(main())
