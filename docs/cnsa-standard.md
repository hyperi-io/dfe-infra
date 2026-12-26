<!--
Project:   DFE (Data Fusion Engine) - product suite
File:      docs/cnsa-standard.md
Purpose:   DFE cryptographic standard at the deployment layer - transport,
           certificate and at-rest crypto. CNSA-aligned classical baseline
           with a hybrid post-quantum transport layer and a migration path
           to full CNSA 2.0.
Language:  Markdown
License:   see repository LICENSE
Copyright: HyperI / DFE contributors
-->

# DFE cryptographic standard

DFE targets the NSA Commercial National Security Algorithm (CNSA) family for the same reason the stack is built for big and scaled down: it is a lot easier to build sensibly secure up front than to shoehorn security into something that is not (cue your cyber security team here). National-security deployment is in scope. Algorithm choices favour strength and future proofing: crypto requirements rise year on year, so strong now means less remediation later.

DFE's symmetric and hash primitives are at CNSA 2.0 and so is its key exchange: every TLS connection offers ML-KEM-1024 first, except the Kafka brokers', whose Java has no such group and offers SecP384r1MLKEM1024. Its signatures are still the CNSA 1.0 classical suite, ECDSA P-384, because no certificate authority DFE deploys can issue ML-DSA-87 yet. So the accurate description is: **CNSA 2.0 for symmetric, hash and key exchange, CNSA 1.0 classical for signatures and a documented migration to ML-DSA-87**.

This document covers the deployment layer: transport (TLS), certificates, and data at rest. Application signing (the ES384 JWT) is covered by dfe-engine's `docs/auth-envoy-topology.md`.

## What "CNSA" means here

DFE's choice for each function, against both CNSA levels:

| Function | DFE | CNSA 1.0 | CNSA 2.0 | Status |
|---|---|---|---|---|
| Symmetric | AES-256-GCM | AES-256 | AES-256 | CNSA 2.0 |
| Hash | SHA-384 | SHA-384 | SHA-384 / 512 | CNSA 2.0 |
| Key establishment | ML-KEM-1024 first, then SecP384r1MLKEM1024, then ECDH P-384 | ECDH P-384 | ML-KEM-1024 | CNSA 2.0, classical P-384 for peers with no ML-KEM |
| Signatures (certs, JWT) | ECDSA / ES384 P-384 | ECDSA P-384 | ML-DSA-87 | CNSA 1.0 classical |
| Firmware signing | - | - | LMS / XMSS | not in scope |

The residual quantum exposure is the signature layer. Forge-later hits long-lived signing keys and roots, and short lifetimes plus crypto-agility hold it until ML-DSA is deployable. Harvest-now-decrypt-later hits the key exchange, and ML-KEM-1024 closes it for every peer that offers ML-KEM.

## Profile

Every TLS client and server built on scalo runs `cnsa2` by default, and so does every in-cluster hop with a scalo app at one end. `cnsa2-strict` is the IETF CNSA 2.0 TLS profile, with no classical fallback and no exceptions.

| Setting | `cnsa2` (default) | `cnsa2-strict` |
|---|---|---|
| TLS | 1.3 only | 1.3 only |
| Cipher suite | AES-256-GCM | AES-256-GCM |
| Key exchange, in order | ML-KEM-1024, SecP384r1MLKEM1024, P-384 | ML-KEM-1024 alone |
| Certificate signatures | ECDSA P-384 with SHA-384, ML-DSA-87 | ML-DSA-87 alone |

On `cnsa2` a peer with no ML-KEM still connects on P-384, and `tls_handshakes_total{key_exchange="classical"}` counts it. A peer that can't do TLS 1.3 or present a P-384 or ML-DSA-87 certificate is refused unless the connection carries a named exception. An exception can add TLS versions, ciphers, groups and signature schemes. It needs a reason, logs a line at startup and labels `tls_handshakes_total`. `cnsa2-strict` takes no exception. scalo-rs's [tls-profiles.md](https://github.com/hyperi-io/scalo-rs/blob/main/docs/tls-profiles.md) sets out how to write one.

`inClusterTls.profile` in `argocd/values/common.yaml` is `cnsa2`, and unset means `cnsa2` too. Any other name fails the render. `cnsa2-strict` fails because every in-cluster certificate is ECDSA P-384 (see cert-manager under [Recorded exceptions](#recorded-exceptions)). The old names `standard`, `strong`, `commercial`, `prod`, `devtest` and `highsec` are refused at render, and scalo's config load rejects them too.

Protocol versions, groups, suites and signature schemes live in the profile, not in each connection, so moving the profile moves every hop at once.

## Transport (TLS)

- Edge. The single Envoy front layer terminates TLS 1.3 only (`tls.edge.minVersion` and `ui.tls.min_version` are `"1.3"` in `helm/edge/gateway`). Envoy's BoringSSL fixes the TLS 1.3 suite set, so `TLS_AES_128_GCM_SHA256` and ChaCha20 are offered beside `TLS_AES_256_GCM_SHA384`. The key-exchange groups are ML-KEM-1024, X25519MLKEM768 and P-384, in that order (`tls.edge.ecdhCurves`). X25519MLKEM768 is a recorded exception, below. A classical client falls back to P-384.
- Edge and mesh to backends. Dialling a backend over TLS, the edge and mesh proxies offer ML-KEM-1024 and P-384 (`tls.backend.ecdhCurves`). Envoy's own default, X25519 and P-256, shares no group with a `cnsa2` backend. The BoringSSL in Envoy Gateway's proxy has no P-384 hybrid, so a `cnsa2` backend gets ML-KEM-1024 from Envoy, never SecP384r1MLKEM1024.
## Backing services

- Backing services, target. Every backing service speaks TLS with certificates from the internal certificate authority, and broker authentication is SCRAM-SHA-512 over TLS.
- Backing services as built. ClickHouse speaks TLS on 8443 and 9440 from the internal CA or `clickhouse.tls.issuerRef` and `clickhouse.tls.required` closes 8123 and 9000 to other pods. Keeper serves TLS on 2281 and its raft port 9234 stays plaintext.
- Kafka as built. Clients reach the brokers DFE deploys with SCRAM-SHA-512 over TLS on 9093. Managed brokers are SASL over TLS.
- ClickHouse key exchange. ClickHouse ignores its own `ecdhCurve` setting ([ClickHouse#136771](https://github.com/ClickHouse/ClickHouse/issues/136771)), so with TLS on the chart sets the `cnsa2` groups through `OPENSSL_CONF`: ML-KEM-1024, SecP384r1MLKEM1024 and P-384 on both TLS ports. Its outbound TLS gets the same groups. S3 and Azure Blob answer on P-384 and Google Cloud Storage on ML-KEM-1024. The [transport reference](threat-model-reference.md#in-cluster-transport) lists each hop.
- Kafka key exchange. Java leaves SecP384r1MLKEM1024 off until it's named so the chart names it ahead of P-384 on every Kafka broker and controller. Java has no ML-KEM-1024 group for TLS so a `cnsa2-strict` client can't connect on 9093.
## Outside the cluster

- Federation. Outbound connections to external OIDC identity providers use TLS and verify the provider's certificate, but negotiate whatever cipher and group the provider supports. CNSA ciphers aren't required there, so Google, Okta, Entra ID and ADFS all work.

Managed-service caveat: where a deployment fronts DFE with a managed load balancer or CDN (AWS ALB/CloudFront, Azure, GCP), TLS policy is a named bundle, not an a-la-carte suite. The closest policy usually admits AES-128 and P-256 as well. DFE's Envoy edge expresses the suite exactly, and a managed front can't. A deployment that uses one MUST pin the named policy and record its deltas from this standard. [AWS KMS](https://aws.amazon.com/about-aws/whats-new/2025/06/aws-kms-post-quantum-ml-dsa-digital-signatures) and [Google Cloud KMS](https://docs.cloud.google.com/kms/docs/release-notes) issue ML-DSA-87 signing keys. [Azure Key Vault](https://learn.microsoft.com/en-us/azure/key-vault/keys/about-keys) lists RSA, EC and AES keys only. The asymmetric layer stays classical because of the certificate issuer and the token verifiers, not the key store.

## Certificates and tokens

- Leaf and CA certificates: ECDSA on the P-384 curve (CNSA 1.0 classical), signed with SHA-384. This applies to the front-door wildcard certificate, the internal CA, and every in-cluster service certificate.
- Exception: Strimzi's inter-broker 9091, pod to pod in the kafka namespace. Strimzi 1.3 mints those leaves as RSA 2048 under any CA, and no DFE client dials it ([#1340](https://github.com/hyperi-io/dfe-infra/issues/1340)).
- Issuance: cert-manager issues in-cluster certificates from the P-384 internal CA. Public certificates come from the ACME issuer.
- Lifetime and agility: certificates are short-lived and auto-rotated. Pinning is deliberately avoided, so the signature algorithm can advance (P-384 first, ML-DSA-87 when deployable) without re-pinning clients. Short lifetimes are the forge-later mitigation until ML-DSA is available.
- JWTs: signed ES384 (ECDSA P-384 + SHA-384), which Envoy `jwt_authn`, PyJWT and Node `jose` all verify. It stays classical because Envoy `jwt_authn` can't verify ML-DSA (its JWKS parser takes no `AKP` key) and PyJWT has no ML-DSA in a release. An ML-DSA-87 signature is 4,627 bytes, far larger than a header or cookie budget allows.
- JWT enforcement: the accepted algorithm is allow-listed to ES384 alone, server-side, because the classic JWT breaks are `alg:none` and RS/HS confusion, not the curve. ECDSA signing uses RFC 6979 deterministic-k (or a vetted library), which prevents nonce reuse.

## Data at rest and hashing

- Secrets. Off AWS the engine keeps the secrets it mints as files on its volume, and slim and single deploy no secrets store at all. On AWS they sit in Secrets Manager under `<path>/engine/`, encrypted with the deployment key ([threat-model.md](threat-model.md#secrets-dfe-engine-mints)). Kubernetes Secrets get whatever encryption at rest the cluster applies.
- Signing keys. The ES384 signing private key is a PEM the engine mints into that same store. Nothing wraps it beyond the store's encryption. The OIDC session-cookie key (`api.jwt_secret`) is a Kubernetes Secret that an External Secrets Password generator writes once.
- Randomness. Key material and tokens come from a CSPRNG at 256-bit strength or above.
- Hashing. SHA-384 is the DFE hash standard (SHA-512 equally acceptable). Broker credentials use SCRAM-SHA-512 and passwords bcrypt. SHA-1 and MD5 are not used for any security purpose. A hash a downstream system mandates for non-security addressing (for example ClickHouse row identity) is kept apart from confidentiality and integrity.

## Post-quantum migration - the path to full CNSA 2.0

CNSA 2.0's asymmetric end-state is ML-KEM-1024 (FIPS 203) for key establishment and ML-DSA-87 (FIPS 204) for signatures.

- Key establishment (live). Every scalo connection and every in-cluster hop but the Kafka brokers' offers ML-KEM-1024 first, then the CNSA-pure hybrid SecP384r1MLKEM1024.
- Key establishment at the edge (live). The edge offers ML-KEM-1024 and X25519MLKEM768, because BoringSSL has no SecP384r1MLKEM1024. AWS-LC defines it so an Envoy build on AWS-LC is the route to the CNSA-pure hybrid at the edge. Recheck the group names Envoy accepts when the proxy image moves (older builds used `X25519Kyber768Draft00`).
- Signatures (roadmap). ES384 is in use across the chain. ML-DSA's JOSE binding is [RFC 9964](https://datatracker.ietf.org/doc/rfc9964/), and Node `jose` signs and verifies it. ML-DSA-87 replaces ES384 once Envoy `jwt_authn` and PyJWT verify it too. With `kid`-tagged keys and a config-driven `alg`, the change is a key rotation.

## Recorded exceptions

These hops sit below `cnsa2` until the named project or peer moves. Each is a decision on record. The ones inside the cluster come first.

- OpenTelemetry collector. `curve_preferences` can't name ML-KEM-1024 or SecP384r1MLKEM1024 ([opentelemetry-collector#14335](https://github.com/open-telemetry/opentelemetry-collector/issues/14335)), so DFE leaves it unset. `Go 1.26` then offers SecP384r1MLKEM1024 by default, which a `cnsa2` client accepts.
- Redpanda. Its TLS settings cover the minimum version and the cipher suites, with no key-exchange group setting, so the broker offers its build's defaults.
- Redpanda's RPC and admin API, scale tier. The brokers replicate over plaintext RPC on 33145 and the operator logs in to the admin API on 9644 over HTTP. Redpanda has a TLS setting for each. Neither can be turned on one broker at a time in a running cluster so DFE leaves both off.
- cert-manager. The release DFE pins can't issue ML-DSA certificates, so every in-cluster certificate is ECDSA P-384. cert-manager 1.22 adds ML-DSA private keys for the SelfSigned and CA issuers as an alpha, behind the off-by-default `MLDSAPrivateKeys` gate ([release notes](https://github.com/cert-manager/cert-manager/releases/tag/v1.22.0)). The CA issuer is the one the internal CA uses, so that is the route to ML-DSA-87 in-cluster certificates.
- Kubernetes API server. The platform issues its certificate, RSA 2048 on EKS and ECDSA P-256 on RKE2, and `cnsa2` verifies neither. `engineTls.exceptions.kubernetes` adds the `public_pki` signatures to dfe-engine's connection by default. It stays on TLS 1.3 with the `cnsa2` cipher and groups, and still verifies the certificate against the cluster CA.

## Exceptions for browsers, senders and outside services

- Public edge, X25519MLKEM768. Chrome and Firefox offer no other post-quantum hybrid, and neither offers ML-KEM-1024. Without it a browser reaching the console lands on classical P-384. Its post-quantum half is ML-KEM-768 (NIST level 3) and its classical half is X25519, so it's below `cnsa2` and above classical.
- GnuTLS syslog shippers. GnuTLS offers SecP384r1MLKEM1024 from 3.8.9, and only when built with leancrypto or liboqs. Ubuntu 26.04's 3.8.12 build has neither, so rsyslog over GnuTLS connects to the receiver on P-384.
- WireGuard. Its handshake is Curve25519 with no post-quantum option but a pre-shared key and culvert issues none. The VPN's OpenVPN listeners offer SecP384r1MLKEM1024 first.
- TLS 1.2 senders. Windows Server 2016 and 2019 and RHEL 7 have no TLS 1.3, so they reach the receiver's ingest listeners only through a named TLS 1.2 exception on that listener.
- Public certificate authorities. S3, Google Cloud Storage, the GitHub API and ClickHouse Cloud serve RSA or ECDSA P-256 chains, which `cnsa2` doesn't verify. A connection to one carries a named signature exception.

No CI policy gate checks this standard yet. The floors, curves and cipher list are chart values, so a reviewer checks them in the gateway and cert-manager values a deployment sets.

## References

- [NSA CNSA 1.0 (Suite B successor)](https://media.defense.gov/2021/Sep/27/2002862527/-1/-1/0/CNSS%20WORKSHEET.PDF) and [NSA CNSA 2.0 FAQ](https://media.defense.gov/2022/Sep/07/2003071836/-1/-1/0/CSI_CNSA_2.0_FAQ_.PDF)
- dfe-engine `docs/auth-envoy-topology.md` - the ES384 JWT signing side.
- FIPS 203 (ML-KEM), FIPS 204 (ML-DSA), FIPS 197 (AES), FIPS 180-4 (SHA-2), RFC 10024 (hybrid groups), RFC 9964 (ML-DSA for JOSE).
