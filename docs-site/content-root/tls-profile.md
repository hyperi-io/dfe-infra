---
sidebar_label: TLS profile
---

# TLS profile

Every TLS connection a DFE app makes or takes runs the `cnsa2` profile by default: TLS 1.3, AES-256-GCM, ML-KEM-1024 key exchange first, and P-384 or ML-DSA-87 certificates. `cnsa2-high` is the opt-in that offers ML-KEM-1024 alone, with no classical fallback. We took CNSA 2.0 as the baseline because cryptanalysis keeps finding weaknesses in the algorithms it drops, not because a quantum computer is near.

On `cnsa2` a peer with no ML-KEM still connects, on a classical P-384 key exchange, and a server counts it in `tls_handshakes_total{key_exchange="classical"}`. On `cnsa2-high` a peer that can't do ML-KEM-1024 on its own is refused, hybrids included. Each row below comes from the supplier's own documentation or a probe, checked on 4 December 2026. Rows we couldn't confirm from a primary source are left out.

| Connects post-quantum | Connects classical | Needs a named exception |
|---|---|---|
| Go 1.26+, OpenSSL 3.5+ (RHEL 10.1+, Ubuntu 26.04, Debian 13), ClickHouse 25.11+ | OpenSSL before 3.5 (RHEL 8, Ubuntu 22.04 and 24.04, Debian 12), Windows Server 2022 | TLS 1.2 only: Windows 10, Server 2016 and 2019, RHEL 7. RSA or P-256 chains: S3, Google Cloud Storage, the GitHub API, ClickHouse Cloud |

The browser-facing edge is the one hop that offers X25519MLKEM768, because Chrome and Firefox offer no other post-quantum group. [The DFE cryptographic standard](dfe-infra/cnsa-standard.md#recorded-exceptions) lists every exception and why it's there, and scalo-rs's [tls-profiles.md](https://github.com/hyperi-io/scalo-rs/blob/main/docs/tls-profiles.md) sets out how to write one.

The cost is small. We ran scalo-rs's `benches/tls_profiles.rs` on a 12th Gen Intel i7-1255U with AES-NI, idle, on 5 December 2026: rustls 0.23.48 on aws-lc-rs, one performance core, the median of 2,000 full handshakes. A handshake costs the server 137 us and the client 453 us, because the client verifies two signatures to the server's one. That's about 0.14 of a core for 1,000 new connections a second, and 4,510 bytes on the wire. Bulk AES-256-GCM ran at 1.90 GiB/s.

Inside the cluster, `inClusterTls.profile` is `cnsa2`, or `cnsa2-high` where ClickHouse doesn't use S3 or Azure Blob, which refuse ML-KEM-1024 alone. Any other name fails the render. Turn on the hops you want (`grpc`, `engine`, `hyperdx`), and each takes a certificate from `inClusterTls.issuerRef` or the internal CA. [The threat model](dfe-infra/threat-model.md#in-cluster-transport) lists every hop and what it speaks today.
