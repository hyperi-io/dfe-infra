# Trusting the DFE certificate

One of two CAs signs the gateway's `*.<domain>` certificate, chosen per deployment, and the modes ask different things of a developer box. One command says which is live, and the readiness gate and access summary print it too:

```bash
python3 scripts/dfe-ops ca --status --kubeconfig .tmp/dfe.kubeconfig
```

Release and deploy helpers around this one live in [deploy-helpers.md](deploy-helpers.md).

## Self-signed mode (the product default)

`tls.issuerName: dfe-internal-ca`. cert-manager mints a `CN=dfe-internal-ca` root (ECDSA P-384, ten years) and its ClusterIssuer signs the edge wildcard. There's no DNS-01 and no external credential, and it works on a split-horizon name public ACME can't validate. A browser warns, and the dfe-hyperdx iframe fails outright because it can't show the interstitial. Trust the root once:

```bash
python3 scripts/dfe-ops ca             # the PEM plus the install lines
python3 scripts/dfe-ops ca --install   # writes the file, does the non-root half
```

`--install` writes `.tmp/dfe-internal-ca.crt` and branches on `platform.system()`. On Linux it adds the certificate to the Chromium-family NSS store at `~/.pki/nssdb` (Brave and Chrome read that, not the system store, and it needs `libnss3-tools`) and prints `sudo cp <file> /usr/local/share/ca-certificates/` plus `sudo update-ca-certificates`. On macOS Chrome and Safari read the system keychain, so nothing runs without root and the one line printed is `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain <file>`. Plain `dfe-ops ca` prints both.

## Persisting the root across a rebuild

With `tls.internalCA.persist.enabled` on, the root persists across a rebuild, so that trust is a one-off. The internal-ca chart pushes the minted root to the deployment's secret store once (`PushSecret`, `updatePolicy: IfNotExists`) and restores it before cert-manager can mint (`ExternalSecret`, `refreshPolicy: CreatedOnce`). bootstrap.sh renders that same pair ahead of Argo, so the restore is ordered before the Certificate rather than racing it. The root is reused and the leaf lifetimes rotate.

Four settings control it:

- `tls.internalCA.persist.enabled`, in the deploy repo's `infra/common.yaml`, read by the internal-ca and gateway charts. It's off by default, because an ExternalSecret against a store the deployment doesn't have is Degraded forever, which fails the Argo sync of a working deploy. Turn it on where there's a store.
- `tls.internalCA.persist.secretStoreName`, in the same file, is the store both halves use (default `dfe-secret-store`). Empty renders neither.
- `DFE_CA_PERSIST`, in the bootstrap environment, decides whether bootstrap pre-applies the restore. It defaults on when `DFE_VAULT_SECRET_ID` is set.
- `DFE_CA_RESTORE_TIMEOUT`, in the bootstrap environment, is the seconds to wait for the restore (default 60). A first bootstrap times out by design.

### The store

The root is one entry, `<project>/<env>/pki/internal-ca-tls`, holding the whole cert-manager Secret (`tls.crt`, `tls.key`, `ca.crt`). ESO checks `IfNotExists` once per entry and writes an entry in one call, so the cert and key land together or not at all. The restore reads that entry alone and writes nothing unless it holds both the cert and the key.

On AWS Secrets Manager the external-secrets role can create, write, tag and describe secrets under `<project>/<env>/pki/` and nowhere else (`terraform/modules/secrets/aws-sm`). ESO creates the root under the account's `aws/secretsmanager` key, not the deployment key, so it outlives the key a teardown schedules for deletion. The CA secrets have the cloud root's governance tag set, run tags included (`DFE_RESOURCE_TAGS`). Surviving a teardown holds for a persistent deployment. On an ephemeral AWS deployment `dfe-ops teardown --with-terraform` force-deletes the root once `tofu destroy` succeeds, read from the root's `pushed_secrets_prefix` output, so the next run mints a fresh one.

On a first bootstrap the restore ExternalSecret is `Ready=False` until the PushSecret stores the root. `CreatedOnce` then reads it once, writes it back, and stops. `bootstrap/smoke-test.sh` doesn't count a `CreatedOnce` ExternalSecret whose Secret exists.

## Estate-PKI mode (`tls.vault`)

In an estate that runs a PKI, point the edge issuer at it and every client trusts the certificate from the start. There's nothing to install and no root to persist. Set it in the deploy repo's overlay (`infra/envoy-gateway-config.yaml`), never in a tracked dfe-infra values file:

```yaml
tls:
  issuerName: dfe-estate-pki
  vault:
    server: https://vault.example.com:8200
    path: pki_tls/sign/<role>          # the sign role the AppRole policy grants
    caBundle: <base64 PEM chain that verifies the server's own TLS>
    appRole:
      roleId: <the cert-manager AppRole role_id>
```

Bootstrap seeds the AppRole SecretID from `DFE_CERTMANAGER_SECRET_ID` into Secret `cert-manager-approle` (key `secretId`), namespace `cert-manager`. The sign role must allow the deployment's wildcard and match `tls.privateKey` (ECDSA P-384 by default). `tls.acme.email` and `tls.vault.server` are exclusive, and the chart fails the render on both.

Three notes on the values:

- `issuerName` must NOT be `tls.internalCA.issuerName`. That name belongs to the internal mesh CA's ClusterIssuer, and `dfe-ops ca --status` reads the wildcard's `issuerRef` against it to decide the mode.
- `caBundle` is the chain that verifies the PKI SERVER's HTTPS, not the CA the PKI issues from. Take it off the handshake with `openssl s_client -connect <host>:<port> -showcerts`, keep every certificate after the leaf, and base64 the concatenation onto one line.
- Nothing needs deleting to flip an existing deployment. The gateway-shim owns the `dfe-wildcard-tls` Certificate, so changing `tls.issuerName` rewrites its `issuerRef` and cert-manager re-issues in place. The leaf's later `notBefore` shows it went round again.

Vault signs from the CSR's SANs, so the leaf has an empty subject and a critical `subjectAltName`. That's correct, not a truncated certificate.

## In-cluster ClickHouse

A deployment that has a CA runs its in-cluster hops over TLS with verification on. One without stays on plain HTTP. For ClickHouse that's one block, `clickhouse.tls` in `argocd/values/common.yaml`, which the server chart and every client chart read and apply by one rule, the dfe-common library's `dfe-common.clickhouseTls`: `enabled` and a CA to sign with. Nothing is installed on a developer box, because pods alone verify this certificate.

- The certificate comes from `dfe-internal-ca`, which the internal-ca chart deploys on every cluster, edge module or not. `clickhouse.tls.internalCA.present` is `true` in `argocd/values/common.yaml`, and only a chart rendered outside the stack leaves it at its `false` default.
- `clickhouse.tls.issuerRef` names another cert-manager issuer (an estate PKI, AWS Private CA or corporate CA) in the deploy repo's `infra/common.yaml`, in place of the internal CA. It has to sign for in-cluster Service names such as `dfe-clickhouse-clickhouse-headless.clickhouse.svc.cluster.local`. Public ACME can't, and a Vault sign role has to allow those names and their `*.` form.
- dfe-docker Compose has no CA and stays on HTTP.
- clickhouse-cluster issues `dfe-clickhouse-tls` and serves HTTPS on 8443 and native TLS on 9440. `clickhouse.tls.required` closes 8123 and 9000, which single mode keeps on loopback. A renewal lands in the same Secret, which both modes mount as a directory.
- Cluster mode adds `dfe-keeper-tls` for Keeper's 2281, verified against the CA in `dfe-clickhouse-tls`.
- That Secret holds `tls.key`, so it's read inside the clickhouse namespace alone, by a namespaced SecretStore that copies `ca.crt` into `dfe-clickhouse-tls-ca`. That Secret of the CA alone is copied into the app namespace, as `dfe-clickhouse-ca`, through a ClusterSecretStore with conditions that admit the namespaces it copies into and no others.
- dfe-engine reads the CA as `DFE_ENGINE_CLICKHOUSE_CA_CERT`, dfe-hyperdx through a `NODE_EXTRA_CA_CERTS` bundle its init container joins with the in-cluster CA, and dfe-loader as `clickhouse.tls.ca_paths`, trusted beside the system store.
- An external ClickHouse sets `clickhouse.tls.port` and `ca` for the server being dialled: `ca.configMapName` for a corporate CA bundle the deployment supplies, both `ca` names empty for a public certificate. No client can skip verification. dfe-loader turns TLS on for port 8443 or 9440 or a `clickhouse.cloud` host alone, so its chart rejects anything else.
