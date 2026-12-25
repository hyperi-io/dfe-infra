#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         check_versions_drift.py
#  Purpose:      Fail CI if any appset / chart / manifest version pin drifts
#                from versions.yaml (the single source of truth).
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Drift-check: every real version pin must match versions.yaml.

versions.yaml is the SSoT, but ApplicationSets / chart values / plain manifests
cannot read it at runtime -- they hardcode their pins. This script enforces that
those hardcoded pins equal versions.yaml, so the two never silently diverge.

Run from the repo root (or anywhere -- paths resolve relative to this file's
parent's parent). Exits non-zero on any mismatch, listing each one.

    python3 scripts/check_versions_drift.py
    python3 scripts/check_versions_drift.py --stack 2.2.0-rc.12

`--stack` picks which `stacks.<version>` block the appset pins, Chart.yaml
appVersions and every other mirror are checked against; it defaults to the
`current` pointer, so an existing caller with no flag sees no change. Some
CHECKS entries watch a key that is pinned starting the 2.2.0-rc.14 block (cut
on a separate branch, not merged here): a stack older than rc.14 carries no
value for that key at all, so auditing it there is NOTED rather than failed --
see PENDING_MIRRORS. A stack that does carry the key is compared strictly,
like any other pin.

CI installs Helm only through .github/actions/helm, which reads toolbox.helm at
run time, so the check fails a literal Helm version there and a workflow that
installs Helm any other way.

No third-party deps required: versions.yaml and the structured files are parsed
with a tiny purpose-built reader (the values we check are all simple
`key: "value"` lines), so this runs on a bare CI image without PyYAML.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from fnmatch import fnmatch
from functools import cache
from itertools import pairwise
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VERSIONS_FILE = REPO_ROOT / "versions.yaml"

# Imported by path so `python3 scripts/check_versions_drift.py` works from any cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import version_range  # noqa: E402


def _parse_nested(text: str) -> dict:
    """Indent-aware parse of the versions.yaml subset (nested maps of scalars).

    Same reader as scripts/dfe-stack -- handles the nested `stacks:` shape to
    arbitrary depth. No PyYAML (runs on a bare CI image).
    """
    root: dict = {}
    stack: list[tuple[int, dict]] = [(-1, root)]
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        m = re.match(
            r'^([A-Za-z0-9_.-]+):\s*(?:"([^"]*)"|([^#]*?))?\s*(?:#.*)?$', raw.strip()
        )
        if not m:
            continue
        key, quoted = m.group(1), m.group(2)
        value = quoted if quoted is not None else (m.group(3) or "").strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if value == "" and quoted is None:
            child: dict = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = value
    return root


def load_versions(stack: str | None = None) -> dict[str, str]:
    """Flatten the SELECTED stack's sections into dotted keys -> value.

    versions.yaml is NESTED (stacks: -> <version> -> <section> -> key). Read
    the `current` pointer, resolve the selected stack (the `stack` argument if
    given, else `current`), descend into stacks[selected], and flatten THAT
    stack's sections (e.g. operators.keda, services.clickhouse-version). The
    default keeps every existing caller checking the stack under development;
    `--stack` lets a caller audit a different block (e.g. an in-flight cut)
    without moving `current`.

    The selected stack id is also returned, as `pointers.current` -- the name
    is kept rather than renamed to `pointers.selected` because the Check against
    deployment.example.yaml already reads that key, and what that file SHOULD
    say is exactly "the stack being audited", default or overridden.
    """
    root = _parse_nested(VERSIONS_FILE.read_text())
    current = root.get("current")
    stacks = root.get("stacks", {})
    selected = stack or current
    if not selected or selected not in stacks:
        raise SystemExit(
            f"versions.yaml: stack {selected!r} not found in stacks: "
            f"({', '.join(stacks) or 'none'})"
        )
    flat: dict[str, str] = {"pointers.current": selected}
    for section, body in stacks[selected].items():
        if isinstance(body, dict):
            for key, value in body.items():
                if isinstance(value, str):
                    flat[f"{section}.{key}"] = value
    return flat


@dataclass(frozen=True)
class Check:
    """One pin: what it is called, what it must equal, and where to find it.

    File and pattern are DATA rather than a closure so the reverse sweep can ask
    a check which literal it reads. A closure can only answer "what value did
    you get", which is not enough to tell two same-valued pins in one file apart.
    """

    label: str
    key: str  # dotted key into the flattened versions.yaml
    file: Path  # repo-relative
    pattern: str  # capture group 1 is the pin itself


@cache
def read_source(file_path: Path) -> str:
    """File text, cached -- the sweep and the checks read the same files."""
    return (REPO_ROOT / file_path).read_text()


def appset_chart_pattern(chart: str) -> str:
    """`chart: <chart>` then the nearest following `version: "X"`.

    Bounded lookahead so it cannot cross into the next chart in the list.
    """
    return r"chart:\s*" + re.escape(chart) + r"\b[\s\S]{0,300}?version:\s*\"([^\"]+)\""


def docker_arg_pattern(arg: str) -> str:
    """`ARG <name>="X"` in a Dockerfile -- capture group 1 is the pin."""
    return r"ARG\s+" + re.escape(arg) + r'="([^"]+)"'


def provider_pattern(provider: str) -> str:
    """`<name> = {` then the nearest following `version = "..."`.

    Bounded so it cannot run into the next provider block.
    """
    return (
        r"\b" + re.escape(provider) + r"\s*=\s*\{[\s\S]{0,120}?"
        r'version\s*=\s*"([^"]+)"'
    )


def extract_span(check: Check) -> tuple[str, int, int] | None:
    """The pin's value plus the offsets of the LITERAL itself, or None.

    The span is capture group 1, not the whole match: the reverse sweep asks
    "is the literal at this offset one a check already reads?", and a match
    typically starts lines earlier, at its anchor.
    """
    m = re.search(check.pattern, read_source(check.file))
    return (m.group(1), m.start(1), m.end(1)) if m else None


def extract_value(check: Check) -> str | None:
    """Just the pin's value."""
    found = extract_span(check)
    return found[0] if found else None


# Operator addons whose chart version the ApplicationSet hardcodes.
#
# cert-manager + external-secrets are intentionally NOT drift-checked here: they
# moved out of the Argo appset to bootstrap.sh (dedup fix, dfe-infra#4 --
# bootstrap owns them so Argo does not install a second copy). bootstrap.sh reads
# their versions straight from versions.yaml at runtime (read_versions.py), so
# there is no hardcoded pin that can drift -- nothing to check.
_APPSET_PINS = [
    # (label, versions.yaml key, appset file, chart name as the appset spells it)
    (
        "external-dns appset",
        "operators.external-dns",
        "argocd/appsets/layer1-addons.yaml",
        "external-dns",
    ),
    (
        "keda appset",
        "operators.keda",
        "argocd/appsets/layer1-addons.yaml",
        "keda",
    ),
    (
        "metrics-server appset",
        "operators.metrics-server",
        "argocd/appsets/layer1-addons.yaml",
        "metrics-server",
    ),
    (
        "reloader appset",
        "operators.reloader",
        "argocd/appsets/layer1-addons.yaml",
        "reloader",
    ),
    (
        "strimzi appset (scale)",
        "operators.strimzi-kafka-operator",
        "argocd/appsets/layer-scale.yaml",
        "strimzi-kafka-operator",
    ),
    (
        "clickhouse-operator appset (scale)",
        "operators.clickhouse-operator",
        "argocd/appsets/layer-scale.yaml",
        "clickhouse-operator-helm",
    ),
    (
        "aws-load-balancer-controller appset (aws)",
        "operators.aws-load-balancer-controller",
        "argocd/appsets/layer1-addons.yaml",
        "aws-load-balancer-controller",
    ),
    (
        "karpenter appset (aws)",
        "operators.karpenter",
        "argocd/appsets/layer1-addons.yaml",
        "karpenter",
    ),
    (
        "documentdb-operator appset",
        "operators.documentdb-operator",
        "argocd/appsets/layer1-addons.yaml",
        "documentdb-operator",
    ),
]

CHECKS: list[Check] = [
    Check(label, key, Path(f), appset_chart_pattern(chart))
    for label, key, f, chart in _APPSET_PINS
]


def appset_element_pattern(chart: str, field: str) -> str:
    """`chart: <chart>` then the nearest following `<field>: "X"` in the same list element."""
    anchor = r"chart:\s*" + re.escape(chart) + r"\b[\s\S]{0,300}?"
    return anchor + re.escape(field) + r':\s*"([^"]*)"'


# The digest halves layer1-addons.yaml deploys karpenter's chart and the load balancer
# controller's image by. Each is empty until a stack pins it (PENDING_MIRRORS).
CHECKS += [
    Check(
        "karpenter chart digest (layer1-addons)",
        "services-digests.karpenter",
        Path("argocd/appsets/layer1-addons.yaml"),
        appset_element_pattern("karpenter", "chartDigest"),
    ),
    Check(
        "aws-load-balancer-controller image tag (layer1-addons)",
        "services.aws-load-balancer-controller-image",
        Path("argocd/appsets/layer1-addons.yaml"),
        appset_element_pattern("aws-load-balancer-controller", "imageTag"),
    ),
    Check(
        "aws-load-balancer-controller image digest (layer1-addons)",
        "services-digests.aws-load-balancer-controller-image",
        Path("argocd/appsets/layer1-addons.yaml"),
        appset_element_pattern("aws-load-balancer-controller", "imageDigest"),
    ),
    Check(
        "documentdb-operator chart digest (layer1-addons)",
        "services-digests.documentdb-operator",
        Path("argocd/appsets/layer1-addons.yaml"),
        appset_element_pattern("documentdb-operator", "chartDigest"),
    ),
]


def tag_at_digest_pattern(anchor: str, half: str) -> str:
    """One half of a `tag: "<tag>@sha256:..."` value under `anchor` -- capture group 1."""
    head = anchor + r'[\s\S]{0,300}?tag:\s*"'
    return head + (r'([^"@]+)@' if half == "tag" else r'[^"@]+@([^"]+)"')


# The DocumentDB operator chart composes repository:tag, so layer1-addons.yaml
# carries each image's digest inside its tag override.
CHECKS += [
    Check(
        f"documentdb-operator {label} image {half} (layer1-addons)",
        f"{'services' if half == 'tag' else 'services-digests'}.{key}",
        Path("argocd/appsets/layer1-addons.yaml"),
        tag_at_digest_pattern(anchor, half),
    )
    for label, key, anchor in (
        ("operator", "documentdb-operator-image", r"documentdbk8soperator:\n"),
        ("sidecar injector", "documentdb-sidecar", r"sidecarinjector:\n"),
        ("CloudNativePG", "cloudnative-pg", r"\n\s*cloudnative-pg:\n"),
    )
    for half in ("tag", "digest")
]


def full_ref_pattern(field: str, repository: str, half: str) -> str:
    """One half of a `<field>: "<repository>:<tag>@sha256:..."` value -- capture group 1."""
    head = re.escape(field) + r':\s*"' + re.escape(repository) + ":"
    return head + (r'([^"@]+)@' if half == "tag" else r'[^"@]+@([^"]+)"')


# The DocumentDB cluster's own images, full references in its chart's values.
_DOCUMENTDB_VALUES = Path("helm/charts/documentdb/values.yaml")
CHECKS += [
    Check(
        "documentdb chart appVersion",
        "services.documentdb",
        Path("helm/charts/documentdb/Chart.yaml"),
        r'appVersion:\s*"([^"]+)"',
    ),
    Check(
        "documentdb version (documentdb values)",
        "services.documentdb",
        _DOCUMENTDB_VALUES,
        r'\ndocumentdb:\n(?:\s*#[^\n]*\n)*\s*version:\s*"([^"]+)"',
    ),
]
CHECKS += [
    Check(
        f"documentdb {field} image {half} (documentdb values)",
        f"{'services' if half == 'tag' else 'services-digests'}.{key}",
        _DOCUMENTDB_VALUES,
        full_ref_pattern(field, repository, half),
    )
    for field, repository, key in (
        (
            "documentDB",
            "ghcr.io/documentdb/documentdb-kubernetes-operator/documentdb",
            "documentdb",
        ),
        (
            "gateway",
            "ghcr.io/documentdb/documentdb-kubernetes-operator/gateway",
            "documentdb-gateway",
        ),
        ("postgres", "ghcr.io/cloudnative-pg/postgresql", "documentdb-postgres"),
    )
    for half in ("tag", "digest")
]

# Pins with a one-off shape, each needing its own anchor.
CHECKS += [
    # opt-in redpanda operator: source.chart/targetRevision, not a list element
    Check(
        "redpanda-operator appset (scale, opt-in)",
        "operators.redpanda-operator",
        Path("argocd/appsets/layer-scale.yaml"),
        r"charts\.redpanda\.com\n\s*chart: operator\n\s*targetRevision:\s*\"([^\"]+)\"",
    ),
    # The mesh appset repeats the operator pin, and a check reads its FIRST
    # match only, so this one is anchored on that appset's profile selector.
    Check(
        "clickhouse-operator appset (mesh)",
        "operators.clickhouse-operator",
        Path("argocd/appsets/layer-scale.yaml"),
        r"dfe\.hyperi\.io/profile: mesh[\s\S]{0,400}?chart: clickhouse-operator-helm"
        r"[\s\S]{0,300}?version:\s*\"([^\"]+)\"",
    ),
    Check(
        "redpanda broker tag (kafka values)",
        "services.redpanda-version",
        Path("helm/charts/kafka/values.yaml"),
        r"redpandadata/redpanda\n\s*#[^\n]*\n\s*tag:\s*\"([^\"]+)\"",
    ),
    # The single-mode StatefulSet pulls by it; the cluster-mode CR cannot carry it.
    Check(
        "redpanda broker digest (kafka values)",
        "services-digests.redpanda-version",
        Path("helm/charts/kafka/values.yaml"),
        r'redpandadata/redpanda\n(?:\s*#[^\n]*\n)*\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    # Kafka logical version (our kafka chart -> strimzi Kafka CR spec.kafka.version)
    Check(
        "kafka version (kafka values)",
        "services.kafka-version",
        Path("helm/charts/kafka/values.yaml"),
        r"name: dfe-kafka\n\s*version:\s*\"([^\"]+)\"",
    ),
    Check(
        "strimzi kafka image tag (kafka values)",
        "services.strimzi-kafka",
        Path("helm/charts/kafka/values.yaml"),
        r'cliImage:\s*"quay\.io/strimzi/kafka:([^"@]+)@',
    ),
    Check(
        "strimzi kafka image digest (kafka values)",
        "services-digests.strimzi-kafka",
        Path("helm/charts/kafka/values.yaml"),
        r'cliImage:\s*"quay\.io/strimzi/kafka:[^"@]+@([^"]+)"',
    ),
    # The kafka chart's own copy of the Strimzi operator version, which gates
    # kafka.storageModel=tiered-object at render time (spec.kafka.tieredStorage needs
    # >= 0.38.0). Helm cannot read the appset, so the pin is duplicated here and
    # this check is what stops the two diverging.
    Check(
        "strimzi operator version (kafka values)",
        "operators.strimzi-kafka-operator",
        Path("helm/charts/kafka/values.yaml"),
        r"operatorVersion:\s*\"([^\"]+)\"",
    ),
    # The MSK bootstrap Job's SASL/IAM login module: a jar, not an image, so the
    # immutable half is the release sha256 the chart pins beside this version.
    # Anchored on iamAuth because comment lines sit between the key and the pin.
    Check(
        "aws-msk-iam-auth jar version (kafka values)",
        "services.aws-msk-iam-auth",
        Path("helm/charts/kafka/values.yaml"),
        r"iamAuth:\n(?:\s*#[^\n]*\n)*\s*version:\s*\"([^\"]+)\"",
    ),
    # The Cruise Control UI: a release tarball, not an image, on the same terms
    # as the jar above -- the integrity half is the sha256 the chart pins beside
    # it. Anchored on `release:` because comments sit between the key and the pin.
    Check(
        "cruise-control-ui release (kafka values)",
        "services.cruise-control-ui",
        Path("helm/charts/kafka/values.yaml"),
        r"release:\n(?:\s*#[^\n]*\n)*\s*version:\s*\"([^\"]+)\"",
    ),
    # It is SERVED by the same nginx image the links page runs, so the kafka
    # chart carries a second copy of that pin and both halves are checked here.
    Check(
        "cruise-control-ui server image tag (kafka values)",
        "services.nginx-unprivileged",
        Path("helm/charts/kafka/values.yaml"),
        r"nginx-unprivileged\n\s*tag:\s*\"([^\"@]+)",
    ),
    Check(
        "cruise-control-ui server image digest (kafka values)",
        "services-digests.nginx-unprivileged",
        Path("helm/charts/kafka/values.yaml"),
        r'nginx-unprivileged\n\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    # kafbat (class D): chart value is tag@digest -- compare the TAG part to SSoT
    Check(
        "kafbat image tag",
        "services.kafbat",
        Path("helm/charts/kafbat/values.yaml"),
        r"kafka-ui\n\s*tag:\s*\"([^\"@]+)",
    ),
    # envoy-gateway operator: standalone bootstrap app pulls the OCI chart.
    Check(
        "envoy-gateway operator app",
        "operators.envoy-gateway",
        Path("argocd/bootstrap/envoy-gateway-app.yaml"),
        r"chart: gateway-helm\n\s*targetRevision:\s*\"([^\"]+)\"",
    ),
    # links page (class D shape): the tag floats upstream, so both halves of the
    # pin are checked; appVersion cascades the tag.
    Check(
        "links image tag",
        "services.nginx-unprivileged",
        Path("helm/charts/links/values.yaml"),
        r"nginx-unprivileged\n\s*tag:\s*\"([^\"@]+)",
    ),
    Check(
        "links image digest",
        "services-digests.nginx-unprivileged",
        Path("helm/charts/links/values.yaml"),
        r'nginx-unprivileged\n\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    Check(
        "links chart appVersion",
        "services.nginx-unprivileged",
        Path("helm/charts/links/Chart.yaml"),
        r'appVersion:\s*"([^"]+)"',
    ),
    # ClickHouse chart values: server version and digest, keeper tag and digest
    Check(
        "clickhouse server version",
        "services.clickhouse-version",
        Path("helm/charts/clickhouse-cluster/values.yaml"),
        r"\n  version:\s*\"([^\"]+)\"",
    ),
    Check(
        "clickhouse server image digest",
        "services-digests.clickhouse-version",
        Path("helm/charts/clickhouse-cluster/values.yaml"),
        r'\n  imageDigest:\s*"([^"]+)"',
    ),
    Check(
        "clickhouse keeper tag",
        "services.clickhouse-keeper",
        Path("helm/charts/clickhouse-cluster/values.yaml"),
        r"clickhouse-keeper\n\s*tag:\s*\"([^\"]+)\"",
    ),
    Check(
        "clickhouse keeper digest",
        "services-digests.clickhouse-keeper",
        Path("helm/charts/clickhouse-cluster/values.yaml"),
        r'clickhouse-keeper\n\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    # otel-collector: explicit image tag and digest + chart appVersion
    Check(
        "otel image tag",
        "services.otel-collector",
        Path("helm/charts/otel-collector/values.yaml"),
        r"opentelemetry-collector-contrib\n\s*tag:\s*\"([^\"]+)\"",
    ),
    Check(
        "otel image digest",
        "services-digests.otel-collector",
        Path("helm/charts/otel-collector/values.yaml"),
        r'opentelemetry-collector-contrib\n\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    Check(
        "otel chart appVersion",
        "services.otel-collector",
        Path("helm/charts/otel-collector/Chart.yaml"),
        r"appVersion:\s*\"([^\"]+)\"",
    ),
    # Every wait-for-engine init container runs on busybox.
    Check(
        "wait-for-engine busybox tag",
        "services.busybox",
        Path("argocd/values/common.yaml"),
        r"library/busybox\n\s*tag:\s*\"([^\"]+)\"",
    ),
    Check(
        "wait-for-engine busybox digest",
        "services-digests.busybox",
        Path("argocd/values/common.yaml"),
        r'library/busybox\n\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    Check(
        "otel chart default wait-for-engine busybox tag",
        "services.busybox",
        Path("helm/charts/otel-collector/values.yaml"),
        r"library/busybox\n\s*tag:\s*\"([^\"]+)\"",
    ),
    Check(
        "otel chart default wait-for-engine busybox digest",
        "services-digests.busybox",
        Path("helm/charts/otel-collector/values.yaml"),
        r'library/busybox\n\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    Check(
        "otel gnmic image tag",
        "services.gnmic",
        Path("helm/charts/otel-collector/values.yaml"),
        r"openconfig/gnmic\n\s*tag:\s*\"([^\"]+)\"",
    ),
    Check(
        "otel gnmic image digest",
        "services-digests.gnmic",
        Path("helm/charts/otel-collector/values.yaml"),
        r'openconfig/gnmic\n\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    # valkey plain manifest: one tag@sha256 string, both halves checked
    Check(
        "valkey manifest image tag",
        "bootstrap.valkey",
        Path("bootstrap/templates/valkey.yaml"),
        r"valkey/valkey:([^\s\"@]+)@",
    ),
    Check(
        "valkey manifest image digest",
        "services-digests.valkey",
        Path("bootstrap/templates/valkey.yaml"),
        r"valkey/valkey:[^\s\"@]+@([^\s\"]+)",
    ),
    # services.forgejo cascades to the chart's appVersion: image.tag is empty,
    # so dfe-common.image falls back to it.
    Check(
        "forgejo chart appVersion",
        "services.forgejo",
        Path("helm/charts/forgejo/Chart.yaml"),
        r'appVersion:\s*"([^"]+)"',
    ),
    Check(
        "forgejo image digest",
        "services-digests.forgejo",
        Path("helm/charts/forgejo/values.yaml"),
        r'forgejo/forgejo\n\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    # The three below were found by the reverse sweep, not by anyone adding them.
    # dfe-common.labels stamps app.kubernetes.io/version from .Chart.AppVersion
    # onto every object a chart renders, so a stale appVersion is a wrong version
    # label on live objects even where no image tag depends on it.
    Check(
        "clickhouse-cluster chart appVersion",
        "services.clickhouse-version",
        Path("helm/charts/clickhouse-cluster/Chart.yaml"),
        r'appVersion:\s*"([^"]+)"',
    ),
    Check(
        "kafka chart appVersion",
        "services.kafka-version",
        Path("helm/charts/kafka/Chart.yaml"),
        r'appVersion:\s*"([^"]+)"',
    ),
    Check(
        "kafbat chart appVersion",
        "services.kafbat",
        Path("helm/charts/kafbat/Chart.yaml"),
        r'appVersion:\s*"([^"]+)"',
    ),
    # node-pools renders no image. Its appVersion is the Karpenter release
    # whose CRDs every field in it was checked against, so the two moving apart
    # is a chart written for a schema the cluster is not running.
    Check(
        "node-pools chart appVersion",
        "operators.karpenter",
        Path("helm/charts/node-pools/Chart.yaml"),
        r'appVersion:\s*"([^"]+)"',
    ),
    # The node image alias is dated, not `latest`, precisely so it has a pin
    # this check can hold it to -- see the pin's own comment in versions.yaml.
    Check(
        "node-pools AL2023 AMI alias",
        "operators.karpenter-al2023-ami",
        Path("helm/charts/node-pools/values.yaml"),
        r'amiAlias:\s*al2023@([^\s"]+)',
    ),
    # The worked example names a stack version the same way a chart names an
    # image tag, so it goes stale the moment `current` moves.
    Check(
        "stack pin (deployment example)",
        "pointers.current",
        Path("deployment.example.yaml"),
        r"\nversion:\n\s*pin:\s*\"?([^\"\s#]+)",
    ),
]

# OpenTofu provider constraints, which versions.yaml records as a mirror of the
# required_providers blocks. Every declaration must equal the record.
_PROVIDER_MIRRORS = [
    ("providers.hashicorp-null", "null", ["terraform/modules/tf-naming/variables.tf"]),
    (
        "providers.hashicorp-vault",
        "vault",
        [
            "terraform/modules/tf-iam/variables.tf",
            "terraform/modules/tf-secrets/variables.tf",
            "terraform/environments/local/main.tf",
        ],
    ),
    (
        "providers.hashicorp-random",
        "random",
        [
            "terraform/modules/tf-secrets/variables.tf",
            "terraform/modules/secrets/aws-sm/versions.tf",
            "terraform/environments/aws/versions.tf",
        ],
    ),
    # The AWS path declares the provider in each module and in both roots, so a
    # lift has to move all four together or one of them resolves a different
    # major on its own `tofu init`.
    (
        "providers.hashicorp-aws",
        "aws",
        [
            "terraform/modules/kubernetes-cluster/aws/versions.tf",
            "terraform/modules/managed-kafka/msk/versions.tf",
            "terraform/modules/managed-kafka/confluent-cloud/versions.tf",
            "terraform/modules/managed-kafka/redpanda-cloud/versions.tf",
            "terraform/modules/secrets/aws-sm/versions.tf",
            "terraform/modules/toolbox/aws/versions.tf",
            "terraform/modules/edge/aws/versions.tf",
            "terraform/modules/registry-cache/aws/versions.tf",
            "terraform/modules/s3-bucket/versions.tf",
            "terraform/environments/aws/versions.tf",
            "terraform/environments/aws-state/versions.tf",
        ],
    ),
    # The two SaaS Kafka providers, each paired with aws above for the
    # private-link handshake's other end. The aws root ALSO declares both --
    # its `provider "confluent" {}` / `provider "redpanda" {}` blocks configure
    # whichever body count selects -- so a lift has to move all three together.
    (
        "providers.confluentinc-confluent",
        "confluent",
        [
            "terraform/modules/managed-kafka/confluent-cloud/versions.tf",
            "terraform/environments/aws/versions.tf",
        ],
    ),
    (
        "providers.redpanda-data-redpanda",
        "redpanda",
        [
            "terraform/modules/managed-kafka/redpanda-cloud/versions.tf",
            "terraform/environments/aws/versions.tf",
        ],
    ),
    # Zips the broker-count autoscaler's inline Lambda source. Local-only, no
    # cloud API, and msk/ is its one consumer.
    (
        "providers.hashicorp-archive",
        "archive",
        ["terraform/modules/managed-kafka/msk/versions.tf"],
    ),
    # The optional OIDC modules. Nothing instantiates them, so the constraint in
    # the module is the whole of the pin -- there is no lock file behind it.
    ("providers.okta-okta", "okta", ["terraform/modules/tf-oidc-okta/main.tf"]),
    (
        "providers.hashicorp-google",
        "google",
        ["terraform/modules/tf-oidc-google/main.tf"],
    ),
    (
        "providers.hashicorp-azuread",
        "azuread",
        ["terraform/modules/tf-oidc-entra/main.tf"],
    ),
]

CHECKS += [
    Check(
        f"{prov} provider in {f.split('/')[-2]}",
        key,
        Path(f),
        provider_pattern(prov),
    )
    for key, prov, files in _PROVIDER_MIRRORS
    for f in files
]

# The EKS add-on pins, mirrored into the aws root's example tfvars: render_dial.py
# renders the same pins into a deployment's own eks_addon_versions.
_EKS_ADDONS = (
    "aws-ebs-csi-driver",
    "coredns",
    "eks-pod-identity-agent",
    "kube-proxy",
    "vpc-cni",
)
CHECKS += [
    Check(
        f"EKS add-on {addon} (aws example.tfvars.json eks_addon_versions)",
        f"eks-addons.{addon}",
        Path("terraform/environments/aws/example.tfvars.json"),
        r'"' + re.escape(addon) + r'"\s*:\s*"([^"]+)"',
    )
    for addon in _EKS_ADDONS
]

# The Lambda runtimes, mirrored into the same example tfvars: render_dial.py renders the
# same pins into a deployment's own lambda_runtimes.
_LAMBDA_FUNCTIONS = ("msk-broker-scaler",)
CHECKS += [
    Check(
        f"Lambda runtime {function} (aws example.tfvars.json lambda_runtimes)",
        f"lambda-runtimes.{function}",
        Path("terraform/environments/aws/example.tfvars.json"),
        r'"' + re.escape(function) + r'"\s*:\s*"([^"]+)"',
    )
    for function in _LAMBDA_FUNCTIONS
]

# The DFE apps under versions.yaml apps:. Each deploys from its published thin
# chart, which pins its own image, so the copies left to watch are the ones this
# repo writes: the dfe-extras app versions below, and the content refs.
# dfe-transform-splack and dfe-transform-wasm are coming: alpha and unpublished,
# so they join when they ship and their versions.yaml pins come back.
_APPS = [
    "dfe-engine",
    "dfe-ui",
    "dfe-receiver",
    "dfe-loader",
    "dfe-archiver",
    "dfe-fetcher",
    "dfe-transform-vrl",
    "dfe-transform-vector",
    "dfe-transform-elastic",
    "culvert",
]

# The engine's content init containers mount each app's container contract by
# RUNNING that app's pinned image, so every content entry carries another copy
# of the app pin. BOTH halves are checked: the ref is tag@sha256 and a deployment
# pulls by digest, so a tag rewritten on its own would name one release and run
# another.
_CONTRACT_ENTRIES = [
    "dfe-receiver",
    "dfe-loader",
    "dfe-archiver",
    "dfe-fetcher",
    "dfe-transform-vrl",
    "dfe-transform-vector",
    "dfe-transform-elastic",
]


def content_ref_pattern(role: str, app: str, half: str) -> str:
    """One half of a content entry's `ref`, anchored on the entry's role and app.

    Every ref sits in one file, so a bare `ref:` anchor would hand the first
    entry's value to every check. The role is part of the anchor so a second role
    for an app gets its own check, since a check claims its FIRST match only.
    """
    head = (
        r"role: "
        + re.escape(role)
        + r"\n\s*app: "
        + re.escape(app)
        + r"\n\s*ref: \"ghcr\.io/hyperi-io/"
        + re.escape(app)
        + ":"
    )
    return head + (r"([^\"@]+)@" if half == "tag" else r"[^\"@]+@([^\"]+)\"")


# The entries sit in dfe-engine's thin-chart integration values, whose content
# init containers read each ref from there.
CHECKS += [
    Check(
        f"engine thin-chart {app} {role} ref {half}",
        f"{'apps' if half == 'tag' else 'digests'}.{app}",
        Path("argocd/values/apps/dfe-engine/values.yaml"),
        content_ref_pattern(role, app, half),
    )
    for role, apps in (("contract", _CONTRACT_ENTRIES),)
    for app in apps
    for half in ("tag", "digest")
]

# dfe-hyperdx's thin chart runs an init container on the ENGINE image to
# materialise the dashboards the engine owns, so its integration values carry a
# copy of the engine pin, both halves.
CHECKS += [
    Check(
        "hyperdx thin-chart dashboards init-container engine tag",
        "apps.dfe-engine",
        Path("argocd/values/apps/dfe-hyperdx/values.yaml"),
        r'repository:\s*""[^\n]*\n\s*tag:\s*"([^"]+)"',
    ),
    Check(
        "hyperdx thin-chart dashboards init-container engine digest",
        "digests.dfe-engine",
        Path("argocd/values/apps/dfe-hyperdx/values.yaml"),
        r'repository:\s*""[^\n]*\n\s*tag:\s*"[^"]+"[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
    # bootstrap.sh writes this helperPod.yaml over upstream's, whose busybox has no tag.
    Check(
        "local-path helper pod busybox tag",
        "services.busybox",
        Path("bootstrap/templates/local-path-helper-pod.yaml"),
        r"library/busybox:([^\s\"@]+)@",
    ),
    Check(
        "local-path helper pod busybox digest",
        "services-digests.busybox",
        Path("bootstrap/templates/local-path-helper-pod.yaml"),
        r"library/busybox:[^\s\"@]+@([^\s\"]+)",
    ),
    # One tag@sha256 string that both EnvoyProxy resources in the chart read.
    Check(
        "envoy gateway proxy image tag",
        "services.envoy-gateway-proxy",
        Path("helm/edge/gateway/values.yaml"),
        r'envoyproxy/envoy:([^"@]+)@',
    ),
    Check(
        "envoy gateway proxy image digest",
        "services-digests.envoy-gateway-proxy",
        Path("helm/edge/gateway/values.yaml"),
        r'envoyproxy/envoy:[^"@]+@([^"]+)"',
    ),
]

# helm/charts/dfe-extras renders the DFE-only objects beside each component's
# thin chart. Helm cannot read a sibling chart's values, so it carries its own
# copy of each component's app version (its object labels, and the engine tag
# the hunt runner and keda shim run), the engine digest, the git-sync image and
# the engine's copy of the dfe-ui pin.
_EXTRAS_VALUES = Path("helm/charts/dfe-extras/values.yaml")
CHECKS += [
    Check(
        f"dfe-extras {app} app version",
        f"{'content' if app == 'dfe-hyperdx' else 'apps'}.{app}",
        _EXTRAS_VALUES,
        r"(?m)^    " + re.escape(app) + r':\s*"([^"]+)"',
    )
    for app in [*_APPS, "dfe-hyperdx"]
]
CHECKS += [
    # The engine family's image; its tag is empty, so the app version above is the tag.
    Check(
        "dfe-extras engine image digest",
        "digests.dfe-engine",
        _EXTRAS_VALUES,
        r'repository:\s*""\n\s*tag:\s*""\n\s*digest:\s*"([^"]+)"',
    ),
    Check(
        "dfe-extras dfe-ui version (engine defaults)",
        "apps.dfe-ui",
        _EXTRAS_VALUES,
        r'uiVersion:\s*"([^"]+)"',
    ),
    Check(
        "dfe-extras hunt-runner git-sync image tag",
        "services.git-sync",
        _EXTRAS_VALUES,
        r'git-sync/git-sync\n\s*tag:\s*"([^"@]+)"',
    ),
    Check(
        "dfe-extras hunt-runner git-sync image digest",
        "services-digests.git-sync",
        _EXTRAS_VALUES,
        r'git-sync/git-sync\n\s*tag:[^\n]*\n(?:\s*#[^\n]*\n)*\s*digest:\s*"([^"]+)"',
    ),
]

# Each DFE component's thin chart, by digest. An appset cannot read versions.yaml,
# so each layer 2 appset carries a literal map in its chart source's targetRevision:
# layer2-edge generates culvert, and layer2-apps every other component.
CHART_PIN_MAP = re.compile(r"\$pins := dict(?P<body>[^}]*)")
CHART_PIN_ENTRY = re.compile(r'"(?P<service>[^"\s]+)"\s+"(?P<pin>[^"]*)"')
EDGE_SERVICES = ("culvert",)
EDGE_APPSET = Path("argocd/appsets/layer2-edge.yaml")
CHART_PIN_APPSETS = (Path("argocd/appsets/layer2-apps.yaml"), EDGE_APPSET)


def chart_pin_map(text: str) -> dict[str, str]:
    """Service -> pin in an appset's chart pin map; empty when the text carries none."""
    found = CHART_PIN_MAP.search(text)
    if found is None:
        return {}
    return {m["service"]: m["pin"] for m in CHART_PIN_ENTRY.finditer(found["body"])}


def chart_pin_pattern(service: str) -> str:
    """One service's entry in an appset's chart pin map -- capture group 1 is the pin."""
    return r'\$pins := dict[^}]*?"' + re.escape(service) + r'"\s+"([^"]*)"'


def chart_digest_keys(versions: dict[str, str]) -> set[str]:
    """The services the selected stack pins a chart digest for."""
    return {
        key.split(".", 1)[1] for key in versions if key.startswith("chart-digests.")
    }


def deployed_services(path: Path, pinned: set[str]) -> set[str]:
    """The services of ``pinned`` one layer 2 appset generates."""
    edge = pinned & set(EDGE_SERVICES)
    return edge if path == EDGE_APPSET else pinned - edge


CHECKS += [
    Check(
        f"{service} chart digest ({path.name})",
        f"chart-digests.{service}",
        path,
        chart_pin_pattern(service),
    )
    for path in CHART_PIN_APPSETS
    for service in sorted(deployed_services(path, chart_digest_keys(load_versions())))
]


def chart_pin_problems(versions: dict[str, str], texts: dict[Path, str]) -> list[str]:
    """Each appset whose chart pin map names other services than it should.

    A CHECKS entry reads one service's pin, so a map that drops a service, or
    carries one versions.yaml does not pin, is invisible to them. The appset
    fails that service's render either way, which is the outage this catches.

    Args:
        versions: The selected stack, flattened.
        texts: Each CHART_PIN_APPSETS file's text, keyed by its repo-relative path.

    Returns:
        One line per appset that lacks a service or carries an extra one.
    """
    pinned = chart_digest_keys(versions)
    problems: list[str] = []
    for path in CHART_PIN_APPSETS:
        wanted = deployed_services(path, pinned)
        found = set(chart_pin_map(texts[path]))
        if wanted - found:
            problems.append(
                f"  [DRIFT]  {path} chart pin map lacks {sorted(wanted - found)}, "
                f"which versions.yaml chart-digests pins"
            )
        if found - wanted:
            problems.append(
                f"  [DRIFT]  {path} chart pin map carries {sorted(found - wanted)}, "
                f"which it does not deploy or chart-digests does not pin"
            )
    return problems


# dfe-toolbox image family (docker/dfe-toolbox/): a standalone ops shell, not
# a deployed stack component, but every ARG default in its Dockerfiles must
# still equal the versions.yaml pin it starts from -- the workflow overrides
# each one at build time from the SAME source, but the default is what a
# plain `docker build` with no --build-arg gets, and it is what
# `check_versions_drift.py --fix` keeps current. clickhouse-client pins
# services.clickhouse-version directly rather than a toolbox.* key of its
# own, so there is only ever one ClickHouse version to keep in step with.
_TOOLBOX_ARGS = [
    # (label, versions.yaml key, Dockerfile, ARG name)
    (
        "toolbox base image Debian base",
        "toolbox.debian",
        "docker/dfe-toolbox/base/Dockerfile",
        "DEBIAN_TAG",
    ),
    (
        "toolbox base image kubectl",
        "toolbox.kubectl",
        "docker/dfe-toolbox/base/Dockerfile",
        "KUBECTL_VERSION",
    ),
    (
        "toolbox base image helm",
        "toolbox.helm",
        "docker/dfe-toolbox/base/Dockerfile",
        "HELM_VERSION",
    ),
    (
        "toolbox base image argocd CLI",
        "toolbox.argocd-cli",
        "docker/dfe-toolbox/base/Dockerfile",
        "ARGOCD_VERSION",
    ),
    (
        "toolbox base image argocd image",
        "toolbox.argocd-cli-image",
        "docker/dfe-toolbox/base/Dockerfile",
        "ARGOCD_IMAGE",
    ),
    (
        "toolbox base image tofu",
        "toolbox.tofu",
        "docker/dfe-toolbox/base/Dockerfile",
        "TOFU_VERSION",
    ),
    (
        "toolbox base image yq",
        "toolbox.yq",
        "docker/dfe-toolbox/base/Dockerfile",
        "YQ_VERSION",
    ),
    (
        "toolbox base image yq image",
        "toolbox.yq-image",
        "docker/dfe-toolbox/base/Dockerfile",
        "YQ_IMAGE",
    ),
    (
        "toolbox base image clickhouse-client",
        "services.clickhouse-version",
        "docker/dfe-toolbox/base/Dockerfile",
        "CLICKHOUSE_VERSION",
    ),
    (
        "toolbox aws image base tag",
        "toolbox.dfe-toolbox",
        "docker/dfe-toolbox/aws/Dockerfile",
        "BASE_TAG",
    ),
    (
        "toolbox aws image aws-cli",
        "toolbox.aws-cli",
        "docker/dfe-toolbox/aws/Dockerfile",
        "AWS_CLI_VERSION",
    ),
    (
        "toolbox aws image session-manager-plugin",
        "toolbox.aws-session-manager-plugin",
        "docker/dfe-toolbox/aws/Dockerfile",
        "AWS_SSM_PLUGIN_VERSION",
    ),
    (
        "toolbox gcp image base tag",
        "toolbox.dfe-toolbox",
        "docker/dfe-toolbox/gcp/Dockerfile",
        "BASE_TAG",
    ),
    (
        "toolbox gcp image gcloud",
        "toolbox.gcloud",
        "docker/dfe-toolbox/gcp/Dockerfile",
        "GCLOUD_VERSION",
    ),
    (
        "toolbox azure image base tag",
        "toolbox.dfe-toolbox",
        "docker/dfe-toolbox/azure/Dockerfile",
        "BASE_TAG",
    ),
    (
        "toolbox azure image az-cli",
        "toolbox.az-cli",
        "docker/dfe-toolbox/azure/Dockerfile",
        "AZ_CLI_VERSION",
    ),
]
CHECKS += [
    Check(label, key, Path(f), docker_arg_pattern(arg))
    for label, key, f, arg in _TOOLBOX_ARGS
]

# tf-validate.yml installs tofu itself, so its TOFU_VERSION is a mirror of the
# same pin the toolbox ships -- a CVE fix lands in CI with it.
CHECKS += [
    Check(
        "tf-validate.yml TOFU_VERSION",
        "toolbox.tofu",
        Path(".github/workflows/tf-validate.yml"),
        r'TOFU_VERSION:\s*"([^"]+)"',
    )
]

# The in-cluster pod chart (helm/charts/dfe-toolbox) ships the base image --
# no cloud CLI, per the security pass -- so it pins the same family tag rather
# than a mirror of its own. Both the tag Helm actually renders and the
# appVersion dfe-common.image falls back to are checked, so neither can drift
# from the family's one pin or from each other.
CHECKS += [
    Check(
        "dfe-toolbox chart image tag",
        "toolbox.dfe-toolbox",
        Path("helm/charts/dfe-toolbox/values.yaml"),
        r'tag:\s*"([^"]+)"',
    ),
    Check(
        "dfe-toolbox chart appVersion",
        "toolbox.dfe-toolbox",
        Path("helm/charts/dfe-toolbox/Chart.yaml"),
        r'appVersion:\s*"([^"]+)"',
    ),
    # The immutable half, keyed by the image's own name, dfe-toolbox-base.
    Check(
        "dfe-toolbox chart image digest",
        "digests.dfe-toolbox-base",
        Path("helm/charts/dfe-toolbox/values.yaml"),
        r'digest:\s*"([^"]+)"',
    ),
]


# Keys with no hardcoded second copy anywhere, and why. A key that is neither
# checked above nor listed here fails the build: a pin nobody reads is dead
# config, and a pin read in two places with only one tracked is drift waiting to
# happen. Either state is a decision, so it has to be written down.
#
# Patterns are exact keys or `section.*`.
UNCONSUMED: dict[str, str] = {
    "platform.kubernetes": "bootstrap/check_platform.py and dfe-ops preflight both read it at runtime by name; no hardcoded copy",
    "platform.rke2": "bootstrap/check_platform.py reads it at runtime; no hardcoded copy",
    "platform.rancher": "DECLARED, not checked: nothing in a cluster reports the Rancher managing it, so there is no second copy to drift against",
    "platform.eks": "render_dial.py reads it at runtime as the floor for an aws dial's kubernetes_version; no hardcoded copy",
    "platform.amd64-cpu": "DECLARED, not checked: the Kubernetes API reports a node's architecture and no CPU flags, so docs/deployment/on-prem.md gives the command",
    "bootstrap.cert-manager": "bootstrap.sh reads it at runtime (read_versions.py); no hardcoded copy",
    "bootstrap.external-secrets": "bootstrap.sh reads it at runtime; no hardcoded copy",
    "bootstrap.argocd": "bootstrap.sh reads it at runtime; no hardcoded copy",
    "bootstrap.local-path-provisioner": "bootstrap.sh reads it at runtime; no hardcoded copy",
    "bootstrap.metallb": "bootstrap.sh reads it at runtime; no hardcoded copy",
    "services.postgresql": "the PostgreSQL major the AWS toolbox's psql installs; render_dial.py reads it at runtime, with no hardcoded copy",
    "toolbox.argocd-cli-arm64-sha256": "the AWS bastion's check on the argocd binary; render_dial.py reads it at runtime into the toolbox's tool_versions, with no hardcoded copy",
    "toolbox.yq-arm64-sha256": "the AWS bastion's check on the yq binary; render_dial.py reads it at runtime into the toolbox's tool_versions, with no hardcoded copy",
    "toolbox.kafka-cli-signer": "the key the AWS bastion checks the Kafka CLI tarball against; render_dial.py reads it at runtime into the toolbox's tool_versions, with no hardcoded copy",
    "services.documentdb-local": "docker path only: dfe-stack render --target docker writes it as HYPERDX_DOCUMENTDB_VERSION; k8s runs the DocumentDB operator",
    "services.kafka-replicas": "replica count, overridden per profile",
    "services.clickhouse-replicas": "replica count, overridden per profile",
    "services.hyperdx": "upstream HyperDX's own version, recorded for the fork-update workstream; the chart's appVersion tracks content.dfe-hyperdx instead, because the fork publishes its own tags and never one of upstream's",
    "services.envoy-proxy": "docker path only; the k8s gateway runs services.envoy-gateway-proxy, a different (distroless) tag",
    "services.vector": "handed to dfe-fetcher as extractors.vector.image by a deployment that runs container Vector instances, and the release dfe-transform-vector bakes in; neither tier here sets it",
    "digests.*": "the immutable half of an app pin: its published thin chart carries it, dfe-stack render writes it into the docker .env, and dfe-stack verify holds it to the registry; the engine content refs and the dfe-extras engine image are checked individually",
    "services-digests.*": "the immutable half of a tag@sha256 pin, rendered by dfe-stack for the docker path; the k8s consumers that have one are checked individually, and bootstrap.sh reads local-path-provisioner's at runtime",
    "content.*": "lockstep content repos; PENDING until the first release stamps them",
    "stack.*": "upgrade-graph metadata, not a version pin",
}


# CI installs Helm only through this action, which reads toolbox.helm, so CI
# renders charts with the Helm a deploy uses.
HELM_ACTION = Path(".github/actions/helm/action.yml")
HELM_ACTION_USE = "uses: ./.github/actions/helm\n"
# A runner image ships its own Helm, so a dropped install step would go unnoticed.
HELM_WORKFLOWS = (
    Path(".github/workflows/helm-lint.yml"),
    Path(".github/workflows/release.yml"),
)
# A command that renders a chart (no comment, no name:), and the job header a workflow's text splits on.
HELM_RUN_PATTERN = (
    r"^(?!\s*(?:#|(?:- )?name:)).*\b(?:lint-iac|helm (?:template|lint|package))\b"
)
JOB_PATTERN = r"^  [\w-]+:\n"
HELM_INSTALL_PATTERN = (
    r"uses: azure/setup-helm@[^\n]*\n\s*with:\n\s*version:[ \t]*([^\n]*)"
)


def helm_install_problems(action: str, workflows: dict[Path, str]) -> list[str]:
    """Problems with the Helm CI installs.

    Args:
        action: The text of HELM_ACTION.
        workflows: Every workflow's text, keyed by its repo-relative path.

    Returns:
        One line for each way the action misses toolbox.helm, each workflow
        that runs azure/setup-helm itself, each HELM_WORKFLOWS file that
        skips the action and each of its jobs that renders a chart before it.
        Empty when every install is the pin.
    """
    problems: list[str] = []
    versions = re.findall(HELM_INSTALL_PATTERN, action)
    if not versions:
        problems.append(f"  [missing] {HELM_ACTION}: no azure/setup-helm version")
    literals = [v.strip() for v in versions if not v.strip().startswith("${{")]
    if literals:
        problems.append(
            f"  [DRIFT]  {HELM_ACTION}: Helm {', '.join(literals)} is a literal, "
            "not versions.yaml toolbox.helm"
        )
    if '"toolbox.helm"' not in action:
        problems.append(f"  [missing] {HELM_ACTION}: never reads toolbox.helm")
    for path, text in sorted(workflows.items()):
        if "azure/setup-helm" in text:
            problems.append(
                f"  [DRIFT]  {path}: runs azure/setup-helm itself, not {HELM_ACTION}"
            )
        if path not in HELM_WORKFLOWS:
            continue
        if HELM_ACTION_USE not in text:
            problems.append(f"  [missing] {path}: never installs {HELM_ACTION}")
            continue
        for job in re.split(JOB_PATTERN, text, flags=re.MULTILINE):
            before = job.split(HELM_ACTION_USE)[0]
            if re.search(HELM_RUN_PATTERN, before, re.MULTILINE):
                problems.append(
                    f"  [missing] {path}: renders a chart before {HELM_ACTION}"
                )
    return problems


def workflow_texts() -> dict[Path, str]:
    """Every workflow's text, keyed by its repo-relative path."""
    return {
        path.relative_to(REPO_ROOT): path.read_text(encoding="utf-8")
        for path in sorted((REPO_ROOT / ".github/workflows").glob("*.yml"))
    }


def unconsumed_reason(key: str) -> str | None:
    """The recorded reason this key has no second copy, or None."""
    if key in UNCONSUMED:
        return UNCONSUMED[key]
    section = key.split(".", 1)[0]
    return UNCONSUMED.get(f"{section}.*")


# Keys whose mirror already exists in this tree but whose versions.yaml pin
# starts only with the 2.2.0-rc.14 block, so the table is permanent: any older
# selectable stack predates the key, has nothing to compare it against, and
# needs this exemption for as long as it stays selectable -- not just until
# `current` reaches rc.14.
#
# Patterns are exact keys or `section.*`, same convention as UNCONSUMED.
PENDING_MIRRORS: dict[str, str] = {
    "operators.karpenter": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "operators.aws-load-balancer-controller": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "operators.karpenter-al2023-ami": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services.aws-msk-iam-auth": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services.cruise-control-ui": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "toolbox.*": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "providers.hashicorp-aws": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "providers.confluentinc-confluent": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "providers.redpanda-data-redpanda": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "providers.hashicorp-archive": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services.busybox": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services-digests.busybox": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services.envoy-gateway-proxy": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services-digests.envoy-gateway-proxy": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services.clickhouse-keeper": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services-digests.clickhouse-keeper": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services-digests.forgejo": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "services-digests.valkey": "pinned starting the 2.2.0-rc.14 block; a stack that predates rc.14 has no value to compare",
    "eks-addons.*": "pinned starting the 2.2.1 block; a stack that predates it resolved each add-on at plan time and has no value to compare",
    "lambda-runtimes.*": "pinned starting the 2.2.1-rc.13 block; a stack that predates it carried the runtime as a literal in the msk module and has no value to compare",
    "services-digests.karpenter": "pinned starting the 2.2.1-rc.14 block; a stack that predates it deploys the chart by version",
    "services.aws-load-balancer-controller-image": "pinned starting the 2.2.1-rc.14 block; a stack that predates it runs the chart's own tag",
    "services-digests.aws-load-balancer-controller-image": "pinned starting the 2.2.1-rc.14 block; a stack that predates it runs the chart's own tag",
    "services.strimzi-kafka": "pinned starting the 2.2.7-rc.1 block; a stack that predates it pins the image in the kafka chart alone",
    "services-digests.strimzi-kafka": "pinned starting the 2.2.7-rc.1 block; a stack that predates it pins the image in the kafka chart alone",
    "services.gnmic": "pinned starting the 2.2.3 block; a stack that predates it runs no gnmic",
    "services-digests.gnmic": "pinned starting the 2.2.3 block; a stack that predates it runs no gnmic",
    **{
        key: "pinned starting the stack cut after 2.2.1-rc.17; a stack that predates it runs FerretDB on k8s"
        for key in (
            "operators.documentdb-operator",
            "services-digests.documentdb-operator",
            "services.documentdb-operator-image",
            "services-digests.documentdb-operator-image",
            "services.documentdb-sidecar",
            "services-digests.documentdb-sidecar",
            "services.cloudnative-pg",
            "services-digests.cloudnative-pg",
            "services.documentdb",
            "services-digests.documentdb",
            "services.documentdb-gateway",
            "services-digests.documentdb-gateway",
            "services.documentdb-postgres",
            "services-digests.documentdb-postgres",
        )
    },
}


def pending_reason(key: str) -> str | None:
    """The recorded reason this key's mirror has not landed yet, or None."""
    if key in PENDING_MIRRORS:
        return PENDING_MIRRORS[key]
    section = key.split(".", 1)[0]
    return PENDING_MIRRORS.get(f"{section}.*")


def _pattern_is_pinned(pattern: str, versions: dict[str, str]) -> bool:
    """Whether the selected stack carries a value for a PENDING_MIRRORS entry."""
    if pattern.endswith(".*"):
        section = pattern[:-2]
        return any(k.split(".", 1)[0] == section for k in versions)
    return pattern in versions


def stacks_needing_pending_mirrors() -> list[str]:
    """Selectable stacks that do NOT pin every PENDING_MIRRORS key.

    Each one would start failing its own check the moment the list is deleted,
    which is exactly what PENDING_MIRRORS exists to stop.
    """
    stacks = _parse_nested(VERSIONS_FILE.read_text()).get("stacks", {})
    needing = []
    for stack in stacks:
        versions = load_versions(stack)
        if not all(_pattern_is_pinned(p, versions) for p in PENDING_MIRRORS):
            needing.append(stack)
    return needing


# CHECKS runs SSoT -> file, so a literal in a file no check points at is
# invisible to it -- which is how a component ends up with a second, unwatched
# pin. The sweep runs the other way: find the pin-shaped literals on the
# deployable surface, then require each one to be read by a check or waived.
SWEEP_ROOTS = ("argocd", "bootstrap", "helm", "terraform")

# The deployable surface only. Deliberately OUT, each verified to hold no SSoT
# pin today: `.sh` (bootstrap reads versions.yaml at runtime rather than
# hardcoding), `.tpl` (carries `default "0.0.0"`, a sentinel), `Chart.lock` and
# the vendored `.tgz` (both pin dfe-common, which is first-party and not an SSoT
# key -- the same reason the Chart.yaml waiver gives). A pin annotated into a
# shell or python file is Renovate's custom.regex manager's job, grouped there
# as `annotated-pins`; catching it here would need its own pattern.
SWEEP_SUFFIXES = (".yaml", ".yml", ".tf")

# Structural pin shapes rather than bare semver, which over a whole tree drowns
# in changelogs, fixtures and dates. Capture group 1 is the literal itself.
SWEEP_PATTERNS = (
    ("image tag", r'(?m)^[^\S\n]*tag:[^\S\n]*"?([^"\s#]+)"?'),
    ("chart version", r'(?m)^[^\S\n]*version:[^\S\n]*"?([^"\s#]+)"?'),
    ("targetRevision", r'(?m)^[^\S\n]*targetRevision:[^\S\n]*"?([^"\s#]+)"?'),
    ("appVersion", r'(?m)^[^\S\n]*appVersion:[^\S\n]*"?([^"\s#]+)"?'),
    ("image ref", r'(?m)^[^\S\n]*image:[^\S\n]*"?[\w./-]+:([^"\s#@]+)'),
    ("provider constraint", r'(?m)^[^\S\n]*version[^\S\n]*=[^\S\n]*"([^"]+)"'),
    ("stack pin", r'(?m)^[^\S\n]*pin:[^\S\n]*"?([^"\s#]+)"?'),
    # A content entry's ref is an image pin under a key nothing else here reads,
    # so a seventh entry added with no check would otherwise pass unseen.
    ("content ref", r'(?m)^[^\S\n]*ref:[^\S\n]*"[\w./-]+:([^"\s#@]+)'),
)

_HAS_DIGIT = re.compile(r"\d")

# A swept literal that no check reads, with the reason it is not a second copy
# of an SSoT pin. Same discipline as UNCONSUMED: either state is a decision, so
# it gets written down. Paths are fnmatch patterns, where `*` spans separators;
# a kind of `*` waives every shape in the file.
SWEEP_WAIVERS: tuple[tuple[str, str, str], ...] = (
    (
        "*/Chart.yaml",
        "chart version",
        "a chart's own version and its dfe-common dependency version; neither pins anything upstream",
    ),
    (
        "helm/library/dfe-common/tests/lint-test/*",
        "*",
        "helm-lint fixture, not a deployed chart",
    ),
    (
        "helm/charts/forgejo/values.yaml",
        "image ref",
        "curl for the PostSync setup Job; the tools block was deliberately dropped, and Renovate's infra-pins group watches helm-values",
    ),
    (
        "helm/edge/gateway/Chart.yaml",
        "appVersion",
        "configures a gateway that is already present, and installs no upstream image",
    ),
    (
        "helm/charts/network-policies/Chart.yaml",
        "appVersion",
        "policy-only chart with no upstream to track",
    ),
    (
        "helm/charts/internal-ca/Chart.yaml",
        "appVersion",
        "cert-manager objects only, installs no image",
    ),
)


@cache
def root_ignored_names() -> frozenset[str]:
    """Root-anchored .gitignore entries, as bare names.

    An operator's own deployment.yaml sits at the repo root and carries a stack
    pin, which is an INPUT to this checker rather than a mirror of versions.yaml
    -- no check can ever read it, so the sweep would report it unswept forever
    and refuse a deploy that followed the documented flow. Matching .gitignore
    rather than one filename keeps every other local artefact out too.

    Read from .gitignore rather than asked of git: this checker runs offline,
    and a worked tree with no git at all still has to sweep the same set.
    """
    ignore = REPO_ROOT / ".gitignore"
    if not ignore.is_file():
        return frozenset()
    names = set()
    for raw in ignore.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        # A leading slash anchors the pattern to the repo root, which is the
        # only depth this sweep reads unrecursed; a deeper path is not a name.
        if not line.startswith("/") or line.startswith("/#"):
            continue
        entry = line.lstrip("/")
        if "/" not in entry:
            names.add(entry)
    return frozenset(names)


@cache
def sweep_files() -> tuple[Path, ...]:
    """Every file on the deployable surface the sweep reads, repo-relative.

    A missing root raises rather than being skipped: a renamed directory would
    otherwise shrink the sweep silently, and a sweep of nothing prints the same
    OK as a sweep that worked.
    """
    found: list[Path] = []
    for root in SWEEP_ROOTS:
        base = REPO_ROOT / root
        if not base.is_dir():
            raise SystemExit(
                f"check_versions_drift: SWEEP_ROOTS names '{root}', which is not "
                f"a directory -- fix the path or drop it from the list"
            )
        found += [
            p.relative_to(REPO_ROOT)
            for p in base.rglob("*")
            if p.is_file() and p.suffix in SWEEP_SUFFIXES
        ]
    # The repo root itself, NOT recursed -- a new top-level file is then swept
    # without anyone remembering to list it. deployment.example.yaml pins a
    # stack version up here, outside every root above; the operator's own
    # deployment.yaml is gitignored and stays out.
    ignored = root_ignored_names()
    found += [
        p.relative_to(REPO_ROOT)
        for p in REPO_ROOT.iterdir()
        if p.is_file() and p.suffix in SWEEP_SUFFIXES and p.name not in ignored
    ]
    return tuple(sorted(found))


def checked_spans() -> dict[Path, list[tuple[int, int]]]:
    """Where each check's literal sits, keyed by file.

    Offsets rather than values: two pins in one file that happen to share a
    value are distinct here, which comparing values alone could not manage.
    """
    spans: dict[Path, list[tuple[int, int]]] = {}
    for check in CHECKS:
        found = extract_span(check)
        if found:
            spans.setdefault(check.file, []).append((found[1], found[2]))
    return spans


def reverse_sweep() -> list[str]:
    """Pin-shaped literals no check reads, plus any waiver that matched nothing.

    A check claims its FIRST match only, so a second literal matching the same
    check's pattern in the same file surfaces here rather than hiding behind it.
    """
    spans = checked_spans()
    problems: list[str] = []
    fired: set[int] = set()

    for rel in sweep_files():
        text = read_source(rel)
        posix = rel.as_posix()
        for kind, pattern in SWEEP_PATTERNS:
            for m in re.finditer(pattern, text):
                value = m.group(1)
                if not _HAS_DIGIT.search(value):
                    continue
                start, end = m.start(1), m.end(1)
                if any(s < end and start < e for s, e in spans.get(rel, [])):
                    continue
                waived = [
                    i
                    for i, (path_pat, waived_kind, _) in enumerate(SWEEP_WAIVERS)
                    if waived_kind in (kind, "*") and fnmatch(posix, path_pat)
                ]
                if waived:
                    fired.update(waived)
                    continue
                line = text.count("\n", 0, start) + 1
                problems.append(
                    f"  [unswept] {rel}:{line} {kind} '{value}' is read by no "
                    f"check -- add a CHECKS entry, or a SWEEP_WAIVERS reason "
                    f"saying why it is not an SSoT pin"
                )

    # A waiver that excuses nothing is rot, exactly like a stale UNCONSUMED key.
    for i, (path_pat, waived_kind, _) in enumerate(SWEEP_WAIVERS):
        if i not in fired:
            problems.append(
                f"  [stale]   SWEEP_WAIVERS excuses {waived_kind} in "
                f"'{path_pat}', which matches nothing -- delete it"
            )
    return problems


def dead_guards(versions: dict[str, str], stack: str) -> list[str]:
    """Constraint rules whose guard no longer matches the pin it watches.

    Both guard forms go dead the same way and for the same reason -- the rule
    stays present, green and inert, which reads as passing. `when-equals` is an
    exact match, so bumping the pin it watches kills it; `when-range` is a
    comparator set, so lifting the pin outside the range kills it just as
    silently (dfe-infra#295: a strimzi lift walked out of a `when-range` guard
    and nothing said so, while the `when-equals` rule beside it WAS reported).

    The comparison uses the same `version_range` the compat-check decides with,
    so a rule cannot read live to one and dead to the other. `stack` is the
    SELECTED stack id (from `load_versions`'s `pointers.current`), so this
    follows `--stack` rather than always reading the block `current` points at.
    """
    root = _parse_nested(VERSIONS_FILE.read_text())
    block = root.get("stacks", {}).get(stack, {})
    rel = block.get("constraints") if isinstance(block, dict) else None
    if not rel:
        return []
    path = REPO_ROOT / rel
    if not path.is_file():
        return [f"  [config]  constraints file not found: {rel}"]

    problems = []
    rules = _parse_nested(path.read_text()).get("rules", {})
    for rule_id, body in rules.items():
        if not isinstance(body, dict):
            continue
        when_key = body.get("when-key")
        pinned = body.get("when-equals")
        spec = body.get("when-range")
        if not when_key or not (pinned or spec):
            continue
        current = versions.get(when_key)
        if current is None:
            problems.append(
                f"  [dead guard] {rule_id}: when-key '{when_key}' is not in versions.yaml"
            )
        elif pinned and current != pinned:
            problems.append(
                f"  [dead guard] {rule_id}: when-equals '{pinned}' but {when_key} "
                f"is now '{current}' -- the rule can never fire; re-point or delete it"
            )
        elif spec and not version_range.satisfies(current, spec):
            problems.append(
                f"  [dead guard] {rule_id}: when-range '{spec}' but {when_key} "
                f"is now '{current}' -- the rule can never fire; re-point or delete it"
            )
    return problems


def plan_fix(
    versions: dict[str, str],
) -> tuple[dict[Path, str], list[str], list[str]]:
    """Compute each mirror file's new text. Writes NOTHING.

    The inverse of the check, off the SAME table: `extract_span` already reports
    where the literal sits, so writing it is a slice replacement. That is the
    whole reason CHECKS is data rather than closures.

    Refuses rather than guesses. A pattern that no longer matches its file means
    the file changed shape, and a write at a guessed offset would corrupt a
    chart -- so it is reported and skipped, and the caller exits non-zero.

    Returns (new text keyed by file, fixed labels, refusals).
    """
    writes: dict[Path, str] = {}
    fixed: list[str] = []
    refused: list[str] = []
    # Group by file so one file with several mirrors is read and written once,
    # and so later spans in the same file are not invalidated by an earlier write.
    by_file: dict[Path, list[Check]] = {}
    for check in CHECKS:
        by_file.setdefault(check.file, []).append(check)

    for file_path, checks in sorted(by_file.items(), key=lambda kv: str(kv[0])):
        text = read_source(file_path)
        edits: list[tuple[int, int, str, str]] = []
        for check in checks:
            expected = versions.get(check.key)
            if expected is None:
                if pending_reason(check.key):
                    continue
                refused.append(
                    f"  [refused] {check.label}: versions.yaml has no key '{check.key}'"
                )
                continue
            found = extract_span(check)
            if found is None:
                refused.append(
                    f"  [refused] {check.label}: its pattern no longer matches "
                    f"{file_path} -- the file changed shape; fix the pattern rather "
                    f"than letting a write land at a guessed offset"
                )
                continue
            actual, start, end = found
            if actual != expected:
                edits.append((start, end, expected, check.label))

        if not edits:
            continue
        # Overlapping spans mean two checks claim the same bytes; splicing both
        # would corrupt the file, so refuse rather than write something neither
        # check describes.
        ordered = sorted(edits)
        for (a_start, a_end, _, a_label), (b_start, _, _, b_label) in pairwise(ordered):
            if b_start < a_end:
                refused.append(
                    f"  [refused] {a_label} and {b_label} claim overlapping bytes "
                    f"in {file_path} ({a_start}-{a_end} vs {b_start}-) -- their "
                    f"patterns need narrowing before either can be written"
                )
        # Right to left, so each replacement leaves earlier offsets valid.
        for start, end, expected, label in sorted(edits, reverse=True):
            text = text[:start] + expected + text[end:]
            fixed.append(f"  [fixed]   {label}: -> '{expected}'")
        writes[file_path] = text

    return writes, fixed, refused


def apply_fix(versions: dict[str, str]) -> tuple[list[str], list[str]]:
    """Write every mirror that disagrees with the SSoT. Returns (fixed, refused).

    Nothing is written when anything was refused: a partial propagation would
    leave the tree in a state neither the SSoT nor the mirrors describe.
    """
    writes, fixed, refused = plan_fix(versions)
    if refused:
        return fixed, refused
    for file_path, text in writes.items():
        (REPO_ROOT / file_path).write_text(text, encoding="utf-8", newline="\n")
    read_source.cache_clear()
    return fixed, refused


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """Strict: an unrecognised flag is an error, not something to skip past.

    A mistyped `--satck 2.2.0-rc.14` that parsed quietly would audit `current`
    instead and still exit 0, which is the one failure a drift gate must not
    have. main() takes its argv from the caller rather than reading sys.argv,
    so the test suite calling main() under the test runner's own argv never
    reaches this parser at all.
    """
    parser = argparse.ArgumentParser(
        description="Check every version pin in the tree against versions.yaml."
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="rewrite the mirrors that drifted, then re-verify",
    )
    parser.add_argument(
        "--stack",
        default=None,
        help="the stacks.<version> block to audit (default: the `current` pointer)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv or [])
    fix = args.fix
    versions = load_versions(args.stack)
    stack = versions["pointers.current"]

    if (
        fix
        and args.stack
        and args.stack != _parse_nested(VERSIONS_FILE.read_text()).get("current")
    ):
        raise SystemExit(
            f"--fix WRITES the tree, and the tree mirrors `current`; refusing to "
            f"propagate stack {args.stack!r} over it. Audit another stack read-only "
            f"(--stack alone), or move `current` first."
        )

    if fix:
        fixed, refused = apply_fix(versions)
        if refused:
            print("\n".join(refused), file=sys.stderr)
            print(
                f"\n{len(refused)} mirror(s) REFUSED -- NOTHING was written, "
                f"including the {len(fixed)} that would otherwise have been "
                f"rewritten. A partial propagation leaves the tree matching "
                f"neither the SSoT nor the mirrors.",
                file=sys.stderr,
            )
            return 1
        print("\n".join(fixed) if fixed else "  (every mirror already matches)")
        print(f"\n{len(fixed)} mirror(s) rewritten from versions.yaml.")
        # Fall through and verify, so --fix never reports success on its own say-so.

    failures: list[str] = []
    notes: list[str] = []
    # A pending key with eight mirrors would otherwise note eight times, and a
    # wall of notes trains the reader to skip them.
    noted_pending: set[str] = set()
    checked = 0

    for check in CHECKS:
        label, key = check.label, check.key
        expected = versions.get(key)
        if expected is None:
            reason = pending_reason(key)
            if reason:
                if key not in noted_pending:
                    noted_pending.add(key)
                    notes.append(
                        f"  [note] {key}: stack '{stack}' does not pin it yet -- {reason}"
                    )
                continue
            failures.append(f"  [config] {label}: versions.yaml key '{key}' not found")
            continue
        actual = extract_value(check)
        if actual is None:
            failures.append(
                f"  [missing] {label}: could not locate the pin in its file"
            )
            continue
        checked += 1
        if actual != expected:
            failures.append(
                f"  [DRIFT]  {label}: file has '{actual}', versions.yaml says '{expected}' (key {key})"
            )

    # Coverage: a key read by nothing is dead config, and it stays green forever
    # unless something asks. A PENDING_MIRRORS key is NOTED rather than failed,
    # but never skipped in silence -- a pin no check reads is the thing this
    # file exists to catch.
    covered = {check.key for check in CHECKS}
    for key in sorted(versions):
        if key in covered or unconsumed_reason(key):
            continue
        reason = pending_reason(key)
        if reason:
            notes.append(
                f"  [note] {key}: stack '{stack}' pins it with no CHECKS entry yet -- {reason}"
            )
            continue
        failures.append(
            f"  [dead]    versions.yaml key '{key}' is read by no check -- add a "
            f"CHECKS entry, or an UNCONSUMED reason saying why it has no second copy"
        )

    # A key's entry has done its job and can go once EVERY selectable stack --
    # not just the current one -- pins it, since a stack that still PREDATES
    # the key has nothing to compare it against.
    if PENDING_MIRRORS and not stacks_needing_pending_mirrors():
        failures.append(
            "  [stale]   every stack pins every PENDING_MIRRORS key -- delete "
            "PENDING_MIRRORS; each of those keys is now a normal pin"
        )

    # Stale UNCONSUMED entries rot the same way the pins do.
    for pattern in sorted(UNCONSUMED):
        if pattern.endswith(".*"):
            section = pattern[:-2]
            if any(k.split(".", 1)[0] == section for k in versions):
                continue
        elif pattern in versions:
            continue
        failures.append(
            f"  [stale]   UNCONSUMED lists '{pattern}', which is not in versions.yaml"
        )

    failures.extend(dead_guards(versions, stack))
    failures.extend(helm_install_problems(read_source(HELM_ACTION), workflow_texts()))
    failures.extend(
        chart_pin_problems(
            versions, {path: read_source(path) for path in CHART_PIN_APPSETS}
        )
    )

    # The other direction: a literal in a file no check points at.
    failures.extend(reverse_sweep())

    if notes:
        print("\n".join(notes))
        print()

    if failures:
        print(
            "Version drift detected -- pins must match versions.yaml (SSoT):",
            file=sys.stderr,
        )
        print("\n".join(failures), file=sys.stderr)
        print(
            f"\n{len(failures)} problem(s); {checked} pin(s) matched.", file=sys.stderr
        )
        return 1

    # Say what the sweep looked at, not just that it found nothing: a silent
    # pass reads the same whether it swept the tree or swept nothing.
    note_suffix = f"; {len(notes)} note(s) on pins pending a mirror" if notes else ""
    print(
        f"OK -- all {checked} version pins match stack '{stack}' in versions.yaml; "
        f"{len(versions)} key(s) accounted for; "
        f"{len(sweep_files())} file(s) swept for pins no check reads{note_suffix}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
