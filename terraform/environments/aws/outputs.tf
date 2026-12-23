// The DFE_* set is the hand-off to bootstrap.sh, read by bootstrap/bridge.py from `tofu output -json`.

output "DFE_ENV" {
  value = var.env
}

output "DFE_CLOUD" {
  value = local.cloud
}

output "DFE_REGION" {
  value = var.provision.region
}

output "DFE_DOMAIN" {
  description = "The private zone. Everything internal answers under it and resolves inside the VPC only."
  value       = var.dns.private_zone
}

output "DFE_PUBLIC_DOMAIN" {
  description = "The delegated public zone the exposed UIs answer on. Empty when the deployment has no public names."
  value       = var.dns.public_zone
}

output "DFE_PROFILE" {
  value = var.profile
}

output "DFE_REPO_URL" {
  value = var.repo_url
}

output "DFE_TARGET_REVISION" {
  value = var.target_revision
}

output "DFE_STORAGE_CLASS" {
  value = var.storage_class
}

output "DFE_NAMESPACE" {
  value = module.naming.k8s_namespace
}

output "DFE_CLICKHOUSE_HOST" {
  value = var.endpoints.clickhouse_host
}

output "DFE_CLICKHOUSE_MODE" {
  description = "in_cluster or external, from the dial's clickhouse.mode. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/clickhouse_mode annotation, and on external layer2-data, layer2-platform and layer2-apps point clickhouse-cluster, network-policies, the otel collector and every app at DFE_CLICKHOUSE_HOST. A cluster fact rather than a deploy-repo value because wave 4 renders before the engine writes the deploy repo."
  value       = var.clickhouse.mode
}

output "DFE_CLICKHOUSE_PORT" {
  description = "The external server's HTTP(S) port, as a string, which the engine, the loader and hyperdx dial. Empty on an in-cluster server, whose ports the charts already know."
  value       = var.clickhouse.mode == "external" ? tostring(var.clickhouse.port) : ""
}

output "DFE_CLICKHOUSE_NATIVE_PORT" {
  description = "The external server's native protocol port, as a string, which the otel collector's exporter and sql_query receiver dial. Empty on an in-cluster server."
  value       = var.clickhouse.mode == "external" ? tostring(var.clickhouse.native_port) : ""
}

output "DFE_CLICKHOUSE_SECURE" {
  description = "true or false, whether the external server speaks TLS on both ports. A string, so a shell compares the literal tofu writes. Empty on an in-cluster server, whose TLS follows common.yaml's clickhouse.tls."
  value       = var.clickhouse.mode == "external" ? tostring(var.clickhouse.secure) : ""
}

output "DFE_CLICKHOUSE_USER" {
  description = "The account the apps and the collector connect to the external server as. Empty on an in-cluster server, whose account is common.yaml's clickhouse.user."
  value       = var.clickhouse.mode == "external" ? var.clickhouse.user : ""
}

output "DFE_EGRESS_CIDRS" {
  description = "Every NAT gateway's public address as a /32, comma separated: what this cluster's pods reach the internet from, whether or not the edge module is on. A guarded cloud run opens an external service's access list to these."
  value       = join(",", [for address in module.cluster.nat_public_ips : "${address}/32"])
}

output "DFE_KAFKA_PROVIDER" {
  description = "Who runs the brokers -- strimzi or redpanda in the cluster, msk/confluent-cloud/redpanda-cloud managed. The chart's kafka.provider takes it unchanged, and it is the last path segment of the credential's store key."
  value       = var.kafka.provider
}

output "DFE_KAFKA_BOOTSTRAP" {
  description = "What DFE connects to, in one spelling: the managed broker's bare host:port on msk, confluent-cloud or redpanda-cloud, and otherwise the in-cluster address the dial supplies -- empty on a brokerless profile."
  value       = local.managed_kafka.bootstrap != "" ? local.managed_kafka.bootstrap : var.endpoints.kafka_bootstrap
}

output "DFE_KAFKA_BOOTSTRAP_IAM" {
  description = "The IAM-authenticated endpoint, which the bootstrap Job alone connects to -- it is how the first Kafka ACL gets created on a cluster that grants nothing by default. Empty unless a managed broker offers one."
  value       = local.managed_kafka.bootstrap_iam
}

output "DFE_KAFKA_CREDENTIAL_REF" {
  description = "The ARN of the secret MSK authenticates against, named rather than read. On msk it is the one copy of the credential: bootstrap carries it onto the cluster secret as dfe.hyperi.io/kafka_credential_ref, and the kafka chart's ClusterExternalSecret reads the apps' dfe-kafka-user from it. Every other provider keeps the <project>/<env>/kafka/<provider> entry under DFE_SECRETS_PREFIX. Empty on a broker with no such secret."
  value       = local.managed_kafka.credential_ref
}

output "DFE_KAFKA_BOOTSTRAP_ROLE_ARN" {
  description = "The role the in-cluster bootstrap Job runs as, already associated with its service account. The chart renders the Job; this root minted what it authenticates with."
  value       = local.managed_kafka.bootstrap_role_arn
}

output "DFE_KAFKA_MESSAGE_MAX_BYTES" {
  description = "The dial's message_max_bytes for the selected managed body, as a string. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/kafka_message_max_bytes annotation, which layer2-apps.yaml carries into the dfe-engine chart's kafka.messageMaxBytes, so every topic the engine creates takes the size the clients carry rather than the provider's default. Empty on an in-cluster broker, where the engine keeps its own default."
  value = (
    var.kafka.provider == "msk" ? tostring(var.kafka.msk.message_max_bytes) :
    contains(["confluent-cloud", "redpanda-cloud"], var.kafka.provider) ? tostring(var.kafka.message_max_bytes) :
    ""
  )
}

output "DFE_KAFKA_RETENTION_MS" {
  description = "The dial's log_retention_ms for the selected managed body, as a string. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/kafka_retention_ms annotation, which layer2-apps.yaml carries into the dfe-engine chart's kafka.topicRetentionMs, so every topic the engine creates keeps the dial's retention rather than the provider's default. Empty on an in-cluster broker, where the broker's own setting applies."
  value = (
    var.kafka.provider == "msk" ? tostring(var.kafka.msk.log_retention_ms) :
    contains(["confluent-cloud", "redpanda-cloud"], var.kafka.provider) ? tostring(var.kafka.log_retention_ms) :
    ""
  )
}

output "DFE_KAFKA_TLS_POLICY" {
  description = "The MSK cluster's tls.security.policy, empty on Express brokers, on a Standard cluster with none set and on every other provider. Bootstrap turns it into the Argo cluster secret's dfe.hyperi.io/kafka_tls12 annotation: an empty or TLS 1.2 policy on msk gives every Kafka client a TLS 1.2 exception."
  value       = var.kafka.provider == "msk" ? try(coalesce(var.kafka.msk.tls_security_policy), "") : ""
}

output "DFE_OTEL_ENDPOINT" {
  value = var.endpoints.otel_endpoint
}

output "DFE_TELEMETRY_SINK" {
  description = "otel or cloudwatch, echoed from the dial."
  value       = var.telemetry.sink
}

output "DFE_KAFKA_BROKER_LOG_BUCKET" {
  description = "The S3 bucket MSK's broker logs land in under telemetry.sink = otel, for the fetcher's object-store source. Empty on every other provider and under the cloudwatch sink."
  value       = join("", module.kafka[*].broker_log_bucket)
}

output "DFE_CLOUDTRAIL_BUCKET" {
  description = "The S3 bucket CloudTrail delivers to, under both telemetry sinks. The fetcher's aws source reads it regardless of which sink is chosen. Empty when cloudtrail.enabled is false."
  value       = join("", module.cloudtrail_bucket[*].bucket)
}

output "DFE_RUN_TAGS" {
  description = "A test run's id and expiry tags, plus Inspector's exclusion tag when inspector_ec2_exclusion is on, as one line of JSON; empty when there are none. Bootstrap reads this into the Argo cluster secret's dfe.hyperi.io/run_tags annotation, which carries the same tags onto what Karpenter and the load balancer controller create -- resources default_tags never sees."
  value       = length(local.run_tags) == 0 ? "" : jsonencode(local.run_tags)
}

output "DFE_RESOURCE_TAGS" {
  description = "Every tag this root puts on what it creates -- the governance set plus a test run's tags -- as one line of JSON. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/resource_tags annotation and its own internal CA render, and layer2-edge.yaml turns the annotation into the gateway chart's tls.internalCA.persist.tags: the secrets ESO creates in Secrets Manager carry no default_tags."
  value       = jsonencode(local.tags)
}

output "DFE_EKS_AUDIT_LOG_GROUP" {
  description = "The CloudWatch log group EKS's control-plane streams land in -- unavoidable under either sink. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/eks_audit_log_group annotation for the otel collector's provider-logs receiver. Empty when telemetry.eks_log_types enables no stream."
  value       = module.cluster.audit_log_group
}

output "DFE_CLOUDTRAIL_LOG_GROUP" {
  description = "The CloudWatch log group CloudTrail delivers to, under both telemetry sinks. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/cloudtrail_log_group annotation for the otel collector's provider-logs receiver. Empty when cloudtrail.enabled is false."
  value       = join("", aws_cloudwatch_log_group.cloudtrail[*].name)
}

output "DFE_PROVIDER_LOGS_FLAVOUR" {
  description = "aws when the otel collector reads this deployment's provider logs (EKS audit and CloudTrail) from CloudWatch Logs into the otel database, which is telemetry.sink = otel with at least one log group to read. Empty otherwise. Bootstrap reads it into the dfe.hyperi.io/provider_logs_flavour annotation, which layer2-data.yaml passes to the chart's clusterTelemetry.providerLogs.flavour."
  value       = local.provider_logs_count == 1 ? "aws" : ""
}

output "DFE_TUNNEL_ADDRESS" {
  description = "The Elastic IP the fleet tunnel answers on. Bootstrap reads this into the Argo cluster secret's dfe.hyperi.io/tunnel_address annotation, which is what external-dns publishes vpn.serverCN at. Empty unless edge.tunnel.address.mode is forwarder -- on byo the deployer already holds the address and names it themselves."
  value       = join("", module.edge[*].tunnel_address)
}

output "DFE_TUNNEL_ZONE" {
  description = "The availability zone the tunnel forwarder is pinned to. Bootstrap reads this into the Argo cluster secret's dfe.hyperi.io/tunnel_zone annotation, which the edge flavour overlay turns into culvert's own zone nodeSelector -- a hop to a node in another zone crosses a boundary billed per GB. Empty unless the forwarder exists."
  value       = join("", module.edge[*].tunnel_zone)
}

output "DFE_TOOLBOX_ADMIN_CIDR" {
  description = "The toolbox instance's OWN address as a /32, which is the range culvert's admin exception is asked to admit -- the one shape it matches is a source arriving off the pod's ethernet side, never a peer. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/toolbox_admin_cidr annotation and layer2-edge.yaml turns that into peers.classes.admin.adminCIDRs, while `dfe-ops bastion up` rewrites the same annotation each cycle because the instance is rebuilt and its address moves. Empty whenever no instance exists or the dial did not ask for the reach-back: an empty value drops the annotation, and culvert then renders neither the env key nor the NetworkPolicy ingress rule. It reads the toolbox module rather than the cluster's subnet list, which is also what puts it inside a `-target=module.toolbox` apply's own dependency set."
  value       = var.edge.enabled && var.edge.tunnel.admin_peer.enabled ? module.toolbox.admin_cidr : ""
}

output "DFE_EDGE_SELF_RANGES" {
  description = "The addresses this deployment reaches its own public gateway from, comma-separated: the NAT gateways' addresses, because a pod calling the gateway's public hostname leaves by NAT, plus edge_self_ranges. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/edge_self_ranges annotation, which layer2-edge.yaml turns into the gateway chart's exposure.selfRanges. A fact, not an allow list. Empty when the edge module is off."
  value       = join("", module.edge[*].self_ranges)
}

output "DFE_EDGE_TRUSTED_PROXY_CIDRS" {
  description = "The CDN ranges in front of Envoy whose X-Forwarded-For names the client, comma-separated: edge_trusted_proxy_cidrs and nothing else. Bootstrap writes it onto the cluster secret and layer2-edge.yaml turns it into the gateway chart's ui.trusted_proxy_cidrs."
  value       = join("", module.edge[*].gateway_trusted_proxy_cidrs)
}

output "DFE_RECEIVER_EIP_ALLOCATIONS" {
  description = "The receiver NLB's Elastic IP allocation ids, comma-separated. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/receiver_eip_allocations annotation, which layer2-apps.yaml turns into the receiver chart's exposure.public.eipAllocations. Empty when the edge module or edge.receiver.eips is off."
  value       = join("", module.edge[*].receiver_eip_allocations)
}

output "DFE_RECEIVER_SUBNETS" {
  description = "The public subnet each receiver Elastic IP sits in, comma-separated in the same order as DFE_RECEIVER_EIP_ALLOCATIONS. Bootstrap reads it into the dfe.hyperi.io/receiver_subnets annotation, which layer2-apps.yaml turns into the receiver chart's exposure.public.subnets. Empty whenever DFE_RECEIVER_EIP_ALLOCATIONS is."
  value       = join("", module.edge[*].receiver_subnets)
}

output "DFE_POD_CIDR" {
  description = "The range pod addresses come from: the VPC, whose private subnets the VPC CNI hands pods addresses out of. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/pod_cidr annotation, which layer2-platform.yaml turns into network-policies' networkModel.podCIDR."
  value       = module.cluster.network.cidr
}

output "DFE_SERVICE_CIDR" {
  description = "The range EKS hands Service addresses out of. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/service_cidr annotation, which layer2-platform.yaml turns into network-policies' networkModel.serviceCIDR."
  value       = module.cluster.service_cidr
}

output "DFE_WORKLOAD_IDENTITY_ANNOTATIONS" {
  description = "Empty on this cloud. EKS Pod Identity binds a role to a service account from OUTSIDE the cluster, so no service account carries an annotation -- unlike IRSA, Workload Identity Federation and Entra Workload ID, which all need one."
  value       = "{}"
}

output "DFE_SECRETS_BACKEND" {
  value = var.secrets.backend
}

output "DFE_SECRETS_REGION" {
  value = module.secrets.store_config.region
}

output "DFE_SECRETS_PREFIX" {
  description = "Path every ExternalSecret's remoteRef is relative to."
  value       = module.secrets.store_config.prefix
}

output "DFE_ESO_ROLE_ARN" {
  description = "The role external-secrets assumes. Already associated with its service account, so this is for the record rather than for wiring."
  value       = module.secrets.eso_role_arn
}

output "DFE_ENGINE_SECRETS_PREFIX" {
  description = "The name prefix every secret dfe-engine mints sits under, <path>/engine. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/engine_secrets_prefix annotation, and layer2-apps.yaml then turns dfe-engine's store to Secrets Manager under it. The engine's role, associated with its service account here, writes there and nowhere else."
  value       = module.secrets.engine_name_prefix
}

output "DFE_KMS_KEY_ARN" {
  description = "The deployment's customer-managed key, which every secret dfe-engine mints is encrypted with. Bootstrap reads it into the dfe.hyperi.io/kms_key_arn annotation. The same key as DFE_KARPENTER_KMS_KEY_ID, under a name that does not tie the engine to a Karpenter fact."
  value       = module.cluster.kms_key_arn
}

output "DFE_DNS_PROVIDER" {
  description = "external-dns provider name. Its own default is aws, and an uncredentialled install crash-loops against Route 53 -- so it is stated rather than defaulted."
  value       = "aws"
}

// Operator-facing

output "cluster_name" {
  value = module.cluster.cluster_name
}

output "DFE_KUBE_CLUSTER_NAME" {
  description = "Bootstrap reads this into the Argo cluster secret's dfe.hyperi.io/cluster_name annotation."
  value       = module.cluster.cluster_name
}

output "DFE_VPC_ID" {
  description = "The VPC the cluster sits in, for the load balancer controller that must not learn it from instance metadata."
  value       = module.cluster.network.vpc_id
}

output "DFE_CLICKHOUSE_OBJECT_STORE_ENDPOINT" {
  description = "Bootstrap reads this into the Argo cluster secret's dfe.hyperi.io/clickhouse_object_store_endpoint annotation, which layer2-data.yaml carries into the clickhouse-cluster chart's clickhouse.objectStore.endpoint -- the fact that activates cached-object storage on this cloud (docs/deployment/storage.md)."
  value       = module.cluster.clickhouse_object_store_endpoint
}

output "DFE_KARPENTER_DISCOVERY_TAG" {
  description = "Bootstrap reads this into the Argo cluster secret's dfe.hyperi.io/karpenter_discovery_tag annotation, which layer2-platform.yaml carries into node-pools' pools.aws.cluster.discoveryTag."
  value       = module.cluster.karpenter.discovery_tag
}

output "DFE_KARPENTER_INSTANCE_PROFILE" {
  description = "Bootstrap reads this into the Argo cluster secret's dfe.hyperi.io/karpenter_instance_profile annotation, which layer2-platform.yaml carries into node-pools' pools.aws.cluster.instanceProfile."
  value       = module.cluster.karpenter.instance_profile
}

output "DFE_KARPENTER_KMS_KEY_ID" {
  description = "Bootstrap reads this into the Argo cluster secret's dfe.hyperi.io/karpenter_kms_key_id annotation, which layer2-platform.yaml carries into node-pools' pools.aws.cluster.kmsKeyId -- the same deployment CMK as kms_key_arn below."
  value       = module.cluster.kms_key_arn
}

output "DFE_NODE_USER_DATA" {
  description = "The registry cache's containerd mirror script, base64, which every managed node already runs. Bootstrap reads it into the Argo cluster secret's dfe.hyperi.io/node_user_data annotation, which layer2-platform.yaml carries into node-pools' pools.aws.cluster.userData so Karpenter's nodes run it too. Empty when nothing is cached."
  value       = local.node_user_data == "" ? "" : base64encode(local.node_user_data)
}

output "registry_cache" {
  description = "Where the nodes pull their images through: the ECR registry, each cached registry host's path in it, and the upstreams pulled directly because no credential was named. Empty when the cache is off."
  value = {
    registry = join("", module.registry_cache[*].registry)
    mirrors  = merge({}, module.registry_cache[*].mirrors...)
    uncached = flatten(module.registry_cache[*].uncached)
  }
}

output "cluster_endpoint" {
  value = module.cluster.cluster_endpoint
}

output "cluster_created_at" {
  description = "When EKS created the control plane. `dfe-ops` dates an ephemeral deployment from this, because no file in the tree does: a local state file's mtime dates the last apply, and an S3 backend leaves none here at all."
  value       = module.cluster.cluster_created_at
}

output "kubeconfig_command" {
  description = "What to run before anything else."
  value       = "aws eks update-kubeconfig --name ${module.cluster.cluster_name} --region ${var.provision.region}"
}

output "public_zone_name_servers" {
  description = "The NS set the parent zone must delegate to before any public name resolves. Empty when there is no public zone, and empty when the edge module is off -- nothing then creates one."
  value       = flatten(module.edge[*].public_zone_name_servers)
}

output "public_zone_id" {
  description = "Route 53 zone the public names resolve in. Empty when there is no public zone or the edge module is off."
  value       = join("", module.edge[*].public_zone_id)
}

output "kms_key_arn" {
  description = "The deployment's customer-managed key -- cluster secrets, the secret store, and Kafka and block storage when they land."
  value       = module.cluster.kms_key_arn
}

output "pushed_secrets_prefix" {
  description = "On an ephemeral deployment, <path>/pki, where external-secrets pushed the internal CA root. dfe-ops teardown force-deletes every secret under it once tofu destroy succeeds, because nothing in tofu state holds them. Empty on a persistent deployment, whose root outlives the destroy so a rebuild keeps its trust."
  value       = local.ephemeral ? module.secrets.pushed_name_prefix : ""
}

output "retained_on_destroy" {
  description = "What tofu destroy forgets on a persistent deployment, as JSON: each resource address lifecycle.destroy keeps (the deployment key and the ClickHouse, CloudTrail and session-log buckets, each with its configuration) mapped to its ARN. Empty on an ephemeral deployment. dfe-ops teardown reads it to pass -suppress-forget-errors and report what stayed."
  value = local.ephemeral ? "" : jsonencode(merge(
    { for address, arn in module.cluster.retained_on_destroy : "module.cluster.${address}" => arn },
    { for bucket in module.cloudtrail_bucket : "module.cloudtrail_bucket[0].${bucket.forgotten_address}" => bucket.arn },
    { "module.toolbox_session_logs.${module.toolbox_session_logs.forgotten_address}" = module.toolbox_session_logs.arn },
  ))
}

output "network" {
  description = "VPC, CIDR, zones and subnets, for whatever attaches to them next."
  value       = module.cluster.network
}

// Toolbox, read by `dfe-ops bastion {up,shell,forward,down,status}`.

output "toolbox_instance_id" {
  description = "Empty when the toolbox is not enabled -- dfe-ops bastion status/down reads this to tell 'never brought up' from 'torn down'."
  value       = module.toolbox.instance_id
}

output "toolbox_ssm_session_document" {
  description = "The SHELL Session document dfe-ops bastion shell invokes. Empty when not enabled."
  value       = module.toolbox.ssm_session_document
}

output "toolbox_targets" {
  description = "Named forward targets plus each one's Session document -- dfe-ops bastion forward <name> reads this rather than knowing any host or port itself."
  value       = module.toolbox.targets
}

output "toolbox_session_log_bucket" {
  description = "Where every shell session's transcript lands. Persists across up/down cycles."
  value       = module.toolbox_session_logs.bucket
}
