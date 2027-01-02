# Upgrades

Every upgrade is a committed diff in the deployment repo, applied in a declared order, with a pre-flight that names what can't be rolled back. To move a pre-2.2 private-cloud deployment, see [migrating from 2.1](migrating-from-2.1.md).

> **Coming from Splunk or Elastic?** DFE records deployment changes in git. `dfe-ops upgrade` checks the proposed stack change and runs its upgrade hooks, and the pre-flight lists irreversible steps before apply.

## Stack upgrade

A move is `SUPPORTED` when the target's `stack.previous` ([stack versioning](stack-versioning.md#overrides-and-upgrades)) names the stack you run, or the target is a release cut through its own candidates from that stack. Any other move is a fresh deploy. `dfe-stack check-upgrade` reads it and exits 0 for `SUPPORTED`:

```console
$ dfe-stack check-upgrade --from 2.2.0 --to 2.2.2
2.2.0 -> 2.2.2: NOT A VERIFIED PATH (2.2.0 is not in 2.2.2's declared stack.previous (2.2.2-rc.4); route 2.2.0 -> 2.2.1 -> 2.2.2, upgrade to 2.2.1 first)
$ dfe-stack check-upgrade --from 2.2.1 --to 2.2.2
2.2.1 -> 2.2.2: SUPPORTED, DECLARED, no upgrade gate has run this edge (derived: every stack between 2.2.1 and 2.2.2 is a candidate or withdrawn)
$ dfe-stack check-upgrade --from 2.2.2-rc.4 --to 2.2.2
2.2.2-rc.4 -> 2.2.2: SUPPORTED, DECLARED, no upgrade gate has run this edge (declared stack.previous of 2.2.2: 2.2.2-rc.4)
```

A supported edge is `TESTED` when a passing `upgrade` gate on the target names it, and `DECLARED` when none does. An untested edge warns. It's refused once `REFUSE_UNTESTED_EDGES` in `scripts/dfe-stack` is on.

Each candidate names the one before it, and a release names its last candidate. A release can also name the release before it. A release that names only its candidate still takes a derived edge from the release those candidates start at, marked `"derived": true` in the graph, so a box that takes releases only has a route. A move that skips stacks walks the named edges one at a time. `dfe-stack route --from <stack> --to <stack>` prints that walk, through releases before candidates:

```console
$ dfe-stack route --from 2.2.4-rc.5 --to 2.2.4
2.2.4-rc.5 -> 2.2.4-rc.6: DECLARED
2.2.4-rc.6 -> 2.2.4-rc.7: DECLARED
2.2.4-rc.7 -> 2.2.4: DECLARED
route 2.2.4-rc.5 -> 2.2.4: 3 edge(s), 3 untested; apply moves one edge per call, so upgrade to 2.2.4-rc.6 first
```

`dfe-ops upgrade preflight` and `apply` run the same check and reject an unverified path. `--allow-unverified-path` overrides that, and nothing has tested the move it then runs.

On a verified path, bump `pins.yaml` in the deployment repo. One pin selects the certified stack, and `overrides` move one component with a support-drift notice. `dfe-stack resolve` emits the values and Argo CD syncs. `upgrade-order.yaml` at the root of this repo orders the hooks and waits around that sync, not the versions. The first stage moves the whole pin, so Argo CD reconciles every component from one retarget. The hook order:

1. Operators first, with their stored-version conversions run on the running cluster BEFORE the operator that drops the old version starts.
2. The data services, Keeper before ClickHouse, then the Kafka brokers under the operator's rolling update, with `metadata.version` finalised after a soak.
3. The apps.

Moving the Argo CD ref by hand isn't a supported upgrade. Every chart and operator Application renders from the cluster secret's `dfe.hyperi.io/target_revision` and `pins.yaml` reaches `dfe-stack resolve` alone so a pin bump alone leaves a tag-pinned deployment on its old charts. `dfe-ops upgrade apply` rewrites that annotation, with `dfe.hyperi.io/stack_version` beside it. A hand move also skips the check for a [file the profile requires](appsets.md#required-values): a scale deploy repo with no sizing file stops syncing until you commit one, or `{}`.

A hand retarget across the Strimzi 0.x to 1.x lift also breaks Kafka, because the 1.x operator's chart won't apply over a CRD that still stores a pre-v1 version. So `preflight` and `apply` stop when any of the ten Strimzi CRDs stores one.

## dfe-ops upgrade

`dfe-ops upgrade <verb> --deploy <dfe-deploy checkout> [--to <stack>]` walks `upgrade-order.yaml` stage by stage. Run it along a path `check-upgrade` reports as `SUPPORTED`, and no other. `--to` defaults to the `current` pointer in `versions.yaml`, and FROM is `base.dfe-infra` in `pins.yaml`. FROM comes from the upstream `pins.yaml` while a local stage commit is unpushed, and from the cluster secret's `dfe.hyperi.io/stack_version` when the deploy repo has no `pins.yaml`. `apply` also takes that annotation as FROM when `pins.yaml` already names TO but the annotation names another stack, because an earlier `apply` stopped before its retarget. `--help` lists five verbs:

- `plan` diffs the pinned stack against the target, runs `dfe-stack compat-check --strict`, prints the route, and writes the numbered plan to `--out`, by default `.tmp/upgrades/<from>-to-<to>.md` in the dfe-infra checkout. <!-- doc-paths: ignore --> It never writes to the deploy repo. A move with no route blocks the plan. Exit 0 is clean, 1 is blocked, 2 means the deploy repo or stack name don't resolve.
- `preflight` is the gate `apply` won't run without.
- `apply` executes the plan stage by stage.
- `rollback` is the reverse plan.
- `migrate-values` is covered [below](#migrate-values).

Where the deploy repo is the bundled in-cluster Forgejo, `plan`, `preflight`, `apply` and `rollback` take `--bundled-forgejo`. It reads the admin credential from the cluster in-process and clones the repo into `--deploy` when that directory is absent.

## What preflight checks

`preflight` prints `PASS` or `FAIL` with the evidence for each check:

- the path is verified and the deploy repo is clean
- the ingest door (`exposure.groups.ingest`) and the web plane (`exposure.groups` console and api) are stated when the move crosses the stack that changed them
- the deploy repo holds every [file its profile requires](appsets.md#required-values)
- every old value key can be carried onto its thin-chart key, checked when the move crosses `since` in `values-migrations.yaml`
- the cluster secret has its `dfe.hyperi.io/edge` label, `true` or `false`, because a secret without it would lose its gateway
- the cluster answers, every Argo Application is Synced and Healthy, and no KafkaRebalance is running
- ClickHouse carries no merge past `--clickhouse-merge-threshold` (default 300 seconds), and no `schema_lock` table's quorum names a part every replica has lost
- all ten Strimzi CRDs store `v1` alone, checked when the plan crosses the conversion
- the on-prem node capacity holds the new sizing
- a backup marker exists at `--backup-marker` (default `upgrades/.backup-ok`) when the plan carries a one-way step, which includes a ClickHouse move to another LTS line

With `--dial` on a deployment whose `clickhouse.mode` is `external`, the two ClickHouse checks report as skipped, since an external ClickHouse runs no pods for preflight to query. `apply` takes the same flag.

`plan`, `preflight` and `apply` print `[WARN]` for each edge TLS minimum the deploy repo or the `--dial` file sets below the gateway chart's default. An older `dfe-ops init` wrote "1.2". The upgrade never changes it.

A Strimzi cluster that KEDA grew on consumer lag takes one step before the upgrade. Set `kafka.replicas` in the deploy repo to the live broker count, which `kubectl get kafkanodepool dfe-kafka-pool -n strimzi -o jsonpath='{.spec.replicas}'` prints, so the upgrade doesn't shrink the cluster. Pause the scaler first, or it can add a broker after you read the count:

```bash
kubectl annotate scaledobject dfe-kafka-broker-scaler -n strimzi autoscaling.keda.sh/paused=true
```

After the upgrade set `sizing.overrides.kafka-broker.replicas` to the same count, re-run the resolver with `--previous` and commit its `sizing/` to the deploy repo. Then take both settings out, because either one hides every broker a later re-size adds. The recorded count holds from then on. Then clear the pause with `autoscaling.keda.sh/paused-`, if the scaler is still there.

## Fetcher cursors and the Redpanda user

An upgrade from 2.2.6 or earlier loses a cursor kept in the pod once, on single, scale and mesh, because it moves to [a claim](values-tiers-apps.md#the-fetchers-cursor). Each source then reads its last `config.cursor.default_window_hours` (1 by default) and skips anything older. For a source further behind than that, raise the value past its lag before `apply` and put it back after. Don't set `config.cursor.on_missing_cursor: refuse` across this upgrade, because every source would stop.

An upgrade from 2.2.6 or earlier loses a few minutes of the stack's own telemetry, because the collector and the apps that send to it move to TLS in different waves.

On `scale` with Redpanda, `kafka` can't sync from 2.2.6 or earlier until its `User` is gone, because the operator won't change which cluster a live one names. While `apply` waits for `kafka`, Argo shows it as Unknown with "ClusterSource is immutable". Delete the `User` then. Argo makes it again within seconds and no app can open a new Kafka connection until it does:

```bash
kubectl -n strimzi delete users.cluster.redpanda.com dfe-kafka-user
```

Brokers that never started on 2.2.6 need two more things. Every app that waits on Kafka is unhealthy so name each one Argo doesn't show as Healthy with `--accept-unhealthy`, `kafka` and the collector included, or `apply` stops before it moves anything. Then once `kafka` is Synced, delete the empty StatefulSet and the operator makes it again:

```bash
kubectl -n strimzi delete statefulset dfe-kafka
```

## When an Application is broken

`--accept-unsynced <app>` passes that Application while it is Healthy but not Synced, and the PASS line names it. Use it when the running release ships a manifest Argo can't sync and the target release replaces it. Repeat it for each app. Both verbs take it. In `apply` it also covers each stage's wait, but not the wait after the retarget, where the app has to sync on the target release.

`--accept-unhealthy <app>` passes that Application whatever its state so an upgrade can move forward off a release that broke it. It takes any app whose own chart this upgrade moves, unless that step needs a healthy start. Kafbat, the collector and Redpanda on `scale` move with every release. The PASS line names the app, its state and what replaces it.

In `apply` the stage waits also skip its rollouts, up to the retarget. After that the app has to be Healthy on the target release or `apply` fails.

The other way out of a broken release is [`dfe-ops upgrade rollback`](upgrade-rollback.md#the-rollback-command) to the stack before it, then an upgrade past it. Use that for an Application the flag doesn't take, such as ClickHouse or Kafka on Strimzi.

## What apply does

`apply` runs preflight, reads the cluster secret and the Kafka CRs, and stops before anything moves if either is in a state it can't move. For each stage it then:

- bumps `pins.yaml`'s `base.dfe-infra` by a surgical field edit
- commits (`chore(upgrade): <stack> stage <n> -- <keys>`), and pushes with `--push` alone
- holds until Argo converges and every Deployment and StatefulSet in the DFE namespace has rolled out, within `--timeout` (default 900 seconds)

The first commit has the whole pin move, and `target_revision` moves once, at the first stage that moves an Argo-managed component. `bootstrap.sh` installs external-secrets, cert-manager and Argo CD before Argo exists, so their pins move nothing on the cluster. `apply` prints `[DONE]` where the chart version on the Deployment's `helm.sh/chart` label matches the pin, otherwise `[PENDING]` with the helm command to run. An Argo CD that `bootstrap/argocd_release.py` doesn't recognise as bootstrap's own reads `[ADOPTED]` and is left to its owner. `apply` never runs the helm command, and a run with anything pending ends `NOT complete` with exit 1. Re-running `bootstrap.sh` at the target stack upgrades each one it installed instead. One whose namespace bootstrap didn't annotate stays adopted.

After the last wait, a plan that moves the engine or its dfe-schemas pin reads the engine's schema gauges inside each Ready `dfe-engine` pod, within `--timeout`. A failed or observed pass, or a change it declined as drift or from an overlay, exits 1 with the counts. The engine stays Ready through a refusal, so the rollout waits can't see one. `GET /api/v1/system/schema` on the engine lists the objects, and `--skip-schema-check` skips the read.

`plan` and `apply` list every pin that moves with no `upgrade-order.yaml` step under its own heading. Argo CD applies those with the stack, outside any stage, and no hook or wait runs for them.

`apply` confirms before each stage unless `--yes`, and `--stop-before <stage-key>` halts before a named stage. `--finalise` asks whether the soak is over and writes `upgrades/<from>-to-<to>.finalised`, the marker `rollback` reads. `--dry-run` touches nothing.

A failed push leaves its stage's commit behind. A re-run pushes a stage 1 commit at stage 1. A later stage's commit would land out of order, so `apply` exits 1 and prints the commands that keep it on a branch, drop it and resume with `--from`.

`rollback --to <stack>` reverses the plan and refuses the one-way steps. The [rollback runbook](upgrade-rollback.md#the-rollback-command) lists each refusal.

## migrate-values

`dfe-ops upgrade migrate-values --deploy <dir>` writes the thin-chart keys beside a deploy repo's older value keys and commits nothing. `--check` writes nothing and exits 1 while a key is left to carry or needs a hand edit. A dfe-extras overlay with an old key and no thin-chart key beside it fails the render and names this command. `plan`, `apply` and the dfe-extras render guard read the same rules file. The rule keys and what each reader does are in [the upgrade reference](upgrade-reference.md#value-key-migration).

## Re-size and platform upgrade

Re-run the sizing resolver with a changed estimate, focus or ratio and diff the result against `sizing/resolved.yaml`. <!-- doc-paths: ignore --> Every changed field is classified:

- LIVE-SAFE: broker count up, ClickHouse replicas up, a PVC growing ([by hand on one node](storage.md#growing-a-single-node-volume)), an instance type moving under a Karpenter node roll, retention, any dynamically updatable dial. An instance type that moves on an EKS managed node group replaces the group, so follow [replacing the EKS node groups](upgrade-rollback.md#replacing-the-eks-node-groups) before the apply.
- DRAIN-FIRST: broker count down. `remove-brokers` moves data off the broker before its pod goes. With `--previous` and the same `kafka_provider`, the resolver never lowers the count and rejects an override below it.
- LOCKED: the fields in `sizing.yaml`'s `locked:` section: partition count, ClickHouse mode, storage model, Kafka provider, combined against separate KRaft controllers, the cloud token and the AZ count. The resolver rejects a move in any of them without `--migrate`, except partition count, which grows without it. `dfe-ops upgrade apply --dial` stops before its first stage on the same move, and takes its own `--migrate`. That check needs `--live` or `--fixtures` and a committed `sizing/resolved.yaml`, and reports itself skipped without them.

On AWS, run the OpenTofu apply with the new `sizing.auto.tfvars.json` before `dfe-ops upgrade apply --dial`. With `--live` the upgrade gives Karpenter its new pools, but it doesn't resize an EKS managed node group. On the stack you already run it has nothing to move and stops, so commit the new `sizing/` to the deploy repo and run `dfe-ops stack-deploy` again instead.

A broker added to MSK Standard takes none of the partitions already there. Move them with `kafka-reassign-partitions.sh` before you raise the traffic, or the first brokers' disks fill. A live Redpanda needs [its volumes changed by hand](storage.md#dimension-2-x-3-kafka).

Leave `max_brokers`, `per_broker_capacity_mb_s` and `headroom` empty under `kafka.msk.autoscaling` in an Express dial, so the resolver's figures apply. On Medium with your own `sizing.overrides.kafka-broker.instance_type`, set `per_broker_capacity_mb_s` for that type, because the blank figure is the smallest type's. `headroom` is a fraction, and the plan refuses 1 or more.

On EKS the control plane goes first, then Karpenter drift rolls the nodes. On MSK the Kafka version moves in place and Express broker size moves vertically. `plan` and `apply` run `dfe-stack compat-check --strict`, which enforces the operator, datastore and app pairing rules in `constraints/<stack>.yaml`.

Kafka and the dfe-hyperdx document store have their own upgrade notes in [the upgrade reference](upgrade-reference.md).

## What cannot be rolled back

- A DocumentDB schema update (`spec.schemaVersion`) is one way.
- Kafka's `metadata.version` bump is one way, so the roll and the finalise are separate steps with a soak between them.
- ClickHouse downgrades within the same LTS line alone.
- `apply --finalise` drops the old value keys when a move crosses a `since` in `values-migrations.yaml`. After that no earlier stack renders the deploy repo until that commit is reverted.
- Kafka data is a buffer. Before upgrading, check that topic retention covers the upgrade window and the time consumers need to catch up.

Pre-flight prints the one-way steps before asking to continue. The per-stage rollback runbook and the sizing config-vs-data rule for a locked field are in the [rollback runbook](upgrade-rollback.md).
