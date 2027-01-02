# Shared values

`argocd/values/common.yaml` and its helpers hold the facts that more than one chart reads. The files point here and say little else, so this page is the reasoning behind the keys that aren't obvious from the key. The merge order is in [README.md](README.md#tiers-and-the-values-cascade).

## Shared facts

`common.yaml` defines every fact that more than one chart reads: hostnames, the telemetry destination, admin groups, the exposure dial, network ranges and the ClickHouse and Kafka endpoints. Defining one anywhere else is config sprawl, and pins live in `versions.yaml`.

- `hostnames` names each surface `{hostname}.{domain}` by role, not by product. `dfe` serves dfe-ui at `/` and the engine API at `/api/v1`. `receiver` is read with `exposure.groups.ingest.door: gateway`. `vpn` is culvert's server certificate CN.
- `global.registry` is written by bootstrap from `DFE_REGISTRY` onto the `dfe.hyperi.io/registry` cluster-secret annotation, and the layer 2 appsets pass it back as a parameter.
- `adminGroups` are the OIDC groups that administer the ops surfaces. The gateway admits exactly these to every infra route with an edge policy, and Kafbat grants them its admin role unless an overlay names one. Argo CD gives them `role:admin`. An empty list fails to render.
- `exposure` holds the product defaults, where an empty allow list means no fence. Each cloud flavour file (`edge-aws.yaml`, `edge-azure.yaml`, `edge-gcp.yaml`) has an internet-facing gateway, so there an empty list rejects every address and admin is off. `edge-onprem.yaml` keeps the product defaults. Each field is documented in `helm/edge/gateway/values.yaml`, and the doors in [edge.md](edge.md) and [ingest-edge.md](../ingest-edge.md). `deny` reaches the gateway routes, not the receiver's load balancer. `admin.tools` is the canonical admin list, one key per class-infra gateway route. `selfRanges` is written from the cluster secret, never by hand.
- `operatorNamespaces` drives network-policies' data-namespace ingress and the collector's operator scrapes. A name that matches no namespace fails silently, because a `namespaceSelector` on a missing namespace selects no pod. The names must match the destinations in `argocd/appsets/layer-scale.yaml` and `layer1-addons.yaml`.
- `nodeScheduling` and `nodeSelector` plus `tolerations` are one placement under two key sets, the second being what the scalo-service thin charts read. A file must set them equal.
- `waitForEngine.image` is the busybox every `wait-for-engine` init container runs on. A cluster that pulls through its own registry changes `repository` here, once, for every app.
- `ingestBearer` and `alertDestinations` name Secrets that dfe-engine writes into, while it keeps what it mints on a volume no receiver or hunt-runner pod can mount. dfe-extras renders each empty beside the engine with a Role granting the engine get and update on it alone.
- `api.docsEnabled` is `"true"`, `"false"` or empty. Empty serves Swagger UI and ReDoc in development environments (dev, development, local, test, ci). Both pages load scripts from a public CDN into the engine's origin.
- `api.mcpEnabled` is `false` by default. `true` turns on dfe-engine's read-only MCP server and routes `/mcp` to the `api` exposure group, never on the public hostname. With `jwtAuthn.enabled` the edge takes only tokens from your identity provider, so an API key can't reach it there.
- `api.directSqlEnabled` is `false` by default. `true` lets a role with `query:direct` send its own SQL, run read only as that role's group in ClickHouse.

## Telemetry

`telemetry.mode` picks where every app sends its OTLP:

| Mode | Where it goes |
|---|---|
| `hyperdx` (default) | the stack's collector gateway |
| `receiver` | the dfe-receiver ingest path |
| `external` | `externalEndpoint` |
| `prometheus` | nowhere, with `/metrics` and scrape annotations |

In the default mode the collector gateway writes ClickHouse's otel tables itself, so monitoring doesn't depend on the receiver or loader.

An empty `hyperdxEndpoint` derives `{project}-otel-collector-gateway` in `telemetry.collectorNamespace` (`otel` unless set) on 4317 and the network policies admit the collector from that namespace. An empty `receiverEndpoint` derives the receiver's OTLP/gRPC listener, which it binds while `config.otlp.enabled` is true.

`apps/_common.yaml` resolves the endpoint. `otel.endpoint` overrides the resolved endpoint and needs a scheme (`https://host:4317`), because it is exported as written. dfe-engine, culvert, dfe-ui and dfe-hyperdx export over HTTP so set theirs in each app's own values file, on the HTTP port. An endpoint that names the stack's own collector gets the in-cluster CA and has to be `https://`, or the render fails. That collector serves plain HTTP only where `inClusterTls.enabled` or `inClusterTls.otlp` is off, or there is no CA to sign with. Any other endpoint is verified against the system's roots.

`otel.ingress` is OTLP ingest from outside the cluster on `otel.{domain}`. It is off by default, and a deployment turns it on in `infra/common.yaml`. The gateway renders the route and the collector the bearer-token receiver behind it. There is no unauthenticated mode: with `auth.remoteKey` empty both charts fail to render.

Every service boots with an opt-out release check, described under [version pins](README.md#version-pins). App pods have no internet egress, so each app's own check is off and the engine makes it. The engine chart's `DFE_ENGINE_STACK_APP_VERSIONS` carries every app's version from `versions.yaml`, and the engine checks each app its deploy repo deploys, with the version a `pins.yaml` override names where there is one. Set `versionCheck` fleet-wide in the deploy repo's `infra/common.yaml`. `enabled: false` is the full opt-out for an air gap and stops the engine's checks for the apps too.

## Kafka and ClickHouse endpoints

- `kafka.bootstrapServers` defaults to the single tier's broker Service, and `profile-scale.yaml` overrides it because the cluster tier's operator-owned broker is named differently.
- On `single` and `scale` every app, dfe-engine and the collector's `kafka_metrics` scrape dial `kafka.tls`: the broker's 9093, verified against the internal CA. A managed broker is dialled at `kafka.bootstrapServers` over `SASL_SSL`, and one whose deployment clears `kafka.tls` there over `SASL_PLAINTEXT` ([which ports that opens](kafka/README.md#kafka-providers)). The SASL mechanism derives from `kafka.provider` (`dfe-common.kafkaSaslMechanism`) so there is no `sasl:` block.
- `user.password.extraAppNamespaces` is read by the kafka chart, which projects the SCRAM credential into those namespaces, and `kafka.tls.caSecretName` with it where the TLS listener is on. The collector's `kafka_metrics` receiver authenticates as the same user, so `otel` belongs there, or the gateway pod can't resolve `dfe-kafka-user` and never starts. The default list holds `otel` and `kafka`, Kafbat's namespace.
- `clickhouse.host` defaults to the single-mode Service. Cluster mode names the operator's headless Service, and external mode takes the supplied endpoint. `nativePort` serves native-protocol clients such as the otel collector, and dfe-loader uses HTTP.
- `clickhouse.user: default` is the admin account dfe-engine uses to create every other user, and the one credential the deploy layer owns. Its name and Secret match clickhouse-cluster's `users.admin`. It is `default` because the ClickHouse operator can password that account alone from a Secret, and docker and single mode start with it.
- `clickhouse.serviceUsers` are each app's user. dfe-extras mints the password into a Secret beside the engine, the engine creates the user, and the app connects with it ([clickhouse-identity.md](../clickhouse-identity.md)).

## ClickHouse TLS

`clickhouse.tls` is HTTPS between the apps and ClickHouse. clickhouse-cluster serves it, and dfe-engine, dfe-loader and HyperDX dial it from this one block. Each applies one rule: on when `enabled` and there is a CA to sign with, meaning an `issuerRef` or the internal CA the internal-ca chart deploys on every cluster.

- `required: true` closes 8123, 9000 and Keeper's 2181 wherever TLS is on. Single mode keeps 8123 and 9000 on loopback, and a deployment with no CA stays on them.
- There is no `verify` key. Every client verifies the server certificate, and dfe-engine, dfe-loader and the otel collector fail to render with `clickhouse.tls.verify` set (dfe-engine also with `clickhouse.verify`).
- `issuerRef` is an explicit issuer (estate PKI, AWS Private CA, a corporate CA), set in the deploy repo's `infra/common.yaml`. It must sign for in-cluster Service names, which public ACME can't. Empty signs with the internal CA.
- `internalCA.present` is `true` here because every cluster runs the internal-ca chart. A chart rendered outside the stack defaults it to `false` and serves HTTP. A deployment that sets it `false` with no `inClusterTls.issuerRef` also sets `httpGet.scheme: HTTP` on dfe-hyperdx's three probes, or the render fails and names them.
- `ca` is where a client reads the signing CA in the client's namespace. A corporate bundle goes in `configMapName`, and both empty trusts the image's system roots.

## Engine TLS exceptions

The engine dials its peers on cnsa2. `engineTls.exceptions` names a peer whose chain cnsa2 rejects, with a `name`, a `reason` and any of `versions`, `ciphers`, `groups` and `signatures`. `secretsException` is the same for OpenBao. The chain is the peer owner's, so the deploy repo's `infra/common.yaml` sets these.

`kubernetes` is set by default, because the platform issues the API server's certificate and cnsa2 takes only an ECDSA P-384 one. Without it the engine can't create an ingest token, because it keeps the receiver's copy in a Kubernetes Secret. A cluster with a P-384 API server certificate can set `kubernetes: null`. On a managed Kafka provider the layer 2 appset sets `kafka` itself, beside any peer the deploy repo names.

## Network ranges

`networkModel` holds the ranges the CNI and kube-proxy hand out, as the cluster was installed. A deployment on different ranges changes them here. network-policies carves them out of every internet allow so a pod that may reach the internet can't reach pod or service space with it. The baseline's 443 and 6443, for the API server, have no such limit. culvert pushes the service range as the route a tunnel client may take. A cloud root writes its own onto the cluster secret and the layer 2 appsets lay them over these. With no root to name it, bootstrap reads the service range off a cluster on Kubernetes 1.33 or later.

AWS carves out the link-local range and nothing else. Pods take VPC addresses from the private subnets that MSK brokers and PrivateLink endpoints share, so carving the pod range cuts every in-VPC backend off its clients. The service range stays, because the VPC CNI policy agent turns an `except` into a deny over every other rule on the pod and cuts off kube-dns (aws/aws-network-policy-agent#326).

`vpn.clientCIDR` is the CGNAT range (RFC 6598) reserved for tunnel clients and never for pods or services ([edge-vpn.md](edge-vpn.md)).

## Mesh pool balancer

`mesh.enabled` puts a Gateway API listener in front of every pool so a sender doesn't pin itself to one pod ([the mesh tier](composition.md#the-mesh-tier)). Only the mesh profile turns it on, because brokered tiers balance through the consumer group.

- The mesh Gateway is a second one, because the edge Gateway terminates TLS for browsers under OIDC policies and the mesh carries gRPC between pods on certificates from the in-cluster CA. Its one listener has no hostname, because each pool's route has its own, and accepts GRPCRoute alone. Its proxy is ClusterIP, because a LoadBalancer would put a public address in front of the data plane. It runs `mesh.proxy.replicas` replicas because every record crosses it.
- `mesh.loadBalancer.type` is round robin, because every push is one unary RPC of about one batch. `mesh.keepalive` is an HTTP/2 PING on both sides of the proxy, because one connection carries every request and a silently dead one (a conntrack expiry, a node dropping out) has to be found by PING and not the next batch.
- `gateway.className` names the implementation. `dfe-envoy` is the in-cluster Envoy Gateway the deployment runs at its edge, and a cloud's Gateway API class swaps in where the class name is the whole difference.
- `gateway.namespace` is where the Gateway and its proxy pods live, and the namespace half of every pool's mesh hostname, because each pool alias is a Service there that selects those pods. `proxySelector` uses Envoy Gateway's ownership labels, and another implementation supplies its equivalents.
- `routePolicy` is each pool's Envoy Gateway BackendTrafficPolicy (`dfe-common.poolListener`). Another implementation sets `enabled: false` and brings an equivalent.
- `requestTimeout` stays at or above the sender's send deadline, because the next stage holds a request until its ack is released and a shorter timeout cuts a request the sender still waits on.
- `retry` fires on connect-failure and resource-exhausted, the two failures where no pod took the request. The trigger list is fixed in the helper, because widening it re-delivers batches.
- `outlier` is passive detection. Envoy maps a gRPC unavailable to 503, so a pod that answers it `consecutive5xxErrors` times running leaves the rotation, with at most `maxEjectionPercent` of the pool out. Resource-exhausted maps to 429 and ejects nothing.
