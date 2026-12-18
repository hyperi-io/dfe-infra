# Provider logs in dfe-hyperdx

Self-monitoring has two feeds: the stack's OTLP, and the infra provider's logs (the EKS audit log, CloudTrail, a Rancher API server audit log). Both land in dfe-hyperdx.

Receivers in the otel collector read the provider's cloud log service, or the Rancher audit file, and send the rows through the collector gateway to the otel database dfe-hyperdx reads. They bypass DFE ingest: no fetcher source, no customer table.

Every row carries `cloud.provider` and `dfe.provider_log.source`, so dfe-hyperdx can filter on them. The rows are generic OTel logs, not typed columns.

`clusterTelemetry.providerLogs.flavour` defaults to `none`, and the chart then renders no provider-logs workload. The other flavours render a Deployment, except `rancher`, which renders a DaemonSet. The flavours and their receivers:

| Flavour | Source | Receiver |
| --- | --- | --- |
| `aws` | EKS control-plane log group, CloudTrail's CloudWatch group | `aws_cloudwatch` |
| `rancher` | kube-apiserver audit log on the control-plane nodes | `filelog` |
| `azure` | Diagnostic settings through an Event Hub | `azure_event_hub` |
| `gcp` | A log sink through a Pub/Sub subscription | `googlecloudpubsub` |

- `aws`: the cloud root sets the flavour when `telemetry.sink` is `otel` and at least one of the two groups exists.
- `rancher`: the deployer sets the flavour.
- `azure` and `gcp`: the chart renders the receiver, and no Azure or GCP cloud root exists.

The receivers run in a separate workload, `<project>-otel-collector-provider-logs`, with a ServiceAccount of its own. Only that pod holds the role that reads the provider's log groups, and the gateway and node agents hold none.

## AWS

The cloud root outputs the flavour and the two log group names. Bootstrap writes them to the cluster secret, `layer2-data.yaml` passes them to the chart, and the receiver reads the groups through a Pod Identity role scoped to those two.

Under the `otel` sink both groups keep `telemetry.aws.forced_retention_days` in the dial. That defaults to CloudWatch's shortest period and can be set to another it accepts. Under the `cloudwatch` sink the groups keep `retention_days` and nothing here reads them.

`telemetry.aws.eks_log_types` picks the EKS streams. It defaults to `audit`.

The role is created under the account's permissions boundary when the cloud guard configures one, and the boundary has to allow `logs:FilterLogEvents`. Without it the role's grant has no effect, the receiver is denied on every poll, and no row arrives. The cloud guard's preflight rejects a run with a boundary that lacks it.

The receiver keeps its read offsets on a small PersistentVolumeClaim, one replica, replaced with `Recreate`. A replacement pod resumes from the checkpoint. The lookback (`aws.initialLookback`) applies when there is no checkpoint yet, and not otherwise.

Recovery after an outage has three limits:
- The checkpoint. The receiver resumes from its stored offset and doesn't re-read events before it.
- The CloudWatch retention. Events older than it are gone, whatever the checkpoint says.
- The exporter retry ceiling. If the gateway is down for longer than `maxElapsedTime`, the queued batches are dropped.

A missing group or a role without access is logged by the receiver on every poll and nothing more.

## Rancher

The audit log path, the node selector and the tolerations all come from values. The defaults are RKE2's: `/var/lib/rancher/rke2/server/logs/audit.log` and the `node-role.kubernetes.io/control-plane` label. Another distribution sets its path and label.

Turning API server auditing on is the operator's job. RKE2 writes that file once an audit policy is set, and not before. With auditing off the file isn't there, the receiver finds nothing to read, and the collector stays up.

## Why this path

A dfe-fetcher source on the normal data path doesn't fit. dfe-fetcher reads a static AWS key pair and nothing else, so it can't use Pod Identity. It would put self-monitoring on the managed ingest path as well, and self-monitoring has to keep reporting when ingest breaks.

The collector ships a receiver per cloud, and its Go SDK picks up Pod Identity natively.

Under the `otel` sink, CloudWatch is a catch-up window and the otel database holds the history, so retention is pre-trimmed. Hence the shortest period by default.

What it costs. Upstream labels `aws_cloudwatch` alpha, and `azure_event_hub` and `googlecloudpubsub` beta, so we pin the collector version and the cloud cycle tests the feed. DFE's AWS sources and fetchers are stable and unaffected. The rows are generic OTel logs. GuardDuty and Security Hub findings have no receiver, so they stay out.

The integration smoke test needs a fresh EKS audit row from the AWS flavour. CloudTrail is reported and never fails the run, because management events are sparse on a quiet account.
