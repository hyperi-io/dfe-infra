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

DFE took the NSA Commercial National Security Algorithm (CNSA) family as its crypto baseline early in the 2.2 line. CNSA 2.0 groups the standards in one place, and cryptanalysis keeps finding weaknesses in the algorithms it drops. The choice doesn't rest on a forecast of practical quantum computers. National-security deployment is in scope, and algorithm choices favour strength over reach where the two conflict.

This document covers the deployment layer: transport (TLS), certificates and data at rest. Application signing (the ES384 JWT) is covered by dfe-engine's `docs/auth-envoy-topology.md`. The exposure of each gap, and the date it was assessed, is in the [post-quantum risks](threat-model.md#post-quantum-risks) table. This page lists no gaps.

## What "CNSA" means here

| Function | DFE | CNSA 1.0 | CNSA 2.0 | Status |
|---|---|---|---|---|
| Symmetric | AES-256-GCM | AES-256 | AES-256 | CNSA 2.0 |
| Hash | SHA-384 | SHA-384 | SHA-384 / 512 | CNSA 2.0 |
| Key establishment | ML-KEM hybrids first, P-384 or P-256 as the counted fallback (`standard`). ML-KEM-1024 (`cnsa2`, `cnsa2-strict`) | ECDH P-384 | ML-KEM-1024 | Hybrid post-quantum in transit |
| Signatures (certs, JWT) | ECDSA / ES384 P-384 | ECDSA P-384 | ML-DSA-87 | CNSA 1.0 classical |
| Firmware signing | n/a | - | LMS / XMSS | not in scope |

Two quantum risks apply. Harvest-now-decrypt-later hits the key exchange, which the hybrid groups cover on every connection where the peer has ML-KEM. Forge-later hits long-lived signing keys and roots, which short certificate lifetimes and crypto-agility cover until ML-DSA is deployable.

## Profiles

Every TLS client and server in the DFE Rust apps takes its protocol versions, cipher suites, key-exchange groups and signature schemes from a named profile in scalo-rs. A connection never builds its own list. scalo-rs's `docs/tls-profiles.md` is the reference for the profiles. This page records how DFE uses them.

| | `standard` (default) | `cnsa2` | `cnsa2-strict` |
|---|---|---|---|
| TLS | 1.3, and 1.2 where `allow_tls12` is on (the receiver's ingest listeners by default) | 1.3 only | 1.3 only |
| TLS 1.3 suite | AES-256-GCM | AES-256-GCM | AES-256-GCM |
| TLS 1.2 suites | ECDHE-ECDSA and ECDHE-RSA with AES-256-GCM | none | none |
| Groups, in order | X25519MLKEM768, SecP256r1MLKEM768, ML-KEM-1024, P-384, P-256 | ML-KEM-1024, SecP384r1MLKEM1024, P-384 | ML-KEM-1024 |
| Signatures verified | ECDSA P-256, P-384 and P-521, RSA-PSS and RSA PKCS#1, ML-DSA-44, -65 and -87 | ECDSA P-384 with SHA-384, ML-DSA-87 | ML-DSA-87 |
| `allow_tls12` | true on the receiver's ingest listeners, false everywhere else | refused | no setting |

- `standard` is FIPS-clean: every algorithm in it is FIPS-approvable, so it is the same profile in every build. A peer without ML-KEM falls back to P-384 or P-256, and `tls_handshakes_total{key_exchange="classical"}` counts each one.
- `cnsa2` suits peers that hold P-384 certificates. `cnsa2-strict` has no classical group or signature, so it agrees only with a peer that has an ML-DSA-87 certificate chain. cert-manager has no ML-DSA-87 CA, so `cnsa2-strict` isn't deployable in DFE yet.
- FIPS 140-3 is a build mode, not a profile. No current build is the validated AWS-LC FIPS 4.0.0 module, and `profile: fips` fails at config load.
- `strong`, `commercial`, `prod` and `devtest` load as `standard` with one warning. `highsec` loads as `cnsa2`. Any other name fails config load.
- The receiver's ingest listeners take TLS 1.2 senders on `standard`. Each TLS 1.2 handshake counts in `tls_tls12_handshakes_total{role, profile}`, and each sender's address is logged once an hour. `tls.profiles.standard.allow_tls12: false` makes them TLS 1.3 only. Every connection a DFE app dials stays TLS 1.3 only unless that key is `true`.

### What each profile costs

Measured with scalo-rs's `benches/tls_profiles.rs` on a 12th Gen Intel i7-1255U (AES-NI), idle, on 5 December 2026, with rustls 0.23.48 on aws-lc-rs, pinned to one performance core. Medians of 2,000 full TLS 1.3 handshakes, no resumption, server and client CPU timed apart.

| Profile | Key exchange and chain | Server CPU | Client CPU | Bytes on the wire |
|---|---|---|---|---|
| `standard` | X25519MLKEM768, P-384 chain | 162 us | 473 us | 3,733 |
| `cnsa2` | ML-KEM-1024, P-384 chain | 137 us | 453 us | 4,510 |
| `cnsa2-strict` | ML-KEM-1024, ML-DSA-87 chain | 242 us | 264 us | 23,094 |

- 1,000 new connections a second cost the server about 0.16, 0.14 and 0.24 of a core, in table order.
- With an ECDSA chain the client verifies two signatures to the server's one. ML-DSA-87 signing takes about 270 us on the server.
- AES-256-GCM ran at 1.90 GiB/s on one core, AES-128-GCM at 2.13 GiB/s and ChaCha20-Poly1305 at 0.87 GiB/s.
- scalo-rs's `docs/tls-profiles.md` "What it costs" holds the per-group rows and is the record when the two disagree.

### Where the profile is set

- A Rust app names a profile on each connection, and sets per-profile options such as `allow_tls12` once under `tls.profiles`.
- For in-cluster hops, `inClusterTls.profile` in `argocd/values/common.yaml` names the profile. It takes `standard`, `cnsa2` or `cnsa2-strict`, and the dfe-extras chart fails the render on any other value. `inClusterTls.enabled` is on. Each hop has its own switch (`grpc`, `engine`, `hyperdx`), all off by default, and a hop with no CA to sign it stays plain. [threat-model.md](threat-model.md#in-cluster-transport) lists each hop.
- The edge gateway is Envoy, set by chart values, not by a scalo profile. The next section gives its values.

## Transport (TLS)

- Edge. The single Envoy front layer terminates TLS 1.3 only (`tls.edge.minVersion` and `maxVersion` are `"1.3"`, and `ui.tls.min_version` is `"1.3"`). Quote the value: an unquoted `1.3` parses as a float and the chart rejects it. The key-exchange groups are ML-KEM-1024, X25519MLKEM768 and P-384, in that order (`tls.edge.ecdhCurves`). At TLS 1.3 Envoy's BoringSSL fixes the suite set and ignores `tls.edge.ciphers`, so `TLS_AES_128_GCM_SHA256` and ChaCha20 are offered beside `TLS_AES_256_GCM_SHA384`. A client with ML-KEM gets post-quantum key agreement and a classical client gets P-384.
- In-cluster hops. Each hop that has its `inClusterTls` switch on and a CA runs TLS on a certificate from `inClusterTls.issuerRef` or the internal CA, at the profile in `inClusterTls.profile`.
- Backing services. ClickHouse speaks TLS where the deployment has a CA (the edge module on, or `clickhouse.tls.issuerRef`), with 8123 and 9000 still open beside it (`clickhouse.tls.required: false`). The brokers DFE deploys in the cluster authenticate with SCRAM-SHA-512 over a plaintext listener (`kafka.securityProtocol: SASL_PLAINTEXT`), and Keeper has no TLS. Managed brokers are SASL over TLS.
- OTLP. Apps and the DaemonSet send OTLP to the collector in plaintext. The exporters in scalo-rs get TLS in its next crypto release, and the OTLP hop moves to TLS when DFE takes that release.
- Federation. Outbound connections to external OIDC identity providers use TLS and verify the provider's certificate, but negotiate whatever cipher and group the provider supports. The federation leg doesn't require CNSA ciphers, so interoperability with Google, Okta, Entra ID and ADFS is preserved.

Where a deployment fronts DFE with a managed load balancer or CDN (AWS ALB/CloudFront, Azure, GCP), TLS policy is a named bundle, not an a-la-carte suite. The closest policy usually admits AES-128 and P-256 as well. A deployment that uses one MUST pin the specific named policy and record the deltas from this standard. Cloud KMS offers ECC P-384 for signing and mTLS and no ML-KEM or ML-DSA keys yet, which is part of why the asymmetric layer stays classical.

## Certificates

- Leaf and CA certificates: ECDSA on the P-384 curve (CNSA 1.0 classical), signed with SHA-384. This applies to the front-door wildcard certificate, the internal CA, and every in-cluster service certificate.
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

- Key establishment (live). The edge offers ML-KEM-1024 first, then the hybrid X25519MLKEM768 that Chrome, Firefox, Go 1.24+ and OpenSSL 3.5+ send by default. The Rust apps' `standard` profile leads with the same hybrids. X25519MLKEM768's post-quantum strength is ML-KEM-768 (NIST level 3), below CNSA 2.0's ML-KEM-1024, and its classical half is X25519, not a NIST curve. `cnsa2` lists ML-KEM-1024 first, then SecP384r1MLKEM1024 (P-384 and ML-KEM-1024), which Go 1.26 offers by default.
- Signatures (roadmap). ES384 is in use across the chain. ML-DSA-87 replaces it once its JOSE binding standardises, the verifiers support it and cert-manager can issue from an ML-DSA-87 CA. `cnsa2-strict` is the profile that needs that CA.
- Why `cnsa2-strict` isn't the default. It has the lowest total for both sides together but the highest server cost, and it connects only to a peer holding an ML-DSA-87 chain. ClickHouse, Kafka, Envoy, the OpenTelemetry collector, the console, browsers and customers' senders hold none, and strict has no fallback, so each of those hops would fail. It costs 23 KB a handshake against 3.7 KB, which matters only with frequent new connections. The first place it fits is a gRPC hop between two DFE Rust apps, once an ML-DSA-87 CA can issue their certificates. Every other hop stays on `standard` or `cnsa2` until those peers support ML-DSA-87.

The floors, groups and algorithms on this page move up as the libraries, verifiers and managed services mature.

No CI policy gate checks this standard yet. The floors, curves and cipher list are chart values, so a reviewer checks them in the gateway and cert-manager values a deployment sets.

## References

- [NSA CNSA 1.0 (Suite B successor)](https://media.defense.gov/2021/Sep/27/2002862527/-1/-1/0/CNSS%20WORKSHEET.PDF) and [NSA CNSA 2.0 FAQ](https://media.defense.gov/2022/Sep/07/2003071836/-1/-1/0/CSI_CNSA_2.0_FAQ_.PDF)
- dfe-engine `docs/auth-envoy-topology.md` - the ES384 JWT signing side.
- scalo-rs `docs/tls-profiles.md` - the profile reference and the compatibility table.
- FIPS 203 (ML-KEM), FIPS 204 (ML-DSA), FIPS 197 (AES), FIPS 180-4 (SHA-2), `draft-ietf-tls-ecdhe-mlkem` (hybrid groups).
