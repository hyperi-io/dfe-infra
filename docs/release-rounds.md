# Release rounds

How a release candidate is tested, and how long each test takes. The loop each test runs is [testing-cycle.md](testing-cycle.md).

We test a release candidate in ROUNDS. A round is one candidate plus every proof run against it in parallel: the cloud-cycle legs ([backends](cloud-cycle.md#choosing-the-backend-for-one-run)), the k8s deploy, the docker stack, the dfe-ui deployed e2e and the `dfe-sweep` gating check. Nothing is fixed mid-round.

The docker proof of a candidate runs on a build host with `make stack VERSION=<candidate>` and `make ci`. The long-lived dfe-docker VM takes only GA stacks and their `.fix` releases, never a candidate.

Each find is recorded as it lands. A find that blocks a proof doesn't stop the round when a workaround for that cycle alone lets the other proofs continue, such as a manual reload or a hand-applied config. The workaround goes into the round's findings and is never shipped.

After the round we fix the WHOLE accumulated set, blocking and non-blocking alike, as one batch. The fixes run in parallel and merge without release trailers. Then each touched repo cuts ONE release and the stack cuts ONE new candidate. A find too big or risky for that batch becomes an issue labelled `next-patch`, which `dfe-sweep` schedules without gating, and never re-opens the candidate.

The next round re-runs the proofs the batch can affect, and no others. A batch touching several components re-runs the union of their rows.

Each row lists the proofs a change re-runs:

| Changed | Re-run |
|---|---|
| dfe-ui alone | dfe-ui deployed e2e, k8s deploy |
| dfe-engine | k8s deploy, docker stack, source-suite cloud legs |
| dfe-hyperdx | k8s deploy, docker stack, source-suite cloud legs |
| dfe-receiver, dfe-loader, the transforms | every cloud leg, docker stack, k8s deploy |
| dfe-infra charts or tofu | cloud legs on the touched backend, k8s deploy |
| pin bumps in versions.yaml alone | `dfe-sweep`, k8s deploy |

dfe-hyperdx re-runs the source-suite cloud legs because the `observe` step reads it.

`msk` is in no row unless its re-test is explicitly approved ([MSK runs last, and rarely](cloud-cycle.md#msk-runs-last-and-rarely)).

A round ends early for a find that blocks a proof and has no workaround, and for nothing else, such as the deploy itself broken or an AWS deny on the account. That find may cut a candidate early, because nothing else in the round can run until it's fixed.

## How long each proof takes

A full cycle, build to test to tear down, takes a while. The table gives the rough figure for each target.

| Target | Full cycle |
| --- | --- |
| AWS, default backends | about 2 hours |
| AWS with Amazon MSK | a lot longer |
| On-premises Rancher | ? |

Your mileage will vary. The region, how busy the cloud is that day, CI queues and which backends you turn on all move it. Plan on the rough figure, not to the minute.

The figures below are durations from the reference runs, not estimates. Cloud times move with the region and the backend, so read them as a guide. A whole cloud cycle takes a median 110 min (range 103 to 128 across 8 runs). The tables break it down in minutes, as medians with the range across runs, and `Runs` is the number of runs behind the figure.

Teardown is the long pole. Destroying the workloads, `tofu destroy` and the sweep of leftovers add up to a median 35 min, about a third of every cloud cycle. The KEDA scale proof is 13.6 of the 19.5 min smoke stage. The two Confluent Cloud sweeps were about 4 min longer than the Redpanda Cloud and ClickHouse Cloud ones.

A cloud cycle from setup to the smoke suite, in the order it runs. A row starting `of which` sits inside the row above it, so its minutes are already counted there:

| Step | Median [min] | Range [min] | Runs |
| --- | ---: | --- | ---: |
| Runner and tool setup | 1.9 | 1.6-2.8 | 8 |
| Guard preflight | 9.8 | 5.9-14.7 | 8 |
| `tofu apply` (cluster and backends) | 14.7 | 13.4-16.5 | 8 |
| Deploy plus the 2 default E2E tests | 18.0 | 16.4-24.3 | 8 |
| of which bootstrap | 6.3 | 6.2-7.8 | 8 |
| of which readiness gate | 7.4 | 7.1-8.1 | 8 |
| of which vertical-integration test | 2.6 | 1.9-7.7 | 8 |
| Smoke suite | 19.5 | 18.4-21.9 | 8 |
| of which KEDA scale proof | 13.6 | 13.4-13.8 | 8 |

A cloud cycle from acceptance to the end of teardown:

| Step | Median [min] | Range [min] | Runs |
| --- | ---: | --- | ---: |
| Acceptance, `source` suite | 4.7 | 4.5-5.1 | 5 |
| Acceptance, `edge` suite | 5.6 | - | 1 |
| Acceptance, `flows` suite | 12.6 | - | 1 |
| Acceptance, `all` suites | 16.4 | - | 1 |
| Diagnostics bundle | 3.0 | 2.4-3.4 | 5 |
| Destroy, workloads | 17.4 | 17.2-17.6 | 8 |
| Destroy, `tofu destroy` | 9.5 | 8.0-11.4 | 8 |
| Sweep of leftovers | 8.5 | 7.9-13.4 | 8 |

The other proofs, from the same runs. The k8s deploy figure is a fresh install, and the docker figures are the scenarios that passed.

| Proof | Median [min] | Range [min] | Runs |
| --- | ---: | --- | ---: |
| k8s deploy: fresh install, deploy plus 2 E2E tests | 10.6 | - | 1 |
| docker stack: `make ci` | 2.6 | - | 1 |
| docker stack: E2E, receiver to loader over gRPC | 1.6 | - | 1 |
| docker stack: E2E, complete single-node stack | 3.0 | - | 1 |
| docker stack: E2E, rules and hunts | 1.7 | - | 1 |
| docker stack: E2E, search, rule and hunt | 2.2 | - | 1 |
| Stack cut: PR checks, first start to last finish | 20.3 | 15.8-21.1 | 3 |
| Stack cut: Stack Release workflow | 1.1 | 0.7-1.2 | 3 |
| App release: dfe-engine, merge to tagged release | 24.4 | - | 1 |
| App release: dfe-hyperdx, merge to tagged release | 33.9 | - | 1 |
| App release: dfe-ui, merge to tagged release | 24.9 | - | 1 |
