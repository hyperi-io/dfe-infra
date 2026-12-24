# dfe-infra documentation

Start here to deploy, test and secure the DFE suite with dfe-infra. It covers the architecture, the deployment guides under `deployment/`, the validation cycles and the threat model.

> **Coming from Splunk or Elastic?** DFE does several things differently on purpose. Read [coming from Splunk or Elastic](../docs-site/content-root/coming-from.md) first, or [coming from a lakehouse](../docs-site/content-root/coming-from-lakehouse.md).

## Decide whether DFE fits

- [Why DFE](why-dfe.md)
- [Use cases](use-cases.md)
- [Design principles](design-principles.md)
- [DFE architecture](architecture.md)

## Deploy and configure

- [Deploying DFE with dfe-infra](deployment/README.md)
- [The ingest edge](ingest-edge.md)
- [Edge exposure and authentication](edge-auth.md)
- [Edge exposure and authentication -- cloud specifics](edge-auth-cloud.md)
- [Trusting the DFE certificate](deploy-tls-trust.md)
- [Autoscaling: the two layers and the per-target fork](autoscaling.md)
- [Argo CD](argo-cd.md)
- [Observability](observability/README.md)

## Work with the data

- [Apache NiFi](apache-nifi.md)
- [ClickHouse identity](clickhouse-identity.md)
- [ClickHouse native JSON type](clickhouse-json-type.md)

## Secure it

- [DFE exposure model](threat-model.md)
- [DFE exposure model reference](threat-model-reference.md)
- [DFE cryptographic standard](cnsa-standard.md)
- [TLS profile](tls-profile.md)
- [It's always DNS](its-always-dns.md)
- [...and if it's not DNS, it's PKI](and-if-its-not-dns-its-pki.md)

## Test a stack

- [The validation cycle: create -> test e2e -> destroy](testing-cycle.md)
- [Cycle stages, one by one](testing-cycle-stages-reference.md)
- [The attended acceptance cycle](acceptance-cycle.md)
- [Verification tiers -- T0 / T1 / T2](verification-tiers.md)
- [Cloud cycles](cloud-cycle.md)
- [The post-deploy source tests (`acceptance --suite source`)](source-suite.md)
- [Source suite cases](source-suite-reference.md)
- [EdgeStream Hub acceptance (`acceptance --suite edgestream`)](edgestream-suite.md)
- [Auth testing -- where the identities come from](auth-testing.md)
- [Readiness and failure evidence](failure-evidence.md)

## Release it

- [Release rounds](release-rounds.md)
- [Cutting a stack version](cutting-a-stack.md)
- [Hotfix stacks and recorded gates](stack-release-gates.md)
- [Release + deploy helpers](deploy-helpers.md)
- [Keeping shared facts current](ci-maintenance-design.md)
- [The DFE suite graph](suite-graph.md)
- [DFE stack components - render class map](stack-components.md)
