# Edge-fleet VPN

Appliances in the field post to the receiver, and most sit behind carrier NAT with no fixed address and nothing to open a port on. So the edge VPN turns it around: each appliance DIALS IN, and the tunnel it holds open is the path its records take. Nothing on the appliance's network is exposed, and the receiver never needs a public address at all.

It's OFF unless a deployment asks for it, on the `scale` and `mesh` tiers.

## What it is

culvert's thin chart deploys [culvert](https://github.com/hyperi-io/culvert), a VPN server that speaks OpenVPN and WireGuard at once. `helm/charts/dfe-extras` renders the tunnel's NetworkPolicy, environment and guards beside it. `versions.yaml` pins the image by tag and digest (`apps.culvert`, `digests.culvert`) and the chart by digest (`chart-digests.culvert`).

Two doors, both on one public LoadBalancer:

| protocol | port | why both |
|---|---|---|
| WireGuard | 51820/udp | the fast one, and the one a small appliance can run |
| OpenVPN | 1194/udp | the compatible one, and the one with OIDC login |

The chart defaults to the LoadBalancer. `DFE_TUNNEL_ADDRESS` in the deployment's env file fixes its address and `exposure.loadBalancerIP` in the tunnel's values file does where that is empty. On AWS a load balancer bills by the GB so `argocd/values/edge-aws.yaml` points culvert at a NodePort instead, reached through an address you bring (see [aws.md](aws.md#receiver-ingress)).

`argocd/appsets/layer2-edge.yaml` layers that file after the cloud overlay. It sets `pki.mode: external` so a tunnel on a cloud flavour names the Secret holding its CA, server certificate and key, or the chart fails the render.

A client on a network that blocks UDP needs the OpenVPN TCP fallback. Add `{ name: openvpn-tcp, port: 1194, protocol: TCP, exposed: true }` to `listeners`. It's off by default because TCP inside TCP is slow and a second door to defend. culvert's HTTPS tunnelling stays off because it needs a publicly trusted certificate and buys an ingest fleet nothing.

Tunnel clients live in `100.64.0.0/10`, the CGNAT range RFC 6598 reserves, declared once in `argocd/values/common.yaml` as `vpn.clientCIDR`. Pod and service CIDRs never use it so an appliance's LAN and the cluster can't collide with client addresses. Each protocol has a fixed /24 in it, whatever order the listeners are in: OpenVPN over UDP the first, OpenVPN over TCP the second and WireGuard the third. The render fails on a range longer than /16.

## The tunnel's address on AWS

A NodePort has no address, so `edge.ingest.tunnel.address.mode` decides where one comes from: `byo`, the default, is an address you hold in front of the cluster, and `forwarder` is the tier-2 opt-in where `terraform/modules/edge/aws` builds one. The forwarder is built and not tested in this release.

The forwarder is a small SSM-managed instance in a public subnet holding an Elastic IP, with no inbound ssh rule. It admits the tunnel's UDP listeners from `edge.ingest.tunnel.loadBalancerSourceRanges` (empty is 0.0.0.0/0) and DNATs each to the nodePort `argocd/values/apps/culvert/values.yaml` pins, across the running nodes it reads from `ec2:DescribeInstances` once a minute. So the flavour overlay sets `externalTrafficPolicy: Cluster`, because any node has to forward. An answer with no running node is logged and leaves the last rules in place. EKS's cluster security group admits its own members alone, so the module adds one rule per listener sourced from the forwarder's security group: the hole is this one instance, and it closes on a return to `byo`.

The instance sits in one availability zone (`edge.ingest.tunnel.address.zone`, default the network's first). The zone and the Elastic IP go onto the cluster secret: the zone becomes culvert's `nodeSelector`, so the hop stays in one zone, and external-dns publishes `vpn.serverCN` at the address. `edge.ingest.tunnel.address.shape_ref` (`toolbox` by default) picks the newest arm64 type from `shapes/compute-shapes.yaml`. A larger type goes in `sizing.overrides.<shape>.instance_type`, and it has to be Graviton to match the AL2023 arm64 AMI.

## The receiver and nothing else, in two layers

Two independent layers limit tunnel clients to the receiver. The NetworkPolicy admits the receiver's pods alone. culvert's routing is coarser: it admits the service range on the receiver's ports and DNS. The policy also lets the pod reach port 53 on any address, because a node-local DNS cache answers on an address no selector matches.

```mermaid
---
config:
  theme: base
  look: neo
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  flowchart:
    curve: linear
    nodeSpacing: 40
    rankSpacing: 64
    padding: 18
    wrappingWidth: 280
    htmlLabels: true
  elk:
    preset: modelOrder
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    nodeBorder: "#334155"
    clusterBorder: "#0072B2"
    edgeLabelBackground: "#FFFFFF"
  themeCSS: >-
    p{margin:0}
    .node[data-look] rect,.node[data-look] path,.node[data-look] polygon,.node[data-look] .outer-path{filter:drop-shadow(0 1px 2px rgba(15,23,42,.10)) drop-shadow(0 6px 14px rgba(15,23,42,.10))}
    .node rect{rx:10px;ry:10px}
    .cluster rect{rx:16px;ry:16px}
    .node .label div{min-width:150px}
    .node.decision .label div{min-width:0}
    .cluster[data-look] rect{filter:none}
    .nodeLabel{line-height:1.35}
    .nodeLabel b{font-weight:600;font-size:15px;letter-spacing:-0.01em}
    .nodeLabel span{font-size:12.5px;font-weight:400;color:#334155}
    .cluster-label span.nodeLabel{display:inline-block;background:#FFFFFF;color:#0B2A3F;border:1.5px solid #0072B2;border-radius:999px;padding:2px 12px;font-size:11.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase}
    .flowchart-link{stroke-width:1.75px}
    .labelBkg{background:transparent!important}
    span.edgeLabel{display:inline-block;background:#FFFFFF!important;color:#1E293B;border:1px solid #94A3B8;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:500}
    span.edgeLabel p{background:transparent!important}
    .label-icon{width:20px;height:20px;vertical-align:-4px;margin-right:6px}
    .icon-shape path[stroke-width="0"][fill="none"]{fill:#FFFFFF;stroke:#FFFFFF;stroke-width:12px;stroke-linejoin:round}
    .icon-shape p{background:transparent!important;color:#0F172A}
    .ingest .label-icon{color:#0E8A7D}
    .xform .label-icon{color:#7B4FB0}
    .load .label-icon{color:#0072B2}
    .bus .label-icon{color:#A8517F}
    .store .label-icon{color:#00785A}
    .ui .label-icon{color:#D9480F}
    .ext .label-icon{color:#64748B}
---
flowchart LR
    accTitle: L4 Detail -- Tunnel client reach
    accDescr: An appliance dials in to the public LoadBalancer, or the NodePort on AWS, and its tunnel ends in the culvert pod. From there records reach dfe-receiver, and the paths to dfe-engine and ClickHouse are denied.
    subgraph outside["Outside the cluster"]
        direction TB
        appliance("<b>Appliance</b>")
        door("<b>LoadBalancer</b><br/><span>or NodePort</span>")
        appliance -->|dials in| door
    end
    subgraph tunnel["Tunnel end"]
        direction LR
        culvert("<b>culvert pod</b>")
    end
    subgraph allowed["Allowed"]
        direction LR
        receiver("<b>dfe-receiver</b>")
    end
    subgraph denied["Denied"]
        direction LR
        engine("<b>dfe-engine</b>")
        clickhouse[("<b>ClickHouse</b>")]
    end
    outside -->|tunnel| tunnel
    tunnel -->|records| allowed
    tunnel -.->|denied| denied
    class appliance ext
    class door part
    class culvert,engine control
    class receiver ingest
    class clickhouse store
  classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
  classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
  classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
  classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
  classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
  classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
  classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
  classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
  classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
  classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
  classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
  style outside fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style tunnel fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style allowed fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style denied fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Tunnel client reach. Both layers deny the paths to dfe-engine and ClickHouse.* Up: [Deploying DFE with dfe-infra](README.md).

- The NetworkPolicy (`helm/charts/dfe-extras/templates/culvert-networkpolicy.yaml`) selects the receiver pods BY LABEL and namespace, so it's exact whatever the addressing is. Client traffic is SNATed onto the pod address as it leaves the tunnel, so the pod's reach is a client's reach.
- culvert's routing control (`CULVERT_ROUTING_CONTROL_ENABLED`, `routes.destinations`) filters by CIDR and port inside the pod, and pushes the CIDRs to clients as their routes. `routes.allowedPorts` is the port list: unset is the receiver's `ingest.ports` plus DNS on 53, which is all the NetworkPolicy opens for a client, and an empty list opens every port on the destinations. The pod's own telemetry export to the collector is open to the pod, and the port filter drops it for a client. Clients are isolated from each other.

The NetworkPolicy bites because the culvert pods have `dfe.hyperi.io/egress-scoped: "true"`, which takes them OUT of the namespace-wide egress baseline. Policies are additive. A pod that baseline selects can always reach its whole namespace, and no later policy takes that back. The cost of opting out is that the culvert chart states its WHOLE egress surface, DNS and telemetry included. So anything a deployment adds (an external PKI backend, an OIDC issuer outside the cluster) goes in `networkPolicy.extraEgress`.

## Who may reach the door

`exposure.loadBalancerSourceRanges` is the ingress allow-list on the LoadBalancer. It starts EMPTY, which means every source address, because a fleet dials in from anywhere. If your appliances sit in known ranges, list them.

Past that, culvert authenticates each client:

- PKI. Every client holds a certificate of its own. `pki.mode: local` mints a CA in the pod on first start, which is fine for a trial. Without `persistence.enabled` every restart mints a fresh CA and every issued client config stops working. A rebuildable deployment uses `pki.mode: external` with a Secret carrying `ca.crt`, `server.crt`, `server.key` and optionally `crl.pem` and `tc.key`.
- PKI volume. With one pod, BOTH modes want the volume, because culvert writes its revocations and its WireGuard peer allocations into the same directory so a restart without it re-issues a revoked peer's address. `argocd/appsets/layer2-edge.yaml` turns it on for a one-pod tunnel on every cloud flavour, there and not in the flavour file because other charts read `persistence.enabled`.
- OIDC. `vpn.oidc.enabled` with the issuer and client id, the client secret riding a pre-created Secret. It sits under `vpn` so the cloud overlays' top-level `oidc.enabled`, the gateway's edge OIDC ([aws-operations.md](aws-operations.md#admin-ui-exposure)), can't reach the tunnel. The client completes its login against the server's callback port, so add `{ name: oauth2-udp, port: 9000, protocol: TCP, exposed: true }` to `listeners`. The chart fails the render without it, and fails it outright if a values file still sets the old `oidc.issuer` or `oidc.clientId`.

## Reaching an appliance from the bastion

An appliance holds its tunnel open so you reach it down that tunnel and open nothing on its network. `dfe-ops bastion hub` puts one of its ports on your own machine:

```bash
dfe-ops bastion peers                   # the clients, their last handshake or connect time and pod
dfe-ops bastion hub <peer>              # its ssh, on a free local port
dfe-ops bastion hub <peer> --port 443   # its web console
```

Each connection is one `kubectl exec` into the culvert pod that holds the appliance's tunnel, where a small relay connects to that one appliance. The local port binds 127.0.0.1. It works for WireGuard and OpenVPN, with one culvert pod or several, on any cluster.

The appliance has to accept the port on its tunnel interface and it still asks for its own login. With no live tunnel `hub` fails, and gives a WireGuard appliance's last handshake.

Anyone Kubernetes lets exec into the culvert pod can use it so `pods/exec` in the `culvert` namespace is the grant to guard. The toolbox operator's own grant is view-only and can't. Where the API server is private, hold `dfe-ops bastion forward eks-api <port>` open and give `hub` a kubeconfig for an identity that can.

The Kubernetes audit log records each connection, where the cluster keeps one: who, which pod and the relay's command with the appliance's address and port. Session Manager's shell log has none of it.

`peers.classes.admin` is a separate setting for a service that reaches many appliances from its own network, off by default with no range named.

## One pod or several

A tunnel runs one pod unless you ask for more and an upgrade then drops every client until the new pod is up. On external PKI it can run several. On an upgrade its clients then reconnect to another pod. After a lost node they wait until Kubernetes marks it NotReady. Give the tunnel's values file:

```yaml
keda:
  enabled: true        # two to six pods on CPU, set by minReplicaCount and maxReplicaCount
listeners:
  - { name: openvpn-udp, port: 1194, protocol: UDP, exposed: true, nodePort: 31194 }
  - { name: wireguard, port: 51820, protocol: UDP, exposed: true, nodePort: 31820 }
pki:
  mode: external
  existingSecret: dfe-culvert-pki   # ca.crt, server.crt, server.key, tc.key and crl.pem
  sharedWireguard: true             # wg.key and wg-peers.conf too
exposure:
  externalTrafficPolicy: Cluster    # spread clients over every pod
```

The last setting is for a load balancer that sends an address to one node, such as MetalLB in layer 2 mode. The default there is `Local`, which puts every client on that node's pods and leaves the others idle. AWS has `Cluster` set. A tunnel with one pod can stay on `Local`.

With `Cluster`, culvert sees a node's address in place of the client's:

- Its logs and OpenVPN's client list name the node, not the address a client dialled from.
- WireGuard limits handshakes to 20 a second from one address while the server is under load. Clients that come in through one node share that limit.
- culvert has no other limit or ban by address.

`exposure.loadBalancerSourceRanges` still filters on the client's own address, because Kubernetes applies it first.

## The WireGuard peer list

`wg.key` is the WireGuard server's private key (`wg genkey`). `wg-peers.conf` lists the clients, one block each, with addresses from the tunnel's third `/24` (`100.64.2.0/24` by default) and never the server's own `.1`:

```ini
# appliance-1
[Peer]
PublicKey = <the client's public key>
AllowedIPs = 100.64.2.10/32
```

The Secret is the only peer list so `generate-client` and `revoke-client` don't issue or revoke WireGuard clients on this tunnel. A file with any other setting, a duplicate or an address outside the range is rejected whole and the pods keep the last good list.

To revoke an OpenVPN client, update `crl.pem` in the Secret. To revoke a WireGuard client, remove its block from `wg-peers.conf`. Each pod picks either up in about two minutes.

Annotate the Secret `reloader.stakater.com/ignore: "true"`. Without it Reloader restarts every tunnel pod on each change to the Secret so adding one client drops all the others. With it, a new CA, server certificate or server key takes effect after `kubectl -n culvert rollout restart deployment/dfe-culvert`.

The render fails where several pods can't work: a WireGuard listener without `pki.sharedWireguard`, local PKI, `vpn.oidc.enabled`, or the PKI volume.

The pod runs as uid 0 with `NET_ADMIN`, `SETPCAP`, `SETGID`, `SETUID` and `KILL`, a hostPath `/dev/net/tun` and a privileged init container for `ip_forward`. The baseline Pod Security level every other DFE namespace enforces rejects that so the tunnel runs in a `culvert` namespace the Application labels `pod-security.kubernetes.io/enforce=privileged`. The Secrets it reads (`dfe-culvert-pki`, the OIDC client secret) are created there.

## Turning it on

A values file in the deploy repo turns the VPN on. Through the engine's app-management API:

```text
POST /api/v1/apps/culvert/instances
{ "instance": "default",
  "values": { "vpn.serverCN": "vpn.example.com",
              "exposure.loadBalancerIP": "203.0.113.10" } }
```

That commits `values/culvert-default-values.yaml`, and the layer2-edge ApplicationSet turns it into an Argo Application that Argo deploys. `DELETE /api/v1/apps/culvert/default` removes the file and the app with it. The console's Platform tab drives them too.

The tunnel is part of the edge module. With `edge.enabled` off, `argocd/appsets/layer2-edge.yaml` generates nothing and the values file turns nothing on. Destroy the tunnel before turning the module off, because the load balancer outlives the Application that asked for it.

`vpn.serverCN` is the name clients dial and the name the server certificate is issued for, so it has to resolve to the LoadBalancer's address. Left empty it derives `{hostnames.vpn}.{domain}` from the deploy-config SSoT.

Point the receiver at the tunnel with `exposure.groups.ingest.door: tunnel` in the deploy repo's `infra/common.yaml`. It then sits on a ClusterIP and its ingest NetworkPolicy admits the VPN pods instead of the world. Without the VPN that door leaves the receiver no external path.

For senders on the internet as well, name both doors: `[tunnel, loadbalancer]`. A cloud deployment sets it explicitly, because the cloud default door, `loadbalancer`, doesn't admit the tunnel pods.

Client and key management (issuing a config, revoking one, per-client routes) is culvert's CLI, and the engine and console don't drive it. This chart ships enable, disable and the deployment dials.

The receiver's other two doors, opening several at once and what an open door means are in [the ingest edge](../ingest-edge.md).
