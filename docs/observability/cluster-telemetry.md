# Cluster telemetry

The collector gateway and node agent scrape the cluster and the services around it. The expensive scrapers are switched per tier in `argocd/values/profile-*.yaml`, because the pre-built `dfe-hyperdx` dashboards are the same on every tier and only the cost of collection varies. The workloads that run them are in [the otel collector chart](otel-collector.md).

## Scrapers and defaults

Each block is a key under `clusterTelemetry` in the chart's values. Where each runs, and whether it is on by default:

| Block | Where | Default |
| --- | --- | --- |
| `k8sCluster` | gateway | on |
| `kubeletStats` | DaemonSet | off in the chart, on in single, scale and mesh |
| `clickhouse` | gateway | on |
| `kafka` | gateway | off in the chart, on in single and scale |
| `mskOpenMonitoring` | gateway | on, renders only for `kafka.external.provider: msk` |
| `selfTelemetry` | gateway | on |
| `dfeServices` | gateway | on |
| `platformComponents` | gateway | on |

- `k8sCluster` reads node conditions, allocatable, replica counts and pod phase. It runs in the gateway, so one instance runs at the default `gateway.replicas` of 1. Each extra gateway replica scrapes the API server again, because the receiver has no leader election here.
- `kubeletStats` series multiply by every container on every node, so slim leaves it off. `volume` is omitted because it is a series per mounted volume.
- `clickhouse` runs `sql_query` over `system.metrics`, `system.events` and `system.parts`, as the collector's own user (`clickhouse.serviceUsers.otelWriter`, never the admin account), whose role grants those reads. The `:9363` Prometheus endpoint is not used: the clickhouse-cluster chart does not expose it and managed ClickHouse does not offer it.
- `kafka` runs `kafka_metrics`, which speaks the Kafka protocol to `kafka.bootstrapServers`, so one config covers a single broker, Strimzi and managed brokers. An in-cluster broker with `kafka.tls` set is dialled on that listener instead, verified against the `kafka.tls.caSecretName` CA. Broker-side counts complement the consumers' own `rdkafka_*` lag, which stops reporting when a consumer dies. Brokerless tiers (slim, mesh) have nothing to scrape.
- `mskOpenMonitoring` scrapes the JMX and node exporters AWS runs on every broker, which cover JVM and OS metrics that `kafka_metrics` does not. The targets are the brokers' own hosts (`kafka.brokerHosts`).
- `selfTelemetry` reads the collector's own `otelcol_*` metrics (queue depth, enqueue and send failures), served on loopback and scraped back into the pipeline.
- `dfeServices` scrapes the DFE services' `/metrics` by the `prometheus.io/*` pod annotations, so a new service needs no edit.
- `platformComponents` reads the data operators' controller metrics, found by Service endpoint in each namespace `operatorNamespaces` names. Only an endpoint on a port named `https` gets the gateway's ServiceAccount token.

## Auth, endpoints and duplicate series

Kafka's SASL user is `dfe-kafka-user`, and the kafka chart has to project its Secret into the collector's namespace through `user.password.extraAppNamespaces`. The mechanism derives from the managed provider's table, else SCRAM-SHA-512. A managed provider always dials TLS. `kafka.tls.bootstrapServers` dials an in-cluster broker's TLS listener with its own CA, and `clusterTelemetry.kafka.tls.enabled` dials a self-run broker's TLS listener with the system trust store.

`platformComponents` finds the operators by Service endpoint and not by pod annotation. controller-runtime serves HTTPS on a port named `https` and the port number carries no scheme so the port name picks between two jobs. The HTTPS job sends the collector's ServiceAccount token and skips verifying the serving certificate because the operator's own cert-manager Issuer signs it. The HTTP job sends no token. Both stay inside `operatorNamespaces`.

KEDA isn't scraped. The operator pushes its own metrics over OTLP to a gateway port of its own, 4321, enabled in `argocd/appsets/layer1-addons.yaml`.

If a service pushes the same metrics over OTLP with the pod as `service.instance.id` and is also scraped, its rows land in the `otel_metrics_*` tables twice. A sum then counts it twice. `dfeServices.pushedCharts` is an anchored regex over the pods' `helm.sh/chart` label (`<chart>-<version>`) and drops those pods from the scrape. A chart belongs there only once its image pushes with replica identity, because before that the push merges every replica into one series. Empty drops nothing.
