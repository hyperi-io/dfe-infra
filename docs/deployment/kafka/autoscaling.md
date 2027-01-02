# Kafka broker autoscaling

`kafka.autoscaling` drives a KEDA `ScaledObject` that scales the broker `KafkaNodePool`'s replica count directly. `KafkaNodePool` has a `/scale` subresource, and moving `spec.replicas` is exactly what triggers Strimzi's `autoRebalance` (`kafka-rebalance-templates.yaml`). It renders at `kafka.provider: strimzi` and `kafka.mode: cluster` alone, because a single broker has nothing to scale. It's ON by default (`kafka.autoscaling.enabled`).

## When it renders

KEDA's `ScaledObject` schema rejects an empty `triggers` list, so the `ScaledObject` renders only when `kafka.autoscaling.enabled` and `kafka.autoscaling.metrics.usePrometheus` are both true. Otherwise nothing renders, and the chart's `NOTES.txt` says why. Consumer lag is no trigger, because more brokers don't cure it.

The trigger divides the cluster's bytes-in by its brokers and compares each broker's share against `kafka.autoscaling.bytesInPerBrokerThresholdMBs`. `scripts/resolve_sizing.py` writes it as what a broker takes with the headroom kept free, never under its share of the sized peak. The trigger needs two things this stack doesn't ship. One is a queryable PromQL endpoint (`kafka.autoscaling.metrics.prometheusUrl`), because the otel-collector's `prometheus` block feeds ClickHouse and isn't a server KEDA can query. The other is Strimzi's Kafka JMX metrics on the Kafka CR. Set `usePrometheus: true` once both exist. The chart fails the render when the URL is empty.

The query sums `kafka_server_brokertopicmetrics_bytesin_total` and needs two labels on it. `topic` separates the per-topic series, as Strimzi's example JMX rules write them, from the all-topics series that would count every byte twice. `namespace` holds the broker pods' namespace, as a scrape of those pods normally adds it. `kafka.autoscaling.metrics.selector` holds the namespace matcher. Change it where your Prometheus names the label otherwise, or to add a matcher when the namespace holds more than one cluster.

The metric name and the `topic!=""` match are fixed in `templates/kafka-autoscaler.yaml`, so the selector is the one part you can set. Other JMX rules or relabelling must give the per-topic series a `topic` label and the all-topics series none. With no `topic` label anywhere the query returns nothing.

The brokers can't be scaled while they hold the KRaft controllers, so the chart also fails the render unless `kafka.controllerPool.enabled` is true.

`kafka.autoscaling.maxBrokers` is the ceiling (default 6, kept under the sizing-derived partition count so an added broker still gets partitions). There's no floor dial. `minReplicaCount` is always the resolved `kafka.replicas`. `kafka.autoscaling.pollingInterval` is 30s by default.

## Scale-in

Scale-in is off by default, on purpose. Until it's on, the HPA's scale-down direction is disabled outright (`autoscaling/v2` `selectPolicy: Disabled`). Shrinking the pool means Strimzi has to evacuate the departing broker's partitions first (the `remove-brokers` auto-rebalance template), and that's worth testing before it runs unattended.

Turn it on in `deployment.yaml`, for `kafka.provider: strimzi` alone:

```yaml
kafka:
  broker_scale_in:
    enabled: true
    cooldown_seconds: 1800   # the HPA scale-down window, 1 to 3600
```

`scripts/resolve_sizing.py` writes it into the kafka chart as `kafka.autoscaling.scaleIn.enabled` and `kafka.autoscaling.scaleIn.cooldownSeconds`. Off, it writes neither, and the chart's off default holds.

Scale-in has a precondition. The leaving brokers' data must fit on the remaining ones under Cruise Control's `DiskCapacityGoal` (a hard goal, 80% of disk by default). `skipHardGoalCheck: true` does NOT lift that check, because it reports an infeasibility and not a preference. A low `retention.ms` won't free room fast enough by itself either. Kafka never expires an open, active log segment, so `segment.bytes` must be small enough for the active segment to roll, and for retention to then delete it, before you attempt a scale-in.

`kafka.rebalancing.goals` (`helm/charts/kafka/values.yaml`) is Strimzi's documented default priority order for both rebalance templates, with two leader goals moved up. We moved `LeaderReplicaDistributionGoal` and `LeaderBytesInDistributionGoal` up to run straight after the seven hard goals, instead of second-last and last of eighteen. The unmodified default order left leader skew at 57% on a live 6-broker add-brokers rebalance, with one broker holding 17 leaders against a mean of 29.8. Cruise Control satisfies earlier-listed goals first and rarely reaches goals that far down the list. Nothing is removed and nothing else is reordered. Set `kafka.rebalancing.goals: []` to fall back to Cruise Control's untouched default.

Once KEDA is scaling, it owns the `KafkaNodePool`'s `spec.replicas`, so Argo's `selfHeal` must not revert it as drift. It's the same `ignoreDifferences` plus `RespectIgnoreDifferences=true` pattern `dfe-layer2-apps` uses for Deployment replicas. The kafka chart's Application lives in `argocd/appsets/layer2-data.yaml` (`dfe-layer2-data`), not `layer-scale.yaml` (the Strimzi operator alone). Its `ignoreDifferences` entry skips `.spec.replicas` on a `KafkaNodePool` labelled `dfe.hyperi.io/replicas-owner: keda`, which the chart sets when the ScaledObject renders.

The Redpanda CRD (the operator `versions.yaml` pins as `redpanda-operator`, `cluster.redpanda.com/v1alpha2`) declares no scale subresource, so Kubernetes' HPA can't target it. `spec.clusterSpec.statefulset.replicas` is a plain field, so scaling it is manual (`kafka.replicas`).

MSK scales through a schedule-and-Lambda scaler, described in [aws-msk-operations.md](aws-msk-operations.md#broker-count-autoscaling).

## Cruise Control UI

`kafka.rebalancing.ui` deploys the Cruise Control UI wherever the rebalancer is. Strimzi ships none, so without it the only view of a rebalance is the `KafkaRebalance` resource. linkedin/cruise-control-ui publishes a release tarball and no container image, and the third-party images are `linux/amd64` only, which `scripts/check_image_arch.py` refuses on arm64. So an init container fetches the tarball and checks its sha256 (nothing upstream signs it), and nginx serves it, as the MSK bootstrap Job does with its jar.

Cruise Control's API is HTTPS with a certificate from the Kafka cluster CA, behind HTTP Basic. The same nginx makes the one hop to it, so the browser only talks to the UI pod and the credential stays in it. The identity is `healthcheck`, the USER-role account the Cluster Operator makes in `<cluster>-cruise-control-api`. It reaches every GET endpoint and no POST, so nothing here can start or approve a rebalance. Strimzi rejects an ADMIN role in a user-supplied secret, so read-only is the one option. Strimzi's own NetworkPolicy admits only the operators to Cruise Control on 9090, so the chart adds a policy for the UI.
