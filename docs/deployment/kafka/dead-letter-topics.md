# Dead-letter topics

On Kubernetes each DFE app dead-letters to a Kafka topic dfe-engine creates:

| App | Topic |
|---|---|
| dfe-receiver | `dfe_receiver_dlq` |
| dfe-loader | `dfe_loader_dlq` |
| dfe-archiver | `dfe_archiver_dlq` |
| dfe-fetcher | `dfe_fetcher_dlq` |
| dfe-transform-vrl, dfe-transform-vector, dfe-transform-elastic | `dfe_transform_dlq`, or a topic the transform names |

The five names and their retention are declared in dfe-schemas, and dfe-engine creates them at startup on every tier and provider. A dead-letter write happens at failure time, the one moment nothing can be creating topics, so the engine's wave-5 sync is what has them in place before an app can need one.

They keep 7 days, against the in-cluster broker's 24-hour default for data topics. A poisoned record is the one an operator still has to find days later, and once its source offset commits it exists nowhere else.

The engine gives each topic a replica a broker, up to three, or the count in `kafka.topic_replication_factor`. It never changes a topic that exists. One an older engine made with a single replica keeps it, and `GET /api/v1/system/schema` lists it under `topics_drift`. While that topic's broker is down, nothing can be dead-lettered to it.

## How the apps reach them

The charts set `dlq.mode: kafka_only` for the receiver, loader, archiver and fetcher, in `argocd/values/apps/dfe-archiver/values.yaml`, `argocd/values/apps/dfe-fetcher/values.yaml`, and the receiver and loader blocks of `helm/charts/dfe-extras/values.yaml`. Each app gets the same `DLQ_TOPIC` and `DLQ_MODE`, in its env regime. The three transforms default to `dfe_transform_dlq`, so the charts set nothing. dfe-transform-vrl and dfe-transform-elastic write a record the topic rejects to files on the pod's own volume, `/var/spool/scalo/dlq` for dfe-transform-elastic.

With both of its transports direct, dfe-transform-elastic has no Kafka client and writes every dead letter to those files. They go when the pod does, so copy out any you need before a roll.

For the other four Kafka is the one backend because the file fallback can't write under the charts' read-only root filesystem, and would drop silently. `cascade` would fall through to it, so it isn't used.

An entry over the producer's `message.max.bytes`, counting its base64 payload a third larger than the record, fits no backend. It is dropped and counted on `messages_dropped_total`, reason `dlq_too_large` on the archiver.

On Docker, dead-letter topics are opt-in per component, except on the single-node full deploy, which has the same topics as Kubernetes.
