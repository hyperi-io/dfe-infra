<!--
Project:   DFE (Data Fusion Engine) - product suite
File:      docs/deployment/kafka/README.md
Purpose:   Index for the DFE Kafka platform guides. States DFE's opinionated
           broker/cluster/topic defaults ONCE, and the settable-vs-locked
           matrix across the managed clouds DFE does NOT auto-deploy.
Language:  Markdown
License:   see repository LICENSE
Copyright: HyperI / DFE contributors
-->

# Kafka providers

DFE talks to Kafka through one provider abstraction (scalo `transport/kafka/providers.rs`). The brokers DFE deploys in the cluster authenticate with SCRAM-SHA-512 and serve clients on one listener: `SASL_SSL` on 9093, signed by the internal CA and dialled through `kafka.tls`. Where a deployment clears `kafka.tls`, the single broker serves `SASL_PLAINTEXT` on 9092 in its place, a Strimzi cluster adds it on 9092 beside 9093 and a Redpanda cluster serves it on 9093. Every managed broker is SASL over TLS: SCRAM-SHA-512 on MSK Provisioned and Redpanda Cloud and PLAIN on Confluent Cloud, which offers no SCRAM.

The charts take `security.protocol` and `sasl.mechanism` from one table, `helm/library/dfe-common/templates/_kafka.tpl`. Nobody sets a mechanism by hand. Every key matches scalo's canonical table, including `strimzi-no-tls` and `redpanda-no-tls` for a DFE-owned broker on the TLS-off listener.

DFE deploys two providers as in-cluster brokers, Strimzi (the default, Apache-2.0) and Redpanda (opt-in, BSL). For the managed clouds it doesn't deploy, there's one guide each:

- [aws-msk.md](aws-msk.md) covers AWS MSK Provisioned (SASL/SCRAM), and why MSK Serverless isn't supported. Running an MSK deployment (bootstrap Job, autoscaling, telemetry) is in [aws-msk-operations.md](aws-msk-operations.md).
- [confluent-cloud.md](confluent-cloud.md) covers Confluent Cloud (API-key PLAIN over TLS).
- [redpanda-cloud.md](redpanda-cloud.md) covers Redpanda Cloud Serverless, Dedicated and BYOC (SCRAM).

Where DFE deploys the broker, these defaults live in `helm/charts/kafka/values.yaml` (`kafka.profile`, `kafka.sizing`, `kafka.retention` and `kafka.messageMaxBytes`). The Strimzi Kafka CR, the single-broker `server.properties` and the Redpanda CR all apply them. On a managed cloud you set the settable subset yourself, with the OpenTofu snippets in each guide. The platform fixes the rest, and each guide says which.

## The baseline

> **Coming from Splunk or Elastic?** Kafka here is a buffer between stages, and dfe-archiver copies to object storage.

Each row gives the default and the reason for it. Sources are at the end.

| Setting | DFE default | Why |
|---|---|---|
| Metadata plane | KRaft (no ZooKeeper) | Kafka 4.0 removed ZooKeeper, and Redpanda is Raft-native |
| `replication.factor` | 3 (clamped to broker count on single/small) | RF3 survives one broker loss, and `min(RF, replicas)` keeps small tiers rendering |
| `min.insync.replicas` | 2 | With RF3 and `acks=all`, one broker dying loses nothing: `RF - 1` is the balance point |
| Producer `acks` | `all` (client) | scalo's idempotent producer forces `acks=all`, so the broker needs nothing |
| `unclean.leader.election.enable` | `false` (Kafka 4.x default, not set) | A forensics engine must never surface a leader that lost committed writes |
| `num.partitions` (default) | Derived: 12 on scale, 3 on single | One count from the broker count and the KEDA consumer ceiling (`kafka.sizing.*`) |
| `compression.type` | `producer`, on each topic | The broker stores the client's codec and never recompresses |
| `log.retention.ms` | 24 hours | Consumer downtime plus archiver lag, which is how long a consumer can be down before an event is lost |
| `log.retention.bytes` | PVC x 0.85 / partition replicas a broker holds for ONE topic | Caps one topic at the usable volume, so it can't fill the disk alone |
| `log.segment.bytes` | 1 GiB (Kafka default, not set) | 512 MiB doubles the mmap count against `vm.max_map_count` |
| `cleanup.policy` | `delete` (default) | Topics are append-only event streams, not compacted key/state topics |
| `message.max.bytes` | At least 8 MiB on every broker, 16 MiB where DFE runs it (`kafka.messageMaxBytes`) | One figure for the whole chain, so a produce is never rejected and a follower never stalls |

- A keyed topic repartitioned later breaks `hash(key) % partitions`, so the count only goes up. KRaft removed the old 200k and 4k partition ceilings.
- dfe-engine sets `compression.type` on every topic (`kafka.topic_compression_type`). The codec is the client's, and scalo's producer sizing profiles default to zstd at level 3.
- Each topic gets the full per-partition allowance, so the cap fires only when one topic alone fills the usable volume, and then it deletes that topic's oldest segments ahead of the time window. Several busy topics together can fill the disk first, so the disk is sized for every event on `_land` plus the dial's `sizing.transformed_share` of them again on `_load`.
- The `kafka.diskAlert` PrometheusRule warns at 70% and goes critical at 85%. A full disk stops the broker and the receiver spools through that, while a record the cap deletes is silent loss.

### message.max.bytes: one figure for the chain

Every broker DFE writes to must accept at least 8 MiB (8,388,608 bytes), and the receiver template in `dfe-extras` fails the render below that. The receiver caps a request body at 8,000,000 bytes on every tier, so that minimum covers anything it takes in, including Confluent Cloud's Basic and Standard clusters, which stop at 8,388,608.

Where DFE runs the broker it sets 16 MiB, for headroom: enrichment re-enters Kafka at about 1.48 times the source event. DFE sets broker `message.max.bytes`, broker `replica.fetch.max.bytes` and every topic's `max.message.bytes` to that one figure (`kafka.messageMaxBytes`, overridden by the resolved sizing's `event.message_chain_bytes`). Raise one alone and a produce is rejected or a follower stalls. The figure is the largest record batch after compression.

dfe-transform-elastic holds each outbound record to `sink.max_message_bytes`: 8,000,000 bytes by default, and 15/16 of `DFE_KAFKA_MESSAGE_MAX_BYTES` where the layer 2 appset sets that figure. A record past it goes to the DLQ with its size and the budget as the reason, and is counted on `events_oversize_total`. Keep the default on Confluent Basic or Standard. For the odd large blob, send a pointer to object storage instead.

## Settable vs locked, per platform

Settable means you can set it to the DFE default. Locked means the platform fixes or hides it, so the default is either met by the platform or can't be applied (each guide says which). Per topic means there's no broker default, so you set it on each topic. Self-hosted is Strimzi or Redpanda deployed by DFE.

| Setting | Self-hosted | MSK Provisioned | Confluent Cloud | Redpanda Cloud |
|---|---|---|---|---|
| Auth | SCRAM-SHA-512 | SCRAM-SHA-512 (Secrets Manager) | API-key PLAIN over TLS | SCRAM-SHA-512 |
| `replication.factor` | Settable (3) | Express locks it at 3, Standard settable (3) | Locked at 3 across 3 AZs | Per topic on Dedicated and BYOC, managed on Serverless |
| `min.insync.replicas` | Settable (2) | Express locks it, Standard settable (2) | Per topic, 1 or 2 only (use 2) | Per topic, else Raft quorum |
| `unclean.leader.election.enable` | Kafka default (false) | Express locks it, Standard settable (false) | Locked, not exposed | Not needed, Raft never elects a non-quorum leader |
| `num.partitions` default | Derived (12 on scale, 3 on single) | Broker default settable (12) | Per topic, increase-only (set 12) | Per topic, Serverless auto-scales |
| `compression.type` | Per topic, set by dfe-engine | Per topic, set by dfe-engine | Per topic, set by dfe-engine | Managed (`producer` default) |
| `log.retention.hours/ms` | Settable (24h) | Broker settable (72h) | Per topic `retention.ms` | Per topic, or cluster `log_retention_ms` on Dedicated |
| `log.retention.bytes` | Derived from the PVC (0.85) | Broker settable | Per topic `retention.bytes` | Per topic `retention.bytes` |
| `log.segment.bytes` | Kafka default (1 GiB) | Broker settable | Locked, not exposed | Cluster `log_segment_size` on Dedicated, else managed |
| `message.max.bytes` | Settable (16 MiB, 8 MiB minimum) | Broker settable (8 MiB minimum) | Per topic, 8 MiB at most on Basic and Standard | Per topic `max.message.bytes` (8 MiB minimum) |

The more managed the platform, the fewer broker dials it exposes, so the DFE default is either enforced by the platform (RF3, KRaft) or set per topic. MSK Provisioned is closest to self-hosted, with the full `server.properties`. Confluent Cloud hides almost all broker config, and Redpanda Cloud sits between them, with cluster config on Dedicated alone. MSK's 72h comes from the dial's `kafka.msk.log_retention_ms`.

## Storage model: `local` or `tiered-object`

`kafka.storageModel` is fixed for the life of the deployment and defaults to `local`, where every segment stays on the PVC (see [../storage.md](../storage.md)). `tiered-object` is KIP-405 tiered storage: closed segments move to object storage and the PVC holds the hot window. It renders `spec.kafka.tieredStorage`, the broker-wide `remote.log.storage.system.enable` and the per-topic `remote.storage.enable` on the landing topic. DLQ topics stay local.

Three constraints, all checked at render:

- Cluster mode with the strimzi provider. `tieredStorage` is a Strimzi CR field and the single tier runs no operator.
- Strimzi 0.38.0 or later. `kafka.operatorVersion` mirrors the `versions.yaml` pin, and `scripts/check_versions_drift.py` keeps the two together. Strimzi silently drops CR fields it doesn't know, so an older pin fails the render instead.
- A RemoteStorageManager plugin. Strimzi supports `type: custom` alone and ships no implementation, so `kafka.tieredObject.className` must name a class the broker image carries, on `kafka.tieredObject.classPath`.

Plugin settings go in `kafka.tieredObject.config` verbatim, but credentials don't. The chart wires `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` into the broker from a Secret that ESO materialises from `<project>/<env>/kafka/tiered`, bound by `kafka.objectStore.*`.

Changing the model on a live cluster strands the segments written. So the engine holds `kafka.storageModel`, `kafka.tieredObject.*` and `kafka.objectStore.*` as protected vars.

## Sizing dials

The chart derives partitions and retention from a few dials.

- `resolve_sizing.py` writes the partition count as `kafka.topicPartitions`. The chart takes it as `num.partitions`, and the engine takes the same number for every landing topic. It's never below `partitions.default_count`, the broker-step floor or the previous count. At `kafka.mode: external`, `kafka.external.numPartitions` wins. Without `kafka.topicPartitions` the chart derives `roundUpToMultiple(max(consumerCeiling, ceil(peakMbS / perPartitionCapMbS), brokers x minPartitionsPerBroker), brokers)`. The defaults give 12 on 3 brokers, which 3, 6 and 12 brokers divide evenly. `consumerCeiling` is the consumer parallelism limit, because a classic group has one consumer per partition at most.
- Retention is `log.retention.ms = (assumedConsumerDowntimeH + archiverLagH) x 3600000`. The default is 24 hours, and 72 covers a weekend outage. Raise `archiverLagH` rather than the downtime figure, so the report shows which half the retention was bought for. `log.retention.bytes = floor(pvcBytes x usableFraction / partitionsPerBroker)`, with `usableFraction` 0.85 leaving the rest for index, snapshot and in-flight segment space. Time retention alone can't stop a 20Gi PVC filling at 116 MB/s.
- `kafka.broker.networkMbS` is the NIC figure Cruise Control's network goals use (default 1250, 10 GbE). Left unset, Strimzi drops those goals and reports a network-blind rebalance as a success. A figure above the real NIC makes them non-binding again. `kafka.rebalancing.replicationThrottleBytesS` caps replica movement at 300 MiB/s, about a quarter of that NIC, so move the two together.
- Kafka's request-handler and network-thread defaults are fixed, not core-scaled, so the thread dials in `kafka.profile.scale` render only at a broker CPU limit of `threadDialVcpuFloor` vCPU (default 4), below which they add context switching alone. Raise io before network. Under 30% idle on `RequestHandlerAvgIdlePercent` or `NetworkProcessorAvgIdlePercent` is too low.
- `kafka.controllerPool.enabled` puts the KRaft controllers in their own pool. In combined mode a broker under GC or IO pressure is also the metadata quorum, and Apache Kafka's guidance is to avoid that in critical deployments. The pool is sized by partition count, not ingest: three controllers of 1 dedicated vCPU and 4 GB RAM each, on 20 GiB volumes. It is off by default in the chart, and `dfe-ops init` picks it for Strimzi on the Large tier, because brokers can be added later only when the controllers have their own nodes. Switching a live cluster re-forms the quorum, and the `controller_mode` lock in `sizing/sizing.yaml` refuses the move unless `scripts/resolve_sizing.py` gets `--previous sizing/resolved.yaml --migrate`.
- `kafka.podSpread` is enforced (`DoNotSchedule`), so a broker stays Pending rather than land on a node holding more brokers than the emptiest eligible node. Nodes the pod doesn't tolerate still count as domains.

## Service user credential

The service user's SCRAM password comes from the secrets store (`user.password.fromSecretsStore`, on by default). A User Operator password is a Secret in the broker's namespace alone and the apps run elsewhere, so every dfe-* pod would sit in `CreateContainerConfigError`. With the store in front, both namespaces read one value, and the store is the one part that swaps for a cloud: point the ClusterSecretStore at AWS, GCP or Azure.

The deploy layer seeds the store (`terraform/modules/tf-secrets`, `seed_kafka_user`) because ESO's AppRole policy is read-only. Run `tofu apply` on `tf-secrets` first. With `fromSecretsStore: false` the User Operator generates into the broker namespace only, and the app namespace has no `dfe-kafka-user`.

## Wiring a managed cluster back to DFE

1. Stand up the cluster with the guide's OpenTofu snippet, which carries the platform's auth and the DFE defaults it lets you set.
2. Point DFE at it: `kafka.mode=external`, `kafka.external.bootstrap=<endpoint>` and `kafka.securityProtocol=SASL_SSL`, because every managed cloud here serves TLS only. Every app chart and dfe-engine read the wire protocol from that one dial, never from a provider key. On the bootstrap path you set none of the three by hand: `DFE_KAFKA_PROVIDER` of `msk`, `confluent-cloud` or `redpanda-cloud` puts them on the Argo cluster secret for the layer 2 appsets to hand on.
3. Get the client config for that provider from dfe-engine's CLI: `dfe kafka client-config --provider <msk|confluent-cloud|redpanda-cloud>`. It prints the transport settings from scalo's canonical provider table. `msk_iam` isn't offered, because scalo rejects it: neither librdkafka nor scalo produces the SigV4 token.
4. Supply credentials through the external-secret hook (`kafka.external.auth`). That's a SCRAM or PLAIN secret in the deployment's secrets store (Secrets Manager on AWS, OpenBao elsewhere).

The OpenTofu snippets in the guides use external providers DFE doesn't ship. The constraints DFE's roots run are in `versions.yaml` under `providers` (`hashicorp-aws`, `confluentinc-confluent`, `redpanda-data-redpanda`). Pin exact provider versions in your root module before applying them.

## Sources

- Apache Kafka 4.0 KRaft / ZooKeeper removal: [Kafka 4.0 announcement](https://kafka.apache.org/blog/2025/03/18/apache-kafka-4.0.0-release-announcement/).
- Durability (RF/ISR/acks/unclean): [Kafka replication design](https://docs.confluent.io/kafka/design/replication.html).
- Partition sizing (KRaft era): [Confluent partition determination](https://docs.confluent.io/kafka/operations-tools/partition-determination.html), [Instaclustr KRaft max partitions](https://www.instaclustr.com/blog/apache-kafka-kraft-abandons-the-zookeeper-part-3-maximum-partitions-and-conclusions/).
- Retention + segment sizing: [Strimzi storage internals](https://strimzi.io/blog/2021/12/17/kafka-segment-retention/).
- Compression (`producer` / zstd / lz4): [Confluent compression blog](https://www.confluent.io/blog/apache-kafka-message-compression/).
- message.max.bytes alignment: [Confluent message size limit](https://www.confluent.io/learn/kafka-message-size-limit/), [Kafka consumer configs](https://kafka.apache.org/41/configuration/consumer-configs/).
