<!--
  Project:      dfe-infra
  File:         docs/clickhouse-identity.md
  Purpose:      The ClickHouse identity set every DFE deployment gets, and which
                layer creates each part.
  License:      BUSL-1.1
  Copyright:    (c) 2026 HYPERI PTY LIMITED
-->

# ClickHouse identity

The deploy layer creates ONE credential, and supplies one password per app. dfe-engine creates every user, role, grant, quota and row policy.

> **Coming from Splunk or Elastic?** You set access per index or role in the search layer. DFE doesn't. dfe-engine creates ClickHouse users, roles, grants, quotas and row policies from your IdP groups, and ClickHouse enforces them. dfe-ui, dfe-hyperdx and plain SQL all read the same tables, so the database is the one place every path passes through. A group's read access, its `_org_id` fence and its query quota are defined once, and a client that skips the UI doesn't skip the fence.

> **Coming from a lakehouse?** A warehouse usually splits customers with a secure view or a row access policy per tenant. DFE keeps every tenant in one table. dfe-engine puts a restrictive `_org_id` row policy on every table that has the column, returns nothing from the rest to an org's user, and pins that user to the org's tenant ids. A new customer is a new org and no new SQL. More in [coming from a lakehouse](../docs-site/content-root/coming-from-lakehouse.md#doing-it-the-dfe-way).

Why split it this way? The first admin account has to come from outside the deployment because nothing inside has the rights to make it. Every user, role and grant after that is plain SQL. The engine runs the same SQL on k8s, docker and a local checkout. Doing it in the deploy layer would mean writing it three times (Helm, Compose and the local setup). And `users.xml` can't express a `GRANT`, a role, a quota or a row policy anyway.

The one credential is `default`, with a password, on every target.

| target | mechanism |
|---|---|
| k8s cluster | operator `spec.settings.defaultUserPassword`, secret-backed |
| k8s single | `CLICKHOUSE_USER` + `CLICKHOUSE_PASSWORD` on the StatefulSet |
| docker | `CLICKHOUSE_USER` + `CLICKHOUSE_PASSWORD` on the container |

`default` and not a nicer name, because it's the one account the ClickHouse operator can password from a Secret. Any other name has to put its password inline in the `ClickHouseCluster` CR, which commits a credential to git.

This account exists for dfe-engine to create every other identity with, and to break glass. dfe-engine is the one workload that connects as it. Every app connects as a user of its own, below.

## The supplied passwords

Each app runs in a separate pod and can't read the engine's secrets store, so its password comes from the deploy layer. The engine creates the user, adopts the supplied password from `DFE_ENGINE_CLICKHOUSE_<ROLE>_PASSWORD`, and re-asserts it on every reconcile. The app connects with the same value.

| app | user | engine reads | k8s Secret | dfe-docker `.env` |
|---|---|---|---|---|
| hunt runner | `dfe_hunt_runner` | `DFE_ENGINE_CLICKHOUSE_HUNT_RUNNER_PASSWORD` | `hunt-runner-clickhouse` (`huntRunner.clickhouse`) | `DFE_HUNT_RUNNER_CLICKHOUSE_PASSWORD` |
| dfe-loader | `dfe_loader` | `DFE_ENGINE_CLICKHOUSE_LOADER_PASSWORD` | `loader-clickhouse` | `DFE_LOADER_CLICKHOUSE_PASSWORD` |
| keda shim, platform dfe-hyperdx connection | `dfe_query_reader` | `DFE_ENGINE_CLICKHOUSE_QUERY_READER_PASSWORD` | `query-reader-clickhouse` | `DFE_QUERY_READER_CLICKHOUSE_PASSWORD` |
| OTel collector | `dfe_otel_writer` | `DFE_ENGINE_CLICKHOUSE_OTEL_WRITER_PASSWORD` | `otel-writer-clickhouse` | `DFE_OTEL_WRITER_CLICKHOUSE_PASSWORD` |

The collector's Secret is copied into its own namespace. On k8s dfe-extras mints each Secret once beside the engine, with ESO's Password generator, from `clickhouse.serviceUsers` in `argocd/values/common.yaml` (the hunt runner's from `huntRunner.clickhouse`). They render with the engine, a wave before every app that reads one. `passwordSecretCreate: false` on an entry hands the Secret to the deployment under the same name and key, and mints nothing. On docker `make init` mints each into `.env`.

dfe-hyperdx never holds the admin password and is given no ClickHouse password on k8s or docker. Under `oidc-proxy` the engine hands each team the connection it reads as, and the platform team's is `dfe_query_reader`.

The hunt runner's worker runs `INSERT ... SELECT` built from rule text, so its user is the identity a crafted rule runs as: no `url()`, `s3()`, `remote()` or `file()`, and no DDL.

Each app needs an engine whose contract names its password and a dfe-schemas role catalogue that mints `otel_writer` (1.2.0 or later). On an older pair the user never exists and the app can't connect. The apps and the keda shim wait for the engine to answer ready, and the engine reconciles its service users before it does.

The collector's gateway waits as well, on busybox's `wget`, because the collector image has no shell. It reads the logs table's columns once, at start, so a gateway that started before its user existed would write every log row without `EventName` until the pod restarted.

## The always-deployed set

dfe-engine seeds these on every deployment from dfe-schemas `roles/clickhouse.yaml`. Seeding is non-destructive and operators can edit them. A service role takes the name `dfe_<name>_role`, plus `dfe_<name>_profile` when its catalogue entry sets settings. Quota tiers take a role, a profile and a quota, below.

- `dfe_loader`: a user, `dfe_loader_role` and `dfe_loader_profile`, used by dfe-loader. It holds `INSERT ON dfe.*`, `SELECT ON system.columns` and `system.tables`, and the async-insert settings.
- `dfe_query_reader`: a user, `dfe_query_reader_role` and a profile, used by the platform team's dfe-hyperdx connection, the engine's parameterised views and the keda shim. It holds `SELECT ON dfe.*` plus `system` introspection, with `readonly=2`.
- `dfe_hunt_runner`: a user and `dfe_hunt_runner_role`, used by hunt-runner. It holds `SELECT` and `INSERT ON dfe.*`, and `SELECT ON system.replicas` to read how far behind each replica is.
- `dfe_otel_writer`: a user and `dfe_otel_writer_role`, used by the OTel collector's gateway. It holds `INSERT ON dfe.otel_*`, `SELECT ON dfe.otel_traces`, `SELECT ON system.metrics`, `system.events` and `system.parts`, and `SHOW TABLES ON dfe.*` and `system.*`.
- `dfe_otel_reader_role`: a role alone, for admin and infra-admin group users. It holds `SELECT ON dfe.*`.
- `dfe_tenant_role`: a role and a row policy, for org-bound OIDC users. It holds `SELECT` fenced by `_org_id`.
- `dfe_org_<org>`: one user per org, for `org_viewer` users. It pins one org's `_org_id`.

A role with `mint_user` set in the dfe-schemas catalogue gets a user as well. The engine mints its secret through the scalo secrets backend unless the deploy layer supplies the password. The rest are granted to an identity that exists. The service users are reconciled whether or not tenant isolation is on.

The reader needs `readonly=2` because dfe-hyperdx sends `date_time_output_format` with every query, and `readonly=1` rejects the whole request. `allow_ddl=0` still bars DDL.

The writer's `SELECT ON dfe.otel_traces` is there because ClickHouse runs a materialised view's query as the user whose insert fired it, and `otel_traces_trace_id_ts_mv` (a dfe-schemas table, `tables/otel/traces_trace_id_ts.yaml`) reads `otel_traces`. Without it every traces batch fails with code 497. Its `SHOW TABLES` reads no rows. `system.parts` lists the tables a user can see and no others, and the collector reports every table's size.

Each of these privileges is wider than the app's queries need, and stays.

| Who | Holds | Why |
|---|---|---|
| keda shim | the all-orgs reader, with `system.query_log`, `text_log` and `processes` | it shares the platform reader's role, and no caller sends it SQL: it runs its catalogued queries with identifier-checked binds |
| OTel collector | `otel_traces` rows, and every `dfe` and `system` table's DDL through `SHOW TABLES` | the traces view needs the rows, the size report needs the tables listed, and no source table's rows are readable |
| dfe-loader | `INSERT ON dfe.*` | a source's table is created with the source, and the loader has no listener an outsider reaches |
| OTel collector | `INSERT ON dfe.otel_*` | a source table is named for its source, and a source name cannot hold `_` (dfe-engine `src/dfe_engine/source/models.py`) |

## Quotas ride the tiers

Each tier reconciles to a ClickHouse settings profile, a quota and a role.

| object | name |
|---|---|
| role | `dfe_<tier>_role` |
| settings profile | `dfe_<tier>_profile` |
| quota | `dfe_<tier>_quota` |

Two families ship seeded and the set is extensible: `analyst` tiers for people, `hunt` tiers for scheduled work. Each family has one default, applied to any group that names no tier. A quota has an interval plus per-interval maxima.

The engine hardcodes no tier list. The reconciler applies whatever tiers the governance config holds, so a deployment can add its own.

## Where each part is defined

Each row says which repo defines a part, and where it applies.

| Concern | Home | Applies on |
| --- | --- | --- |
| The one credential | dfe-infra chart values, dfe-docker `.env` | That repo's target |
| Each app's password | `clickhouse.serviceUsers`, `huntRunner.clickhouse`, `.env` | That repo's target |
| Service roles | `governance/ch/service-roles` (engine) | Every target |
| Quota tiers | `governance/ch/tiers` (engine) | Every target |
| Group to tier or org | Engine governance | Every target |

Don't declare a user in the `ClickHouseCluster` CR. A user there needs an authentication method inline or ClickHouse rejects `users.yaml` outright and every server crashloops (`CANNOT_LOAD_CONFIG`), and the result would apply on k8s alone.

[ci-maintenance-design.md](ci-maintenance-design.md) covers how dfe-infra and dfe-docker share facts.
