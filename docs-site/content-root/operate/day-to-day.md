---
sidebar_position: 6
sidebar_label: Day to day
---

# Day to day and troubleshooting

Start with the target you run.

- Docker Compose: [operating the stack](../dfe-docker/operating.md) covers exposure, resource limits, secrets and what survives `make clean`. When it breaks, start at [troubleshooting](../dfe-docker/troubleshooting.md).
- Kubernetes: run it with [upgrades](../dfe-infra/deployment/upgrades.md) and [autoscaling](../dfe-infra/autoscaling.md). When it breaks, [the troubleshooting toolbox](../dfe-infra/deployment/toolbox.md) is an opt-in shell inside the cluster's network.
- AWS: run it with [DFE on AWS, operations](../dfe-infra/deployment/aws-operations.md). When it breaks, the same toolbox runs on an on-demand bastion.

## When events are accepted and nothing lands

The ingest edge returns 2xx once it has accepted an event, which says nothing about ClickHouse. [Events are accepted but nothing lands](../dfe-docker/troubleshooting.md#events-are-accepted-but-nothing-lands) walks the order to check on Compose: the loader's readiness, the table, the topic, then the dead letters. The loader's own page covers [its subcommands, metrics and dead-letter queue](../dfe-loader/operations.md).

## Where the logs are

On Compose with self-monitoring on, `docker compose logs dfe-loader` fails with "configured logging driver does not support reading logs". The lines are in ClickHouse. Search the `otel_logs` source in the console, or query `dfe.otel_logs` by `ServiceName`. Kubernetes ships stdout to the same table through the collector's daemonset.

## Passwords

Reset the `admin` and `breakglass` passwords in the console, under Settings, Account Management, Security accounts. [Users and OIDC](users-and-oidc.md) says where the first logins are.
