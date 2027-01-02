# managed-kafka -- module contract

REFERENCE. The Kafka a deployment gets when it does not run its own. One body per
VENDOR, not per cloud, because only one of them is cloud-bound:

| Body | Status | What it is | Clouds |
|------|--------|------------|--------|
| `msk/` | built | Amazon MSK Provisioned, Standard or Express brokers | AWS only |
| `redpanda-cloud/` | built, AWS half | Redpanda Cloud Serverless on AWS PrivateLink | AWS; the vendor offers Serverless private connectivity nowhere else |
| `confluent-cloud/` | built, AWS half | Confluent Cloud on Confluent's own private networking | AWS; GCP and Azure need their own second provider |
| `strimzi/` | not built | Strimzi in the cluster we already have | any, including on-prem |

Every body takes the inputs below, produces the outputs below, and passes the
contract test in `tests/`. A body that needs an input the contract does not name
is a contract change, not a body detail: add it here first, then to every body,
then to the test.

There is one test FILE per body -- `contract.tftest.hcl` for `msk/`,
`contract-<body>.tftest.hcl` for the rest -- and not by preference. A file-level
`mock_provider` has to resolve against the `required_providers` of every run's
module in that file, so a `mock_provider "redpanda"` sitting beside a run
against `./msk` resolves to a `hashicorp/redpanda` that does not exist. The
assertions are the same in each file; only the mocks differ.

MSK is the only cloud-native Kafka DFE supports. On GCP and Azure the answer is
an egress-safe Redpanda Cloud or Confluent Cloud, through that vendor's own
provider -- so the contract treats SaaS-with-private-connectivity as the primary
case and MSK as the one native implementation, rather than the reverse.

Which body a cloud may select, and on which vendor cloud, is
`terraform/modules/managed-backends/offering.yaml`: a SaaS cluster is always the
vendor's instance on the deployment's own cloud
(docs/deployment/managed-backends.md).

## Two providers, designed in now

A SaaS body configures TWO providers: the vendor's, which creates the cluster,
and the cloud's, which accepts the private-link attachment from its side. The
handshake has two ends and neither provider can do the other's half. That is
declared here before any body is written because retrofitting a second provider
into a module is a rewrite, not an edit.

`msk/` and `strimzi/` each need one provider, and satisfy the contract without
using the second.

## Inputs

| Input | Type | Meaning |
|-------|------|---------|
| `implementation` | `string` | `msk`, `redpanda-cloud`, `confluent-cloud`, or `strimzi`. Selects the body; each body asserts it is the one named. |
| `connectivity` | `string` | `private` (the default, and the only one a product deploy should use) or `public`. |
| `tier` | `string` | `confluent-cloud` and `redpanda-cloud` only: the vendor's cluster type, pinned in tfvars because neither vendor publishes a generation to resolve. `render_dial.py` sends `freight` and `serverless` when the dial names none. |
| `name` | `string` | Name prefix for every resource the body creates, and the cluster's own name. |
| `env` | `string` | Deployment environment, for the names and descriptions that have to distinguish two deployments in one account. |
| `network` | the cluster module's `network` output | `{ vpc_id, cidr, azs, private_subnet_ids, public_subnet_ids }`. Where the brokers attach, or what the private link reaches. |
| `broker_shape_ref` | `string` | Indexes the resolver's shapes, exactly as node pools do. MSK's broker namespace is its own (`kafka.m7g.large`, `express.m7g.large`) and runs generations behind EC2, so the resolver answers it separately. |
| `broker_type` | `string` | `msk`-only, from tfvars: `standard` or `express`, no default in the body. `dfe-ops init` writes `standard`, the one that takes a TLS security policy. |
| `broker_storage_gib`, `broker_storage_throughput_mib_s` | `number` each | `msk`-only, Standard only: EBS size per broker from the resolver's `data_volume` (else tfvars), and provisioned throughput, the higher of the resolver's and tfvars, or null. Above `broker_storage_throughput_max_mib_s`, which the root reads from `sizing/sizing.yaml` for the broker size, the plan fails. Express takes neither. |
| `tls_security_policy` | `string` | `msk`-only, Standard only: MSK's TLS policy name, or null for MSK's TLS 1.2 default. |
| `resolved_shapes` | `map(object({ instance_types, arch, root_volume, data_volume }))` | Auto-selected by the shape resolver, keyed by `shape_ref`: MSK's broker type comes from MSK's own compute-family names under the generation policy `shapes/compute-shapes.yaml` sets for `msk-broker`. An instance type is never written by hand. |
| `broker_count` | `number` | Auto-sized by `scripts/resolve_sizing.py`, else from tfvars. Three at the floor, and a multiple of the availability-zone count. Replication factor and minimum in-sync replicas are the profile's, not this module's. |
| `kafka_version` | `string` | The broker version, in the provider's own spelling, pinned in tfvars: nothing resolves it, so the dial names the newest the vendor lists as active. No default, because a default rots into a deprecated line silently. |
| `client_cidrs` | `list(string)` | Who may reach the brokers. Empty means the whole VPC the cluster module built. |
| the tuning settings | `number` each | `num_partitions`, `log_retention_ms`, `message_max_bytes`. The canonical broker profile, already reduced to what this implementation accepts -- named and validated rather than an opaque map, because a map cannot be checked against a provider's read-only list and a setting silently dropped is the failure mode this contract exists to prevent. A body APPLIES what it is given and reports what its provider refuses, and does not decide what is applicable. `msk` takes all three, as broker settings. `confluent-cloud` takes `message_max_bytes` alone, to check it against the tier's per-topic ceiling, and `redpanda-cloud` takes none. No body creates a topic: dfe-engine creates every one at startup from the dfe-schemas manifest, on every provider, and the root hands it the size and retention as `DFE_KAFKA_MESSAGE_MAX_BYTES` and `DFE_KAFKA_RETENTION_MS`. No default in any body: the resolver sizes `num_partitions` and the root's dial states the other two, so a value cannot drift between the copies silently. |
| `kms_key_arn` | `string` | The deployment's own key, from the cluster module. Encrypts the data at rest and the credential. |
| `eks_cluster_name`, `pod_identity`, `pod_identity_trust_policy_json` | | The workload identity the bootstrap Job runs as, for a body whose provider needs one. |
| `autoscaling` | `object({ enabled, max_brokers, step, per_broker_capacity_mb_s, headroom, period_seconds, evaluation_periods })` | `msk`-only: broker-count scaling, since AWS gives Express no native equivalent. The resolver sizes `max_brokers` and `per_broker_capacity_mb_s`, and a figure in the dial wins. `headroom` is the fraction of that capacity the scaler adds brokers above. On by default on Express, off on Standard, where it is refused: an added Standard broker takes no partition. `period_seconds` is how often the scaler runs and `evaluation_periods` how many consecutive periods it judges. Ignored by both SaaS bodies, whose vendor already elastic-scales. |
| `broker_scaler_runtime` | `string` | `msk`-only, from tfvars: the Lambda runtime the broker scaler's inline handler runs on, rendered from `versions.yaml`'s `lambda-runtimes`. No default, and a value that is not a `python3.N` runtime is refused at plan. |
| `account` | `string` | `msk`-only. The AWS account id, which ends the broker-log bucket's name because S3 names are global |
| `telemetry` | `object({ sink, retention_days, forced_retention_days })` | `msk`-only, from tfvars: where the broker logs land. `otel` ships them to an S3 bucket this body creates, for DFE's own OTel feed; `cloudwatch` is the opt-in AWS-native path. `forced_retention_days` is the broker scaler's Lambda log group, CloudWatch under either sink. Neither SaaS body emits a CloudWatch-shaped broker log, so neither takes this input. |
| `secret_recovery_window_days` | `number` | `msk`-only. Secrets Manager's deletion delay for the SCRAM credential, set by the root from `tags.lifecycle`: the vendor's own window for a persistent deployment, 0 for an ephemeral one torn down and rebuilt under the same name, where a window would fail the second create on a name that still exists. |
| `region` | `string` | `confluent-cloud`-only, and read only on `connectivity = public`: on `private` the region is discovered from the VPC's own provider configuration, because a private attachment has to sit in the same region as the network it attaches to. `basic` tier has no VPC to discover it from, so this is that path's only source. The aws root passes the deployment's own region. |
| `environment_id` | `string` | `confluent-cloud`-only. A standing Confluent environment (`env-` id) to create the cluster in; empty creates one named `<name>-<env>`. |
| `resource_group_id` | `string` | `redpanda-cloud`-only. A standing Redpanda resource group (a UUID) to create the cluster and its private link in; empty creates one named after the deployment. |
| `cloud` | `string` | `confluent-cloud` and `redpanda-cloud` only, with no default. The vendor's own token for the deployment's cloud (`AWS` for Confluent, `aws` for Redpanda), which the root reads from `terraform/modules/managed-backends` and never from the dial, so the cluster is always the vendor's instance on the deployment's own cloud. Each body builds the AWS half of the private handshake and refuses any other token. |

## Outputs

| Output | Type | Meaning |
|--------|------|---------|
| `bootstrap` | `string` | NORMALISED to bare `host:port`, comma-separated. MSK, Confluent and Redpanda each return this differently -- with a scheme, with a suffix, as a list -- and every DFE reader downstream wants one spelling. |
| `bootstrap_port` | `number` | The SASL/SCRAM (or, for Confluent, SASL/PLAIN) client port -- `9096` on `msk`, `9092` on `confluent-cloud` and `redpanda-cloud`. A LITERAL known at plan time, unlike `bootstrap`'s host, so a consumer can key a `for_each` on the target before the broker exists. |
| `bootstrap_iam` | `string` | The IAM-authenticated endpoint, where the provider has one. The bootstrap Job's path; empty on a body with no such mechanism. |
| `auth_type` | `string` | `scram`, `plain` or `iam`. The chart's `external.auth.type` takes it unchanged. |
| `credential_ref` | `string` | A REFERENCE into the secrets store, never a value. |
| `network_attachment` | `object({ security_group_id, subnet_ids })` | The cloud-side half of the private handshake, so the caller can route to it and a later module can reach it. |
| `cluster_arn` | `string` | The vendor's handle on the cluster, for the IAM policies and CloudWatch alarms a caller adds outside this module. |
| `broker_log_bucket` | `string` | `msk`-only. The S3 bucket broker logs land in under `telemetry.sink = otel`. Empty under `cloudwatch`, and empty on both SaaS bodies. |
| `dfe_api_key`, `dfe_api_secret` | `string` | `confluent-cloud`-only. The DFE principal's API key id and secret, which SASL PLAIN takes as username and password. The secret is `sensitive`; the root hands both to the secrets module and re-exports neither. |

No `zookeeper` output. Every supported line is KRaft, and a body that returned
one would be describing a cluster we do not build.

## Rules every body follows

- **Private by default.** `connectivity = "private"` is the default and a body
  refuses to create a publicly reachable broker without `public` being asked
  for explicitly.
- **No credential in an output value.** `credential_ref` names a secret; the
  secret itself lives in the store. The one exception is a credential the
  vendor mints inside the body, which has no other way to reach the store:
  `confluent-cloud`'s `dfe_api_secret`, marked `sensitive` and consumed by the
  root's secrets module alone.
- **The bootstrap string is bare.** No scheme, no trailing comma, no list --
  `host:port[,host:port]`.
- **The tuning block is data.** A setting the implementation manages or refuses
  is reported, not silently dropped.
- **No provider block.** A body declares `required_providers` and nothing else;
  the root configures the provider.
- **Nothing hardcoded.** A broker type comes from the shape resolver and every
  count, tier, retention and tuning value from tfvars. The only literals allowed
  are ones the vendor's own API defines: managed policy names, service
  principals, and the port numbers the protocol fixes. Each carries a one-line
  comment saying why it is structural. The rule is stated once in
  `terraform/README.md`.

## What `msk/` builds

Standard brokers by default, Express as the opt-in (`broker_type`). Only a
Standard broker takes `tls.security.policy`, so only Standard reaches the TLS
1.3 cnsa2 needs. AWS lists no TLS policy among the settings an Express broker
takes, so Express stays on TLS 1.2. MSK upgrades a Standard cluster to Express
in place (docs.aws.amazon.com/msk/latest/developerguide/bestpractices.html).

Standard brokers carry EBS storage the resolver sizes from retention and
ingest. Express manages its own (no `storage_info`). Express holds most of the
canonical profile read-only: the thread pools, the replication factor, the
segment size and unclean leader election are all refused. So both types get
the same `aws_msk_configuration`: `num.partitions`, `log.retention.ms`,
`auto.create.topics.enable=false` and the 16 MiB size chain
(`message.max.bytes` and `replica.fetch.max.bytes`), and Standard's
`tls.security.policy`. `log.retention.bytes` has no derivation here: time
bounds retention, and the resolver sizes Standard's volume to hold it.

Authentication is BOTH SASL/SCRAM and SASL/IAM. DFE's apps stay on SCRAM and
need no change. IAM exists for the in-cluster bootstrap Job alone: Kafka ACLs
live in the data plane, so tofu cannot write them, and once the cluster stops
granting by default nothing can create the FIRST ACL unless it is already
permitted. Under SASL/IAM the IAM policy is the authorisation and no ACL has to
exist, which is the way in. The Job writes ACLs, not topics, and is chart
work. This module binds its role by Pod Identity.

Three MSK-specific traps the body honours, and one that does not apply:

- The SCRAM secret's name must start with `AmazonMSK_` and it must be encrypted
  with a customer-managed key. MSK refuses both otherwise, and reports it as an
  association failure rather than a create failure.
- The secret CONTAINER is created before the cluster and its VERSION after it.
- `lifecycle.ignore_changes` on `configuration_info` and `client_authentication`,
  because MSK rewrites both out of band and tofu would fight it on every plan.
  A deliberate change to either is landed by removing the ignore for that apply.
- `ebs_storage_info` is dfe-core's third ignore and is not ignored here: no
  storage autoscaling grows the volume behind tofu's back, and MSK refuses a
  shrink at apply.

On Express, intelligent rebalancing is declared `ACTIVE` rather than left to
the API default, so a broker added later has the existing partitions moved
onto it. Standard has no intelligent rebalancing, so it sends no block.
Enabling it forecloses Cruise Control on the same cluster -- one rebalancer per
cluster, and on MSK it is MSK's.

**Broker logs follow `telemetry.sink`**, never both destinations at once.
`otel` delivers them to an S3 bucket this body creates --
lifecycle-expired at `telemetry.retention_days`, SSE-KMS on the deployment's own
key, public access blocked, `force_destroy` true unconditionally because it is
log spill and not data DFE keeps (unlike the CloudTrail bucket in
`terraform/environments/aws/cloudtrail.tf`, whose `force_destroy` DOES follow
`tags.lifecycle` -- a management-event trail is closer to data worth keeping
on a persistent deployment).
`cloudwatch` keeps the CloudWatch log group at `telemetry.retention_days`
instead and builds no bucket. `open_monitoring` (JMX + node exporter) stays on
under both -- it is scraped in-cluster, not delivered through either sink,
open to the whole VPC on 11001/11002 regardless of how `client_cidrs` narrows
the Kafka ports.

This body does NOT own or extend the deployment KMS key's policy. The log
delivery service (`delivery.logs.amazonaws.com`) authenticates against a
resource policy rather than an IAM identity, so the grant it needs has to
live in the key's own policy -- but `aws_kms_key_policy` REPLACES a key's
whole policy, so a second such resource against the same key silently
strips whatever the first one granted. `kubernetes-cluster/aws` is the key's
ONE policy owner for exactly this reason (its `CONTRACT.md`,
`key_policy_grants`); this body has no `aws_kms_key_policy` resource of its
own, and the root computes the `delivery.logs.amazonaws.com` grant and hands
it to the cluster module when `provider == "msk" && telemetry.sink ==
"otel"`.

## What both SaaS bodies share

The vendor runs the brokers, so neither body sizes, tunes or versions them.
`broker_shape_ref`, `resolved_shapes`, `broker_count`, `kafka_version`,
`kms_key_arn`, `eks_cluster_name`, `pod_identity` and
`pod_identity_trust_policy_json` are declared and NOT APPLIED; each variable's
description names the vendor mechanism that replaces it. Neither body creates a
topic. dfe-engine creates them at startup, under the topic Create grant each
body writes, and applies the message size per topic.

Both add a `cluster_id` output, the vendor's own handle. `msk/` needs none: its
handle IS an ARN and `cluster_arn` carries it.

Both return empty for `bootstrap_iam`. There is no
in-cluster bootstrap Job on either path -- the vendor's provider writes the
ACLs itself. That is also why the data-plane resources reach the
vendor's own API, and on private connectivity that API is private: **tofu itself
has to run inside the VPC**, or behind a resolver rule that forwards the
cluster's domain into it. A cloud test cycle runs outside the VPC, so it sets
the dial's `kafka.connectivity` to `public`.

Both take a standing parent for the cluster -- `environment_id` on Confluent,
`resource_group_id` on Redpanda -- so a run that creates and destroys a cluster
leaves the environment or group it sat in alone. Empty creates one per
deployment, as before.

## What `redpanda-cloud/` builds

Serverless, the only tier the organisation can create. Dedicated and BYOC are
Request-access and neither publishes a rate card, so `tier` accepts all three
and REFUSES the two quote-only ones at plan with the reason. They are
`redpanda_network` plus `redpanda_cluster` with `cluster_type` set to the tier.

`connectivity = "private"` is the default and builds a real attachment.
`redpanda_serverless_private_link` publishes an AWS VPC endpoint service and
allows this account's root principal, read from the caller rather than written
down; the `aws` provider creates the interface endpoint in the private subnets.
`private_dns_enabled` is on, which is what resolves the seed brokers inside the
VPC with no hosted zone of ours. Another VPC or an on-prem network resolves the
cluster domain through a Route 53 Resolver inbound endpoint and a forwarding
rule -- never by pointing a rule at the VPC's own `.2` resolver.

SASL/SCRAM-SHA-512, matching on-prem. The password reaches Redpanda as a
WRITE-ONLY argument so it never lands in state, which is why this body's floor
is OpenTofu 1.11 and why `scram_password_version` exists: a write-only value
cannot be compared between plan and apply.

`allow_deletion` defaults to TRUE. Every Redpanda resource defaults it false,
which makes `tofu destroy` refuse. The aws root sets it from the dial's
`tags.lifecycle` -- false for anything but `ephemeral` -- so a persistent
deployment gets the vendor's own refusal without a customer having to ask for
it by hand.

## What `confluent-cloud/` builds

**SASL PLAIN over TLS, never SCRAM, on every tier.** `auth_type` is `plain` and
the credential is an API key and secret, the key being the username. DFE derives
the mechanism from the provider name, so this costs no code change -- but any
note saying Confluent does SCRAM is wrong.

`tier` is `freight` (the default), `enterprise` or `basic`. Freight has no
public endpoint and Basic has no private networking, so `connectivity` refuses
`freight` + `public` and `basic` + `private` at plan. Dedicated is not offered:
provisioned CKUs with no published rate.

The two private tiers take DIFFERENT handshakes, which is the trap:

- **Freight is a Private Network Interface, not PrivateLink.** Confluent's
  brokers attach to network interfaces in OUR VPC. The body creates them, grants
  Confluent's own AWS account `INSTANCE-ATTACH` on each -- that account ID read
  from `confluent_gateway`, never written down -- and hands the IDs to a
  `confluent_access_point`. Confluent documents 17 per subnet, 51 across three
  zones. `network_interfaces` is a SET with a six-interface floor, so the IDs
  must be distinct.
- **Enterprise is PrivateLink.** `confluent_private_link_attachment` publishes
  the endpoint service, the `aws` provider creates the endpoint, and
  `confluent_private_link_attachment_connection` names it back to Confluent. The
  service publishes no verified private DNS name, so `private_dns_enabled` is
  off and a private hosted zone serves the cluster's domain -- a wildcard record
  plus a zonal record per zone, which keeps a client's traffic in its own zone.

`private_network_interface_ids` takes interfaces the caller already created and
already permitted. Empty is the normal path. It is the way out if the access
point refuses interface IDs still unknown at plan, splitting the Freight
attachment across two applies; the contract test uses it because a mocked
provider cannot give 51 instances 51 distinct IDs.

TWO service accounts, for the reason MSK enables both SASL/IAM and SASL/SCRAM:
something must be allowed to write the first ACL, and it must not be the
credential DFE runs as. The manager account holds `CloudClusterAdmin` and is
tofu's alone; the DFE account holds the on-prem grant set and nothing more.
Confluent's principal is the service account's `sa-` ID, not its display name.

**Confluent caps a topic's `max.message.bytes` by cluster type**: 8,388,608 on Basic and Standard, 20,971,520 on Enterprise and Dedicated (docs.confluent.io/cloud/current/topics/manage.html), and 20 MB on Freight in the cluster-type limits table (docs.confluent.io/cloud/current/clusters/cluster-types.html). So `freight` and `enterprise` carry the chain's 16 MiB and `basic` does not, and a topic that sets nothing takes Confluent's default of 2,097,164. dfe-engine applies what it is given rather than clamping it -- a setting quietly halved is worse than one the vendor rejects out loud -- and a `check` block keyed on `tier` warns at plan. The refusal happens before the body: the aws root's `kafka` validation and `render_dial.py` both refuse a `message_max_bytes` above 8,388,608 on `basic` or `standard`, because Confluent refuses the engine's topics only after the cluster exists.
