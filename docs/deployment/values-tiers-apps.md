# Tier and app values

The tier profiles and per-app files in `argocd/values/` carry a pointer here and little else. This page is the reasoning behind their keys. Shared facts are in [values-shared.md](values-shared.md).

## Tier profiles

`profile-<tier>.yaml` merges after `common.yaml` and the cloud file, and Helm ignores keys a chart does not know. `clickhouse.mode`, `kafka.mode` and the storage models are tier defaults. The deploy repo's `infra/` overlay layers after them, so a deployer reaches `external`, `cached-object` or `tiered-block` there, and moves the matching host or bootstrap address in the same overlay. The `kafbat.enabled` toggle is scoped under `kafbat:`, because a bare top-level `enabled` would apply to every chart in the cascade.

- Slim is the smallest k8s tier, and below it is dfe-docker compose. It runs gRPC with no Kafka and no web infra UIs beyond Argo CD (headless) and Forgejo as the deploy-repo fallback. Requests are the tier's cost and limits are a runaway cap. The memory limit exists for dfe-hyperdx, a multi-process Node app that OOMs at 384Mi.
- Slim turns pressure off. With no broker the composite's `kafka_lag` term has nothing to measure, so the CPU scaler is the signal. Per-container kubelet stats are the cardinality cost the tier avoids.
- Slim and mesh set `routes.kafbat.enabled: false`. The Kafbat HTTPRoute lives in the `kafka` namespace, which they never create, and left on `envoy-gateway-config` stays OutOfSync on `namespaces "kafka" not found`.
- Single renders a plain broker StatefulSet (`templates/kafka-single.yaml`) and mirrors ClickHouse single, so it needs no Kafka operator. The Strimzi path and its operator exist at scale (`layer-scale.yaml`).
- Pressure stays on wherever a broker exists, because `kafka_lag` measures the backlog the CPU trigger misses on an I/O-bound loader. A group assigns one consumer per partition, so single's KEDA ceiling matches the engine's default of 3 partitions a topic, and `kafka.sizing` is pinned to it. Scale's defaults would give a one-broker deployment partitions no consumer can reach.

## Scale and mesh profiles

- Scale's KEDA ceiling is a divisor of the partition count. Ten replicas over twelve partitions leave two consumers with two partitions each, and the busy pair sets the group's lag while the rest idle.
- Scale and mesh override `clickhouse.host`, because the single-mode Service does not exist in cluster mode. The operator emits a headless Service and no other, `<clickhouse.name>-clickhouse-headless`. Round-robin across it is correct because the engine creates ReplicatedMergeTree tables `ON CLUSTER`, so every node carries the table. It is not safe with unreplicated tables, which silently split rows across replicas.
- Scale overrides `kafka.bootstrapServers` because Strimzi names its bootstrap `<cluster>-kafka-bootstrap`. Partitions come from the kafka chart (`kafka.sizing`: broker count, KEDA ceiling, per-partition throughput) and set `num.partitions`. The engine creates each source's `_land` and `_load` topics with `kafka.topicPartitions` partitions, the same count, so every loader replica has one to read. A deploy repo that changes `kafka.sizing` changes both. The topics take `kafka.topicReplicationFactor` replicas, so losing a broker loses no records.
- Kubelet series grow with the node count, so measure before widening `metricGroups`.
- Mesh is HA on the gRPC transport with no Kafka. Replicas and KEDA floors are scale's and the memory is not. On scale the broker holds records between stages. On mesh every stage holds what the next has not taken, and the receiver spends most of its memory on its buffer. Pressure stays on because the buffer-depth and memory terms carry the backlog that `kafka_lag` carries elsewhere. Replicas share load through the Service, so no partition count bounds the ceiling.

## Receiver buffer

The receiver's buffer is read with acknowledgements off. With them on, the default, the receiver builds no buffer or spool. It holds a sender's request until the loader confirms delivery, and once that hold expires the sender gets a 503 and retries from its copy, however large the figures.

With acknowledgements off, as in `apps/dfe-receiver/profile-mesh.yaml`, the buffer is the slack in the whole chain. There is no broker, so what the receiver holds is the one thing between a loader outage and the senders. An outage shorter than the buffer is invisible to them, and a longer one back-pressures them with 503 until the loader returns. A record held here has had its 2xx, so it dies with the pod.

The memory figure is stated and not left to the app's auto-detect, which takes 85% of the limit and leaves too little for the request path and the spool writer. Back-pressure starts at 80% of it. Node-local spool per replica sits on the contract's `spool` writable path, which mounts while `config.buffer.spillover.enabled` is true. The ride-out time is buffer plus spool, divided by each replica's ingest rate.

## Per-app notes

- `apps/_common.yaml` is the wiring every thin chart takes, layered after the cloud and profile files and before the component's directory. A key one component sets differently goes in that component's directory. The keys are the ones the scalo-service library reads (its README, "Values").
- dfe-engine, its hunt runner and keda shim, culvert, dfe-ui and HyperDX export OTLP over HTTP, so they take the collector's HTTP port (4318) and not 4317.
- dfe-loader uses `protocol: http`, because the pinned ClickHouse client has no TCP row fetch and schema queries stall on 9000. The key is `protocol`, and `transport` is ignored.
- dfe-fetcher runs one pod per fetcher config, since N replicas of one config poll the same source N times. Its cursor is on a claim, or in the pod on slim ([the fetcher's cursor](#the-fetchers-cursor)).
- dfe-archiver writes a `file://` destination to `archive.localPath` on a read-only root filesystem, so a writable directory mounts there on every cloud. `archive` is empty in the file because the cloud file or the overlay sets `localPath`, and a default here would beat it. On slim it runs one pod and keeps each record on a claim until the record's file is uploaded ([the archiver's spool](#the-archivers-spool)).
- All DFE consumers use the `classic` consumer-group protocol, because a broker rejects a KIP-848 member into a classic group.
- dfe-hyperdx's `wait-for-clickhouse-ca` init container holds the pod until the CA file exists, because Node reads `NODE_EXTRA_CA_CERTS` once as each process starts and the CA lands through two asynchronous copies. Its `mongodb` block is the bundled DocumentDB gateway, which serves TLS and authenticates with SCRAM-SHA-256. An external endpoint sets `uri` with credentials inline, `extraEnv.MONGO_PASSWORD` to an empty string and `caSecretName` to a Secret holding its CA under `ca.crt`.

## The fetcher's cursor

The cursor is how far dfe-fetcher has read each source. With no cursor it reads the last `config.cursor.default_window_hours` (1 by default) and skips anything older. So a source two hours behind loses an hour of data.

- On single, scale and mesh each fetcher config keeps its cursor on its own 1 GiB claim, `<fullnameOverride>-cursor`. `writablePaths.cursor.persistence.size` and `.storageClass` change it. The claim is ReadWriteOnce, so the old pod stops before the new one starts.
- On slim the cursor is in the pod, because the cluster may have no StorageClass. A replaced pod loses it. Where there is a StorageClass, set `writablePaths.cursor.persistence.enabled: true` in the fetcher's values file.
- `dfe_fetcher_cursor_cold_start_total{source}` counts each start with no cursor. A rise on a source that has run before means its cursor was lost.
- `config.cursor.on_missing_cursor: refuse` stops a source that has no cursor rather than skipping data. A new source never starts under it, so set it once the source has run.
- Deleting a source deletes its Application, and the claim goes with it. Turning the claim off or renaming the fetcher leaves the old claim and the Application OutOfSync until you delete the claim.

## The archiver's spool

Slim has no Kafka to hold a record until its archive file is uploaded, so dfe-archiver spools each record to disk before it answers dfe-receiver, and a restart archives what is left. Some records land twice.

- The spool, the files waiting to upload and the quarantine share one 20 GiB claim, `dfe-archiver-spool`. One pod at a time can use it, so KEDA is off, and the render fails if a second pod could start.
- With no StorageClass, set `writablePaths.spool.persistence.enabled: false` in the archiver's values file. The spool is then on the pod's own 10 GiB volume, which survives a killed container and is lost with the pod.
- `writablePaths.spool.persistence.size` sets every limit: the spool gets half the claim, waiting files 30%, quarantine 10%, and 10% stays free. `configOverrides.grpc.spool.max_bytes` sets the spool's alone.
- For the size, multiply the bytes a second `intake_spool_bytes` grows by between uploads by the longest store outage to ride out plus the 300 s roll interval, and double it.
- When full, the archiver refuses pushes and their senders hold the records. It stays ready, with its `intake_spool` health component Degraded, and takes pushes again once files upload.
- `intake_spool_set_aside` above 0 means damaged parts of the spool were moved aside. dfe-archiver's [intake spool page](https://github.com/hyperi-io/dfe-archiver/blob/main/docs/intake-spool.md) says how to archive the records in them.
- Argo never prunes the claim. Turn it off once `intake_spool_bytes` reads 0, then delete the claim, or the Application stays OutOfSync.

## Fragments and culvert

The `wait-for-engine` init container holds an app until dfe-engine reports ready, when every ClickHouse object and bootstrap topic exists. It polls `/readyz` on the engine's observability port 9090, which stays plain HTTP when the API port serves TLS. It is bounded, and on expiry the pod waits in `Init:CrashLoopBackOff`. The `pressure-trigger` fragment reads the ScalingPressure gauge through the fail-safe dfe-keda-shim, which holds the last good reading through a metric outage so the outage cannot scale replicas up. KEDA takes the higher of it and the CPU trigger, and `Value` not `AverageValue` applies because the gauge is already per workload. `scripts/composition.py` copies both fragments into each app file's marked block.

culvert mounts its profile file alone (`configMount.subPath`) so the profiles the image ships stay beside it. The PKI claim is kept on prune and delete, because the CA, CRL and WireGuard peer allocations live there, and turning the edge module off keeps every issued client config. `net.ipv4.ip_forward` is set in an init container because `/proc/sys` is read-only in the server container whatever capabilities it holds. scalo-service's `publicService` cannot pin a `nodePort`, which `terraform/modules/edge/aws` forwards to, so culvert renders public Services, one per protocol family.
