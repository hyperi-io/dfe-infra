<!--
  Project:      dfe-infra
  File:         docs/stack-components.md
  Purpose:      Component class map for the DFE stack version SSoT - which
                render class each moving part belongs to, which chart/CR or
                .env var renders it, and per-path cascade rules. The reference
                that scripts/dfe-stack render + check_versions_drift.py follow.
  Language:     Markdown
  License:      BUSL-1.1
  Copyright:    (c) 2026 HYPERI PTY LIMITED
-->

# DFE stack components - render class map

"DFE X.Y.Z" is one logical version that pins every moving part on BOTH the k8s path (helm charts, CRs, appsets) and the docker path (dfe-docker `.env`). Each path renders those pins differently. This page puts every component in a class, so the render tool and the drift check know how to treat each one.

`versions.yaml` is the SSoT. Each component below names its SSoT field, how the k8s path renders it, how the docker path renders it, and the cascade rule.

What each class means, and how each path renders it.

| Class | Meaning | k8s render | docker render |
|---|---|---|---|
| A | dfe-* app on GHCR | thin chart by `chart-digests.<n>`, image `tag@digest` | `DFE_<N>_VERSION=tag@digest` |
| B | third-party via an operator and a CR we author | our chart templates the CR image, operator pinned apart | plain upstream image |
| C | upstream chart we don't template, k8s only | the appset or bootstrap pins the chart version | - |
| D | third-party plain image on both paths | our chart sets the image from the SSoT | same upstream image |
| E | third-party plain image, docker only | none, or another component does the job | plain upstream image |

The operator chart in class B is a separate, k8s-only pin. Class E exists because not every docker image has a k8s cascade. The compose stack needs a reverse proxy and a Mongo-wire backend, and k8s solves both with different components. Rendering must emit these for docker alone.

## Class A - dfe-* owned apps

Same GHCR image, same tag on both paths. SSoT: `apps.<n>` (tag) + `digests.<n>` (sha256).

- k8s: each app deploys from its published thin chart, at the version `apps.<n>` names less its `v`, pinned by `chart-digests.<n>`. The layer 2 appsets carry a drift-checked copy of each chart digest, and the thin chart carries the image `tag@sha256`.
- docker: `.env` `DFE_<N>_VERSION=<tag>@<digest>`.

| App | SSoT | docker `.env` var | Published |
|---|---|---|---|
| dfe-engine | apps.dfe-engine | DFE_ENGINE_VERSION | yes |
| dfe-ui | apps.dfe-ui | DFE_UI_VERSION | yes |
| dfe-receiver | apps.dfe-receiver | DFE_RECEIVER_VERSION | yes |
| dfe-loader | apps.dfe-loader | DFE_LOADER_VERSION | yes |
| dfe-archiver | apps.dfe-archiver | DFE_ARCHIVER_VERSION | yes |
| dfe-fetcher | apps.dfe-fetcher | DFE_FETCHER_VERSION | yes |
| dfe-transform-vrl | apps.dfe-transform-vrl | DFE_TRANSFORM_VRL_VERSION | yes |
| dfe-transform-vector | apps.dfe-transform-vector | DFE_TRANSFORM_VECTOR_VERSION | yes |
| dfe-transform-elastic | apps.dfe-transform-elastic | DFE_TRANSFORM_ELASTIC_VERSION | yes |
| dfe-hyperdx (fork) | content.dfe-hyperdx | DFE_HYPERDX_VERSION | yes |
| culvert | apps.culvert | - | yes |

Notes:

- culvert is the optional edge VPN, deployed on k8s only. `dfe-stack render --target docker` still writes `DFE_CULVERT_VERSION`, and dfe-docker's `scripts/stack.py` skips it because compose runs no VPN.
- dfe-transform-splack and dfe-transform-wasm aren't members. Their `apps:` pins are commented out in `versions.yaml` and they have no chart, so grep for the two names to find every line to uncomment when they ship.
- dfe-transform-elastic is published and pinned by digest. The oldest release-candidate blocks in `versions.yaml` predate its first image and keep their "not yet published" comments as a record of that cut.
- dfe-hyperdx is our extended fork of upstream HyperDX. Both paths pull `<registry>/dfe-hyperdx` at `content.dfe-hyperdx` (dfe-docker `docker-compose.yml` names the same image). Its SSoT lives in `content.dfe-hyperdx`, not `apps:`, pinned by digest.

## Class B - third-party via an operator + a CR we author

The operator chart's appVersion isn't ours to move. We own the SERVICE version, and it's set in the CR our chart templates. The SSoT holds the LOGICAL service version. The operator chart is a SEPARATE, k8s-only pin on a release line of its own.

**ClickHouse**

- SSoT logical version: `services.clickhouse-version` (an LTS line).
- k8s: `helm/charts/clickhouse-cluster` templates `clickhouse.version` and `clickhouse.imageDigest` into the ClickHouseCluster CR's `spec.containerTemplate.image.tag`. Keeper has its own pins, `services.clickhouse-keeper` and `services-digests.clickhouse-keeper`. Operator: `operators.clickhouse-operator` (k8s-only, deployed on the `scale` and `mesh` tiers).
- docker: `CLICKHOUSE_VERSION` -> `clickhouse/clickhouse-server:<ver>@digest`.
- Cascade: SAME upstream image both sides (`clickhouse/clickhouse-server`). One number, both refs.

**Kafka**

- SSoT logical version: `services.kafka-version` (held at the pinned Strimzi operator's ceiling).
- k8s: `helm/charts/kafka` values `kafka.version` -> Strimzi Kafka CR `spec.kafka.version`. Strimzi then pulls an internal `quay.io/strimzi/kafka:*-kafka-<kafka-version>` image of its OWN for the brokers. Operator: `operators.strimzi-kafka-operator` (k8s-only).
- Single mode and the Kafka CLI: `kafka.cliImage` in `helm/charts/kafka` values names a `quay.io/strimzi/kafka:<strimzi>-kafka-<kafka-version>@digest` image for the single-mode broker, the MSK bootstrap Job and the smoke-test and diagnostics client pods. Its `-kafka-` suffix is held to `kafka.version` by `scripts/tests/test_smoke_kafka_client_image.py`. SSoT: `services.strimzi-kafka`. docker: `STRIMZI_KAFKA_VERSION` -> `quay.io/strimzi/kafka:<ver>@digest`.
- docker: `APACHE_KAFKA_VERSION` -> `apache/kafka:<ver>@digest`.
- Cascade: TWO BROKER IMAGES for one logical number (Strimzi's on k8s, apache/kafka on docker). Same logical 4.x, two renderers that each know their image. Collapse the two into one image name and one of the two paths stops resolving. That's why the model is "logical version, two renderings".
- OPERATOR CEILING (hard rule): each Strimzi release supports a fixed set of Kafka versions and no others, the set strimzi's kafka-versions.yaml lists. The logical `kafka-version` must never exceed what the pinned strimzi operator supports, or the k8s path breaks. The org preset bounds Renovate to that ceiling (see "Renovate and the operator ceilings"). Bump it by hand, verified against strimzi's kafka-versions.yaml, in lockstep with the operator.

**Redpanda (opt-in, BSL)**

- SSoT logical version: `services.redpanda-version`.
- k8s: `helm/charts/kafka` values `kafka.redpanda.image.tag` -> Redpanda CR `spec.clusterSpec.image.tag`, with the digest on each broker container under `statefulset.podTemplate`. Operator: `operators.redpanda-operator` (k8s-only, opt-in). The broker tag is PAIRED with the operator chart, so move them together (bounded in the org preset as well, for the same reason as kafka).
- docker: `REDPANDA_VERSION` -> `docker.redpanda.com/redpandadata/redpanda:<ver>@digest`.
- Cascade: SAME image both sides. One number, both refs.

## Class C - upstream chart, k8s-only, no docker, no cascade

Not in compose. The SSoT pins the chart version, appset/bootstrap uses it, and the drift check enforces it where a hardcoded pin exists. It works, so leave it as it is.

- bootstrap: `cert-manager`, `external-secrets`, `argocd`, `valkey` (plain manifest image), `local-path-provisioner`, `metallb` (on-prem alone).
- operators: `envoy-gateway`, `external-dns`, `keda`, `metrics-server`, `reloader`, `documentdb-operator` (see the DocumentDB store below) and the three OPERATOR chart pins (`strimzi-kafka-operator`, `clickhouse-operator`, `redpanda-operator`). Each operator pin is the operator's own release line, distinct from the class-B service version. The AWS-only pins are `aws-load-balancer-controller`, `karpenter` and `karpenter-al2023-ami`, the dated node-image alias.
- data: `forgejo` (bundled deploy-repo fallback, k8s-only). `postgresql` is no chart or image. It records the PostgreSQL major the AWS toolbox installs psql at.
- the DocumentDB store, dfe-hyperdx's metadata on k8s (dfe-docker runs DocumentDB Local, `services.documentdb-local`, class E below):
  - The operator is the OCI chart `oci://ghcr.io/documentdb/documentdb-operator`, in `argocd/appsets/layer1-addons.yaml`. It is pinned by `operators.documentdb-operator` and by digest in `services-digests.documentdb-operator`. Its chart bundles CloudNativePG and installs it into `cnpg-system`. The operator, sidecar injector and CloudNativePG images are set in the tag overrides from `services.documentdb-operator-image`, `services.documentdb-sidecar` and `services.cloudnative-pg`, each with a `services-digests.*` entry.
  - `helm/charts/documentdb` renders the DocumentDB CR, whose values name the extension, gateway and PostgreSQL images tag@sha256. They come from `services.documentdb`, `services.documentdb-gateway` and `services.documentdb-postgres`, each with a `services-digests.*` entry.
  - `check_versions_drift.py` reads every one of these pins. <!-- docs-gate: allow process -- 2.2.1-rc.17 is a published stack tag --> Their versions.yaml keys exist from the stack cut after 2.2.1-rc.17. An older stack has none, and its check is noted as pending rather than compared (`PENDING_MIRRORS`).

## Class D - third-party plain image, BOTH paths

OUR chart sets the image via values from the SSoT, and docker sets the same upstream image. One number, same image ref both sides.

**Kafbat (Kafka UI)**

- SSoT: `services.kafbat` (tag@sha256). k8s: `helm/charts/kafbat` `image.tag`. docker: `KAFBAT_VERSION` -> `ghcr.io/kafbat/kafka-ui`. ALIGNED.

**OpenTelemetry Collector**

- SSoT: `services.otel-collector` (tag@sha256). k8s: `helm/charts/otel-collector` image tag, digest and `appVersion`. docker: `DFE_OTEL_COLLECTOR_VERSION` -> `otel/opentelemetry-collector-contrib`. ALIGNED.

## Class E - third-party plain image, docker-ONLY

**DocumentDB Local (dfe-hyperdx's metadata, docker)**

- SSoT: `services.documentdb-local`. docker: `HYPERDX_DOCUMENTDB_VERSION` -> `ghcr.io/documentdb/documentdb/documentdb-local`, the single-container DocumentDB build.
- No k8s cascade: k8s runs the DocumentDB store (class C above).

**Envoy (dfe-proxy)**

- SSoT: `services.envoy-proxy` (tag@sha256). docker: `DFE_PROXY_VERSION` -> `envoyproxy/envoy`. The compose stack's entrypoint, fronting dfe-ui and dfe-engine on one origin.
- Docker-ONLY despite the name. k8s runs Envoy too, but installs it via envoy-gateway (`operators.envoy-gateway`), which has a proxy image of its OWN. So there's no cascade from this pin, and the two versions move independently.
- It replaced nginx (dfe-docker#8). OSS nginx has no free inbound OIDC, and Envoy's oauth2/jwt_authn filters are Apache-2.0 and are where an external OIDC issuer plugs in.
- Pin the UBUNTU-based `vX.Y.Z` tag, not `distroless-*`. dfe-docker's compose healthcheck drives the admin `/ready` over bash's `/dev/tcp`, and distroless ships no shell. Envoy publishes no alpine variant and no LTS line. It supports the newest four minors, so track the newest.
- A compose image whose var is a hard-fail `${...:?}` must have an SSoT entry. Renaming the image without renaming its entry renders a valid tag@digest for the wrong repository.

## Rendering contract (what dfe-stack render must emit)

- `render --target docker`: the `.env` fragment. It writes every published class-A DFE app as `DFE_<N>_VERSION=tag@digest`, plus every class-B/D/E third-party as `<SVC>_VERSION=tag@digest`. The names are dfe-docker's exact `.env` var names (the right column above). It excludes unpublished apps and PENDING content, loudly.
- `render --target k8s`: the certified stack manifest. It lists every app image, content tag and bootstrap, operator, service and provider pin. `resolve --pins <path> --emit-values` is the separate step that writes per-service Helm `image.tag` and `image.digest` overrides.
- The loop-closer is `check_versions_drift.py`. It asserts each OUR-chart templated image tag equals the SSoT logical version, so a chart can't drift from the manifest. It covers class A, class B (CH server and keeper, kafka `kafka.version`), class D (kafbat, otel-collector) and the DocumentDB store. `dfe-stack verify` is a separate check that compares every pinned image and thin-chart digest with GHCR.

## Renovate and the operator ceilings

This repo extends `github>hyperi-io/renovate-config`. `renovate.json` adds custom managers scoped to the stack under development, and `gitIgnoredAuthors` for the propagate workflow's commits.

The preset bounds the operator-coupled versions with `allowedVersions` rules, keyed by PACKAGE. The bounds themselves live in the preset:

| Pin | Coupled to |
|---|---|
| `services.clickhouse-version` | the ClickHouse LTS line |
| `services.kafka-version` | the pinned strimzi's supported set |
| `services.redpanda-version` | the pinned redpanda-operator's tested pairing |

They're CONSTRAINED, not disabled. Patches within the line still flow, so gated doesn't mean unwatched. Gating by package rather than by file is the point. Gating `versions.yaml` alone left the same image pinned in a compose file, a CI script or a chart values file wide open (dfe-infra#32, dfe-engine#117 and dfe-loader#94).

Widen a bound only in lockstep with its operator, and re-run `dfe-stack compat-check --strict`.
