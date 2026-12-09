<!--
  Project:      dfe-infra
  File:         docs/cutting-a-stack.md
  Purpose:      What a DFE stack version is, how to cut one, and how it reaches
                every deploy target.
  License:      BUSL-1.1
  Copyright:    (c) 2026 HYPERI PTY LIMITED
-->

# Cutting a stack version

A stack version is one certified set of pins: every DFE app, every backing service, every operator, each at an exact version and digest. `versions.yaml` is the SSoT and everything else is a projection of it.

Cut one with:

    python3 scripts/dfe-stack cut <version> --dry-run
    python3 scripts/dfe-stack cut <version>

## What `cut` does

It clones the `--from` block (default: `current`) as the TEMPLATE, so a key can't be dropped by omission. Then for each DFE-owned app it resolves the newest published tag the new stack's maturity takes and repins the matching digest.

Below `release`, that's the newest of the app's `vX.Y.Z-rc.N` and plain `vX.Y.Z` tags. A changed app gets its rc, and an untouched app keeps its last release. At `release`, only plain `vX.Y.Z` count, because a release ships promoted builds.

`stack.previous` is derived, not cloned. The `--from` block is the new version's predecessor, so `cut` re-points it there and `check-upgrade` reports the consecutive path as verified without a hand edit. A `release` cut from a candidate also names the last release, so a deployment on it moves in one edge.

A content repo recorded by commit rather than tag (dfe-docker cuts no per-stack tag) is re-resolved at its `main` head, and the comment above the pin is rewritten to cite that commit's date and subject. Every other pin keeps the comment it was cloned with, so a moved app or tag needs its evidence rewritten by hand before `check_pin_evidence.py` passes.

Third-party pins come across untouched. Those are Renovate's to move, and several are deliberately held below a ceiling: the ClickHouse LTS line, the Kafka version strimzi supports. A cut is about OUR components catching up. It doesn't override a policy gate.

| flag | effect |
|---|---|
| `--from` | stack to clone from (default `current`) |
| `--maturity` | alpha, beta, rc or release (default: inherit) |
| `--apps` | move only these, the rest hold at their `--from` pins |
| `--replace-withdrawn` | re-cut a withdrawn version under the same name (see below) |
| `--hotfix app=vX.Y.Z` | cut a hotfix release that moves only this app (repeatable, see below) |
| `--reason` | the CVE or incident id a `--hotfix` fixes |
| `--dry-run` | print the plan, write nothing |

Output names every app as MOVED or held, with the reason, so you review the cut as a diff instead of trusting it.

## What it rejects

- A version that exists, unless it's withdrawn and `--replace-withdrawn` is given.
- `--replace-withdrawn` on a version that is missing or not withdrawn, or with `--from` naming the withdrawn stack itself.
- An app whose `apps.<name>` pin is missing from the source block.
- Writing anything when the `current:` pointer can't be moved, so a cut is never half-written.
- A release cut that would carry any DFE-owned pin that is not a plain `vX.Y.Z`. That covers every app and every pin suite.yaml names, held and cloned ones too. dfe-docker's commit pin is exempt.

An app with no published release is HELD, not fatal, so a cut never stalls on an app that hasn't shipped. A registry failure that isn't a missing package DOES stop the cut, so auth or network trouble never reads as "unpublished".

A released stack is frozen. Once a stack's git tag exists, its block in `versions.yaml` and its `constraints/<version>.yaml` are the record of what shipped. `dfe-stack refresh-digests`, `dfe-stack bump-app` and `resolve_pins.py --write` refuse to write to it, and `scripts/tests/test_stack_freeze.py` fails on any other edit. A digest or app move goes into the next cut. Renovate's propagate job runs `refresh-digests --skip-released`, which prints one line and exits 0 when `current` is tagged, so third-party digest moves wait for that cut as well.

## Withdrawn stacks

A `support: withdrawn` stack was pulled after its tag was cut. Environments may still run it, so it stays an upgrade source, but nothing upgrades onto it.

A cut FROM a withdrawn stack is `support: standard`. The comments on its `maturity:` and `support:` lines are dropped, because they explain the withdrawal, not the new candidate. The cut prints `support withdrawn -> standard` when it does this.

Cutting the withdrawn version again under the same name needs `--replace-withdrawn`:

    python3 scripts/dfe-stack cut <version> --from <version>-rc.<n> --maturity release --replace-withdrawn --dry-run

Before the normal cut it:

- splices the withdrawn block out of `versions.yaml`, with any comment directly above it
- rewrites every `stack.previous` that names it to the withdrawn stack's predecessors, because otherwise the candidate cut from the withdrawn block and the new release each name the other as predecessor, a cycle in the upgrade graph
- removes the withdrawn stack's constraints file, so the new one is cloned from `--from` rather than kept

The freeze test allows that `stack.previous` rewrite in a tagged block and no other edit, for a stack the `versions.yaml` at that block's tag records as withdrawn.

`--dry-run` prints each of these and writes nothing. The cut never moves `latest:` (the release workflow does that on a release tag) and never touches the withdrawn stack's git tag. That workflow publishes nothing for a version with a tag, so the withdrawn tag has to be deleted before the re-cut reaches `main`. The repo's tag ruleset blocks deleting any tag and has no bypass actors, so an org admin has to allow the deletion first.

## After the cut

`cut` moves the pins and the `current` pointer. Three checks finish the job:

    python3 scripts/dfe-stack compat-check --stack <version>
    python3 scripts/check_versions_drift.py --fix
    python3 scripts/dfe-stack release-gate --stack <version>

- `compat-check` validates the interdependency locks in `constraints/<version>.yaml`. `cut` clones that file from the source stack, so it exists. Review the rules rather than recreating them, because a lock is a property of the components and a component move alone invalidates one. An existing file is never overwritten.
- `check_versions_drift.py --fix` propagates the SSoT into the pin mirrors that Renovate can't reach (appset pins, `Chart.yaml` appVersions).
- `release-gate` fails a release-maturity stack that still has unpublished apps, a DFE-owned pin that is not a plain `vX.Y.Z`, or a DFE image whose pinned index lacks `linux/amd64` or `linux/arm64`. A deployment schedules onto arm64 (the AWS node pools) or amd64 (most on-prem nodes), and an image missing either pulls fine and dies at exec on the other. It fails an image whose `linux/arm64` SLSA provenance names a builder other than `linux/arm64`, because that half was built under QEMU emulation, and one with no provenance to show either way. It fails a dfe-transform-vector image whose `io.hyperi.vector.version` label is not `services.vector` less its image variant, because dfe-fetcher runs that Vector beside it.

At every maturity `release-gate` fails when `content.dfe-schemas` differs from the dfe-schemas the pinned dfe-engine's `uv.lock` locks. Move `content.dfe-schemas` to that locked version. It also fails when a pinned image or chart digest differs from what its tag resolves to now, so a tag moved without its digest fails on the pull request, not at Stack Release.

The architecture check reads each index from the registry by digest, through `docker buildx imagetools`, which needs no login because every DFE package is public. A registry it can't read fails the gate. Below `release` it reads only the digests.

`dfe-stack platforms --stack <version>` prints the same per-image verdict for any stack and exits 1 on a gap:

    python3 scripts/dfe-stack platforms --stack <version>

## Hotfix stacks and recorded gates

A critical security or stability fix can skip the rc round. The app publishes a direct `vX.Y.Z` hotfix release, and a patch stack pins it beside every other app's current pin:

<!-- docs-gate: off process -- the command names a stack tag -->

    python3 scripts/dfe-stack cut 2.2.4 --from 2.2.3 --hotfix dfe-engine=v1.23.4 --reason CVE-2026-49272

<!-- docs-gate: on process -->

Only the hotfix apps move, and each one's tag and reason go into the stack's `hotfix:` block. The cut refuses an rc tag, a missing `--reason`, `--apps` alongside it, or a maturity below `release`.

Before the stack can be tagged, the minimum gate runs against a deployment of it: bootstrap smoke, the core data path and self-monitoring. Record the run:

<!-- docs-gate: off process -- the command names a stack tag -->

    python3 scripts/dfe-stack record-gate --stack 2.2.4 --kind hotfix-minimum --run <run URL or cycle id> --result pass

<!-- docs-gate: on process -->

`release-gate` refuses a hotfix stack until a passing `hotfix-minimum` entry names exactly the pinned hotfix digests. A digest moved after the run makes that entry stale.

`record-gate` writes one entry under the stack's `gates:` block. It holds the kind, the result, the run reference, the date, and the image digests the run checked, which it reads from the stack itself. A tagged stack is frozen, so the gate is recorded before the tag.

| kind | covers | required by |
|---|---|---|
| `hotfix-minimum` | the hotfix apps | `release-gate`, on any stack with a `hotfix:` block |
| `ga-full` | every pinned DFE image digest | `release-gate --require-ga-gate`, at `release` maturity |
| `upgrade` | every pinned DFE image digest, for one `--from` edge in `stack.previous` | `release-gate` warns on each untested edge at `release` maturity, and fails once `REFUSE_UNTESTED_EDGES` is on |
| `cloud` | every pinned DFE image digest | `release-gate --cloud-baseline` with no stack named: the newest stack at or below the candidate with a passing `cloud` entry on its digests is the baseline. None fails a release and warns below it |

`--cloud-baseline 2.2.5` names a baseline by hand and needs no `cloud` entry.

An `upgrade` gate runs before the tag too. Run the upgrade from the cut PR's branch with `dfe-ops upgrade apply --to <stack> --target-revision <the PR's head commit>`, because Argo can't resolve a stack tag that doesn't exist yet. Record the result on the branch, then merge:

<!-- docs-gate: off process -- the command names a stack tag -->

    python3 scripts/dfe-stack record-gate --stack 2.2.6 --kind upgrade --from 2.2.5 --run <run URL or cycle id> --result pass

<!-- docs-gate: on process -->

The release cutter records a `cloud` gate the same way, `--kind cloud` on the branch, once the cloud test cycle passes on the cut. A tagged stack takes no entry.

Once the tag exists, run `dfe-ops upgrade apply --to <stack> --target-revision <stack>` again to move the cluster secret onto the tag. A secret left on a commit makes the next upgrade refuse until `--target-revision` names a ref.

The release workflow passes `--require-ga-gate` once the repository variable `DFE_REQUIRE_GA_GATE` is `true`. A cut never carries `gates:` or `hotfix:` forward, because both describe the stack they were written for.

## How a cut reaches each target

One cut serves every deploy target, because each one consumes a projection of the same block.

k8s reads `versions.yaml` directly. Bootstrap goes through `read_versions.py`, and the charts go through the appset pins that `check_versions_drift.py` keeps in step.

docker consumes it through the release artifact. `dfe-stack render --target docker` emits the `.env` pin fragment. The release workflow packs it into the signed OCI artifact `ghcr.io/hyperi-io/dfe-stack-manifest:<version>`. dfe-docker's `make stack VERSION=X.Y.Z` pulls it, from a local checkout when `DFE_INFRA_DIR` names one, else `oras pull`. It never falls back to `latest`.

## The maturity ladder

`alpha` -> `beta` -> `rc` -> `release`. A release-maturity stack alone may auto-advance the top-level `latest:` pointer, once every app is published and every DFE image has both architectures. Everything below release may hold unpublished or single-arch apps, which is what lets an rc exist with a component still in flight.

Repos use a different ladder. `rc` exists at this layer alone. It's the stage where the components come together and churn against each other, one level above any single repo.

An individual repo runs hyperi-ci's ladder instead, which is `alpha` -> `beta` -> `release` and lines up 1:1 with semantic-release's prerelease branches. A repo never cuts an `rc`. Where 1.1.1 is released and 1.1.2 is not ready, that repo ships `1.1.2-beta.N` off its `beta` branch and `main` keeps serving 1.1.1 to anyone pinning a stable version.

Both ladders end at `release`, and the shared vocabulary is deliberate. The one word that differs between the layers is `rc`. hyperi-ci's side of this is `docs/versioning-and-the-suite.md` in that repo. <!-- doc-paths: ignore -->

Related: [ci-maintenance-design.md](ci-maintenance-design.md) for how shared facts stay current, and [testing-cycle.md](testing-cycle.md) for testing a cut on a live cluster.
