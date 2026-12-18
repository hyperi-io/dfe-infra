# ClickHouse retention and disk sizing

A DFE time-series table keeps rows for a TTL, and the volume has to hold that window. This page covers how retention is set and how to size the disk for it. The ClickHouse deployment itself is in [clickhouse.md](clickhouse.md).

## Retention

Retention is time-only. Every DFE time-series table that follows the default, `main`, `detection` and the `otel_*` tables included, drops rows older than the deployment default TTL. A table whose dfe-schemas definition or source schema sets its own `ttl_days` keeps it, as `dlq` does at 30 days. The default is 90 days, set at deploy by `retention.default_ttl_days` in the deployment dial, which reaches the engine as `DFE_ENGINE_CLICKHOUSE_DEFAULT_TTL_DAYS` (0 = no TTL). A changed value there reaches every default-following table at the engine's next start.

On a running deployment, `PUT /api/v1/system/retention` (admin) stores a new default TTL and returns before any table changes. A background pass then runs `ALTER TABLE ... MODIFY TTL` on every table that follows the default. It retries until each one has it, so a ClickHouse that is down at the time takes the value once it's back.

The server's system log tables are a separate dial, `clickhouse.systemLogTTLDays` in the `clickhouse-cluster` chart. It's 7 days for `metric_log`, `asynchronous_metric_log`, `text_log` (which the dfe-hyperdx ClickHouse log source searches) and `part_log`, and 30 for `query_log`, in both cluster and single mode.

`clickhouse.systemLogsOff` switches `trace_log` off by removing its config section. Nothing in DFE reads it, and single mode's image alone turns it on. A created table stays and stops being written.

The server applies a changed TTL at its next start by renaming the old table to `<table>_0` and creating a new one. The `_0` copy keeps its rows, so on an upgrade from a chart without these TTLs, list and drop them on each server:

```sql
SELECT name, formatReadableSize(total_bytes) FROM system.tables
WHERE database = 'system' AND match(name, '_log_[0-9]+$');
DROP TABLE system.query_log_0;   -- one per name listed
```

The chart doesn't drop them, because nothing in DFE writes to the `system` database, and they stop growing once renamed.

Both dials, and `clickhouse.serverLog`, are server config, so they apply where this chart runs the ClickHouse server and nowhere else (`mode: single` or `cluster`). On ClickHouse Cloud or any other `mode: external` server the chart renders no server config and the provider owns it. `SHOW CREATE TABLE system.query_log` shows the TTL in force there. The dfe-docker compose stack configures its ClickHouse outside this chart.

## Sizing the disk

Nothing bounds the disk by size, so the volume has to hold the TTL window. Per replica:

```text
disk >= (D x T + F) / 0.85
```

- `D` -- bytes a day on disk across the TTL'd tables: the `otel_*` tables plus every source table.
- `T` -- the TTL in days.
- `F` -- about 2.4 GiB: the system log tables at their TTLs plus the server log's 400 MiB cap.
- `0.85` -- 15% free. Merges write the new part before dropping the old ones. On a node-local volume the kubelet evicts at its threshold (by default 10% free on the node filesystem, 15% on the image filesystem).

On one idle stack with no traffic and one replica, `D` for the `otel_*` tables alone is about 0.2 GiB a day. The system log tables add about 0.18 GiB a day until their TTLs reach it. With the 90-day default an idle replica settles near 20 GiB. That figure is from a short window on one deployment, so measure yours.

For each replica volume, the table gives the share idle telemetry uses at the 90-day default TTL. It also gives the most daily growth `D` the volume holds at a 90-day and a 30-day TTL.

| Volume | Idle use [%] | 90-day max [GiB/day] | 30-day max [GiB/day] |
| --- | ---: | ---: | ---: |
| 100Gi | 20 | 0.9 | 2.8 |
| 300Gi | 7 | 2.8 | 8.4 |
| 1Ti | 2 | 9.6 | 28.9 |

To measure `D`, run this on any one server after a full day of normal load. The daily time-series tables partition by the day a row was loaded, as `toDate` on the `otel_*` tables and `toYYYYMMDD` on `main`, `detection` and `dlq`. Yesterday's partition in either spelling is one day's bytes:

```sql
SELECT database, table, formatReadableSize(sum(bytes_on_disk)) AS per_day
FROM system.parts
WHERE active
  AND partition IN (toString(yesterday()), toString(toYYYYMMDD(yesterday())))
GROUP BY database, table
ORDER BY sum(bytes_on_disk) DESC;
```

Add the rows up for `D`. `F` for your servers is `sum(bytes_on_disk)` over `system.parts` where `database = 'system'`, once the system tables have run a full TTL window. Under `cached-object` the parts live in the bucket, and the volume holds their metadata and the cache instead.
