<!--
Project:   DFE (Data Fusion Engine) - product suite
File:      docs/deployment/aws-configuration.md
Purpose:   Reference for the AWS deployment: what the OpenTofu root builds,
           sizing and its locks, Kafka and ClickHouse choices.
Language:  Markdown
License:   see repository LICENSE
Copyright: HyperI / DFE contributors
-->

# DFE on AWS -- configuration

What the AWS root builds, how the dial sizes it, and the Kafka and ClickHouse choices behind it. The deploy steps are in [aws.md](aws.md).

- [What every deployment builds](#what-every-deployment-builds)
- [Sizing the deployment](#sizing-the-deployment)
- [Resolving sizing artefacts](#resolving-sizing-artefacts)
- [Sizing dials and locks](#sizing-dials-and-locks)
- [What the apply builds](#what-the-apply-builds)
- [Kafka and ClickHouse](#kafka-and-clickhouse)

## What every deployment builds

`terraform/environments/aws` builds an EKS cluster and hands it to the same bootstrap and Argo CD layers every other cluster uses. Layer 1 and Layer 2 are the same on AWS.

One file drives all of it, the deployment dial `deployment.yaml`. Copy it from `deployment.example.yaml` or let `dfe-ops init` write it ([wizard.md](wizard.md)). The account's state bucket is a one-off: run `terraform/environments/aws-state` once, before any deployment applies.

Each setting's default and the key that changes it:

| Setting | Default | Key |
|---|---|---|
| Node architecture | Graviton (arm64) | the resolver's `shape_ref` |
| Availability Zones | 3, range 2-6 | `network.az_count` |
| NAT gateways | one, shared | `network.nat`: `single` or `per-az` |
| Kubernetes API | private endpoint only | `endpoint.public`, `endpoint.allowed_cidrs` |
| S3 path | gateway VPC endpoint | always on |
| CloudTrail | on | tofu variable `cloudtrail.enabled` |

- Every node pool and the MSK brokers resolve to arm64. The cluster module rejects a `shape_ref` that resolves to anything else.
- The AZ count is locked once resolved ([locks](#sizing-dials-and-locks)). A Strimzi or MSK broker count steps up to at least the AZ count, so every zone gets a broker.
- Take `per-az` NAT when a zone failure or the cross-zone charge costs more than the extra gateways.
- The plan rejects a public Kubernetes API endpoint with no allow-list.
- The S3 gateway endpoint keeps S3 traffic off the NAT path at no extra charge.
- CloudTrail is one trail, described [below](#encryption-and-audit).

### Network

The receiver gets an NLB of its own, apart from the gateway's, because it takes terabytes a day and an NLB bills per GB processed ([aws.md](aws.md#receiver-ingress)). Everything DFE runs sits in the private subnets.

![L4 Detail -- DFE on AWS, ingress. Users reach the UIs through the gateway's internet-facing Network Load Balancer. Edge clients send events through the receiver's own NLB, which renders once senders are allowed, or the optional tunnel forwarder. All three sit in the public subnets, and the nodes and Amazon MSK brokers in the private subnets.](diagrams/aws-ingress-light.svg#gh-light-mode-only)
![L4 Detail -- DFE on AWS, ingress. Users reach the UIs through the gateway's internet-facing Network Load Balancer. Edge clients send events through the receiver's own NLB, which renders once senders are allowed, or the optional tunnel forwarder. All three sit in the public subnets, and the nodes and Amazon MSK brokers in the private subnets.](diagrams/aws-ingress-dark.svg#gh-dark-mode-only)

*Figure 1. L4 Detail -- DFE on AWS, ingress.* Up: [Deploying DFE with dfe-infra](README.md).

S3 traffic never pays the NAT gateway's per-GB charge. Image pulls the [registry cache](aws-operations.md#registry-cache) doesn't serve do, and so does a managed Kafka outside AWS.

![L4 Detail -- DFE on AWS, egress. S3 traffic from the nodes leaves through a gateway endpoint and never crosses the NAT gateway. Everything else bound for the internet, such as image pulls the registry cache does not serve and a managed Kafka outside AWS, leaves through the NAT gateway in the public subnets.](diagrams/aws-egress-light.svg#gh-light-mode-only)
![L4 Detail -- DFE on AWS, egress. S3 traffic from the nodes leaves through a gateway endpoint and never crosses the NAT gateway. Everything else bound for the internet, such as image pulls the registry cache does not serve and a managed Kafka outside AWS, leaves through the NAT gateway in the public subnets.](diagrams/aws-egress-dark.svg#gh-dark-mode-only)

*Figure 2. L4 Detail -- DFE on AWS, egress.* Up: [Deploying DFE with dfe-infra](README.md).

The toolbox instance, when enabled, sits in the private subnets too ([toolbox.md](toolbox.md)). Figures 1 to 4 are drawn from their YAML in `docs/deployment/diagrams/`. Regenerate each `.mmd` and its SVGs with `merrow graph render docs/deployment/diagrams/<name>.yaml --out docs/deployment/diagrams`.

### Cloud identity

Every controller that needs an AWS credential gets it through EKS Pod Identity. The cluster module binds the EBS CSI driver and Karpenter, and `terraform/modules/edge/aws` binds the AWS Load Balancer Controller, external-dns and, when `dns.public_zone` is set, cert-manager. cert-manager writes its DNS-01 records in the public zone alone, and external-dns writes both zones. The data workloads hold an AWS identity of their own too, so no DFE pod carries a static key.

![L4 Detail -- DFE on AWS, data identities. Three data workloads hold an AWS identity through EKS Pod Identity. ClickHouse writes its parts to its S3 object store, ESO and dfe-engine read and write secrets in Secrets Manager, and the otel collector reads the EKS audit and CloudTrail log groups in CloudWatch.](diagrams/aws-identity-data-light.svg#gh-light-mode-only)
![L4 Detail -- DFE on AWS, data identities. Three data workloads hold an AWS identity through EKS Pod Identity. ClickHouse writes its parts to its S3 object store, ESO and dfe-engine read and write secrets in Secrets Manager, and the otel collector reads the EKS audit and CloudTrail log groups in CloudWatch.](diagrams/aws-identity-data-dark.svg#gh-dark-mode-only)

*Figure 3. L4 Detail -- DFE on AWS, data identities.* Up: [Deploying DFE with dfe-infra](README.md).

![L4 Detail -- DFE on AWS, controller identities. Three cluster controllers hold an AWS identity through EKS Pod Identity. external-dns and cert-manager write records in the private and public Route 53 zones, Karpenter reads its SQS interruption queue, and the Load Balancer Controller creates the gateway and receiver NLBs.](diagrams/aws-identity-controllers-light.svg#gh-light-mode-only)
![L4 Detail -- DFE on AWS, controller identities. Three cluster controllers hold an AWS identity through EKS Pod Identity. external-dns and cert-manager write records in the private and public Route 53 zones, Karpenter reads its SQS interruption queue, and the Load Balancer Controller creates the gateway and receiver NLBs.](diagrams/aws-identity-controllers-dark.svg#gh-dark-mode-only)

*Figure 4. L4 Detail -- DFE on AWS, controller identities.* Up: [Deploying DFE with dfe-infra](README.md).

Not drawn: Karpenter's EC2 launches, the EBS CSI driver's identity for volumes, the MSK bootstrap job's for broker IAM auth, and the dfe-receiver and dfe-hunt-runner readers of the secrets dfe-engine writes.

Karpenter's controller policy is AWS's published one with two changes. The instance-profile lifecycle statements are dropped, because the module creates the profile, and the two profile reads stay. It adds a KMS statement, which the published policy lacks, so the controller can launch nodes with encrypted root volumes. It adds an `aws:SourceAccount` condition on the interruption queue too, which the published CloudFormation omits, so no other account's EventBridge rule can enqueue a forged interruption. The managed node group stays because Karpenter's chart keeps the controller off Karpenter nodes.

### Encryption and audit

The deployment has one KMS key, and the cluster module is its one policy owner. A sibling module that needs a grant passes the statement in through `key_policy_grants`, because a second `aws_kms_key_policy` on the same key would replace the whole policy. The account-root statement stays, so every IAM-side grant on the key keeps working.

The cluster module takes these grants, and each applies only when its condition holds:

| Grant passed in | When |
|---|---|
| CloudTrail's statements | `cloudtrail.enabled`, under either sink |
| MSK broker log delivery | `kafka.provider: msk` and the `otel` sink |

The other providers emit no broker log for CloudWatch.

`cloudtrail.enabled`, a tofu variable and not a dial key, is on by default and builds one trail for the deployment's region, with management events only and global service events included.

- The bucket is versioned and encrypted under the deployment key, with AWS's documented policy scoped to this trail's ARN. Objects expire after `telemetry.retention_days`.
- The CloudWatch log group is kept `telemetry.forced_retention_days` under the `otel` sink, where the collector reads it into the otel database. It is kept `telemetry.retention_days` under `cloudwatch`.

Versioning means a principal with `s3:DeleteObject` can't remove a trail file with nothing to recover it from. It stands in for Object Lock, which can't be turned off once enabled and in compliance mode blocks the ephemeral teardown.

### external-dns

external-dns publishes what the gateway chart marks and nothing else. Its sources include Gateway API routes, and the Gateway admits routes from every namespace. Without a filter, anyone with namespace-level access could attach an HTTPRoute to the wildcard listener and get a name published under your domain with a public certificate behind it. So the addon sets `annotationFilter: dfe.hyperi.io/publish-dns=true`. `helm/edge/gateway` writes that annotation on every route it renders and on the managed proxy's Service. A route from a deploy-repo overlay is published when it has the same annotation.

external-dns runs `policy: sync` with a per-deployment `txtOwnerId` (`argocd/appsets/layer1-addons.yaml`), so a deleted Service or Ingress has its record removed. The chart's default, `upsert-only`, never deletes anything it published. Sync covers every teardown except `tofu destroy` itself. There the EKS cluster and every node go down in the same run, so whatever external-dns last published stays in the private zone with no controller left to clean it up.

`terraform/modules/kubernetes-cluster/aws/dns.tf` has a destroy-time cleanup for that case. It empties the zone of everything but its apex NS/SOA pair, using the `aws` CLI directly, before the zone is destroyed. It runs under whatever AWS identity `tofu destroy` is using. The one extra prerequisite is the `aws` CLI on the machine running the destroy. The cluster module's destroy-time sweep of leaked CNI network interfaces (`eks.tf`) needs it as well, and a destroy without the CLI fails.

## Sizing the deployment

Every AWS-relevant field in `deployment.example.yaml` is documented inline, with a worked `cloud_aws:` block near the bottom. Four dial keys decide the size.

The four keys:

- `sizing.ingest_gb_per_day` takes GB/day, or blank. Blank gives the tyre-kick floor, the smallest size that runs the profile without an out-of-memory kill. It reports whatever throughput it handles and doesn't target one.
- `sizing.focus` takes `economy` (40%), `balanced` (60%) or `performance` (100%) headroom over the sized peak. None of the three trades away RF3 or `min.insync.replicas=2`.
- `kafka.controller_pool` takes `combined` (what an empty dial means) or `separate` (what `dfe-ops init` picks for Strimzi on the Large tier). It sets where the KRaft metadata quorum runs, and `separate` adds three controllers.
- `sizing.overrides` is per workload, and the resolver does its sums with the overridden values. Storage-cap assertions check them too.

On AWS economy focus the floor is S, the smallest size the resolver accepts. With `kafka.provider: msk` the managed brokers are its largest single line. With Kafka in the cluster (`strimzi`) that line goes and the floor stays S. Instance types resolve to the newest arm64 generation in the region, priced from on-demand Linux rates in the AWS Pricing API, and the report names them.

Set `sizing.ingest_gb_per_day` once you know it, and the resolver sizes for the workload instead of the minimum. Above 50,000 GB/day it rejects in-cluster ClickHouse, and `clickhouse.mode: external` (ClickHouse Cloud) takes more. Above 100,000 GB/day it rejects every dial and points you at a professional-services engagement. For Kafka brokers at a few rates, see [Broker count and size](kafka/aws-msk.md#broker-count-and-size).

### What Small and Medium run on

Both run one of everything on a single machine, beside the two-node system pool. At economy focus and the default retention they carry:

| Tier | The machine | Kafka | Broker volume | GB a day | Set by |
|---|---|---|---|---|---|
| Small (`slim`) | 4 vCPU, 16 GiB | none | none | 169 | ClickHouse's CPU |
| Medium (`single`), `strimzi` or `redpanda` | 8 vCPU, 32 GiB | one broker on the same machine | 180 GiB | 580 | ClickHouse's CPU |
| Medium (`single`), `msk` standard | 8 vCPU, 32 GiB | three MSK brokers | 708 GiB each | 760 | ClickHouse's CPU |

The resolver sizes the broker's volume to keep ClickHouse's rate for the whole retention, 24 hours in the cluster and 72 on MSK. To size it by hand, set `sizing.overrides.kafka-broker.disk_gb`, or `kafka.msk.broker_storage_gib` on MSK. One too small for that rate lowers what the tier carries, and the report says so. With an external ClickHouse the volume follows `sizing.ingest_gb_per_day` instead, and is 20 GiB where that's blank.

MSK never shrinks a volume, and on these two tiers the resolver keeps no record of the last size. Before you resolve a live Medium again, set `kafka.msk.broker_storage_gib` to at least the size it runs on.

Small's next step is Medium, and Medium's is Large (`scale`), which is sized from `sizing.ingest_gb_per_day`. An estimate above the tier's rate gets a warning that names the next one.

## Resolving sizing artefacts

The resolver and `render_dial.py` each write one tfvars file into the OpenTofu root, and the resolver writes the rest of its answer under `sizing/`. `resolve_sizing.py images` adds a third tfvars file and two more `sizing/` files.

```mermaid
flowchart LR
    accTitle: L4 Detail -- Sizing artefacts on AWS
    accDescr: The deployment dial feeds render_dial.py and resolve_sizing.py. render_dial.py writes dial.auto.tfvars.json and the resolver writes sizing.auto.tfvars.json, both in the OpenTofu root that tofu applies. The resolver also writes sizing/, which you commit to the deploy repo and bootstrap.sh reads.

    dial[("deployment.yaml")]

    render["render_dial.py<br/>--tofu"]
    resolver["resolve_sizing.py"]

    subgraph root["OpenTofu root"]
        dialtf[("dial.auto<br/>.tfvars.json")]
        sizingtf[("sizing.auto<br/>.tfvars.json")]
    end
    sizingdir[("sizing/")]

    tofu["tofu apply"]
    deployrepo[("Deploy repo")]
    bootstrap["bootstrap.sh"]

    dial --> render
    dial --> resolver
    render --> dialtf
    resolver --> sizingtf
    resolver --> sizingdir
    root --> tofu
    sizingdir --> deployrepo
    sizingdir --> bootstrap

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
    classDef store fill:#DDF3EC,stroke:#00785A,stroke-width:1px,color:#0B3327
    classDef group fill:none,stroke:#64748B,stroke-width:1px,stroke-dasharray:2 4
    class dial,dialtf,sizingtf,sizingdir,deployrepo store
    class root group
```

*Figure 5. L4 Detail -- Sizing artefacts on AWS.* Up: [Deploying DFE with dfe-infra](README.md).

Run `python3 scripts/resolve_sizing.py --dial deployment.yaml --live --out terraform/environments/aws`. Every artefact lands under `--out`, the repo root if you leave it out. To resolve with no AWS call, pass `--fixtures scripts/tests/fixtures/sizing --cloud aws`. `sizing.spend_warn_usd_month` is checked only where `shapes/compute-shapes.yaml` has the region's `storage_pricing` entry. Capture another region with `resolve_sizing.py capture --region <region> --fixtures <dir>`.

Each file the resolve writes:

- `sizing.auto.tfvars.json`, at the root of `--out`, holds `node_pools` and `resolved_shapes` and nothing the root doesn't declare. `tofu` reads it after `dial.auto.tfvars.json`, because it loads every `*.auto.tfvars.json` in name order.
- `shapes/resolved/aws-<region>.json` holds the instance-type answer, keyed by region because generations differ between regions.
- `sizing/<tier>.values.yaml` holds the tier's chart values.
- `sizing/<tier>.data-charts.values.yaml` holds its data-charts subset, which layer2-data reads from the deploy repo's `sizing/`.
- `sizing/<tier>.report.md` says what was sized, from which ratio, in which cost bucket. You read it.
- `sizing/resolved.yaml` is the baseline the next resolve diffs against, read through `--previous` and `dfe-ops upgrade --dial`.
- `sizing/<tier>.pools.json` holds the node pools' classes. `bootstrap.sh` stops without it on a Karpenter cluster, because the node-pools chart would fail its render with no pool classes rather than prune the cluster's NodePools.
- `node-images.auto.tfvars.json`, from `resolve_sizing.py images`, holds the node image release tofu launches. The plan refuses without it unless `node_image` carries a dated version in `terraform.tfvars`.
- `sizing/node-images.json` and `sizing/node-pools.values.yaml`, also from `images`, record the resolved release and give Karpenter its AMI alias. Commit both with `resolved.yaml`.
- `sizing/<tier>.clickhouse-storage.json` holds the ClickHouse storage decision. `bootstrap.sh` reads it.
- `sizing/<tier>.nodes.json` holds node demand, on-prem resolves only. The `bootstrap.sh` preflight reads it.

Small and Medium get the tfvars, the shape answer, the pools file and the report. Medium with its broker in the cluster gets the data-charts file as well, which holds the broker's volume and retention.

The resolver is the ONE writer of `node_pools` and `resolved_shapes`. It starts from the dial's `node_pools.system` block, the always-on group you size by hand, and merges the pools it derives on top. `render_dial.py --tofu` emits neither key, so the two never collide.

Copy `<out>/sizing/` into the deploy repo's `sizing/` and commit it, so a re-size has something to check against. `dfe-ops upgrade --dial` diffs against `<deploy>/sizing/resolved.yaml`, never `--out`. `bootstrap.sh` reads `<out>/sizing/` and seeds the data-charts file into a bundled repo. A resolve run with a different `--out` needs `DFE_SIZING_DIR` set to that `--out` directory, the parent of `sizing/`.

## Sizing dials and locks

The fields under `locked:` in `sizing.yaml` lock once resolved. The resolver records each in `sizing/resolved.yaml`, `az_count` when it resolved against a cloud catalogue. Give a re-resolve `--previous <deploy>/sizing/resolved.yaml` and it exits 3 if one moved, unless you pass `--migrate` as well. `partition_count` is the exception: it grows without `--migrate` and never shrinks. <!-- doc-paths: ignore -->

Each locked field, what sets it, and the chart key and policy file that guard it:

| Locked field | Set by | Chart key | Policy file |
|---|---|---|---|
| `partition_count` | derived: ingest, brokers, `kafka.sizing.*` | `kafka.sizing.*` | `sizing-locks.yaml` |
| `storage_model` | `sizing.storage_model` | `clickhouse.storageModel`, `kafka.storageModel` | `storage-layout.yaml` |
| `kafka_provider` | `kafka.provider` | - | - |
| `clickhouse_mode` | `clickhouse.mode` | - | - |
| `controller_mode` | `kafka.controller_pool` | `kafka.controllerPool.enabled` | `sizing-locks.yaml` |
| `cloud_token` | the dial's cloud | `cloud` | `sizing-locks.yaml` |
| `az_count` | `network.az_count` | - | - |

`sizing-locks.yaml` and `storage-layout.yaml` sit in `governance/policies/` in the deploy repo. `kafka_provider` and `az_count` have no chart key because each is an OpenTofu input. `az_count` feeds the VPC's zone list in `terraform/modules/kubernetes-cluster/aws/vpc.tf`.

The chart keys are protected vars in the deploy repo, so the engine's API rejects an edit unless the caller holds `helmvars:override`. Neither policy governs a direct git commit. The MSK module takes `standard` or `express` from the dial's `kafka.msk.broker_type`, which `dfe-ops init` and `deployment.example.yaml` set to `standard`, and rejects any other value (`terraform/modules/managed-kafka/msk/variables.tf`).

## What the apply builds

The root creates the VPC and its subnets, the EKS cluster and its node groups, the managed Kafka when the dial asks for one, the deployment's KMS key, the Route 53 zones and the Secrets Manager store. Nothing that runs inside Kubernetes. `tofu init` reads the state bucket, key and region from `dial.auto.tfvars.json`, which `render_dial.py --tofu` writes from the dial's `state:` block, so there's no separate `-backend-config` to keep in step. <!-- doc-paths: ignore -->

A managed broker is the longest build, and the deploy can't start until it ends, because OpenTofu writes no outputs until the whole apply finishes.

```mermaid
flowchart LR
    accTitle: L4 Detail -- Apply and deploy on AWS
    accDescr: tofu apply builds the cluster and the managed Kafka side by side. OpenTofu writes its outputs only when both are done. stack-deploy reads the outputs, and Argo CD then syncs the stack and the checks run.

    subgraph apply["tofu apply"]
        direction TB
        cluster["VPC, EKS,<br/>KMS, zones"]
        broker["Managed Kafka"]
        cluster ~~~ broker
    end

    outputs[("Outputs")]
    deploy["stack-deploy"]
    argo["Argo CD sync<br/>and checks"]

    apply -->|at the end| outputs
    outputs --> deploy
    deploy --> argo

    classDef default fill:#F8FAFC,stroke:#64748B,stroke-width:1px,color:#0F172A
    classDef store fill:#DDF3EC,stroke:#00785A,stroke-width:1px,color:#0B3327
    classDef group fill:none,stroke:#64748B,stroke-width:1px,stroke-dasharray:2 4
    class outputs store
    class apply group
```

*Figure 6. L4 Detail -- Apply and deploy on AWS.* Up: [Deploying DFE with dfe-infra](README.md).

The Kafka module takes the network, the cluster name, the KMS key and the Pod Identity trust policy as explicit inputs, so nothing holds the broker behind the control plane, the node groups or the addons. The key's ARN carries the ordering against the key policy that a broker's first log delivery needs. Two applies get the deploy going sooner: one `-target=module.cluster` to land the cluster outputs, then the full apply. The broker's annotations are written only by a bootstrap run after it exists, so that route costs a second bootstrap pass. Take the single apply unless the second pass is worth it to you.

The deploying principal's EKS access entry uses `data.aws_iam_session_context.current.issuer_arn`, so an SSO permission set, an assumed role, an instance profile or a Lambda role all work. The entry names the IAM role, with its `aws-reserved/sso.amazonaws.com/<region>/` path for SSO, not the STS session ARN.

`dfe-ops stack-deploy --from-terraform terraform/environments/aws` assembles the bootstrap env from the outputs, sets the stack version, and runs the preflight, `bootstrap.sh`, the readiness gate and the two default data checks. `bootstrap/bridge.py` is the reader it imports, not a command you run.

What `stack-deploy` does on AWS, piece by piece:

- Preflight runs the offline pin, drift and render checks. `--check-only` runs the preflight alone and never touches the cluster.
- The secrets store is Secrets Manager (`aws-sm`), the one store the root composes. `stack-deploy` rejects `DFE_SECRETS_BACKEND=openbao`.
- `k8s.repo_url` is the dfe-infra chart repo Argo reads. A private copy needs `DFE_REPO_TOKEN`, an HTTPS token with read access that `bootstrap.sh` turns into the Argo repository credential. Without it every Layer 2 Application stays `Unknown` with "authentication required". The dfe-* images and thin charts pull anonymously.
- When `k8s.storage_class` names no class the cluster has, `bootstrap.sh` creates it: `ebs.csi.aws.com`, gp3 at the 3,000 IOPS / 125 MiB/s baseline, encrypted with the account's default EBS key, `WaitForFirstConsumer`. It becomes the cluster default when there's none. EKS ships `gp2` alone with no default class, and the CSI add-on creates none.
- The persist step for the internal CA renders `helm/charts/internal-ca` with the value files Argo layers afterwards: `argocd/values/common.yaml`, `argocd/values/<cloud>.yaml`, `argocd/values/profile-<profile>.yaml`.
- The Load Balancer Controller gets `vpcId` (the `DFE_VPC_ID` output, carried on the cluster secret as `dfe.hyperi.io/vpc_id`) and `region` explicitly, never discovered. Node IMDS hop limit stays at 1.

## Kafka and ClickHouse

Every managed backend on AWS is the supplier's AWS instance. The plan rejects a backend AWS doesn't offer, and a ClickHouse Cloud service on another cloud. The rule, the per-cloud table and the egress ports are in [managed-backends.md](managed-backends.md).

### Kafka

All five `kafka.provider` tokens validate on both the resolver and the OpenTofu root. The root calls the module body the dial names, each behind a `count` of its own, and `name`, `env` and `network` alone hold for every body. dfe-engine creates the topics on every provider. The defaults DFE runs Kafka with are in [kafka/README.md](kafka/README.md).

The five `kafka.provider` tokens:

- `strimzi`, the default, runs brokers in the cluster and `tofu` needs no credential for it. Broker autoscaling is a KEDA `ScaledObject` on the `KafkaNodePool` `/scale` subresource, triggered by bytes in per broker, with scale-in off. It renders only with a Prometheus endpoint and `kafka.controllerPool.enabled` ([kafka/autoscaling.md](kafka/autoscaling.md)). DFE authenticates with SCRAM-SHA-512 on 9093, over TLS. The brokers add a plaintext 9092 only where a deployment clears `kafka.tls.bootstrapServers`.
- `redpanda` runs brokers in the cluster, opt-in, under the BSL. DFE authenticates with SCRAM-SHA-512 on 9093, over TLS once `kafka.tls` names it. `tofu` needs no credential.
- `msk` is MSK Standard by default (TLS 1.3), or Express on `kafka.msk.broker_type: express` (TLS 1.2). Every DFE app authenticates with SASL/SCRAM, and the in-cluster bootstrap Job alone uses SASL/IAM. `tofu` needs no credential.
- `confluent-cloud` is Confluent's AWS instance. Its default tier, Freight, is a Private Network Interface, not PrivateLink. DFE authenticates with SASL/PLAIN, using the key and secret Confluent mints. `tofu` needs `CONFLUENT_CLOUD_API_KEY` and `CONFLUENT_CLOUD_API_SECRET`. The message size is checked against the tier: Freight and Enterprise cap a topic's `max.message.bytes` at 20 MiB and take the chain's 16 MiB, and Basic caps it at 8,388,608.
- `redpanda-cloud` is Serverless, its one creatable tier, over a PrivateLink-style endpoint. DFE authenticates with SASL/SCRAM, using the shared password. `tofu` needs `REDPANDA_CLIENT_ID` and `REDPANDA_CLIENT_SECRET`.

A credential is a provider environment variable, never a tfvar, and only `confluent-cloud` and `redpanda-cloud` need their own pair. The `confluent-cloud` and `redpanda-cloud` bodies live under `terraform/modules/managed-kafka/`, tested against the same module rules as `msk/`. Neither sizes, versions or scales itself from an instance type the resolver picks. For a managed broker, the root's `DFE_KAFKA_MESSAGE_MAX_BYTES` output hands the dial's message size to dfe-engine, which creates every topic at it. An in-cluster broker keeps the engine's own default.

The MSK bootstrap Job uses IAM because Kafka ACLs live in the data plane and tofu can't write the first one. It writes the SCRAM principal's ACLs alone and exits non-zero on any failure.

The deployment has one Kafka password, generated in the root and not in the secrets module, because a managed broker is created with it. The same value has to reach the store ESO reads and the secret the broker authenticates against, and a value generated inside the secrets module never leaves it. `confluent-cloud` uses the key and secret Confluent minted instead. MSK has no `kafka` seed in the store, because its `AmazonMSK_` secret is the one copy.

`redpanda-cloud` is seeded at `<project>/<env>/kafka/redpanda-cloud` from the same root password, and takes the ephemeral-lifecycle `allow_deletion` flag. The password is never regenerated, because brokers keep the one they were created with and a fresh one locks every DFE service out. Rotation is a separate operation.

On `scale`, and on `single` on AWS, topic retention in the cluster is a 24-hour assumed consumer downtime plus any `sizing.archiver_lag_hours`. `single` on-prem isn't sized and keeps the chart's 24-hour default (`kafka.retention.assumedConsumerDowntimeH`), and `slim` runs no broker. `msk`, `confluent-cloud` and `redpanda-cloud` keep `kafka.msk.log_retention_ms`, which `dfe-ops init` and `deployment.example.yaml` set to 72 hours, and add no archiver lag. DLQ topics hold 7 days (168 hours) whatever the tier.

MSK's broker-count scaler, its telemetry sink and its rebalancing behaviour are operational detail, in [Kafka telemetry and autoscaling](aws-operations.md#kafka-telemetry-and-autoscaling). Hand-written OpenTofu for the two cloud services is in [kafka/confluent-cloud.md](kafka/confluent-cloud.md) and [kafka/redpanda-cloud.md](kafka/redpanda-cloud.md), for a deployment that stands the service up some other way.

### ClickHouse

> **Coming from Splunk or Elastic?** With the default `cached-object` storage model there are no hot, warm and cold tiers to move data between. ClickHouse keeps its parts in S3 and serves repeated reads from a local NVMe cache ([storage.md](storage.md)).

In the cluster, ClickHouse keeps its parts in S3 behind a local NVMe cache. The bucket, the cache placement and the storage model all reach the chart on the cluster secret, so a fresh deploy repo needs no overlay for any of them.

In the cluster on AWS:

- The storage model is `cached-object` (key `sizing.storage_model`). `auto`, the default, means object store wherever an endpoint exists, with `local` the explicit opt-out.
- Parts live in the S3 bucket `terraform/modules/kubernetes-cluster/aws/object-store.tf` provisions, reached through a Pod Identity role of its own.
- The node pool is a local-NVMe family, `r*d`, generation floor 8, chosen by the resolver.
- The cache disk is the node's NVMe as one RAID0 array under the kubelet, of which the cache takes 0.8. The resolver sizes it and points the cache at `instance-store`, so it doesn't share the data PVC. The keys are `clickhouse.objectStore.cache.volume` in the chart and `clickhouse.instance_store_cache_share` in `sizing/sizing.yaml`.

The Karpenter pool assembles the RAID0 array through `instanceStorePolicy`, the managed node group through a nodeadm NodeConfig in its launch template. The mechanism, and the default for a node type with no such NVMe (`pvc`, bounded at 60% of the data PVC's space), are in [the cache on instance store](clickhouse-object-store.md#the-cache-on-instance-store).

`clickhouse.mode: external` connects to a server you brought, ClickHouse Cloud first, and deploys none.

How an external ClickHouse reaches DFE:

- The host is the dial's `clickhouse.host`, which travels as `endpoints.clickhouse_host`. The root hands it, the ports, TLS and the user to the cluster secret as `dfe.hyperi.io/clickhouse_*`, and layer2-data, layer2-platform and layer2-apps turn those into the `clickhouse` values for clickhouse-cluster, network-policies, the otel collector and every app.
- The password is `TF_VAR_clickhouse_external_password`, never a dial field. The secrets module seeds it at `<project>/<env>/clickhouse/external`, and clickhouse-cluster copies it into the engine's namespace as `clickhouse-admin-password`.
- A ClickHouse Cloud service's IP access list has to admit the cluster's NAT egress, the root's `DFE_EGRESS_CIDRS` output.
