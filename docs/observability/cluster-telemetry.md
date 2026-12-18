# Cluster telemetry

The collector gateway and node agent scrape the cluster and the services around it. The expensive scrapers are switched per tier in `argocd/values/profile-*.yaml`, because the pre-built dashboards in the DFE console are the same on every tier and only the cost of collection varies. The workloads that run them are in [the otel collector chart](otel-collector.md).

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

- `k8sCluster` reads node conditions, allocatable, replica counts and pod phase. One instance runs per cluster, because it reads the API server.
- `kubeletStats` series multiply by every container on every node, so slim leaves it off. `volume` is omitted because it is a series per mounted volume.
- `clickhouse` runs `sql_query` over `system.metrics`, `system.events` and `system.parts`, as the collector's own user (`clickhouse.serviceUsers.otelWriter`, never the admin account), whose role grants those reads. The `:9363` Prometheus endpoint is not used: the clickhouse-cluster chart does not expose it and managed ClickHouse does not offer it.
- `kafka` runs `kafka_metrics`, which speaks the Kafka protocol to `kafka.bootstrapServers`, so one config covers a single broker, Strimzi and managed brokers. An in-cluster broker with `kafka.tls` set is dialled on that listener instead, verified against the `kafka.tls.caSecretName` CA. Broker-side counts complement the consumers' own `rdkafka_*` lag, which stops reporting when a consumer dies. Brokerless tiers (slim, mesh) have nothing to scrape.
- `mskOpenMonitoring` scrapes the JMX and node exporters AWS runs on every broker, which cover JVM and OS metrics that `kafka_metrics` does not. The targets are the brokers' own hosts (`kafka.brokerHosts`).
- `selfTelemetry` reads the collector's own `otelcol_*` metrics (queue depth, enqueue and send failures), served on loopback and scraped back into the pipeline.
- `dfeServices` scrapes the DFE services' `/metrics` by the `prometheus.io/*` pod annotations, so a new service needs no edit.
- `platformComponents` reads the ClickHouse, Strimzi and CloudNativePG operators' controller metrics, found by Service endpoint in `operatorNamespaces`.

## Kafka, platform and pushed metrics

Kafka's SASL user is `dfe-kafka-user`, and the kafka chart has to project its Secret into the collector's namespace through `user.password.extraAppNamespaces`. The mechanism derives from the managed provider's table, else SCRAM-SHA-512. A managed provider always dials TLS, and `kafka.tls.enabled` covers a self-run broker on a TLS listener.

`platformComponents` finds the operators by Service endpoint and not by pod annotation. The ClickHouse chart's scraping annotations omit `prometheus.io/scheme` while its port serves HTTPS, so an annotation-driven scrape fails the TLS handshake. The job sends the collector's ServiceAccount token, so it stays inside `operatorNamespaces`.

KEDA needs no receiver. The operator pushes its own metrics over OTLP to the gateway, enabled in `argocd/appsets/layer1-addons.yaml`.

A service that pushes the same metrics over OTLP with the pod as `service.instance.id`, and is also scraped, lands in the `otel_metrics_*` tables twice, and a sum counts it twice. `dfeServices.pushedCharts` is an anchored regex over the pods' `helm.sh/chart` label (`<chart>-<version>`) and drops those pods from the scrape. A chart belongs there only once its image pushes with replica identity, because before that the push merges every replica into one series. Empty drops nothing.
