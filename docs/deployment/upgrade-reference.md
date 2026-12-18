# Upgrade reference

Component notes behind [upgrades.md](upgrades.md): how `dfe-ops upgrade` migrates old value keys, holds Kafka back for a soak, converts the Strimzi CRDs and moves the dfe-hyperdx document store.

## Value-key migration

`dfe-ops upgrade migrate-values --deploy <dir>` writes the thin-chart keys beside a deploy repo's older value keys and commits nothing. `--check` writes nothing and exits 1 while a key is left to carry or needs a hand edit. It belongs to the step that crosses `since` in `values-migrations.yaml`. A dfe-extras overlay with an old key and no thin-chart key beside it fails the render and names this command.

`helm/charts/dfe-extras/files/values-migrations.yaml` holds the rules. The older charts named each object `{project}-{component}`. From `since` the thin charts name it `fullnameOverride`, else the chart's own name. A deploy repo nothing rewrites then renames every per-config workload, prunes the fetcher's cursor claim, moves the transforms' consumer groups and empties their file sets. Three readers take the rules from that one file:

- `dfe-ops upgrade plan` lists each hit and reports BLOCKED on a `refuse` rule.
- `dfe-ops upgrade apply` writes each new key beside its old one before the retarget, and drops a `move` rule's old key at `--finalise`. `migrate-values` does the same write on its own.
- dfe-extras' `valuesMigrationGuard` fails the render of an overlay carrying an old key with no new key beside it, for each rule with a `guard`.

Each rule has these keys:

- `from`: the old key, or several as a comma-separated scalar. `to`: the new key, which every kind but `refuse` and `report-dropped` needs.
- `kind`: one of the six below.
  - `move`: the new key takes the old one's value, and `--finalise` drops the old.
  - `copy`: the same, and the old key stays because something still reads it.
  - `derive-identity`: the new key is `prefix` plus the old value, and the old stays.
  - `derive-entries`: an `enrichment_tables` entry for each table file, at `dir`.
  - `refuse`: the plan is BLOCKED until a person takes the key out.
  - `report-dropped`: the thin charts read nothing in its place.
- `prefix`: for `derive-identity`, the text put before the old value.
- `shape`: `list` wraps a one-line old value as a one-item list under the new key.
- `dir`, `dirKey` and `legacyDir`: for `derive-entries`, where the new entries mount, the key that moves the old mount, and the old mount path.
- `why`: the reason the rule exists, for the plan's report.
- `apps`: the `deploy.service` names it applies to, or `*` for every one.
- `files`: overlays (`values/*-values.yaml`), and `common` (`infra/common.yaml`) where named. The default is overlays.
- `unless`: `pinned-override`, on a `refuse` rule. An `image.tag` or `image.digest` equal to the half of pins.yaml's `overrides.apps` entry for the file's service that `dfe-stack resolve --emit-values` writes is a deliberate pin, so it isn't refused.
- `guard`: `empty` fails the render while the old key holds a value and the new key none. `equal` fails it while the old key holds a value the new key differs from, for a new key an integration layer always sets.

The file holds maps and scalars only, so the stdlib reader `dfe-ops` uses (`scripts/yaml_subset.py`) reads it as Helm does. A list is a comma-separated scalar.

## Kafka version moves

When the plan moves `services.kafka-version` on a Strimzi cluster, `apply` holds Kafka back. The first stage that moves an Argo-managed component writes `kafka.metadataVersion` (the live `status.kafkaMetadataVersion`) and `kafka.version` (the FROM version) into the deploy repo's `infra/kafka.yaml`, each marked `# dfe-ops upgrade hold`. Unpinned, Strimzi raises the metadata version the moment the roll finishes, which ends the soak before it starts.

The stage that carries `services.kafka-version` drops the version hold, the brokers roll under the old metadata version, and `apply` waits for every `status.kafkaVersion` to read the new one. Then soak, 24 hours by default ([upgrade-rollback.md](upgrade-rollback.md#soak-before-finalise)). A rollback during the soak takes the brokers back. `dfe-ops upgrade apply --deploy <dir> --from <stack> --finalise --push` asks whether the soak is over, drops the metadata hold and writes the finalise marker. That step is one way.

`apply` reads the brokers first. Brokers on neither the FROM nor the TO version, disagreeing Kafka CRs, or a CR with no metadata version stop the run with nothing committed.

A version bump can fail with `Apply failed with 1 conflict: conflict with "fabric8-kubernetes-client"`, when Helm's prior apply owns a field the Strimzi operator also writes. Resolve it with `kubectl apply --server-side --force-conflicts --field-manager=helm -n <namespace> -f <rendered manifest>`, but when the rendered value matches the live one, and not otherwise. Never force through a field the operator computes.

## The dfe-hyperdx document store

dfe-hyperdx keeps its state in a DocumentDB cluster that the DocumentDB operator runs on CloudNativePG (`helm/charts/documentdb`), in the `cnpg` namespace.

Between DocumentDB releases the upgrade is in place and two-phase. The binary moves first, with `documentdb.version` and the extension, gateway and postgres images in the chart's values, and reverting them rolls it back. The schema moves only when `spec.schemaVersion` is set. That runs `ALTER EXTENSION documentdb UPDATE` and can't be undone, and the chart sets none. See the [DocumentDB operator's upgrade runbook](https://github.com/documentdb/documentdb-kubernetes-operator/blob/1.0.0/docs/operator-public-documentation/preview/operations/upgrades.md).

The operator mounts the extension as an image volume, which needs the Kubernetes ImageVolume feature: on from Kubernetes 1.35, and behind a feature gate on 1.34.

CloudNativePG 1.29 is end-of-life upstream, and 1.29.3 its last release.

## Strimzi CRD conversion

The Strimzi 0.x to 1.x lift converts the stored version of ten CRDs: `kafkas`, `kafkanodepools`, `kafkatopics`, `kafkausers`, `kafkaconnects`, `kafkaconnectors`, `kafkabridges`, `kafkamirrormaker2s` and `kafkarebalances` in `kafka.strimzi.io`, and `strimzipodsets.core.strimzi.io`. Once converted they store `v1` alone, and there's no conversion back. To check by hand, read `.status.storedVersions` from `kubectl get crd <name> -o json`, the field `check_strimzi_conversion` in `scripts/dfe_ops_upgrade.py` reads.
