# Redpanda in your cluster

Redpanda is a Kafka-API-compatible broker that DFE can run in your cluster in place of Strimzi. It has no JVM and no separate controller nodes, which suits single-node installs, small deployments and test rigs. Strimzi stays the default. Redpanda Cloud, the managed service, has a separate guide: [redpanda-cloud.md](redpanda-cloud.md).

Redpanda Community Edition is source-available under the Business Source License 1.1, not an open-source licence. Read [the licence](https://github.com/redpanda-data/redpanda/blob/dev/licenses/bsl.md) and [Redpanda's licensing page](https://docs.redpanda.com/current/get-started/licensing/) and decide whether your use fits them.

The kafka chart fails the render on Redpanda without `kafka.redpanda.acceptLicense: true`. Redpanda's Enterprise features, such as Tiered Storage, need a Redpanda licence. DFE uses none of them, because `dfe-archiver` archives to object storage.

A new Redpanda cluster starts on a 30-day trial with two Enterprise features on: continuous partition balancing and continuous core balancing. If either is on when the trial ends, the broker refuses upgrades to new feature releases. The chart sets `partition_autobalancing_mode` to `node_add` (or `off`) and `core_balancing_continuous` to `false`. It fails the render on `kafka.rebalancing.redpanda.partitionAutobalancingMode: continuous`.

- `scale`: the operator applies both properties to a running cluster at the next sync.
- `single`: the broker sets both at every start, then exits if `rpk cluster license info` still lists an Enterprise feature. A running broker picks them up at its next pod restart.
- `kafka.mode: external`: the chart deploys no broker, so it sets neither. Whoever runs that Redpanda turns both off there.

A Redpanda Enterprise licence is untested against the chart. To use one, create a Secret by hand in the namespace the kafka chart deploys into, with the licence under the key `license` (`kubectl -n strimzi create secret generic redpanda-license --from-file=license=./redpanda.license`). Then name the Secret in `kafka.redpanda.enterprise.licenseSecretRef.name`. The chart then hands it to the broker and stops forcing either feature off, so `partitionAutobalancingMode: continuous` renders. In `single` mode the broker applies it at every start and exits if `rpk cluster license info` reports a violation.

To fix a running broker now, without a restart:

```bash
kubectl -n strimzi exec <broker pod> -- rpk cluster config set partition_autobalancing_mode node_add
kubectl -n strimzi exec <broker pod> -- rpk cluster config set core_balancing_continuous false
kubectl -n strimzi exec <broker pod> -- rpk cluster license info
```

## Turning it on

Pick the provider at the first deploy. Switching a live deployment to the other broker leaves every message written on the old one, and DFE has no way to move them. [storage.md](../storage.md) covers what else is fixed at the first deploy.

Set the provider in the env file you deploy with:

```bash
DFE_KAFKA_PROVIDER=redpanda
```

Then accept the licence in the deploy repo's `infra/kafka.yaml`:

```yaml
kafka:
  redpanda:
    acceptLicense: true
```

The `single` profile then runs one Redpanda broker as a plain StatefulSet, with no operator. The `scale` profile runs a multi-broker cluster through the Redpanda operator and broker versions `versions.yaml` pins (`operators.redpanda-operator`, `services.redpanda-version`). That cluster setup isn't proven on a live cluster, so test it at your target size before you rely on it. Bootstrap copies the provider onto the cluster secret's `dfe.hyperi.io/kafka-provider` label, which is what installs the operator. The data and apps appsets then point every app at the cluster's Kafka listener, `dfe-kafka.strimzi.svc.cluster.local:9093`, over SASL_SSL. Its certificate is ECDSA P-384 from the internal CA, and its CA reaches the app namespace as `kafka.tls.caSecretName`.

The cluster has no external Service, so its listeners answer inside the cluster only.

On `scale` each broker runs on a node of its own, so three brokers need three nodes they can schedule on.

The `scale` broker runs without Redpanda's tuning container, because that container is privileged and the namespace doesn't admit it. Its one job is to raise the node's `fs.aio-max-nr`. A broker starts on the kernel default of 65536 and has full network capacity on up to 5 cores, and the chart gives it 2. With more cores, or on a node that runs other things using async I/O, set it to 1048576 on the node. The broker logs `not have enough AIO capacity` when it runs short.

## How it differs from Strimzi

Both run SASL/SCRAM-SHA-512 from first boot. Both serve SASL_SSL on 9093 from a P-384 certificate the internal CA signs, on both profiles. Both give the apps the same `dfe-kafka-user` Secret, so the apps don't know which broker they're talking to.

| | Strimzi | Redpanda |
|---|---|---|
| Licence | Apache-2.0 | Business Source License 1.1 |
| `single` profile | One Apache Kafka broker, no operator | One Redpanda broker, no operator |
| `scale` profile | Strimzi operator, installed with the profile | Redpanda operator, installed on the cluster secret label |
| JVM | Yes | No |
| Broker autoscaling with KEDA | On `scale`, once a trigger exists | No, set `kafka.replicas` |
| Kafka metadata version holds during upgrades | Yes | No, Redpanda has none |

A trigger is a landing source or the Prometheus trigger, and `kubectl -n strimzi get scaledobject` shows whether Strimzi's autoscaler rendered ([autoscaling.md](autoscaling.md)).

Redpanda's gaps against Apache Kafka are in [its Kafka compatibility notes](https://docs.redpanda.com/current/develop/kafka-clients/). None of them touches what DFE does: it produces, consumes and runs consumer groups, and creates its topics through the admin API.

The Redpanda operator has one known issue that the chart works around. Its `User` resource finds the cluster by name, and that lookup fails when SASL is on ([redpanda-operator #1130](https://github.com/redpanda-data/redpanda-operator/issues/1130)). So the chart gives it the broker and admin addresses directly.
