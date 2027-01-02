# Rollback runbook

Most of an upgrade rolls back by moving the pin, and a few steps are one way ([upgrades.md](upgrades.md#what-cannot-be-rolled-back)).

## Per-stage rollback

`10-bootstrap` (external-secrets, cert-manager, argocd) has no `before`, `finalise` or `rollback` note. Each `40-apps` step (dfe-engine, dfe-hyperdx, dfe-receiver, the three transforms, dfe-loader, dfe-archiver, dfe-fetcher, dfe-ui and culvert) has a `rollback` note that names a retarget. Rolling either back is the same move as rolling it forward. `dfe-ops upgrade rollback --to <stack>` bumps `pins.yaml` to the earlier stack and Argo CD reconciles the chart down. dfe-engine still re-seeds its schema tree and runs its schema phase at start, so a table the newer engine created or widened stays as it is.

`20-operators`: envoy-gateway, external-dns, keda and clickhouse-operator roll back the same way. strimzi-kafka-operator carries a `before` note. That's the CRD stored-version conversion (`bin/v1-api-conversion.sh convert-resource --all-namespaces`, then `bin/v1-api-conversion.sh crd-upgrade`), and it has to run on the live cluster before the 1.x operator starts. The tool comes from the tarball the RUNNING operator's release publishes (`strimzi-v1-api-conversion-<from>.tar.gz`), never the target's, because it rewrites the CRs the running operator wrote.

Once the operator itself has moved, the Kafka CR's `Ready` condition stays True and stale. A `kubectl wait --for=condition=Ready` returns at once and shows nothing. The signal that the new operator has reconciled the cluster is `status.operatorLastSuccessfulVersion` reaching the new version, and that's what apply waits on.

`dfe-ops upgrade rollback` refuses a move of this pin to an older major (1.x to 0.x), because the conversion is one way once it has run. All ten Strimzi CRDs then store `v1` alone, and there's no conversion back. The list and the check by hand are in [the upgrade reference](upgrade-reference.md#strimzi-crd-conversion).

redpanda-operator has `pair: services.redpanda-version`, so roll both back together, since the operator and the broker pin move as one change.

`30-services`: postgresql (`services.postgresql`), clickhouse-keeper (scope `keeper`) and otel-collector have no notes and roll back like any other pin.

clickhouse-server (scope `server`) has `rollback: "within the same LTS line only"`. `dfe-ops upgrade rollback` refuses a move to another `<year>.<month>` line, such as 26.8 to 26.3. ClickHouse ties its on-disk MergeTree part format and defaults to its version and `compatibility` setting. A newer server can write parts in a format an older LTS line can't open, so a server rolled back across LTS lines can find data it can't read. Don't roll the server pin back without the restore point below, even within a line.

kafka-brokers has a `finalise` note (the metadata version bump) and `rollback: "none"`. `dfe-ops upgrade rollback` refuses it on a marker and on the live cluster. Both refusals are below. redpanda-brokers pairs with `operators.redpanda-operator`, so roll both together, same as above.

## The rollback command

    dfe-ops upgrade rollback --deploy <dfe-deploy checkout> --to <stack> \
        [--kubeconfig <path>] [--argocd-namespace <ns>] [--push] [--dry-run] \
        [--skip-cluster-check] [--target-revision <ref>] [--timeout <s>] \
        [--namespace <ns>] [--allow-unverified-path] \
        [--bundled-forgejo] [--forgejo-repo <name>] [--forgejo-owner <owner>]

`--to` is required. Unlike `plan`, `preflight` and `apply`, a rollback has no `current` default.

The command diffs the deploy's pinned stack against `--to` using the same `upgrade-order.yaml` steps as a forward plan, then checks every step the diff touches. Nothing is edited before that check runs.

- The running stack must declare `--to` in its `stack.previous`, so a rollback reverses one edge. `--allow-unverified-path` runs it anyway.
- A clickhouse-server move to another LTS line, or a strimzi-kafka-operator move to an older major, is refused.
- A step with `rollback: none` and no `finalise` note is refused unconditionally. It has no soak to wait out.
- A step with a `finalise` note is refused when `upgrades/<from>-to-<to>.finalised` records that key, and not otherwise.
- With no marker, the step reverses like any other. The pin moves back, and rollback prints a note that the soak can be abandoned safely.
- A move below `since` in `values-migrations.yaml` is refused when `upgrades/<from>-to-<to>.finalised` records `values.2.2.0-keys`. Revert the deploy repo's `drop the 2.2.0 value keys` commit first, which removes that marker line.

A refusal stops the whole command, not the offending step alone. It names every blocked step and returns exit code 1.

## Kafka refusals and the retarget

A rollback that moves kafka-brokers (`services.kafka-version`) also reads every live Kafka CR, in every namespace, and refuses when `status.kafkaMetadataVersion` is above the rollback target's Kafka line. `4.3-IV0` refuses a rollback to Kafka 4.2.0, and `4.2-IV1` doesn't. That refusal needs no marker, because the metadata version moves without one whenever it isn't held: Strimzi raises an unset `metadataVersion` the moment a version roll finishes. A cluster kubectl can't read, or a Kafka CR with no metadata version, refuses as well. No Strimzi broker (single mode, Redpanda, a managed Kafka) passes.

The rollback then reads the cluster secret's `dfe.hyperi.io/target_revision`. When it names the deploy's current stack, the rollback moves it to the rollback target's tag after the rollback commit is pushed, so the charts follow the pin. That needs `--push`. `--skip-cluster-check` reads neither the Kafka CRs nor the secret and moves the pin alone. It doesn't make a downgrade below the live metadata version possible.

## Waiting, dry runs and the commit

Once the commit is pushed or the secret retargeted, rollback waits up to `--timeout` seconds for every Argo CD Application to reconcile and every rollout in the DFE namespace to finish, and prints `rollback OK` only then. A wait that times out exits 1.

`--dry-run` prints the plan and the commands it would run, the retarget included, without writing or committing anything. Without it, a clean rollback bumps `pins.yaml`, commits `chore(upgrade): rollback to <stack> -- <keys>` in the deploy repo, and pushes with `--push` alone. Any `# dfe-ops upgrade hold` lines in `infra/kafka.yaml` stay. A metadata hold at the old line is what makes the rollback safe, and the next `apply` reuses it.

That commit moves the one `base.dfe-infra` pin, so every stage reverses at once.

## Backup marker and restore points

`dfe-ops upgrade preflight` (which `apply` runs first) checks a backup marker file at `--backup-marker` (default `upgrades/.backup-ok` in the deploy repo) whenever the plan has a step with no way back (`check_backup_marker` in `scripts/dfe_ops_upgrade.py`): `40-kafka-brokers` in `upgrade-order.yaml`, a ClickHouse move to another LTS line, or a Strimzi operator move to another major. Nothing in this repo takes the backup. The deploy-repo-clean check skips it while it's untracked, no stage commits it and `apply` deletes it once the whole upgrade succeeds. The finalise run needs a new one. Before creating the marker:

- Keeper and ClickHouse share the `services.clickhouse-version` pin so take a Keeper snapshot and a [ClickHouse backup](clickhouse-backup.md) before either scope moves. Neither is scripted here.
- The deploy repo commit the first stage makes (`chore(upgrade): <stack> stage <n> -- <keys>`) is the config-side restore point. It has the whole pin move ([upgrades.md](upgrades.md#what-apply-does)), so `git revert` of it, or a hand edit of `pins.yaml`, returns every component to the stack pinned before the upgrade.
- The committed `sizing/resolved.yaml`, as it stood before a `--dial` <!-- doc-paths: ignore -->
  re-resolve, is the sizing-side restore point `--previous` diffs the next resolve against, whichever direction a field moves.

## Config vs data -- rolling back a sizing move

A sizing move that touched a LOCKED field needed `--migrate` to go forward, unless the field was `partition_count`. `sizing.yaml` gives a reason for each field under `locked:`.

In the deployment repo, `governance/policies/sizing-locks.yaml` protects the chart keys behind three of them (`kafka.sizing.*`, `kafka.controllerPool.enabled`, `cloud`). `storage-layout.yaml` protects `storage_model`'s (`clickhouse.storageModel`, `kafka.storageModel`). `kafka_provider` and `az_count` are OpenTofu inputs with no chart key.

Reversing one is the same operation run backward. Re-resolve with the previous dial against the committed `sizing/resolved.yaml` as `--previous`, and `resolve_sizing.py` <!-- doc-paths: ignore -->
reports the field moving the other way as a new locked change, and exits 3 unless you pass `--migrate` again. `partition_count` is the exception: a re-resolve with `--previous` never lowers it, so there's no exit 3 to clear.

That command rewrites config alone: `sizing/resolved.yaml`, the chart <!-- doc-paths: ignore -->
values overlay, the tofu tfvars. It writes no infrastructure and moves no data. Whether the underlying resource can follow the config back down depends on the field:

- `clickhouse_mode` moved to `external` takes away the nodes and volumes the in-cluster ClickHouse keeps its data on.
- `storage_model`, `kafka_provider`, `controller_mode` and `cloud_token` each need the migration sizing.yaml's reason names: a data migration, a cluster replacement, a quorum re-formation, a new deployment. You carry it out by hand before the config reversal means anything.
- `az_count` needs every replica and volume re-homed.

## Replacing the EKS node groups

OpenTofu can't change some things on a running node group, so it replaces the group: a new instance type, capacity type, disk size, AMI family or set of subnets, a launch template added or removed, and the first apply onto groups whose names have no generated suffix. Run `tofu plan` before an apply. Every group it marks `must be replaced` needs these steps. Left to the apply, OpenTofu deletes the old group before it creates the new one, even with `-target`. EKS doesn't honour disruption budgets when it deletes a group, so all its pods stop together. Take each old group out of the state first, and drain it by hand.

Work in `terraform/environments/aws`, one group at a time, the stateful ones first: `kafka-broker`, `kraft-controller`, `clickhouse`, `keeper`, then any other the plan marks. Every step is safe to run again.

1. Before anything else, write the old group names to a file. The first line does nothing once the file has names in it.

       [ -s old-node-groups.txt ] || tofu show -json | jq -r '.values.root_module.child_modules[] | select(.address == "module.cluster") | .resources[] | select(.type == "aws_eks_node_group") | "\(.index) \(.values.node_group_name)"' > old-node-groups.txt

2. Set the group you're on, and drop it from the state if the state still holds the old one. It keeps running.

       group=kafka-broker
       old=$(grep -- "^$group " old-node-groups.txt | cut -d' ' -f2)
       address="module.cluster.aws_eks_node_group.this[\"$group\"]"
       tofu show -json | jq -e --arg a "$address" --arg old "$old" '.values.root_module.child_modules[].resources[]? | select(.address == $a and .values.node_group_name == $old)' > /dev/null && tofu state rm "$address"

3. Create the new group beside it. The plan must show nothing to destroy.

       tofu apply -target="$address"

   If the create fails, the old group still runs. Fix the cause the error names, then see whether any pod reached the new nodes before you run the apply again:

       kubectl get pods -A -o wide | grep -F -f <(kubectl get nodes -l eks.amazonaws.com/nodegroup=<new group> -o name | cut -d/ -f2)

   If that lists only DaemonSet pods, the apply can replace the group. If it lists a broker or any other workload, the group works and replacing it stops those pods together. Run `tofu untaint "$address"` and plan again.

4. Copy the dead letters out of any dfe-transform-elastic or dfe-transform-vrl pod on the old nodes, because a drain deletes the files. They're in `/var/spool/scalo/dlq` ([dead letters](kafka/dead-letter-topics.md#how-the-apps-reach-them)).

       kubectl cp <namespace>/<pod>:/var/spool/scalo/dlq ./dlq-<pod>

   Cordon every old node, so no pod moves from one to another. Then drain them one at a time, and wait for each pod to be Ready, and for no under-replicated partition or read-only ClickHouse replica, before the next.

       kubectl cordon -l eks.amazonaws.com/nodegroup="$old"
       kubectl drain <node> --ignore-daemonsets --delete-emptydir-data

5. Delete the old group, which OpenTofu no longer manages, if EKS still lists it.

       aws eks list-nodegroups --cluster-name <cluster> --query nodegroups --output text | tr '\t' '\n' | grep -qxF "$old" && aws eks delete-nodegroup --cluster-name <cluster> --nodegroup-name "$old"

   If the delete fails, or the group ends in `DELETE_FAILED`, `aws eks describe-nodegroup --cluster-name <cluster> --nodegroup-name "$old" --query nodegroup.health` names the cause. Clear it and run the delete again.

After the last group, run `tofu apply` for the rest, then remove `old-node-groups.txt`.

## Soak before finalise

Between the Kafka broker roll (the `services.kafka-version` pin move) and its `finalise` (the `metadata.version` bump), run the cluster at the new version under normal ingest for 24 hours by default. Watch:

- consumer lag on every `<source>_land` topic, which should fall back after each broker restarts
- under-replicated partitions
- ClickHouse's merge backlog, using the same `system.merges` query `dfe-ops upgrade preflight`'s ClickHouse check runs (`elapsed > 300s` by default)
- insert errors: `FailedInsertQuery` against `InsertedRows` in the otel-collector's ClickHouse metrics
- KEDA quiet (no unexpected scale events) and Cruise Control quiet (no `KafkaRebalance` in progress, the same check `dfe-ops upgrade preflight` runs)

A problem during the soak ends it early. Roll back. The metadata version is still held at the old line in `infra/kafka.yaml`, and the finalise marker is written once `apply --finalise` runs, and not before. So `dfe-ops upgrade rollback --deploy <deploy> --to <stack before the roll> --push` reverses the `services.kafka-version` pin and `target_revision` like any other step, and Argo CD reconciles the brokers down. Its live metadata check confirms nothing moved the metadata version by another path.

## Finalising after the soak

By the time the soak is over `pins.yaml` names the target, so the finalise run names where the upgrade started. Create the backup marker again first:

    dfe-ops upgrade apply --deploy <deploy> --from <stack before the upgrade> --finalise --push

The walk re-runs every stage's checks, finds the pin, the retarget and the broker roll done, and reaches the finalise-bearing move. For `services.kafka-version` it first checks every Kafka CR reports the new `status.kafkaVersion`, and leaves the finalise `[PENDING]` until it does, so a `--finalise` in the same run that rolls the brokers finalises nothing. Then apply asks `soak complete -- run finalise now: <note>` (`[y/N]`, or auto-yes under `--yes`).

On yes it runs the step's finalise program. For `services.kafka-version`, that drops the `kafka.metadataVersion` hold from `infra/kafka.yaml`, so Strimzi raises the metadata version to the new Kafka version's default once Argo syncs. It then records the key and an ISO-8601 timestamp in `upgrades/<from>-to-<to>.finalised`, commits and pushes both, and waits for every Kafka CR's `status.kafkaMetadataVersion` to reach the new line.

On no, or when `infra/kafka.yaml` has a `kafka.metadataVersion` the deployer set by hand, it prints `[PENDING]`, writes no marker, and the run isn't aborted. A finalise note with no program falls back to the operator's confirmation alone. Without `--finalise`, apply prints `finalise pending (manual, after a soak): <key>: <note>` and moves on.

`--stop-before <stage-key>` stops the walk before a named `upgrade-order.yaml` stage (such as `30-services`) and skips that stage's hooks, finalise notes and waits, and everything after. The component versions stay moved, because the first stage moved the whole pin.

The per-stage confirm still applies to the stages that run, unless `--yes`. `--dry-run` prints each command, a reached finalise and a `--stop-before` halt included, and touches nothing.
