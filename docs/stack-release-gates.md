<!--
  Project:      dfe-infra
  File:         docs/stack-release-gates.md
  Purpose:      How a hotfix stack is cut, and the gates a stack records before
                its tag.
  License:      BUSL-1.1
  Copyright:    (c) 2026 HYPERI PTY LIMITED
-->

# Hotfix stacks and recorded gates

A hotfix stack moves only the apps named with `--hotfix` (one or more) and holds every other pin, the content images and every other chart. Gates are recorded against a stack before its tag, and `release-gate` requires the ones that apply. The cut itself, the maturity ladder and `release-gate` are in [cutting-a-stack.md](cutting-a-stack.md).

For a critical security or stability fix, the app publishes a direct `vX.Y.Z` hotfix release, and a patch stack pins it beside every other app's current pin:

    python3 scripts/dfe-stack cut <version> --from <previous> --hotfix dfe-engine=<tag> --reason <CVE or incident id>

Only the hotfix apps and their charts move, and each app's tag and reason go into the stack's `hotfix:` block. The cut refuses an rc tag, a missing `--reason`, `--apps` alongside it, or a maturity below `release`.

## Recording a gate before the tag

Before the stack can be tagged, the minimum gate runs against a deployment of it: bootstrap smoke, the core data path and self-monitoring. Record the run:

    python3 scripts/dfe-stack record-gate --stack <version> --kind hotfix-minimum --run <run URL or cycle id> --result pass

`release-gate` refuses a hotfix stack until a passing `hotfix-minimum` entry names exactly the pinned hotfix digests. A digest moved after the run makes that entry stale.

`record-gate` writes one entry under the stack's `gates:` block. It holds the kind, the result, the run reference, the date, and the image digests the run checked, which it reads from the stack itself. A tagged stack is frozen, so the gate is recorded before the tag.

The four kinds of gate:

- `hotfix-minimum` covers the hotfix apps. `release-gate` requires it on any stack with a `hotfix:` block.
- `ga-full` covers every pinned DFE image digest. `release-gate --require-ga-gate` requires it at `release` maturity.
- `upgrade` covers every pinned DFE image digest, for one `--from` edge in `stack.previous`. `release-gate` warns on each untested edge at `release` maturity, and fails once `REFUSE_UNTESTED_EDGES` is on.
- `cloud` covers every pinned DFE image digest. `release-gate --cloud-baseline` with no stack named takes the newest stack at or below the candidate with a passing `cloud` entry on its digests as the baseline. None fails a release and warns below it. The candidate can be its own baseline, and then nothing is compared: after recording its `cloud` gate, change no cloud input before the merge.

`--cloud-baseline <version>` names a baseline by hand and needs no `cloud` entry.

An `upgrade` gate runs before the tag too. Run the upgrade from the cut PR's branch with `dfe-ops upgrade apply --deploy <dir> --to <stack> --target-revision <the PR's head commit> --push`, because Argo can't resolve a stack tag that doesn't exist yet. Record the result on the branch, then merge:

    python3 scripts/dfe-stack record-gate --stack <version> --kind upgrade --from <previous> --run <run URL or cycle id> --result pass

The release cutter records a `cloud` gate the same way, `--kind cloud` on the branch, once the cloud test cycle passes on the cut. A tagged stack takes no entry.

Once the tag exists, run `dfe-ops upgrade apply --deploy <dir> --to <stack> --target-revision <stack> --push` again to move the cluster secret onto the tag. A secret left on a commit makes the next upgrade refuse until `--target-revision` names a ref.

The release workflow passes `--require-ga-gate` once the repository variable `DFE_REQUIRE_GA_GATE` is `true`. A cut never carries `gates:` or `hotfix:` forward, because both describe the stack they were written for.
