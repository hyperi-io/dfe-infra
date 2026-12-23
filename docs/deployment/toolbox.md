# Troubleshooting toolbox

You need a shell inside the cluster's network to curl a Service by its internal DNS name, query ClickHouse without a port-forward, or test DNS from where a DFE pod sits. Two surfaces share one image for this: an opt-in in-cluster pod, and an on-demand EC2 bastion on AWS. Both are off by default.

## The image

`docker/dfe-toolbox/` builds four images (`linux/amd64` and `linux/arm64`), pushed by `.github/workflows/toolbox-build.yml` to `ghcr.io/hyperi-io/dfe-toolbox-{base,aws,gcp,azure}`. All four are Debian `trixie-slim` (pinned by digest, `toolbox.debian`) and run as uid/gid 1000. `-aws`, `-gcp` and `-azure` each build `FROM` the base and add one cloud's CLI, because gcloud and az add close to 1 GB each.

Base: kubectl, helm, argocd (from `toolbox.argocd-cli-image`, the image bootstrap runs the Argo CD server on), tofu, clickhouse-client (pinned to `services.clickhouse-version`, never a separate pin), psql, kcat (it covers Kafka and Redpanda without a full Kafka install or a JVM), and jq/yq/openssl/curl/dig/nc. There's no `tcpdump`, because the unprivileged pod has no `CAP_NET_RAW` or `CAP_NET_ADMIN`.

Per cloud: `-aws` adds the AWS CLI v2 and the Session Manager plugin, both at the pinned version. `-gcp` adds gcloud. `-azure` adds az from Microsoft's apt repo pinned to `bookworm`, because `packages.microsoft.com` has no `trixie` suite and the build is a self-contained venv that runs on trixie regardless.

Every version is a build ARG defaulting to a `versions.yaml` `toolbox.*` pin, which `scripts/check_versions_drift.py` enforces. A published family tag (`toolbox.dfe-toolbox`) never moves, under the rules in the docstring of `scripts/toolbox_inputs.py`. A stack block with no `toolbox.*` pins skips the build with a notice instead of failing. Every download is verified before it installs, from a signed apt repo, a digest-pinned official image or a signature key pinned by fingerprint, and a failed check fails the build.

The tools write under `$HOME` (`/home/toolbox`) and `/tmp`: the kubeconfig cache, helm's cache, `~/.aws`, `~/.config/gcloud` and `~/.azure` all land under `$HOME`. The root filesystem is read-only wherever this image runs, so those paths need a writable mount. The in-cluster pod, below, leaves `$HOME` read-only.

## Bastion on AWS

Use the AWS bastion when the in-cluster pod (below) can't help: the fault IS the Kubernetes API, or the API and brokers are reachable from inside the VPC alone. It's an EC2 instance that exists only while someone uses it, reached over Systems Manager Session Manager, never SSH. The module is `terraform/modules/toolbox/aws` (detail in its `CONTRACT.md`) and the operator surface is `dfe-ops bastion`.

The instance is the resolver's `toolbox` entry in `shapes/compute-shapes.yaml` (the newest Graviton generation in the region), AL2023, in a private subnet, with no public IP and no inbound security-group rule at all. A different type goes in `sizing.overrides.toolbox.instance_type`, never in the dial. User-data installs the image's tool list at the same pins. `bastion up` creates the instance and `bastion down` TERMINATES it (never stops it). A systemd timer on the instance counts active SSM sessions and self-terminates after `toolbox.ttl_minutes` (15-480, default 60) with none.

```yaml
toolbox:
  enabled: "false"          # dfe-ops bastion up/down flips this
  aws:
    shape_ref: toolbox      # a resolved shape, never an instance type
    operator_role_arn: ""   # required once enabled -- read-only EKS access
  ttl_minutes: 60
```

```bash
dfe-ops bastion up [--ttl MIN]      # read the newest AL2023 AMI, apply, wait for Online
dfe-ops bastion join [--ttl MIN]    # not available in this release
dfe-ops bastion peers               # the hub's clients, when each was last seen and its pod
dfe-ops bastion hub <peer>          # reach one appliance through the tunnel
dfe-ops bastion shell               # a logged interactive shell
dfe-ops bastion forward <t> <port>  # a tunnel to a named target
dfe-ops bastion down                # revoke anything joined, then terminate
dfe-ops bastion status              # the toolbox's current state
```

The tunnel verbs exist where a deployment runs the edge-fleet VPN, and nowhere else. `hub` is the way to reach an appliance, and it routes the client range at the culvert pod rather than dialling in. `join` is not available in this release, because culvert drops an admin peer before any rule naming it is reached (https://github.com/hyperi-io/culvert/issues/40), so `down` has nothing to revoke. The mechanism, and what the appliance has to accept, are in [edge.md](edge.md#the-tunnels-inbound-and-reaching-one-appliance). What bounds the route is in [edge-vpn.md](edge-vpn.md#reaching-an-appliance-from-the-bastion).

## Forward targets

`forward` reaches a named target `bastion status` lists: the EKS API, on a managed Kafka provider, one `kafka` target reaching a single bootstrap broker, `kafka-iam` on MSK's SASL/IAM listener, and ClickHouse when the dial names a host OUTSIDE the cluster. A Kubernetes Service name is never a target, because it resolves through CoreDNS and the instance sits outside the cluster, so reach an in-cluster ClickHouse with `kubectl port-forward` from `bastion shell`, over the EKS API grant below.

A target the deployment didn't create inside the VPC (a ClickHouse Cloud host, a Confluent Cloud or Redpanda Cloud bootstrap) is opened to `0.0.0.0/0` on its port rather than to the VPC CIDR, because a rule aimed inside the VPC leaves the forward hanging with nothing to report it. Each target's key and port are known at plan time, so you can enable the toolbox in the dial before the first apply.

A client that must follow metadata to the other brokers (most Kafka clients do) runs on the instance via `bastion shell`, because the advertised hostnames resolve inside the VPC alone. AL2023 publishes no `kcat` package, so the instance has the Apache Kafka project's console scripts instead (`kafka-console-producer.sh`, `kafka-console-consumer.sh`, `kafka-topics.sh`, `kafka-consumer-groups.sh`, `kafka-broker-api-versions.sh`), pinned to `services.kafka-version`, the in-cluster broker's version (on MSK, `kafka.msk.broker_version` may differ), plus the Java runtime they need (`terraform/modules/toolbox/aws/CONTRACT.md`, "Kafka CLI on the EC2 instance").

Each target has a Session document of its OWN with the host and port fixed in the body, so `--parameters host=...` fails and a forward can't reach the instance's metadata service or an arbitrary external host. Forwarding to the EKS API also writes a scratch kubeconfig (`.tmp/toolbox-eks-api.kubeconfig`, mode `0600`, deleted on `down`, never merged into `~/.kube/config`).

## Access and cost

The instance itself gets NO EKS access entry. A forward's kubectl identity is the operator's role, authenticated at the laptop end of the tunnel, and `toolbox.aws.operator_role_arn` gets a read-only (`AmazonEKSViewPolicy`) access entry, never cluster-admin. The IAM to start a session is yours to provide, and `CONTRACT.md` gives the exact policy JSON.

Cost is XS on the scale in [aws.md](aws.md#how-costs-are-described): one small Graviton instance billed hourly plus its root volume, on the cluster VPC's existing NAT for its 443 egress. It is zero while `toolbox.enabled` is false, apart from the session-log bucket, which persists across an up/down cycle by design.

## In-cluster pod

`helm/charts/dfe-toolbox` deploys a single-container Deployment that runs `sleep infinity` and nothing else, on every cluster, cloud or on-prem. What decides whether it does anything is `toolbox.pod.enabled`, off everywhere by default:

```yaml
toolbox:
  pod:
    enabled: false        # replicas: 0 -> 1
    kubeApiAccess: false  # a read-only Kubernetes credential, see below
    idleSeconds: ""       # scale to zero after this many seconds without activity
    idleWarnSeconds: 300  # notice into every open terminal this long before
    idleDryRun: false     # log what the idle check would do, and do neither
    ttlSeconds: ""        # hard ceiling from the pod's start, whatever the activity
```

The dial (`deployment.yaml`'s `toolbox.pod.*`) turns it on. It reaches the chart through `argocd/appsets/layer2-platform.yaml` and wins over `argocd/values/common.yaml`'s fleet-wide default. With `enabled: true` the Deployment runs one replica, and you reach it with `kubectl exec -it -n default deploy/dfe-toolbox -- /bin/sh`. `/work` is an `emptyDir` and the one path an operator can write by default. `/tmp` is mounted only when `idleSeconds` or `ttlSeconds` is set.

`kubeApiAccess: true` (rejected unless `enabled` is true as well) adds a dedicated ServiceAccount and ClusterRole, bound into the DFE app namespace, the data namespaces (`cnpg`, `strimzi`, `clickhouse`) and `otel`. It is never cluster-wide and never grants `pods/exec`, because exec is how an operator gets INTO a pod, on the operator's identity and never the toolbox pod's.

The chart's `NetworkPolicy` limits egress to cluster DNS and those same namespaces, but it is a request to the CNI and doesn't enforce itself. On EKS, the `vpc-cni` add-on sets `enableNetworkPolicy` so it is enforced. On-prem it depends on the CNI supporting `NetworkPolicy` at all. Confirm which applies before relying on the fence, especially with `kubeApiAccess: true`.

## Idle scale-down

With `idleSeconds` or `ttlSeconds` set, the `dfe-toolbox-ttl` CronJob checks the pod every minute and scales the Deployment to zero. With both empty the pod runs until an operator disables it.

- `idleSeconds`: no activity for that long. A command at a prompt and any command still running (a long query, a log tail) count, whether a shell or `kubectl exec -- <cmd>` started it, with or without a terminal. A shell sitting at a prompt does not. An untouched pod counts from its start.
- `ttlSeconds`: a hard ceiling from the pod's start, so a busy pod is still scaled at the limit.
- `idleWarnSeconds`: one notice into every open terminal this long before either scale-down. `0` skips it.
- `idleDryRun`: the check logs `would scale ... to zero` or `would warn ...` and does neither, repeating `would warn` on every check in the window. Read the log with `kubectl logs -n default -l app.kubernetes.io/name=dfe-toolbox-ttl`.

The image is unchanged. A ConfigMap mounts five scripts at `/opt/dfe-idle`, and the pod's `ENV` and `PROMPT_COMMAND` make an interactive `sh` or `bash` write the epoch to `/tmp/.dfe-toolbox-activity` at start and at each prompt. The CronJob reads that file with `kubectl exec` and scans `/proc`: a live process that is not PID 1, a shell (`sh`, `bash`, `dash`) or the probe's own exec chain is a running command, and seeing one refreshes the file. So a command that has just finished leaves the pod a full `idleSeconds`, a shell loop that runs no command looks idle, and a `tmux` or `screen` server counts as a command that holds the pod until `ttlSeconds`.

The CronJob's ServiceAccount holds `pods/exec` on the namespace's pods, since the pod name carries a ReplicaSet hash, and the toolbox pod's own credential never gets exec. A pod that can't be probed counts as busy, so only `ttlSeconds` scales it.

Argo CD's `selfHeal` would put `replicas: 1` straight back, so the scale-down patches the Deployment under the field manager `dfe-toolbox-idle`, and `layer2-platform.yaml` ignores differences on the replicas that manager owns. The `scale` subresource leaves no field-manager entry to ignore, so the CronJob holds `patch` on the Deployment itself, fenced to its name.

To run the toolbox again, patch the Deployment as the default field manager, never `dfe-toolbox-idle`:

```bash
kubectl patch deployment/dfe-toolbox -n default --type=merge -p '{"spec":{"replicas":1}}'
```

That hands the field back to Argo CD, so a later `toolbox.pod.enabled: false` still scales it down. Any other sync, such as a chart upgrade, puts the replicas back to what the dial says.

## What is recorded, and what is not

A bastion shell session (`bastion shell`) is logged to the deployment's session-log prefix, encrypted with the deployment's key, and kept for `toolbox.session_log_retention_days` (90 when the dial is silent). That's independent of the telemetry dial's 2-7 day window, because a session log is evidence of human access to a customer's private data plane, not service telemetry.

AWS Session Manager records no content for a port-forward session, so a bastion `forward` session is NOT recorded. CloudTrail's `StartSession` event, naming the per-target Session document, is the compensating record. Each forward target has its own document, so the document name alone says which target was reached.

The EKS control-plane audit log covers Kubernetes traffic: an EKS-API forward and an in-cluster pod's `kubectl exec` both show up there under the operator's identity, though neither carries a transcript. Kafka and ClickHouse have no equivalent, so a Kafka consume or a `clickhouse-client` query through either surface leaves no record in this deployment.
