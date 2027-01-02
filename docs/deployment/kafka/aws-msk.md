<!--
Project:   DFE (Data Fusion Engine) - product suite
File:      docs/deployment/kafka/aws-msk.md
Purpose:   Config guide for running DFE against AWS MSK Provisioned
           (SASL/SCRAM). States DFE's defaults, which the platform lets you
           set vs locks down, and a working OpenTofu template.
Language:  Markdown
License:   see repository LICENSE
Copyright: HyperI / DFE contributors
-->

# DFE on AWS MSK

Operations (bootstrap Job, autoscaling, telemetry) are in [aws-msk-operations.md](aws-msk-operations.md).

The aws root builds MSK Provisioned itself under `kafka.provider: msk` (`terraform/modules/managed-kafka/msk`). This guide is for an MSK you stand up yourself and then point DFE at with `kafka.mode=external`. DFE supports MSK Provisioned: fixed broker-hour capacity, KRaft and full `server.properties` control. It's DFE provider `msk`, with SASL/SCRAM-SHA-512 auth (Secrets Manager), and it's the closest managed cluster to DFE's self-hosted brokers.

MSK Serverless isn't supported. It takes IAM auth alone, and DFE's Kafka clients can't produce the AWS IAM token, so scalo rejects provider `msk_iam` at startup ([#292](https://github.com/hyperi-io/dfe-infra/issues/292)).

Read the baseline in [README.md](README.md) first. This guide covers what MSK lets you apply and how.

MSK Provisioned is the slowest backend to create and delete, and you can't pause a cluster, so it bills for every hour it exists. Plan any test environment around that. DFE has run on MSK once and is re-tested on explicit approval alone, for a change that needs a live MSK cluster ([cloud-cycle.md](../../cloud-cycle.md#msk-runs-last-and-rarely)).

## Broker count and size

The resolver's brokers in `us-west-2` on economy focus, with MSK Standard at 72 hours' retention and Strimzi at 24 hours':

| GB a day | MSK Standard | Strimzi |
|---:|---|---|
| 1,000 | 3 `kafka.m7g.large` | 3 `m9g.xlarge` |
| 10,000 | 3 `kafka.m7g.xlarge` | 3 `m9g.xlarge` |
| 20,000 | 6 `kafka.m7g.xlarge` | 3 `m9g.2xlarge` |
| 50,000 | 9 `kafka.m7g.xlarge` | 3 `m9g.4xlarge` |

A Standard broker's volume stops at 16,384 GiB, so longer retention adds brokers. Above 50,000 GB a day the resolver rejects in-cluster ClickHouse, and ClickHouse Cloud takes more.

## What MSK lets you set vs locks down

MSK Provisioned gives you a full `server.properties` through an `aws_msk_configuration` attached to the cluster, so the broker-level DFE defaults apply directly.

| DFE default | On MSK Provisioned |
|---|---|
| KRaft (no ZooKeeper) | Managed, nothing to set |
| `default.replication.factor=3` | Express fixes it at 3. The module sets it on Standard, and a topic can still ask for fewer |
| `min.insync.replicas=2` | Express fixes it. The module sets it on Standard, and a topic can override it |
| `unclean.leader.election.enable=false` | Express fixes it. The module sets it on Standard, and a topic can override it |
| `num.partitions=12` | Broker settable (applies to auto-created topics) |
| `compression.type=producer` | Set per topic by dfe-engine |
| `log.retention.hours=72` | Settable, from the dial's `kafka.msk.log_retention_ms` |
| `log.retention.bytes` (unset) | Settable (leave off or -1) |
| `log.segment.bytes` (1 GiB) | Settable, DFE keeps the default |
| `message.max.bytes=16777216` | Settable, keep it in step with `replica.fetch.max.bytes` |

`dfe-ops init` writes 72 hours to `kafka.msk.log_retention_ms` for a managed broker. dfe-engine sets `compression.type` on each topic it creates, so the broker needs none.

Express holds every topic at three copies and you can't weaken it per topic. On Standard the module sets all three on the broker, because AWS's own default lets a broker that missed writes become leader. They cover a topic that doesn't name them. A topic made with two copies keeps two, and has one left while MSK restarts a broker, so check any topic you made by hand with `kafka-topics.sh --describe`.

### Broker type and TLS version

MSK speaks TLS 1.2 unless a TLS security policy (`tls.security.policy`) says otherwise. Only Standard brokers take one. AWS doesn't list it among the settings an Express broker takes. So `kafka.msk.broker_type` picks the TLS version too.

| `broker_type` | `tls_security_policy` | TLS version | Storage | Broker-count scaler |
|---|---|---|---|---|
| `standard` (what `dfe-ops init` writes) | `MSK-TLSv1.3-Only-2026` | 1.3 only, what cnsa2 needs | EBS, sized by the resolver | off, and rejected if set |
| `standard` | unset | 1.2 | EBS, sized by the resolver | off, and rejected if set |
| `express` | none (rejected if set) | 1.2, a named exception on DFE's Kafka clients under cnsa2 | MSK-managed | on |

- A new cluster takes `MSK-TLSv1.3-Only-2026` directly. An existing one moves one policy at a time, through `MSK-TLSv1.3-2026` first. The root ignores `configuration_info` after create, so you make that move with `aws kafka update-cluster-configuration`.
- Every policy needs Kafka 3.6 or later. The root rejects a set policy below that.
- The resolver sizes a Standard broker's EBS volume from retention and ingest (`resolved_shapes.msk-broker.data_volume`). MSK grows a volume and never shrinks one. The aws root provisions throughput at the larger of the resolver's figure and `kafka.msk.broker_storage_throughput_mib_s`. The plan refuses more than the broker size takes, which `sizing/sizing.yaml` lists under `provisioned_throughput_max_mib_s`.
- Standard has no intelligent rebalancing, so a broker added later takes no partition. That's why the scaler is Express only. Scale a Standard cluster by broker size.
- Changing `broker_type` changes the resolver's provider, which it locks: re-run `scripts/resolve_sizing.py` with `--previous sizing/resolved.yaml --migrate`.

Under cnsa2, DFE's Kafka clients name an exception for MSK (scalo's per-connection `tls.exception`), which the layer 2 appset writes into each app's config file and dfe-engine's `engineTls.exceptions.kafka`:

- `signatures: public_pki` on every cluster, because MSK's ACM certificate chain is RSA. The cnsa2 groups and TLS 1.3 suites stay.
- `versions: tls12` as well, when the policy is unset or `MSK-TLS1.2-Default-2026`. scalo takes a TLS 1.2 exception only under an operator OpenSSL config, so bootstrap writes ConfigMap `dfe-kafka-openssl-tls12` (TLS 1.2 floor, `TLS_AES_256_GCM_SHA384`) and the appset points every Kafka client's `OPENSSL_CONF` at it, the engine included. Under a TLS 1.3 policy neither is set and scalo's own TLS 1.3 floor holds.

## OpenTofu: MSK Provisioned (SASL/SCRAM-512)

This is the DFE `msk` provider path. It's a provisioned cluster with a custom configuration carrying the DFE broker defaults, SASL/SCRAM auth backed by Secrets Manager, and the SCRAM secret associated to the cluster. Your tfvars set the Kafka version, broker count, broker type and volume size. They're never literals in the `.tf`.

<details>
<summary>MSK Provisioned OpenTofu template</summary>

```hcl
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "<exact pin>" # versions.yaml providers.hashicorp-aws is what DFE's roots run
    }
  }
}

# --- Custom broker configuration: the DFE opinionated defaults ---
resource "aws_msk_configuration" "dfe" {
  kafka_versions = [var.kafka_version] # aws kafka list-kafka-versions prints the ACTIVE ones
  name           = "dfe-kafka"

  server_properties = <<-PROPERTIES
    auto.create.topics.enable=false
    default.replication.factor=3
    min.insync.replicas=2
    unclean.leader.election.enable=false
    num.partitions=12
    log.retention.ms=259200000
    message.max.bytes=16777216
    replica.fetch.max.bytes=16777216
    replica.lag.time.max.ms=30000
    # TLS 1.3 alone, Standard brokers on Kafka 3.6+. A properties value runs to the end of its line, so no comment after it.
    tls.security.policy=MSK-TLSv1.3-Only-2026
  PROPERTIES
}

# --- KMS key for the SCRAM secret (Secrets Manager requires a CMK, not the AWS-managed key) ---
resource "aws_kms_key" "dfe_kafka" {
  description = "DFE MSK SCRAM credential encryption"
}

# --- SCRAM credential in Secrets Manager (name MUST start with "AmazonMSK_") ---
resource "aws_secretsmanager_secret" "dfe_kafka_user" {
  name       = "AmazonMSK_dfe-kafka-user"
  kms_key_id = aws_kms_key.dfe_kafka.key_id
}

resource "aws_secretsmanager_secret_version" "dfe_kafka_user" {
  secret_id     = aws_secretsmanager_secret.dfe_kafka_user.id
  secret_string = jsonencode({ username = "dfe-kafka-user", password = var.dfe_kafka_password })
}

# --- The provisioned cluster ---
resource "aws_msk_cluster" "dfe" {
  cluster_name           = "dfe-kafka"
  kafka_version          = var.kafka_version
  number_of_broker_nodes = var.broker_count # a multiple of the subnet count, RF3 across AZs

  broker_node_group_info {
    instance_type   = var.broker_instance_type
    client_subnets  = var.private_subnet_ids # 3 subnets in 3 AZs
    security_groups = [aws_security_group.msk.id]
    storage_info {
      ebs_storage_info { volume_size = var.broker_volume_gib }
    }
  }

  configuration_info {
    arn      = aws_msk_configuration.dfe.arn
    revision = aws_msk_configuration.dfe.latest_revision
  }

  client_authentication {
    sasl { scram = true }
  }

  encryption_info {
    encryption_in_transit {
      client_broker = "TLS"        # SASL_SSL: SCRAM over TLS -- the DFE floor
      in_cluster    = true
    }
  }
}

# --- Bind the SCRAM secret to the cluster ---
resource "aws_msk_scram_secret_association" "dfe" {
  cluster_arn     = aws_msk_cluster.dfe.arn
  secret_arn_list = [aws_secretsmanager_secret.dfe_kafka_user.arn]
  depends_on      = [aws_secretsmanager_secret_version.dfe_kafka_user]
}

output "bootstrap_brokers_sasl_scram" {
  value = aws_msk_cluster.dfe.bootstrap_brokers_sasl_scram
}
```

</details>

Point DFE at the `bootstrap_brokers_sasl_scram` endpoint with provider `msk` (see "Wiring back to DFE" below).

`aws_msk_cluster` creates no topics, and on a cluster carrying the DFE configuration nothing else will either. `auto.create.topics.enable` is false, so the partition count per source is an explicit number and not a broker default. dfe-engine creates the topics at startup from the topic set dfe-schemas declares, under the ACLs the bootstrap Job in [aws-msk-operations.md](aws-msk-operations.md#the-bootstrap-job----acls) writes. Leave them to it. A topic created any other way keeps its partitions and configs, and the engine doesn't reshape them.

To drive the bootstrap Job that writes the ACLs by hand, scale brokers, route telemetry or open the broker security group's ports, read [aws-msk-operations.md](aws-msk-operations.md).

## Wiring back to DFE

- `kafka.mode=external`, `kafka.external.bootstrap=<bootstrap endpoint>`.
- `kafka.securityProtocol=SASL_SSL`. The SCRAM listener on 9096 is TLS alone, and every app chart and dfe-engine read their protocol from this one dial. On the aws root you set none of this by hand. `DFE_KAFKA_PROVIDER=msk` reaches bootstrap, which puts the mode, the endpoint and `SASL_SSL` on the Argo cluster secret for the layer 2 appsets to hand on.
- `kafka.external.provider` is the identity the chart derives the SASL mechanism from. `msk` gives `SASL_SSL` and `SCRAM-SHA-512`, and credentials come from the external secret in the deployment's secrets store, Secrets Manager on AWS (`kafka.external.auth.type=scram`).
- Client config: `dfe kafka client-config --provider msk` prints the derived settings from the canonical provider table.
- TLS policy: the aws root hands bootstrap `DFE_KAFKA_TLS_POLICY`, the cluster's policy name or empty. For an MSK cluster built elsewhere, set it yourself before bootstrap runs, or leave it empty for TLS 1.2. Bootstrap rejects a name MSK doesn't publish, and rejects one on any other provider.

## Verification: what is and isn't confirmed

Confirmed against the platform's documentation (sources in the README):

- MSK Provisioned exposes `server_properties`, including all the DFE broker defaults.
- On Express, topic-level RF, `min.insync.replicas` and `unclean.leader.election.enable` are protected, and RF is forced to 3.
- The `aws_msk_configuration` and `aws_msk_scram_secret_association` resources are current in the provider.

The bootstrap Job's pinned jar is verified. `versions.yaml` pins `services.aws-msk-iam-auth`, and the Job checks the downloaded jar against the sha256 in `values.yaml`.

NOT verified:

- The bootstrap Job on a stack newer than the one DFE ran on MSK. The `services.aws-msk-iam-auth` jar version has changed since.
- The broker type (`broker_shape_ref`) and count the resolver picks, against your throughput.
- That an Express broker rejects `tls.security.policy`. AWS doesn't list it for Express, and DFE hasn't tried it.
- A Kafka client handshake with either exception against MSK. The exceptions need the DFE apps on a scalo release that takes `tls.exception` on Kafka.
- Any Standard broker cluster. DFE tested MSK on Express alone, and the Standard sizing takes strimzi's figures from AWS's right-sizing benchmark rather than an MSK run.
- That every `server.properties` key above is permitted on the Kafka version you pick. The allowed set varies by version, so check the AWS "Custom MSK configurations" page.

Treat the snippets as templates. Run `tofu validate` and plan against your account before you apply.
