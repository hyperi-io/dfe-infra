# The ingest edge

`dfe-receiver` takes traffic from outside the cluster and produces to local Kafka, which never faces the network. The web UIs are a separate door with a separate model, in [edge-auth.md](edge-auth.md). The receiver's door is the ingest exposure group, `exposure.groups.ingest` in `argocd/values/common.yaml`, which a deployment sets in its deploy repo's `infra/common.yaml`. The gateway chart reads the same block, so one value decides both charts.

`door` takes one of three values, or a list of them:

- `loadbalancer` (cloud default).
  - Renders, while `allow` names someone, one LoadBalancer per protocol family carrying every public port of the receiver's contract that its config turns on, plus a NetworkPolicy admitting the same ports. With `allow` empty it renders nothing and the receiver stays on ClusterIP.
  - Client CIDR control is `allow`, as the load balancers' `loadBalancerSourceRanges`.
- `gateway` (on-prem default).
  - The receiver stays on ClusterIP and the door is the gateway route `routes.receiver` on `receiver.{domain}`.
  - Client CIDR control is `allow` and `deny` on the route's SecurityPolicy, and `allow` joins the gateway load balancer's source ranges.
- `tunnel`.
  - The receiver stays on ClusterIP, the door is the edge-fleet tunnel, and the ingest NetworkPolicy admits the tunnel pods, not the world, to the `listeners` marked `exposed`.
  - Client CIDR control is the tunnel's load balancer, plus per-client PKI or OIDC.

`enabled: false` renders no public door on any `door` and takes the gateway's ingest routes (the receiver's and otel's) off as well. [Windows hosts](#windows-hosts) have a load balancer of their own, which it doesn't touch.

## More than one door

A list opens each door it names. `[tunnel, loadbalancer]` takes senders over the VPN and over the internet:

```yaml
exposure:
  groups:
    ingest:
      door: [tunnel, loadbalancer]
      allow: [203.0.113.0/24]
```

An EdgeStream Hub sends to the internet door with its `http` destination. Its `vector` destination needs the tunnel, because the receiver's contract keeps plaintext gRPC on 6000 off every public door. To take it there, set `exposed: true` on the receiver's `pushgrpc` listener and add port 6000 to culvert's `ingest.ports`.

`door: tunnel` on its own refuses every send from the internet: no load balancer renders and the NetworkPolicy admits the tunnel pods alone. `allow` is for the load balancer and the gateway and the tunnel doesn't read it.

## Load balancer settings

`exposure.public` carries the load balancer's settings: `annotations` and `loadBalancerClass` for the load balancer controller, `externalTrafficPolicy`, `serviceType`, and `loadBalancerIP`, which the cluster secret's `dfe.hyperi.io/receiver_address` overrides when set. Each cloud's file under `argocd/values/apps/dfe-receiver/` sets it: AWS Load Balancer Controller annotations (`external`, IP targets, internet-facing, client address preserved, backend security group rules managed) on AWS, and `externalTrafficPolicy: Local` on GCP and Azure, whose load balancers target nodes.

On AWS the TCP load balancer takes the Elastic IPs the cloud root allocates, one per public subnet (`terraform/modules/edge/aws/receiver.tf`, the dial's `edge.aws.receiver_eips`), which reach the chart as `exposure.public.eipAllocations` and `exposure.public.subnets` through the cluster secret. The UDP load balancer, which renders when a UDP listener is on and not otherwise, takes AWS-assigned addresses.

### Windows hosts

dfe-receiver can take Windows Event Forwarding. It is off until dfe-engine holds an ingest credential that signs Windows hosts in, and the engine writes `config.wec` from those credentials.

Hosts reach it through a load balancer of their own, `dfe-receiver-wec`, which passes TLS through. It opens the ports in use alone: 5986 for Kerberos, 5987 for certificates (`wec.ports`). The deploy repo's `infra/common.yaml` sets it:

```yaml
wec:
  tlsSecretName: acme-wec-tls   # kubernetes.io/tls, in the receiver's namespace
  allow: [203.0.113.0/24]       # the hosts' source ranges
```

- An empty `allow`, the default, renders no load balancer. `door` and `exposure.groups.ingest.enabled` don't apply to this one.
- On AWS `dfe-receiver-wec`'s NetworkPolicy admits any source, as `dfe-receiver-ingest`'s does, because the NLB checks its targets' health from its own addresses. The NLB's security group holds `allow` and every host still has to sign in.
- Elsewhere the policy admits `allow` alone, so the receiver has to see the sender's address, which `externalTrafficPolicy: Local` keeps. Behind a load balancer that replaces it the policy drops every host. Set `wec.policyAnySource: true` there and filter the senders on the load balancer.
- It takes none of `exposure.public.annotations`. Its own go in `wec.annotations`, and none may end TLS in front of the receiver, which breaks both sign-ins.
- The receiver mounts the Secret at `/etc/dfe-receiver-wec-tls` and starts without it. Until `tlsSecretName` is set the engine rejects a credential for Windows hosts.
- A credential added, changed or deleted rolls the receiver's pods, because the listeners read their rows once.
- CA files and a query list of your own go in the receiver's `wec` file set, at `/etc/dfe-receiver-wec`.

With a Kafka each host's place in its logs is kept in the topic `dfe_receiver_wec_bookmarks`. With none (slim and mesh) it goes in files that one replica owns:

1. Set `replicaCount`, `keda.minReplicaCount` and `keda.maxReplicaCount` to 1 in the receiver's own values. Every protocol then runs on that one pod.
2. Annotate the cluster secret `dfe.hyperi.io/wec_store: file`, which adds the `wec-file.yaml` overlays. They tell the engine the store, and put it and the dead-letter files on claims Argo CD never prunes.

That annotation is the one place to name the store. The engine writes it into the receiver's config, so the render fails while the two differ. It also fails when the file store has more than one possible replica or no claim, when a Kafka store has no Kafka, and when the listeners are on with no port or with the dead-letter queue off.

### Remote sites

Annotate the cluster secret `dfe.hyperi.io/relay: "true"` before a remote site relays its records to this receiver. A render whose receiver config binds a relay fails without it.

Before you create a site's credential, check that the `dfe-engine`, `dfe-receiver` and `dfe-loader` Applications are all Synced and Healthy. Delete every site's credential before you remove the annotation.

The annotation adds the `relay-true` overlays. These set where dfe-receiver and dfe-loader keep a dead letter (a record accepted but not delivered).

| Profile | Dead letters | Replicas |
|---|---|---|
| With a Kafka (`single`, `scale`) | Kafka first, then a file on the pod's own disk for what Kafka turns away | As before |
| With no Kafka (`slim`, `mesh`) | A file on a 2 GiB claim for each app | One of each |

With no Kafka the annotation takes the receiver and the loader to one replica each, on `mesh` too. Each rollout stops the old pod first. For high availability, use a profile with a Kafka.

Argo CD never prunes the claims. Delete them once you have what you need.

With the annotation, the render also fails where:

- a receiver listener, or the loader's input, has `acknowledgements.enabled` off
- `routing.dlq.file_path` is outside `/var/spool/dfe/dlq`
- files are the only dead-letter backend and the claim is under 2 GiB

The render can't see what an `extraEnvFrom` source sets or how big an `existingClaim` is, so check both. The render allows `batch_processing.parse_error_action: skip` on the loader, which drops an unparsable record with no dead letter.

On a cluster with the PrometheusRule API the annotation adds two alerts. The `relayAlerts` values of dfe-receiver set them.

`DfeRelaySiteSilent` fires when a site hasn't signed in for longer than `silent.afterSeconds`. It also fires for a site never heard from.

`DfeRelaySiteNotStoring` fires when a site is still in contact but a record there has waited longer than `notStoring.afterSeconds`. The alert also needs nothing from the site to have been stored for that long.

#### Reading a dead letter

With a Kafka, look in the `dfe_receiver_dlq` and `dfe_loader_dlq` topics or the `dlq` table. While Kafka is down the receiver refuses a site's block, so the site keeps it. Files hold only what Kafka turns away. Read every pod's files (`dfe` is the default namespace):

```bash
for pod in $(kubectl -n dfe get pods -l app.kubernetes.io/name=dfe-receiver -o name); do
  echo "$pod"
  kubectl -n dfe exec "$pod" -- ls /var/spool/dfe/dlq/receiver
  kubectl -n dfe exec "$pod" -- cat /var/spool/dfe/dlq/receiver/dlq.ndjson
done
```

For the loader, replace `receiver` with `loader`. Copy out what you need. Rotated files beside `dlq.ndjson` are deleted in time, and a pod's own disk goes when the pod is replaced.

Each line is a JSON object: `reason`, `destination` where set, and the record under `_json` or `_raw` (base64 where `_raw_encoding` says so).

## Refused rather than ignored

- `exposure.mode` is retired: `public` is `door: loadbalancer`, `internal` is `door: gateway`, `vpn` is `door: tunnel`. A render that still sets it fails and names the replacement.
- `exposure.public.loadBalancerSourceRanges` is retired: the allow list is `exposure.groups.ingest.allow`.
- scalo-service's `publicService.*` keys, because nothing builds the receiver's load balancer from them (`loadBalancerIP` is the appset's, carrying the receiver address).
- `allow` beside any `serviceType` but `LoadBalancer`, where Kubernetes ignores source ranges.
- An `aws-load-balancer-security-groups` annotation, which replaces the frontend security group the controller fills from `allow`, so the allow list would stop filtering.
- `deny` on `door: loadbalancer`, on its own or in a list (see below).
- An empty `door` list. `enabled: false` is the way to open none.

## Empty is closed, and a /0 is open

On `door: loadbalancer` an empty `allow` renders no load balancer at all. A cloud deploy has no public ingest until the deploy repo names the senders. A `/0` of either family admits every address. It renders, marks each Service `dfe.hyperi.io/ingest-fence: allow-all`, and the chart's NOTES and `render_dial.py` warn. On an internet-facing gateway an empty `allow` refuses every address on the ingest routes. On-prem the gateway fences nothing when it's empty.

The allow list isn't authentication. The engine writes each bearer listener's `auth` (`server`, `grpc`, `otlp`, `splunk_hec`, `prometheus_rw`). A listener no ingest credential has ever listed runs `mode: none`, accepting unauthenticated posts from every address `allow` names and landing them in the default org. A hand edit to that `auth` is drift the engine re-syncs.

An ingest credential listing a listener switches it to `mode: bearer`. It stays closed after its last credential goes, and only the engine's synthetic-data token gets in then, on `http`. To reopen it, an operator with system-scope `org:ingest_credentials:write` takes a re-auth grant (kind `setting`, target `ingest_listeners`) and calls `POST /api/v1/ingest/listeners/<listener>/open`. That answers 409 while an enabled org's credential lists the listener.

An ingest credential minted through the engine reaches the receiver without an overlay. On an AWS engine store the receiver reads it from Secrets Manager. Everywhere else the engine writes each listener's tokens into the `dfe-ingest-bearer-tokens` Secret (`ingestBearer.secretName` in `argocd/values/common.yaml`), which dfe-extras renders empty with a Role granting the engine `get` and `update` on it and nothing else, and the receiver mounts it read-only at `/var/run/secrets/dfe/ingest-bearer-tokens`. The engine compiles a 60 second bearer refresh, so a minted, rotated or revoked token takes effect within about the kubelet's sync of that mount plus 60 seconds. A rotate answering `apps_sync_error` may wait for the engine's next token write.

A fresh deploy exposes one listener, `http` 8080, the documented core data path (`POST /ingest`). `/livez` and `/readyz` share the http listener, so exposing ingest exposes both probe paths. Every other public listener in the receiver's contract opens with its `config.<name>.enabled`, and on `door: loadbalancer` reaches the load balancer and the policy with it:

| `<name>` | Ports |
|---|---|
| `otlp` | 4317 (gRPC), 4318 (HTTP) |
| `lumberjack` | 5044 |
| `splunk_hec` | 8088 |
| `prometheus_rw` | 9091 |
| `webhook` | 8090 |
| `syslog` | 514 TCP and UDP, 6514 TCP |
| `fluent` | 24224 |
| `gelf` | 12201 |
| `flow` | 2055, 4739 and 6343, all UDP |

The load balancer door's NetworkPolicy admits each port the load balancers serve from any source and leaves the allow list to the load balancer, which sees the sender's address: IP targets with the client address preserved on AWS, `externalTrafficPolicy: Local` on GCP and Azure. It renders from the same port list as the load balancers, in `extraObjects` of `argocd/values/apps/dfe-receiver/values.yaml`. `exposure.networkPolicy.enabled: false` drops it. The tunnel door's policy, `dfe-receiver-ingest-tunnel`, is dfe-extras', on the `exposed` listeners. With both doors open both render.

## The deny list

`deny` refuses addresses ahead of `allow`. Cloud load balancer rules (an NLB security group, a VPC firewall, an NSG) are allow-only, so a deny list has to land behind them:

- On `door: gateway`, Envoy refuses `deny` on the receiver and otel routes before it checks `allow`.
- On `door: loadbalancer` the one place left is the receiver's `server.ip_filter` in `denylist` mode. The receiver reads that from its config file, which no values layer can derive from the ingest group. So a `deny` on this door is refused at render rather than accepted and ignored. Narrow `allow` instead.

`server.ip_filter` doesn't reach the receiver's gRPC listeners in any case. tonic runs their accept loop, so gRPC and OTLP gRPC (4317) take no ip_filter and no per-IP rate limit (dfe-receiver `docs/hardening.md`). The load balancer's `allow` still applies to them, and so does their `auth.mode`. <!-- doc-paths: ignore -->

## The gateway door routes HTTP only

`door: gateway` routes the `http` listener alone, because an HTTPRoute carries HTTP. A gRPC, lumberjack, netflow or syslog listener marked `exposed: true` on this door has no path at all. So the chart **fails the render** and names the listener. Add `loadbalancer` to the list, or `tunnel` for gRPC on 6000, which no public door takes. Or give it a Gateway listener with a TCPRoute/UDPRoute. A list of doors isn't checked so test the listener.

The gateway renders the receiver route from the same `door`, so there's no second switch to pair with it. On an internet-facing gateway the route refuses to render unless `routes.receiver.authMode` restates a receiver `server.auth.mode` that checks every caller.

`door: tunnel` isn't caught by that guard, deliberately. A tunnel client dials the ClusterIP directly, so every exposed listener is reachable there without a Gateway route. See [deployment/edge-vpn.md](deployment/edge-vpn.md).
