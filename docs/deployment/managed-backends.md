# Managed backends on the deployment's cloud

A managed backend is offered as its instance on the cloud the deployment runs on, and nowhere else. An AWS deployment gets MSK, Confluent Cloud on AWS, Redpanda Cloud on AWS and ClickHouse Cloud on AWS. GCP and Azure follow the same rule. If the provider doesn't carry a service, it isn't offered there, so there's no MSK on GCP or Azure.

The plan enforces it. Every DFE client gets egress to the backend on that backend's ports. One file holds the data behind both: `terraform/modules/managed-backends/offering.yaml`.

Why: a service on another provider is reached over the internet. Every byte DFE sends it leaves the deployment's cloud as internet data transfer out, billed per GB, and a data pipeline moves its whole volume through its broker and its datastore. On the same provider that traffic stays on the provider's network.

## What each cloud offers

The token is what the supplier's API takes for that cloud. The tiers are the ones the supplier runs on that cloud and our OpenTofu module builds, from the sources listed under the table.

| Backend | AWS | GCP | Azure |
|---|---|---|---|
| MSK | `aws` | not offered | not offered |
| Confluent Cloud | `AWS`: freight, enterprise, basic | `GCP`: enterprise, basic | `AZURE`: enterprise, basic |
| Redpanda Cloud | `aws`: serverless | `gcp`: serverless | not offered |
| ClickHouse Cloud | host under `.aws.clickhouse.cloud` | host under `.gcp.clickhouse.cloud` | host under `.azure.clickhouse.cloud` |

- MSK is an AWS-only service.
- Freight is AWS-only on Confluent Cloud.
- Redpanda's Serverless on GCP runs in one region with no private connectivity.
- Redpanda runs Dedicated and BYOC on Azure, but both are quote-only and the `redpanda-cloud` module rejects them, so Azure has no Redpanda Cloud here.
- Strimzi and Redpanda in the cluster run on every cloud, because no supplier is involved.

Sources:

- MSK: <https://docs.aws.amazon.com/msk/latest/developerguide/port-info.html>
- Confluent Cloud: <https://docs.confluent.io/cloud/current/clusters/regions.html> and the provider's `cloud` docs
- Redpanda Cloud: <https://docs.redpanda.com/redpanda-cloud/get-started/cloud-overview/> and <https://docs.redpanda.com/redpanda-cloud/reference/tiers/serverless-regions/>
- ClickHouse Cloud: <https://clickhouse.com/docs/cloud/reference/supported-regions>

The AWS halves alone are built. The Confluent and Redpanda modules build their private attachment with the `aws` provider and reject any other cloud token. A GCP or Azure root needs that cloud's half.

## How the plan rejects one

`terraform/environments/aws` calls `terraform/modules/managed-backends` with its cloud, `kafka.provider`, `kafka.confluent_tier` and the ClickHouse host. It hands the supplier's token from that to the Confluent and Redpanda modules. Nothing in the dial sets a backend's cloud. A ClickHouse Cloud host names its cloud as the label before `clickhouse.cloud` (or `clickhouse-byoc.com`), private endpoints included: `<id>.<region>.vpce.aws.clickhouse.cloud`.

A backend the cloud does not offer:

```text
kafka.provider is msk, which is not offered on gcp. A managed backend is offered only as its instance on the deployment's own cloud, because one on another cloud is reached over the internet and every byte to it is billed as internet egress. On gcp the managed Kafka offered is confluent-cloud, redpanda-cloud, and a Kafka in the cluster (strimzi, redpanda) runs on any cloud.
```

A tier the supplier does not run there:

```text
The confluent-cloud tier freight is not offered on gcp: the vendor does not run it there. On gcp the confluent-cloud tiers offered are enterprise, basic.
```

A ClickHouse Cloud service on another cloud:

```text
clickhouse.host is a ClickHouse Cloud service on gcp, and this deployment runs on aws. A managed backend is offered only as its instance on the deployment's own cloud, because one on another cloud is reached over the internet and every byte to it is billed as internet egress. Create the service on aws (a host under .aws.clickhouse.cloud), or set clickhouse.mode to in_cluster.
```

A module handed another cloud's token rejects it as well, with `cloud is GCP, and this body builds Confluent Cloud's AWS instance only` or the Redpanda module's equivalent. `tofu test` in `terraform/modules/managed-backends` runs an allowed and a refused combination for each cloud.

Same-region enforcement for ClickHouse Cloud isn't built. MSK sits in the VPC, and both SaaS Kafka modules place their cluster in the deployment's region, but nothing rejects a ClickHouse Cloud host in another region. That costs inter-region data transfer, so pick the service's region to match `provision.region`.

## Egress ports

Each backend's endpoint listens on these TCP ports. Every DFE client dials the first column, and the MSK bootstrap Job alone dials the second.

| Backend | Every DFE client | Bootstrap Job |
|---|---|---|
| MSK | 9096, SASL/SCRAM over TLS | 9098, SASL/IAM |
| Confluent Cloud | 9092, bootstrap and brokers | - |
| Redpanda Cloud | 9092 seed, 9093-9095 brokers | - |
| ClickHouse Cloud | 8443 HTTPS, 9440 native over TLS | - |

The ports come from <https://docs.aws.amazon.com/msk/latest/developerguide/port-info.html>, <https://docs.confluent.io/cloud/current/networking/networking-faq.html>, <https://docs.redpanda.com/cloud-data-platform/networking/serverless/aws/privatelink-api/> and <https://clickhouse.com/docs/guides/sre/network-ports>.

In the cluster, network-policies opens the Kafka ports from `kafka.external.provider`, which layer2-platform reads off the cluster secret (`externalEgress.kafka.providers` in the chart's values). It opens the ClickHouse ports from the cluster secret's `clickhouse_port` and `clickhouse_native_port`. A broker with no provider entry keeps the generic 9092-9096 and 9098 range. `scripts/tests/test_managed_backend_egress.py` renders every app and data chart as Argo does for each backend and takes every workload given the backend's address as a client. It fails on any client in an isolated namespace with a port its policies don't open. It holds the chart's ports equal to `offering.yaml` as well.

Outside the cluster, the toolbox instance (`terraform/modules/toolbox/aws`) is the one machine the AWS root builds. Its security group opens every port above for the selected backend (`backend_egress`), to the VPC for MSK and beyond it for the SaaS services.

dfe-infra builds no DFE component outside Kubernetes. One you run on the same cloud, such as a compose stack on EC2, needs TCP egress on the ports above. That's to the MSK brokers from inside the VPC, and to the Confluent, Redpanda and ClickHouse endpoints through NAT or to their private endpoints inside the VPC. The MSK broker group and the private endpoints admit the VPC's CIDR unless `client_cidrs` narrows it.

## The rest of the stack on AWS

The same like-for-like rule picks the rest of an AWS deployment.

<details>
<summary>Every AWS choice, by concern</summary>

| Concern | On AWS | Note |
|---|---|---|
| Kafka (managed) | MSK, or Confluent or Redpanda Cloud on AWS | this page |
| ClickHouse (managed) | ClickHouse Cloud on AWS | this page |
| Secrets | Secrets Manager (external-secrets, EKS Pod Identity) | the one store |
| Kafka credential on MSK | MSK's `AmazonMSK_<name>` secret | the one copy |
| Private CA root | cert-manager's CA issuer | root persisted in Secrets Manager under `pki/` |
| Credentials dfe-engine mints | Secrets Manager under `<path>/engine/` | encrypted with the deployment key |
| DNS | Route 53 through external-dns, and a private zone | - |
| Load balancers | AWS Load Balancer Controller | - |
| Object store | S3, with an S3 gateway endpoint | - |
| Block storage | EBS gp3 | - |
| Nodes | EC2 through Karpenter | - |
| Workload identity | EKS Pod Identity and IAM | - |
| Encryption keys | KMS, one key per deployment | envelope-encrypts Kubernetes Secrets |
| Audit and logs | CloudTrail, and CloudWatch where AWS forces it | - |
| TLS certificates | cert-manager | deliberate on every cloud, not ACM |
| dfe-hyperdx metadata store | DocumentDB on CloudNativePG in the cluster | deliberate, not RDS |
| ClickHouse without ClickHouse Cloud | in the cluster | deliberate |
| Images | GHCR | deliberate, not ECR |

</details>

- Secrets Manager holds the one copy of every secret the deploy layer holds. OpenBao runs nowhere in an AWS deployment, so `DFE_SECRETS_BACKEND=openbao` and `tls.vault` are rejected, and nothing syncs between the two.
- The apps' `dfe-kafka-user` reads the MSK credential by ARN through the `dfe-secret-store-unprefixed` store, and no `kafka/msk` seed exists.
- dfe-engine mints its signing key, the ClickHouse service and tenant passwords and the OIDC client secrets. It writes them through a Pod Identity role of its own that reaches that prefix alone, and external-secrets is denied it.
- Those credentials sit outside tofu state. A test run's have its run tag for the sweep, and `dfe-ops teardown --with-terraform` force-deletes the rest. Off AWS they are files on dfe-engine's volume.

ClickHouse Cloud PrivateLink isn't built either. Traffic to ClickHouse Cloud goes through NAT, and every byte is billed as NAT gateway data processing as well. Confluent (Private Network Interface on Freight, PrivateLink on Enterprise) and Redpanda (PrivateLink) private connectivity is built and is the default `kafka.connectivity`.
