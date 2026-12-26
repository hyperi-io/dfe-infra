# EdgeStream Hub acceptance

`dfe-ops acceptance --suite edgestream` tests an EdgeStream Hub's way into DFE from outside the cluster. A container stands in for the appliance: the Hub's distro, its two VPN clients, its policy routing and its Vector. `--suite all` never runs it.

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
    nodePlacementStrategy: BRANDES_KOEPF
    nodePlacementAlignment: BALANCED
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
    span.edgeLabel:empty{display:none}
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
  accTitle: L2 Services -- EdgeStream pathway
  accDescr: An EdgeStream Hub appliance sends its records to the receiver down its VPN tunnel, over the internet door, or both, and they land in ClickHouse. An operator reaches the appliance through the tunnel it opened.
  operator("<b>Operator</b><br/><span>dfe-ops bastion hub</span>")
  hub("<b>EdgeStream Hub</b><br/><span>on site</span>")
  culvert("<b>culvert</b><br/><span>VPN door</span>")
  lb("<b>Load balancer</b><br/><span>internet door</span>")
  receiver("<b>dfe-receiver</b><br/><span>HTTP and gRPC</span>")
  loader("<b>dfe-loader</b>")
  store[("<b>ClickHouse</b>")]
  operator -.->|admin| culvert
  hub -->|events| culvert
  hub -->|events| lb
  culvert --> receiver
  lb --> receiver
  receiver --> loader
  loader --> store
  class receiver ingest
  class loader load
  class store store
  class operator,hub ext
  class culvert control
  class lb part
  classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
  classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
  classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
  classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
  classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
  classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
  classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
  classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
  classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
  classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
  classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
```

*Figure 1. L2 Services -- EdgeStream pathway.* Up: [Edge-fleet VPN](deployment/edge-vpn.md).

## What it proves

The appliance loads the client file culvert issues, unedited. Each protocol, WireGuard then OpenVPN, gets two appliances so a row about one has the other as its control.

| Row | Passes when |
|---|---|
| `dial` | Both appliances have a tunnel address of their own and the route to the receiver uses it |
| `http`, `vector` | The Hub's two destinations send, gzip JSON to `/ingest` and Vector's gRPC on 6000 |
| `landed` | ClickHouse holds as many rows of each send as events sent. Vector exits 0 whether or not its send arrived |
| `fenced` | The receiver answers down the tunnel and dfe-engine and the bundled deploy repo don't. The row names each |
| `isolated` | One appliance can't open the other's web console, which answers its own appliance |
| `admin` | `dfe-ops bastion hub` reaches the appliance's ssh and web console and each shows that appliance's own key |
| `killswitch` | With the tunnel down there is no route to the receiver and a send fails |
| `restart` | A rebooted appliance dials back and sends |
| `revoked` | A revoked appliance stops sending and the other carries on |
| `admin-revoked` | `dfe-ops bastion hub` can't reach the revoked appliance and still reaches the other |

Then an appliance with no tunnel sends to the internet door over HTTP, while the VPN door is open too. Vector's plaintext port 6000 has to reject it there, because the receiver's contract keeps it off every public door. So a Hub uses its `http` destination over the internet and either one over the VPN. Last, the run closes the internet door: a send to it has to fail and one down the VPN has to work.

### Several pods

`--tunnel-pods 2` (up to 6) adds a run over [several culvert pods](deployment/edge-vpn.md#one-pod-or-several) after the rows above. Without it the suite proves one pod.

One pod issues three clients a protocol. The run then copies that pod's identity into the Secret `acceptance-culvert-pki`, turns `keda.enabled` on and dials. Two of the three have to land on different pods, or the rest of that protocol's rows fail. The third is the control for the revokes.

| Row | Passes when |
|---|---|
| `pods-up` | That many pods are Ready on the shared identity. The row names them |
| `apart` | Two clients are on different pods, within 10 dials. The row names the pod of each |
| `http` | Both send |
| `admin` | `dfe-ops bastion hub` reaches both, each on its own pod |
| `revoked` | Both stop sending once the Secret drops them and the third carries on |
| `admin-revoked` | `dfe-ops bastion hub` can't reach either and still reaches the third |
| `pods-stayed` | The same pods serve after the revokes, with no container restarted |

It needs a deployment with no tunnel, because it replaces the tunnel's identity. A cloud cycle takes `--acceptance-tunnel-pods 2`.

## Running it

It needs docker, `/dev/net/tun` and `ssh-keyscan` where it runs, the edge module on, the bundled deploy repo and an address for the tunnel: `DFE_TUNNEL_ADDRESS` on-prem, or `edge.ingest.tunnel.address.mode: forwarder` on AWS, which a cloud cycle's `edgestream` [backend](cloud-cycle.md#choosing-the-backend-for-one-run) sets. `DFE_RUN_INGEST_ALLOW_CIDRS` names the networks the internet door admits, this machine's among them.

```bash
env DFE_RUN_INGEST_ALLOW_CIDRS=203.0.113.7/32 \
  python3 scripts/dfe-ops acceptance --suite edgestream --env-file run.env
```

On a kind cluster pass `--appliance-network` with the cluster's docker network and allow that network's range.

The step table prints at the end and is saved in `--shots-dir`.

## What it changes

It writes three files in the deploy repo and puts each back as it was, last one first:

- `infra/common.yaml` opens the `tunnel` and `loadbalancer` doors and admits the networks named.
- `values/culvert-default-values.yaml` lets VPN clients reach the receiver's Vector listener on 6000. With no such file the run adds a VPN on culvert's own CA, then removes it.
- `values/dfe-receiver-default-values.yaml` opens the Vector listener.

The run revokes every client it issued, whether or not its rows passed. A `clients` row fails for one that may still be valid. `--keep` leaves the doors open and those clients valid, for a look.
