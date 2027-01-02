<!--
Project:   dfe-infra
File:      docs/threat-model.md
Purpose:   Exposure model for DFE risk analysis -- what an attacker can reach
Language:  Markdown

License:   BUSL-1.1
Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# DFE exposure model

**Most of this stack has no internet-facing and no user-facing exposure.** Three components do, along with the engine's browser routes on dfe-ui's hostname, and culvert where a deployment turns the edge tunnel on. Everything else consumes from the broker or is reached from inside the deployment alone.

Read this before you assess a security finding, advisory or scanner warning in a DFE repo. Grade a finding by whether anything in DFE can reach the flawed code, as well as by its severity score.

## What is exposed

Each component, and how far its exposure reaches:

| Component | Exposure |
|---|---|
| dfe-receiver | Internet or user facing |
| dfe-ui | User facing |
| dfe-hyperdx | User facing, authenticated |
| The gateway's web routes | Internet facing, from each group's allow list alone |
| culvert | Internet facing, opt-in |
| The collector's OTLP ingress | Off by default, authenticated when on |
| dfe-fetcher | Outbound only |
| dfe-engine | User facing (browser routes), CLI and API |
| dfe-loader, dfe-archiver, dfe-transform-* | Not exposed |
| ClickHouse, Kafka, the collector | Not exposed |
| The DocumentDB store | Not exposed |

The components that face a user or the internet:

- dfe-receiver is the ingest edge. It takes arbitrary data from whoever can route to it, so it's the primary attack surface.
- dfe-ui is a browser-facing Next.js app, behind its own login in every deployment, against the engine's account store or a federated IdP.
- dfe-engine's browser routes, its login included, sit on dfe-ui's hostname and are as exposed as dfe-ui. The CLI families, `/openapi.json` and SCIM are public only when opted in, and then answer to the api group's list. Every call past the login is authenticated.
  - Direct SQL (`POST /api/v1/queries/sql`, off until `api.directSqlEnabled`) sends a caller's SQL to ClickHouse, so a ClickHouse flaw a `SELECT` reaches is reachable by a holder of `query:direct`.
  - The MCP server at `/mcp` is off until `api.mcpEnabled`, and then answers the api group alone. Its tools only read, each with the caller's own permissions.
- dfe-hyperdx is the search and dashboards embedded in dfe-ui.
  - It verifies the engine's token on every request and queries ClickHouse as the one ClickHouse user the engine hands that session. There's one dfe-hyperdx team per ClickHouse identity, and a team holding any other user's connection refuses the session. Admin surfaces are engine-only.
  - Its store holds every team's connection, the unrestricted platform reader's included, so a flaw that crosses the team fence reaches every org's data.
  - Signed-in members reach it through the gateway's https listener, which forwards to its port 8080, from `exposure.groups.console.allow` alone, and every public route is rate-limited (`ui.rate_limit`, below).

The gateway, the tunnel and the collector's ingress are the other ways in:

- The gateway's web routes are internet facing from each exposure group's allow list alone.
  - On every cloud flavour Envoy refuses dfe-ui, dfe-hyperdx and the engine's browser families to an address off `exposure.groups.console.allow`, the engine's CLI families and `/openapi.json` off `exposure.groups.api.allow`, and the admin UIs off `exposure.groups.admin.allow`. An EMPTY list refuses every address.
  - The ingest routes (otel, and the receiver on the gateway door) answer to `exposure.groups.ingest.allow` the same way.
  - Envoy parses an outsider's request before the check, so an Envoy advisory is reachable.
- culvert is the edge-fleet VPN ([the edge tunnel](#the-edge-tunnel), below).
- The collector's OTLP ingress is off by default, and authenticated and reachable from outside when on ([OTLP ingress](#the-gateways-proxy-ranges-and-otlp-ingress), below).

## What stays inside the cluster

The remaining components are outbound only or not exposed:

- dfe-fetcher reaches external APIs, but it initiates every connection. Its ingest port is off by default.
- dfe-loader, dfe-archiver and dfe-transform-* consume from the broker and write to a datastore.
  - On the direct transport, dfe-loader, dfe-archiver, dfe-transform-vrl, dfe-transform-vector and dfe-transform-elastic each bind a gRPC Push listener on a ClusterIP Service, port 6000 (the `push` port of the app's thin-chart Service). It serves TLS by default and takes no credential.
  - The namespace baseline NetworkPolicy (`dfe-ingress-policy`, `helm/charts/network-policies`) admits the gateway namespace and every DFE and otel namespace, so the listener is reachable from pods in those namespaces alone, never from outside the cluster.
- ClickHouse, Kafka and the collector are cluster-internal. On Kubernetes the apps reach ClickHouse over verified TLS ([in-cluster transport](#in-cluster-transport)). dfe-docker's `docs/operating.md` covers the Compose bindings. <!-- doc-paths: ignore -->
- The DocumentDB store is dfe-hyperdx's state, in `cnpg`. Only dfe-hyperdx reaches its gateway on 10260. Its other access rules are in [the reference](threat-model-reference.md#the-documentdb-store).

## The deploy repo

**Write access to the deploy repo is cluster-admin on that cluster.** Argo CD applies the repo's values over each DFE chart's own. DFE's AppProjects (`argocd/bootstrap/appproject-bootstrap.yaml`) allow every kind of cluster-scoped object. dfe-engine and the hunt runner hold a write login, `dfe-deploy-repo-auth`, which on the bundled Forgejo is its admin's. On your own git host, protect the branch Argo CD reads and limit write access and approval to people who may administer the cluster.

## The gateway's proxy ranges and OTLP ingress

No gateway listener believes `X-Forwarded-For` by default. The CIDR filter judges the TCP peer, which every flavour's load balancer delivers unchanged ([edge-auth-cloud.md](edge-auth-cloud.md#the-client-address-the-fence-judges)). So a forged header from a client, the tunnel forwarder in an AWS public subnet, or any other host beside the load balancer passes nothing.

`ui.trusted_proxy_cidrs` is the one way to change that. The public listeners (`https-public-*`) then read the header when the TCP peer is inside the list. Every host in a listed range can claim any client address, so list a CDN's ranges and nothing shared.

The receiver route through the gateway is refused on an internet-facing Service unless `routes.receiver.authMode` says the receiver checks callers (`header` or `bearer`). The gateway can't read the receiver's values so if the two disagree, grade the deployment by the receiver's.

The collector's OTLP ingress is off by default. When a deployment sets `otel.ingress.enabled`, it's reachable from outside the cluster and authenticated:

- `otel.<domain>` on the gateway reaches a second OTLP/HTTP receiver that refuses any request without the bearer token from the deployment's secret store. The check is the collector's (`bearertokenauth`), so it holds however that port is reached.
- The collector's HTTP server and the extension parse an outsider's request before that, so there grade an advisory in either as reachable.
- The in-cluster receivers on 4317, 4318 and KEDA's 4321 take no credential and no route publishes them.

## The edge tunnel

culvert is off unless a deployment asks for it. On-prem it's a public LoadBalancer on UDP 51820 (WireGuard) and 1194 (OpenVPN). On AWS it's a NodePort (31820, 31194) behind the tunnel forwarder's address or one the deployer brings. Empty source ranges mean every address. `openvpn-tcp` and `oauth2-udp` exist where `listeners` adds them.

A client authenticates with a PKI certificate of its own, and with OIDC when `vpn.oidc.enabled`. An outsider's packets reach the VPN daemons first, so grade an advisory in OpenVPN, WireGuard or culvert as reachable. The pod runs as uid 0 with `NET_ADMIN`. By design an authenticated client reaches the receiver's ingest port and cluster DNS on port 53, and no other port, service or client.

## In-cluster transport

Every Kubernetes deployment has a CA: bootstrap.sh detects or installs cert-manager and its `dfe-internal-ca` ClusterIssuer signs. By default it signs ClickHouse, Keeper's 2281, the brokers' 9093, the engine API, dfe-hyperdx, the Push gRPC hop and the collector's 4317 and 4318. The DocumentDB store verifies against a CA of its own and Strimzi's broker-to-broker 9091 uses Strimzi's.

The gateway's other backends stay plain and two collector scrapes skip verification. dfe-docker Compose stays on HTTP.

Each hop's detail is in [the transport reference](threat-model-reference.md#in-cluster-transport).

| Hop | Transport |
|---|---|
| dfe-engine, hunt runner and keda shim -> ClickHouse | HTTPS 8443, verified |
| dfe-loader -> ClickHouse | HTTPS 8443, verified |
| dfe-hyperdx -> ClickHouse | HTTPS, verified |
| dfe-hyperdx -> its DocumentDB store | TLS 10260, verified, SCRAM-SHA-256 |
| OTel collector -> ClickHouse | Native TLS 9440, verified |
| Edge gateway, dfe-ui and dfe-hyperdx -> engine API | HTTPS 8000, verified |
| Edge gateway -> dfe-hyperdx | HTTPS 8080, verified |
| dfe-engine and the collector's scrape -> dfe-hyperdx API | HTTPS 8000, verified |
| `dfe-ops acceptance` -> ClickHouse | HTTPS 8443, verified |
| Smoke tests and `scripts/` in a ClickHouse pod | Loopback, or the operator's management port |
| ClickHouse -> Keeper, cluster mode | TLS 2281, verified, raft 9234 plaintext |
| Kafka clients -> Strimzi, scale tier | SASL_SSL 9093, SCRAM-SHA-512, verified |
| Kafka clients -> the single-tier broker | SASL_SSL 9093, verified |
| KEDA's broker autoscaler -> Strimzi Kafka | SASL_SSL 9093, verified |
| Strimzi broker -> broker | mTLS 9091, RSA |
| Kafbat -> in-cluster Kafka | SASL_SSL 9093, verified |
| Kafka clients -> a Redpanda cluster, scale tier | SASL_SSL 9093, verified |
| Kafka 9092 | Closed. A broker listens there only where a deployment clears `kafka.tls` |
| Sender -> Push listener, direct transport | gRPC over TLS 6000, verified |
| Rust apps, the collector's agents and gnmic -> OTel collector | OTLP/gRPC over TLS 4317, verified |
| dfe-engine, its hunt runner and keda shim, dfe-ui, dfe-hyperdx and culvert -> OTel collector | OTLP/HTTP over TLS 4318, verified |

These hops stay plain:

| Hop | Transport |
|---|---|
| Vector agent or EdgeStream Hub -> receiver, in the cluster or the edge tunnel | Plaintext gRPC 6000 |
| Sender in the edge tunnel -> receiver | Plain HTTP 8080 |
| Edge gateway -> its other backends: dfe-ui, Argo CD, the receiver, Forgejo and the Kafka UIs among them | Plain HTTP |
| dfe-engine, the hunt runner and Argo CD -> the bundled Forgejo | Git over HTTP 3000, plaintext, with its admin login |
| OTel collector -> the services' `/metrics`, except dfe-hyperdx | Plain HTTP |
| Edge gateway -> OTel collector, where `otel.ingress` is on | OTLP/HTTP 4319, plaintext, with a bearer token |
| KEDA -> OTel collector | OTLP/HTTP 4321, plaintext, metrics alone |
| KEDA -> keda shim | The scaling score over HTTP 8080, plaintext |
| The `wait-for-engine` init containers -> dfe-engine | `/readyz` over HTTP 9090, plaintext |
| Redpanda broker -> broker, scale tier | RPC 33145, plaintext |
| Redpanda operator -> broker, scale tier | Admin API over HTTP 9644, with a login |

Two collector scrapes use TLS without verifying the peer: [the kubelet scrape](threat-model-reference.md#otel-collector-to-the-kubelet) and [the data operators' metrics scrape](threat-model-reference.md#otel-collector-to-the-data-operators-metrics).

`inClusterTls` in `argocd/values/common.yaml` holds the switches. Each takes the `cnsa2` profile ([cnsa-standard.md](cnsa-standard.md#profile)) and a CA from `inClusterTls.issuerRef` or the internal CA, and a hop with neither stays plain. A receiver listener takes TLS 1.2 only through a named exception ([recorded exceptions](cnsa-standard.md#recorded-exceptions)).

`clickhouse.tls.required` closes 8123, 9000 and Keeper's 2181 wherever TLS is on. Single mode keeps 8123 and 9000 on loopback for the server's own use, and the embedded Keeper is loopback alone. Cluster mode keeps the operator's management ports 9001 and 9002 and interserver 9009 in plaintext. In-cluster clients dial Kafka through `kafka.tls`, and every managed broker is SASL over TLS.

The server keypair (`dfe-clickhouse-tls`, with `tls.key`) is readable from the clickhouse namespace alone. The apps get a copy of the CA alone, through a ClusterSecretStore that serves their namespaces. Issuer choice: [deploy-tls-trust.md](deploy-tls-trust.md).

## Secrets dfe-engine mints

The engine alone reaches its tenant ClickHouse passwords and the OIDC client secrets an operator enters. On AWS they sit in Secrets Manager under `<path>/engine/`, encrypted with the deployment key. The engine's Pod Identity role alone can read or write that prefix. Elsewhere they're files on the engine's volume. Each ClickHouse service password is a Kubernetes Secret that the engine and the app using it mount.

On every cloud the hunt runner and keda shim run as service accounts of their own, with no AWS identity and no Kubernetes API token so none of the engine's grants reaches them. Both do hold the key to the engine's login session cookie, from the `dfe-engine-jwt` Secret. Neither holds the ES384 key that signs tokens.

Grade a flaw that exposes any of these secrets, or that takes over the hunt runner or the shim, as an engine compromise.

dfe-receiver's ingest bearer tokens follow the same store. Off AWS the engine writes them into the `dfe-ingest-bearer-tokens` Secret as well, through a Role on that one Secret, and the receiver mounts it read-only. Grade a flaw that reads that Secret as a receiver authentication bypass.

## Grading and recording a finding

Grade by reachability first, then severity:

1. Is the flawed code path reachable from dfe-receiver, dfe-ui, dfe-hyperdx, dfe-engine's browser routes or, where deployed, culvert? If yes, treat it seriously whatever the score, because the input is untrusted.
2. Is it reachable from outbound traffic we initiate alone, or from an operator-authenticated path? Then a mid-range score is usually a risk-accept, not a scramble.
3. Is it in a dependency of a component with no listener at all? Reaching it requires already being inside the deployment, which is a different incident.

Every finding ends in one of three states: fixed, closed as not required, or marked in the code as not-relevant or risk-accepted. Marked means AT THE LINE it concerns, with the reachability reasoning, so the next reader and the next scanner run both find it.

Where an advisory has no fixed release, marking it is the ONE resolution available short of replacing the dependency. Make the call and write it down, rather than leaving the warning to fire forever.

## Accepted risks

Each risk has a decision and a revisit condition in [the register](threat-model-reference.md#accepted-risks).

| Advisory or design | Component | Decision |
|---|---|---|
| GHSA-qxc2-j82w-r537, faker | docs-site build | Not reachable |
| GHSA-wp8c-jm64-5g84, parse5 | docs-site build | Not reachable |
| GHSA-fqqw-8w82-9whr and seven more, html-minifier-terser | docs-site build | Not reachable |
| GHSA-42h4-gpjh-8xhf and five more, domutils | docs-site build | Not reachable |
| RUSTSEC-2024-0449, unsafe-libyaml | dfe-transform-vrl | Accepted |
| VRL functions a transform author can call | dfe-transform-vrl | Accepted, narrowed |
| Fetcher credential references | dfe-fetcher, dfe-engine | Accepted |
| Direct SQL under a group's ClickHouse user | dfe-engine, ClickHouse | Accepted, narrowed |
| No rate limit inside the dfe-hyperdx API | dfe-hyperdx | Accepted |
| zod v3 array walk | dfe-hyperdx | Mitigated, not fixed |
| Webhook URL guard | dfe-hyperdx | Not reachable in DFE |
| Operator Keeper policy trusts a label anywhere | ClickHouse Keeper | Accepted |
| Plaintext gRPC on the receiver's Vector listener | dfe-receiver | Accepted |
| Receiver ingest in plaintext on the load balancer door | dfe-receiver | Accepted, narrowed |
| A used Kerberos token taken once by each other replica | dfe-receiver's Windows event listener | Accepted |
| Unsigned container images | every DFE image | Mitigated, not fixed |
| Plaintext OTLP/HTTP to the collector | KEDA, OTel collector | Accepted |
| Connections and signatures below CNSA 2.0 | Kafka, the edge, the receiver, the VPN, cert-manager, dfe-engine | Accepted |
