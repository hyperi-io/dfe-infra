# Verification tiers -- T0 / T1 / T2

This is how we test a DFE version. The test surface is a MATRIX, and the three tiers name how much of it a given check covers. Use T0/T1/T2 in issues, PRs, commit bodies and here, not ad-hoc phrases.

The matrix has two axes. A cell is one (target x data-path) pair streaming through every stage into ClickHouse and read back.

- Targets, where the stack runs:
  - a. local: each interdependent repo cloned and run as a process on a dev machine (NOT a container, NOT k8s), against a local `dfe-deploy` clone, backed by the capped local ClickHouse + Kafka. See [each repo's local-dev doc](#local-dev-docs).
  - b. docker: the `dfe-docker` compose profiles.
  - c. k8s: dfe-infra (RKE2 + ArgoCD), across the three profiles `slim` / `single` / `scale`.
- Data paths, what flows:
  - otel: the OpenTelemetry path (collector -> `dfe.otel_*`).
  - dfe.main: the receiver/loader event path (Kafka -> `dfe.main`).

BOTH paths must land rows in ClickHouse and be read back. A `200` from a Service isn't evidence, but driving the product is (see [Driving the product](#driving-the-product----the-hard-rule)).

## The tiers

**T0 -- ITERATIVE (the daily inner loop).**

ONE persistent canonical deployment we NEVER tear down: the `scale`-profile deployment left running on a standing k8s cluster, the one that survives the slim -> single -> scale sweep, with stable DNS and stable logins. It's the one place we verify by hand.

- The fast check is the CORE data-path suite (`bootstrap/smoke-test-integration.sh`): a handful of events down each path, rows confirmed in ClickHouse.
- UI work drives Playwright here against live streaming data.
- Why `scale` and not `single`: scale has the most moving parts (a ClickHouse CLUSTER, HA Kafka) and surfaces bugs a single node hides. A test passing on single-node ClickHouse can fail against a cluster (distributed DDL, `ON CLUSTER`, keeper). We kick the tyres on the config with the most that can go wrong.

`dfe-ops verify` runs every smoke suite against the standing rig, the CORE suite included. Pass the deploy's `--env-file`, because without it the suite falls back to default namespaces and fails a healthy deploy. Where the receiver's http listener has an ingest credential, `DFE_SMOKE_INGEST_TOKEN` holds a token for it. `DFE_KEDA_SCALE_TEST=0` leaves out the KEDA scale proof, which is on by default:

    DFE_KEDA_SCALE_TEST=0 python3 scripts/dfe-ops verify --env-file bootstrap/.env

**T1 -- PER-TARGET (tens of minutes each).**

One target, both data paths, through every stage. Run the one that matches what you changed.

- T1a local: boot every interdependent repo as a process, both paths. The procedure is [dfe-engine `docs/local-dev.md`](#local-dev-docs) plus each repo's <!-- doc-paths: ignore --> local-dev doc. The local ClickHouse + Kafka come from the capped `local-services` daemons.

- T1b docker: `dfe-docker` up, both paths (its `make dev` and `make test-e2e`).

- T1c k8s: `dfe-ops cycle` for the profile (capacity-check -> preflight -> deploy + the two E2E paths -> smoke -> teardown), then Playwright against the standing rig.

      python3 scripts/dfe-ops cycle --mode single \
          --kubeconfig .tmp/target.kubeconfig --env-file bootstrap/.env

**T2 -- FULL (hours, the rc-cut GATE).**

Every matrix cell: all three k8s profiles, docker, local, both data paths each, UI-driven. This is the gate for cutting a release candidate, and nothing ships `rc.N` until T2 passes. Run the three k8s profiles in turn (leaving `scale` up as the T0 rig), then T1a and T1b:

    python3 scripts/dfe-ops cycle --mode slim   --kubeconfig .tmp/target.kubeconfig --env-file bootstrap/.env
    python3 scripts/dfe-ops cycle --mode single --kubeconfig .tmp/target.kubeconfig --env-file bootstrap/.env
    python3 scripts/dfe-ops stack-deploy --mode scale --kubeconfig .tmp/target.kubeconfig --env-file bootstrap/.env

## <a name="driving"></a>Driving the product -- the hard rule

We test every UI surface with Playwright, in ignore-SSL-errors mode (DFE serves edge TLS from a per-rebuild self-signed cluster CA). We analyse it from a HUMAN USER's perspective: layout, legibility, flow, does it look right AND work right, never "the element rendered" or a logical pass. We test every data path with live events streamed through every stage into ClickHouse and the rows read back. Clean up browsers and stray headless chromium after every run.

<a name="egress"></a>Testing egress, not rendering it. A deployment pointed at an external ClickHouse, Kafka, IdP, secret backend or OTel destination has an egress allow derived from that declaration. A rendered NetworkPolicy says nothing about reachability, because a default-deny drop looks exactly like a slow endpoint. `scripts/probe_egress.py` execs a TCP probe in the pod the policy selects and reports OK, REFUSED (packets arrived, egress is not the fault), TIMEOUT (what a drop looks like) or NO-PROBE. Run it after any deploy that declares an external service.

<a name="local-dev-docs"></a><a name="local-dev"></a>Local-dev docs: Each interdependent repo carries a local-dev `.md` (linked from its CONTRIBUTING) on running it locally and against the other repos: dfe-engine `docs/local-dev.md`, dfe-ui, dfe-hyperdx. The T1a target is exactly that path. <!-- doc-paths: ignore -->
