# ClickHouse on an object store

`cached-object` keeps every part in an S3-compatible bucket and serves repeated reads from a local cache. This page covers how a deployment gets that model, what the chart renders for it, the AWS bucket and where the cache lives. The matrix of every model and the evidence behind each cell is [storage.md](storage.md).

## How a deployment gets the model

`clickhouse.storageModel` takes `auto`, `cached-object`, `local` or `tiered-block`. `auto` is the chart default and what an empty value means. On `auto`, `dfe-clickhouse.storageModel` reads `cached-object` from a set `clickhouse.objectStore.endpoint` and `local` from nothing. The other values override the derivation outright. `cached-object` fails the render with no endpoint set, and `local` keeps local storage even with one configured. `tiered-block` is never derived, and only a deploy repo overlay sets it.

Every template reads the derived answer, so the two can't disagree. Every model is locked at first deploy, so the derivation runs once and the dfe-engine policy `src/dfe_engine/governance/resources/policies/storage-layout.yaml` holds it afterwards.

The deployment dial reaches the chart as `sizing.storage_model` (`deployment.example.yaml`, default `auto`), and the `dfe-ops init` wizard asks for it directly. `resolve_sizing.py` sizes the scale tier alone. It writes `clickhouse.storageModel` into that tier's values fragment on an explicit value, and leaves the key out on `auto` so the chart derives. Slim and single set no `clickhouse.storageModel` in `argocd/values/profile-{slim,single}.yaml`, so they derive the same way with no dial.

## What `cached-object` renders

The chart renders a `storage_configuration` with an `s3` disk, a `cache` disk in front of it, and an `s3_cached` policy set as the server-wide `merge_tree.storage_policy`. `clickhouse.objectStore.cache.volume` picks where the cache lives. The default `pvc` puts it on the data PVC beside the part metadata. `instance-store` puts it on an `emptyDir` over the node's local NVMe, sized by `clickhouse.objectStore.cacheSize`. The same fragment reaches both modes. In cluster mode it goes in as `settings.extraConfig` on the operator CR, and in single mode as a `dfe-storage.yaml` ConfigMap entry mounted into `config.d`. `mode: external` fails the render on it, because the supplied ClickHouse owns its storage.

The cache disk must sort AFTER the disk it wraps. ClickHouse builds a cache once its backing disk exists and not before, and the operator serialises `extraConfig` as sorted-key JSON. Name the cache earlier and the server fails at startup with `BAD_ARGUMENTS` "there is no such disk (it should be initialized before cache disk)". That was proven live. The disk names `s3_object` and `s3_object_cache` encode the ordering.

Credentials are never in the values. The disk sets `use_environment_credentials`, and the chart wires `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` from a Secret that ESO materialises from `<project>/<env>/clickhouse/s3`. `mode: external` uses the same route for its password.

## The AWS bucket

`terraform/modules/kubernetes-cluster/aws/object-store.tf` provisions the S3 bucket `cached-object` needs on AWS. It has SSE-KMS on the deployment key, ACLs disabled, all public access blocked, plaintext HTTP denied, no versioning, and a lifecycle rule aborting an incomplete multipart upload after 7 days. It also mints a Pod Identity role scoped to that bucket alone. The role binds to the chart's `dfe-clickhouse` ServiceAccount (`clickhouse.serviceAccount.name`) rather than the release namespace's default account, so nothing else running there inherits it.

`bootstrap.sh` puts the bucket's URL on the cluster secret as the `dfe.hyperi.io/clickhouse_object_store_endpoint` annotation, and `argocd/appsets/layer2-data.yaml` passes it through as `clickhouse.objectStore.endpoint`. `argocd/values/aws.yaml` sets `clickhouse.objectStore.usePodIdentity: true`, so the pod authenticates as that role instead of the static-key ExternalSecret every other target uses.

The cache placement the resolver decides travels the same way, because a fresh deploy repo has no overlay for it to arrive in. `resolve_sizing.py` writes `sizing/<tier>.clickhouse-storage.json`, `bootstrap.sh` puts it on the cluster secret as `dfe.hyperi.io/clickhouse_storage`, and layer2-data hands clickhouse-cluster its `storageModel` and `objectStore` keys. They land with the bucket or not at all, the model always beside an instance-store cache, so the cache never arrives without an object store to front. With a bucket on the cluster secret they beat a deploy-repo overlay, as values fixed at first deploy should. With none, nothing storage-related is inlined, and an overlay's `clickhouse.objectStore.endpoint` stands, which is how an on-prem MinIO reaches the chart.

## The cache on instance store

`clickhouse.objectStore.cache.volume: instance-store` mounts the node's local NVMe as a plain pod-level `emptyDir` at `/var/lib/clickhouse-cache`, with a `nodeSelector` on `dfe.hyperi.io/workload: clickhouse`. That's the label `build_pool_classes` (`scripts/resolve_sizing.py`) gives every pool it builds, named after the pool's use case. The EKS managed node group for the same pool has that label as well, and assembles its NVMe the same way. The resolver marks the pool `instance_store_policy: RAID0`, and the node group's launch template hands nodeadm a NodeConfig asking for the RAID0 array under the kubelet and containerd, as Karpenter's `instanceStorePolicy` does.

Why not a bigger `pvc`? A gp3 volume provisioned large enough to hold a useful cache is the expensive answer. On AWS the Karpenter `clickhouse` pool (`shapes/compute-shapes.yaml`) has local NVMe sized for exactly this cache. At about 474 GB an r9gd.2xlarge's NVMe costs what gp3 costs provisioned to the instance's EBS ceiling, with 14.5x the IOPS.

The array holds images and pod logs as well, and the kubelet evicts at 10% free on it. So the resolver sets `cacheSize` to `clickhouse.instance_store_cache_share` (in `sizing/sizing.yaml`, 0.8 as shipped) of the NVMe rather than all of it. The data PVC keeps its default mount and holds the `s3_object` metadata_path alone. The resolver sizes `clickhouse.storage.size` for a PVC-resident cache and does not shrink it for `instance-store`. A deployer running `instance-store` can safely set it much smaller by hand. Teaching the resolver that ratio is a `follow-up`.

An `emptyDir` is destroyed with its pod, so a node replacement (Karpenter consolidation, an instance replacement, a rolling restart) empties the cache. The server rewarms it from the object store on the next read. The `clickhouse` Karpenter pool is on-demand alone (`STATEFUL_USE_CASES` in `scripts/resolve_sizing.py`), so spot reclamation isn't a cause. The pool's disruption budget of one node at a time limits how many caches are cold at once.

Extra mounts stay outside the data volume. The container runtime creates a nested mount's missing directories root-owned inside the data PVC, and the non-root server can't create anything else in them. A cache mounted at `/var/lib/clickhouse/disks/s3_object_cache` left `disks/` root-owned, so every replica exited unable to create the `s3_object` `metadata_path`. `test_the_cache_mount_sits_outside_the_data_volume` in `scripts/tests/test_clickhouse_object_store_chain.py` fails a render that nests one.

A dedicated cache PVC hits the same wall. The operator mounts each additional claim at `/var/lib/clickhouse/disks/<name>` and registers a disk of that name, which rules out `s3_object_cache` as a claim name as well.

## Request bounds on the object disk

Every file in a part is its own object, and a Wide part has one file per column stream. A new bucket starts unpartitioned and answers a burst with 503 Slow Down until S3 scales. `clickhouse.objectStoreTuning` holds the dials that limit the request count. It sits outside `clickhouse.objectStore` so the `storage-layout` policy leaves them changeable after deploy:

- `minBytesForWidePart` sets the server-level `min_bytes_for_wide_part`, 1 GiB by default and ClickHouse Cloud's own default on object storage (empty keeps the server's 10 MiB). Parts under it are written Compact, about 60 objects whatever the column count. A table with a `JSON` column carries its own table-level setting from dfe-schemas, 256 MiB by default, which overrides this server default.
- `mergeMaxDynamicSubcolumnsInWidePart` is empty (uncapped) at the server level. A table with a `JSON` column carries a table-level cap from dfe-schemas, 64 by default, on the JSON paths a merge writes as separate files in a Wide part. The rest go to shared data, which is slower to query.
- `maxPutRps`, `maxPutBurst`, `maxGetRps` and `maxGetBurst` are empty (unlimited): per-replica pacing on the object disk. A burst without its rate is rejected, because ClickHouse ignores it.

AWS serves at least 3,500 writes and 11,000 reads a second per partitioned prefix. Divide by the replica count to keep a new bucket under it. A merge with any Wide input writes a Wide part, so on a live deployment the threshold takes over as old partitions age out.

## Azure Blob and local blob storage

Neither has a chart value, and both are written up as follow-up cells in [storage.md](storage.md).

Azure Blob is addressed with `storage_account_url`, `container_name` and `account_name` / `account_key`. Authentication and addressing were confirmed against the Azurite emulator. Container creation couldn't be, because the Azurite we tested rejects the create-container call from ClickHouse and from `az` alike. Provisioning the container ahead of time is safer regardless, since the credential then needs no container-create right.

`local_blob_storage` presents a plain filesystem path through the object-storage interface, which makes it cacheable. That's the route to `cached-block` with no object store at all. Verified on a rig: the wrapped disk resolved as `ObjectStorage / Local`, and a warm scan served 3.34 MB from cache against 79 KB from source.
