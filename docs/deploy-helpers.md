# Release + deploy helpers

Two scripts take a DFE app from a pushed branch to a digest-pinned deploy on a target k8s cluster. A raw `git push`, `gh` or `kubectl` prompts for permission on each call, which stalls an unattended run. Both scripts wrap those calls inside one `python3` process, so they are scoped wrappers around operations that would otherwise prompt.

## scripts/dfe-release.py -- scoped GHCR release driver

`--repo` is checked against a fixed allowlist of hyperi-io DFE app repos (dfe-engine, dfe-ui, dfe-hyperdx, and the six Rust fleet apps: dfe-receiver, dfe-loader, dfe-archiver, dfe-fetcher, dfe-transform-vrl, dfe-transform-vector). It can't touch another org, delete a repo, or change settings.

The subcommands:

- `open --repo <r> --head <branch> --title <t> --body-file <f>` creates the PR for a pushed branch and prints the PR number. It is idempotent: it prints the existing PR if one is open. `--base` defaults to `main`.
- `merge --repo <r> --pr <n> [--admin] [--delete-branch]` merges to main with `--merge`, preserving the typed feat and fix commits so semantic-release sees them. `--admin` bypasses required checks on an authorised run.
- `merge ... --publish [--subject <s>] [--note <n>]` squash-merges instead, stamping `Publish: true` on the squash message so the merge itself releases, with no separate `dispatch`. The squash subject is what `check-commits` validates on main, so its description must start lowercase. `--subject` overrides the PR title when it doesn't.
- `dispatch --repo <r> [--workflow CI] [--ref main]` triggers the CI workflow with `from-head=true`, which runs semantic-release plus the GHCR image build and publish. It releases from head, so it skips the commit-message gate.
- `wait --repo <r> [--workflow CI] [--interval 20] [--timeout 1800]` polls the latest CI run to completion and prints its conclusion. It is long-running, so run it backgrounded.
- `digest --repo <r> --version <v>` resolves the sha256 digest GHCR published for a version tag, read anonymously from the registry.
- `ship --repo <r> --branch <b> --title <t> [--publish] [--body-file <f>]` runs the whole chain: open or reuse the PR, merge, wait for CI, resolve the digest. It prints `SHIPPED <repo> <tag> <digest>`, with progress on stderr. It is long-running, like `wait`.

The registry reads take no token. The other verbs run as your `gh` login.

## scripts/dfe-ops deploy-values -- deploy-repo overlay CRUD

`deploy-values` reads and writes values files in the bundled deploy repo (the Forgejo git host) via the Gitea-family contents API. The deploy-repo admin credential is read in-process from the cluster Secret, never passed on argv. It needs a port-forward of the forgejo service to `localhost:13000`.

The three forms:

- `deploy-values get <path>` prints the file, or lists a directory path's entries.
- `deploy-values put <path> --file <local>` upserts the file from a local copy. ArgoCD auto-syncs the change.
- `deploy-values delete <path>` removes the file.

`<path>` is the file path inside the repo, e.g. `values/<svc>-default-values.yaml` (positional, not a flag). The defaults worth knowing are `--url http://localhost:13000`, `--repo deploy`, `--secret-namespace forgejo` and `--secret dfe-forgejo-admin`. Pass `--kubeconfig .tmp/dfe.kubeconfig` so the credential read hits the DFE cluster.

`dfe-ops` has `deploy`, `teardown`, `verify`, `stack-deploy`, `kubeconfig`, `preflight` and `cycle` for k8s create/amend/teardown. See [testing-cycle.md](testing-cycle.md) for the cycle.

## Where each login comes from

    python3 scripts/dfe-ops creds --kubeconfig .tmp/dfe.kubeconfig

This prints one fetch command per login the deploy has: `admin` and `breakglass` (both minted by an ESO Password generator, so neither is a shipped default), Argo CD, the deploy-repo git host, ClickHouse and Kafbat. It marks any secret the cluster doesn't have. It never prints a value, so the output is safe in a log. `bootstrap/access-summary.sh` prints the same block, so a deploy hands the operator exactly these lines.

Both Secret names are helm values (`auth.adminSecretName`, `auth.breakglassSecretName`), and `creds` reads the names the live engine Deployment uses, so a renamed Secret still prints a fetch line that works.

Sign in as `admin`. Signing in as `breakglass` does one thing: it makes or resets a local admin, then signs out. An admin can also issue a set of recovery tokens from Security accounts in the console's settings, each of which signs in once and does the same.

Read both with the access you deployed with: the kubeconfig for the two Secrets on Kubernetes, the host `.env` on docker. Rotate the admin password through that same Secret or `.env` key. As long as the account is live the engine reasserts that value on every boot, so deleting it just puts the shipped default back. Retiring the admin is what ends that. You may delete the break-glass plaintext once you've recorded it offline, because the engine hashed it into the deploy repo on first boot and reconciles the account from that hash.

### First login: the summary on your machine

    python3 scripts/dfe-ops access-summary --kubeconfig .tmp/dfe.kubeconfig

`stack-deploy`, `cycle` and `bootstrap/bootstrap.sh` all end here. `stack-deploy` and `cycle` write `.tmp/<stack>-<mode>/access-summary.md` on the machine that ran them, and a direct `bootstrap/bootstrap.sh` run writes `<repo>/.tmp/access-summary.md` unless `DFE_ACCESS_SUMMARY_OUT` names another path. The file is mode 0600. Unlike everything above it, this file holds the two passwords in PLAINTEXT, because a fetch command is no use to someone who hasn't logged in yet. It names the console, the engine API, and the three things to do next. Record the values and delete the file. It's gitignored and must never be committed or copied into the cluster.

### Getting off the minted admin

Once your admin exists, retire the bootstrap one from the console wizard's last step or `POST /api/v1/auth/setup/retire-admin`, then delete the admin Secret `creds` names. The engine stops reasserting the account, it stays disabled, and the fact is recorded in the deploy repo (`governance/settings/auth.yaml`, `admin_retired`), so a rebuild doesn't bring it back.

`dfe-engine-seed-accounts` has no `admin-password` key. Each login has one Secret:

- `admin` -> Secret `dfe-engine-admin`, key `admin-password`.
- `breakglass` -> Secret `dfe-engine-breakglass`, key `breakglass-password`.

Both are minted in-cluster by an ESO Password generator with `CreatedOnce`, so neither is a shipped default and neither rotates under a live session. `dfe-engine-seed-accounts` keeps its `seed-accounts` key alone, the team logins. A deployment still reading `{.data.admin-password}` off the seed Secret gets nothing back. Use `dfe-ops creds`.

## Adding a second OIDC provider

A provider is a NAME, and the name is what everything keys off: the callback path `/api/v1/auth/oidc/<name>/callback`, the login route `/api/v1/auth/oidc/<name>/login`, the entry the console's provider picker shows, and the env var pair the engine reads its client credentials from. Nothing about the IdP product is special-cased, so a second provider is the same four objects the tester IdP uses, with a different name:

1. A Secret in the app namespace holding `client-id` and `client-secret` for the RP client registered at that IdP. Use an ExternalSecret pulling from the estate's secret store where the `ClusterSecretStore` is ready, otherwise the Secret directly.
2. A key `<name>.yaml` added to the providers ConfigMap named by `authConfig.providersConfigMap`, the same ConfigMap every provider shares, one key each. It holds `issuer`, `client_id_env`, `client_secret_env`, `scopes` and the `groups` block. `type` picks the directory adapter and `groups.mode: token_claim` means the id_token's claim IS the answer.
3. An entry under `oidc.providers` in the deployment's engine values, mapping those two env var names onto the Secret's keys.
4. The callback URI registered at the IdP. It has to be the URI the engine actually emits, which is why `api.forwardedAllowIps` matters. The gateway terminates TLS and forwards plain http, so unless its peer address is believed the engine builds `http://` callbacks and a hosted IdP rejects them. Left empty it takes `networkModel.podCIDR` from `argocd/values/common.yaml`, which is right wherever that range is the one the cluster's CNI actually hands out.

Two things bite on a private-CA deployment. First, `authConfig.caBundleConfigMap` sets `SSL_CERT_FILE`, which REPLACES the trust store instead of adding to it. The chart's init container merges the image's public roots in for that reason, so a deployment can reach a hosted IdP and its private-CA IdP at once. Second, the bundle has to hold the CA that signed the CURRENT gateway certificate. A reissued CA leaves a stale bundle behind, and the failure reads as an HTTP 500 on `/login` whose log line is `certificate verify failed`.

## Making a deploy-repo push reach Argo immediately

Without a push webhook, a source written through the engine can take up to 16 minutes to reach Argo CD. A webhook to Argo's `/api/webhook` cuts that to the sync itself.

`timeout.reconciliation` is 300 s, but the poll is slower than that:

- The timer ticks every 300 s and adds up to 60 s of jitter. A tick does nothing when the last compare is under 300 s old, so most Applications are compared every second tick. On a 25-Application cluster the median gap was 559 s and the longest 651 s.
- A poll can read a revision Argo cached up to 300 s before. A webhook or a requested refresh always reads the repo.

On the BUNDLED deploy repo this is automatic. `bootstrap.sh` mints a shared secret into `dfe-argo-webhook` (forgejo namespace) and `argocd-secret`'s `webhook.gogs.secret`, and the Forgejo chart's setup Job registers the hook. The Job says which of the two it couldn't find instead of failing the sync, so a deployment with an adopted Argo CD still comes up. It just keeps polling.

On an EXTERNAL deploy repo you configure the same hook on the provider. Argo CD verifies the delivery against a key in `argocd-secret`, so mint one and put it in both places:

    kubectl -n argocd patch secret argocd-secret --type merge \
      -p '{"stringData":{"webhook.github.secret":"<shared secret>"}}'

Then add the webhook on the provider, against the Argo CD server's public address:

- GitHub: repo Settings -> Webhooks -> Add. The payload URL is `https://<argocd host>/api/webhook`, the content type `application/json`, the secret goes in the Secret field, and the event is the push event alone.
- GitLab: project Settings -> Webhooks. The URL is `https://<argocd host>/api/webhook`, the secret goes in the Secret token field and in `webhook.gitlab.secret` in argocd-secret, and the trigger is Push events.

Argo CD's handler parses GitHub, GitLab, Bitbucket, Bitbucket Server, Azure DevOps and Gogs. It has no Gitea or Forgejo parser, which is why the bundled path registers a `gogs`-type hook. A self-hosted Argo behind a private CA needs the provider to trust that CA, or the deliveries fail verification and the deployment silently falls back to the poll.

Which CA signed the gateway's `*.<domain>` certificate is a per-deployment choice. [deploy-tls-trust.md](deploy-tls-trust.md) covers both modes, the self-signed default and estate PKI, and what each asks of a developer box.

## The release + deploy recipe, start to finish

Run these in order. The end state is a GHCR digest-pinned deploy, never a `:dev` tag.

1. Push the branch with typed commits, then ship it:

       python3 scripts/dfe-release.py ship --repo <r> --branch <b> --title <t> --publish --body-file <f>

   Exit 3 means a publish is in flight on main for that repo, and merging would cancel it, so `ship` stops there. For a gate that failed, `merge --admin` bypasses the required checks and `dispatch` releases from head.

2. Point the overlay at the new release. Port-forward forgejo to `localhost:13000` first, then:

       python3 scripts/dfe-ops deploy-values get values/<app>-default-values.yaml --kubeconfig .tmp/dfe.kubeconfig

   Edit the image tag/digest to the new release, then put it back. ArgoCD auto-syncs:

       python3 scripts/dfe-ops deploy-values put values/<app>-default-values.yaml --file <local> --kubeconfig .tmp/dfe.kubeconfig

3. Verify the rollout against the DFE cluster:

       kubectl --kubeconfig .tmp/dfe.kubeconfig -n dfe-local rollout status deploy/<app>
