---
sidebar_position: 1
---

# ClickHouse

ClickHouse is where DFE stores every event. This page covers which ClickHouse to run, what an existing one must provide, and how we deploy it on-prem.

Which ClickHouse is a per-deployment choice, `clickhouse.mode` in the `clickhouse-cluster` chart: one we deploy on your cluster, or one you run, on your servers or from a cloud provider. An existing ClickHouse must meet the version floor below and provide everything in [What a self-hosted server provides](#what-a-self-hosted-server-provides). On-prem we deploy the official operator with the `cached-object` storage model wherever an S3-compatible store exists, our nearest equivalent of ClickHouse Cloud's storage, so on-prem and cloud deployments share one model.

## Which ClickHouse to run

Each supported target is a `clickhouse.mode` in the `clickhouse-cluster` chart.

| Target | Mode | Status |
| --- | --- | --- |
| Official ClickHouse operator | `cluster` | Public default, scale tier |
| ClickHouse Cloud or any BYO endpoint | `external` | Public default, managed |
| Standalone server | `single` | Small and test tiers |
| HyperI internal operator and CH fork | - | Retired |
| Altinity operator | - | Not tested |

- `cluster` deploys a ClickHouseCluster CR (clickhouse.com CRDs) with a DFE-owned Keeper and ReplicatedMergeTree.
- `external` deploys nothing and connects to the supplied endpoint.
- `single` is a plain StatefulSet with no operator and Keeper embedded: a cluster of one.
- The retired private-cloud pairing has a path off it in [Migrating from DFE/XDR 2.1.x and earlier](migrating-from-2.1.md).
- Nothing in this stack has run under the Altinity operator, and its CRDs, defaults and upgrade behaviour differ from the official operator's.

An external ClickHouse must run 24.10 or later. The collector's `otel_writer` grant uses a table wildcard (`INSERT ON dfe.otel_*`) that an older server rejects, so the collector can't insert.

## What a self-hosted server provides

This is the checklist for a ClickHouse you run, whether under the Altinity operator or on bare servers.

dfe-engine creates every table as an argumentless `Replicated*` engine inside a Replicated database. So it rejects a self-hosted server that lacks Keeper, the `{cluster}`, `{shard}` and `{replica}` macros, or a `remote_servers` cluster the `{cluster}` macro names. On a cluster of more than one server its SQL users and roles must live in Keeper as well, as the first writable `user_directories` entry. Both modes this chart deploys provide all of it:

| Part | `mode: cluster` | `mode: single` |
| --- | --- | --- |
| Keeper | The CR's `KeeperCluster` | Embedded, on loopback 9181 |
| Keeper identity | Minted by the operator | The `dfe-clickhouse-keeper-identity` Secret |
| Cluster macro | Written by the operator | `config.d/dfe-replication.xml` |
| `{cluster}` | `default`, every replica | `dfe`, the one server |
| Access storage | The operator's base config | `dfe-replication.xml` |

Both modes list `users_xml` then `replicated` under `user_directories`, and in single mode `dfe-replication.xml` replaces the image's list rather than adding to it. An appended `<replicated>` sits behind `local_directory`, which then takes every `CREATE ROLE`. Keeper's log and snapshots live on the data PVC beside the tables, so the two are never lost apart. The Keeper identity is generated once and never rotated, because the server can read the znodes created under it and no others. Under another value the server exits with code 231 at start. Rationale and the reference config: [dfe-schemas `docs/clickhouse-platform.md`](https://github.com/hyperi-io/dfe-schemas/blob/main/docs/clickhouse-platform.md).

In single mode `config.d/dfe-listen.xml` replaces the image's `docker_related_config.xml`. Keeper, raft and interserver bind loopback so no other pod reaches them, and 8123, 9000, 8443 and 9440 listen on the pod's address. With TLS on, `clickhouse.tls.required` moves 8123 and 9000 to loopback. The client listeners listen on IPv4 alone, where the image's file listened on IPv6 as well, so single mode fails its probes on an IPv6-only cluster. With `tcp_port` removed, the replica has `is_local` 0 in `system.clusters`. A hand-run `clusterAllReplicas('dfe', ...)`, which DFE never issues, then dials the server as `default` and fails with `AUTHENTICATION_FAILED`.

## History and rationale

Until ClickHouse published an operator, the Kubernetes options were the Altinity operator or building your own. Earlier DFE releases ran HyperI's: an internal operator and a ClickHouse fork on private-cloud deployments, because the Vector-based loader needed the fork's SSD cache in front of bulk storage. The Rust dfe-loader resolved that, which let both go. The official operator plus the `cached-object` model is the supported path.

The decision record is `versions.yaml`, `operators.clickhouse-operator`: greenfield stack, single-shard topology, DFE owns its DDL, safe Keeper consensus, and ClickHouse partner support. None of that needed Altinity's extra machinery.

## Storage model: `local`, `cached-object` or `tiered-block`

> **Coming from Splunk or Elastic?** The TTL on each table sets retention here, and the storage model sets where parts sit while they wait. The storage policy is server-wide, so the engine's DDL needs no per-table `storage_policy` and queries use the same table and SQL across both tiers.

> **Coming from a lakehouse?** You'd partition by date and let a bucket lifecycle rule expire the old files. Here the table's TTL removes rows past retention inside ClickHouse, and the storage model decides whether parts wait on local disk or in object storage. More in [coming from a lakehouse](../../docs-site/content-root/coming-from-lakehouse.md#doing-it-the-dfe-way).

`clickhouse.storageModel` is a separate axis from `clickhouse.mode` and is fixed for the life of the deployment. It ships as `auto` and is derived: `cached-object` when `clickhouse.objectStore.endpoint` is supplied, `local` otherwise, where the PVC is the capacity ceiling. An empty value means the same, and a model written here overrides the derivation. `tiered-block` is never derived and is reached only by setting it. Models are named `<family>-<bulk>`: the family says whether parts MOVE to the bulk store or are COPIED to it, and the bulk half says what that store is. Every combination and its evidence: [storage.md](storage.md).

`cached-object` puts an `s3_cached` policy over an object-store disk, with a local read-through cache in front of it. What the chart renders, the credentials, the AWS bucket and the cache placement are in [clickhouse-object-store.md](clickhouse-object-store.md).

`tiered-block` needs no object store at all. It claims a second, cheaper volume and replaces the default storage policy with a ranked one, so new parts land on the fast volume and the oldest are demoted once free space there falls below `clickhouse.tieredBlock.moveFactor`. Data MOVES rather than being copied, so both volumes must be durable. Full surface, the naming trap that inverts the tiers, and the demotion test evidence: [clickhouse-tiering.md](clickhouse-tiering.md).

Changing the model on a live deployment strands every part written. So the engine holds `clickhouse.storageModel`, `clickhouse.objectStore.*` and `clickhouse.tieredBlock.*` as protected vars and rejects the edit.

## Placement and identity

`clickhouse.podSpread` spreads each shard's replicas, and separately the keepers, across nodes with `maxSkew: 1` on `kubernetes.io/hostname`. It is `DoNotSchedule`, so a replica stays Pending rather than land on a node holding more of its shard than the emptiest eligible node. A one-node cluster is one domain and schedules every replica. Nodes a pod doesn't tolerate still count as domains, because Kubernetes defaults `nodeTaintsPolicy` to `Ignore`. `scripts/tests/test_clickhouse_replica_spread.py` pins the selectors, which match the labels the operator writes.

`nodeScheduling.tolerations` tolerates the `clickhouse` and `keeper` pool taints and does nothing where no node has them. An overlay's list replaces the chart's, because Helm replaces a list rather than merging it. `nodeScheduling.dedicatedPools` makes a pool required: servers on `clickhouse`, Keeper on `keeper`. `layer2-data` fills it from the tainted pools on the cluster secret, and an `instance-store` cache always requires the `clickhouse` pool for its NVMe.

The server pods run as `dfe-clickhouse` and Keeper as `dfe-keeper`, never the release namespace's default account. On AWS the Pod Identity role binds the server account alone, so its name must equal the module variable `clickhouse_object_store_service_account` (`scripts/tests/test_pod_identity_accounts.py` pins it). Keeper never calls S3 and has no association, but a later grant aimed at `default` would otherwise reach it. Neither account mounts a token, because the server calls S3 and Keeper and never the Kubernetes API.

The deploy layer owns one credential, the `default` user's password. ESO generates it in-cluster and copies it into `appNamespace`, which is where dfe-engine reads it to create every other user, and into each of `extraCredentialNamespaces`. Only `default` takes its password from a Secret (`defaultUserPassword`). Any other user needs it inline in the CR. `clickhouse.tls.ca.extraNamespaces` get the CA copy and never the admin credential, so a client outside the app namespace, the OTel collector, can verify the server without being able to log in as `default`.

## Server settings

Both modes have these:

- Tenant isolation: `custom_settings_prefixes` allows `SQL_`, because the per-`_org_id` RESTRICTIVE row policy reads `getSetting('SQL_current_tenant_id')`, pinned on each tenant's user by dfe-engine. A server refusing the prefix silently applies no tenant scoping. Cluster mode also allows `custom_`: the operator injects `custom_operator_reload_revision` into its profile, and without the prefix the server fails to load its users with `CANNOT_LOAD_CONFIG`. The `system` and `information_schema` databases are deny-by-default, and dfe-engine grants back only what the embedded `dfe-hyperdx` reads (dfe-engine `src/dfe_engine/governance/ch/models.py`, `TENANT_SYSTEM_TABLES`).
- Async inserts: the `default` profile sets `async_insert` and `wait_for_async_insert` to 1 for every writer, because async insert has no table-level form. Both match ClickHouse's defaults and are written out so a `compatibility` setting or a later re-default can't move them. `wait_for_async_insert: 0` is rejected at render: dfe-loader commits its Kafka offset on the ack, so the rows would be lost with no error. The flush size and timeout stay on ClickHouse's adaptive defaults.
- Server log: `clickhouse.serverLog` sets `level` (`trace` to `fatal`), `size` and `count` for the log and its `err.log`, so the disk bound is `2 x (count + 1) x size`, 400M per replica as shipped. Unset, cluster mode takes the operator's trace level with 50 files of 1000M on the data PVC and prints the same trace to stdout, which the OTel collector ships into `otel_logs`. Single mode takes the image's trace level with 10 files of 1000M on the node's disk.

Cluster mode alone has a server profile, because single mode runs no operator. `clickhouse.serverProfile` goes in through the operator CR. Concurrent query threads are capped at 2 per core of the replica's CPU request, where the default 0 is unbounded and hunts, engine queries and merges share a node. `max_server_memory_usage_to_ram_ratio` is 0.8, since 0.9 of a cgroup limit ends in an OOMKill rather than a `MEMORY_LIMIT_EXCEEDED`. The merge pool is the larger of 16 and 2 threads per requested core, so a 24-core node merges with 48 threads. `parts_to_delay_insert`, `parts_to_throw_insert` and `max_parts_in_total` are left alone, because raising them hides a partition-key fault. `max_server_memory_usage` is derived from the cgroup limit by ClickHouse.

## Where the pieces live

- Chart: `helm/charts/clickhouse-cluster` (modes above, with a Keeper ensemble for cluster mode and Keeper embedded in the server for single mode).
- The storage matrix across both data stores: [storage.md](storage.md). SSD tiering over a bulk volume, opt-in per deployment: [clickhouse-tiering.md](clickhouse-tiering.md). The object store and its cache: [clickhouse-object-store.md](clickhouse-object-store.md).
- Retention and disk sizing: [clickhouse-retention.md](clickhouse-retention.md). Keeper settings and network access in cluster mode: [clickhouse-keeper.md](clickhouse-keeper.md).
- Keeper, macros, cluster and access storage per mode: `scripts/tests/test_clickhouse_replication.py`.
- Storage-model assertions: `scripts/tests/test_storage_model.py`.
- Server log bounds and system log TTLs: `scripts/tests/test_clickhouse_server_log.py`.
- Operator install: `argocd/appsets/layer-scale.yaml` (wave 3, scale tier alone, since single mode needs no operator).
- Version pins and the operator decision record: `versions.yaml` (`operators.clickhouse-operator`, `services.clickhouse-version`).
