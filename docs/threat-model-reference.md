<!--
Project:   dfe-infra
File:      docs/threat-model-reference.md
Purpose:   Per-hop transport detail and the accepted-risk register behind the exposure model
Language:  Markdown

License:   BUSL-1.1
Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# DFE exposure model reference

The detail behind [the exposure model](threat-model.md): what each in-cluster hop speaks, and why each accepted risk is accepted. Read the model first, and come here to grade a finding against a specific hop or advisory.

## In-cluster transport

The internal CA signs ClickHouse, Keeper's 2281 and the brokers' 9093. The DocumentDB store verifies against a CA of its own and Strimzi's broker-to-broker 9091 uses Strimzi's. The `inClusterTls` hops use `inClusterTls.issuerRef`, else the internal CA, and each is on by default.

The plain hops below have no TLS and two collector scrapes use TLS without verifying the peer. dfe-docker Compose stays on HTTP, with nothing to verify against. In the Kafka entries, clients are the receiver, loader, fetcher, archiver, the three transforms, dfe-engine and the OTel collector's `kafka_metrics` scrape.

### dfe-engine, its hunt runner and keda shim to ClickHouse

HTTPS 8443, verified against the certificate's CA.

### dfe-loader to ClickHouse

HTTPS 8443, verified.

### dfe-hyperdx to ClickHouse

HTTPS on the connection the engine hands it, verified.

### dfe-hyperdx to its DocumentDB store

TLS on 10260, verified against the store's cert-manager CA, SCRAM-SHA-256. The gateway serves no plaintext.

### OTel collector to ClickHouse

Native TLS 9440, verified, under the same CA rule as the apps.

### dfe-ops acceptance to ClickHouse

HTTPS 8443 through its port-forward, verified against the CA copy in the app namespace.

### Smoke tests and scripts run inside a ClickHouse pod

Loopback in single mode, the operator's management port in cluster mode.

### ClickHouse to Keeper, cluster mode

TLS 2281, verified against the server certificate's CA. Keeper's raft port 9234 stays plaintext, which the operator offers no TLS for.

### Clients to Strimzi Kafka, scale tier

SCRAM-SHA-512 over SASL_SSL on 9093 (`kafka.tls` in `profile-scale.yaml`), SecP384r1MLKEM1024 key exchange ([cnsa-standard.md](cnsa-standard.md#post-quantum-migration---the-path-to-full-cnsa-20)), verified against the internal CA, which the kafka chart copies into the app namespace and `user.password.extraAppNamespaces`.

### Clients to the single-tier broker

SASL_SSL on 9093 (`profile-single.yaml`), verified against the copied internal CA.

### Redpanda's other ports

On the single tier the Schema Registry (8081), HTTP Proxy (8082), admin API (9644) and internal RPC (33145) are on loopback.

A Redpanda cluster's brokers listen for all four on the pod network. The first three take a login, except for the admin API's metrics and readiness paths. RPC takes none.

`allow-redpanda-ingress` (`helm/charts/network-policies`) is those brokers' whole ingress. The DFE apps, the collector, Kafbat and the operator reach 9093. The operator reaches 9644 too and the brokers reach each other on 33145, 9093 and 9644. No pod reaches 8081 or 8082.

A NetworkPolicy only holds where the CNI enforces it. EKS does, through the `vpc-cni` add-on's `enableNetworkPolicy`, which DFE's cluster module sets. RKE2 does with Canal, its default. On any other cluster check yours, because without enforcement every pod in the cluster can reach RPC.

The admin API and RPC are plaintext ([recorded exceptions](cnsa-standard.md#recorded-exceptions)).

### KEDA's broker autoscaler to Strimzi Kafka

SASL_SSL on 9093, verified against the internal CA.

### Strimzi broker to broker

mTLS on 9091, RSA from Strimzi's CA ([#1340](https://github.com/hyperi-io/dfe-infra/issues/1340)).

### Kafbat to in-cluster Kafka

SASL_SSL on 9093, verified against the internal CA as a PEM truststore, from the shared kafka values. An external broker needs an explicit `kafka.clusters` list.

### Clients to a Redpanda cluster, scale tier

SASL_SSL on 9093, the headless Service's Kafka listener, verified against the internal CA the kafka chart copies into the app namespace.

### Kafka 9092

Closed. The single and scale tiers serve clients on 9093 alone and the single broker dials itself there too. A deployment that clears `kafka.tls.bootstrapServers` gets SCRAM-SHA-512 over SASL_PLAINTEXT: the single broker on 9092 alone, Strimzi on 9092 beside 9093.

The Redpanda cluster stays on 9093 and drops TLS there. Check the listener after clearing the key.

### Sender to Push listener, direct transport

The listeners are the loader's, the archiver's and the transforms'. The receiver and the transforms dial them.

TLS on 6000, verified against the internal CA. Each app serves a P-384 certificate and Reloader rolls the app when it renews. In the mesh profile the mesh listener serves its own certificate and the proxy verifies each pool's.

`inClusterTls.grpc: false` puts the hop back on plaintext. dfe-engine compiles each transform's `sink.endpoint` to match and the chart turns the profile's default to `http://`. An instance that names a loader of its own sets its own scheme.

### Vector agent or EdgeStream Hub to dfe-receiver

Plaintext gRPC on 6000, from a pod in the cluster or through the edge tunnel. No load balancer or gateway route publishes it.

### Edge gateway, dfe-ui and dfe-hyperdx to engine API

HTTPS on 8000, on `cnsa2`, verified against the internal CA. `inClusterTls.engine: false` puts it back on HTTP.

### Edge gateway to dfe-ui, Argo CD and receiver

Plain HTTP. `routes.<key>.backendTLS` adds a BackendTLSPolicy verified against `<backendService>-tls`.

### Edge gateway, dfe-engine and the collector to dfe-hyperdx

HTTPS on `cnsa2`, verified against the internal CA: the app on 8080 for the gateway, the API on 8000 for the engine and the collector's metrics scrape. dfe-hyperdx reads its certificate again every 30 seconds. `inClusterTls.hyperdx: false` puts both ports back on HTTP and its three probes need `httpGet.scheme: HTTP` with it.

Inside the pod, the app reaches the API over plain HTTP on 127.0.0.1:8001. OpAMP on 4320 is plain HTTP.

### Apps and DaemonSet to OTel collector

gRPC on 4317 is TLS 1.3, verified against the internal CA. The Rust apps, the DaemonSet, the provider-log collector and gnmic send there. The gateway rereads its certificate every five minutes. `inClusterTls.otlp: false` puts both OTLP ports back on plaintext and an endpoint a deployment names itself keeps its own scheme.

HTTP on 4318 serves the same certificate. dfe-engine, its hunt runner and keda shim, dfe-ui, dfe-hyperdx and culvert send there and verify it.

KEDA sends plain HTTP to 4321, which takes metrics and answers 404 to anything else. `dfe-otel-collector-gateway` (`helm/charts/otel-collector`) is the NetworkPolicy that admits KEDA's namespace alone to it, and every other port the gateway serves from anywhere. No value turns the policy off, but naming the collector's namespace in network-policies' `dataNamespaces` opens every port in it, 4321 too, to the app, data, operator and gateway namespaces. Where the CNI doesn't enforce NetworkPolicy, 4321 is open to every pod in the cluster.

### OTel collector to the kubelet

TLS on 10250 without verification (`insecure_skip_verify`). The kubeletstats receiver authenticates with its service account and doesn't verify the kubelet's serving certificate, which the node's own CA signs and the collector image doesn't trust. It runs when `clusterTelemetry.kubeletStats.enabled`.

### OTel collector to the data operators' metrics

An HTTPS scrape with a bearer token, without verification (`insecure_skip_verify: true`). The operator's serving certificate comes from its own cert-manager Issuer, which isn't in the collector's trust store. It runs when `clusterTelemetry.platformComponents.enabled`.

## The DocumentDB store

The DocumentDB store is dfe-hyperdx's state, in `cnpg`: the DocumentDB gateway on 10260 in front of PostgreSQL, in each instance pod. A ClusterIP Service follows the primary.

dfe-hyperdx's login holds readWriteAnyDatabase and clusterAdmin, so it reads and writes every database in the store, and dfe-hyperdx alone reads its copy.

dfe-hyperdx alone may open 10260, the instances alone open each other's 5432 and 8000 (the primary's isolation check polls each peer's instance manager), and CloudNativePG opens 8000 (`documentdbAccess`, `helm/charts/network-policies`).

The instance pods sit outside `data-ingress-policy` and take their whole ingress from `allow-documentdb-ingress`, so the gateway, collector and ClickHouse operator namespaces reach none of their ports.

PostgreSQL on 5432 serves the store's replicas over client-certificate TLS and its gateway over localhost. CloudNativePG's last pg_hba rule takes a SCRAM password from any address, so the chart takes the password off the superuser the operator creates with a published one (`helm/charts/documentdb/templates/documentdb.yaml`). That leaves dfe-hyperdx's login the one password role.

## Accepted risks

Each entry names the advisory or design, its package and component, and the decision with its revisit condition.

### GHSA-qxc2-j82w-r537: faker in the docs-site build

Package: `@faker-js/faker 5.5.3`. Component: the docs-site build, through docusaurus-plugin-openapi-docs and `postman-collection 5.3.1`. Decision: not reachable.

postman-collection fills its dynamic variables from faker while CI generates the API reference pages, from the engine's own OpenAPI spec. No user input reaches it and nothing ships in the deployed stack.

The fix is faker 10.x, and `postman-collection 5.3.1` calls faker 5's API, so it stays until postman-collection moves.

### GHSA-wp8c-jm64-5g84: parse5 in the docs-site build

Package: `parse5 7.3.0`. Component: the docs-site build, through `cheerio` and `hast-util-raw`. Decision: not reachable.

Two low surrogates in a row make parse5 throw, which would stop the build. It parses our own docs and the engine's OpenAPI spec in CI, no user input reaches it and nothing ships in the deployed stack.

The fix is parse5 8.1.1. `hast-util-raw 9.2.2` accepts it, but `cheerio 1.2.0` still needs parse5 7. Revisit when cheerio moves.

### GHSA-fqqw-8w82-9whr and seven more: html-minifier-terser in the docs-site build

Package: `html-minifier-terser 7.2.0` and `6.1.0`. Component: the docs-site build, through `@docusaurus/bundler` and `html-webpack-plugin`. Decision: not reachable.

The others are GHSA-8hjf-fpv2-qp3w, GHSA-8qm5-hj8f-2jcg, GHSA-rhj3-8v7v-9x9v, GHSA-w94h-pxwq-2r67, GHSA-xwg2-h89f-j6f4, GHSA-64vc-xmc6-68xc and GHSA-xj2w-hgmw-33h3. It minifies the pages CI renders from our own docs and the engine's OpenAPI spec. No visitor input reaches it and nothing ships in the deployed stack.

No release has a fix. Revisit when a fixed release ships, or if the site renders text from outside our repositories.

### GHSA-42h4-gpjh-8xhf and five more: domutils in the docs-site build

Package: `domutils`, every copy in `docs-site/package-lock.json`. Component: the docs-site build, through `cheerio`, `css-select` and `renderkid`. Decision: not reachable.

The others are GHSA-67qx-9g9r-35qr, GHSA-5pwf-qwq7-cwxj, GHSA-f3vc-4w2g-4762, GHSA-pvqx-4ghw-x6gp and GHSA-qx47-vpjg-465w. It runs only while CI builds the site from our own docs and the engine's OpenAPI spec. No visitor input reaches it and nothing ships in the deployed stack.

The fix is a new domutils major, which the latest cheerio doesn't accept. Revisit when cheerio moves.

### RUSTSEC-2024-0449: unsafe-libyaml in dfe-transform-vrl

Package: `unsafe-libyaml 0.2.11`. Component: dfe-transform-vrl, through `vrl 0.35`'s serde_yaml_ng. Decision: accepted.

It's an unmaintained notice, not a vulnerability, with no safe upgrade. `0.2.11` has no open memory-safety advisory: the one unsoundness advisory, RUSTSEC-2023-0075 (an unaligned write on 32-bit targets), was fixed in 0.2.10. No other Rust app's lock carries it.

dfe-transform-vrl registers `vrl::stdlib::all()` (`src/engine/compiler.rs`), which includes VRL's `parse_yaml`, a `serde_yaml_ng::from_slice` call, so a transform program that calls `parse_yaml` hands libyaml whatever the event carries. Only a transform author writes that call. Ingested data cannot add one.

Scanners are suppressed in dfe-transform-vrl's `deny.toml` and at the osv-scanner ignore in its `.hyperi-ci.yaml`. Revisit when vrl moves off serde_yaml_ng, or if a config path starts to accept YAML from an untrusted caller.

### Design: VRL functions a transform author can call

Package: `vrl 0.35`, with default-features off. Component: dfe-transform-vrl. Decision: accepted, narrowed.

The build enables `compiler`, `stdlib-base`, `enable_crypto_functions` and `enable_system_functions`. Whoever can write a transform can run any VRL function the build includes, against every event it reads.

The env and network functions (`get_env_var`, `http_request`, `dns_lookup`, `reverse_dns`) are not compiled in, so a transform cannot read the pod's environment or reach the network.

The compiler refuses the functions that read a file (`parse_proto`, `encode_proto`, `validate_json_schema`, `parse_etld`'s `psl` argument) and the decoders with no output limit (`decode_gzip`, `decode_zlib`, `decode_zstd`, `decode_lz4`, `decode_snappy`), as undefined functions (`src/engine/compiler.rs`, `REFUSED_FUNCTIONS`).

Only a user the engine authenticates and authorises for transform writes can author a program. Ingested data cannot. Revisit when a vrl upgrade adds a stdlib function that reads the host, or a bounded decoder lands.

### Design: fetcher credential references

Package: the `fetcher.config` credential fields. Component: dfe-fetcher and dfe-engine. Decision: accepted.

The fields take `vault:`, `bao:`, `openbao:`, `env:` or `file:` references. The engine checks only that a fetcher credential is a reference, and the fetcher resolves it with the pod's own privileges (`crates/fetcher/src/config/builtin.rs`, `credential()`). The source author also sets the host the credential is sent to.

So whoever holds `source:write` (dfe-engine roles `data_analyst` and `ingest_admin`) can reach any credential the fetcher pod can: the Kafka SASL credential in its environment, and every other source's credential. Where several orgs share one fetcher, that reach crosses the org fence.

Only a user the engine authenticates and authorises can write a source, and every source is committed to the deploy repo's git history. Ingested data cannot set one. Grant `source:write` only to people trusted with the fetcher's credentials.

Revisit if `source:write` goes to a role that should not hold platform credentials, or if one fetcher serves orgs that do not trust each other.

### Design: direct SQL under a group's ClickHouse user

Package: `POST /api/v1/queries/sql`. Component: dfe-engine and ClickHouse. Decision: accepted, narrowed.

A holder of `query:direct` (the dfe-engine role `admin`, and any custom role that names it) writes the statement ClickHouse parses and runs. It's off until `api.directSqlEnabled` is set.

The statement runs as the ClickHouse user of the caller's group, never the engine's. The tier role grants `SELECT` on the data database and sets `readonly=2`. A group held to one org also holds the tenant role and a pinned tenant setting, and a group with an unscoped role reads every org. Before each statement the engine checks the user's session for those roles, `readonly` and the pin.

The tier sets the memory, time and quota limits, and the engine stops reading at its own row and byte limits. An account of a customer org can't hold `query:direct`.

Revisit if a tier grants more than `SELECT`, if a customer org's account can hold `query:direct`, or on a ClickHouse advisory a `SELECT` reaches.

### Design: no rate limit inside the dfe-hyperdx API

Package: the dfe-hyperdx API routes. Component: dfe-hyperdx. Decision: accepted.

The routes are `packages/api/src/api-app.ts`, `routers/api/*`, `routers/external-api/*`, `mcp/*` and `dfe/routers/*` (CodeQL js/missing-rate-limiting). Every route checks the engine's token before it does any work.

The gateway rate-limits dfe-hyperdx's public route whenever `ui.public.hyperdx` publishes it (`ui.rate_limit`, on by default: a 6,000 a minute bucket the route's callers share and 1,200 a minute per client address, both per proxy replica). A limiter inside the fork would edit upstream Express files that every upstream merge has to carry.

Not covered: the internal listener (private hostname, over the VPN) and dfe-docker, whose oauth2-proxy has no limiter. Both reach dfe-hyperdx only after login.

Revisit if dfe-hyperdx takes a credential itself or stops checking the engine token per request.

### zod v3 array walk in dfe-hyperdx

Package: `zod 3.25.76`. Component: dfe-hyperdx. Decision: mitigated, not fixed.

Any signed-in member reaches the v3 array walk through `/dashboards`, `/saved-search` and `/pinned-filters` request bodies, and the MCP SDK runs zod's v4 core on the engine-only `/mcp`. dfe-hyperdx's `security/patches/0004` answers 413 to a JSON body past 2,000 array elements or 20,000 object members before any route validates it. No 3.x release carries the fix.

The 4.x copies in the repository are eslint, knip and Stryker tooling, not in the image. Scanners are suppressed with this reason in dfe-hyperdx's `osv-scanner.toml`. Revisit when a 3.x fix ships or the fork's routes move to zod 4.

### Design: webhook URL guard in dfe-hyperdx

Package: `packages/api/src/utils/validators.ts`. Component: dfe-hyperdx. Decision: not reachable in DFE.

The guard fails open on a host that does not parse and checks no resolved address, so a name resolving to a cluster address passes.

In DFE mode webhooks, the `/alerts` route, MCP and the external API are engine-only (`requireServicePrincipal`, `api-app.ts`), and the engine creates no webhooks. A member can still attach an alert to a dashboard tile, but it can notify only through a team webhook, so the guard is never reached. Revisit if webhooks open to users, or with DFE auth off.

### Design: operator Keeper policy trusts a label anywhere

Package: `clickhouse-operator`'s Keeper policy. Component: ClickHouse Keeper, cluster mode. Decision: accepted.

The operator's managed Keeper NetworkPolicy (`networkpolicy.go` in its controller package) matches its label in any namespace. The policy the `KeeperCluster` turns on admits any pod labelled `clickhouse.com/role: operator`, from any namespace, to 2181, 2281 and 9123. So whoever can create a pod in any namespace can send Keeper four-letter words and create znodes at its root.

The `KeeperCluster` holds the words to read-only ones (`clickhouse.keeper.fourLetterWords`), so `rcvr`, `rqld`, `ydld` and `csnp` are switched off, and znode creation at the root stays a denial-of-service route. They cannot read or write the znodes the servers create, which carry the servers' digest ACL.

`data-ingress-policy` leaves the keepers out, so pods in the namespaces it lists need an operator or server role label, and raft 9234 takes keepers alone. A labelled pod in a namespace that policy never listed reaches the client ports as well. Policies are additive, so dfe-infra cannot narrow the operator's policy.

Revisit when the operator scopes that peer to its own namespace, or if a deployment grants pod creation to anyone it does not trust with its data layer.

### Design: plaintext gRPC on the receiver's Vector listener

Package: the receiver's gRPC listener. Component: dfe-receiver. Decision: accepted.

A Vector agent and an EdgeStream Hub dial port 6000 with their own config, which would need the in-cluster CA before the listener could serve TLS. The tunnel encrypts the leg outside the cluster and the namespace's NetworkPolicy admits only the gateway, DFE and otel namespaces and the tunnel. Set `grpc.tls` on the receiver where the senders can take the CA.

### Design: receiver ingest in plaintext on the load balancer door

Package: the receiver's HTTP ingest listener. Component: dfe-receiver. Decision: accepted, narrowed.

On `door: loadbalancer` the receiver takes plain HTTP and that door is the internet edge, not an internal hop. Use `door: gateway`, or set `server.tls`, when senders cross a network you don't control. The chart's NOTES warn when neither is set.

### Design: a used Kerberos token on another receiver replica

Package: the receiver's Windows event listener, off by default. Component: dfe-receiver. Decision: accepted.

Each replica remembers the Kerberos tokens it has taken, and no replica sees another's memory. So a captured token works once at each other replica, a restarted one included, inside the allowed clock skew, 5 minutes by default.

Every token travels inside TLS, and Windows 11 takes post-quantum key exchange there by policy. Getting a token takes a TLS key log or a memory dump of the receiver. The holder can then send events as that one host.

Revisit when the replicas share that memory.

### Design: unsigned container images

Package: the DFE container images. Component: every DFE image. Decision: mitigated, not fixed.

The images carry no signature, the charts deploy by pinned digest so what runs is what we pinned, and we will sign them once a release workflow calls hyperi-ci's `sign-image`.

### Design: plaintext OTLP/HTTP to the collector

Package: the collector's OTLP/HTTP receiver on 4321. Component: KEDA and the OTel collector. Decision: accepted.

KEDA installs before the internal CA exists so it can't verify the collector. It sends its own scaler figures, with no records and no credential. The risk is very low to none on a cluster that enforces NetworkPolicy. On one that doesn't, any pod can send false metrics to 4321. We plan to encrypt it anyway, just in case.

### Design: connections and signatures below CNSA 2.0

Package: TLS key exchange, certificates and engine tokens. Component: each row below. Decision: accepted.

Someone who records a connection made on a classical key exchange can decrypt it later, once a quantum computer can break P-384. ML-KEM closes that. A classical signature is different: forging one takes that quantum computer while the certificate or token is still valid so nothing recorded today is at risk from it. The cause of each gap is in the [cryptographic standard](cnsa-standard.md#recorded-exceptions).

| Gap | What it exposes | Rating | Review by |
|---|---|---|---|
| Redpanda picks its own key-exchange groups | Every record on the bus, to someone who can capture traffic inside the cluster, when its build offers no ML-KEM group | Low | 2027-03-31 |
| Redpanda's RPC (33145) and admin API (9644) are plaintext, scale tier | Every record on the bus and the bootstrap superuser's login, to someone who can capture traffic inside the cluster | Low | 2027-03-31 |
| Browsers get X25519MLKEM768, not ML-KEM-1024 | Nothing by itself. It's post-quantum at NIST level 3 and CNSA 2.0 asks for level 5 | Low | 2027-06-30 |
| Syslog senders on GnuTLS are classical P-384 | The logs they send, to anyone on the path between the sender and the receiver | Medium | 2027-06-30 |
| Senders on a named TLS 1.2 exception | The same. No exception is on by default | Medium | 2027-06-30 |
| WireGuard clients on the VPN are classical Curve25519, with no pre-shared key | What they send through the tunnel, to anyone on the path | Medium | 2027-06-30 |
| S3, Azure Blob, managed brokers and identity providers choose their own groups | What DFE sends them, to someone who can capture traffic on the provider's network | Low | 2027-06-30 |
| Certificates and engine tokens are ECDSA P-384 | Nothing recorded today. Leaf certificates and tokens are short-lived and the internal CA is the long-lived key | Low | 2027-06-30 |

For a Medium row, use a sender that offers ML-KEM or send through the VPN's OpenVPN listener ([edge-vpn.md](deployment/edge-vpn.md)), which offers ML-KEM hybrids first. Revisit a row before its date when the project behind it ships the missing group or signature.
