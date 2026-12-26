<!--
Project:   DFE (Data Fusion Engine) - product suite
File:      docs/deployment/aws.md
Purpose:   Deploy DFE on AWS: EKS on Graviton with managed Kafka, from the
           dial to a tested stack, how costs are described, receiver ingress.
Language:  Markdown
License:   see repository LICENSE
Copyright: HyperI / DFE contributors
-->

# DFE on AWS

DFE on Amazon EKS, in your AWS account. OpenTofu builds the network, a Graviton cluster, managed Kafka and the stores. Then the same bootstrap every other cluster gets deploys DFE onto it and sends a test event through to ClickHouse.

Kafka is Amazon MSK, Confluent Cloud or Redpanda Cloud, or it runs in the cluster on Strimzi. ClickHouse runs in the cluster, or you bring ClickHouse Cloud. Every managed backend is the supplier's AWS instance ([managed-backends.md](managed-backends.md)). One file drives all of it, the deployment dial, `deployment.yaml`.

> **Coming from Splunk or Elastic?** Your deployment is that one file in your deploy repo, not settings in a product console. A `git revert` restores the config, but not deleted data or every infrastructure change. More in [what's different](../../docs-site/content-root/coming-from.md#gitops-by-design-from-the-ground-up).

Every dial field, sizing lock and backend detail is in [aws-configuration.md](aws-configuration.md). Running it day to day is [aws-operations.md](aws-operations.md). Taking it down is [aws-teardown.md](aws-teardown.md).

## Before you start

You need:

- OpenTofu at or above the `required_version` in `terraform/environments/aws/versions.tf`, the `aws` CLI, `kubectl`, `helm`, `openssl` and Python 3.14 or later with PyYAML and ruamel.yaml ([a virtual environment](on-prem.md#before-you-start) does).
- A shell signed in to the target account. The plan stops unless `aws sts get-caller-identity` prints the account the dial names.
- The state bucket, once per account. In `terraform/environments/aws-state`, copy `example.tfvars.json` to `state.auto.tfvars.json` and set the account, region, name, env, `bucket_prefix`, tags, `noncurrent_version_days` and `incomplete_upload_days`. Then run `tofu init && tofu apply`. Its `state_bucket` and `state_region` outputs go in the dial's `state.bucket` and `state.region`, beside a `state.key` no other deployment shares.
- A public DNS zone, for public hostnames. The apply creates it in Route 53. When `dns.parent_zone_id` names a same-account Route 53 parent, it writes the delegation too.

## Deploy

`<version>` is the DFE release you are installing.

1. Clone the release and run the wizard.

   ```bash
   git clone --branch <version> https://github.com/hyperi-io/dfe-infra && cd dfe-infra
   python3 scripts/dfe-ops init
   ```

   `dfe-ops init` asks nine questions and writes `deployment.yaml` ([wizard.md](wizard.md)). Answer `aws` for the target, `scale` for the tier, and `msk`, `confluent-cloud` or `redpanda-cloud` for Kafka.

2. Size it, and resolve the node image.

   ```bash
   python3 scripts/resolve_sizing.py --dial deployment.yaml --live \
     --out terraform/environments/aws
   python3 scripts/resolve_sizing.py images --dial deployment.yaml
   ```

   The resolver asks the AWS API what the region offers and sizes the node pools from your GB/day estimate. Leave the estimate blank and you get the smallest size that runs. It writes `sizing.auto.tfvars.json` into the OpenTofu root and the rest under its `sizing/`. Commit that directory to your deploy repo. A later re-size checks against it. The `images` run writes `node-images.auto.tfvars.json`, which the plan needs.

3. Render the OpenTofu inputs. This writes `dial.auto.tfvars.json` beside the sizing file.

   ```bash
   python3 scripts/render_dial.py --tofu
   ```

4. Export the Kafka provider's credentials. They never go in a file. Export `CONFLUENT_CLOUD_API_KEY` and `CONFLUENT_CLOUD_API_SECRET` for Confluent Cloud, or `REDPANDA_CLIENT_ID` and `REDPANDA_CLIENT_SECRET` for Redpanda Cloud. Any other Kafka needs neither.

5. Build the cluster. `tofu init` reads the state bucket, key and region from the tfvars.

   ```bash
   (cd terraform/environments/aws && tofu init \
     && tofu plan -out=deployment.tfplan && tofu apply deployment.tfplan)
   ```

6. Deploy DFE onto it.

   ```bash
   eval "$(tofu -chdir=terraform/environments/aws output -raw kubeconfig_command)"
   python3 scripts/dfe-ops stack-deploy --stack <version> --mode scale \
     --from-terraform terraform/environments/aws
   ```

The apply builds the VPC, EKS and its node groups, the managed Kafka when the dial names one, the KMS key, the Route 53 zones and the Secrets Manager store. The managed broker builds alongside the cluster and takes longest, so it decides when the apply ends. OpenTofu writes no outputs until then, so the deploy waits as well.

`stack-deploy` reads the outputs, checks the pins, renders and bootstraps. Argo CD then syncs the backing services and the apps. A readiness gate and two data checks close it out. An event posted to the receiver has to land in ClickHouse, and so do the stack's logs and metrics.

The run ends on `=== stack-deploy OK ===` and the path of `.tmp/<version>-scale/access-summary.md` (mode 0600). That file has the console URL, the admin and break-glass passwords and what to do next.

## Tear down

Workloads come down first, then the OpenTofu state. Controllers made the load balancers, volumes and DNS records, and `tofu destroy` doesn't know about them.

```bash
python3 scripts/dfe-ops teardown --with-terraform --cloud aws
```

Run it where the `aws` CLI is installed, because `tofu destroy` calls it. It runs `bootstrap/destroy.sh`, which asks you to type `yes`. Then it runs `tofu destroy` in `terraform/environments/aws`, then deletes the secrets dfe-engine wrote to Secrets Manager outside the state.

The state bucket is `prevent_destroy` so removing it is a separate step. The [tunnel's namespace and the exit codes](on-prem.md#tear-down) work as they do on-prem so a teardown that keeps the tunnel exits 4 and names its EBS volume. Pass `--with-tunnel` when no client config needs the CA again. The order, the lifecycle tags and the sweep for anything left behind are in [aws-teardown.md](aws-teardown.md).

## Troubleshooting

Find the symptom, then read the fix.

- The plan rejects the account: your shell is signed in to another account. Check `aws sts get-caller-identity`.
- The plan rejects a public API endpoint: `endpoint.public: true` needs `endpoint.allowed_cidrs`.
- Public names do not resolve and cert-manager's DNS-01 challenges fail: the parent zone does not delegate yet. Set `dns.parent_zone_id` when the parent is Route 53 in the same account, or point the parent at the NS set `tofu output public_zone_name_servers` prints.
- Every Layer 2 Application is `Unknown` with "authentication required": your copy of the chart repo (`k8s.repo_url`) is private. Export `DFE_REPO_TOKEN`, an HTTPS token with read access.
- `stack-deploy` rejects `openbao`: AWS keeps every secret in Secrets Manager. Unset `DFE_SECRETS_BACKEND`, or set it to `aws-sm`.
- Bootstrap stops with no `<tier>.pools.json`: the resolve wrote somewhere else. Set `DFE_SIZING_DIR` to the resolver's `--out` directory, the parent of `sizing/`.
- The resolver exits 3: a re-resolve moved a locked field ([sizing locks](aws-configuration.md#sizing-dials-and-locks)). Pass `--migrate` if you mean it.

## How costs are described

Costs here are T-shirt buckets, not figures. A bucket is relative to the deployment's compute, never a currency.

| Bucket | Next to compute |
|---|---|
| XS | negligible |
| S | a small fraction |
| M | about one dedicated node |
| L | about the whole cluster's compute |
| XL | more than the whole cluster's compute |

Where the pricing model decides whether an option is safe, we name it: hourly, per GB processed, per request, per LCU-hour, per broker-hour. We never give a rate. Rates move by region, account and discount, so price your account. [edge.md](edge.md) puts every edge door on this scale.

## Receiver ingress

The receiver takes terabytes a day, and every AWS front door bills by volume or request. So the receiver gets an NLB of its own, and nothing in front of it.

| Front door | Bills by |
|---|---|
| Network Load Balancer | the hour, plus per LCU-hour |
| Classic ELB | per GB |
| CloudFront, Global Accelerator | per GB |
| WAF | per request |

One LCU-hour is 1 GB processed for TCP/UDP (AWS's Elastic Load Balancing pricing page).

The NLB's hourly half is XS. Its processing half is what ingest costs to move through this door. AWS data transfer out applies to the replies on every path, culvert included.

A fresh deploy renders no NLB. The receiver stays on a ClusterIP, because the default is `exposure.groups.ingest.door: loadbalancer` with an empty `allow` list. Name the senders in the deploy repo's `exposure.groups.ingest.allow` and the NLB renders. It uses the AWS Load Balancer Controller with IP targets, keeps the client address, and holds the list in its frontend security group. It sits on the Elastic IPs the AWS root allocates, one per public subnet.

AWS bills those Elastic IPs while the ingest door is closed and no NLB exists. `edge.aws.receiver_eips: false` turns them off. [ingest-edge.md](../ingest-edge.md) describes the doors. The AWS tier table, with every door, its group, its tier, the dial key that turns it and its cost bucket, is in [edge.md](edge.md).
