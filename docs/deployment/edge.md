# The edge module

The edge module decides whether traffic from outside reaches a DFE workload. It's the public gateway (`helm/edge/gateway`) plus the fleet tunnel (culvert's published thin chart, beside `helm/charts/dfe-extras`), deployed as one add-on by `argocd/appsets/layer2-edge.yaml`.

It's on by default. Without it a deployment reaches nothing from outside. `edge.enabled: false` generates no Application, and the apps stay on ClusterIP behind whatever you bring. Turn it off AFTER a load balancer exists and you ORPHAN that load balancer, so the way off is destroy first, then disable.

Turning it off takes external-dns's and the load balancer controller's IAM identities as well. Both keep running and report Ready, but they fail AccessDenied and the PRIVATE zone stops being published. The tunnel's PKI volume alone survives (`Prune=false,Delete=false`).

The tier table is per flavour, in `argocd/values/edge-<flavour>.yaml`.

## Groups and tiers

Every surface falls into exactly one group:

- (a) dfe-ui and dfe-hyperdx. The product's console and the search it frames. Public on a cloud deploy to the addresses `exposure.groups.console.allow` names, and to none when that list is empty.
- (b) The engine API. It sits on dfe-ui's hostname, because the browser calls it at that origin. Its browser families follow the console group. Its CLI families, `/openapi.json` and SCIM are a second route in the api group, with a list of its own.
- (c) The admin UIs: Argo CD, Kafbat, Forgejo, links, Cruise Control. Off one at a time, behind a class-wide kill switch.
- (d) The ingest doors: the receiver and the OTLP route, plus the tunnel that reaches the receiver without a public address.
- (e) Everything else: Kafka, ClickHouse, Keeper, PostgreSQL, OpenBao, the Kubernetes API. Never exposed, on any flavour.

Every mechanism sits in one of three tiers:

1. On by default, where a DDoS attempt can't blow the budget.
2. Opt-in. Most have a spend line. The engine's two family switches and OTLP ingress are opt-in for what they EXPOSE, and cost nothing.
3. Not offered. No key here reaches one.

Buckets are [aws.md](aws.md#how-costs-are-described)'s: relative to the cluster's compute, with the pricing model, never a rate.

## AWS

One row per mechanism.

<details>
<summary>All AWS mechanisms, by group and tier</summary>

| Mechanism | Group | Tier | Default | Dial key |
|---|---|---:|---|---|
| Public gateway listener on an NLB | a b c | 1 | on | `edge.product.public` |
| Engine API on the product hostname, browser families | b | 1 | on | `edge.engine_api.with_product` |
| The CLI's families, and `/openapi.json` | b | 2 | off | `edge.engine_api.cli_families_public` |
| SCIM, `/api/v1/scim/v2` | b | 2 | off | `edge.engine_api.scim_public` |
| TLS floor and HSTS | a b | 1 | on | `edge.product.tls` |
| Internal-name certificates from the internal CA | a b c | 1 | `dfe-internal-ca` | `tls.issuerName` |
| Rate limit, per proxy replica | a b | 1 | on | `edge.product.rate_limit` |
| CIDR filter per group, at Envoy and the load balancer | a b c d | 1 | empty, so every web route answers 403 | `exposure.groups.<group>.allow` and `.deny` |
| A CDN's `X-Forwarded-For` believed on public listeners | a b | 2 | none believed | `edge.product.trusted_proxy_cidrs` |
| Edge OIDC on the admin routes | c | 1 | on, inert until a provider is named | `edge.admin_uis.oidc` |
| Admin UI routes, one at a time | c | 1 | off | `edge.admin_uis.public.*` |
| Class-wide admin kill switch | c | 1 | off | `edge.admin_uis.external` |
| Receiver on its own load balancer, once senders are named | d | 2 | `loadbalancer`, closed while `allow` is empty | `edge.groups.ingest` |
| Elastic IPs for the receiver's NLB | d | 1 | on | `edge.aws.receiver_eips` |
| Receiver on ClusterIP, tunnel-reached | d | 1 | off | `edge.groups.ingest.door: tunnel` |
| Receiver over the tunnel and the internet | d | 2 | off | `edge.groups.ingest.door: [tunnel, loadbalancer]` |
| Tunnel on a NodePort, once the tunnel is on | d | 1 | off | the engine's instance values file |
| Elastic IP forwarder, not tested in this release | d | 2 | `byo` | `edge.ingest.tunnel.address.mode` |
| Admin reach-back, not tested in this release | d | 1 | on | `edge.ingest.tunnel.admin_peer` |
| OTLP ingress on `otel.<domain>`, bearer token alone | d | 2 | off | `edge.ingest.otel.enabled` |
| A CDN or managed WAF in front | a | 2 | `none` | `edge.product.waf.mode` |
| Shield Advanced, Global Accelerator | a | 3 | absent | - |
| Group (e) | e | 3 | absent | - |

</details>

Public ACME can't validate a private zone, so the internal CA issues internal-name certificates, and `tls.acme.*` or `tls.vault.*` gives a browser-trusted leaf. The forwarder is in [the tunnel's address on AWS](edge-vpn.md#the-tunnels-address-on-aws).

Some mechanisms cost money, in the buckets above:

| Mechanism | Cost |
|---|---|
| Public gateway listener on an NLB | XS hourly |
| Receiver on its own load balancer | L, per GB processed |
| Elastic IPs for the receiver's NLB | XS hourly, closed or open |
| Elastic IP forwarder in front of the tunnel | XS hourly |
| Admin reach-back to one appliance | XS hourly |
| A CDN or managed WAF in front | S, per GB and per request |

Public web access is default-deny on every cloud flavour ([edge-auth-cloud.md](../edge-auth-cloud.md#internet-facing-defaults)). The filter runs at Envoy for the web routes and at the load balancer for the union of every group.

The load-balancer half fences the WHOLE front door, so it takes the ingest group's list into its union while an ingest route renders. The aws root passes `edge.product.trusted_proxy_cidrs` through as it stands, and writes every NAT gateway's address as the cluster's self ranges, which every web group admits, so the cluster's callers on the public hostname still get in. The allow lists come from the deploy repo alone (`edge.product.allowed_cidrs` is the dial's note of them). It trusts no subnet. The NLB hands Envoy the client as the TCP peer, so no host in the VPC can name a client with a forged `X-Forwarded-For` ([edge-auth-cloud.md](../edge-auth-cloud.md#the-client-address-the-fence-judges)). A guarded test run adds its runner's /32 to the self ranges.

### What the engine API's split gets wrong

The families are chart data (`routes.dfeEngine`), not a dial list, because they move with every router the engine adds:

- A `PathPrefix` matches whole path elements, so `/api/v1/auth` never matches `/api/v1/authoring` and `/api/v1/sample` never matches `/api/v1/samples`.
- `GET /api/v1/auth/oidc/{provider}/callback` is a top-level browser navigation, so an edge login in front of it swallows the engine's external-IdP login. The two are ALTERNATIVES on a hostname.
- The sampler is `POST /api/v1/sources/{source}/sample`, on the public `sources` prefix. Opening the `sample` family is a different thing.
- dfe-hyperdx reaches `/api/v1/hyperdx` from in-cluster, so its engine origin stays the internal hostname or the Service.
- `/api/v1/tasks` has the one SSE stream, and stays private until the console wants it.
- `config/client` is two segments: the prefix is `/api/v1/config/client`, never `/api/v1/config`.
- No key names `/api/e2e`, `/docs`, `/redoc`, `/livez` or `/readyz`, so no flag makes them public.
- A family in neither `browserFamilies` nor `cliFamilies` answers nowhere.

## Response hardening

HTTPS routes send a one-year HSTS header: public listeners on `edge.product.tls.hsts`, the wildcard on the gateway chart's `tls.edge.hsts`. A browser holding it gets no click-through on an untrusted certificate, so a root re-minted on every rebuild would lock the admin out of the console. Leave `tls.edge.hsts` empty and it follows the edge issuer:

- `tls.issuerName` is `tls.internalCA.issuerName` and `tls.internalCA.persist` is off: wildcard HSTS is off.
- The same, with `tls.internalCA.persist` on: wildcard HSTS is on.
- Vault/OpenBao PKI, ACME, or any other issuer: wildcard HSTS is on.

An explicit `true` or `false` wins over that list. `edge.product.tls.hsts` doesn't follow it.

`bootstrap.sh` sets `tls.internalCA.persist.enabled=true` only for its own pre-apply of the root restore, and no appset sets it for Argo. If you persist the root (`DFE_CA_PERSIST=true`), set `tls.internalCA.persist.enabled: true` and the store name in your deploy repo's `infra/common.yaml` too. The internal-ca chart and the gateway both read that file. Without it Argo renders no persist objects and the wildcard's HSTS stays off.

`routes.<key>.hiddenPaths` answers a path with a 404 from the proxy. dfe-ui uses it to hide its unauthenticated `/metrics`. `/docs` and `/redoc` follow `api.docsEnabled` in `infra/common.yaml`, which the engine, the gateway and the links page all read.

## GCP, Azure and on-prem

Every AWS row holds on GCP and Azure, with these differences. Neither has a tofu root, so both are values-only.

| Mechanism | Group | Tier | Default | Dial key |
|---|---|---:|---|---|
| Tunnel on the chart's LoadBalancer, once the tunnel is on | d | 1 | off | `exposure.serviceType` |
| An address in front of the tunnel | d | 2 | none built | - |

If you bring the tunnel, you pay that cloud's per-GB rate (S) until the flavour file carries the AWS NodePort override.

On-prem, every row holds except these. With no cloud bill, a tier-2 line here is about the node's NIC and disk.

| Mechanism | Group | Tier | Default | Dial key |
|---|---|---:|---|---|
| Gateway and tunnel on MetalLB | a b c d | 1 | on | `envoyGateway.service`, `exposure.serviceType` |
| Receiver routed through the gateway | d | 1 | `gateway` | `exposure.groups.ingest.door` |
| Admin reach-back | d | 3 | absent | - |

The reach-back is for clouds alone, since an on-prem operator is on the LAN.

## OTLP ingress

Telemetry from outside the cluster (edge agents, other estates) lands on `otel.<domain>`, which is OFF on every flavour. The stack's senders reach the collector on its Service, on 4317/4318, and never need it.

Turn it on and the gateway routes `otel.<domain>` to a second collector receiver on 4319, which checks a bearer token before any pipeline sees the request. The token comes from your secret store through an ExternalSecret. There's no unauthenticated mode.

The dial's `edge.ingest.otel` block is the `otel.ingress:` block of the deploy repo's `infra/common.yaml`, key for key. The gateway and the collector are two Applications, and that's the one file both read:

```yaml
otel:
  ingress:
    enabled: true
    auth:
      remoteKey: <path of the token in the secret store>   # property: token
```

On with `remoteKey` empty is refused by `render_dial.py`, the gateway chart and the collector chart alike. Senders POST to `/v1/traces`, `/v1/metrics` or `/v1/logs` with `Authorization: Bearer <token>`. `dfe-ops otel-ingress` says whether the door is exposed and where, and the readiness gate and access summary print the same lines.

## The tunnel's inbound, and reaching one appliance

Appliances DIAL IN and hold the tunnel open, so nothing on an appliance's network is exposed. `exposure.loadBalancerSourceRanges` starts empty, which means every source address on earth. That's the normal case for a fleet. Per-client PKI, WireGuard peer keys and tls-crypt-v2 authenticate a client, and `peers.classes.appliance.isolation` stops one compromised appliance reaching the fleet through the hub.

culvert's client-to-client verdict drops an admin that dials in, so you reach one appliance with a route. `dfe-ops bastion hub <peer>` programs the tunnel's client range at the culvert pod and opens the logged Session Manager shell. With several pods it finds the one holding that appliance and routes its address alone there. `down` removes the range. The appliance must accept ssh on 22 and https on 443 on its tunnel interface. Run the isolation regression on every change to the class policy, because one appliance peer must still not reach another. `dfe-ops bastion join` waits on https://github.com/hyperi-io/culvert/issues/40 and is not available in this release, so `hub` is the way to reach an appliance. The VPC routing and what bounds it are in [reaching an appliance from the bastion](edge-vpn.md#reaching-an-appliance-from-the-bastion).

## Proving it

`dfe-ops edge-probe` runs against the deployment from outside. Every claim below is tier 1.

Without a cluster, in a render:

- The module off renders no door.
- Admin UIs are off by default, and the kill switch beats a route flag (`scripts/test-route-exposure.sh`).
- A public route with no auth is refused (`scripts/test-route-exposure.sh`).
- The engine's public route has the browser families, the opt-ins add theirs, and `/docs` never appears (`scripts/test-route-exposure.sh`).
- Tier-3 keys are absent.
- HSTS is on every HTTPS route, each listener has its own switch, the wildcard's default follows the edge issuer and dfe-ui's `/metrics` is a 404 on both faces (`scripts/tests/test_gateway_route_hardening.py`).
- `/docs` and `/redoc` are routed and listed only where the engine serves them (`scripts/tests/test_engine_docs_surface.py`).
- OTLP ingress renders no route when off, and fails the render on with no token (`scripts/tests/test_otel_ingress.py`, `scripts/test-route-exposure.sh`).

On kind and on-prem:

- Every admin UI the gateway lists loads, with no redirect loop, no 5xx and no 4xx but 401, 403 or 404 (`dfe-ops admin-probe`, run by the readiness gate).
- A browser family answers and a private one 404s (`dfe-ops edge-probe`).
- The TLS floor, HSTS, rate limit and CIDR filter hold (`dfe-ops edge-probe`).
- The receiver is private in `vpn` mode (`dfe-ops edge-probe`).
- `otel.<domain>` answers 404 when off, and 401 to a tokenless request when on (`dfe-ops edge-probe`, which also runs on AWS).

On-prem alone:

- Edge OIDC login and group check work (`dfe-ops idp` and the onboarding suite).
- A client reaches the receiver only through the tunnel: dial in, post, then post direct and fail.
- One appliance peer can't reach another (the isolation regression).

On AWS alone:

- The CIDR filter bites at the load balancer (`dfe-ops edge-probe` from an address off the list).
- `preserve_client_ip` and the frontend security group are set (describe the load balancer).
- The public certificate is issued by DNS-01 (a chain assert on the public name).
- The reach-back reaches an appliance (`dfe-ops bastion hub`, then ssh).

Related:

- [README.md](README.md) - the deploy layers and the values cascade
- [aws.md](aws.md) - the AWS deployment, and the cost vocabulary
- [edge-vpn.md](edge-vpn.md) - the tunnel itself
- [gateway-oidc.md](gateway-oidc.md) - edge OIDC, and its limits
- [toolbox.md](toolbox.md) - the bastion behind the reach-back
