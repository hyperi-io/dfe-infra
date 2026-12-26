---
sidebar_position: 1
sidebar_label: Metrics
---

# Metrics

Each data plane app prints its own metric list, so the list always matches the version you run. This page says how to get it and which series to watch first.

## List every metric an app has

`metrics-manifest` prints JSON with each metric's name, type, labels, unit and description. It works on dfe-receiver, dfe-loader, dfe-archiver, dfe-fetcher, dfe-transform-vrl and dfe-transform-vector.

On Kubernetes, with your app namespace in place of `dfe`:

```bash
kubectl -n dfe exec deploy/dfe-loader -- dfe-loader metrics-manifest
```

On Docker Compose:

```bash
docker compose exec dfe-loader dfe-loader metrics-manifest
```

An app that has nothing to report on a series leaves it out of `/metrics` until the first event. The manifest lists it anyway.

## Where the values are

- `/metrics` on port 9090 of every DFE app, in Prometheus format.
- The `otel_metrics_gauge`, `otel_metrics_sum` and `otel_metrics_histogram` tables in the `dfe` database, which the console reads.

This lists what each service has sent to ClickHouse in the last hour:

```sql
SELECT ServiceName, MetricName, any(MetricDescription) AS description
FROM (
  SELECT ServiceName, MetricName, MetricDescription, TimeUnix FROM dfe.otel_metrics_gauge
  UNION ALL
  SELECT ServiceName, MetricName, MetricDescription, TimeUnix FROM dfe.otel_metrics_sum
  UNION ALL
  SELECT ServiceName, MetricName, MetricDescription, TimeUnix FROM dfe.otel_metrics_histogram
)
WHERE TimeUnix > now() - INTERVAL 1 HOUR
GROUP BY ServiceName, MetricName
ORDER BY ServiceName, MetricName;
```

## Watch these first

These say whether events are getting through:

| Metric | App | A rise means |
|---|---|---|
| `consumer_lag` | loader, archiver | Kafka is filling faster than the app reads it |
| `scaling_pressure` | receiver, loader, archiver | the app is near its limit, 0 to 100, and KEDA scales on it |
| `records_dlq_total` | receiver, loader, archiver | records are going to the dead letter queue |
| `clickhouse_insert_errors_total` | loader | an insert into ClickHouse failed after every retry |
| `dfe_loader_rows_lost_total` | loader | rows that neither ClickHouse nor the dead letter queue took |
| `receiver_records_dropped_total` | receiver | records dropped with no way to tell the sender, by reason |
| `archive_errors_total` | archiver | writes to the archive failed |
| `spool_oldest_age_seconds` | receiver, archiver | the spool isn't draining |

`dfe_loader_rows_lost_total` should stay at 0, so alert as soon as it's above that.
