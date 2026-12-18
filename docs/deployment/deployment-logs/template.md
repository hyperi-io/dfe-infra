# Deployment Log: {environment} -- {date}

<!-- doc-age: history -->

## Environment

The target and the stack it runs:

| Field | Value |
|---|---|
| Target | {cluster description} |
| Cloud | local, aws, gcp or azure |
| Domain | {domain} |
| versions.yaml | {git sha} |

## OpenTofu

The deploy command and what it made:

| Field | Value |
|---|---|
| Command | `deploy.sh --cloud {cloud}` |
| Resources created | {count} |
| Issues | {none, or describe} |

## Bootstrap

How long bootstrap took and what went wrong:

| Field | Value |
|---|---|
| Duration | {time} |
| Issues | {none, or describe} |

## Argo CD sync

Status and notes for each sync wave. The wave 1-3 operators include DocumentDB and its CloudNativePG:

| Wave | Components | Status | Notes |
| --- | --- | --- | --- |
| bootstrap | cert-manager, ESO, Argo CD, AppProjects | ? | ? |
| 1-3 | Karpenter, network policies, Envoy config, KEDA, operators | ? | ? |
| 4 | Kafka, ClickHouse, DocumentDB, deploy-repo Forgejo | ? | ? |
| 5 | dfe-engine | ? | ? |
| 6 | OTel collector, Kafbat, links | ? | ? |
| 7 | DFE apps, dfe-hyperdx | ? | ? |

## Smoke Tests

Result and notes for each smoke test:

| Test | Result | Notes |
| --- | --- | --- |
| Readiness gate | ? | ? |
| CORE e2e | ? | ? |
| Layer 1 | ? | ? |
| Layer 2 data platform | ? | ? |
| Auth & ingress | ? | ? |
| HyperDX auth, data and embed | ? | ? |
| Forgejo to Argo webhook | ? | ? |
| Transform file sets | ? | ? |
| KEDA | ? | ? |
| KEDA scale proof | ? | ? |

## Issues Found + Fixes

1. {issue} -> {fix} ({commit sha})

## Images Pending

- [ ] {service}: image missing from the registry
