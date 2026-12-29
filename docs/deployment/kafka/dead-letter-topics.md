# Dead-letter topics

On the `single` and `scale` tiers the apps in this table dead-letter to a Kafka topic dfe-engine creates. `slim` and `mesh` have no broker so the transforms write files there and the other four have no dead letters. The exception is a deployment [annotated for a relay](../../ingest-edge.md#remote-sites), where the receiver and loader write files on a claim.

| App | Topic |
|---|---|
| dfe-receiver | `dfe_receiver_dlq` |
| dfe-loader | `dfe_loader_dlq` |
| dfe-archiver | `dfe_archiver_dlq` |
| dfe-fetcher | `dfe_fetcher_dlq` |
| dfe-transform-vrl, dfe-transform-vector | `dfe_transform_dlq`, or a topic the transform names |

The five names and their retention are declared in dfe-schemas and dfe-engine creates them at startup on every provider. A dead-letter write happens at failure time, the one moment nothing can be creating topics, so the engine's wave-5 sync is what has them in place before an app can need one.

They keep 7 days, against the in-cluster broker's 24-hour default for data topics. A poisoned record is the one an operator still has to find days later, and once its source offset commits it exists nowhere else.

## How the apps reach them

The charts set `dlq.mode: kafka_only` for the first four, in `argocd/values/apps/dfe-archiver/values.yaml`, `argocd/values/apps/dfe-fetcher/values.yaml` and the receiver and loader blocks of `helm/charts/dfe-extras/values.yaml`. A deployment [annotated for a relay](../../ingest-edge.md#remote-sites) sets the receiver and loader to `cascade` instead, or to `file_only` with no Kafka. Each app gets the same `DLQ_TOPIC` and `DLQ_MODE`, in its env regime. dfe-transform-vrl and dfe-transform-vector default to `dfe_transform_dlq` so the charts set nothing. dfe-transform-vrl writes a record the topic rejects to files on its pod's own volume.

dfe-transform-elastic writes its dead letters only to files, in `/var/spool/scalo/dlq` on its pod's own volume. Copy out any you need before a roll.

For the receiver, loader, archiver and fetcher Kafka is the one backend, because a file on a pod's own volume goes when the pod does. `cascade` would fall through to files, so only the relay annotation turns it on.

An entry over the producer's `message.max.bytes`, counting its base64 payload a third larger than the record, fits no backend. It is dropped and counted on `messages_dropped_total`, reason `dlq_too_large` on the archiver.

On Docker, dead-letter topics are opt-in per component, except on the single-node full deploy, which has the same topics as Kubernetes.
