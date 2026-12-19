# dfe-infra

Deploys the Data Fusion Engine telemetry platform on your Kubernetes, on-premises or in the cloud. One release pins every chart, operator and image, tested together.

[![Helm Lint](https://github.com/hyperi-io/dfe-infra/actions/workflows/helm-lint.yml/badge.svg)](https://github.com/hyperi-io/dfe-infra/actions/workflows/helm-lint.yml)
[![Stack Release](https://github.com/hyperi-io/dfe-infra/actions/workflows/release.yml/badge.svg)](https://github.com/hyperi-io/dfe-infra/actions/workflows/release.yml)
[![License](https://img.shields.io/badge/license-BUSL--1.1-blue)](LICENSE)

## What it does

- Pins each release's charts, operators and image digests, signed for air-gapped mirrors ([stack versioning](docs/deployment/stack-versioning.md)).
- Installs cert-manager, External Secrets and Argo CD, or adopts healthy ones ([deployment guides](docs/deployment/README.md)).
- Deploys and wires ClickHouse, Kafka, the console's document store and Envoy Gateway ([architecture](docs/architecture.md#components)).
- Can use managed Kafka on AWS or your ClickHouse Cloud instead of in-cluster ([managed backends](docs/deployment/managed-backends.md)).
- Builds the AWS network, EKS cluster and optional managed Kafka with OpenTofu ([AWS guide](docs/deployment/aws.md)).
- Runs a deploy, test and teardown cycle on a cluster or local kind ([testing cycle](docs/testing-cycle.md)).

dfe-infra deploys the backing services and the apps. dfe-engine, the control plane, decides what the apps do and writes that to git. A deployment's values live in its private deploy repo.

## Quick start

You need a Kubernetes cluster at a version in the `platform.kubernetes` range `versions.yaml` gives, with `kubectl` pointed at it, plus `helm`, `openssl` and Python 3. Read the [on-premises prerequisites](docs/deployment/on-prem.md#before-you-start) first. The storage choice locks at the first deploy, and on a shared cluster you pick which nodes DFE takes. Each stack version is a release tag of this repo, and this takes the newest release:

```bash
STACK=$(curl -fsSL https://api.github.com/repos/hyperi-io/dfe-infra/releases/latest | python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')
git clone --branch "${STACK:?no release tag found}" https://github.com/hyperi-io/dfe-infra && cd dfe-infra
(umask 077 && cp bootstrap/local.env.example bootstrap/local.env)
```

Edit `bootstrap/local.env` before going on: `DFE_DOMAIN`, the domain every hostname sits under, and `DFE_REPO_URL`, the git repository Argo CD reads the charts from (this one, or your copy of it). Then:

```bash
python3 scripts/dfe-ops preflight --mode single --env-file bootstrap/local.env
python3 scripts/dfe-ops stack-deploy --stack "$STACK" --mode single \
  --target-revision "$STACK" --env-file bootstrap/local.env
```

The preflight is read-only and says whether the cluster is fit for the tier. `stack-deploy` installs or adopts the base, then hands over to Argo CD. The published site has the full walk-through, AWS and the one-host Docker install at <https://dfe.docs.hyperi.io/quickstart/>.

## Configuration

The cluster secret's `dfe.hyperi.io/profile` picks the tier: `slim`, `single` or `scale`. Values merge from the chart defaults through the cloud and profile files to the deploy repo's overlays, so you override single dials and never templates. The cascade and the per-target guides are in the [deployment docs](docs/deployment/README.md).

## Documentation

- The [deployment guides](docs/deployment/README.md) cover on-premises, RKE2 and AWS, upgrades and storage.
- The [architecture](docs/architecture.md) page shows where this repo ends and dfe-engine takes over.
- The [testing cycle](docs/testing-cycle.md) shows how a stack is deployed and tested on a cluster.
- The [threat model](docs/threat-model.md) says what is exposed to whom.
- Every page is in the [docs index](docs/README.md).

The suite's published docs are at <https://dfe.docs.hyperi.io>, and this repository's pages at <https://dfe.docs.hyperi.io/dfe-infra/>.

## Help and contributing

How to work in this repo, the commands that test a change and what tends to bite are in [CONTRIBUTING.md](CONTRIBUTING.md). A question that is not a bug goes in a new issue.

Open bugs are listed for [this repo](https://github.com/hyperi-io/dfe-infra/issues?q=is%3Aopen+is%3Aissue+type%3ABug+-label%3Abacklog+-label%3Anext-minor) and the [whole DFE suite](https://github.com/search?type=issues&q=is%3Aopen+is%3Aissue+type%3ABug+-label%3Abacklog+-label%3Anext-minor+repo%3Ahyperi-io%2Fdfe-infra+repo%3Ahyperi-io%2Fdfe-docker+repo%3Ahyperi-io%2Fdfe-deploy+repo%3Ahyperi-io%2Fdfe-engine+repo%3Ahyperi-io%2Fdfe-loader+repo%3Ahyperi-io%2Fdfe-receiver+repo%3Ahyperi-io%2Fdfe-fetcher+repo%3Ahyperi-io%2Fdfe-archiver+repo%3Ahyperi-io%2Fdfe-transform-vrl+repo%3Ahyperi-io%2Fdfe-transform-vector+repo%3Ahyperi-io%2Fdfe-transform-elastic+repo%3Ahyperi-io%2Fdfe-ui+repo%3Ahyperi-io%2Fdfe-hyperdx+repo%3Ahyperi-io%2Fscalo-rs+repo%3Ahyperi-io%2Fscalo-py+repo%3Ahyperi-io%2Flogreducer+repo%3Ahyperi-io%2Fdfe-schemas+repo%3Ahyperi-io%2Fvector-vrl+repo%3Ahyperi-io%2Fculvert+repo%3Ahyperi-io%2Fdfe-clickhouse-rs+repo%3Ahyperi-io%2Ffactbook-rs).

BUSL-1.1, see [LICENSE](LICENSE).

---

dfe...infra...Ali
