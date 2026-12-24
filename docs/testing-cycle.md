# The validation cycle: create -> test e2e -> destroy

This is the loop we use to test a DFE deployment: on a development cluster, on a teammate's clone, on a production estate. It's the validation SSoT this repo owns. Everything estate-specific rides in a gitignored env file, so the committed repo runs the same cycle everywhere.

The cycle deploys, tests and destroys a stack, then runs again for the next change.

```mermaid
---
config:
  theme: base
  look: neo
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  flowchart:
    curve: linear
    nodeSpacing: 40
    rankSpacing: 64
    padding: 18
    wrappingWidth: 280
    htmlLabels: true
  elk:
    preset: modelOrder
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    nodeBorder: "#334155"
    clusterBorder: "#0072B2"
    edgeLabelBackground: "#FFFFFF"
  themeCSS: >-
    p{margin:0}
    .node[data-look] rect,.node[data-look] path,.node[data-look] polygon,.node[data-look] .outer-path{filter:drop-shadow(0 1px 2px rgba(15,23,42,.10)) drop-shadow(0 6px 14px rgba(15,23,42,.10))}
    .node rect{rx:10px;ry:10px}
    .cluster rect{rx:16px;ry:16px}
    .node .label div{min-width:150px}
    .node.decision .label div{min-width:0}
    .cluster[data-look] rect{filter:none}
    .nodeLabel{line-height:1.35}
    .nodeLabel b{font-weight:600;font-size:15px;letter-spacing:-0.01em}
    .nodeLabel span{font-size:12.5px;font-weight:400;color:#334155}
    .cluster-label span.nodeLabel{display:inline-block;background:#FFFFFF;color:#0B2A3F;border:1.5px solid #0072B2;border-radius:999px;padding:2px 12px;font-size:11.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase}
    .flowchart-link{stroke-width:1.75px}
    .labelBkg{background:transparent!important}
    span.edgeLabel{display:inline-block;background:#FFFFFF!important;color:#1E293B;border:1px solid #94A3B8;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:500}
    span.edgeLabel p{background:transparent!important}
    .label-icon{width:20px;height:20px;vertical-align:-4px;margin-right:6px}
    .icon-shape path[stroke-width="0"][fill="none"]{fill:#FFFFFF;stroke:#FFFFFF;stroke-width:12px;stroke-linejoin:round}
    .icon-shape p{background:transparent!important;color:#0F172A}
    .ingest .label-icon{color:#0E8A7D}
    .xform .label-icon{color:#7B4FB0}
    .load .label-icon{color:#0072B2}
    .bus .label-icon{color:#A8517F}
    .store .label-icon{color:#00785A}
    .ui .label-icon{color:#D9480F}
    .ext .label-icon{color:#64748B}
---
flowchart TB
    accTitle: L4 Detail -- The validation cycle
    accDescr: capacity-check asks whether the lane may start, preflight checks the cluster read-only, stack-deploy bootstraps and syncs the stack and runs the readiness gate and two E2E tests, verify runs the smoke suite, and teardown destroys it. The cycle repeats per change.
    subgraph check["Check"]
        direction LR
        capacity("<b>capacity-check</b>")
        preflight("<b>preflight</b><br/><span>read-only</span>")
        capacity --> preflight
    end
    subgraph prove["Deploy and prove"]
        direction LR
        deploy("<b>stack-deploy</b><br/><span>readiness, 2 E2E</span>")
        verify("<b>verify</b><br/><span>smoke suite</span>")
        teardown("<b>teardown</b>")
        deploy --> verify --> teardown
    end
    check --> prove
    check <-.-|next change| prove
    class capacity,preflight,deploy,verify,teardown part
  classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
  classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
  classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
  classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
  classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
  classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
  classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
  classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
  classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
  classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
  classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
  style check fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style prove fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- The validation cycle. Optional acceptance and ui stages run between verify and teardown, and `--keep` skips the teardown.* Up: [dfe-infra documentation](README.md).

One command runs the whole loop: capacity check, preflight, deploy with the E2E tests, smoke, then destroy. `--skip-capacity-check` and `--skip-preflight` leave out the first two, and the mode defaults to `scale`.

```bash
python3 scripts/dfe-ops cycle --mode single \
    --kubeconfig .tmp/target.kubeconfig --env-file bootstrap/.env
```

A dev/test deployment is ephemeral by design. Create it, test it, destroy it, redeploy it in another mode, without asking anyone. The one exception is a resident reference deployment, pinned to a version and updated by hand after an extended stable-release period.

Each stage is a `dfe-ops` subcommand, so the cycle and the hand-run commands can't drift. The cycle exports `--kubeconfig` as `KUBECONFIG` to every stage so they all aim at the SAME cluster (by hand they use your current context, so check it first). A failed deploy still destroys, because a broken cycle mustn't strand a half-stack. `--keep` skips the destroy, on a dev cluster alone.

The rest of the cycle's detail sits in these pages:

- [testing-cycle-stages-reference.md](testing-cycle-stages-reference.md): what each stage wraps and gates on.
- [source-suite.md](source-suite.md): the post-deploy source tests.
- [release-rounds.md](release-rounds.md): how a release candidate is proven, and how long each proof takes.
- [cloud-cycle.md](cloud-cycle.md): batching, unattended cloud runs, the edge stage and the managed backends.
- [failure-evidence.md](failure-evidence.md): what the readiness gate rejects, and what a failed stage leaves to read.

## Upgrading a persistent deploy instead of cycling it

A reference deploy isn't cycled. Destroying it is the whole thing we don't want. Argo tracks a git ref there, so a `git push` to that ref IS the upgrade, and `refresh` is the other half. It hard-refreshes every Application so the pushed commit lands at once instead of at the next poll. It waits until every tracked Application is Synced and Healthy with no operation still running. Then it re-tests the deploy with the [readiness gate](failure-evidence.md#what-the-readiness-gate-refuses) and the `verify` smoke suite. Without that wait the gate exits on its first clean poll, which is the old revision's pods.

```bash
python3 scripts/dfe-ops refresh --mode slim \
    --kubeconfig .tmp/target.kubeconfig --env-file bootstrap/.env
```

It deploys nothing and tears nothing down. `--readiness-timeout` bounds the sync wait and the gate separately. `--skip-verify` stops after the gate, which shows the deploy is Ready but not that it works. It's the one path needing no namespace. The smoke stage runs inside the app namespace, so `refresh` otherwise won't start when neither `--env-file` (`DFE_NAMESPACE`) nor `--namespace` names one, and every namespaced suite would fail on `namespaces "dfe" not found`.

## The env-file contract

Everything estate-specific (addresses, domains, storage class, secrets endpoints) lives in ONE flat `DFE_*` env file. The committed [bootstrap/local.env.example](../bootstrap/local.env.example) is the template, with placeholder values (RFC 2606 domains, RFC 5737 addresses). The filled copy (`bootstrap/.env`) is gitignored and distributed out-of-band, e.g. as a Bitwarden secure note.

The whole onboarding:

1. `git clone` this repo.
2. Get the deployment's `.env` out-of-band -> save as `bootstrap/.env`.
3. Get a kubeconfig (`python3 scripts/dfe-ops kubeconfig --node <addr> --vault-path <kv path of the node SSH key> --out .tmp/target.kubeconfig`, or from whoever runs the cluster).
4. `python3 scripts/dfe-ops cycle --mode single --kubeconfig .tmp/target.kubeconfig --env-file bootstrap/.env`

No step edits a tracked file. If a value belongs in git, it isn't estate-specific. If it's estate-specific, it belongs in `.env`, never both. Two settings live there and nowhere else: `DFE_SKIP_PLATFORM_CHECK=true` installs onto a cluster outside `platform.kubernetes`, warning as it goes, and `DFE_LOCAL_PATH_DIR` puts the local-path-provisioner's volumes somewhere other than upstream's `/opt/local-path-provisioner`, for nodes that keep their data off the root filesystem. Unset is upstream's behaviour, and an adopted StorageClass ignores it.

## The cluster contract ("vanilla Rancher") and preflight

The product rule: assume a vanilla Rancher/RKE2 cluster and BRING what the stack needs. "Vanilla" means the things bootstrap CAN'T create. Everything else (cert-manager, ESO, Argo CD, MetalLB, local-path storage) is detect-or-install: an existing operator is adopted, an absent one installed. What bootstrap installed is the exception. A re-run upgrades it in place to the pinned chart and flags, and preflight previews that as UPGRADES.

What the cluster must supply:

| Contract item | Why | Preflight check |
| --- | --- | --- |
| Reachable API server inside the stack's `platform.kubernetes` (versions.yaml) | the deploy target, and the support window | FAIL below the floor, as `bootstrap/check_platform.py` does at bootstrap |
| The `ImageVolume` feature gate on a cluster below 1.35, when the stack pins the DocumentDB operator | the operator mounts its extension as an image volume, so its pods fail to start without it | FAIL unless the API server's `/metrics` reports it on, or `DFE_IMAGE_VOLUME_ENABLED=true` is set, as bootstrap does |
| An API server leaf the engine's cnsa2 profile takes (ECDSA P-384, SHA-384), or the `engineTls.exceptions.kubernetes` entry `common.yaml` sets by default | the engine refuses any other chain. EKS serves RSA 2048 and RKE2 ECDSA P-256 | WARN where the running engine has no entry and the leaf needs one |
| Admin-ish RBAC (create ns/CRD/clusterrole/deploy/secret) | bootstrap installs operators | FAIL if not |
| >= 1 Ready node (3 for `scale`) with headroom | scheduling | WARN under guidance floors |
| On `scale` with Redpanda, a node for each broker (3) | its operator keeps two brokers off one node, so the rest stay Pending | WARN |
| The workload node label, when the overlay selects on one | pods sit Pending forever without it -- looks like a chart fault, is the wrong cluster | FAIL if no Ready node has it |
| A default StorageClass -- or none at all | PVCs. Bootstrap falls back to local-path when absent | WARN/FAIL as applicable |
| A LoadBalancer path on cloud targets | on-prem gets MetalLB from bootstrap, pooled on `DFE_GATEWAY_IP`, `DFE_RECEIVER_IP` and `DFE_TUNNEL_ADDRESS` | WARN |
| No Strimzi CRD storing a version the 1.x operator no longer serves (`status.storedVersions` other than `v1`, e.g. `v1beta2`) | the 1.x operator chart cannot apply over it, so no Kafka broker starts and the readiness gate times out | FAIL naming each CRD and the `kubectl delete crd <name>` that clears it |
| Pull access to the image registry | image supply | WARN (from the operator's machine) |

The Strimzi check runs in `preflight` and again in `stack-deploy` just before `bootstrap.sh`, so a deploy without the cycle is rejected as well. A cluster with a live Kafka needs `dfe-ops upgrade preflight` instead. `stack-deploy --check-only` contacts no cluster and skips it, and a CRD list that cannot be read is a WARN.

Check any cluster read-only before touching it:

```bash
python3 scripts/dfe-ops preflight --mode scale --env-file bootstrap/.env \
    --require-label dfe.hyperi.io/workload=dfe
```

On a shared cluster with nodes that lack the workload label, preflight fails that check. That's the wrong-cluster trap it exists to catch.

## Targets: on-prem and cloud by parameter

The cycle is target-neutral: the target is (kubeconfig + env file), nothing else.

- On-prem Rancher/RKE2 (the baseline we start from): as above.
- AWS (and other clouds): `tofu apply` the environment first, then either `--from-terraform terraform/environments/aws` (reads the outputs) or an `.env` exported from them. Cloud deltas live in the env file (`DFE_STORAGE_CLASS=gp3`, cloud LB, workload-identity annotations), and the cycle itself is identical. **A cloud test deployment is destroyed the same day, no exceptions.** The cycle destroys by default. When it was provisioned via `--from-terraform` the destroy stage runs the IaC destroy as well (`teardown --with-terraform`), so the control plane and nodes are destroyed along with the DFE workloads.

A throwaway cluster on the machine you run it from comes from `dfe-ops kind up --ref <ref> --mode single --env-file bootstrap/.env`. In order, it:

- creates the cluster on a docker network of its own
- has the cluster CA sign each kubelet's serving certificate (kind's default has no IP SAN, which metrics-server rejects)
- adds the StorageClass the `local-dfe` overlay asks for, and two front-door addresses from that network for bootstrap's MetalLB
- runs the ref's `stack-deploy` from a checkout of it, with Argo pinned to the resolved commit

`DFE_*` comes from the env files alone. DNS, an external deploy repo and CA persistence are forced off. single and slim need no env file at all, because the published images pull anonymously and nothing those tiers deploy reads a secrets store. Pass one for a private chart repo, scale's store, or a private mirror.

On Linux the front door answers from the host. On Docker Desktop use the port-forwards `acceptance` and `ui` open. `kind status` reports health, and `kind down` removes the cluster, its network and `.tmp/kind/<name>`, then confirms each is gone. Both stop when docker points at a different daemon from the one `kind up` used.

## What the stages run

What every stage wraps and the gate it must clear is in [testing-cycle-stages-reference.md](testing-cycle-stages-reference.md).

| Stage | What it does |
| --- | --- |
| `capacity-check` | Rejects a lane the host has no room for, on by default |
| `preflight` | Read-only kubectl check of the cluster contract |
| `stack-deploy` | Bootstraps, syncs, then runs readiness and 2 E2E tests |
| `verify` | Runs the smoke suite |
| `acceptance` | Onboarding, flows and source suites on the deploy |
| `ui` | Opt-in dfe-ui specs over the gateway URL |
| `teardown` | Destroys the stack, and the IaC state on request |
| `refresh` | Not a cycle stage: upgrades a persistent deploy |

The post-deploy source tests, `acceptance --suite source`, test that an operator can add a source and watch it work. Run them on demand after a deploy, here and on docker through dfe-docker's `make test-source`. `--source-case` picks the case, and [source-suite.md](source-suite.md) says what each one does and what proves it.
