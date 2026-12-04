---
sidebar_label: TLS profiles
---

# TLS profiles

DFE took CNSA 2.0 as its crypto baseline early in 2.2. It's a good grouping of standards, and cryptanalysis keeps finding weaknesses in the algorithms it drops. We didn't do it because practical quantum computing is near. This page is the tidy-up of that baseline: three named TLS profiles, one default, and a plain list of who can connect to each.

## Pick a profile

| Profile | Use it when | Needs |
|---|---|---|
| `standard` (default) | Most deployments. TLS 1.3, AES-256-GCM, post-quantum key exchange first, and a counted fallback to P-384 or P-256 for peers without ML-KEM | Nothing extra |
| `cnsa2` | Your peers hold P-384 certificates and you want CNSA 2.0's ML-KEM-1024 first | Peers with P-384 or ML-DSA-87 certificates |
| `cnsa2-strict` | National-security deployments. ML-KEM-1024 and ML-DSA-87 only, no classical fallback | An ML-DSA-87 certificate authority. cert-manager has none yet, so this one isn't deployable today |

FIPS is a build mode, not a profile. No current build is the validated module, so `profile: fips` fails at config load.

The profiles keep a few older names working. `strong`, `commercial`, `prod` and `devtest` load as `standard` with one warning, and `highsec` loads as `cnsa2`. Any other name fails config load.

## TLS 1.2 is a per-site opt-in

Receivers ship with TLS 1.2 off. If a sender can't speak TLS 1.3, set `tls.profiles.standard.allow_tls12: true` for the site. Every TLS 1.2 handshake then logs a warning and counts in `tls_tls12_handshakes_total`, so you can watch the old senders disappear.

## Who can connect

Each row comes from the supplier's own documentation or a probe, checked on 4 December 2026. Rows we couldn't confirm from a primary source are left out.

| Profile | Can't connect until `allow_tls12` is set | Connects, classical key exchange | Connects, post-quantum |
|---|---|---|---|
| `standard` | Windows 10, Server 2016 and 2019 (Schannel has no TLS 1.3). RHEL 7. Browsers before Chrome 70, Firefox 63, Edge 79 and Safari 14, and IE 11. registry.npmjs.org | OpenSSL before 3.5: RHEL 8, Ubuntu 22.04 and 24.04, Debian 12. Windows 11 and Server 2025 unless `Enable-TlsEccCurve` is run. Windows Server 2022 has TLS 1.3 and no ML-KEM | Firefox desktop 132+, iOS, iPadOS and macOS 26, Go 1.24+, OpenSSL 3.5+ (RHEL 10.1+, Ubuntu 26.04, Debian 13), ClickHouse 25.11+ |
| `cnsa2` | Peers with no P-384 or ML-DSA-87 certificate, and TLS 1.2-only peers | P-384 peers with no ML-KEM | Go 1.26+, which offers SecP384r1MLKEM1024 by default |
| `cnsa2-strict` | Any peer without an ML-DSA-87 chain, P-384 peers included | None | A scalo-rs app on any profile that holds an ML-DSA-87 chain |

A peer without ML-KEM still connects on `standard` and `cnsa2`, with a classical key exchange. The risk table in the [threat model](dfe-infra/threat-model.md#post-quantum-risks) rates each of those gaps. The ratings assume DFE's reference deployment, so assess your own environment and data lifetimes.

## What it costs

We measured scalo-rs's `benches/tls_profiles.rs` on a 12th Gen Intel i7-1255U with AES-NI, idle, on 4 December 2026. Each handshake is client and server in one thread, full TLS 1.3, no resumption, a two-certificate chain on ECDSA P-384. A server alone costs about half.

| Key exchange | Both ends, median | Bytes on the wire |
|---|---|---|
| X25519MLKEM768 | 537 us | 3,727 |
| ML-KEM-1024 | 593 us | 4,529 |
| X25519 | 574 us | 1,455 |
| P-384 | 868 us | 1,585 |

- ML-KEM adds no time you can measure. It adds bytes: about 2 KB for the hybrid and 3 KB for ML-KEM-1024.
- The P-384 certificate costs more than the key exchange. On X25519MLKEM768 a P-256 chain took 316 us against 629 us for P-384.
- 1,000 new connections a second on `standard` took about 0.27 of a core on the server.

## What runs on TLS inside the cluster

Set `inClusterTls.profile` to a profile name and turn on the hops you want (`grpc`, `engine`, `hyperdx`). Each hop takes a certificate from `inClusterTls.issuerRef`, or from the internal CA. The edge is Envoy, with TLS 1.3 only and ML-KEM-1024 offered first. [The threat model](dfe-infra/threat-model.md#in-cluster-transport) lists every hop and what it speaks today. OTLP to the collector is plaintext until scalo-rs adds TLS to its OTLP exporters, and that fix is in progress.

For the algorithm-by-algorithm detail, read [the DFE cryptographic standard](dfe-infra/cnsa-standard.md).
