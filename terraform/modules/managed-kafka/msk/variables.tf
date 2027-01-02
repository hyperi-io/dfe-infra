// Inputs are described in CONTRACT.md. The validation blocks hold what the types cannot.

variable "implementation" {
  description = "Which body of the managed-kafka contract the caller asked for. This one answers to msk and refuses anything else, so a mis-wired root fails at plan rather than building the wrong Kafka."
  type        = string
  default     = "msk"

  validation {
    condition     = var.implementation == "msk"
    error_message = "This body implements msk. A redpanda-cloud, confluent-cloud or strimzi deployment calls a different one."
  }
}

variable "connectivity" {
  description = "private puts the brokers on the cluster's private subnets and nowhere else. MSK can be made publicly reachable only by a later update, never at create, so public is not a shape this body offers."
  type        = string
  default     = "private"

  validation {
    condition     = var.connectivity == "private"
    error_message = "connectivity must be private -- MSK refuses public access at cluster creation, so a public broker is a deliberate post-create change and not something this module builds."
  }
}

variable "name" {
  description = "Name prefix for every resource this module creates, and the MSK cluster's own name."
  type        = string

  validation {
    condition     = can(regex("^[a-zA-Z0-9-]{1,58}$", var.name))
    error_message = "name must be letters, digits and hyphens only, and short enough to leave room for the per-resource suffixes MSK appends."
  }
}

variable "env" {
  description = "Deployment environment, for the names and descriptions that have to distinguish two deployments in one account."
  type        = string

  // It goes into a security group description, which takes 255 characters and few symbols.
  validation {
    condition     = can(regex("^[a-zA-Z0-9_-]{1,64}$", var.env))
    error_message = "env must be 1 to 64 letters, digits, hyphens and underscores."
  }
}

variable "network" {
  description = "The cluster module's network output. Brokers take the PRIVATE subnets, one per availability zone, and the security group below is created in the same VPC."
  type = object({
    vpc_id             = string
    cidr               = string
    azs                = list(string)
    private_subnet_ids = list(string)
    public_subnet_ids  = list(string)
  })

  validation {
    condition     = contains(var.broker_type == "express" ? [3] : [2, 3], length(var.network.private_subnet_ids))
    error_message = var.broker_type == "express" ? "MSK Express needs a client subnet in each of 3 availability zones. Set network.az_count to 3." : "MSK takes a client subnet in 2 or 3 availability zones. Set network.az_count to 2 or 3."
  }
}

variable "broker_type" {
  description = "standard or express, from the dial's kafka.msk.broker_type. No default here: dfe-ops init and deployment.example.yaml write standard, because only a Standard broker takes tls.security.policy and so reaches TLS 1.3. express is the opt-in, on TLS 1.2."
  type        = string

  validation {
    condition     = contains(["standard", "express"], var.broker_type)
    error_message = "broker_type must be standard or express."
  }
}

variable "broker_shape_ref" {
  description = "Indexes resolved_shapes, exactly as a node pool does. MSK's broker namespace is its own and runs generations behind EC2, so the resolver answers it from MSK's compute-family names, under the generation policy shapes/compute-shapes.yaml's msk-broker entry sets."
  type        = string
}

variable "resolved_shapes" {
  description = "Auto-selected by the shape resolver (scripts/resolve_sizing.py), keyed by shape_ref. instance_types is ordered best-first; MSK takes ONE type for the whole cluster, so this body uses the first and the rest are the resolver's fallbacks."
  type = map(object({
    instance_types      = list(string)
    arch                = string
    broker_ingress_mb_s = optional(number)
    replica_fetchers    = optional(number)
  }))

  validation {
    condition     = contains(keys(var.resolved_shapes), var.broker_shape_ref)
    error_message = "broker_shape_ref must have an entry in resolved_shapes."
  }

  validation {
    condition     = length(try(var.resolved_shapes[var.broker_shape_ref].instance_types, [])) > 0
    error_message = "The broker shape needs at least one instance type."
  }

  validation {
    condition     = startswith(try(var.resolved_shapes[var.broker_shape_ref].instance_types[0], ""), var.broker_type == "express" ? "express." : "kafka.")
    error_message = "The broker shape must resolve to the broker_type's own namespace: kafka.* for standard, express.* for express. Re-run scripts/resolve_sizing.py after changing kafka.msk.broker_type."
  }

  validation {
    condition     = try(var.resolved_shapes[var.broker_shape_ref].arch, "") == "arm64"
    error_message = "DFE runs MSK brokers on Graviton (arm64). An x86 shape here means the resolver was asked for the wrong thing."
  }
}

variable "broker_count" {
  description = "Total brokers in the cluster. Auto-sized by scripts/resolve_sizing.py (resolved_shapes[shape_ref].count), else the dial's kafka.msk.broker_count. Three is the floor -- one per availability zone -- and MSK requires a multiple of the client subnet count so the zones stay evenly loaded."
  type        = number

  validation {
    condition     = try(var.broker_count >= 3, false)
    error_message = "broker_count must be at least 3, from the broker shape's count or the dial's kafka.msk.broker_count -- replication factor 3 and minimum in-sync replicas 2 need three brokers to survive losing one."
  }

  validation {
    condition     = try(var.broker_count % length(var.network.private_subnet_ids) == 0, true)
    error_message = "broker_count must be a multiple of the number of client subnets, which is the number of availability zones the cluster module built."
  }
}

variable "broker_storage_gib" {
  description = "EBS storage per Standard broker, in GiB. Auto-sized by scripts/resolve_sizing.py from retention and ingest (resolved_shapes[shape_ref].data_volume), else the dial's kafka.msk.broker_storage_gib. Null on express, which manages its own storage. MSK grows a volume but never shrinks one."
  type        = number
  default     = null

  validation {
    condition     = var.broker_type == "express" ? var.broker_storage_gib == null : try(var.broker_storage_gib >= 1 && var.broker_storage_gib <= 16384, false)
    error_message = "A standard broker needs broker_storage_gib between 1 and 16384, MSK's per-broker range. An express broker takes none."
  }
}

variable "broker_storage_throughput_mib_s" {
  description = "Provisioned EBS throughput per Standard broker, in MiB/s. Auto-sized by scripts/resolve_sizing.py (resolved_shapes[shape_ref].data_volume.throughput_mib_s), else the dial's kafka.msk.broker_storage_throughput_mib_s, or null for the volume's baseline."
  type        = number
  default     = null

  validation {
    condition     = var.broker_storage_throughput_mib_s == null || (var.broker_type == "standard" && try(var.broker_storage_throughput_mib_s >= 250 && var.broker_storage_throughput_mib_s <= 1000, false))
    error_message = "broker_storage_throughput_mib_s is a standard broker setting, between 250 and 1000 MiB/s, or null."
  }

  validation {
    condition     = var.broker_type == "express" || var.broker_storage_throughput_mib_s == null || try(var.broker_storage_throughput_mib_s <= var.broker_storage_throughput_max_mib_s, false)
    error_message = "broker_storage_throughput_mib_s is ${coalesce(var.broker_storage_throughput_mib_s, 0)} MiB/s and MSK provisions ${var.broker_storage_throughput_max_mib_s == null ? "none" : "up to ${var.broker_storage_throughput_max_mib_s}"} on ${try(var.resolved_shapes[var.broker_shape_ref].instance_types[0], "this broker size")}. Lower kafka.msk.broker_storage_throughput_mib_s or take a larger broker."
  }
}

variable "broker_storage_throughput_max_mib_s" {
  description = "The most MSK provisions on a broker of the resolved type, in MiB/s. The aws root reads it from sizing/sizing.yaml (kafka.msk-standard.provisioned_throughput_max_mib_s). Null where MSK provisions none on that size."
  type        = number
  default     = null
}

variable "kafka_version" {
  description = "MSK's own spelling of the broker version, e.g. 4.2.x.kraft, pinned in tfvars (the dial's kafka.msk.broker_version) because nothing resolves it: `aws kafka list-kafka-versions` prints the ACTIVE ones and the newest is the one to take. No default, because a default here would rot silently into a deprecated line."
  type        = string

  validation {
    condition     = can(regex("^[0-9]+\\.[0-9]+\\.x\\.kraft$", var.kafka_version))
    error_message = "kafka_version must be an MSK KRaft version string like 4.2.x.kraft. A version without the .kraft suffix is a ZooKeeper cluster."
  }
}

variable "tls_security_policy" {
  description = "MSK's TLS security policy, from the dial's kafka.msk.tls_security_policy, or null to render none and keep MSK's TLS 1.2 default. dfe-ops init and deployment.example.yaml write MSK-TLSv1.3-Only-2026 on a standard broker, the newest policy that offers TLS 1.3, which cnsa2 needs. An express broker takes none: AWS lists no tls.security.policy among its settings. A new cluster takes a policy directly. An existing one moves a policy at a time through MSK-TLSv1.3-2026, by hand, since configuration_info is ignored after create. Every policy needs Kafka 3.6 or later."
  type        = string
  default     = null

  validation {
    condition     = var.tls_security_policy == null || contains(["MSK-TLS1.2-Default-2026", "MSK-TLSv1.3-2026", "MSK-TLSv1.3-Only-2026"], coalesce(var.tls_security_policy, "-"))
    error_message = "tls_security_policy must be MSK-TLS1.2-Default-2026, MSK-TLSv1.3-2026 or MSK-TLSv1.3-Only-2026, spelled as MSK spells them, or null."
  }

  validation {
    condition     = var.tls_security_policy == null || try(tonumber(split(".", var.kafka_version)[0]) * 1000 + tonumber(split(".", var.kafka_version)[1]) >= 3006, false)
    error_message = "MSK refuses tls.security.policy below Kafka 3.6, so a set tls_security_policy needs kafka_version 3.6 or later."
  }

  validation {
    condition     = var.tls_security_policy == null || var.broker_type == "standard"
    error_message = "An express broker takes no tls_security_policy: AWS lists no tls.security.policy among its settings. Use broker_type standard for TLS 1.3."
  }
}

variable "client_cidrs" {
  description = "Address ranges allowed to reach the brokers. Empty means the whole VPC the cluster module built, which is the private network the DFE pods and the bootstrap Job already sit on."
  type        = list(string)
  default     = []

  validation {
    condition     = !contains(var.client_cidrs, "0.0.0.0/0")
    error_message = "0.0.0.0/0 is not an allowlist. Name the ranges that may reach the brokers, or leave this empty for the VPC."
  }
}

variable "kms_key_arn" {
  description = "The deployment's customer-managed key, from the cluster module. Encrypts the broker data at rest and the SCRAM secret -- MSK refuses a SCRAM secret on the default aws/secretsmanager key."
  type        = string
}

variable "num_partitions" {
  description = "Default partitions for a topic the brokers create. Auto-sized by scripts/resolve_sizing.py (resolved_shapes[shape_ref].num_partitions), else the dial's kafka.msk.num_partitions. No default."
  type        = number

  validation {
    condition     = try(var.num_partitions > 0, false)
    error_message = "num_partitions must be positive, from the broker shape's num_partitions or the dial's kafka.msk.num_partitions. Re-run scripts/resolve_sizing.py."
  }
}

variable "log_retention_ms" {
  description = "How long a topic keeps data by default, in milliseconds. The buffer has to survive the longest consumer outage plus the archiver's lag; 259200000 is three days. No default: the caller's dial states it, so a value cannot drift from confluent-cloud's and redpanda-cloud's copies of the same setting silently."
  type        = number

  validation {
    condition     = var.log_retention_ms > 0
    error_message = "log_retention_ms must be positive -- no size-based retention is set to fall back on."
  }
}

variable "message_max_bytes" {
  description = "The largest record the brokers accept, and the same number the replica fetcher, the topic and the scalo producer and consumer carry. 16 MiB covers filebeat's own 10 MiB truncation ceiling plus the ~1.48x enrichment growth measured on the fixtures. No default: the caller's dial states it, so a value cannot drift from confluent-cloud's and redpanda-cloud's copies of the same setting silently."
  type        = number

  validation {
    condition     = var.message_max_bytes > 0
    error_message = "message_max_bytes must be positive."
  }
}

variable "telemetry" {
  description = <<-DESCRIPTION
    Where the broker logs land, from tfvars (the dial's telemetry block). DFE's
    monitoring goes to its own OTel feed and HyperDX, never CloudWatch, so sink
    = otel delivers broker logs to an S3 bucket this module creates -- the
    fetcher's object-store source reads it into the same feed everything else
    lands in, and the bucket's own lifecycle bounds what it costs. sink =
    cloudwatch is the opt-in AWS-native path for a compliance need CloudWatch
    itself satisfies. open_monitoring (Prometheus JMX + node exporter) stays on
    under both -- it is scraped in-cluster, not delivered through either sink.
    forced_retention_days is the broker scaler's Lambda log group, which
    CloudWatch holds whatever the sink.
  DESCRIPTION

  type = object({
    sink                  = string
    retention_days        = number
    forced_retention_days = number
  })

  validation {
    condition     = contains(["otel", "cloudwatch"], var.telemetry.sink)
    error_message = "telemetry.sink must be otel or cloudwatch."
  }

  validation {
    condition     = var.telemetry.retention_days > 0
    error_message = "telemetry.retention_days must be positive."
  }

  validation {
    // CloudWatch Logs rejects any other retention period. S3 lifecycle takes any positive count.
    condition = var.telemetry.sink != "cloudwatch" || contains(
      [1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653],
      var.telemetry.retention_days
    )
    error_message = "telemetry.retention_days must be one of the retention periods CloudWatch Logs accepts when sink is cloudwatch."
  }

  validation {
    condition = contains(
      [1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653],
      var.telemetry.forced_retention_days
    )
    error_message = "telemetry.forced_retention_days must be one of the retention periods CloudWatch Logs accepts."
  }
}

variable "rebalancing_status" {
  description = "MSK's intelligent rebalancing, which spreads partitions onto brokers added later. Express only, so a standard cluster sends none. ACTIVE by default on a new Express cluster, and asserted here so the state is declared rather than inherited; enabling it forecloses Cruise Control on the same cluster."
  type        = string
  default     = "ACTIVE"

  validation {
    condition     = contains(["ACTIVE", "PAUSED"], var.rebalancing_status)
    error_message = "rebalancing_status must be ACTIVE or PAUSED -- the only two values the MSK API takes."
  }
}

variable "scram_username" {
  description = "The one SCRAM principal the DFE fleet authenticates as, matching the single dfe-kafka-user the Strimzi and Redpanda paths already grant."
  type        = string
  default     = "dfe-kafka-user"
}

variable "scram_password" {
  description = "The SCRAM password, from the secrets module's kafka seed. Sensitive, and it reaches Kafka only through the AmazonMSK_ secret this module writes."
  type        = string
  sensitive   = true

  validation {
    condition     = length(var.scram_password) >= 8
    error_message = "MSK rejects a SCRAM password shorter than 8 characters."
  }
}

variable "secret_recovery_window_days" {
  description = "Secrets Manager's deletion delay, set by the caller from tags.lifecycle: the vendor's own window for a persistent deployment, and 0 for an ephemeral one torn down and rebuilt under the same name, where a window would make the second create fail on a name that still exists."
  type        = number
}

variable "eks_cluster_name" {
  description = "The EKS cluster whose bootstrap-Job service account gets the IAM identity, from the cluster module."
  type        = string
}

variable "pod_identity" {
  description = "Namespace and service account of the in-cluster bootstrap Job. The Job itself, which writes the ACLs, is chart work. This module mints the identity it authenticates with."
  type = object({
    namespace       = string
    service_account = string
  })

  validation {
    condition     = length(var.pod_identity.namespace) > 0 && length(var.pod_identity.service_account) > 0
    error_message = "pod_identity needs both a namespace and a service account -- a Pod Identity association to a name nothing renders grants nothing, silently."
  }
}

variable "pod_identity_trust_policy_json" {
  description = "From the cluster module, so this module mints a role without restating how EKS expresses cluster trust."
  type        = string
}

variable "autoscaling" {
  description = <<-DESCRIPTION
    Broker-count scaling for the Express cluster. max_brokers and
    per_broker_capacity_mb_s are auto-sized by scripts/resolve_sizing.py, and a
    figure in the dial's kafka.msk.autoscaling wins over either. The rest is
    the dial's. AWS gives MSK Express no native equivalent --
    UpdateBrokerCount is a manual API with no scaling policy -- so this is a
    Lambda EventBridge runs every period_seconds, reading the current brokers'
    BytesInPerSec and calling it. enabled defaults true on express and false
    on standard, and true on standard is refused: a broker added to a Standard
    cluster takes no partition, because intelligent rebalancing is Express
    only. No sizing field here has a default:
      - max_brokers: the ceiling. Must be >= broker_count and a multiple of
        the client subnet count, exactly like broker_count itself.
      - step: brokers added per scale-out. Defaults to the client subnet
        count when unset, which is what keeps every step a multiple of the
        zone count the way MSK requires.
      - per_broker_capacity_mb_s: what one broker of the resolved type takes
        in, sustained, in MB/s (resolved_shapes[shape_ref].broker_ingress_mb_s).
      - headroom: the fraction of per_broker_capacity_mb_s the scaler adds
        brokers above, below 1 so a step starts before a broker is full.
      - period_seconds and evaluation_periods: how often the scaler runs, and
        how many consecutive periods every broker's mean has to be over the
        threshold before it adds a step.
  DESCRIPTION

  type = object({
    enabled                  = optional(bool)
    max_brokers              = optional(number)
    step                     = optional(number)
    per_broker_capacity_mb_s = optional(number)
    headroom                 = number
    period_seconds           = number
    evaluation_periods       = number
  })

  validation {
    condition     = var.broker_type == "express" || var.autoscaling.enabled != true
    error_message = "autoscaling.enabled is express only: a broker added to a standard cluster takes no partition, because MSK's intelligent rebalancing is Express only. Leave it unset or false."
  }

  validation {
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || var.autoscaling.max_brokers != null
    error_message = "autoscaling.max_brokers has no source: the broker shape carries no max_brokers and the dial's kafka.msk.autoscaling.max_brokers is empty. Re-run scripts/resolve_sizing.py."
  }

  validation {
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || var.autoscaling.per_broker_capacity_mb_s != null
    error_message = "autoscaling.per_broker_capacity_mb_s has no source: the broker shape carries no broker_ingress_mb_s and the dial's kafka.msk.autoscaling.per_broker_capacity_mb_s is empty. Re-run scripts/resolve_sizing.py."
  }

  validation {
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || try(var.autoscaling.max_brokers >= var.broker_count, true)
    error_message = "autoscaling.max_brokers must be at least broker_count -- a ceiling below the starting count forecloses scaling before it starts."
  }

  validation {
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || try(var.autoscaling.max_brokers % length(var.network.private_subnet_ids) == 0, true)
    error_message = "autoscaling.max_brokers must be a multiple of the client subnet count, exactly like broker_count -- MSK requires an even spread across zones at every step."
  }

  validation {
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || try(var.autoscaling.per_broker_capacity_mb_s > 0, true)
    error_message = "autoscaling.per_broker_capacity_mb_s must be positive -- the per-broker threshold is built from it."
  }

  validation {
    // AWS publishes whole MB/s for the larger sizes, and the shape's figure is a rounded rate per vCPU.
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || try(var.autoscaling.per_broker_capacity_mb_s <= ceil(var.resolved_shapes[var.broker_shape_ref].broker_ingress_mb_s), true)
    error_message = "autoscaling.per_broker_capacity_mb_s is ${coalesce(var.autoscaling.per_broker_capacity_mb_s, 0)} MB/s, above the ${coalesce(try(var.resolved_shapes[var.broker_shape_ref].broker_ingress_mb_s, null), 0)} MB/s one broker of the resolved type takes in (resolved_shapes broker_ingress_mb_s). Lower it, or leave kafka.msk.autoscaling.per_broker_capacity_mb_s empty."
  }

  validation {
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || var.autoscaling.step == null || try(var.autoscaling.step > 0 && var.autoscaling.step % length(var.network.private_subnet_ids) == 0, false)
    error_message = "autoscaling.step must be a positive whole multiple of the client subnet count, one subnet a zone, or unset for one broker a zone."
  }

  validation {
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || (var.autoscaling.headroom > 0 && var.autoscaling.headroom < 1)
    error_message = "autoscaling.headroom must be above 0 and below 1 -- it is the fraction of per_broker_capacity_mb_s the scaler adds brokers above."
  }

  validation {
    // CloudWatch takes 10, 30 or a multiple of 60, and only the multiples of 60 hold a sample of a once-a-minute metric.
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || (var.autoscaling.period_seconds >= 60 && var.autoscaling.period_seconds % 60 == 0)
    error_message = "autoscaling.period_seconds must be a whole number of minutes, 60 or more -- MSK publishes BytesInPerSec once a minute."
  }

  validation {
    condition     = !coalesce(var.autoscaling.enabled, var.broker_type == "express") || (var.autoscaling.evaluation_periods >= 1 && floor(var.autoscaling.evaluation_periods) == var.autoscaling.evaluation_periods)
    error_message = "autoscaling.evaluation_periods must be a whole number, 1 or more."
  }
}

variable "broker_scaler_runtime" {
  description = "The Lambda runtime the broker scaler's inline handler runs on, whose bundled boto3 it imports. From tfvars: render_dial.py renders versions.yaml's lambda-runtimes, so the root passes lambda_runtimes[\"msk-broker-scaler\"]. Checked at plan whether or not autoscaling.enabled, so a dial without the pin fails before the scaler is ever turned on."
  type        = string

  validation {
    condition     = can(regex("^python3\\.[0-9]+$", var.broker_scaler_runtime))
    error_message = "broker_scaler_runtime must be a Python Lambda runtime such as python3.14. It comes from the msk-broker-scaler entry of versions.yaml's lambda-runtimes, which render_dial.py writes into the root's lambda_runtimes."
  }
}

variable "permissions_boundary" {
  description = "IAM policy ARN set as the permissions boundary on every role this module creates, or null for none."
  type        = string
  default     = null
}

variable "iam_path" {
  description = "IAM path for every role this module creates, or null for the default \"/\"."
  type        = string
  default     = null
}

variable "account" {
  description = "The AWS account id, which ends the broker-log bucket's name because S3 names are global."
  type        = string
}

variable "s3_bucket_prefix" {
  description = "Prepended to the name of every bucket this module creates. Empty by default; an account that scopes S3 writes to a name prefix sets it."
  type        = string
  default     = ""
}
