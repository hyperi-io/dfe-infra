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

DFE's symmetric and hash primitives are at CNSA 2.0. Its asymmetric primitives (key establishment and signatures) are the CNSA 1.0 classical suite (the Suite B successor), which is what CNSA 2.0 is migrating away from. So the accurate description is: **a CNSA 1.0-aligned classical baseline, with AES-256/SHA-384 meeting CNSA 2.0, a hybrid post-quantum key-exchange layer enabled on the wire, and a documented migration to full CNSA 2.0 (ML-KEM-1024, ML-DSA-87)**.

This document covers the deployment layer: transport (TLS), certificates, and data at rest. Application signing (the ES384 JWT) is covered by dfe-engine's `docs/auth-envoy-topology.md`.

## What "CNSA" means here

| Function | DFE | CNSA 1.0 | CNSA 2.0 | Status |
|---|---|---|---|---|
| Symmetric | AES-256-GCM | AES-256 | AES-256 | **CNSA 2.0** |
| Hash | SHA-384 | SHA-384 | SHA-384 / 512 | **CNSA 2.0** |
| Key establishment | ECDH P-384 **+ hybrid ML-KEM on the wire** | ECDH P-384 | ML-KEM-1024 | CNSA 1.0 classical, hybrid PQC in transit |
| Signatures (certs, JWT) | ECDSA / ES384 P-384 | ECDSA P-384 | ML-DSA-87 | CNSA 1.0 classical |
| Firmware signing | n/a | - | LMS / XMSS | not in scope |

The residual quantum exposure is the asymmetric layer. There are two risks. Harvest-now-decrypt-later hits the key exchange, and the hybrid ML-KEM transport layer below mitigates it. Forge-later hits long-lived signing keys and roots, and short lifetimes plus crypto-agility mitigate it until ML-DSA is deployable.

## Profiles

`prod` and `highsec` are target postures, not a switch. The stack has no profile key. The gateway ships the `prod` floor (`tls.edge.minVersion: "1.2"` and `ui.tls.min_version: "1.2"` in `helm/edge/gateway`), and a deployment that needs TLS 1.3 alone sets both to `"1.3"` in its gateway overlay. Quote it: an unquoted `1.2` parses as a float and the chart rejects it.

| Layer | `prod` (default, commercial-safe) | `highsec` (national-security) |
|---|---|---|
| TLS floor | 1.2 minimum, 1.3 preferred | 1.3 only |
| Symmetric | AES-256-GCM | AES-256-GCM |
| Hashing | SHA-384 | SHA-384 / SHA-512 |
| Certificates / signatures | ECDSA P-384, SHA-384 | ECDSA P-384 -> ML-DSA-87 |
| Key establishment | ECDHE P-384 + hybrid ML-KEM where offered | hybrid ML-KEM required, ML-KEM-1024 target |
| SSH | Ed25519, ML-KEM hybrid KEX | Ed25519, ML-KEM hybrid KEX |

`prod` is what the gateway ships. Its TLS 1.2 floor is deliberate. TLS 1.3 is universal in modern browsers, but 1.3-*only* breaks a long tail of enterprise middleboxes and legacy API clients. So `prod` needs 1.2 as a floor (removing SSLv3/TLS 1.0/1.1) with 1.3 preferred, and holds AES-256-GCM at the 1.2 layer via an explicit cipher list. `highsec` raises the floor to TLS 1.3-only. Both offer hybrid post-quantum key exchange where the peer supports it.

Protocol floors, curves, cipher policy and signing algorithms are configuration, not code, so raising a profile or adopting a PQC primitive is a config change.

## Transport (TLS)

- Edge. The single Envoy front layer terminates TLS (1.2 floor in `prod`, 1.3-only in `highsec`). At TLS 1.2 it offers `ECDHE-ECDSA-AES256-GCM-SHA384` and `ECDHE-RSA-AES256-GCM-SHA384` alone (`tls.edge.ciphers`). At TLS 1.3 Envoy's BoringSSL fixes the suite set and ignores the list, so `TLS_AES_128_GCM_SHA256` and ChaCha20 are offered beside `TLS_AES_256_GCM_SHA384`. The key-exchange groups are ML-KEM-1024, X25519MLKEM768 and P-384, in that order (`tls.edge.ecdhCurves`). A classical client falls back to P-384.
- Edge and mesh to backends. Dialling a backend over TLS, the edge and mesh proxies offer ML-KEM-1024 and P-384 (`tls.backend.ecdhCurves`). Envoy's own default, X25519 and P-256, shares no group with a `cnsa2` backend. BoringSSL has no P-384 hybrid, so a `cnsa2` backend gets ML-KEM-1024 from Envoy, never SecP384r1MLKEM1024.
- Backing services, target. Every backing service speaks TLS with certificates from the internal certificate authority, and broker authentication is SCRAM-SHA-512 over TLS.
- Backing services as built. ClickHouse speaks TLS on 8443 and 9440 from the internal CA or `clickhouse.tls.issuerRef`, and `clickhouse.tls.required` closes 8123 and 9000 to other pods. Keeper serves TLS on 2281, and its raft port 9234 stays plaintext. Clients reach the brokers DFE deploys with SCRAM-SHA-512 over TLS on 9093, with plaintext 9092 still bound beside it. Managed brokers are SASL over TLS.
- ClickHouse key exchange. ClickHouse ignores its own `ecdhCurve` setting ([ClickHouse#136771](https://github.com/ClickHouse/ClickHouse/issues/136771)), so under `cnsa2` the chart sets the groups through `OPENSSL_CONF`: ML-KEM-1024, SecP384r1MLKEM1024 and P-384 on both TLS ports. Its outbound TLS gets the same groups. S3 and Azure Blob answer on P-384 and Google Cloud Storage on ML-KEM-1024. `cnsa2-strict` leaves ML-KEM-1024 alone, which S3 and Azure Blob refuse, so the chart rejects it with object storage. [threat-model.md](threat-model.md#in-cluster-transport) lists each hop.
- Federation. Outbound connections to external OIDC identity providers use TLS and verify the provider's certificate, but negotiate whatever cipher and group the provider supports. CNSA ciphers aren't required there, so Google, Okta, Entra ID and ADFS all work.

Managed-service caveat: where a deployment fronts DFE with a managed load balancer or CDN (AWS ALB/CloudFront, Azure, GCP), TLS policy is a named bundle, not an a-la-carte suite. The closest policy usually admits AES-128 and P-256 as well. DFE's Envoy edge expresses the suite exactly, and a managed front can't. A deployment that uses one MUST pin the named policy and record its deltas from this standard. Cloud KMS offers ECC P-384 for signing/mTLS but no ML-KEM/ML-DSA keys yet, which is part of why the asymmetric layer stays classical.

## Certificates

- Leaf and CA certificates: ECDSA on the P-384 curve (CNSA 1.0 classical), signed with SHA-384. This applies to the front-door wildcard certificate, the internal CA, and every in-cluster service certificate.
- Exception: Strimzi's inter-broker 9091, pod to pod in the kafka namespace. Strimzi 1.2 mints those leaves as RSA 2048 under any CA, and no DFE client dials it ([#1340](https://github.com/hyperi-io/dfe-infra/issues/1340)).
- Issuance: cert-manager issues in-cluster certificates from the P-384 internal CA. Public certificates come from the ACME issuer.
- Lifetime and agility: certificates are short-lived and auto-rotated. Pinning is deliberately avoided, so the signature algorithm can advance (P-384 first, ML-DSA-87 when deployable) without re-pinning clients. Short lifetimes are the forge-later mitigation until ML-DSA is available.

## Data at rest

- Secrets. Off AWS the engine keeps the secrets it mints as files on its volume, and slim and single deploy no secrets store at all. On AWS they sit in Secrets Manager under `<path>/engine/`, encrypted with the deployment key ([threat-model.md](threat-model.md#secrets-dfe-engine-mints)). Kubernetes Secrets get whatever encryption at rest the cluster applies.
- Signing keys. The ES384 signing private key is a PEM the engine mints into that same store. Nothing wraps it beyond the store's encryption. The OIDC session-cookie key (`api.jwt_secret`) is a Kubernetes Secret that an External Secrets Password generator writes once.
- Randomness. Key material and tokens come from a CSPRNG at 256-bit strength or above.

## Hashing

SHA-384 is the DFE hash standard (SHA-512 equally acceptable). Broker credential hashing uses SCRAM-SHA-512. Password verification uses a work-hard KDF (bcrypt). SHA-1 and MD5 are not used for any security purpose. Where a downstream system mandates a specific hash for non-security addressing (for example ClickHouse row identity), that use is isolated from confidentiality and integrity.

## Tokens (JWT)

The JWT signature is ES384 (ECDSA P-384 + SHA-384). It stays classical because ML-DSA in JOSE is still draft-stage with thin library support, and an ML-DSA signature is far larger than a header/cookie budget allows. ES384 is verifiable across the whole chain (Envoy `jwt_authn`, PyJWT, Node `jose`). Two enforcement rules matter more than the curve:

- The accepted algorithm is allow-listed to ES384 alone, server-side. The classic JWT breaks are `alg:none` and RS/HS confusion, not the curve.
- ECDSA signing uses RFC 6979 deterministic-k (or a vetted library). That prevents nonce reuse.

## Post-quantum migration - the path to full CNSA 2.0

CNSA 2.0's asymmetric end-state is ML-KEM-1024 (FIPS 203) for key establishment and ML-DSA-87 (FIPS 204) for signatures.

- Key establishment (live). DFE offers ML-KEM-1024 and the hybrid X25519MLKEM768 group at the edge. It ships in mainstream TLS stacks (Chrome, Firefox, OpenSSL 3.5, Go 1.24, BoringSSL/aws-lc-rs) and gives harvest-now-decrypt-later protection with no custom code. Two caveats. Its post-quantum strength is ML-KEM-768 (NIST level 3), below CNSA 2.0's ML-KEM-1024. And its classical half is X25519, not a NIST curve. The CNSA-pure hybrid is SecP384r1MLKEM1024 (P-384 + ML-KEM-1024), which is specified but has far thinner deployment. X25519MLKEM768 is enabled because it interoperates widely, and SecP384r1MLKEM1024 becomes the preferred group once BoringSSL and Envoy support it. The key-exchange group is a config value, so that's a one-line change. The group name Envoy accepts depends on the build (older builds used `X25519Kyber768Draft00`), so recheck it when the proxy image moves.
- Signatures (roadmap). ES384 is in use across the chain. ML-DSA-87 replaces it once its JOSE binding standardises and the verifiers (Envoy, server and browser libraries) support it. With `kid`-tagged keys and a config-driven `alg`, the change is a key rotation.

Four upstream limits hold hops below `cnsa2` or `cnsa2-strict` until those projects move:

- OpenTelemetry collector. `curve_preferences` can't name ML-KEM-1024 or SecP384r1MLKEM1024 ([opentelemetry-collector#14335](https://github.com/open-telemetry/opentelemetry-collector/issues/14335)), so DFE leaves it unset. Go 1.26 then offers SecP384r1MLKEM1024 by default, which a `cnsa2` client accepts. A `cnsa2-strict` client, ML-KEM-1024 alone, gets no common group.
- Redpanda. Its TLS settings cover the minimum version and the cipher suites, with no key-exchange group setting, so the broker offers its build's defaults.
- cert-manager. It can't issue ML-DSA certificates. v1.22.0-alpha.0 adds a design for ML-DSA keys ([cert-manager#9436](https://github.com/cert-manager/cert-manager/pull/9436)), not the support. Until it ships, no in-cluster server can present the ML-DSA-87 certificate `cnsa2-strict` needs.
- GnuTLS syslog shippers. GnuTLS offers SecP384r1MLKEM1024 from 3.8.9, and only when built with leancrypto or liboqs. Ubuntu 26.04's 3.8.12 build has neither, so rsyslog over GnuTLS is classical there, and the receiver's syslog ingest default stays `standard`.

The state of commercial and open-source crypto is reviewed periodically against the full CNSA 2.0 target, and the floors, groups and algorithms on this page move up as the libraries, verifiers and managed services mature.

No CI policy gate checks this standard yet. The floors, curves and cipher list are chart values, so a reviewer checks them in the gateway and cert-manager values a deployment sets.

## References

- [NSA CNSA 1.0 (Suite B successor)](https://media.defense.gov/2021/Sep/27/2002862527/-1/-1/0/CNSS%20WORKSHEET.PDF) and [NSA CNSA 2.0 FAQ](https://media.defense.gov/2022/Sep/07/2003071836/-1/-1/0/CSI_CNSA_2.0_FAQ_.PDF)
- dfe-engine `docs/auth-envoy-topology.md` - the ES384 JWT signing side.
- FIPS 203 (ML-KEM), FIPS 204 (ML-DSA), FIPS 197 (AES), FIPS 180-4 (SHA-2), `draft-ietf-tls-ecdhe-mlkem` (hybrid groups).
