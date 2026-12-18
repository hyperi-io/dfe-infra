<!--
Project:   DFE (Data Fusion Engine) - product suite
File:      docs/deployment/kafka/redpanda-cloud.md
Purpose:   Config guide for running DFE against Redpanda Cloud (Serverless /
           Dedicated / BYOC, SCRAM-SHA-512). States DFE's defaults, what the
           tier lets you set vs manages, and a working OpenTofu / Terraform
           template.
Language:  Markdown
License:   see repository LICENSE
Copyright: HyperI / DFE contributors
-->

# DFE on Redpanda Cloud

DFE doesn't deploy Redpanda Cloud. You provision it, then point DFE at it with `kafka.mode=external`. Redpanda Cloud is the DFE provider `redpanda-cloud`, with SASL_SSL and SCRAM-SHA-512 auth. Redpanda Cloud supports both SCRAM-256 and 512, and DFE mandates 512. Redpanda is Raft-native (no ZooKeeper, no KRaft sidecar) and ships a built-in schema registry.

Read the baseline in [README.md](README.md) first. The three tiers differ in what you can set:

- Serverless is elastic and its capacity is fully managed. Topic RF, partitions and compression are managed, and you set per-topic retention and cleanup.
- Dedicated is a managed cluster on Redpanda's cloud account. Topic RF and partitions are settable, and cluster-level config (`log_segment_size`, `log_retention_ms`, default topic properties) is available.
- BYOC (Bring Your Own Cloud) is the same, provisioned into YOUR cloud account and VPC. It has the same config surface as Dedicated.

This is Redpanda's MANAGED cloud, which isn't the self-hosted Redpanda DFE can deploy in-cluster (`kafka.provider=redpanda`, BSL gate). The self-hosted licensing story is in [redpanda-limitations.md](redpanda-limitations.md). Redpanda Cloud is a paid managed service, so the BSL "streaming service" clause is Redpanda's concern and not the deployer's.

## What Redpanda Cloud lets you set vs manages

Each row is a DFE default and what the tier lets you do with it.

| DFE default | Serverless | Dedicated / BYOC |
|---|---|---|
| Raft metadata (no ZooKeeper) | Managed | Managed |
| `replication.factor=3` | Managed (topic RF fixed by tier) | Settable per topic (`replication_factor=3`) |
| `min.insync.replicas=2` | Per topic where supported, else Raft quorum | Per topic where supported, else Raft quorum (majority ack) |
| `unclean.leader.election` off | N/A. Raft never elects a non-quorum leader | N/A (Raft) |
| `num.partitions=12` | Per topic (`partition_count`), auto-scales | Per topic (`partition_count=12`) |
| `compression.type=producer` | Refused per topic, defaults to `producer` | Refused per topic, defaults to `producer` |
| `log.retention.hours=72` | Per topic `retention.ms` | Per topic `retention.ms`, or cluster `log_retention_ms` |
| `log.retention.bytes` (unset) | Per topic `retention.bytes` | Per topic `retention.bytes`, or cluster `retention_bytes` |
| `log.segment.bytes` (left at the default) | Managed | Cluster `log_segment_size`, left at the default |
| `cleanup.policy=delete` | Per topic (default `delete`) | Per topic (default `delete`) |
| `message.max.bytes` (default) | Per topic `max.message.bytes` | Per topic `max.message.bytes` |

`dfe-ops init` writes the 72 hours to the dial for a managed broker, and `log_segment_size` is Redpanda's own property name. Redpanda's Raft consensus makes `unclean.leader.election` moot, because a leader always holds a committed quorum. It gives you the RF3 durability equivalent through majority acknowledgement when the client sends `acks=all` (the scalo default). Set `min.insync.replicas` per topic if you want a stricter explicit floor.

## OpenTofu: Redpanda Cloud (SCRAM-SHA-512)

The `redpanda` provider authenticates with a Redpanda Cloud service-account client ID and secret (Organization IAM). There are two kinds of cluster below, Serverless (fewest dials) and Dedicated/BYOC (full topic and cluster config). The SCRAM user is a `redpanda_user` with `mechanism = "scram-sha-512"` and its ACLs, against the cluster's Data Plane API URL (`dataplane_api.url`). There's no topic resource, because dfe-engine creates every topic.

<details>
<summary>Redpanda Cloud OpenTofu template</summary>

```hcl
terraform {
  required_providers {
    redpanda = {
      source  = "redpanda-data/redpanda"
      version = "<pin>" # the line managed-kafka/redpanda-cloud pins
    }
  }
}

# Auth via env: REDPANDA_CLIENT_ID / REDPANDA_CLIENT_SECRET (service account).
provider "redpanda" {}

resource "redpanda_resource_group" "dfe" {
  name = "dfe"
}

# ---------- Option A: Serverless ----------
resource "redpanda_serverless_cluster" "dfe" {
  name              = "dfe-kafka-serverless"
  resource_group_id = redpanda_resource_group.dfe.id
  serverless_region = var.redpanda_serverless_region # the cloud region token, e.g. "us-east-1"
}

# The Data Plane API URL the user and ACL resources talk to.
locals {
  cluster_api_url = redpanda_serverless_cluster.dfe.dataplane_api.url
}

# ---------- Option B: Dedicated (managed on Redpanda's account) ----------
# resource "redpanda_network" "dfe" {
#   name              = "dfe"
#   resource_group_id = redpanda_resource_group.dfe.id
#   cloud_provider    = "aws"
#   region            = var.redpanda_region
#   cluster_type      = "dedicated"
#   cidr_block        = var.redpanda_cidr_block
# }
# resource "redpanda_cluster" "dfe" {
#   name              = "dfe-kafka"
#   resource_group_id = redpanda_resource_group.dfe.id
#   network_id        = redpanda_network.dfe.id
#   cloud_provider    = "aws"
#   region            = var.redpanda_region
#   cluster_type      = "dedicated"
#   connection_type   = "public"
#   throughput_tier   = var.redpanda_throughput_tier
#   zones             = var.redpanda_zones # 3 AZs -> RF3
#   allow_deletion    = false
# }

# --- The DFE SCRAM-512 service account (SASL user) ---
resource "redpanda_user" "dfe_app" {
  name            = "dfe-kafka-user"
  password        = var.dfe_kafka_password
  mechanism       = "scram-sha-512" # DFE contract (provider default is scram-sha-256)
  cluster_api_url = local.cluster_api_url
}

# --- The user's grants, as managed-kafka/redpanda-cloud/acls.tf ---
# Topic * with every call dfe-engine makes, since it creates every topic at
# startup, and consumer groups fenced to the dfe- prefix. No topic resource.
resource "redpanda_acl" "dfe_topics" {
  for_each              = toset(["READ", "WRITE", "CREATE", "DESCRIBE", "DELETE", "ALTER", "DESCRIBE_CONFIGS", "ALTER_CONFIGS"])
  resource_type         = "TOPIC"
  resource_name         = "*"
  resource_pattern_type = "LITERAL"
  principal             = "User:${redpanda_user.dfe_app.name}"
  host                  = "*"
  operation             = each.value
  permission_type       = "ALLOW"
  cluster_api_url       = local.cluster_api_url
}

resource "redpanda_acl" "dfe_groups" {
  for_each              = toset(["READ", "DESCRIBE"])
  resource_type         = "GROUP"
  resource_name         = "dfe-"
  resource_pattern_type = "PREFIXED"
  principal             = "User:${redpanda_user.dfe_app.name}"
  host                  = "*"
  operation             = each.value
  permission_type       = "ALLOW"
  cluster_api_url       = local.cluster_api_url
}

output "cluster_api_url" {
  value = local.cluster_api_url
}
```

</details>

For the Dedicated / BYOC tier, point the local at `redpanda_cluster.dfe.cluster_api_url`. Then set cluster-level defaults (`log_retention_ms = 259200000`, `default_topic_partitions = 12`, `default_topic_replications = 3`) through the cluster config surface. They're the same Redpanda property names DFE's self-hosted Redpanda CR uses (`helm/charts/kafka/templates/redpanda.yaml`).

## Module design notes

`managed-kafka/redpanda-cloud` builds Serverless over AWS PrivateLink, the only tier it can create. Dedicated and BYOC are quote-only, so the module rejects them at plan. Redpanda runs the brokers, so the module sizes and tunes nothing, and dfe-engine creates the topics. Serverless offers private connectivity on AWS alone, and takes the aws provider's region as its own.

Redpanda publishes a VPC endpoint service and allows the deployment's own account to connect to it. The module creates the interface endpoint in the private subnets the DFE pods run on, and its security group opens 443, 8081 and 9092 to 9095 (Kafka bootstrap, brokers, schema registry, data plane API and Prometheus) from `client_cidrs`. The service publishes a verified private DNS name, so `private_dns_enabled` resolves the cluster inside the VPC and the module creates no hosted zone. Another VPC or an on-prem network resolves the cluster domain through a Route 53 Resolver inbound endpoint plus a forwarding rule, never a rule aimed at the VPC's own `.2` resolver, which Redpanda documents as not working.

On private connectivity the data plane answers only through the endpoint, so the user and ACLs are written against the private URL and tofu has to run inside the VPC or behind that forwarding rule.

The SCRAM user is one principal for the fleet, SCRAM-SHA-512 to match the on-prem user where the provider defaults to 256. Its password is a write-only argument, so it reaches Redpanda and never state, and `scram_password_version` tells the provider the value moved. Write-only arguments set the OpenTofu floor in the module's `versions.tf`. The grants are the on-prem set, topic `*` literal and groups under the `dfe-` prefix, because topic names belong to the deployment and a prefix rule would have to guess them.

## Wiring back to DFE

- `kafka.mode=external`, `kafka.external.bootstrap=<the SASL bootstrap host:port>`. That's the seed brokers. It isn't the HTTP `cluster_api_url`, which is the admin/REST plane the Terraform provider uses. The client bootstrap is the Kafka SASL endpoint from the cluster's connectivity details.
- `kafka.securityProtocol=SASL_SSL`, the one dial every app chart and dfe-engine read their protocol from. Redpanda Cloud serves SCRAM-SHA-512 over TLS alone. On the aws root you set none of the mode, the endpoint or this by hand. `DFE_KAFKA_PROVIDER=redpanda-cloud` reaches bootstrap, which puts all three on the Argo cluster secret for the layer 2 appsets to hand on.
- Credentials: the `redpanda_user` name (username) and password go in the external secret in the deployment's secrets store (Secrets Manager on AWS, OpenBao elsewhere), with `kafka.external.auth.type=scram`.
- Client config: `dfe kafka client-config --provider redpanda-cloud`.
- TLS: under cnsa2 every DFE Kafka client takes scalo's `public_pki` exception (`tls.exception`), because Redpanda's Let's Encrypt chain is RSA. The layer 2 appset writes it into each app's config file and dfe-engine's `engineTls.exceptions.kafka`. Redpanda Cloud offers `secp384r1`, one of cnsa2's groups, so no group exception is needed.

## Verification: what is and isn't confirmed

Confirmed against the platform's documentation (sources in the README):

- The `redpanda` provider is GA.
- `redpanda_serverless_cluster` (name, resource_group_id, serverless_region), `redpanda_cluster` (Dedicated/BYOC), `redpanda_topic` (partition_count, replication_factor, a `configuration` map with `cleanup.policy`, `retention.ms` and so on) and `redpanda_user` with `mechanism = "scram-sha-512"` are all current.
- The Redpanda cluster property names `log_segment_size`, `log_retention_ms`, `default_topic_partitions` and `default_topic_replications` are confirmed.
- The DFE `redpanda-cloud` provider is SASL_SSL SCRAM-SHA-512 (scalo `providers.rs`).

NOT verified for the hand-written snippet above, which the `managed-kafka/redpanda-cloud` module path does not exercise:

- The precise `serverless_region`, `throughput_tier` and `zones` strings for your account.
- Whether Serverless honours per-topic `replication_factor`. It may manage RF and ignore the field.
- The exact Kafka SASL bootstrap host to feed `kafka.external.bootstrap`. Read it from the cluster's connectivity details after apply.

Run `tofu validate` and plan against your account before you apply.
