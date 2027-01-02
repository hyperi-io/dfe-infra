<!--
Project:   DFE (Data Fusion Engine) - product suite
File:      docs/deployment/kafka/aws-msk-operations.md
Purpose:   Operator guide for a running DFE-on-MSK deployment -- the ACL and
           topic bootstrap flow, broker-count autoscaling, and telemetry
           routing.
Language:  Markdown
License:   see repository LICENSE
Copyright: HyperI / DFE contributors
-->

# Running DFE on AWS MSK

Provisioning, the OpenTofu module and the wiring back to DFE are in [aws-msk.md](aws-msk.md).

## The bootstrap Job -- ACLs

Kafka ACLs live in the **Kafka data plane**, not the AWS control plane, so no
`tofu apply` can write one: the AWS provider has no such call, and the brokers sit
in private subnets your deploy runner cannot reach. Once the cluster stops
granting by default, nothing can write the first ACL unless it is already
permitted. Topics have the same problem from the other end --
`auto.create.topics.enable=false`, and dfe-loader treats "no matching topics" as
fatal.

So the kafka chart runs an in-cluster Job, rendered only at
`kafka.mode=external` with `kafka.external.provider=msk`
(`helm/charts/kafka/templates/msk-bootstrap-job.yaml`). It authenticates with
**SASL/IAM on port 9098**, where the IAM policy is the authorisation and no Kafka
ACL has to exist yet, then:

1. grants the SCRAM principal exactly what an on-prem deployment grants -- topic
   literal `*` with Read, Write, Create, Describe, Alter, Delete, DescribeConfigs
   and AlterConfigs (every topic call dfe-engine makes), consumer groups by the
   `dfe-` prefix with Read and Describe
2. prints the resulting ACL list, and exits non-zero on any failure.

It creates no topic: dfe-engine creates the bootstrap topic set at its own
startup, which is why the grant includes Create.

**One principal, one ACL set, for the whole fleet.** One SCRAM principal
holds the ACLs for every DFE app, as on-prem. A compromised app credential
therefore reaches every topic.

**The IAM identity exists for this bootstrap path alone.** Every DFE app still
authenticates with SASL/SCRAM-512 on 9096, and the cluster enables both mechanisms so
the Job can write the grants the apps rely on. Nothing is mounted into the Job --
EKS Pod Identity supplies the credential.

The Job runs `kafka.cliImage`, Strimzi's Kafka image from quay.io at the brokers' Kafka version. It ships `kafka-acls.sh` and `kafka-topics.sh` but not the MSK IAM login module, so an init container fetches `aws-msk-iam-auth-<version>-all.jar` from its GitHub release and refuses it unless the sha256 matches the pinned one. An air-gapped deploy sets `url` to an internal mirror, and the checksum still has to match.

**On the standard AWS path, `kafka.mode`, `kafka.external.provider`,
`bootstrapIam` and `credentialRef` are wired, not set.** `bootstrap.sh` derives
`DFE_KAFKA_MODE=external` from `DFE_KAFKA_PROVIDER=msk` and carries the aws root's
`DFE_KAFKA_BOOTSTRAP_IAM` and `DFE_KAFKA_CREDENTIAL_REF` outputs onto the cluster
secret. The `layer2-data` ApplicationSet turns those annotations into the kafka
chart's values, so the Job and its ServiceAccount render with no manual step once
the dial names `kafka.provider: msk`.

## What you set

The wiring above sets `kafka.mode`, `kafka.external.provider`, `bootstrapIam` and `credentialRef` for a `kafka.provider: msk` deploy on this path. Name them by hand only when driving the chart directly (a bespoke overlay, or outside `bootstrap.sh`).

- `kafka.mode` and `kafka.external.provider`: `external` and `msk`. The Job renders for nothing else.
- `kafka.external.msk.bootstrapIam`: the 9098 bootstrap string, `bootstrap_brokers_sasl_iam`. Empty renders no Job.
- `kafka.external.msk.scramUsername`: the principal the ACLs are written for. It must equal the username in the `AmazonMSK_` secret.
- `kafka.external.msk.credentialRef`: the `AmazonMSK_` secret's ARN, the cluster secret's `dfe.hyperi.io/kafka_credential_ref`. It's the one copy of the credential: the apps' `dfe-kafka-user` reads its password from it through the `dfe-secret-store-unprefixed` store, and no `kafka/msk` seed exists.
- `kafka.external.msk.region`: optional. Empty uses the Pod Identity agent's own `AWS_REGION`.
- `kafka.external.msk.bootstrap.serviceAccount`: the ServiceAccount the Job runs as.
- `kafka.external.msk.bootstrap.iamAuth.version`, `.sha256` and `.url`: the jar pin, its published checksum and the mirror override.

**The service account name and the release namespace must match the Pod Identity
association**, which `managed-kafka/msk` takes as
`pod_identity = { namespace, service_account }` with no defaults. Rename either
side and the agent hands the pod no credential, so the Job fails at the SASL
handshake rather than at admission.

The Job is a tracked Argo resource, not a sync hook, so it stays in the
Application's resource tree and holds the app layer back until it completes.

## Changing the configuration of a live cluster

A new cluster takes the module's MSK configuration when it's created. After that OpenTofu ignores the cluster's `configuration_info`, so an apply that changes a setting, such as `num.replica.fetchers`, writes a new configuration revision and leaves the brokers on the old one. Move them to it by hand. MSK restarts the brokers one at a time.

    tofu state show 'module.kafka[0].aws_msk_configuration.this' | grep -E 'arn|latest_revision'
    aws kafka describe-cluster-v2 --cluster-arn <cluster arn> --query ClusterInfo.CurrentVersion --output text
    aws kafka update-cluster-configuration --cluster-arn <cluster arn> --current-version <current version> --configuration-info 'Arn=<configuration arn>,Revision=<latest revision>'

## Broker-count autoscaling

The scaler is Express only. A broker added to a Standard cluster takes no partition, because intelligent rebalancing is Express only, so `autoscaling.enabled` is off on `broker_type: standard` and refused if set. MSK Express has no scaling policy (`UpdateBrokerCount` is a manual API), so `managed-kafka/msk` runs a Lambda on an EventBridge schedule, every `autoscaling.period_seconds`, behind `var.autoscaling` (`enabled`, `max_brokers`, `step`, `per_broker_capacity_mb_s`, `headroom`, `period_seconds`, `evaluation_periods`, wired from the dial's `kafka.msk.autoscaling`). `scripts/resolve_sizing.py` sets `max_brokers` and `per_broker_capacity_mb_s`, and a figure in the dial wins over it. `headroom` is the fraction of that capacity a broker may reach, below 1. Each run reads the cluster's current broker count and the `BytesInPerSec` of exactly those brokers over the last `evaluation_periods`. It adds `step` brokers when every period's per-broker mean was over `per_broker_capacity_mb_s` x `headroom`, and never scales in or passes `max_brokers`.

While the scaler is on, `tofu apply` asks for the larger of the sized broker count and the live one, so an apply keeps the brokers the scaler added. It finds the live cluster by its `Name` tag. With it off, an apply asks for the sized count alone, and intelligent rebalancing can empty the extra brokers and let MSK remove them.

Before you turn the scaler off:

1. Stop its schedule with `aws events disable-rule --name <name>-msk-broker-scaler`, and wait until the cluster is ACTIVE.
2. Read the live count with `aws kafka list-nodes --cluster-arn <cluster arn> --query 'length(NodeInfoList[?BrokerNodeInfo])'`.
3. On Large set `sizing.overrides.kafka-broker.replicas` to it and re-run the resolver with `--previous`, or it spreads the load over more brokers of a smaller type. On Medium set `kafka.msk.broker_count`, render the dial and resolve again.
4. Check that the plan removes no broker, then apply it.

The tag is `Name=<name>-msk`, where `<name>` is the dial's `metadata.name`. A cluster deleted minutes ago can still be listed and fail the next plan. Plan again once this prints nothing:

    aws resourcegroupstaggingapi get-resources --region <region> --resource-type-filters kafka:cluster --tag-filters Key=Name,Values=<name>-msk --query 'ResourceTagMappingList[].ResourceARN' --output text

A run acts only on an ACTIVE cluster a full window after its last operation ended, so an overlapping or repeated run never adds a step on load read before the last one landed. A schedule beats a CloudWatch alarm here, because an alarm names a fixed broker set and notifies once per transition, so it never sees an added broker and never fires a second step while load stays high.

Express storage is MSK-managed. A Standard broker's EBS volume is sized by the resolver, and AWS's `KafkaDataLogsDiskUsed` alarm line is 85%. The Lambda's log group is CloudWatch under either sink, kept for `telemetry.aws.forced_retention_days`, and DFE's own monitoring stays on its OTel feed.

## Telemetry

DFE's monitoring goes to its OTel feed and dfe-hyperdx, never CloudWatch --
the deployment dial's `telemetry.aws.sink` decides which of MSK's forced
CloudWatch touchpoints get a workaround and which stay on AWS's path.
`otel` is the default, and `cloudwatch` is the opt-in AWS-native path for a
compliance need CloudWatch satisfies.

| Touchpoint | Under `otel` | Under `cloudwatch` |
|---|---|---|
| Broker logs | S3 bucket, expired at `retention_days` (default 2) | Log group, `retention_days` (default 7) |
| EKS audit log | CloudWatch, `forced_retention_days` | CloudWatch, `retention_days` |
| CloudTrail | S3, and a log group at `forced_retention_days` | S3, and a log group at `retention_days` |
| MSK `open_monitoring` | In-cluster scrape only | In-cluster scrape only |
| Autoscaler Lambda log | CloudWatch, `forced_retention_days` | CloudWatch, `forced_retention_days` |

Retention names are the `telemetry.aws` dial's. `forced_retention_days` is 1 unless the dial sets another.

- Broker logs under `otel` are SSE-KMS encrypted on the deployment key, and the fetcher's `object_store` source reads the bucket. Cost is XS at broker-log volumes, with storage only past the lifecycle window. CloudWatch is ingestion plus storage per GB, the dearer path at any production broker throughput.
- The EKS audit log has no other export path than CloudWatch, so it's an unavoidable exception rather than a chosen destination (`terraform/modules/kubernetes-cluster/CONTRACT.md`). `telemetry.aws.eks_log_types` picks the streams, `audit` by default. Under `otel` the otel collector reads it into the otel database ([provider logs](../../observability/provider-logs.md)), and under `cloudwatch` nothing reads it.
- CloudTrail's S3 delivery is XS at management-event volumes, and the log group adds CloudWatch ingestion plus storage under both sinks. Under `otel` the short retention bounds that cost and the collector reads the group into the otel database. `LookupEvents` access through the fetcher's `aws` source needs no bucket name.
- `open_monitoring` (JMX and node exporter) has no CloudWatch delivery option. The otel-collector gateway's Prometheus receiver scrapes it in-cluster, with no AWS-side cost.
- The autoscaler Lambda's log group is diagnostic-only and XS, a short log per scheduled run.

`terraform/modules/managed-kafka/CONTRACT.md` is the source of truth for the `telemetry` input's fields. Cost buckets are the ones [aws.md](../aws.md#how-costs-are-described) defines.

## Module design notes

The module builds Standard brokers by default and Express on `broker_type: express`. Only Standard takes `tls.security.policy`, so only Standard reaches TLS 1.3. MSK upgrades a Standard cluster to Express in place. Standard gets an EBS volume the resolver sizes, and Express manages its own storage. Express holds the thread pools, replication factor, segment size and unclean leader election read-only, so only `num.partitions`, `log.retention.ms`, `message.max.bytes`, `replica.fetch.max.bytes` and Standard's `tls.security.policy` reach the configuration of either type. `auto.create.topics.enable` stays false because dfe-engine creates the landing topics and dfe-loader treats a missing one as fatal.

The cluster enables both SASL mechanisms. SCRAM serves the apps, and IAM serves the bootstrap Job alone, because the IAM policy is its authorisation and no Kafka ACL has to exist yet.

The broker security group admits 9096 (SASL/SCRAM, every DFE app) and 9098 (SASL/IAM, the bootstrap Job above) from `client_cidrs`, the whole VPC when that list is empty. It admits 11001 and 11002 (the JMX and node exporter the `open_monitoring` scrape reads) separately, always from the whole VPC (`var.network.cidr`), so a caller narrowing `client_cidrs` for the Kafka ports does not cut off the in-cluster otel-collector's scrape. The rules are `aws_vpc_security_group_ingress_rule.brokers` and `.open_monitoring` in `terraform/modules/managed-kafka/msk/main.tf`.

The broker security group has one egress rule, 443/tcp to `0.0.0.0/0`. Secrets Manager, KMS and CloudWatch Logs have no VPC endpoint here, and AWS publishes a managed prefix list for only Secrets Manager, so scoping that one leg would leave the other two open anyway.

On the `otel` sink the log delivery service needs a grant in the deployment KMS key's own policy. The cluster module is that key's one policy owner and passes the statement in through `key_policy_grants`, because `aws_kms_key_policy` replaces the whole policy and a second one here would strip it.

MSK rewrites `configuration_info` and `client_authentication` out of band, so the cluster ignores changes to both. Remove the ignore for the one apply that lands a deliberate change.

The `AmazonMSK_` secret container exists before the cluster and its version after, which keeps the SCRAM association off the cluster's creation path. MSK rejects any other secret name, and the default `aws/secretsmanager` key, as an association failure rather than a create failure.
