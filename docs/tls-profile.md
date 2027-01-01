---
sidebar_label: TLS profile
---

# TLS profile

Every TLS connection a DFE app makes or takes runs the `cnsa2` profile by default: TLS 1.3, AES-256-GCM, ML-KEM-1024 key exchange first, and P-384 or ML-DSA-87 certificates. `cnsa2-strict` is the IETF CNSA 2.0 TLS profile: ML-KEM-1024 alone and ML-DSA-87 certificates alone. We took CNSA 2.0 as the baseline because cryptanalysis keeps finding weaknesses in the algorithms it drops, not because a quantum computer is near.

On `cnsa2` a peer with no ML-KEM still connects, on a classical P-384 key exchange, and a server counts it in `tls_handshakes_total{key_exchange="classical"}`. On `cnsa2-strict` a peer that can't do ML-KEM-1024 on its own or present an ML-DSA-87 certificate is refused. Each entry comes from the supplier's documentation or a probe, and unconfirmed entries are left out.

Peers connect post-quantum, connect classical or need a named exception:

- Connects post-quantum: `Go 1.26` and later, OpenSSL 3.5 and later (RHEL 10.1 and later, Ubuntu 26.04, Debian 13), ClickHouse 25.11 and later.
- Connects classical: OpenSSL before 3.5 (RHEL 8, Ubuntu 22.04 and 24.04, Debian 12) and Windows Server 2022.
- Needs an exception, because it speaks TLS 1.2 alone: Windows 10, Windows Server 2016 and 2019, RHEL 7.
- Needs an exception, because it serves an RSA or P-256 chain: S3, Google Cloud Storage, the GitHub API and ClickHouse Cloud.

The browser-facing edge is the one hop that offers X25519MLKEM768, because Chrome and Firefox offer no other post-quantum group. Every exception, and why it's there, is listed under [recorded exceptions](cnsa-standard.md#recorded-exceptions) in the cryptographic standard. To write one, see scalo-rs's [TLS profiles](https://github.com/hyperi-io/scalo-rs/blob/main/docs/tls-profiles.md).

The cost is small. scalo-rs's `benches/tls_profiles.rs` ([what it costs](https://github.com/hyperi-io/scalo-rs/blob/main/docs/tls-profiles.md#what-it-costs)) measures it with rustls on aws-lc-rs, on one performance core of an x86 laptop CPU with AES-NI, as the median of 2,000 full handshakes. A handshake costs the server 137 us and the client 453 us, because the client verifies two signatures to the server's one. That's about 0.14 of a core for 1,000 new connections a second, and 4,510 bytes on the wire. Bulk AES-256-GCM ran at 1.90 GiB/s.

## Inside the cluster

A hop with a scalo app at one end uses `cnsa2`, unless it's one of [the plain ones](threat-model.md#in-cluster-transport). `cnsa2-strict` fails the render because cert-manager issues no ML-DSA-87 certificates. ClickHouse offers `cnsa2`'s key-exchange groups and dfe-hyperdx's 8080 and 8000 serve the profile. dfe-hyperdx's connections out, Kafbat, KEDA, Keeper and the DocumentDB store run what their TLS libraries agree.

The `inClusterTls` hops take a certificate from `inClusterTls.issuerRef` or the internal CA. All four (`engine`, `grpc`, `hyperdx`, `otlp`) are on by default. The gateway's other backends, dfe-hyperdx's OpAMP 4320, KEDA's metrics to the collector on 4321 and Keeper's raft 9234 are plain.

Strimzi, Redpanda and the collector's key exchange are [recorded exceptions](cnsa-standard.md#recorded-exceptions). Every hop is listed in the [threat model reference](threat-model-reference.md#in-cluster-transport).
