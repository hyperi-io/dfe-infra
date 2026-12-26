# Day to day on Kubernetes

These are the jobs that come up on a running deployment: check it, change a setting, restart an app, read a log and watch the disk. Every command runs from a dfe-infra checkout at the stack you deployed, with `KUBECONFIG` pointing at the cluster.

The examples use `dfe` as the app namespace. Yours is in the cluster secret:

```bash
kubectl -n argocd get secret dfe-cluster \
  -o jsonpath='{.metadata.annotations.dfe\.hyperi\.io/dfe_namespace}'; echo
```

## Is it healthy?

Look at Argo CD first. Every Application should read `Synced` and `Healthy`:

```bash
kubectl -n argocd get applications
```

Then ask why anything isn't Ready. This reads the cluster once and changes nothing:

```bash
python3 scripts/dfe-ops readiness-report
```

It prints each pod that isn't Ready with the reason, then recent warning events, the nodes, unbound volume claims and any Application out of sync. Old warnings from a rollout stay in the list for an hour or so, so the pod section is the one that counts.

Pods that are Ready still might not move data. `dfe-ops verify` sends events through the stack and checks the rows in ClickHouse. It writes test rows, so run it when that's acceptable. [testing-cycle.md](../testing-cycle.md) covers its options.

## Change a setting

Change the deploy repo, never the live object. Argo CD puts a hand edit back within minutes, because every Application runs with self-heal on.

An app's settings come from several files and the last one wins. Two are yours:

- `infra/common.yaml` covers every app.
- `values/<app>-default-values.yaml` covers one app and has the last word.

Commit the change to the deploy repo and Argo CD applies it. If the deployment uses the bundled Forgejo, `dfe-ops deploy-values` edits a file without a clone:

```bash
kubectl -n forgejo port-forward svc/dfe-forgejo 13000:3000 &
python3 scripts/dfe-ops deploy-values get values/dfe-loader-default-values.yaml > loader.yaml
# edit loader.yaml
python3 scripts/dfe-ops deploy-values put values/dfe-loader-default-values.yaml --file loader.yaml
```

The bundled Forgejo tells Argo CD about each push, so the change lands in under a minute. Argo CD polls any other git host, so allow a few minutes there. `python3 scripts/dfe-ops refresh --namespace dfe --skip-verify` applies it at once and waits until everything is Synced, Healthy and Ready.

Sources, rules and hunts live under `config/` in the same repo. Change those in the console, which commits them for you. [state-and-repos.md](state-and-repos.md) says which file holds what.

## Scale an app

KEDA sets the replica count of the receiver, loader, archiver, console and transforms between a floor and a ceiling. `kubectl scale` doesn't last, because its autoscaler sets the count again from the load. Move the floor or the ceiling in the app's values file:

```yaml
keda:
  minReplicaCount: 3
  maxReplicaCount: 12
```

See the current count and what drives it with `kubectl -n dfe get scaledobject,hpa`. A Kafka consumer past the topic's partition count sits idle, so raise the ceiling and the partitions together. [autoscaling.md](../autoscaling.md) explains the triggers.

## Restart an app

```bash
kubectl -n dfe rollout restart deploy/dfe-loader
kubectl -n dfe rollout status deploy/dfe-loader
```

Restart dfe-engine once and wait for it. At startup it takes a lock while it applies the ClickHouse schema. A pod killed partway through leaves that lock behind, and the next pod isn't Ready until it expires, up to 6 minutes later.

A changed secret doesn't need a restart by hand. Reloader restarts the apps that read it. A renewed certificate restarts dfe-engine this way, so the console and API are away until the new pod is Ready, and the data path keeps running. dfe-fetcher is the exception: a restart can lose its place in a source, so Reloader leaves it alone when its certificate changes. If you replace the internal CA's root, restart dfe-fetcher by hand, or its telemetry stops arriving.

## Read the logs

App logs go to ClickHouse as well as the pod, so search them in the console under the logs source, filtered by service name. That covers pods that have since gone. When the console is what's broken, read the pod:

```bash
kubectl -n dfe logs deploy/dfe-loader --since=15m
kubectl -n dfe logs <pod> --previous     # the run before a crash
```

To send someone the whole picture, write a bundle:

```bash
python3 scripts/dfe-ops diagnostics --dir ./dfe-diagnostics
```

It holds recent logs of every DFE app, events, Argo CD status and Kafka consumer offsets. Known credential patterns are masked, but read it before it leaves your organisation because log lines can quote your data.

## Watch the ClickHouse disk

A full disk stops inserts. On `single` and `scale` events then wait in Kafka until its retention drops them. `slim` has no broker, so each sender has to hold and resend. Check free space and the largest tables:

```bash
kubectl -n clickhouse exec -it <clickhouse-pod> -- clickhouse-client --user default --password
```

```sql
SELECT name, formatReadableSize(free_space) AS free, formatReadableSize(total_space) AS total
FROM system.disks;

SELECT database, table, formatReadableSize(sum(bytes_on_disk)) AS size, sum(rows) AS rows
FROM system.parts WHERE active
GROUP BY database, table ORDER BY sum(bytes_on_disk) DESC LIMIT 10;
```

Each server reports its own disk, so on `scale` run the first query on every ClickHouse pod. Keep 15% free for merges. To make room, lower the retention or grow the volume: [clickhouse-retention.md](clickhouse-retention.md).

## Find a login

```bash
python3 scripts/dfe-ops creds --namespace dfe
```

It prints the command that fetches each password and never the password itself. The list covers the console admin and break-glass accounts, Argo CD, the deploy repo, ClickHouse and Kafbat.

## Where to go next

Each job here has its own page:

| You want to | Read |
|---|---|
| back up ClickHouse, or restore a table | [clickhouse-backup.md](clickhouse-backup.md) |
| get a shell inside the cluster network | [toolbox.md](toolbox.md) |
| move to a newer stack | [upgrades.md](upgrades.md) |
| go back after a bad upgrade | [upgrade-rollback.md](upgrade-rollback.md) |
| fix a name that doesn't resolve | [its-always-dns.md](../its-always-dns.md) |
| fix a certificate error | [...and if it's not DNS](../and-if-its-not-dns-its-pki.md) |
