output "bootstrap" {
  description = "The SASL/SCRAM bootstrap string DFE connects with. MSK already returns bare host:port pairs, comma separated, which is the spelling the contract asks for."
  value       = aws_msk_cluster.this.bootstrap_brokers_sasl_scram
}

output "bootstrap_port" {
  description = "The SASL/SCRAM client port, 9096 -- a literal known at plan time, unlike the bootstrap host, so a caller can key a for_each on the target before the cluster exists."
  value       = 9096
}

output "bootstrap_iam" {
  description = "The SASL/IAM bootstrap string on port 9098. The bootstrap Job uses it; nothing in DFE does."
  value       = aws_msk_cluster.this.bootstrap_brokers_sasl_iam
}

output "auth_type" {
  description = "What the chart's external.auth.type takes unchanged. IAM is enabled on the cluster too, but only the Job speaks it."
  value       = "scram"
}

output "credential_ref" {
  description = "Where the SCRAM credential lives -- a reference, never a value. The secret itself holds the username and password MSK authenticates against."
  value       = aws_secretsmanager_secret.scram.arn
}

output "network_attachment" {
  description = "The cloud side of the connection: the security group the broker interfaces carry, and the subnets they live in. A caller that has to route to the brokers reads this rather than rediscovering the network."
  value = {
    security_group_id = aws_security_group.brokers.id
    subnet_ids        = var.network.private_subnet_ids
  }
}

output "cluster_arn" {
  description = "The MSK cluster ARN, for the IAM policies and the CloudWatch alarms a caller adds outside this module."
  value       = aws_msk_cluster.this.arn
}

output "autoscaler_schedule_arn" {
  description = "The EventBridge rule that runs the broker scaler every autoscaling.period_seconds. Empty when the scaler is off, which it is on standard unless enabled."
  value       = join("", aws_cloudwatch_event_rule.broker_scaler[*].arn)
}

output "autoscaler_function_arn" {
  description = "The Lambda that calls UpdateBrokerCount while the brokers stay over their throughput. Empty when the scaler is off, which it is on standard unless enabled."
  value       = join("", aws_lambda_function.broker_scaler[*].arn)
}

output "broker_log_bucket" {
  description = "The S3 bucket broker logs land in under telemetry.sink = otel, for the fetcher's object-store source to read. Empty under telemetry.sink = cloudwatch, where the logs go to aws_cloudwatch_log_group.brokers instead."
  value       = join("", aws_s3_bucket.broker_logs[*].bucket)
}

output "broker_storage_gib" {
  description = "EBS storage per Standard broker, read back from the cluster resource. Null on express."
  value       = try(aws_msk_cluster.this.broker_node_group_info[0].storage_info[0].ebs_storage_info[0].volume_size, null)
}

output "broker_storage_throughput_mib_s" {
  description = "Provisioned throughput per Standard broker, read back from the cluster resource. Null where the volume keeps its baseline."
  value       = try(aws_msk_cluster.this.broker_node_group_info[0].storage_info[0].ebs_storage_info[0].provisioned_throughput[0].volume_throughput, null)
}

output "num_partitions" {
  description = "Default partitions for a topic the brokers create."
  value       = var.num_partitions
}

output "autoscaler_limits" {
  description = "The broker scaler's ceiling, and its per-broker threshold in bytes a second. Null when the scaler is off."
  value = local.autoscaling_enabled ? {
    max_brokers                        = var.autoscaling.max_brokers
    threshold_bytes_per_sec_per_broker = local.autoscaling_threshold_bytes_per_sec_per_broker
  } : null
}

output "broker_count" {
  description = "How many brokers the cluster is built with, read back from the cluster resource."
  value       = aws_msk_cluster.this.number_of_broker_nodes
}
