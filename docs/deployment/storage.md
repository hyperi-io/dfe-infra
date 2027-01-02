# Storage: the deploy-time matrix

Where DFE's data physically lives isn't one choice but several independent ones. Look up the service, deployment mode and storage model below. Each combination lists its status and its evidence.

**The storage model is fixed at the first deploy.** Changing it on a live deployment means recreating resources and migrating data. Choose before you deploy ([why, and what enforces it](#locked-at-first-deploy)).

See [clickhouse.md](clickhouse.md) for the target matrix and [kafka/README.md](kafka/README.md) for the broker defaults.

## Locked at first deploy

Two mechanisms hold it. The ClickHouse operator takes no new disk on an existing `ClickHouseCluster`, so a model that adds a volume claim can't be reached later. And `volumeClaimTemplates` are immutable, so a size or class change needs the StatefulSet recreated ([the steps for a size](#growing-a-single-node-volume)). `local-path` can't resize at all.

dfe-engine enforces it. It seeds a `storage-layout` policy holding `clickhouse.mode`, `clickhouse.storageModel`, `clickhouse.objectStore.*`, `clickhouse.tieredBlock.*`, `clickhouse.storage.size`, `clickhouse.storage.storageClass` and the six matching `kafka.*` patterns (`kafka.tieredObject.*` in place of `tieredBlock.*`) as protected vars. The API rejects a post-deploy edit and names the pattern that blocked it. A holder of `helmvars:override` can still make a deliberate exception, and a direct git commit still gets through. The policy governs API writes alone.

The API also reports what syncing a write would do, and the verdict differs by service. Writing `kafka.storageModel` is a `roll`, because Strimzi reconciles `tieredStorage` onto the running CR. `clickhouse.storageModel` is a `recreate`.

Some names in the rendered output aren't labels. They're what the running server resolves its data through. Renaming one means a rebuild and a restore, so they stay fixed while the values vocabulary changes.

| Identifier | Why |
| --- | --- |
| Disks `s3_object` and `s3_object_cache`, policy `s3_cached` | ClickHouse rejects a policy change that drops a loaded volume name, and every existing table resolved through `merge_tree.storage_policy` |
| Policy `default`, volume `default`, the cold volume name | The same rejection, and the cold name is the PVC template name too, which is immutable in the operator claim template and a StatefulSet |
| Mount path `/var/lib/clickhouse/disks/<name>` | Changing it strands the metadata the disk points at |
| Credential paths `<project>/<env>/clickhouse/s3` and `<project>/<env>/kafka/tiered` | A deployment that seeded there and never set `remoteKey` would lose its credential |
| Secret names `dfe-clickhouse-s3`, `dfe-kafka-tiered` | Moving them orphans the materialised Secret and rolls every pod that reads it |

### Growing a single-node volume

A new `kafka.storage.size` or `clickhouse.storage.size` stops that Application's sync until the StatefulSet is recreated, and the running pod isn't touched. Grow the claim first, because the broker works out how much it may keep from the new size:

1. Patch the claim. ClickHouse's is `data-dfe-clickhouse-0` in the `clickhouse` namespace.

   ```bash
   kubectl patch pvc data-dfe-kafka-0 -n strimzi -p '{"spec":{"resources":{"requests":{"storage":"360Gi"}}}}'
   ```

2. Wait until this prints the new size:

   ```bash
   kubectl get pvc data-dfe-kafka-0 -n strimzi -o jsonpath='{.status.capacity.storage}'
   ```

3. Commit the new size to the deploy repo. Then delete the StatefulSet, keeping its pod, and sync the Application again:

   ```bash
   kubectl delete statefulset dfe-kafka -n strimzi --cascade=orphan
   ```

The StorageClass needs `allowVolumeExpansion: true`, and a claim can't shrink. A Redpanda broker reads its retention from a new volume alone, so set `log_retention_ms` and `retention_bytes` with `rpk cluster config set` as well.

## The four dimensions

1. Service: `clickhouse` or `kafka`. Both take a storage model, but not the same ones.
2. Deployment mode: who deploys the datastore or broker. ClickHouse has `cluster` (operator), `single` (plain StatefulSet) and `external` (one you bring). Kafka has `disabled` (no broker, gRPC transport), `single` (non-operator broker), `cluster` (Strimzi or Redpanda operator) and `external`.
3. Storage model: where the data lives, and whether it moves or is copied.
4. Sub-dimensions: the dials inside a model, such as cache placement, object-store flavour, request bounds and per-topic granularity.

Modes and models are INDEPENDENT axes. Not every pair is legal, and an illegal one fails the render with a named guard.

A storage model's name is `<family>-<bulk>`, and both halves mean something:

- `tiered`: data MOVES to the bulk store. The bulk copy is the one copy, so both stores must be durable.
- `cached`: data is COPIED to the bulk store. The local copy is disposable, and the bulk store holds the durable one.
- `block`: a second volume on a cheaper StorageClass.
- `object`: an S3-compatible object store.

`local` is the fifth value and the default: one volume, no bulk store, nothing extra rendered. A chart reads the half it needs through `storageFamily` or `storageBulk` in its `_storage.tpl` so every template conditional is a single comparison.

Two cells the vocabulary names have no chart, and asking for either fails the render:

- `tiered-object` (ClickHouse): parts MOVED to an object store, matching Kafka's tiering. Blocked on a ranked policy whose cold volume is an object disk, with no evidence gathered.
- `cached-block` (ClickHouse): an SSD cache over a cheap local volume. Needs `local_blob_storage`, which is proven on a rig and not surfaced.

Every cell below has one status and one proof level, from two closed lists. Status:

- `default`: what a deployment gets at that tier with no override.
- `opt-in`: shipped and supported, inert unless the deployer sets it.
- `refused`: the render fails, and the cell names the guard.
- `follow-up`: understood and written up, deliberately not surfaced as a value.
- `wired-unverified`: a code path exists but has never run against the backend.

Proof:

- `live-proven`: run on hardware, with the measurement given.
- `render-verified`: `helm template` plus an assertion in `scripts/tests/test_storage_model.py`, with no runtime.
- `unverified`: neither.

## Dimension 2 x 3: ClickHouse

> **Coming from Splunk or Elastic?** Where an object store exists, the preferred model keeps the durable parts there and serves repeated reads from a local read-through cache. Losing the cache leaves the parts intact but later reads must fetch them again. The part-metadata volume must stay durable.

> **Coming from a lakehouse?** With `cached-object` the data sits in object storage, but as ClickHouse's parts, a format Spark, Trino and the warehouses don't read. For them, ClickHouse writes the columns you select as Parquet or Iceberg ([Parquet and Iceberg for other tools](../../docs-site/content-root/operate/lakehouse-export.md)).

The key is `clickhouse.storageModel` in `helm/charts/clickhouse-cluster`. The cell is `status`, `proof`.

| Mode | `local` | `cached-object` | `tiered-block` |
| --- | --- | --- | --- |
| `cluster` | `default`, `live-proven` | `opt-in`, `render-verified` | `opt-in`, `live-proven` |
| `single` | `default`, `live-proven` | `opt-in`, `render-verified` | `opt-in`, `render-verified` |
| `external` | `opt-in`, model forced | `refused` | `refused` |

`local` is the `default` on the scale tier for `cluster` and the single tier for `single`. On `external` the supplied ClickHouse owns its storage, so the model is forced. The disk-ordering constraint of `cached-object` is `live-proven` on `cluster`. So is `tiered-block` demotion, in the [two-device test](clickhouse-tiering.md#movefactor-needs-two-separate-devices).

**Preference order.** ClickHouse Cloud runs SharedMergeTree by default and is the reference setup. `cached-object` is our best-effort equivalent of it. It is the preferred model wherever an object store exists: always on Kubernetes in a cloud, and on-prem whenever an S3-compatible store such as MinIO is supplied. `local` is the last resort: on-prem with no object store, and the slim and single tiers, where one volume is the point. A deployment [migrating off the retired fork](migrating-from-2.1.md) lands here as well.

How a deployment resolves the model, through the `sizing.storage_model` dial, is in [clickhouse-object-store.md](clickhouse-object-store.md#how-a-deployment-gets-the-model).

**Every AWS deploy derives `cached-object`.** The AWS bucket is unconditional, although the table records `cached-object` as `opt-in` and `render-verified`, short of `live-proven`. The model is locked at first deploy, so the first AWS apply is what live-proves it. Until then AWS is the one target where `opt-in` reads as derived. To stay on `local` on AWS, say so before that deploy, on Large alone, because the resolver rejects it on Small and Medium. Set `sizing.storage_model: local` in the deployment dial (the wizard asks for it). For a deployment resolve_sizing.py never sizes, set `clickhouse.storageModel: local` in the deploy repo's `infra/clickhouse-cluster.yaml` overlay (dfe-deploy `infra/README.md` describes it).

The two refusals share one guard in `dfe-clickhouse.validateStorageModel`:

```text
clickhouse.storageModel=cached-object is meaningless with mode=external --
the supplied ClickHouse owns its own storage
```

## Dimension 2 x 3: Kafka

The key is `kafka.storageModel` in `helm/charts/kafka`. `tiered-object` is KIP-405 tiered storage, which is what the Kafka and Strimzi documentation calls it.

| Mode | `local` | `tiered-object` |
| --- | --- | --- |
| `disabled` | `default` (slim tier) | `refused`: needs kafka.mode=cluster |
| `single` | `default` (single tier) | `refused`: same guard |
| `cluster` + `strimzi` | `default` (scale tier) | `opt-in`, `render-verified` |
| `cluster` + `redpanda` | `opt-in` (BSL gate) | `refused`: a Strimzi Kafka CR field |
| `external` | `opt-in` | `refused`: needs mode=cluster |

The opt-in cell has two more guards. `kafka.tieredObject.className` is required, because Strimzi supports `type: custom` alone and ships no RemoteStorageManager, so the broker image must have a plugin. And the chart rejects a `kafka.operatorVersion` older than the Strimzi release that added `spec.kafka.tieredStorage` (the check is in `helm/charts/kafka/templates/_storage.tpl`). Strimzi drops unknown CR fields silently, so an older operator would deploy a broker that looks configured and tiers nothing.

A change to a volume's sized speed renders a new VolumeAttributesClass, or a StorageClass for Redpanda, and Argo CD leaves the old one in place. Delete the old class once no volume names it. A `storageClass` you set on the Kafka or ClickHouse volume wins, and no class is made for it.

A live Redpanda cluster takes no new volume size or class from a sync, because both sit in its StatefulSet's claim template. Set `kafka.storage.storageClass` to the class its volumes have. For a larger size follow [Redpanda's own steps](https://docs.redpanda.com/streaming/current/manage/kubernetes/storage/k-resize-persistentvolumes/) before you sync it, and change a volume's speed in EBS.

## Dimension 4: cache, object store and requests

**Dimension 4: cache placement** (`cached-object`, ClickHouse), set by `clickhouse.objectStore.cache.volume`:

- `pvc`, the `default` and `render-verified`: a subdirectory of the data PVC, bounded by `clickhouse.objectStore.cache.maxSizeRatioToTotalSpace` (0.6), or by `clickhouse.objectStore.cacheSize` when that is set. The cache and the part metadata share `clickhouse.storage.size`, and ClickHouse rejects both bounds at once.
- `instance-store`, `render-verified`: an `emptyDir` on the node's local NVMe, limited to `clickhouse.objectStore.cacheSize` (required), with the cache's `max_size` at `cache.maxSizeRatioToSizeLimit` (0.95) of it. It is the `default` on AWS, where the resolver places it on every NVMe ClickHouse node type, and `opt-in` elsewhere. It needs `clickhouse.mode: cluster` and a node whose NVMe is assembled under the kubelet.
- A dedicated disposable cache PVC is `follow-up` and `unverified`. It hits a different wall from `instance-store`, covered in [clickhouse-object-store.md](clickhouse-object-store.md#the-cache-on-instance-store).

**Dimension 4: object-store flavour.** S3 is `opt-in` and `render-verified`. GCS through its S3-compatible endpoint is `opt-in` and `unverified`, and GCS rejects the batch-delete call, so set `clickhouse.objectStore.supportBatchDelete: false`. Azure Blob and `local_blob_storage` are `follow-up` with no value surfaced, and their evidence is in [clickhouse-object-store.md](clickhouse-object-store.md#azure-blob-and-local-blob-storage). Kafka's flavour isn't a chart dimension: `kafka.tieredObject.config` passes plugin keys through verbatim, so the plugin owns the addressing.

**Dimension 4: request bounds** (`cached-object`, ClickHouse). `clickhouse.objectStore.retryAttempts`, `.connectTimeoutMs` and `.requestTimeoutMs` are `opt-in` and unset by default, leaving the server's behaviour alone. That is `live-proven`: a read against an unreachable store blocked for over nine minutes, and `1 / 2000 / 5000` brought the same failure down to 10.4 seconds. Those numbers are a demonstration, so pick production values against the actual store. Don't leave them unbounded, because a nine-minute stall on a dashboard is indistinguishable from an outage.

Request count is the other bound: a JSON column with hundreds of paths means thousands of PUTs per part on every replica. `clickhouse.objectStoreTuning` holds the dials, outside `objectStore` so the storage-layout lock leaves them changeable after deploy. They are in [clickhouse-object-store.md](clickhouse-object-store.md#request-bounds-on-the-object-disk).

## Dimension 4: credentials and granularity

**Dimension 4: credential binding** (both services). The derived path `<project>/<env>/clickhouse/s3` and `<project>/<env>/kafka/tiered` is the `default` and `render-verified`. You rebind it with `objectStore.remoteKey`, `.accessKeyProperty`, `.secretKeyProperty` and `.secretStoreName` (`opt-in`). A credential literal in a values file is `refused` by construction.

Both charts read the credential from the environment, wired from a materialised Secret. Nothing is inline in the CR or the ConfigMap, both of which live in git. On AWS, `clickhouse.objectStore.usePodIdentity: true` renders neither the ClickHouse Secret nor its environment variables, and the disk's `use_environment_credentials` resolves through EKS Pod Identity alone. A static `AWS_ACCESS_KEY_ID` in the pod's environment would shadow the credentials the Pod Identity Agent injects, because the AWS SDK checks environment variables first.

**Dimension 4: granularity of the opt-in.** The Kafka chart sets only the broker-wide `remote.log.storage.system.enable: "true"` switch (`render-verified`). dfe-engine creates every topic. It applies the per-topic half, `remote.storage.enable: true` on the landing topic and not on DLQ topics, only when `DFE_ENGINE_KAFKA_TIERED_STORAGE=true` is set on the engine (`opt-in`, `unverified`, and `kafka.storageModel` doesn't set it in this repo). Without it the brokers hold the plugin and move nothing. On ClickHouse, per-table is `follow-up`: the policy is server-wide, so no table DDL is needed. Age-based demotion (`TTL ts + INTERVAL 7 DAY TO VOLUME 'slow'`) is per-table DDL owned by dfe-engine's governance.

## The docker path is a different axis

`dfe-docker` has no storage models and no size dial. Its one storage choice is a LOCATION. Set `DFE_DATA_ROOT` and the ten stateful volumes in `compose/storage.yml` become bind mounts under it (such as `${DFE_DATA_ROOT}/clickhouse` for `clickhouse-data`), while the remaining named volumes stay Docker-managed.

Kubernetes locks size and class. Docker locks which disk. Two consequences carry over from `dfe-docker/docs/secrets-and-storage.md`. Switching an existing deployment doesn't migrate data between locations. And `make clean` removes the volume objects while the bind directories keep their contents, so reclaiming the space is an explicit delete of `${DFE_DATA_ROOT}`.

Where the pieces live:

- The ClickHouse chart is `helm/charts/clickhouse-cluster` and the Kafka chart is `helm/charts/kafka`. Each holds its models in `templates/_storage.tpl`.
- `scripts/tests/test_storage_model.py` holds the assertions.
- The protected-var lock is dfe-engine `src/dfe_engine/governance/resources/policies/storage-layout.yaml`.
