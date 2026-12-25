# ClickHouse backup and restore

Replicas cover a lost node. They don't cover a dropped table or a bad `DELETE`, because every replica applies it. For that you need a backup, and DFE doesn't take one for you.

This page uses ClickHouse's own `BACKUP` and `RESTORE` against an S3 bucket. It applies where this chart runs the ClickHouse server. On ClickHouse Cloud the provider takes the backups.

## What a backup covers

The steps here copy ClickHouse. DFE keeps state outside it as well:

| State | Where it is | Covered here |
|---|---|---|
| events, detections, telemetry | the `dfe` database | yes |
| the engine's schema records | the `dfe_meta` database | yes |
| sources, rules, hunts, settings | the deploy repo | no, mirror the git repo |
| organisations, ingest credentials (hashes alone) | dfe-engine's `/config` volume | no, back up its PersistentVolumeClaim |
| saved searches and dashboards | the console's document store | no |
| passwords and keys | your secrets store | no |

## Before you start

- A bucket the ClickHouse pods can reach, and a key that can read, write, list and delete in it.
- About as much space as the tables use on disk. The data is already compressed, so the copy is about the same size.
- Port 443 to the bucket. The shipped network policy lets ClickHouse out on 443 alone, and a backup to any other port hangs with no error.

For an on-prem object store on another port, add a policy beside the shipped one. This one opens port 9000 to one address:

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-backup-store
  namespace: clickhouse
spec:
  podSelector: {}
  policyTypes: [Egress]
  egress:
    - to:
        - ipBlock:
            cidr: 192.0.2.10/32
      ports:
        - port: 9000
          protocol: TCP
```

## Take a backup

Open a client on any ClickHouse pod. It asks for the `default` user's password, which [`dfe-ops creds`](day-to-day.md#find-a-login) tells you how to fetch. Paste the statements there rather than passing them as arguments, so the key stays out of your shell history:

```bash
kubectl -n clickhouse get pods
kubectl -n clickhouse exec -it <clickhouse-pod> -- clickhouse-client --user default --password
```

```sql
BACKUP DATABASE dfe, DATABASE dfe_meta
TO S3('https://<bucket-host>/<bucket>/<name>', '<key id>', '<secret key>')
SETTINGS id = '<name>'
ASYNC;
```

One pod is enough on `single` and on `scale` with one shard, because each replica holds all the data. Use a new `<name>` every time, since ClickHouse won't write over an existing backup. The server masks the secret key in its query log.

Watch it finish. Run this on the same pod, because each server lists only its own:

```sql
SELECT id, status, formatReadableSize(total_size) AS size, error
FROM system.backups;
```

`BACKUP_CREATED` is success. Ingest carries on while a backup runs.

To copy only what changed since a full backup, name that backup as the base. Keep the full one as long as any increment needs it:

```sql
BACKUP DATABASE dfe
TO S3('https://<bucket-host>/<bucket>/<increment>', '<key id>', '<secret key>')
SETTINGS base_backup = S3('https://<bucket-host>/<bucket>/<full>', '<key id>', '<secret key>');
```

## Check that it restores

Restore into a second database and compare the counts. The live data isn't touched. You need free disk for a second copy.

The database is replicated on every tier, so create the target first with a path of its own. On `single` leave out `ON CLUSTER 'default'`:

```sql
CREATE DATABASE dfe_check ON CLUSTER 'default'
ENGINE = Replicated('/clickhouse/databases/dfe_check', '{shard}', '{replica}');

RESTORE DATABASE dfe AS dfe_check
FROM S3('https://<bucket-host>/<bucket>/<name>', '<key id>', '<secret key>')
SETTINGS allow_different_database_def = 1;
```

Then compare, and remove the copy:

```sql
SELECT count() FROM dfe_check.main;
SELECT count() FROM dfe.main;
DROP DATABASE dfe_check ON CLUSTER 'default' SYNC;   -- leave out ON CLUSTER on single
```

The live count is higher by whatever arrived since the backup.

## Bring rows back

When rows were deleted and the table is still there, restore into `dfe_check` as above and copy back what you lost:

```sql
INSERT INTO dfe.main
SELECT * FROM dfe_check.main
WHERE _timestamp_load >= '<from>' AND _timestamp_load < '<to>';
```

Pick a range the live table has no rows in, or you'll get duplicates.

When the whole table is gone, restore it in place:

```sql
RESTORE TABLE dfe.main
FROM S3('https://<bucket-host>/<bucket>/<name>', '<key id>', '<secret key>');
```

The restore fails if the table already holds rows.

## Before an upgrade

`dfe-ops upgrade rollback` won't move ClickHouse back to an older LTS line, so a backup is the only way back from that move. Take one, check that it restores, then create the marker file that `dfe-ops upgrade` looks for. [upgrade-rollback.md](upgrade-rollback.md#backup-marker-and-restore-points) says where it goes.
