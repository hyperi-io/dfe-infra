# Edge exposure and authentication -- cloud specifics

On a cloud deploy the Gateway Service is internet-facing, and public web access is default-deny. The model, the identity plane and on-prem behaviour are in [edge-auth.md](edge-auth.md).

## Internet-facing defaults

`envoyGateway.service.internetFacing` is true in `edge-aws.yaml`, `edge-gcp.yaml` and `edge-azure.yaml`, because each cloud makes a LoadBalancer public unless told otherwise.

Public web access is default-deny per exposure group, and a route's class sets its group. dfe-ui, dfe-hyperdx and the engine's browser families are `console`. The engine's CLI families, `/openapi.json` and SCIM are `api`. The admin UIs are `admin`. Every route of a group, on its internal name and its public one, is refused at Envoy unless the client address is on `exposure.groups.<group>.allow` or in `exposure.selfRanges`. The group's `deny` list is refused first.

| `exposure.groups.<group>.allow` | The group's routes | Said by |
|---|---|---|
| empty | 403 to every address outside `exposure.selfRanges` | NOTES, `dfe-ops access-summary` |
| ranges | the ranges, and `exposure.selfRanges` | NOTES, `dfe-ops access-summary` |
| a `/0` of either family | every address | a WARNING in both |

Every web route the chart renders has a SecurityPolicy of its own with its group's rule, and the OIDC ones AND it with their group check. The Gateway-wide policy, `dfe-edge-fence`, refuses every address, so it holds a route another namespace attaches and nothing else. Ingest routes (`otel`, and `receiver` on `exposure.groups.ingest.door: gateway`) have the ingest group's rule the same way. The `:80` redirect has an explicit allow, since it serves nothing but a 301 to the fenced https side.

One Service holds every listener, so the load balancer can't tell the groups apart. Its source ranges are the union of the enabled web groups' allow lists, the ingest group's when an ingest route renders, `exposure.selfRanges` and `envoyGateway.service.loadBalancerSourceRanges`. A group that admits every address leaves it open. The Envoy Service has the web groups' state as `dfe.hyperi.io/edge-fence: console=<state>,api=<state>,admin=<state>`, and the CIDRs each group's routes admit, with `exposure.selfRanges`, as JSON in `dfe.hyperi.io/edge-fence-ranges`.

`exposure.selfRanges` is the cluster's NAT egress. The deployer's lists live in the deploy repo's `infra/common.yaml`, where the engine can change them at runtime.

`exposure.groups.admin.enabled` defaults off on the same three flavours, and `argocd/values/aws.yaml` sets `oidc.enabled: true`. Argo CD, Kafbat, Forgejo, the links page and Cruise Control all stay off the public load balancer until an operator's overlay turns the group on. dfe-hyperdx is class product, beside the console that frames it, so the switch never reaches it. The chart's render guard (`envoy-gateway-config.validateUi`) refuses the admin group on an internet-facing Service with an empty `exposure.groups.admin.allow`, unless `allowPublic: true`. It refuses `allowPublic` without an edge OIDC provider as well (`oidc.enabled` and an `oidc.providers` entry).

## Upgrading a cloud deployment

- Set `exposure.groups.console.allow` (and `api.allow`, `admin.allow` as needed) in the deploy repo's `infra/common.yaml` before upgrading. An internet-facing Gateway with an empty list answers 403 on that group's routes from the first sync, except to the cluster's own egress.
- `ui.allowed_cidrs`, `exposure.infraUisExternal` and `ui.public.<admin UI>` are retired and refuse to render, each naming its replacement.
- The trusted ranges a deployment runs with live on its Argo CD cluster secret, in `dfe.hyperi.io/edge_trusted_proxy_cidrs`, and stay trusted until `bootstrap.sh` runs again. Bootstrap alone writes that annotation, and `dfe-ops refresh` and `dfe-ops upgrade` leave it alone. Re-run bootstrap after upgrading, or remove the annotation, so load balancer subnets stop being believed.
- The cluster's own egress (NAT gateways plus `edge_self_ranges`) lives in `dfe.hyperi.io/edge_self_ranges` and becomes `exposure.selfRanges`, which every web group and the load balancer's source ranges admit. Bootstrap writes it from `DFE_EDGE_SELF_RANGES`, so set it and `DFE_EDGE_TRUSTED_PROXY_CIDRS` from the aws root's outputs when you re-run it, or the cluster's callers on the public hostname are refused.

## The client address the fence judges

The fence judges the TCP peer. No listener believes `X-Forwarded-For` unless `ui.trusted_proxy_cidrs` names the hops in front. So neither a client nor a host beside the load balancer, such as the tunnel forwarder in an AWS public subnet, can claim a listed address. With no client-IP detection, Envoy Gateway sets `use_remote_address` and trusts no hop (in its xDS listener translator).

Envoy's TCP peer on each flavour:

- AWS: an NLB with IP targets and `preserve_client_ip.enabled=true` (`edge-aws.yaml`). The peer is the client.
- GCP: GKE's passthrough Network Load Balancer, `externalTrafficPolicy: Local` (Envoy Gateway's default). The peer is the client.
- Azure: Azure Load Balancer, `externalTrafficPolicy: Local`. The peer is the client.
- On-prem: MetalLB or another L4 pool, `externalTrafficPolicy: Local`. The peer is the client, or a node address where the pool SNATs.

A CDN in front of the public hostnames writes the client into `X-Forwarded-For` and connects from its ranges. Name those ranges in `ui.trusted_proxy_cidrs` (the dial's `edge.product.trusted_proxy_cidrs`). The public listeners then read the header right to left when the peer is inside the list and take the first address outside it, and every other connection is judged by its address. The internal listener never reads the header. List a proxy that writes the header itself, and nothing else. Never an L4 load balancer, and never a subnet other hosts share.

## Public hostnames on a cloud deploy

Everything DFE uses internally is private except the UIs, whose users sit outside the VPC, and the gateway chart's `ui:` values expose them. Nothing in it acts until `ui.public_domain` (the dial's `edge.product.domain`, itself the deployment's `dns.public_zone`) names a delegated public zone.

The keys below are the CHART's. The dial states the same decisions under `edge.product` and `edge.admin_uis` (`deployment.example.yaml`), where `rate_limit`, `waf` and `tls` are these values verbatim and the rest is the dial's spelling. `ui.rate_limit.per_client_requests` is the chart's alone.

The keys that publish a UI:

- `ui.public_domain` (default `""`) is the public zone the UIs answer on. Empty renders no public half.
- `ui.public.<name>` (default `dfe_ui: true`, `hyperdx: false`) decides which product UIs get a public hostname.
- `exposure.groups.admin.tools.<route>` (default every tool `false`) decides which admin UIs get a public hostname, once the admin group is on.
- `exposure.groups.<group>.allow` and `.deny` (default `[]`, nobody, internet-facing) decide who may reach the group's routes, at Envoy AND, as a union, at the load balancer.
- `ui.trusted_proxy_cidrs` (default `""`, no forwarded header believed) names a CDN or other L7 proxy in front of the public hostnames, whose `X-Forwarded-For` names the client.

A public UI gets a listener of its OWN, a publicly trusted certificate and an HTTPRoute `<route>-public`. It isn't a second hostname on the internal route, because the policies that make a public route safe must not reach the internal one. Internal routes keep the internal CA. The public hostnames hold a Let's Encrypt certificate issued by DNS-01 on the public zone through cert-manager's Pod Identity role (`tls.public`).

## Limits and TLS on public routes

Five keys set the limits, the WAF and the TLS floor on the public hostnames:

- `ui.rate_limit` (default on, 6000/Minute, `local`) is each public route's shared bucket, per proxy replica. A distributed credential-stuffing run hits it before the login.
- `ui.rate_limit.per_client_requests` (default 1200 per `unit`) is a bucket per client address, per route, per proxy replica, on every public route and on every internal-name web route of an internet-facing Service, so one caller's dashboard can't empty dfe-hyperdx for the rest. 1200 a minute is five users behind one NAT address, each on a 40-tile dashboard refreshing every 10s (240 a minute).
- `envoyGateway.connectionLimit` (default on, 10000) is the concurrent connections each listener takes, per proxy replica.
- `ui.waf.mode` (default `none`) renders on `none` alone. Every public route sits behind OIDC or an app-side login, so managed rules would guard code an unauthenticated caller never reaches.
- `ui.tls` (default `"1.3"`, HSTS on) is the public TLS floor and `Strict-Transport-Security`.

## What fails the render

The render fails, rather than shipping a weaker edge, on each of these:

- A public UI with no authentication. Edge OIDC (`edgePolicy`, or `oidc.targetRoutes` naming the route, with a provider configured) counts, as do the three app-side schemes: dfe-ui's NextAuth, Kafbat's OIDC, dfe-hyperdx's `dfe_token` cookie. Nothing else does.
- The receiver route on an internet-facing Service with no caller auth. The chart can't read the receiver's `config.server.auth.mode`, so `routes.receiver.authMode` restates it, and `header` or `bearer` alone renders. Envoy terminates TLS, so `mtls` never sees a client certificate.
- `internetFacing: false` on a load balancer the cloud makes public. The key is declared, not derived, so `false` is refused beside `service.beta.kubernetes.io/aws-load-balancer-scheme: internet-facing`. On GCP or Azure (`cloud` or `global.cloud`) it's refused on a LoadBalancer Service with no `networking.gke.io/load-balancer-type: Internal` or `service.beta.kubernetes.io/azure-load-balancer-internal: "true"`.
- The admin group on an internet-facing Service with no allow list, unless `allowPublic` is true with an edge OIDC provider.
- A retired key: `ui.allowed_cidrs`, `exposure.infraUisExternal` or `ui.public.<admin UI>`, each refused with its replacement named.
- A `ui.public.<name>` with no route, rather than the flag doing nothing.
- `waf.mode` other than `none`. A WAF terminates TLS above Envoy, which moves the public certificate to the cloud's certificate store.

## Values the render rejects

The render also rejects a value that would weaken or break the edge:

- An entry in any group list, `selfRanges` or `trusted_proxy_cidrs` that isn't a CIDR range, such as a bare address. Envoy Gateway and the load balancer would refuse it at admission, failing the whole gateway sync.
- A `/0` of either family in `trusted_proxy_cidrs`. Every peer is then trusted, so Envoy takes the client from the leftmost `X-Forwarded-For` entry, which the caller writes. `render_dial.py`, `bootstrap.sh` and the aws root refuse it as well.
- `rate_limit.scope: global`, which needs a Redis backend named in the EnvoyGateway install config.
- `rate_limit.requests` or `rate_limit.per_client_requests` that isn't an unquoted whole number from 1 to 4294967295, the range Envoy Gateway admits. 0 would refuse every caller, and the old dial's quoted `"300"` is a string.
- `rate_limit.requests` at or below `rate_limit.per_client_requests`. Envoy spends the lower-rate bucket first, so one caller could empty the shared one for every public user.
- An engine route whose internal path list is empty. A rule with no matches answers every path on the dfe hostname.

## The AWS load balancer and the engine routes

On AWS the load-balancer half of the filter is `loadBalancerSourceRanges`, which the AWS Load Balancer Controller turns into the NLB's frontend security group. That group can be attached at creation and never after, so the controller must own the Service from the start. See the annotations and their reasons in `argocd/values/edge-aws.yaml`. The ranges fence the WHOLE front door, ingest included, because one Service holds every listener.

The engine answers on two routes on its one hostname. `dfe-engine` has the browser families (`routes.dfeEngine.browserFamilies`) for the console group. `dfe-engine-cli` has the CLI families, `/openapi.json`, the Swagger pages where the engine serves them and, with `exposure.groups.api.scim`, SCIM, for the api group. The edge OIDC login fronts `dfe-engine` alone, because the CLI can't follow an interactive redirect. The engine authenticates every call itself.
