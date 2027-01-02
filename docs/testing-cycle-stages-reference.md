# Cycle stages, one by one

What each stage of the [validation cycle](testing-cycle.md) wraps, and what it gates on. The cycle runs `capacity-check`, `preflight`, `stack-deploy`, `verify` and `teardown` in this order, and each is also a `dfe-ops` subcommand. `--skip-capacity-check` and `--skip-preflight` turn off the first two. `acceptance` runs only with `--acceptance-suite <suite>`, and `ui` only with `--ui-repo`, which needs `--e2e`. `--keep` skips `teardown`. `refresh` is a standalone command and not a cycle stage.

## `capacity-check`

- Wraps: `--lane k8s` reads allocatable minus scheduled requests, and `--lane docker` reads the daemon host's available memory.
- Gate: the mode's `lane_floor` in `scripts/profiles.py`. A breach REJECTS the lane, and `--watch` keeps checking as a lane runs so the newer lane aborts instead of the host swapping.

## `preflight`

- Wraps: read-only kubectl against the target.
- Gate: [the cluster contract](testing-cycle.md#the-cluster-contract-vanilla-rancher-and-preflight).

## `stack-deploy`

- Wraps: the offline pin, drift and render preflight, the Strimzi stored-version read of the target cluster, then `bootstrap/bootstrap.sh` (Layer 0/1 and the Argo profile sync at the pinned stack).
- Gate: bounded readiness, and the 2 default E2E tests (receiver to ClickHouse data path, self-monitoring OTel).

## `verify`

- Wraps: `bootstrap/run-all-smoke-tests.sh`.
- Gate: readiness, auth, data, KEDA and integration.

The scale proof injects pressure through the shim twice:

- Phase 1 takes a throwaway Deployment from 1 to 2 and back to 1.
- Phase 2 takes every app whose ScaledObject has the shim trigger from its floor to one above and back, all at once.
- A ScaledObject with no shim trigger, or whose Deployment the profile does not run, is a reported SKIP. Slim skips phase 2 because `argocd/values/apps/dfe-receiver/profile-slim.yaml` clears the trigger.
- At scale-out the HPA's pressure reading must be at or over target, and each app must have written `scaling_pressure` rows.

UNPROVEN fails the stage like FAIL, and `DFE_KEDA_SCALE_TEST=0` skips the proof.

## `acceptance`

- Wraps: `onboarding` drives the setup wizard and first console session in Chrome (`--console-only` on a deploy that is set up). `flows` is the engine repo's live pytest suite over port-forwards. `source` is covered in [source-suite.md](source-suite.md), and so is `xdr`, the [detection replay](source-suite.md#the-detection-replay). A suite needing a source the deployment has goes through the pytest passthrough.
- Gate: `all` runs onboarding FIRST and stops on it, because a deployment nobody could have onboarded has failed whatever the data path then does. The wizard's screens come from the engine's `auth/setup-status`. A screen the deployment no longer asks for fails the stage.

## `ui`

Opt-in: `--ui-repo`, and it needs `--e2e`.

- Wraps: the onboarding runner signs in with the minted admin password, makes the forced password change and completes the wizard. Then every dfe-ui spec not tagged `@docker-only` runs over the gateway URL, with the suite's time budgets raised for a deployed stack (`--test-timeout-ms` 120000, `--expect-timeout-ms` 30000, `--nav-timeout-ms` 30000).
- Gate: a failed onboarding stops the run, and an engine serving no `/api/e2e` is rejected.

## `teardown`

- Wraps: `bootstrap/destroy.sh`. `--with-terraform` destroys the IaC state as well.
- Gate: leaves the cluster as preflight found it, or fails naming [what it left](deployment/on-prem.md#tear-down).

## `refresh`

Not a cycle stage. It runs the section on [upgrading a persistent deploy](testing-cycle.md#upgrading-a-persistent-deploy-instead-of-cycling-it).

- Gate: the tracked ref landed and every tracked Application is Synced and Healthy, then bounded readiness and the full smoke suite.
