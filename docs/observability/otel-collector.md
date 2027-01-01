# The otel collector chart

`helm/charts/otel-collector` runs the collector that carries the stack's own telemetry: OTLP from the services, scrapes of the cluster and its dependencies, and each node's container logs. Everything ends in the `otel` tables of ClickHouse, which dfe-hyperdx reads. The provider's own logs run in a third workload, described in [provider logs](provider-logs.md). The scrapers the gateway and node agent run are in [cluster telemetry](cluster-telemetry.md).

## Workloads

- `<project>-otel-collector-gateway` Deployment, `gateway.replicas` pods. It takes OTLP on 4317 (gRPC) and 4318 (HTTP), both over TLS by default, and KEDA's metrics on 4321 over plain HTTP. It runs the cluster, ClickHouse, Kafka and Prometheus scrapes and writes ClickHouse. It serves what it received on a Prometheus endpoint, 8889.
- `<project>-otel-collector-daemonset` DaemonSet, one pod per node. It reads container logs and host metrics, and kubelet stats where enabled, then pushes OTLP to the gateway.
- `<project>-otel-collector-provider-logs`, one pod, or a DaemonSet on Rancher. It runs the provider's log service under its own ServiceAccount, and a failed receiver restarts only this pod.
- `<project>-otel-collector-gnmic` Deployment, one pod, only with `gnmic.enabled`. It subscribes to network devices over gNMI and pushes OTLP to the gateway. See [gNMI telemetry](gnmi.md).

The gateway's `exporters.clickhouse` is the default sink. `exporters.hyperdx` pushes OTLP to a dfe-hyperdx collector instead and stays off, because the dfe-hyperdx image has no OTLP listener. It dials the endpoint over TLS and verifies it against the public roots, unless `exporters.hyperdx.insecure` is true.

The gateway has an init container that waits for dfe-engine's `/readyz`, up to `waitForEngine.timeoutSeconds`. The engine creates the otel tables and the exporter's `create_schema` is off so its only SQL is INSERT. It renders only while the gateway talks to ClickHouse.

With `gateway.replicas` of 2 or more the chart adds a PodDisruptionBudget (`gateway.pdb`, `maxUnavailable` 1). A budget on one replica would block every drain, so nothing renders below 2. The DaemonSet has none.

`gateway.debugExporter` adds the `debug` exporter to the traces and logs pipelines. It prints a line per request so it is off.

## Memory and retry limits

`limits.memory` is the only memory setting a workload takes, in `gateway.resources`, `daemonset.resources` and the provider-logs `resources`. The chart derives the rest from it (`_memory.tpl`):

- `memory_limiter` `limit_mib` is 80% of it, and `spike_limit_mib` is 20%.
- `GOMEMLIMIT` is the same 80%. The Go runtime otherwise sizes its heap against the node, not the container.
- The DaemonSet's and provider-logs' export queue holds 1024 records for each MiB in a quarter of the limit. The gateway's holds twice that, shared between its exporters.

Resizing a container resizes what it may buffer. The chart fails to render if the limit is missing.

The ClickHouse and OTLP exporters batch in their own queues, ClickHouse by record count and OTLP by bytes. An OTLP hop splits a large batch, because a gRPC message is capped at 4 MiB.

A smaller batch goes after a flush timeout. `batching` in the chart's values sets the sizes and the timeout.

Every exporter has a retry ceiling, and data queued past it is dropped. The alternative is a collector that retries behind a full queue until it is OOMKilled. The ceilings:

- Gateway to ClickHouse (and the dfe-hyperdx push): `gateway.export.maxElapsedTime`, 120s.
- DaemonSet to the gateway: `daemonset.export.maxElapsedTime`, 60s.
- Provider-logs to the gateway: `clusterTelemetry.providerLogs.deployment.export.maxElapsedTime`, 60s.

## The node agent

- It runs as root. Pod log files on the node are root-owned, so a non-root `filelog` receiver opens none. The root filesystem stays read-only and all capabilities are dropped.
- It mounts `/var/log/pods` and the node root at `/hostfs`, both read-only, and a checkpoint directory that is writable. The `host_metrics` filesystem and disk scrapers read through `/hostfs`, and without it they report the container's own overlay.
- It tolerates every taint. A node it cannot run on reports no host metrics.
- `filelog` keeps its read offsets in `daemonset.checkpoint.hostPath` on the node, so they outlive the pod. Without a checkpoint, a restart re-ingests every pod log on the node, which fills the export queue and OOMs the collector. `start_at: end` applies to the first run only.
- `daemonset.priorityClass` ranks the pod above pods that name no class, so a full node evicts one of those to fit it. The value stays under the 1,000,000,000 ceiling on a user-defined class, and the API server refuses a change to it, so a new value means a new name. `create: false` uses a class the cluster already has, and with it an empty `name` renders no class.
- The container name is `otel-collector`, and the `filelog` exclude pattern is built from the same helper. Kubelet builds the log path from the container name, and a mismatch makes the collector ship its own logs.
- The `kubeletstats` receiver derives CPU usage from two consecutive `cpu.time` samples, so the first scrape after a start has no CPU usage.

Probes use the `health_check` extension on `healthCheckPort`. Each config enables the extension in `service.extensions`, and a probe against a collector without it dials a closed port and kills the pod.

## Rows and writes

The container runtime's log envelope has no severity, so without `logSeverity.enabled` every row stores an empty `SeverityText` and no severity filter matches. The `filelog` receiver routes each line by format (JSON, logfmt, klog, ClickHouse, bracketed, a bare token). A line matching none keeps an empty severity and is never guessed at. Every parser is `on_error: send`, so a regex miss does not drop the record.

`exporters.clickhouse.connectionParams` merges into the exporter's DSN. `type_json_skip_duplicated_paths: "1"` is set because a log body that repeats a JSON path fails its whole batch with code 117 and a retry never drains it. The skip keeps the first occurrence and the raw `Body` column still holds the original text. `input_format_try_infer_dates` and `input_format_try_infer_datetimes` at 0 keep a date in the body as text in `BodyJson` so a search for it matches, as dfe-loader does for events.

`clickhouse.tls` follows the shared block in `argocd/values/common.yaml`: on when it is enabled and there is a CA to sign with (an `issuerRef`, or the internal CA). An in-cluster server then serves the native protocol on `clickhouse.tls.nativePort`, and the collector verifies it against the CA copy in `ca.secretName`. An external server keeps its own port and trust: set `ca.configMapName` for a corporate bundle. The collector verifies every server.

## The gateway's NetworkPolicy

`templates/gateway-networkpolicy.yaml` lists every port the gateway serves. KEDA's namespace (`kedaNamespace`) alone reaches 4321 and any source reaches the rest. A port the policy doesn't list is closed, so add a new one there too. Egress stays open. The policy only holds where the cluster's CNI enforces NetworkPolicy, and elsewhere every pod in the cluster reaches 4321.

## OTLP ingest from outside the cluster

With `otel.ingress.enabled`, the gateway adds a second OTLP/HTTP receiver on `otel.ingress.port` (4319) that admits only a bearer token, and feeds the same pipelines. 4317 and 4318 stay as they are for in-cluster senders. The token comes from the deployment's secret store (`otel.ingress.auth.remoteKey`, `property`) into a Secret the gateway mounts. Each line's first word is a valid token, so a rotation can hold the old and new at once, and the extension re-reads the file without a restart. The switch is in `argocd/values/common.yaml` or the deploy repo's `infra/common.yaml`. See [shared values](../deployment/values-shared.md#telemetry).
