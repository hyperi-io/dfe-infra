#!/usr/bin/env bash
# bootstrap.sh — Idempotent DFE cluster bootstrap (Build 1: static/release-pinned).
#
# This script installs Layer 1 infrastructure once per cluster. It only changes
# on DFE version bumps or customer environment customization. After it completes,
# ArgoCD takes over for dynamic Layer 2 management (Build 2).
#
# All steps use 'helm upgrade --install' or 'kubectl apply' — safe to re-run.
#
# Requirements:
#   - kubectl configured and pointing at the target cluster
#   - helm 3.x installed
#   - tofu is not needed here: its outputs arrive as DFE_* env vars
#   - Python 3.14 or later with PyYAML and ruamel.yaml as python3
#   - openssl, and the aws CLI on DFE_CLOUD=aws for destroy.sh's sweep.
#     bootstrap/check_tools.py holds the list and runs first, so a missing tool
#     stops the deploy before any cluster call.
#
# Required environment variables (export from Terraform outputs):
#   DFE_ENV                  dev | test | staging | prod | local | customer-<id>
#   DFE_CLOUD                aws | gcp | azure | local -- also names the
#                            argocd/values/<cloud>.yaml overlay, which must exist
#   DFE_REGION               e.g. us-east-1, local
#   DFE_DOMAIN               e.g. dfe.example.com; derived as
#                            <DFE_PROFILE>.<DFE_BASE_DOMAIN> when unset
#   DFE_PROFILE              slim | single | scale (default: scale)
#   DFE_REGISTRY             registry + path every dfe-* image is published
#                            under, e.g. ghcr.io/hyperi-io. Reaches every chart
#                            as global.registry through the cluster secret.
#   DFE_REPO_URL             Git repo URL for ArgoCD (the CHART source)
#   DFE_REPO_TOKEN           optional; HTTPS token when the chart repo is private
#   DFE_REPO_USER            optional; username for DFE_REPO_TOKEN (default: git)
#   DFE_REPO_SSH_KEY         optional; path to an SSH key when the chart repo is
#                            private and DFE_REPO_URL is an SSH URL
#   DFE_TARGET_REVISION      Git branch/tag (e.g. main)
#   DFE_STORAGE_CLASS        e.g. local-path, gp3, standard. On DFE_CLOUD=aws,
#                            bootstrap.sh creates this class itself (gp3, the
#                            free-tier baseline) when the cluster does not
#                            already have one by this name -- step [1b/7].
#   DFE_NAMESPACE            K8s namespace for DFE apps (e.g. dfe-prod)
#   DFE_CLICKHOUSE_HOST      The external server's host. Required when
#                            DFE_CLICKHOUSE_MODE is external, unread in-cluster
#   DFE_KAFKA_BOOTSTRAP      Kafka bootstrap servers
#   DFE_KAFKA_PROVIDER       strimzi | redpanda | msk | confluent-cloud |
#                            redpanda-cloud; gates the otel-collector chart's
#                            MSK open_monitoring scrape. Optional -- empty on a
#                            deployment that predates this fact.
#   DFE_KAFKA_BOOTSTRAP_IAM  the SASL/IAM-authenticated endpoint the in-cluster
#                            MSK bootstrap Job connects to, from the aws root's
#                            managed-kafka/msk output. Empty on every provider
#                            but msk, and on an msk deployment predating this.
#   DFE_KAFKA_BOOTSTRAP_ROLE_ARN  the role the bootstrap Job's Pod Identity
#                            association names, from the same output. Carried
#                            onto the cluster secret for completeness; the Job
#                            itself needs no role ARN in its own pod spec --
#                            EKS Pod Identity resolves the credential by
#                            namespace + service account alone.
#   DFE_KAFKA_CREDENTIAL_REF where the broker's own copy of the SCRAM
#                            credential lives, from the same output. Carried
#                            onto the cluster secret for completeness; no
#                            current consumer reads it back.
#   DFE_KAFKA_MESSAGE_MAX_BYTES  the message size a managed broker was built
#                            with, from the aws root's output. The engine
#                            creates its own topics at the same size, and the
#                            producing apps' record limits follow it. Empty on
#                            an in-cluster broker, where every app keeps its
#                            own default.
#   DFE_KAFKA_RETENTION_MS   the topic retention a managed broker's dial
#                            names, from the aws root's output. The engine
#                            creates its own topics with it. Empty on an
#                            in-cluster broker, where the broker's setting
#                            applies.
#   DFE_KAFKA_TLS_POLICY     the MSK cluster's tls.security.policy, from the
#                            aws root's output, or the operator's for an MSK
#                            cluster built elsewhere: empty,
#                            MSK-TLS1.2-Default-2026, MSK-TLSv1.3-2026 or
#                            MSK-TLSv1.3-Only-2026. msk only. Empty or the
#                            TLS 1.2 default gives every Kafka client a TLS 1.2
#                            exception (DFE_KAFKA_TLS12).
#   DFE_CLICKHOUSE_MODE      in_cluster | external, from the aws root's output.
#                            external points every chart at DFE_CLICKHOUSE_HOST
#                            and deploys no ClickHouse; empty or in_cluster
#                            moves nothing.
#   DFE_CLICKHOUSE_PORT, DFE_CLICKHOUSE_NATIVE_PORT, DFE_CLICKHOUSE_SECURE,
#   DFE_CLICKHOUSE_USER      the external server's HTTP(S) port, native port,
#                            true|false for TLS on both, and the account the
#                            apps connect as. Required with external, empty
#                            otherwise.
#   DFE_OTEL_ENDPOINT        Optional: recorded on the cluster secret, which no
#                            chart reads (dfe-common.otelEndpoint derives it)
#   DFE_VAULT_ADDR           OpenBao/Vault address (DFE_SECRETS_BACKEND=openbao)
#   DFE_VAULT_ROLE_ID        ESO AppRole role_id  (DFE_SECRETS_BACKEND=openbao)
#   DFE_WORKLOAD_IDENTITY_ANNOTATIONS  JSON map of service → cloud identity annotations
#
# Optional:
#   DFE_VAULT_CA_FINGERPRINT SHA-384 of the CA OpenBao's certificate chains to
#                            (openssl x509 -fingerprint -sha384). Unset, the
#                            first run trusts the chain OpenBao sends and prints
#                            its fingerprints, and later runs hold it to that CA
#   DFE_VAULT_CA_BUNDLE      that CA as base64 PEM, used as given
#   DFE_SECRETS_BACKEND      which body the ESO ClusterSecretStore gets: openbao
#                            (needs DFE_VAULT_ADDR + DFE_VAULT_ROLE_ID and an
#                            AppRole SecretID), aws-sm (needs none of them --
#                            external-secrets authenticates as the pod it runs
#                            in, through EKS Pod Identity), or none (no store at
#                            all, for a profile nothing in which reads one --
#                            dfe-ops stack-deploy checks that and picks none
#                            itself when no backend and no OpenBao input is
#                            given). Unset, aws-sm on DFE_CLOUD=aws and openbao
#                            elsewhere. openbao is refused on aws, which runs
#                            no OpenBao.
#   DFE_SIZING_DIR           where resolve_sizing.py's --out pointed, which is
#                            the directory `sizing/` hangs off. Defaults to
#                            terraform/environments/<cloud> where that exists,
#                            matching the resolve the deployment docs give. Its
#                            <profile>.data-charts.values.yaml, and the
#                            node-pools.values.yaml and node-images.json
#                            resolve_sizing.py images writes, are seeded into a
#                            bundled deploy repo's sizing/.
#   DFE_NOTIFICATIONS_WEBHOOK_REF  path in the secrets store of the webhook URL,
#                            under the key url, that Argo CD posts to when an app
#                            breaks after a deploy. Unset, nothing is sent.
#   DFE_SECRETS_REGION       aws-sm only: the region the store reads from.
#   DFE_SECRETS_PREFIX       aws-sm only: the path every remoteRef hangs off.
#   DFE_ENGINE_SECRETS_PREFIX  aws only: where dfe-engine's role writes what it
#                            mints in Secrets Manager. Set, the engine's store
#                            moves there; empty omits the annotation
#   DFE_KMS_KEY_ARN          aws only: the key those secrets are encrypted with;
#                            empty omits the annotation
#   DFE_BASE_DOMAIN          estate domain the profile tag is prefixed to when
#                            DFE_DOMAIN is unset (one cluster, one profile at a
#                            time, one set of hostnames per profile)
#   DFE_GATEWAY_IP           address the Envoy Gateway's LoadBalancer must take;
#                            empty lets the pool choose
#   DFE_RECEIVER_IP          address the receiver's public TCP LoadBalancer must
#                            take; empty lets the pool choose
#   DFE_TUNNEL_ADDRESS       address the edge-fleet VPN's LoadBalancer must take;
#                            empty leaves it to the pool, or to the tunnel's own
#                            exposure.loadBalancerIP
#   DFE_LOCAL_PATH_DIR       directory on each node local-path-provisioner creates
#                            its volumes under, when the bootstrap installs it
#                            because the cluster has no StorageClass. Unset keeps
#                            upstream's /opt/local-path-provisioner, on the root
#                            filesystem of a node whose data disk is elsewhere.
#   DFE_KUBE_CLUSTER_NAME    the EKS cluster's own name, for the AWS Load
#                            Balancer Controller appset's cluster_name
#                            annotation; empty omits the annotation (non-EKS
#                            clouds)
#   DFE_VPC_ID               the EKS cluster's VPC id, for the AWS Load
#                            Balancer Controller appset's vpcId annotation --
#                            the controller's node is one IMDS hop from a pod
#                            and the managed node groups keep the hop limit at
#                            1, so it cannot learn its VPC from metadata; empty
#                            omits the annotation (non-EKS clouds)
#   DFE_POD_CIDR, DFE_SERVICE_CIDR  the ranges the cloud root built the cluster
#                            with, one IPv4 CIDR each, for networkModel. An
#                            empty service range is read off the cluster. One
#                            still empty omits the annotation, and
#                            common.yaml's range stands
#   DFE_KARPENTER_DISCOVERY_TAG      the karpenter.sh/discovery tag value, for
#                            node-pools' pools.aws.cluster.discoveryTag.
#                            Empty omits the annotation (non-AWS clouds)
#   DFE_KARPENTER_INSTANCE_PROFILE   the pre-provisioned node instance profile,
#                            for node-pools' pools.aws.cluster.instanceProfile.
#                            Empty omits the annotation (non-AWS clouds)
#   DFE_KARPENTER_KMS_KEY_ID the deployment CMK every node root volume is
#                            encrypted with, for
#                            node-pools' pools.aws.cluster.kmsKeyId. Empty
#                            omits the annotation (non-AWS clouds)
#   DFE_NODE_USER_DATA       the registry cache's containerd mirror script,
#                            base64, for node-pools' pools.aws.cluster.userData.
#                            Empty omits the annotation (nothing cached)
#   DFE_RUN_TAGS             a test run's id and expiry tags as one line of JSON,
#                            for node-pools' pools.aws.tags and the load
#                            balancer controller's defaultTags. Empty omits the
#                            annotation (every deployment that is not a test run)
#   DFE_RESOURCE_TAGS        the cloud root's whole tag set (governance plus run)
#                            as one line of JSON, for the gateway chart's
#                            tls.internalCA.persist.tags -- the tags ESO puts on
#                            the CA root's store entries; empty omits the
#                            annotation and the tags
#   DFE_KAFKA_BROKER_HOSTS   derived, not set by the caller: every broker's bare
#                            host (no port), comma separated, from
#                            DFE_KAFKA_BOOTSTRAP. Empty on every provider but msk.
#   DFE_KAFKA_SECURITY_PROTOCOL  derived, not set by the caller: SASL_SSL on msk,
#                            confluent-cloud and redpanda-cloud, which serve TLS
#                            only. Empty on an in-cluster broker, whose charts
#                            keep common.yaml's kafka.securityProtocol.
#   DFE_TELEMETRY_SINK       otel (default) | cloudwatch, from the cloud root's
#                            telemetry dial.
#   DFE_KAFKA_BROKER_LOG_BUCKET  the S3 bucket MSK's broker logs land in under
#                            the otel sink; empty on every other provider or sink.
#   DFE_CLOUDTRAIL_BUCKET    the S3 bucket the aws root's CloudTrail delivers to.
#   DFE_PROVIDER_LOGS_FLAVOUR  aws | azure | gcp | rancher, or empty for none.
#                            Switches on the otel collector's provider-logs
#                            workload, which reads the infra provider's own logs
#                            into the otel database. The aws root outputs it; a
#                            rancher deploy sets it, and its auditing is the
#                            operator's to turn on.
#   DFE_EKS_AUDIT_LOG_GROUP  the CloudWatch log group EKS's control-plane
#                            streams land in. Empty when none are enabled.
#   DFE_CLOUDTRAIL_LOG_GROUP the CloudWatch log group CloudTrail delivers to.
#   DFE_CLICKHOUSE_DEFAULT_TTL_DAYS  days every time-series table keeps rows, the
#                            OTel tables included (default 90; 0 = no default
#                            TTL). A source or a dfe-schemas definition with its
#                            own TTL overrides it.
#   DFE_CLICKHOUSE_OBJECT_STORE_ENDPOINT  the S3 bucket URL the aws root's
#                            object-store.tf provisions, for the
#                            clickhouse-cluster chart's
#                            clickhouse.objectStore.endpoint -- the fact that
#                            activates the cached-object storage model
#                            (docs/deployment/storage.md); empty omits the
#                            annotation, which is every cloud but AWS, since
#                            the aws root always provisions a bucket.
#   DFE_CLICKHOUSE_STORAGE   clickhouse.storageModel and the instance-store cache
#                            placement as one line of JSON, read from
#                            ${DFE_SIZING_DIR}/sizing/<profile>.clickhouse-storage.json
#                            when unset. Both are fixed at the first sync, so
#                            they ride the cluster secret rather than wait for a
#                            deploy repo; empty omits the annotation.
#   DFE_CERTMANAGER_SECRET_ID  AppRole SecretID cert-manager authenticates to the
#                            estate Vault/OpenBao PKI with, for the gateway
#                            chart's tls.vault issuer mode. Set it and the edge
#                            certificate chains to a root every client already
#                            trusts; leave it unset and the deploy signs the edge
#                            with its own private root. Refused on
#                            DFE_CLOUD=aws, which runs no OpenBao.
#   DFE_CA_PERSIST           true|false (default: true when DFE_VAULT_SECRET_ID
#                            is set) -- save the private root to the deployment's
#                            secret store and restore it on the next bootstrap,
#                            so a rebuild reuses it and no client re-trusts.
#   DFE_CA_SECRET_STORE      ClusterSecretStore the root is saved to and restored
#                            from (default dfe-secret-store).
#   DFE_CA_RESTORE_TIMEOUT   seconds to wait for the restore (default 60).
#   DFE_SIZING_OVERRIDE=1    On-prem only (DFE_CLOUD=local): accept a cluster
#                            whose real nodes fall short of sizing/<profile>.nodes.json
#                            -- scripts/check_node_capacity.py prints the
#                            demanded-vs-allocatable table as a WARNING instead
#                            of refusing. The warning still stands: the first
#                            thing to give is the broker under peak.
#   DFE_IMAGE_VOLUME_ENABLED=true  Kubernetes 1.34 only, for a stack that runs the
#                            DocumentDB operator: say the ImageVolume feature gate
#                            is on in the API server and every kubelet, when
#                            check_platform.py cannot read it from the API server's
#                            /metrics. Without it, a 1.34 cluster whose gate is off
#                            or unreadable is refused.
#   DFE_DRY_RUN=true         Print commands without executing (for CI validation)
#   DFE_POST=full            Power-on self test run after the deploy converges:
#                              full       readiness gate + CORE e2e (default)
#                              readiness  readiness gate only (fast, read-only)
#                              off        neither -- deploy health NOT verified
#                            A production deploy should run 'full'. 'readiness'
#                            and 'off' suit previews, or a stand-up that runs the
#                            POST separately (bootstrap/run-all-smoke-tests.sh).
#                            Anything not run is reported as NOT verified.
#                            Legacy per-gate vars are still honoured and override
#                            DFE_POST for that gate:
#                            DFE_SKIP_READINESS_GATE / DFE_SKIP_INTEGRATION_TESTS
#   DFE_POST_CLEANUP=false   Delete the CORE-2 sample rows once the ingest path
#                            is proven. Default keep -- the themed rows double as
#                            a live HyperDX JSON test bed, scoped to the run marker.
#   DFE_POST_FIXTURE=<path>  NDJSON sample-event fixture posted by CORE 2
#                            (default bootstrap/fixtures/post-hitchhiker.ndjson).
#
# Optional: your own private mirror. The published images and thin charts pull
# anonymously; these are only for a DFE_REGISTRY that needs a login.
#   DFE_PULL_SECRET_TOKEN    token for the ghcr-pull-secret every pod then names,
#                            and for Argo's read of the mirror's thin charts.
#   DFE_PULL_SECRET_SERVER   the registry host the token is for (default: the
#                            host part of DFE_REGISTRY).
#   DFE_PULL_SECRET_USER     the account it belongs to (default: token).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Every tool this script and destroy.sh run, checked before the first one is needed.
command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 is not on PATH, and bootstrap.sh runs every helper with it" >&2; exit 1; }
python3 "${SCRIPT_DIR}/check_tools.py"
# The mesh profile stays in the charts and overlays but cannot be deployed until it is GA.
if [[ "${DFE_PROFILE:-}" == "mesh" ]]; then
  echo "ERROR: DFE_PROFILE=mesh: mesh is not supported in this release; use scale" >&2
  exit 1
fi
TEMPLATES_DIR="${SCRIPT_DIR}/templates"

# Read versions from SSOT (versions.yaml)
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# Same DFE_STACK_VERSION dfe-ops names below for check_platform.py: read THAT
# stack's bootstrap pins rather than whatever `current` happens to point at,
# so a deploy of an in-flight cut (e.g. rc.14) installs its own versions.
version_args=(--file "${REPO_ROOT}/versions.yaml")
if [[ -n "${DFE_STACK_VERSION:-}" ]]; then
  version_args+=(--stack "${DFE_STACK_VERSION}")
fi
CERT_MANAGER_VERSION=$(python3 "${SCRIPT_DIR}/read_versions.py" "${version_args[@]}" bootstrap.cert-manager)
EXTERNAL_SECRETS_VERSION=$(python3 "${SCRIPT_DIR}/read_versions.py" "${version_args[@]}" bootstrap.external-secrets)
ARGOCD_VERSION=$(python3 "${SCRIPT_DIR}/read_versions.py" "${version_args[@]}" bootstrap.argocd)
ARGOCD_IMAGE=$(python3 "${SCRIPT_DIR}/read_versions.py" "${version_args[@]}" toolbox.argocd-cli-image)
LOCAL_PATH_VERSION=$(python3 "${SCRIPT_DIR}/read_versions.py" "${version_args[@]}" bootstrap.local-path-provisioner)
METALLB_VERSION=$(python3 "${SCRIPT_DIR}/read_versions.py" "${version_args[@]}" bootstrap.metallb)
# The operator app pins current's release whatever DFE_STACK_VERSION names, and [1d/7] lays its CRDs.
ENVOY_GATEWAY_VERSION=$(python3 "${SCRIPT_DIR}/read_versions.py" --file "${REPO_ROOT}/versions.yaml" operators.envoy-gateway)
# The chart argocd/bootstrap/envoy-gateway-app.yaml installs.
ENVOY_GATEWAY_OCI_REPO="registry-1.docker.io/envoyproxy"
ENVOY_GATEWAY_CHART="gateway-helm"
echo "Versions (from versions.yaml): cert-manager=${CERT_MANAGER_VERSION} eso=${EXTERNAL_SECRETS_VERSION} argocd=${ARGOCD_VERSION} (${ARGOCD_IMAGE%%@*}) local-path=${LOCAL_PATH_VERSION} metallb=${METALLB_VERSION} envoy-gateway=${ENVOY_GATEWAY_VERSION}"

# Each operator below states its own Kubernetes window, so an under-floor cluster
# fails inside one of them naming that operator rather than the cluster.
# DFE_SKIP_PLATFORM_CHECK=true proceeds anyway.
if [[ "${DFE_SKIP_PLATFORM_CHECK:-false}" == "true" ]]; then
  echo "WARNING: DFE_SKIP_PLATFORM_CHECK=true -- not checking the cluster against platform.kubernetes" >&2
else
  # dfe-ops names the stack it is deploying, so check the floor of THAT stack
  # rather than whatever `current` happens to point at.
  platform_args=(--file "${REPO_ROOT}/versions.yaml")
  if [[ -n "${DFE_STACK_VERSION:-}" ]]; then
    platform_args+=(--stack "${DFE_STACK_VERSION}")
  fi
  python3 "${SCRIPT_DIR}/check_platform.py" "${platform_args[@]}"
fi

# Dry-run wrapper
run() {
  if [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
    echo "[DRY-RUN] $*"
  else
    "$@"
  fi
}

# Every Secret goes through here: client-side apply copies its data into the last-applied-configuration
# annotation, and only a named field manager drops the copy an earlier client-side run left behind.
dfe_apply_secret() {
  run kubectl apply --server-side --field-manager=dfe-bootstrap --force-conflicts -f -
}

# The private mirror's docker config on stdout, its token never an argument.
dfe_docker_config() {
  DFE_PULL_SECRET_SERVER="${DFE_PULL_SECRET_SERVER}" DFE_PULL_SECRET_USER="${DFE_PULL_SECRET_USER:-token}" \
    DFE_PULL_SECRET_TOKEN="${DFE_PULL_SECRET_TOKEN}" python3 -c '
import base64, json, os
server, user, token = (os.environ[f"DFE_PULL_SECRET_{k}"] for k in ("SERVER", "USER", "TOKEN"))
auth = base64.b64encode(f"{user}:{token}".encode()).decode()
print(json.dumps({"auths": {server: {"username": user, "password": token, "auth": auth}}}))'
}

# Fills DFE_RELEASE_VALUES with the values helm_releases.py holds for one install,
# the same ones `dfe-ops upgrade` prints. Expanded as ${A[@]+"${A[@]}"} because
# bash 3.2 reads an empty array as unbound under set -u.
dfe_release_values() {
  local listed value
  listed="$(python3 "${SCRIPT_DIR}/helm_releases.py" args "$@")"
  DFE_RELEASE_VALUES=()
  while IFS= read -r value; do
    if [[ -n "${value}" ]]; then
      DFE_RELEASE_VALUES+=("${value}")
    fi
  done <<<"${listed}"
}

# Detect-or-install helpers. DFE assumes only a bare cluster and brings what it
# needs -- but a destination may already run a cluster-singleton operator
# (cert-manager, ESO, Argo) whose cluster-scoped CRDs cannot be owned twice. So
# each install is gated: CRD already present -> ADOPT the existing operator (skip
# install, reuse its CRDs); absent -> INSTALL DFE-owned. Logs the decision (never
# a silent skip). DFE_FORCE_INSTALL=true overrides (always install).
# NOTE: the Argo-managed operators in argocd/appsets (external-dns, keda,
# metrics-server, reloader) are NOT yet guarded -- per-operator appset
# adopt is a later iteration that needs a rich cluster to validate. On a bare
# cluster they install correctly.
dfe_have_crd() { kubectl get crd "$1" >/dev/null 2>&1; }

# The annotation an operator's namespace gets when this script installs it. The
# gate below upgrades what carries it, and destroy.sh removes only what carries it.
DFE_OWNED_ANNOTATION='dfe.hyperi.io/installed-by-bootstrap'
dfe_installed_by_bootstrap() {
  [[ "$(kubectl get ns "$1" -o "jsonpath={.metadata.annotations.${DFE_OWNED_ANNOTATION//./\\.}}" 2>/dev/null)" == "true" ]]
}

# rc 0 when some StorageClass claims the cluster default. Step [1b/7] asks twice
# -- once to pick its branch, once after the branches to decide whether the AWS
# class it creates may claim default too.
dfe_have_default_storageclass() {
  kubectl get storageclass -o jsonpath='{range .items[*]}{.metadata.annotations.storageclass\.kubernetes\.io/is-default-class}{"\n"}{end}' 2>/dev/null \
    | grep -q true
}

# rc 0 when <ns> holds a deployment with a Ready replica matching any of the label
# selectors. The selectors are tried one at a time, because kubectl cannot OR two
# different label keys in one query.
dfe_have_ready_deploy() {
  local ns="$1" selector ready
  shift
  for selector in "$@"; do
    ready="$(kubectl -n "${ns}" get deploy -l "${selector}" \
      -o jsonpath='{range .items[*]}{.status.readyReplicas}{"\n"}{end}' 2>/dev/null)" || continue
    if grep -qE '^[1-9][0-9]*$' <<<"${ready}"; then
      return 0
    fi
  done
  return 1
}

# dfe_should_install <name> <crd> [<ns> <deploy> [<label-selector>...]]  -> rc 0 = INSTALL, rc 1 = ADOPT.
# ADOPT only when BOTH the CRD and a running operator deployment are present. A
# LINGERING CRD with no deployment (e.g. left behind by destroy.sh's resource-policy
# keep) must NOT fool us into skipping the install -- that stranded argocd +
# cert-manager (uninstalled but CRDs kept) on a clean-slate redeploy. So: CRD +
# deployment -> ADOPT; CRD but no deployment -> INSTALL (re-adopts the CRD).
# <deploy> is the Helm chart's deployment name. An operator installed from its
# upstream manifest names it differently (MetalLB's is `controller`), so a Ready
# deployment matching any <label-selector> in <ns> counts as the operator too.
dfe_should_install() {
  local name="$1" crd="$2" ns="${3:-}" deploy="${4:-}"
  shift $(( $# < 4 ? $# : 4 ))
  if [[ "${DFE_FORCE_INSTALL:-false}" == "true" ]]; then
    echo "  [${name}] DFE_FORCE_INSTALL -> INSTALL DFE-owned"
    return 0
  fi
  if [[ -n "${ns}" ]] && dfe_installed_by_bootstrap "${ns}"; then
    echo "  [${name}] this bootstrap's own install (namespace ${ns} annotated) -> UPGRADE in place to the pinned chart"
    return 0
  fi
  if dfe_have_crd "${crd}"; then
    if [[ -n "${ns}" && -n "${deploy}" ]] && ! kubectl -n "${ns}" get deploy "${deploy}" >/dev/null 2>&1; then
      if [[ $# -gt 0 ]] && dfe_have_ready_deploy "${ns}" "$@"; then
        echo "  [${name}] detected (CRD ${crd} + a Ready operator in ${ns} under another name) -> ADOPT existing, skip install"
        return 1
      fi
      echo "  [${name}] CRD ${crd} present but ${ns}/${deploy} not running (lingering CRD) -> INSTALL"
      return 0
    fi
    echo "  [${name}] detected (CRD ${crd} + running operator) -> ADOPT existing, skip install"
    return 1
  fi
  echo "  [${name}] not detected -> INSTALL DFE-owned"
  return 0
}

# The clouds whose own controller programs a LoadBalancer Service. Everything
# else is on-prem, whatever a deployment calls itself -- local, local-dfe, an
# estate name -- so the list is the clouds, not the on-prem names. dfe-ops
# preflight reads this same line so its INSTALL preview matches step [3b/7];
# scripts/tests/test_pinned_addresses.py holds the two together.
DFE_CLOUD_LB_PROVIDERS="aws gcp azure"

dfe_cloud_programs_loadbalancers() {
  [[ " ${DFE_CLOUD_LB_PROVIDERS} " == *" ${DFE_CLOUD} "* ]]
}

# Which secret store this deployment reads, when it names none: Secrets Manager
# on aws, read through EKS Pod Identity, and OpenBao everywhere else. dfe-ops and
# bootstrap/bridge.py resolve the same default (docs/deployment/managed-backends.md).
if [[ -z "${DFE_SECRETS_BACKEND:-}" ]]; then
  if [[ "${DFE_CLOUD:-}" == "aws" ]]; then
    DFE_SECRETS_BACKEND="aws-sm"
  else
    DFE_SECRETS_BACKEND="openbao"
  fi
fi
export DFE_SECRETS_BACKEND
# Secrets Manager holds every secret of an aws deployment, which runs no OpenBao.
if [[ "${DFE_CLOUD:-}" == "aws" && "${DFE_SECRETS_BACKEND}" == "openbao" ]]; then
  echo "ERROR: DFE_CLOUD=aws keeps every secret in Secrets Manager and runs no OpenBao -- set DFE_SECRETS_BACKEND=aws-sm, or leave it unset" >&2
  exit 1
fi
if [[ "${DFE_CLOUD:-}" == "aws" && -n "${DFE_CERTMANAGER_SECRET_ID:-}" ]]; then
  echo "ERROR: DFE_CERTMANAGER_SECRET_ID names an OpenBao PKI, and DFE_CLOUD=aws runs no OpenBao -- unset it; the private CA's root persists in Secrets Manager" >&2
  exit 1
fi
case "${DFE_SECRETS_BACKEND}" in
  openbao|aws-sm|none) ;;
  *)
    echo "ERROR: DFE_SECRETS_BACKEND must be openbao, aws-sm or none (got '${DFE_SECRETS_BACKEND}')" >&2
    exit 1
    ;;
esac
# The persisted root is an ExternalSecret against the store, which none never creates.
if [[ "${DFE_SECRETS_BACKEND}" == "none" && "${DFE_CA_PERSIST:-}" == "true" ]]; then
  echo "ERROR: DFE_CA_PERSIST=true needs a secrets store, and DFE_SECRETS_BACKEND=none creates none" >&2
  exit 1
fi
if [[ "${DFE_SECRETS_BACKEND}" == "none" && -n "${DFE_NOTIFICATIONS_WEBHOOK_REF:-}" ]]; then
  echo "ERROR: DFE_NOTIFICATIONS_WEBHOOK_REF is read from a secrets store, and DFE_SECRETS_BACKEND=none creates none" >&2
  exit 1
fi
export DFE_NOTIFICATIONS_WEBHOOK_REF="${DFE_NOTIFICATIONS_WEBHOOK_REF:-}"
# The store lives in the deployment's own region unless it is told otherwise.
export DFE_SECRETS_REGION="${DFE_SECRETS_REGION:-${DFE_REGION:-}}"
# The store prepends this to every remoteRef, and ESO adds no separator of its
# own. Empty leaves keys absolute.
DFE_SECRETS_PREFIX_PATH="${DFE_SECRETS_PREFIX:+${DFE_SECRETS_PREFIX%/}/}"
export DFE_SECRETS_PREFIX_PATH

# Validate required variables
# DFE_REGISTRY is required because an empty one is not a smaller deployment: a
# dfe-* image with no registry prefix resolves to Docker Hub, which publishes
# none of them, and the kubelet reports a pull denial that names Docker Hub
# rather than the missing setting.
required_vars=(
  DFE_ENV DFE_CLOUD DFE_REGION DFE_DOMAIN DFE_PROFILE
  DFE_REGISTRY
  DFE_REPO_URL DFE_TARGET_REVISION
  DFE_NAMESPACE
  DFE_WORKLOAD_IDENTITY_ANNOTATIONS
)
# Blank on-prem means the cluster's default StorageClass. AWS names the class it creates (gp3).
: "${DFE_STORAGE_CLASS:=}"
if [[ "${DFE_CLOUD}" == "aws" ]]; then
  required_vars+=(DFE_STORAGE_CLASS)
fi
if [[ "${DFE_SECRETS_BACKEND}" == "openbao" ]]; then
  required_vars+=(DFE_VAULT_ADDR DFE_VAULT_ROLE_ID)
elif [[ "${DFE_SECRETS_BACKEND}" == "aws-sm" ]]; then
  required_vars+=(DFE_SECRETS_REGION)
fi
# DFE_KAFKA_BOOTSTRAP is OPTIONAL: the slim and mesh profiles are gRPC (kafka
# disabled), so it is empty there; only set when kafka.mode != disabled. Defaulted
# empty so the cluster-secret annotation renders blank (kafka-dependent apps are
# gated off on a brokerless profile anyway).
export DFE_KAFKA_BOOTSTRAP="${DFE_KAFKA_BOOTSTRAP:-}"
# Who runs the brokers -- the last path segment of the credential's store key,
# and (below) what gates the otel-collector chart's MSK open_monitoring scrape.
# Empty on a deployment that predates this fact; the appset defaults it to
# strimzi, the kafka chart's own default.
export DFE_KAFKA_PROVIDER="${DFE_KAFKA_PROVIDER:-}"
# The bare host list a Prometheus scrape target needs (no port, no SASL
# scheme) -- MSK's own bootstrap string already lists every broker, comma
# separated, which the kafkametrics receiver's single seed broker does not
# expose on its own. Empty on every provider but msk.
DFE_KAFKA_BROKER_HOSTS=""
if [[ -n "${DFE_KAFKA_BOOTSTRAP}" ]]; then
  IFS=',' read -ra _dfe_bootstrap_entries <<< "${DFE_KAFKA_BOOTSTRAP}"
  _dfe_broker_hosts=()
  for _dfe_entry in "${_dfe_bootstrap_entries[@]}"; do
    _dfe_broker_hosts+=("${_dfe_entry%%:*}")
  done
  DFE_KAFKA_BROKER_HOSTS=$(IFS=,; echo "${_dfe_broker_hosts[*]}")
  unset _dfe_bootstrap_entries _dfe_broker_hosts _dfe_entry
fi
export DFE_KAFKA_BROKER_HOSTS
# The IAM bootstrap endpoint, its Pod Identity role and the broker's own
# credential reference -- tofu outputs on an msk deployment, empty everywhere
# else. Defaulted the same way as DFE_KAFKA_BOOTSTRAP/DFE_KAFKA_PROVIDER above,
# so the cluster-secret annotations below always render rather than reference
# an unset variable.
export DFE_KAFKA_BOOTSTRAP_IAM="${DFE_KAFKA_BOOTSTRAP_IAM:-}"
export DFE_KAFKA_BOOTSTRAP_ROLE_ARN="${DFE_KAFKA_BOOTSTRAP_ROLE_ARN:-}"
export DFE_KAFKA_CREDENTIAL_REF="${DFE_KAFKA_CREDENTIAL_REF:-}"
# The managed broker's message size. A managed topic left at the provider
# default refuses a record above it (2,097,164 bytes on Confluent Cloud).
export DFE_KAFKA_MESSAGE_MAX_BYTES="${DFE_KAFKA_MESSAGE_MAX_BYTES:-}"
if [[ -n "${DFE_KAFKA_MESSAGE_MAX_BYTES}" && ! "${DFE_KAFKA_MESSAGE_MAX_BYTES}" =~ ^[1-9][0-9]*$ ]]; then
  echo "ERROR: DFE_KAFKA_MESSAGE_MAX_BYTES must be a positive whole number of bytes (got '${DFE_KAFKA_MESSAGE_MAX_BYTES}')" >&2
  exit 1
fi
# The managed broker's topic retention. A SaaS topic left at the provider
# default keeps the vendor's retention, not the dial's.
export DFE_KAFKA_RETENTION_MS="${DFE_KAFKA_RETENTION_MS:-}"
if [[ -n "${DFE_KAFKA_RETENTION_MS}" && ! "${DFE_KAFKA_RETENTION_MS}" =~ ^[1-9][0-9]*$ ]]; then
  echo "ERROR: DFE_KAFKA_RETENTION_MS must be a positive whole number of milliseconds (got '${DFE_KAFKA_RETENTION_MS}')" >&2
  exit 1
fi
# kafka.mode flips to "external" only for a managed broker (msk,
# confluent-cloud, redpanda-cloud) -- strimzi and redpanda run in-cluster and
# take their mode from the profile overlay (profile-*.yaml), which this must
# NEVER override. Empty means "leave the profile's own kafka.mode alone": the
# appset parameter that reads the resulting annotation is emitted only when it
# is non-empty, for exactly this reason (argocd/appsets/layer2-data.yaml).
DFE_KAFKA_MODE=""
case "${DFE_KAFKA_PROVIDER}" in
  msk|confluent-cloud|redpanda-cloud) DFE_KAFKA_MODE="external" ;;
esac
export DFE_KAFKA_MODE
# Every managed provider serves SASL over TLS only, so this is derived rather
# than read from the caller, and empty keeps common.yaml's protocol.
DFE_KAFKA_SECURITY_PROTOCOL=""
if [[ "${DFE_KAFKA_MODE}" == "external" ]]; then
  DFE_KAFKA_SECURITY_PROTOCOL="SASL_SSL"
fi
export DFE_KAFKA_SECURITY_PROTOCOL
# An MSK cluster on no policy or the TLS 1.2 default serves no TLS 1.3, which
# cnsa2 needs, so every Kafka client reads the operator OpenSSL config
# [1/7] writes and takes a TLS 1.2 exception. Empty everywhere else.
export DFE_KAFKA_TLS_POLICY="${DFE_KAFKA_TLS_POLICY:-}"
case "${DFE_KAFKA_TLS_POLICY}" in
  ""|MSK-TLS1.2-Default-2026|MSK-TLSv1.3-2026|MSK-TLSv1.3-Only-2026) ;;
  *)
    echo "ERROR: DFE_KAFKA_TLS_POLICY must be empty, MSK-TLS1.2-Default-2026, MSK-TLSv1.3-2026 or MSK-TLSv1.3-Only-2026 (got '${DFE_KAFKA_TLS_POLICY}')" >&2
    exit 1
    ;;
esac
if [[ -n "${DFE_KAFKA_TLS_POLICY}" && "${DFE_KAFKA_PROVIDER}" != "msk" ]]; then
  echo "ERROR: DFE_KAFKA_TLS_POLICY is an MSK setting, and DFE_KAFKA_PROVIDER is '${DFE_KAFKA_PROVIDER}'" >&2
  exit 1
fi
DFE_KAFKA_TLS12=""
if [[ "${DFE_KAFKA_PROVIDER}" == "msk" ]]; then
  case "${DFE_KAFKA_TLS_POLICY}" in
    ""|MSK-TLS1.2-Default-2026) DFE_KAFKA_TLS12="true" ;;
  esac
fi
export DFE_KAFKA_TLS12
# Wave 4 renders before the engine writes the deploy repo, so where ClickHouse runs
# reaches the appsets on the cluster secret, empty from a root that emits none.
export DFE_CLICKHOUSE_MODE="${DFE_CLICKHOUSE_MODE:-}"
export DFE_CLICKHOUSE_HOST="${DFE_CLICKHOUSE_HOST:-}"
export DFE_OTEL_ENDPOINT="${DFE_OTEL_ENDPOINT:-}"
export DFE_CLICKHOUSE_PORT="${DFE_CLICKHOUSE_PORT:-}"
export DFE_CLICKHOUSE_NATIVE_PORT="${DFE_CLICKHOUSE_NATIVE_PORT:-}"
export DFE_CLICKHOUSE_SECURE="${DFE_CLICKHOUSE_SECURE:-}"
DFE_CLICKHOUSE_USER="${DFE_CLICKHOUSE_USER:-}"
case "${DFE_CLICKHOUSE_MODE}" in
  ""|in_cluster) ;;
  external)
    if [[ -z "${DFE_CLICKHOUSE_HOST}" ]]; then
      echo "ERROR: DFE_CLICKHOUSE_MODE is external, so DFE_CLICKHOUSE_HOST must name the server the apps connect to" >&2
      exit 1
    fi
    for dfe_ch_port_var in DFE_CLICKHOUSE_PORT DFE_CLICKHOUSE_NATIVE_PORT; do
      dfe_ch_port="${!dfe_ch_port_var}"
      if [[ ! "${dfe_ch_port}" =~ ^[1-9][0-9]{0,4}$ ]] || (( dfe_ch_port > 65535 )); then
        echo "ERROR: DFE_CLICKHOUSE_MODE is external, so ${dfe_ch_port_var} must be a port number 1-65535 (got '${dfe_ch_port}')" >&2
        exit 1
      fi
    done
    unset dfe_ch_port_var dfe_ch_port
    if [[ "${DFE_CLICKHOUSE_SECURE}" != "true" && "${DFE_CLICKHOUSE_SECURE}" != "false" ]]; then
      echo "ERROR: DFE_CLICKHOUSE_MODE is external, so DFE_CLICKHOUSE_SECURE must be true or false (got '${DFE_CLICKHOUSE_SECURE}')" >&2
      exit 1
    fi
    if [[ -z "${DFE_CLICKHOUSE_USER}" ]]; then
      echo "ERROR: DFE_CLICKHOUSE_MODE is external, so DFE_CLICKHOUSE_USER must name the account the apps connect as" >&2
      exit 1
    fi
    ;;
  *)
    echo "ERROR: DFE_CLICKHOUSE_MODE must be in_cluster or external (got '${DFE_CLICKHOUSE_MODE}')" >&2
    exit 1
    ;;
esac
export DFE_CLICKHOUSE_USER
# external-dns provider name (aws, google, azure, cloudflare, rfc2136, ...);
# "none" deploys no external-dns, because its own default provider is aws and an
# uncredentialled install crash-loops against Route 53 forever (#223).
export DFE_DNS_PROVIDER="${DFE_DNS_PROVIDER:-none}"
# The local target enforces DFE onto its dedicated workers via a HARD nodeSelector
# (argocd/values/local.yaml). Label the nodes by default there so the selector is
# satisfiable; a shared/customer cluster labels its own nodes at provisioning.
# Deliberately NARROWER than dfe_cloud_programs_loadbalancers: that one asks who
# programs a LoadBalancer, this one asks whether every node in the cluster is
# ours to label, and on a shared on-prem cluster it is not.
DFE_LABEL_WORKLOAD_NODES="${DFE_LABEL_WORKLOAD_NODES:-$([[ "${DFE_CLOUD:-}" == "local" ]] && echo true || echo false)}"
# The certified stack version; empty when a bare bootstrap names none, and the
# engine then falls back to the deploy repo's pins.
export DFE_STACK_VERSION="${DFE_STACK_VERSION:-}"
# Front-door addresses; empty renders a blank annotation and the pool chooses.
export DFE_GATEWAY_IP="${DFE_GATEWAY_IP:-}"
export DFE_RECEIVER_IP="${DFE_RECEIVER_IP:-}"
# DFE's monitoring goes to its own OTel feed and HyperDX, never CloudWatch --
# otel is the default sink a cloud root renders, and cloudwatch is the opt-in
# AWS-native path.
export DFE_TELEMETRY_SINK="${DFE_TELEMETRY_SINK:-}"
export DFE_KAFKA_BROKER_LOG_BUCKET="${DFE_KAFKA_BROKER_LOG_BUCKET:-}"
export DFE_CLOUDTRAIL_BUCKET="${DFE_CLOUDTRAIL_BUCKET:-}"
# The infra provider's own logs, read by the otel collector's provider-logs workload.
# Empty renders no workload.
export DFE_PROVIDER_LOGS_FLAVOUR="${DFE_PROVIDER_LOGS_FLAVOUR:-}"
export DFE_EKS_AUDIT_LOG_GROUP="${DFE_EKS_AUDIT_LOG_GROUP:-}"
export DFE_CLOUDTRAIL_LOG_GROUP="${DFE_CLOUDTRAIL_LOG_GROUP:-}"
# The EKS cluster name for the LBC appset's cluster_name annotation, rendered only when set.
export DFE_KUBE_CLUSTER_NAME="${DFE_KUBE_CLUSTER_NAME:-}"
export DFE_KUBE_CLUSTER_NAME_ANNOTATION="${DFE_KUBE_CLUSTER_NAME:+dfe.hyperi.io/cluster_name: \"${DFE_KUBE_CLUSTER_NAME}\"}"
# The EKS cluster's VPC id for the LBC appset's vpcId annotation, rendered only when set.
export DFE_VPC_ID="${DFE_VPC_ID:-}"
export DFE_VPC_ID_ANNOTATION="${DFE_VPC_ID:+dfe.hyperi.io/vpc_id: \"${DFE_VPC_ID}\"}"
# The cluster's own pod and Service ranges, each rendered only when set.
export DFE_POD_CIDR="${DFE_POD_CIDR:-}"
# Kubernetes 1.33 up serves its Service range. The first IPv4 one, or nothing on an older cluster.
export DFE_SERVICE_CIDR="${DFE_SERVICE_CIDR:-$(kubectl get servicecidrs kubernetes -o 'jsonpath={range .spec.cidrs[*]}{@}{"\n"}{end}' 2>/dev/null | grep -F -m 1 . || true)}"
# Each lands as one ipBlock except entry, which Kubernetes refuses unless it sits strictly inside 0.0.0.0/0.
dfe_cidr_re='^([0-9]{1,3}\.){3}[0-9]{1,3}/([1-9]|[12][0-9]|3[0-2])$'
for dfe_range_var in DFE_POD_CIDR DFE_SERVICE_CIDR; do
  dfe_range="${!dfe_range_var}"
  if [[ -n "${dfe_range}" && ! "${dfe_range}" =~ ${dfe_cidr_re} ]]; then
    echo "ERROR: ${dfe_range_var} must be one IPv4 CIDR with a prefix of /1 to /32 (got '${dfe_range}') -- network-policies carves it out of every internet allow as a single ipBlock except entry" >&2
    exit 1
  fi
done
unset dfe_cidr_re dfe_range_var dfe_range
export DFE_POD_CIDR_ANNOTATION="${DFE_POD_CIDR:+dfe.hyperi.io/pod_cidr: \"${DFE_POD_CIDR}\"}"
export DFE_SERVICE_CIDR_ANNOTATION="${DFE_SERVICE_CIDR:+dfe.hyperi.io/service_cidr: \"${DFE_SERVICE_CIDR}\"}"
# The ClickHouse object-store bucket URL for the clickhouse-cluster chart's
# clickhouse.objectStore.endpoint, rendered only when set -- empty on every
# cloud but AWS, whose root always provisions a bucket.
export DFE_CLICKHOUSE_OBJECT_STORE_ENDPOINT="${DFE_CLICKHOUSE_OBJECT_STORE_ENDPOINT:-}"
export DFE_CLICKHOUSE_OBJECT_STORE_ENDPOINT_ANNOTATION="${DFE_CLICKHOUSE_OBJECT_STORE_ENDPOINT:+dfe.hyperi.io/clickhouse_object_store_endpoint: \"${DFE_CLICKHOUSE_OBJECT_STORE_ENDPOINT}\"}"
# The node-pools chart's three cluster facts, each rendered only when set --
# empty on a non-AWS cloud, where Karpenter does not run.
export DFE_KARPENTER_DISCOVERY_TAG="${DFE_KARPENTER_DISCOVERY_TAG:-}"
export DFE_KARPENTER_DISCOVERY_TAG_ANNOTATION="${DFE_KARPENTER_DISCOVERY_TAG:+dfe.hyperi.io/karpenter_discovery_tag: \"${DFE_KARPENTER_DISCOVERY_TAG}\"}"
export DFE_KARPENTER_INSTANCE_PROFILE="${DFE_KARPENTER_INSTANCE_PROFILE:-}"
export DFE_KARPENTER_INSTANCE_PROFILE_ANNOTATION="${DFE_KARPENTER_INSTANCE_PROFILE:+dfe.hyperi.io/karpenter_instance_profile: \"${DFE_KARPENTER_INSTANCE_PROFILE}\"}"
export DFE_KARPENTER_KMS_KEY_ID="${DFE_KARPENTER_KMS_KEY_ID:-}"
export DFE_KARPENTER_KMS_KEY_ID_ANNOTATION="${DFE_KARPENTER_KMS_KEY_ID:+dfe.hyperi.io/karpenter_kms_key_id: \"${DFE_KARPENTER_KMS_KEY_ID}\"}"
# dfe-engine's store prefix and key, each rendered only when set (AWS alone).
export DFE_ENGINE_SECRETS_PREFIX="${DFE_ENGINE_SECRETS_PREFIX:-}"
export DFE_ENGINE_SECRETS_PREFIX_ANNOTATION="${DFE_ENGINE_SECRETS_PREFIX:+dfe.hyperi.io/engine_secrets_prefix: \"${DFE_ENGINE_SECRETS_PREFIX}\"}"
export DFE_KMS_KEY_ARN="${DFE_KMS_KEY_ARN:-}"
export DFE_KMS_KEY_ARN_ANNOTATION="${DFE_KMS_KEY_ARN:+dfe.hyperi.io/kms_key_arn: \"${DFE_KMS_KEY_ARN}\"}"
# The registry cache's node script, base64, rendered only when the cloud root caches anything.
export DFE_NODE_USER_DATA="${DFE_NODE_USER_DATA:-}"
export DFE_NODE_USER_DATA_ANNOTATION="${DFE_NODE_USER_DATA:+dfe.hyperi.io/node_user_data: \"${DFE_NODE_USER_DATA}\"}"
# The in-cluster toolbox pod's dial facts (deployment.yaml's toolbox.pod.*,
# render_dial.py's DFE_TOOLBOX_POD_* keys). Unlike the karpenter facts above,
# these are not conditional on AWS -- the chart deploys on every cloud -- so
# they always render, defaulted to the chart's own off state rather than
# omitted, and carried straight through as the literal text a real YAML
# parser reads as a boolean (or an empty/numeric string for ttlSeconds).
export DFE_TOOLBOX_POD_ENABLED="${DFE_TOOLBOX_POD_ENABLED:-false}"
export DFE_TOOLBOX_POD_KUBE_API_ACCESS="${DFE_TOOLBOX_POD_KUBE_API_ACCESS:-false}"
export DFE_TOOLBOX_POD_IDLE_SECONDS="${DFE_TOOLBOX_POD_IDLE_SECONDS:-}"
export DFE_TOOLBOX_POD_IDLE_WARN_SECONDS="${DFE_TOOLBOX_POD_IDLE_WARN_SECONDS:-300}"
export DFE_TOOLBOX_POD_IDLE_DRY_RUN="${DFE_TOOLBOX_POD_IDLE_DRY_RUN:-false}"
export DFE_TOOLBOX_POD_TTL_SECONDS="${DFE_TOOLBOX_POD_TTL_SECONDS:-}"
# The edge module's whole-module switch (deployment.yaml's edge.enabled,
# render_dial.py's DFE_EDGE_ENABLED). ON by default, because a deployment with
# no door reaches nothing from outside the cluster; "false" leaves
# appsets/layer2-edge.yaml generating nothing at all. Always rendered, so the
# gate's Exists test is satisfied on every cluster this bootstrap writes.
export DFE_EDGE_ENABLED="${DFE_EDGE_ENABLED:-true}"
if [[ "${DFE_EDGE_ENABLED}" != "true" && "${DFE_EDGE_ENABLED}" != "false" ]]; then
  echo "ERROR: DFE_EDGE_ENABLED must be true or false (got '${DFE_EDGE_ENABLED}')" >&2
  exit 1
fi
# The fleet tunnel's own address: the forwarder's Elastic IP on AWS
# (terraform/modules/edge/aws), the one the tunnel's LoadBalancer asks for elsewhere.
# The zone is where the AWS forwarder sits. Either renders blank when empty.
export DFE_TUNNEL_ADDRESS="${DFE_TUNNEL_ADDRESS:-}"
export DFE_TUNNEL_ADDRESS_ANNOTATION="${DFE_TUNNEL_ADDRESS:+dfe.hyperi.io/tunnel_address: \"${DFE_TUNNEL_ADDRESS}\"}"
export DFE_TUNNEL_POOL_ENTRY="${DFE_TUNNEL_ADDRESS:+- \"${DFE_TUNNEL_ADDRESS}/32\"}"
export DFE_TUNNEL_ZONE="${DFE_TUNNEL_ZONE:-}"
export DFE_TUNNEL_ZONE_ANNOTATION="${DFE_TUNNEL_ZONE:+dfe.hyperi.io/tunnel_zone: \"${DFE_TUNNEL_ZONE}\"}"
# The addresses this deployment reaches its own gateway from, and the CDN ranges
# in front of it, comma-separated. Who else may reach each surface is the gateway
# chart's exposure.groups, set in the deploy repo, never here.
# Spaces stripped, because layer2-edge.yaml splits the value on commas alone.
DFE_EDGE_SELF_RANGES="${DFE_EDGE_SELF_RANGES:-}"
export DFE_EDGE_SELF_RANGES="${DFE_EDGE_SELF_RANGES// /}"
export DFE_EDGE_TRUSTED_PROXY_CIDRS="${DFE_EDGE_TRUSTED_PROXY_CIDRS:-}"
# Every web exposure group admits the self ranges, so a /0 would open them all.
dfe_self_ranges=()
IFS=',' read -r -a dfe_self_ranges <<< "${DFE_EDGE_SELF_RANGES}"
for dfe_self_range in "${dfe_self_ranges[@]}"; do
  if [[ "${dfe_self_range// /}" == */0 ]]; then
    echo "ERROR: DFE_EDGE_SELF_RANGES carries ${dfe_self_range// /}, which is every address -- it names the cluster's own egress, and every web exposure group on the gateway admits it, so a /0 opens dfe-ui, the engine API and the admin UIs to the internet. Name the egress addresses themselves" >&2
    exit 1
  fi
done
# Every peer inside a /0 is trusted, so Envoy takes the client from the leftmost
# X-Forwarded-For entry, which the caller writes.
dfe_trusted_cidrs=()
IFS=',' read -r -a dfe_trusted_cidrs <<< "${DFE_EDGE_TRUSTED_PROXY_CIDRS}"
for dfe_trusted_cidr in "${dfe_trusted_cidrs[@]}"; do
  if [[ "${dfe_trusted_cidr// /}" == */0 ]]; then
    echo "ERROR: DFE_EDGE_TRUSTED_PROXY_CIDRS carries ${dfe_trusted_cidr// /}, which trusts every address -- Envoy then takes the client from the leftmost X-Forwarded-For entry, which the caller writes, so a /0 trusted list makes the fence a header the client sets. Name only the ranges of the CDN or other L7 proxy in front" >&2
    exit 1
  fi
done
export DFE_EDGE_SELF_RANGES_ANNOTATION="${DFE_EDGE_SELF_RANGES:+dfe.hyperi.io/edge_self_ranges: \"${DFE_EDGE_SELF_RANGES}\"}"
export DFE_EDGE_TRUSTED_PROXY_CIDRS_ANNOTATION="${DFE_EDGE_TRUSTED_PROXY_CIDRS:+dfe.hyperi.io/edge_trusted_proxy_cidrs: \"${DFE_EDGE_TRUSTED_PROXY_CIDRS}\"}"
# The Elastic IPs the cloud root allocated for the receiver's NLB and the public
# subnets they sit in, comma-separated and in the same order. Empty off AWS and
# with the root's edge.receiver.eips off. Spaces stripped, because
# layer2-apps.yaml splits each value on commas alone.
DFE_RECEIVER_EIP_ALLOCATIONS="${DFE_RECEIVER_EIP_ALLOCATIONS:-}"
export DFE_RECEIVER_EIP_ALLOCATIONS="${DFE_RECEIVER_EIP_ALLOCATIONS// /}"
DFE_RECEIVER_SUBNETS="${DFE_RECEIVER_SUBNETS:-}"
export DFE_RECEIVER_SUBNETS="${DFE_RECEIVER_SUBNETS// /}"
# The controller pairs allocation and subnet by position, so two lists of
# different lengths would fail the NLB at creation.
dfe_receiver_eips=()
dfe_receiver_subnets=()
IFS=',' read -r -a dfe_receiver_eips <<< "${DFE_RECEIVER_EIP_ALLOCATIONS}"
IFS=',' read -r -a dfe_receiver_subnets <<< "${DFE_RECEIVER_SUBNETS}"
if [[ "${#dfe_receiver_eips[@]}" -ne "${#dfe_receiver_subnets[@]}" ]]; then
  echo "ERROR: DFE_RECEIVER_EIP_ALLOCATIONS names ${#dfe_receiver_eips[@]} Elastic IP(s) and DFE_RECEIVER_SUBNETS ${#dfe_receiver_subnets[@]} subnet(s) -- the AWS Load Balancer Controller takes one allocation per subnet, in the same order. Re-read both from the same tofu output" >&2
  exit 1
fi
export DFE_RECEIVER_EIP_ALLOCATIONS_ANNOTATION="${DFE_RECEIVER_EIP_ALLOCATIONS:+dfe.hyperi.io/receiver_eip_allocations: \"${DFE_RECEIVER_EIP_ALLOCATIONS}\"}"
export DFE_RECEIVER_SUBNETS_ANNOTATION="${DFE_RECEIVER_SUBNETS:+dfe.hyperi.io/receiver_subnets: \"${DFE_RECEIVER_SUBNETS}\"}"
# Deployment-wide retention, defaulted so the annotation always renders and the
# operator sees the value this deploy commits to. Whole days; 0 = no default TTL.
export DFE_CLICKHOUSE_DEFAULT_TTL_DAYS="${DFE_CLICKHOUSE_DEFAULT_TTL_DAYS:-90}"
if ! [[ "${DFE_CLICKHOUSE_DEFAULT_TTL_DAYS}" =~ ^[0-9]+$ ]]; then
  echo "ERROR: DFE_CLICKHOUSE_DEFAULT_TTL_DAYS must be a whole number of days (got '${DFE_CLICKHOUSE_DEFAULT_TTL_DAYS}')" >&2
  exit 1
fi
echo "Default retention: ${DFE_CLICKHOUSE_DEFAULT_TTL_DAYS} day(s) for every time-series table (DFE_CLICKHOUSE_DEFAULT_TTL_DAYS; 0 = none)"
# One cluster runs one profile at a time, so the profile tags the domain and no
# two deployments publish the same hostname. dfe-ops refuses an explicit
# DFE_DOMAIN that contradicts a declared base; a bare bootstrap trusts it.
# A Kubernetes deploy that names no profile gets the HA tier on the bus.
export DFE_PROFILE="${DFE_PROFILE:-scale}"
if [[ -z "${DFE_DOMAIN:-}" && -n "${DFE_BASE_DOMAIN:-}" ]]; then
  export DFE_DOMAIN="${DFE_PROFILE}.${DFE_BASE_DOMAIN}"
  echo "Domain derived from DFE_BASE_DOMAIN: ${DFE_DOMAIN}"
fi
missing=()
for var in "${required_vars[@]}"; do
  [[ -z "${!var:-}" ]] && missing+=("$var")
done
if [[ ${#missing[@]} -gt 0 ]]; then
  echo "ERROR: Missing required environment variables: ${missing[*]}" >&2
  exit 1
fi

# The dfe-ui Playwright suite's e2e posture (dfe-ops stack-deploy --e2e): the
# engine runs as DFE_ENV=test with its unauthenticated /api/e2e seed routes, which
# wipe and reseed every account. Written on every cluster secret, false included,
# so a redeploy without it turns the routes off rather than inheriting them.
export DFE_E2E_SERVER="${DFE_E2E_SERVER:-false}"
case "${DFE_E2E_SERVER}" in
  true)
    # The engine's own dev-posture list (dfe-engine settings.is_dev_posture).
    case "${DFE_ENV}" in
      dev|development|local|test|ci) ;;
      *)
        echo "ERROR: DFE_E2E_SERVER=true needs a dev posture, and DFE_ENV is '${DFE_ENV}'." >&2
        echo "       The e2e seed routes wipe every account, so they never go on a deployment anyone keeps." >&2
        exit 1
        ;;
    esac
    echo "E2E posture: ON -- the engine runs as DFE_ENV=test with its /api/e2e seed routes"
    ;;
  false) ;;
  *)
    echo "ERROR: DFE_E2E_SERVER must be true or false (got '${DFE_E2E_SERVER}')" >&2
    exit 1
    ;;
esac

# Every appset layers argocd/values/<cloud>.yaml over common.yaml, so a cloud
# with no overlay deploys chart defaults and says nothing (dfe-infra#130).
DFE_CLOUD_VALUES="${REPO_ROOT}/argocd/values/${DFE_CLOUD}.yaml"
if [[ ! -f "${DFE_CLOUD_VALUES}" ]]; then
  echo "ERROR: DFE_CLOUD=${DFE_CLOUD} has no overlay at ${DFE_CLOUD_VALUES}" >&2
  echo "       Without it every chart takes its own defaults -- no storage class," >&2
  echo "       no Service type, no per-cloud identity -- and nothing reports it." >&2
  echo "       Add the overlay, or correct DFE_CLOUD -- the ones that exist are the" >&2
  echo "       non-profile files in ${REPO_ROOT}/argocd/values/." >&2
  exit 1
fi
echo "Cloud overlay: ${DFE_CLOUD_VALUES}"

# Where resolve_sizing.py wrote its artefacts -- `sizing/` hangs off the
# resolver's own --out, not off the repo root. docs/deployment/<cloud>.md tells
# an operator to resolve with --out terraform/environments/<cloud>, so that is
# the default wherever such a root exists; a resolve run anywhere else sets
# DFE_SIZING_DIR to whatever --out pointed at.
DFE_SIZING_DIR_DEFAULT="${REPO_ROOT}"
if [[ -d "${REPO_ROOT}/terraform/environments/${DFE_CLOUD}" ]]; then
  DFE_SIZING_DIR_DEFAULT="${REPO_ROOT}/terraform/environments/${DFE_CLOUD}"
fi
export DFE_SIZING_DIR="${DFE_SIZING_DIR:-${DFE_SIZING_DIR_DEFAULT}}"
echo "Sizing artefacts: ${DFE_SIZING_DIR}"

# The node pools, from the resolver's own one-line JSON artefact. The
# node-pools chart refuses a Karpenter cluster without them. An explicit
# DFE_NODE_POOLS wins, for a deployment whose resolve ran elsewhere.
DFE_NODE_POOLS_FILE="${DFE_SIZING_DIR}/sizing/${DFE_PROFILE}.pools.json"
if [[ -z "${DFE_NODE_POOLS:-}" && -f "${DFE_NODE_POOLS_FILE}" ]]; then
  DFE_NODE_POOLS="$(tr -d '\n' < "${DFE_NODE_POOLS_FILE}")"
  echo "Node pools: ${DFE_NODE_POOLS_FILE}"
fi
export DFE_NODE_POOLS="${DFE_NODE_POOLS:-}"
# A cluster with any of the three Karpenter facts is a cluster running the
# controller, and the pools are the only thing that tells it what it may launch.
# Refused here rather than left for the chart to fail at sync.
if [[ -n "${DFE_KARPENTER_DISCOVERY_TAG:-}${DFE_KARPENTER_INSTANCE_PROFILE:-}${DFE_KARPENTER_KMS_KEY_ID:-}" && -z "${DFE_NODE_POOLS}" ]]; then
  echo "ERROR: this cluster runs Karpenter and no NodePools were found." >&2
  echo "       Looked for: ${DFE_NODE_POOLS_FILE}" >&2
  echo "       Resolve them with scripts/resolve_sizing.py --out ${DFE_SIZING_DIR}," >&2
  echo "       or set DFE_SIZING_DIR to wherever that resolve's --out pointed." >&2
  exit 1
fi
# A single quote inside the JSON would close the YAML scalar early, so double it
# -- YAML's own escape for a quote inside a single-quoted scalar.
# shellcheck disable=SC2034 # read on the next line, inside a double-quoted expansion
DFE_NODE_POOLS_YAML="${DFE_NODE_POOLS//\'/\'\'}"
# shellcheck disable=SC2016 # the single quotes sit inside double quotes, so the variable expands
export DFE_NODE_POOLS_ANNOTATION="${DFE_NODE_POOLS:+dfe.hyperi.io/node_pools: '${DFE_NODE_POOLS_YAML}'}"
# ClickHouse's storage model and cache placement, from the same resolve, quoted
# the same way as the pools. An explicit DFE_CLICKHOUSE_STORAGE wins.
DFE_CLICKHOUSE_STORAGE_FILE="${DFE_SIZING_DIR}/sizing/${DFE_PROFILE}.clickhouse-storage.json"
if [[ -z "${DFE_CLICKHOUSE_STORAGE:-}" && -f "${DFE_CLICKHOUSE_STORAGE_FILE}" ]]; then
  DFE_CLICKHOUSE_STORAGE="$(tr -d '\n' < "${DFE_CLICKHOUSE_STORAGE_FILE}")"
  echo "ClickHouse storage: ${DFE_CLICKHOUSE_STORAGE_FILE}"
fi
export DFE_CLICKHOUSE_STORAGE="${DFE_CLICKHOUSE_STORAGE:-}"
# shellcheck disable=SC2034 # read on the next line, inside a double-quoted expansion
DFE_CLICKHOUSE_STORAGE_YAML="${DFE_CLICKHOUSE_STORAGE//\'/\'\'}"
# shellcheck disable=SC2016 # the single quotes sit inside double quotes, so the variable expands
export DFE_CLICKHOUSE_STORAGE_ANNOTATION="${DFE_CLICKHOUSE_STORAGE:+dfe.hyperi.io/clickhouse_storage: '${DFE_CLICKHOUSE_STORAGE_YAML}'}"
# The resolver's Kafka and ClickHouse sizing, which layer2-data reads from the
# deploy repo's sizing/ under its infra/ overlays. [4c/7] seeds a bundled repo.
DFE_SIZING_BASE_FILE="${DFE_SIZING_DIR}/sizing/${DFE_PROFILE}.data-charts.values.yaml"
if [[ -f "${DFE_SIZING_BASE_FILE}" ]]; then
  echo "Data-chart sizing: ${DFE_SIZING_BASE_FILE}"
fi
# The gated Karpenter alias layer2-platform reads, and the image record the next
# resolve holds from. [4c/7] seeds both into a bundled repo.
DFE_NODE_POOLS_VALUES_FILE="${DFE_SIZING_DIR}/sizing/node-pools.values.yaml"
DFE_NODE_IMAGES_FILE="${DFE_SIZING_DIR}/sizing/node-images.json"
if [[ -f "${DFE_NODE_POOLS_VALUES_FILE}" ]]; then
  echo "Node images: ${DFE_NODE_POOLS_VALUES_FILE}"
elif [[ "${DFE_CLOUD}" == "aws" ]]; then
  # Without the overlay Karpenter silently takes the chart's default alias.
  echo "NOTE: no ${DFE_NODE_POOLS_VALUES_FILE}, so Karpenter runs the node-pools chart's default image, not a gated one."
  echo "      Write it with: python3 scripts/resolve_sizing.py images --dial <deployment.yaml> --out ${DFE_SIZING_DIR}"
fi
# A test run's id and expiry as one line of JSON, quoted the same way as the pools.
export DFE_RUN_TAGS="${DFE_RUN_TAGS:-}"
# shellcheck disable=SC2034 # read on the next line, inside a double-quoted expansion
DFE_RUN_TAGS_YAML="${DFE_RUN_TAGS//\'/\'\'}"
# shellcheck disable=SC2016 # the single quotes sit inside double quotes, so the variable expands
export DFE_RUN_TAGS_ANNOTATION="${DFE_RUN_TAGS:+dfe.hyperi.io/run_tags: '${DFE_RUN_TAGS_YAML}'}"
# The cloud root's whole tag set as one line of JSON, quoted the same way as the pools.
export DFE_RESOURCE_TAGS="${DFE_RESOURCE_TAGS:-}"
# shellcheck disable=SC2034 # read on the next line, inside a double-quoted expansion
DFE_RESOURCE_TAGS_YAML="${DFE_RESOURCE_TAGS//\'/\'\'}"
# shellcheck disable=SC2016 # the single quotes sit inside double quotes, so the variable expands
export DFE_RESOURCE_TAGS_ANNOTATION="${DFE_RESOURCE_TAGS:+dfe.hyperi.io/resource_tags: '${DFE_RESOURCE_TAGS_YAML}'}"

echo "==> [0a/7] On-prem node-capacity preflight"
# DFE_CLOUD=local is this script's own token for "we do not create these
# nodes" (see the header's DFE_CLOUD comment) -- the same on-prem nodes
# sizing/targets/onprem.yaml and compute-shapes.yaml's onprem stub call
# `cloud: onprem`. resolve_sizing.py writes the demand only for that cloud, so
# a nodes.json existing at all already means this deployment is on-prem; a
# cloud that creates its own nodes never gets one and this step is a no-op.
DFE_SIZING_NODES_FILE="${DFE_SIZING_DIR}/sizing/${DFE_PROFILE}.nodes.json"
if [[ "${DFE_CLOUD}" == "local" && -f "${DFE_SIZING_NODES_FILE}" ]]; then
  echo "  Checking ${DFE_SIZING_NODES_FILE} against the cluster's real nodes..."
  if ! python3 "${SCRIPT_DIR}/../scripts/check_node_capacity.py" \
      --nodes-file "${DFE_SIZING_NODES_FILE}" \
      ${KUBECONFIG:+--kubeconfig "${KUBECONFIG}"}; then
    echo "ERROR: the cluster's real nodes fall short of the sizing demand -- see the table above." >&2
    echo "       Add capacity, correct the dial and re-resolve, or set DFE_SIZING_OVERRIDE=1 to" >&2
    echo "       accept it and continue (the warning still stands: the broker gives first)." >&2
    exit 1
  fi
elif [[ "${DFE_CLOUD}" == "local" ]]; then
  echo "  No ${DFE_SIZING_NODES_FILE} -- nothing to check, skipping"
else
  echo "  DFE_CLOUD=${DFE_CLOUD} creates its own nodes -- nothing to check, skipping"
fi

# A private mirror's pull secret, which every pod names; empty when step [4b/7]
# creates none, so the appsets that read it back never name a missing secret.
export DFE_IMAGE_PULL_SECRET="${DFE_PULL_SECRET_TOKEN:+ghcr-pull-secret}"
# The credential is for the registry the dfe-* images come from, so its server
# defaults to DFE_REGISTRY's host rather than to one fixed registry.
DFE_PULL_SECRET_SERVER="${DFE_PULL_SECRET_SERVER:-${DFE_REGISTRY%%/*}}"

# Deploy repo (dfe-engine writes config, Argo watches). Any git PROVIDER works:
# external git (GitHub ~85% / GitLab ~10%) is PRIMARY; the in-cluster Forgejo
# fallback (~5%, tyre-kicking/air-gapped) is used ONLY when no external URL is
# given. If DFE_CONFIG_REPO_URL is set -> external mode (deployer also supplies
# creds, see [4d] below); unset -> bundled Forgejo fallback.
export DFE_CONFIG_REPO_REVISION="${DFE_CONFIG_REPO_REVISION:-main}"
# Admin user owns the bundled deploy repo (fallback path only). The engine's
# DFE_ENGINE_GITOPS_REPO_URL is injected from the config_repo_url annotation by the
# layer2-apps appset, so it tracks this URL automatically -- no manual
# owner-matching to keep in sync, and the engine cannot write a different repo
# than Argo reads.
FORGEJO_ADMIN_USER="${DFE_FORGEJO_ADMIN_USER:-dfe-admin}"
if [[ -n "${DFE_CONFIG_REPO_URL:-}" ]]; then
  export DFE_BUNDLED_DEPLOY_REPO="false"
  echo "Deploy repo: EXTERNAL git (${DFE_CONFIG_REPO_URL}) -- no in-cluster server."
else
  export DFE_CONFIG_REPO_URL="http://dfe-forgejo.forgejo.svc.cluster.local:3000/${FORGEJO_ADMIN_USER}/deploy.git"
  export DFE_BUNDLED_DEPLOY_REPO="true"
  echo "Deploy repo: FALLBACK in-cluster Forgejo (no external git supplied)."
fi

# Add Helm repos (idempotent)
echo "==> [0/7] Adding Helm repositories"
run helm repo add jetstack https://charts.jetstack.io 2>/dev/null || true
run helm repo add external-secrets https://charts.external-secrets.io 2>/dev/null || true
run helm repo add argo https://argoproj.github.io/argo-helm 2>/dev/null || true
run helm repo add metallb https://metallb.github.io/metallb 2>/dev/null || true
run helm repo update

echo "==> [1/7] Applying ArgoCD namespace + cluster secret"
# Ahead of the cluster secret, whose kafka_tls12 annotation rolls every Kafka client onto this file.
kubectl create namespace "${DFE_NAMESPACE}" --dry-run=client -o yaml | run kubectl apply -f -
if [[ "${DFE_KAFKA_TLS12}" == "true" ]]; then
  run kubectl -n "${DFE_NAMESPACE}" apply -f "${TEMPLATES_DIR}/kafka-openssl-tls12.yaml"
  echo "  Kafka on TLS 1.2: ConfigMap dfe-kafka-openssl-tls12 in ${DFE_NAMESPACE} holds every Kafka client's OPENSSL_CONF"
else
  run kubectl -n "${DFE_NAMESPACE}" delete configmap dfe-kafka-openssl-tls12 --ignore-not-found
fi
if [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
  echo "[DRY-RUN] kubectl create namespace argocd --dry-run=client -o yaml | kubectl apply -f -"
  echo "[DRY-RUN] python3 render_env.py < ${TEMPLATES_DIR}/cluster-secret.yaml.tpl | kubectl annotate --local -f - dfe.hyperi.io/e2e_server=${DFE_E2E_SERVER} --overwrite -o yaml | kubectl apply --server-side --field-manager=dfe-bootstrap --force-conflicts -f -"
else
  kubectl create namespace argocd --dry-run=client -o yaml | kubectl apply -f -
  # The e2e posture rides on the rendered secret, under the key the layer2-apps
  # appset hands dfe-engine as e2eServer.
  python3 "${SCRIPT_DIR}/render_env.py" < "${TEMPLATES_DIR}/cluster-secret.yaml.tpl" \
    | kubectl annotate --local -f - "dfe.hyperi.io/e2e_server=${DFE_E2E_SERVER}" --overwrite -o yaml \
    | dfe_apply_secret
fi

echo "==> [1b/7] StorageClass (detect-or-install)"
# DFE assumes only a bare cluster, and the cluster shows up in one of four
# states:
#   1. a default StorageClass already exists            -> ADOPT it
#   2. StorageClass(es) exist, none default              -> AWS: use DFE_STORAGE_CLASS;
#      on-prem: mark DFE_STORAGE_CLASS default, or stop when it names none
#   3. no StorageClass at all (bare RKE2)                 -> INSTALL
#      local-path-provisioner (pinned) and mark it default, so the data pods'
#      PVCs (CH/Gitea/DocumentDB) can bind with no deployer input
#   4. DFE_CLOUD=aws and DFE_STORAGE_CLASS still does not exist after the
#      above -- EKS 1.30+ ships gp2 with no default, and the aws-ebs-csi-driver
#      add-on makes gp3 POSSIBLE but creates no StorageClass object of its own
#                                                         -> CREATE it (checked
#      after this if/elif/else, once the state above is known)
if kubectl get storageclass -o jsonpath='{range .items[*]}{.metadata.annotations.storageclass\.kubernetes\.io/is-default-class}{"\n"}{end}' 2>/dev/null | grep -q true; then
  echo "  default StorageClass present -> ADOPT"
elif [[ -n "$(kubectl get storageclass -o name 2>/dev/null)" ]]; then
  if [[ "${DFE_CLOUD}" == "aws" ]]; then
    echo "  StorageClass(es) present, none default -> using DFE_STORAGE_CLASS=${DFE_STORAGE_CLASS}"
  elif [[ -n "${DFE_STORAGE_CLASS}" ]] && kubectl get storageclass "${DFE_STORAGE_CLASS}" >/dev/null 2>&1; then
    echo "  StorageClass(es) present, none default -> marking DFE_STORAGE_CLASS=${DFE_STORAGE_CLASS} default"
    run kubectl patch storageclass "${DFE_STORAGE_CLASS}" -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}'
  else
    echo "ERROR: StorageClass(es) present but none is the default, and DFE_STORAGE_CLASS names none of them." >&2
    echo "  DFE's volumes ask for the cluster default. Mark one: kubectl patch storageclass <name> -p '{\"metadata\":{\"annotations\":{\"storageclass.kubernetes.io/is-default-class\":\"true\"}}}'" >&2
    echo "  or set DFE_STORAGE_CLASS to one of: $(kubectl get storageclass -o name | sed 's|storageclass.storage.k8s.io/||' | tr '\n' ' ')" >&2
    exit 1
  fi
else
  echo "  no StorageClass -> INSTALL local-path-provisioner ${LOCAL_PATH_VERSION}"
  # Upstream's manifest names the provisioner by tag; it is pinned by digest before any pod can pull it.
  local_path_digest=$(python3 "${SCRIPT_DIR}/read_versions.py" "${version_args[@]}" services-digests.local-path-provisioner)
  if [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
    echo "[DRY-RUN] local_path_image.py --version ${LOCAL_PATH_VERSION} --digest ${local_path_digest} | kubectl apply -f -"
  else
    python3 "${SCRIPT_DIR}/local_path_image.py" --version "${LOCAL_PATH_VERSION}" --digest "${local_path_digest}" \
      | kubectl apply -f -
  fi
  run kubectl -n local-path-storage rollout status deployment/local-path-provisioner --timeout=120s
  run kubectl patch storageclass local-path -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}'
  # Upstream's helper pod names busybox with no tag; ours pins it by digest (services.busybox).
  if [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
    echo "[DRY-RUN] patch local-path-config helperPod.yaml <- ${TEMPLATES_DIR}/local-path-helper-pod.yaml"
  else
    kubectl -n local-path-storage patch configmap local-path-config \
      --type merge -p "$(python3 -c 'import json,sys; print(json.dumps({"data": {"helperPod.yaml": sys.stdin.read()}}))' <"${TEMPLATES_DIR}/local-path-helper-pod.yaml")"
  fi
  # Upstream hands every node /opt/local-path-provisioner, so on a node whose data
  # disk is mounted elsewhere every PV lands on the root filesystem.
  if [[ -n "${DFE_LOCAL_PATH_DIR:-}" ]]; then
    echo "  local-path volumes -> ${DFE_LOCAL_PATH_DIR}"
    if [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
      echo "[DRY-RUN] patch local-path-config config.json nodePathMap -> ${DFE_LOCAL_PATH_DIR}"
    else
      local_path_config="$(kubectl -n local-path-storage get configmap local-path-config \
        -o jsonpath='{.data.config\.json}' \
        | python3 "${SCRIPT_DIR}/local_path_dir.py" --dir "${DFE_LOCAL_PATH_DIR}")"
      kubectl -n local-path-storage patch configmap local-path-config \
        --type merge -p "$(python3 -c 'import json,sys; print(json.dumps({"data": {"config.json": sys.stdin.read()}}))' <<<"${local_path_config}")"
    fi
  fi
  # The provisioner loads helperPod.yaml and config.json at start and re-reads them only on a 30s poll after the kubelet syncs the mount.
  run kubectl -n local-path-storage rollout restart deployment/local-path-provisioner
  run kubectl -n local-path-storage rollout status deployment/local-path-provisioner --timeout=120s
fi
# Case 4: AWS-only, and independent of which branch above ran -- EKS 1.30+
# ships gp2 with no default, so DFE_STORAGE_CLASS (gp3) can still be missing
# after the detect logic decides "use it as-is". Create the free-tier baseline
# so the data pods' PVCs have something to bind to with no deployer input.
if [[ "${DFE_CLOUD}" == "aws" ]] && ! kubectl get storageclass "${DFE_STORAGE_CLASS}" >/dev/null 2>&1; then
  # Re-read the default AFTER the branches above, because branch 3 marks the
  # local-path class it installs. Claiming default on top of an existing one
  # gives the cluster two, and since Kubernetes 1.26 the newest wins -- which
  # would re-point every unannotated PVC in the cluster, DFE's or not.
  if kubectl get storageclass -o jsonpath='{range .items[*]}{.metadata.annotations.storageclass\.kubernetes\.io/is-default-class}{"\n"}{end}' 2>/dev/null | grep -q true; then
    export DFE_STORAGE_CLASS_IS_DEFAULT="false"
  else
    export DFE_STORAGE_CLASS_IS_DEFAULT="true"
  fi
  echo "  AWS: DFE_STORAGE_CLASS=${DFE_STORAGE_CLASS} does not exist -> creating it (gp3, ebs.csi.aws.com, default=${DFE_STORAGE_CLASS_IS_DEFAULT})"
  if [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
    echo "[DRY-RUN] python3 render_env.py < ${TEMPLATES_DIR}/storageclass-aws.yaml.tpl | kubectl apply -f -"
  else
    python3 "${SCRIPT_DIR}/render_env.py" < "${TEMPLATES_DIR}/storageclass-aws.yaml.tpl" | kubectl apply -f -
  fi
fi

echo "==> [1c/7] Node labels (dedicated-worker placement)"
# When a HARD nodeSelector is in play (the local target) the nodes MUST carry the
# dfe.hyperi.io/workload=dfe label or the data pods sit Pending forever. Label here
# as Layer-0 node-prep. Opt-in via DFE_LABEL_WORKLOAD_NODES (default on for local).
if [[ "${DFE_LABEL_WORKLOAD_NODES}" == "true" ]]; then
  run kubectl label nodes --all dfe.hyperi.io/workload=dfe --overwrite
  echo "  Labelled all nodes dfe.hyperi.io/workload=dfe"
else
  echo "  Node labelling skipped (DFE_LABEL_WORKLOAD_NODES=false) -- soft/no placement"
fi

echo "==> [1d/7] Gateway API CRDs (detect-or-install, before cert-manager)"
# cert-manager runs with Gateway API support and exits at start without these, and the operator app ships them only at [7/7].
if [[ "${DFE_FORCE_INSTALL:-false}" != "true" ]] && dfe_have_crd gateways.gateway.networking.k8s.io; then
  echo "  [gateway-api] CRD gateways.gateway.networking.k8s.io present -> ADOPT, skip install"
else
  echo "  [gateway-api] INSTALL the CRDs ${ENVOY_GATEWAY_CHART} ${ENVOY_GATEWAY_VERSION} ships, the release the operator app installs"
  # Applied as Argo's own field manager, so the operator app's sync owns every field and a later chart can drop one.
  if [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
    echo "[DRY-RUN] helm show crds oci://${ENVOY_GATEWAY_OCI_REPO}/${ENVOY_GATEWAY_CHART} --version ${ENVOY_GATEWAY_VERSION} | kubectl apply --server-side --field-manager=argocd-controller --force-conflicts -f -"
  else
    helm show crds "oci://${ENVOY_GATEWAY_OCI_REPO}/${ENVOY_GATEWAY_CHART}" --version "${ENVOY_GATEWAY_VERSION}" \
      | kubectl apply --server-side --field-manager=argocd-controller --force-conflicts -f -
  fi
  run kubectl wait --for condition=Established --timeout=120s \
    crd/gatewayclasses.gateway.networking.k8s.io \
    crd/gateways.gateway.networking.k8s.io \
    crd/httproutes.gateway.networking.k8s.io
fi

echo "==> [2/7] cert-manager (detect-or-install)"
if dfe_should_install cert-manager certificates.cert-manager.io cert-manager cert-manager \
  app.kubernetes.io/name=cert-manager; then
  dfe_release_values cert-manager
  run helm upgrade --install cert-manager jetstack/cert-manager \
    --namespace cert-manager --create-namespace \
    --version "${CERT_MANAGER_VERSION}" \
    ${DFE_RELEASE_VALUES[@]+"${DFE_RELEASE_VALUES[@]}"} \
    --wait --timeout 5m
  run kubectl annotate namespace cert-manager "${DFE_OWNED_ANNOTATION}=true" --overwrite
fi
# Private-CA issuance (the chart's tls.vault issuer mode): seed the AppRole
# SecretID cert-manager authenticates to Vault/OpenBao with. Outside the
# detect-or-install gate so an existing install still gets the secret.
if [[ -n "${DFE_CERTMANAGER_SECRET_ID:-}" ]] && [[ "${DFE_DRY_RUN:-false}" != "true" ]]; then
  kubectl -n cert-manager create secret generic cert-manager-approle \
    --from-file=secretId=<(printf '%s' "${DFE_CERTMANAGER_SECRET_ID}") \
    --dry-run=client -o yaml | dfe_apply_secret
  echo "  Seeded cert-manager AppRole SecretID (cert-manager-approle)"
fi

echo "==> [3/7] external-secrets (detect-or-install)"
if dfe_should_install external-secrets clustersecretstores.external-secrets.io external-secrets external-secrets \
  app.kubernetes.io/name=external-secrets; then
  dfe_release_values external-secrets
  run helm upgrade --install external-secrets external-secrets/external-secrets \
    --namespace external-secrets --create-namespace \
    --version "${EXTERNAL_SECRETS_VERSION}" \
    ${DFE_RELEASE_VALUES[@]+"${DFE_RELEASE_VALUES[@]}"} \
    --wait --timeout 5m
  run kubectl annotate namespace external-secrets "${DFE_OWNED_ANNOTATION}=true" --overwrite
fi

echo "==> [3b/7] MetalLB (detect-or-install, on-prem only)"
# Nothing programs a LoadBalancer Service on a bare on-prem cluster, so the
# Envoy Gateway and the receiver's public door sit Pending forever.
if dfe_cloud_programs_loadbalancers; then
  echo "  DFE_CLOUD=${DFE_CLOUD}: the cloud LoadBalancer controller programs the Services -- MetalLB skipped"
else
  # The upstream manifest labels its controller app=metallb, the chart app.kubernetes.io/name=metallb.
  if dfe_should_install metallb ipaddresspools.metallb.io metallb-system metallb-controller \
    app=metallb,component=controller app.kubernetes.io/name=metallb,app.kubernetes.io/component=controller; then
    run helm upgrade --install metallb metallb/metallb \
      --namespace metallb-system --create-namespace \
      --version "${METALLB_VERSION}" \
      --wait --timeout 5m
    # The IPAddressPool webhook is failurePolicy=Fail, so the pool below is
    # rejected until the controller serves it, and the speaker is what answers
    # ARP for the addresses once it is accepted.
    run kubectl -n metallb-system rollout status deployment/metallb-controller --timeout=300s
    run kubectl -n metallb-system rollout status daemonset/metallb-speaker --timeout=300s
    run kubectl annotate namespace metallb-system "${DFE_OWNED_ANNOTATION}=true" --overwrite
  fi
  # Applied on every on-prem run, so a rebuild that adopts MetalLB still gets
  # the addresses this deployment's DNS records point at.
  if [[ -z "${DFE_GATEWAY_IP}" ]] || [[ -z "${DFE_RECEIVER_IP}" ]]; then
    echo "  WARNING: DFE_GATEWAY_IP and/or DFE_RECEIVER_IP are unset, so no address pool was created."
    echo "           MetalLB hands out nothing it holds no pool for: the Envoy Gateway and the"
    echo "           receiver's public Service stay Pending and every published hostname fails to"
    echo "           resolve to a live address. Set both and re-run, unless the cluster already"
    echo "           carried a LoadBalancer provider with a pool of its own."
  elif [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
    echo "[DRY-RUN] python3 render_env.py < ${TEMPLATES_DIR}/metallb-pool.yaml.tpl | kubectl apply -f -"
  else
    # A provider that came with the cluster already owns its addressing, and
    # MetalLB refuses a pool whose range overlaps one it is already serving.
    pools=$(kubectl get ipaddresspools.metallb.io -A -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || true)
    if [[ -n "${pools}" ]] && [[ " ${pools} " != *" dfe-front-door "* ]]; then
      echo "  Existing IPAddressPool(s) own this cluster's addressing (${pools}) -> DFE pool NOT applied."
      echo "  The gateway and receiver addresses must fall inside one of them."
    else
      python3 "${SCRIPT_DIR}/render_env.py" < "${TEMPLATES_DIR}/metallb-pool.yaml.tpl" | kubectl apply -f -
      echo "  Applied the dfe-front-door IPAddressPool + L2Advertisement"
    fi
  fi
fi

echo "==> [4/7] ESO ClusterSecretStore (backend: ${DFE_SECRETS_BACKEND})"
# One store name, dfe-secret-store, whatever backs it -- every ExternalSecret in
# the tree references that name and none of them knows which cloud it is on.
if [[ "${DFE_SECRETS_BACKEND}" == "aws-sm" ]]; then
  ESO_STORE_TEMPLATE="${TEMPLATES_DIR}/eso-cluster-secret-store-aws.yaml.tpl"
else
  ESO_STORE_TEMPLATE="${TEMPLATES_DIR}/eso-cluster-secret-store.yaml.tpl"
fi
if [[ "${DFE_SECRETS_BACKEND}" == "none" ]]; then
  echo "  SKIPPED (DFE_SECRETS_BACKEND=none): no ClusterSecretStore, so an ExternalSecret that"
  echo "  names dfe-secret-store stays unresolved. dfe-ops stack-deploy refuses a mode that has one."
elif [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
  if [[ "${DFE_SECRETS_BACKEND}" == "aws-sm" ]]; then
    echo "[DRY-RUN] python3 render_env.py < ${ESO_STORE_TEMPLATE##*/} | kubectl apply -f -"
    echo "[DRY-RUN]   region=${DFE_SECRETS_REGION} prefix=${DFE_SECRETS_PREFIX_PATH:-<none>} auth=pod identity"
  else
    echo "[DRY-RUN] seed dfe-vault-approle-secret + render store + patch caBundle"
  fi
elif [[ "${DFE_SECRETS_BACKEND}" == "aws-sm" ]]; then
  # No SecretID and no CA patch: the store carries no auth block, so ESO falls
  # through to the pod's own credentials, and Secrets Manager is a public AWS
  # endpoint whose certificate the SDK already trusts.
  python3 "${SCRIPT_DIR}/render_env.py" < "${ESO_STORE_TEMPLATE}" | kubectl apply -f -
  echo "  ClusterSecretStores dfe-secret-store and dfe-secret-store-unprefixed -> Secrets Manager in ${DFE_SECRETS_REGION}"
else
  # Seed the AppRole SecretID the store references. Nothing else creates it, so ESO
  # could never authenticate to OpenBao (store stuck InvalidProviderConfig).
  if [[ -n "${DFE_VAULT_SECRET_ID:-}" ]]; then
    kubectl create namespace external-secrets --dry-run=client -o yaml | kubectl apply -f -
    kubectl -n external-secrets create secret generic dfe-vault-approle-secret \
      --from-file=roleSecretID=<(printf '%s' "${DFE_VAULT_SECRET_ID}") \
      --dry-run=client -o yaml | dfe_apply_secret
    echo "  Seeded ESO AppRole SecretID (dfe-vault-approle-secret)"
  else
    echo "  WARNING: DFE_VAULT_SECRET_ID is unset, so dfe-vault-approle-secret was NOT created."
    echo "           ESO cannot authenticate to OpenBao, so every ExternalSecret stays unresolved."
    echo "           Downstream: dfe-local/dfe-kafka-user never appears and the data plane sits in"
    echo "           CreateContainerConfigError. Set DFE_VAULT_SECRET_ID and re-run."
  fi
  python3 "${SCRIPT_DIR}/render_env.py" < "${ESO_STORE_TEMPLATE}" | kubectl apply -f -
  # ESO's vault provider cannot skip TLS verify (the env's VAULT_SKIP_VERIFY is for
  # terraform, which ESO ignores), so a private CA goes into the store. A CA already
  # there stays, and vault_ca.py stops the run when OpenBao no longer matches it.
  if [[ -z "${DFE_VAULT_CA_BUNDLE:-}" ]] && [[ -n "${DFE_VAULT_ADDR:-}" ]]; then
    stored_ca=$(kubectl get clustersecretstore dfe-secret-store -o jsonpath='{.spec.provider.vault.caBundle}')
    DFE_VAULT_CA_BUNDLE=$(python3 "${SCRIPT_DIR}/vault_ca.py" --addr "${DFE_VAULT_ADDR}" \
      --stored "${stored_ca}" --fingerprint "${DFE_VAULT_CA_FINGERPRINT:-}")
  fi
  if [[ -n "${DFE_VAULT_CA_BUNDLE:-}" ]]; then
    kubectl patch clustersecretstore dfe-secret-store --type merge \
      -p "{\"spec\":{\"provider\":{\"vault\":{\"caBundle\":\"${DFE_VAULT_CA_BUNDLE}\"}}}}"
    echo "  Patched OpenBao CA into the ESO store"
  fi
fi

echo "==> [4a/7] Internal CA root: restore from the secret store before cert-manager mints"
# A rebuild that mints a new root costs every client a re-trust, and the HyperDX
# iframe fails outright because it cannot show the interstitial (#238).
# Rendered from the internal-ca chart's ONE definition, ahead of Argo, so the restore
# lands before cert-manager sees the Certificate rather than racing it.
# cert-manager then adopts a root that already satisfies the spec.
# Without a secret store nothing can hold the root between rebuilds.
if [[ -z "${DFE_CA_PERSIST:-}" ]]; then
  # What decides it is whether the store can authenticate at all: on aws-sm the
  # pod's own identity is the credential, on openbao nothing works without the
  # AppRole SecretID, and none has no store to hold the root in.
  if [[ "${DFE_SECRETS_BACKEND}" == "aws-sm" ]] || [[ "${DFE_SECRETS_BACKEND}" == "openbao" && -n "${DFE_VAULT_SECRET_ID:-}" ]]; then
    DFE_CA_PERSIST="true"
  else
    DFE_CA_PERSIST="false"
  fi
fi
if [[ -n "${DFE_CERTMANAGER_SECRET_ID:-}" ]]; then
  echo "  Vault/OpenBao issuer mode seeded -- the estate PKI owns the root, nothing to persist"
elif [[ "${DFE_CA_PERSIST}" != "true" ]]; then
  echo "  SKIPPED (DFE_CA_PERSIST=${DFE_CA_PERSIST}): this deploy mints a fresh root and every"
  echo "  client must trust it again after a rebuild."
  if [[ "${DFE_SECRETS_BACKEND}" == "none" ]]; then
    echo "  Keeping it across rebuilds needs a secrets store (DFE_SECRETS_BACKEND openbao or aws-sm)."
  else
    echo "  Set DFE_VAULT_SECRET_ID so the deployment has a working secret store, or"
    echo "  DFE_CA_PERSIST=true to force it."
  fi
elif [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
  echo "[DRY-RUN] helm template internal-ca -f common.yaml -f ${DFE_CLOUD}.yaml -f profile-${DFE_PROFILE}.yaml --set tls.internalCA.persist.enabled=true -s templates/internal-ca-persist.yaml | kubectl apply -f -"
else
  kubectl create namespace cert-manager --dry-run=client -o yaml | kubectl apply -f -
  # --show-only still renders EVERY template before filtering to the one named,
  # and the chart's render guards fail() on values a real deploy never carries.
  # Layer the same value files Argo does (argocd/appsets/layer2-platform.yaml), in
  # the same order, so this render sees what a real deploy would.
  ca_value_files=()
  for ca_values_file in \
    "${REPO_ROOT}/argocd/values/common.yaml" \
    "${REPO_ROOT}/argocd/values/${DFE_CLOUD}.yaml" \
    "${REPO_ROOT}/argocd/values/profile-${DFE_PROFILE}.yaml"; do
    [[ -f "${ca_values_file}" ]] && ca_value_files+=(-f "${ca_values_file}")
  done
  # An account guardrail can refuse a CreateSecret that lacks the root's tags, and default_tags never reaches what ESO creates.
  ca_tag_args=()
  [[ -n "${DFE_RESOURCE_TAGS}" ]] && ca_tag_args=(--set-json "tls.internalCA.persist.tags=${DFE_RESOURCE_TAGS}")
  helm template dfe-internal-ca "${REPO_ROOT}/helm/charts/internal-ca" \
    --namespace cert-manager \
    --show-only templates/internal-ca-persist.yaml \
    "${ca_value_files[@]}" \
    "${ca_tag_args[@]}" \
    --set "env=${DFE_ENV}" \
    --set "cloud=${DFE_CLOUD}" \
    --set "tls.internalCA.persist.secretStoreName=${DFE_CA_SECRET_STORE:-dfe-secret-store}" \
    --set "tls.internalCA.persist.enabled=true" \
    | kubectl apply -f -
  # A poll, not `kubectl wait --for=create`: that needs kubectl >= 1.31.
  # A first bootstrap has nothing to restore, so the timeout is expected.
  ca_deadline=$(( SECONDS + ${DFE_CA_RESTORE_TIMEOUT:-60} ))
  ca_restored=false
  while [[ "${SECONDS}" -lt "${ca_deadline}" ]]; do
    if kubectl -n cert-manager get secret dfe-internal-ca-tls >/dev/null 2>&1; then
      ca_restored=true
      break
    fi
    sleep 3
  done
  if [[ "${ca_restored}" == "true" ]]; then
    echo "  Root RESTORED from the secret store into cert-manager/dfe-internal-ca-tls"
  else
    echo "  No stored root (first bootstrap, or the store does not hold one yet):"
    echo "  cert-manager will mint one and the PushSecret will save it."
  fi
fi

echo "==> [4b/7] Creating the DFE namespaces"
# A private mirror's pull secret is namespace-scoped, so it goes in every
# namespace a DFE image runs in, the schema Job's `clickhouse` included.
for ns in argocd "${DFE_NAMESPACE}" strimzi clickhouse otel hyperdx forgejo; do
  kubectl create namespace "$ns" --dry-run=client -o yaml | run kubectl apply -f -
  if [[ -n "${DFE_PULL_SECRET_TOKEN:-}" ]]; then
    kubectl -n "$ns" create secret docker-registry "${DFE_IMAGE_PULL_SECRET}" \
      --from-file=.dockerconfigjson=<(dfe_docker_config) \
      --dry-run=client -o yaml | dfe_apply_secret
  fi
done
if [[ -n "${DFE_PULL_SECRET_TOKEN:-}" ]]; then
  echo "  Private mirror: pull secret ${DFE_IMAGE_PULL_SECRET} for ${DFE_PULL_SECRET_SERVER} created/updated in every DFE namespace, and every DFE pod names it"
else
  echo "  Images pull anonymously from ${DFE_REGISTRY}"
fi

# [4c/7] Deploy-repo credentials -- two paths by provider mode.
if [[ "${DFE_BUNDLED_DEPLOY_REPO}" == "true" ]] && [[ "${DFE_DRY_RUN:-false}" != "true" ]]; then
  # FALLBACK: in-cluster Forgejo. Generate (once) a random admin password, reuse
  # on re-runs. The Forgejo secret lives in the forgejo namespace (for Forgejo
  # itself); the engine's push cred goes into the dfe namespace under the
  # provider-agnostic name dfe-deploy-repo-auth (see [4c] external path -- SAME
  # name so the chart's credentialsSecret does not change between modes).
  echo "==> [4c/7] Ensuring Forgejo admin secret + engine deploy-repo write cred"
  if kubectl -n forgejo get secret dfe-forgejo-admin >/dev/null 2>&1; then
    FORGEJO_ADMIN_PASSWORD=$(kubectl -n forgejo get secret dfe-forgejo-admin -o jsonpath='{.data.password}' | base64 --decode)
  else
    FORGEJO_ADMIN_PASSWORD=$(openssl rand -hex 24)
  fi
  kubectl create namespace forgejo --dry-run=client -o yaml | kubectl apply -f -
  kubectl -n forgejo create secret generic dfe-forgejo-admin \
    --from-literal=username="${FORGEJO_ADMIN_USER}" \
    --from-file=password=<(printf '%s' "${FORGEJO_ADMIN_PASSWORD}") \
    --dry-run=client -o yaml | dfe_apply_secret
  kubectl create namespace "${DFE_NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -
  kubectl -n "${DFE_NAMESPACE}" create secret generic dfe-deploy-repo-auth \
    --from-literal=username="${FORGEJO_ADMIN_USER}" \
    --from-file=password=<(printf '%s' "${FORGEJO_ADMIN_PASSWORD}") \
    --dry-run=client -o yaml | dfe_apply_secret
  echo "  Forgejo admin secret (forgejo ns) + engine write cred dfe-deploy-repo-auth (${DFE_NAMESPACE}) ready"

  # The sizing and node images the setup Job seeds into the repo's first commit.
  # Applied empty where the resolve wrote none, so an earlier resolve's file cannot seed.
  # The data-chart sizing always seeds, because a profile can require the file.
  sizing_seed_args=()
  if [[ ! -f "${DFE_SIZING_BASE_FILE}" ]]; then
    sizing_seed_args+=(--from-literal="${DFE_SIZING_BASE_FILE##*/}={}")
    echo "  No resolved sizing: Kafka and ClickHouse run on the chart defaults until a bootstrap finds ${DFE_SIZING_BASE_FILE}" >&2
  fi
  for seed_file in "${DFE_SIZING_BASE_FILE}" "${DFE_NODE_POOLS_VALUES_FILE}" "${DFE_NODE_IMAGES_FILE}"; do
    if [[ -f "${seed_file}" ]]; then
      sizing_seed_args+=(--from-file="${seed_file##*/}=${seed_file}")
    fi
  done
  kubectl -n forgejo create configmap dfe-deploy-repo-sizing ${sizing_seed_args[@]+"${sizing_seed_args[@]}"} \
    --dry-run=client -o yaml | kubectl apply --server-side --field-manager=dfe-bootstrap --force-conflicts -f -
  echo "  Deploy-repo sizing seed (forgejo ns): ${sizing_seed_args[*]:-none}"

  # The Forgejo -> Argo push webhook's shared secret. Forgejo signs the delivery
  # with it and Argo verifies against argocd-secret's webhook.gogs.secret, so
  # both ends carry the one value; minted once and reused, like the password
  # above. The Argo half is patched in [6/7], once argocd-secret exists.
  if kubectl -n forgejo get secret dfe-argo-webhook >/dev/null 2>&1; then
    ARGO_WEBHOOK_SECRET=$(kubectl -n forgejo get secret dfe-argo-webhook -o jsonpath='{.data.secret}' | base64 --decode)
  else
    ARGO_WEBHOOK_SECRET=$(openssl rand -hex 24)
  fi
  kubectl -n forgejo create secret generic dfe-argo-webhook \
    --from-file=secret=<(printf '%s' "${ARGO_WEBHOOK_SECRET}") \
    --dry-run=client -o yaml | dfe_apply_secret
  echo "  Argo push webhook secret minted (forgejo ns)"

  # Argo's read credential for the same repo, registered before [7/7] applies the
  # ApplicationSets: an Application that first syncs without it caches the error.
  kubectl -n argocd create secret generic repo-deploy \
    --from-literal=type=git \
    --from-literal=url="${DFE_CONFIG_REPO_URL}" \
    --from-literal=username="${FORGEJO_ADMIN_USER}" \
    --from-file=password=<(printf '%s' "${FORGEJO_ADMIN_PASSWORD}") \
    --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml | dfe_apply_secret
  echo "  Argo repo cred registered for ${DFE_CONFIG_REPO_URL}"
elif [[ "${DFE_BUNDLED_DEPLOY_REPO}" != "true" ]] && [[ "${DFE_DRY_RUN:-false}" != "true" ]]; then
  # EXTERNAL git (GitHub/GitLab/self-hosted): register the Argo READ credential so
  # Argo can pull the deploy repo -- EITHER HTTPS+token (DFE_CONFIG_REPO_USER +
  # DFE_CONFIG_REPO_TOKEN) OR an SSH key (DFE_CONFIG_REPO_SSH_KEY = path to a
  # private key). The engine's WRITE cred (dfe-deploy-repo-auth, dfe namespace) is
  # created below from the SAME token input -- same secret name as the bundled
  # path, so the dfe-engine chart is provider-agnostic.
  echo "==> [4c/7] Registering Argo repo cred for external deploy repo"
  if [[ -n "${DFE_CONFIG_REPO_SSH_KEY:-}" ]]; then
    kubectl -n argocd create secret generic repo-deploy \
      --from-literal=type=git \
      --from-literal=url="${DFE_CONFIG_REPO_URL}" \
      --from-file=sshPrivateKey="${DFE_CONFIG_REPO_SSH_KEY}" \
      --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml | dfe_apply_secret
    echo "  Argo repo cred (SSH) registered for ${DFE_CONFIG_REPO_URL}"
  elif [[ -n "${DFE_CONFIG_REPO_TOKEN:-}" ]]; then
    kubectl -n argocd create secret generic repo-deploy \
      --from-literal=type=git \
      --from-literal=url="${DFE_CONFIG_REPO_URL}" \
      --from-literal=username="${DFE_CONFIG_REPO_USER:-oauth2}" \
      --from-file=password=<(printf '%s' "${DFE_CONFIG_REPO_TOKEN}") \
      --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml | dfe_apply_secret
    echo "  Argo repo cred (HTTPS+token) registered for ${DFE_CONFIG_REPO_URL}"
  else
    echo "  WARNING: external deploy repo but no DFE_CONFIG_REPO_TOKEN/SSH_KEY -- Argo may not be able to pull it."
  fi
  # Engine WRITE cred, dfe namespace, provider-agnostic name (matches the bundled
  # path). The engine pushes over HTTPS+token (dulwich), so it needs a token even
  # when Argo READS via SSH. SSH-only external -> the engine cannot push; warn.
  if [[ -n "${DFE_CONFIG_REPO_TOKEN:-}" ]]; then
    kubectl create namespace "${DFE_NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -
    kubectl -n "${DFE_NAMESPACE}" create secret generic dfe-deploy-repo-auth \
      --from-literal=username="${DFE_CONFIG_REPO_USER:-oauth2}" \
      --from-file=password=<(printf '%s' "${DFE_CONFIG_REPO_TOKEN}") \
      --dry-run=client -o yaml | dfe_apply_secret
    echo "  Engine write cred dfe-deploy-repo-auth ready in ${DFE_NAMESPACE}"
  else
    echo "  WARNING: external deploy repo with no DFE_CONFIG_REPO_TOKEN -- the engine CANNOT push (gitcrud) over SSH; it needs an HTTPS token. Set DFE_CONFIG_REPO_TOKEN for engine writes."
  fi
  # Nothing here writes an external repo, so its copy of the sizing is the deployer's commit.
  echo "  NOTE: layer2-data sizes Kafka and ClickHouse from sizing/${DFE_SIZING_BASE_FILE##*/} in ${DFE_CONFIG_REPO_URL}."
  if [[ -f "${DFE_SIZING_BASE_FILE}" ]]; then
    echo "        Commit ${DFE_SIZING_DIR}/sizing/ there."
  else
    echo "        Nothing resolved it. Write it with scripts/resolve_sizing.py, or commit {} to run at the chart defaults."
  fi
  if [[ "${DFE_PROFILE}" == "scale" ]]; then
    echo "        The data charts don't sync until it's there."
  fi
  if [[ -f "${DFE_NODE_POOLS_VALUES_FILE}" ]]; then
    echo "  NOTE: Karpenter takes its gated node image from sizing/${DFE_NODE_POOLS_VALUES_FILE##*/} in ${DFE_CONFIG_REPO_URL}."
    echo "        Commit it with sizing/${DFE_NODE_IMAGES_FILE##*/}, or nodes run the chart's default image."
  fi
fi

# Valkey for the Argo CD cache, from a plain manifest. Ours carries the
# part-of/component labels bootstrap/templates/valkey.yaml sets and is applied
# again at the pinned image. Any other cache under that name is adopted.
VALKEY_SVC="${DFE_VALKEY_SERVICE:-valkey}"  # set to adopt an existing cache under another name
dfe_bootstrap_valkey() {
  [[ "$(kubectl -n argocd get svc "$1" -o 'jsonpath={.metadata.labels.app\.kubernetes\.io/part-of}/{.metadata.labels.app\.kubernetes\.io/component}' 2>/dev/null)" == "argocd/cache" ]]
}
echo "==> [5/7] Checking Valkey"
valkey_apply=true
if ! kubectl -n argocd get svc "${VALKEY_SVC}" > /dev/null 2>&1; then
  echo "  Deploying Valkey (ArgoCD cache) — plain manifest, no Bitnami"
elif dfe_bootstrap_valkey "${VALKEY_SVC}"; then
  echo "  Valkey service '${VALKEY_SVC}' is this bootstrap's own -> UPGRADE in place to the pinned image"
else
  echo "  Valkey service '${VALKEY_SVC}' already exists -> ADOPT existing, skip install"
  valkey_apply=false
fi
if [[ "${valkey_apply}" == "true" ]]; then
  run kubectl apply -f "${TEMPLATES_DIR}/valkey.yaml"
  run kubectl -n argocd rollout status deployment/valkey --timeout=120s
fi

echo "==> [6/7] ArgoCD with Valkey cache (detect-or-install, upgrade our own)"
# The release this step installed is UPGRADED in place on every run, so the chart
# pin and the flags below reach a live cluster; argocd_release.py recognises it by
# the cache wiring set here. Any other running Argo (its Application CRD + a
# server deploy) is ADOPTED and never reconfigured -- our AppProjects and
# ApplicationSets below register into it. Otherwise install DFE-owned Argo. (Full
# isolation -- a dedicated dfe-system Argo scoped to dfe-* namespaces so it never
# couples to a host Argo -- is the Phase 0d adopt-path refinement.)
# The values the install sets, and why each is set, are in bootstrap/helm_releases.py.
# Argo's own login (--values - on stdin): the OIDC provider the gateway fronts Argo
# with, Dex off, and DFE's groups mapped to Argo roles -- see bootstrap/argocd_login.py.
dfe_argocd_login_values() {
  python3 "${SCRIPT_DIR}/argocd_login.py" values --domain "${DFE_DOMAIN}"
}
dfe_argocd_upgrade() {
  dfe_release_values argocd --domain "${DFE_DOMAIN}" --cache-service "${VALKEY_SVC}" --argocd-image "${ARGOCD_IMAGE}"
  run helm upgrade --install argocd argo/argo-cd \
    --namespace argocd --create-namespace \
    --version "${ARGOCD_VERSION}" \
    ${DFE_RELEASE_VALUES[@]+"${DFE_RELEASE_VALUES[@]}"} \
    --wait --timeout 10m <<<"${ARGOCD_LOGIN_VALUES}"
}
if python3 "${SCRIPT_DIR}/argocd_release.py" --cache-service "${VALKEY_SVC}"; then
  echo "  [argocd] this bootstrap's own release -> UPGRADE in place to chart ${ARGOCD_VERSION}"
  argocd_apply=true
elif dfe_should_install argocd applications.argoproj.io argocd argocd-server; then
  argocd_apply=true
else
  argocd_apply=false
fi
if [[ "${argocd_apply}" == "true" ]]; then
  if ! ARGOCD_LOGIN_VALUES="$(dfe_argocd_login_values)"; then
    if [[ "${DFE_DRY_RUN:-false}" != "true" ]]; then
      echo "ERROR: Argo CD's login could not be read off the cluster (see above), so the argocd release is left as it is. Re-run once kubectl can read it." >&2
      exit 1
    fi
    echo "[DRY-RUN] Argo CD's login not read (see above), a real run stops here"
  fi
  dfe_argocd_upgrade
else
  echo "  Using existing ArgoCD; registering DFE AppProjects + ApplicationSets into it."
fi

# argocd-secret exists only once Argo is installed or adopted, so the push
# webhook's Argo half is patched here rather than in [4c/7].
# PATCHED, never applied over: the Secret also holds Argo's signing key and admin hash.
if [[ "${DFE_BUNDLED_DEPLOY_REPO}" == "true" ]] && [[ "${DFE_DRY_RUN:-false}" != "true" ]]; then
  if kubectl -n argocd patch secret argocd-secret --type merge \
      --patch-file <(printf '{"stringData":{"webhook.gogs.secret":"%s"}}' "${ARGO_WEBHOOK_SECRET}") >/dev/null 2>&1; then
    echo "  Argo push webhook secret ready (argocd-secret webhook.gogs.secret)"
  else
    echo "  ERROR: could not patch argocd-secret with webhook.gogs.secret."
    echo "         Forgejo would register the hook, Argo would reject every delivery,"
    echo "         and a source write would wait out the 300s poll instead of syncing"
    echo "         on the push. Fix the patch (RBAC on argocd/argocd-secret) and re-run."
    exit 1
  fi
fi

# Argo CD repo credential for the CHART repo (DFE_REPO_URL), which is where Argo
# READS charts -- distinct from the DEPLOY repo credential in [4c/7], where the
# engine WRITES. Optional, so one bootstrap serves both postures: a public chart
# repo needs no credential, a private one takes a token or an SSH key.
if [[ "${DFE_DRY_RUN:-false}" != "true" ]]; then
  if [[ -n "${DFE_REPO_SSH_KEY:-}" ]] && [[ -f "${DFE_REPO_SSH_KEY}" ]]; then
    echo "  [chart repo] SSH key supplied -> creating Argo repository credential"
    kubectl -n argocd create secret generic repo-charts \
      --from-literal=type=git \
      --from-literal=url="${DFE_REPO_URL}" \
      --from-file=sshPrivateKey="${DFE_REPO_SSH_KEY}" \
      --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml | dfe_apply_secret
  elif [[ -n "${DFE_REPO_TOKEN:-}" ]]; then
    echo "  [chart repo] token supplied -> creating Argo repository credential"
    kubectl -n argocd create secret generic repo-charts \
      --from-literal=type=git \
      --from-literal=url="${DFE_REPO_URL}" \
      --from-literal=username="${DFE_REPO_USER:-git}" \
      --from-file=password=<(printf '%s' "${DFE_REPO_TOKEN}") \
      --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml | dfe_apply_secret
  else
    echo "  [chart repo] no DFE_REPO_TOKEN/DFE_REPO_SSH_KEY -- assuming ${DFE_REPO_URL} is PUBLIC"
  fi
fi

# A private mirror's Argo CD read credential for each thin chart the layer 2
# appsets pull from oci://${DFE_REGISTRY}/charts/<chart>, from the token the image
# pull secret uses. One repository per chart, because Argo matches a credential on
# the whole URL; scripts/tests/test_appset_oci_sources.py holds the list to the
# appsets' charts.
DFE_THIN_CHARTS="culvert dfe-archiver dfe-engine dfe-fetcher dfe-hyperdx dfe-loader dfe-receiver dfe-transform-elastic dfe-transform-vector dfe-transform-vrl dfe-ui"
if [[ "${DFE_DRY_RUN:-false}" != "true" ]]; then
  if [[ -n "${DFE_PULL_SECRET_TOKEN:-}" ]]; then
    for chart in ${DFE_THIN_CHARTS}; do
      kubectl -n argocd create secret generic "repo-chart-${chart}" \
        --from-literal=type=oci \
        --from-literal=name="${chart}" \
        --from-literal=url="oci://${DFE_REGISTRY}/charts/${chart}" \
        --from-literal=username="${DFE_PULL_SECRET_USER:-token}" \
        --from-file=password=<(printf '%s' "${DFE_PULL_SECRET_TOKEN}") \
        --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml | dfe_apply_secret
    done
    echo "  [thin charts] private mirror: Argo OCI credential registered for each chart under oci://${DFE_REGISTRY}/charts"
  else
    echo "  [thin charts] pulled anonymously from oci://${DFE_REGISTRY}/charts"
  fi
fi

echo "==> [7/7] Applying ArgoCD AppProjects + bootstrap ApplicationSet"
run kubectl apply -f "${SCRIPT_DIR}/../argocd/bootstrap/appproject-bootstrap.yaml"
# Argo CD runs a hook on a sync alone, so a Forgejo with nothing out of sync is asked for one.
dfe_resync_forgejo() {
  local app apps state
  apps="$(kubectl -n argocd get applications -o name)"
  for app in ${apps}; do
    [[ "${app}" == */forgejo-* ]] || continue
    state="$(kubectl -n argocd get "${app}" -o jsonpath='{.status.sync.status}{.operation}')"
    if [[ "${state}" == "Synced" ]]; then
      kubectl -n argocd patch "${app}" --type merge -p \
        '{"operation":{"initiatedBy":{"username":"dfe-bootstrap"},"sync":{"syncOptions":["CreateNamespace=true","ServerSideApply=true"]}}}'
    fi
  done
}
# The triggers are in argocd-notifications.yaml. A project's annotation subscribes every app in it.
dfe_argocd_notifications() {
  local trigger mark="-"
  local annotations=()
  if [[ -n "${DFE_NOTIFICATIONS_WEBHOOK_REF}" ]]; then
    mark="="
    if [[ "${DFE_DRY_RUN:-false}" == "true" ]]; then
      echo "[DRY-RUN] python3 render_env.py < argocd-notifications-webhook.yaml.tpl | kubectl apply -f -"
    else
      python3 "${SCRIPT_DIR}/render_env.py" < "${TEMPLATES_DIR}/argocd-notifications-webhook.yaml.tpl" | kubectl apply -f -
    fi
    # Argo CD posts nothing until External Secrets has read the URL.
    if run kubectl -n argocd wait --for=condition=Ready externalsecret/argocd-notifications-webhook --timeout=60s; then
      echo "  [argocd] notices: a broken app posts to the webhook at ${DFE_NOTIFICATIONS_WEBHOOK_REF}"
    else
      echo "  [argocd] WARNING: no webhook URL read from ${DFE_NOTIFICATIONS_WEBHOOK_REF}, so a broken app tells nobody." >&2
      echo "           kubectl -n argocd describe externalsecret argocd-notifications-webhook" >&2
    fi
  else
    run kubectl -n argocd delete externalsecret argocd-notifications-webhook --ignore-not-found
    echo "  [argocd] notices: OFF, so an app that breaks after a deploy tells nobody (notifications.webhook_ref)"
  fi
  for trigger in on-health-degraded on-sync-failed on-comparison-error; do
    annotations+=("notifications.argoproj.io/subscribe.${trigger}.deploy${mark}")
  done
  run kubectl -n argocd annotate appproject infra data dfe-apps "${annotations[@]}" --overwrite
}
if [[ "${argocd_apply}" == "true" ]]; then
  dfe_argocd_notifications
elif [[ -n "${DFE_NOTIFICATIONS_WEBHOOK_REF}" ]]; then
  echo "  [argocd] WARNING: this Argo CD was not installed by bootstrap, so its notifications are its owner's to set and DFE_NOTIFICATIONS_WEBHOOK_REF is not used"
fi
# Envoy Gateway operator: anonymous OCI Helm repo cred, then the operator app.
# The config app below needs the Gateway API CRDs, laid at [1d/7] or adopted
# and then synced by the operator app, so wait for them to establish before
# applying it (its sync retry budget is finite -- exhausting it on missing
# CRDs stops the app syncing until a manual refresh).
kubectl -n argocd create secret generic repo-envoyproxy-oci \
  --from-literal=type=helm \
  --from-literal=name=envoyproxy \
  --from-literal=url="${ENVOY_GATEWAY_OCI_REPO}" \
  --from-literal=enableOCI="true" \
  --dry-run=client -o yaml | kubectl label --local -f - argocd.argoproj.io/secret-type=repository -o yaml | dfe_apply_secret
run kubectl apply -f "${SCRIPT_DIR}/../argocd/bootstrap/envoy-gateway-app.yaml"
if [[ "${DFE_DRY_RUN:-false}" != "true" ]]; then
  echo "  waiting for the Gateway API CRDs..."
  for _ in $(seq 1 60); do
    kubectl get crd httproutes.gateway.networking.k8s.io >/dev/null 2>&1 && break
    sleep 5
  done
  kubectl wait --for condition=Established --timeout=120s \
    crd/gatewayclasses.gateway.networking.k8s.io \
    crd/gateways.gateway.networking.k8s.io \
    crd/httproutes.gateway.networking.k8s.io || \
    echo "  WARNING: Gateway API CRDs not established -- envoy-gateway-config will need a retry"
fi
# NOTE: envoy-gateway-config and network-policies are generated by the
# layer2-platform ApplicationSet, which reads targetRevision from the cluster
# secret. They were applied directly here too until the appset covered them; a
# second copy baked the revision in at apply time, so a bootstrap from a feature
# branch stranded them once that branch was deleted.
# No KEDA scalers Application is applied here: each app's thin chart renders its
# own ScaledObject from the app's keda values.
# cluster-addons ApplicationSet uses goTemplate, so it is applied as written
run kubectl apply -f "${SCRIPT_DIR}/../argocd/bootstrap/argocd-cluster-addons.yaml"

# Prove Argo can actually READ the chart repo before declaring bootstrap done.
# An unreadable repo leaves every Application stuck Unknown, so layer2 never
# generates and the failure surfaces much later as missing ClickHouse and Kafka
# -- symptoms that name everything except the cause. Checked by reachability,
# not by URL scheme, so an SSH URL with a key supplied stays valid.
if [[ "${DFE_DRY_RUN:-false}" != "true" ]]; then
  echo "==> Verifying ArgoCD can read the chart repo"
  repo_err=""
  for _ in $(seq 1 30); do
    # Force a refresh each pass. A ComparisonError is CACHED on the Application,
    # so an Application that failed before the credential existed keeps reporting
    # the old error and this check would fail a repo it can now read.
    kubectl -n argocd annotate applications --all \
      argocd.argoproj.io/refresh=hard --overwrite >/dev/null 2>&1 || true
    sleep 4
    repo_err=$(kubectl -n argocd get applications -o jsonpath='{range .items[*]}{.status.conditions[?(@.type=="ComparisonError")].message}{"\n"}{end}' 2>/dev/null | grep -m1 'failed to list refs' || true)
    [[ -z "${repo_err}" ]] && break
  done
  if [[ -n "${repo_err}" ]]; then
    echo "ERROR: ArgoCD cannot read the chart repo ${DFE_REPO_URL}" >&2
    echo "       ${repo_err}" >&2
    echo "       Set DFE_REPO_TOKEN (HTTPS) or DFE_REPO_SSH_KEY (SSH) if it is private." >&2
    exit 1
  fi
  echo "  [ok] chart repo readable"

  # The setup Job reads the sizing seed after a sync, and a Forgejo already Synced has none due.
  if [[ "${DFE_BUNDLED_DEPLOY_REPO}" == "true" ]]; then
    dfe_resync_forgejo
  fi
fi

# NOTE: the deploy-repo app-of-apps is retired. The engine no longer authors Argo
# Application/AppProject manifests -- the dfe-layer2-apps ApplicationSet fans out
# one Application per deploy-repo values file (git-files generator). The deploy
# repo's config_repo_url/revision (on the cluster secret) is consumed there.

echo ""
echo "=========================================="
echo "  Bootstrap complete (Build 1: static)    "
echo "=========================================="
echo "  ArgoCD now syncs Layer 2 (Build 2);     "
echo "  the POST waits for it (DFE_POST).       "
echo "=========================================="

# POWER-ON SELF TEST (POST) -- the authoritative end-of-deploy verification, and a
# deployment PARAMETER rather than a bypass (DFE_POST; see the header). Two gates:
#   readiness   -- waits for Argo to converge Layer 2, then FAILS the deploy if
#                  anything is not genuinely Ready (crashloops, 0/N, unmet
#                  replicas). "Argo Healthy"/"pod Running" alone are not enough.
#   integration -- readiness proves pods are Ready; THIS proves the two DEFAULT
#                  ingest pipelines are actually STREAMING DATA end to end:
#                  (1) infra self-telemetry OTel -> HyperDX -> ClickHouse,
#                  (2) receiver -> [kafka main_land ->] loader -> dfe.main.
#                  "The service is up so it must be working" is the trap this closes.
# Choosing a lighter POST is legitimate (a preview, or a stand-up that runs the
# POST separately) -- but whatever we do not run we say we did NOT verify, so a
# green deploy never overstates what was actually proven.
DFE_POST="${DFE_POST:-full}"
case "${DFE_POST}" in
  full)      POST_READINESS=true;  POST_INTEGRATION=true  ;;
  readiness) POST_READINESS=true;  POST_INTEGRATION=false ;;
  off)       POST_READINESS=false; POST_INTEGRATION=false ;;
  *)
    echo "ERROR: DFE_POST must be one of: full | readiness | off (got '${DFE_POST}')" >&2
    exit 1
    ;;
esac
# Legacy per-gate vars win where explicitly set, so existing callers keep working.
if [ "${DFE_SKIP_READINESS_GATE:-false}" = "true" ]; then POST_READINESS=false; fi
if [ "${DFE_SKIP_INTEGRATION_TESTS:-false}" = "true" ]; then POST_INTEGRATION=false; fi

echo ""
echo "  POST: DFE_POST=${DFE_POST} (readiness=${POST_READINESS}, integration=${POST_INTEGRATION})"

echo ""
if [ "${POST_READINESS}" = "true" ]; then
  # DFE_NS names the namespace the apps land in; without it the gate cannot tell
  # an empty deploy from a healthy one. DFE_ENV decides whether the deployment is
  # allowed to be running the shipped admin password.
  if ! DFE_NS="${DFE_NAMESPACE}" \
       DFE_ENV="${DFE_ENV}" \
       "${SCRIPT_DIR}/smoke-test-readiness.sh" "${KUBECONFIG:-}"; then
    echo ""
    echo "  DEPLOY NOT HEALTHY -- see the readiness failures above."
    echo "  Fix them and re-run, or set DFE_POST=off to stand up without verifying."
    exit 1
  fi
else
  echo "  POST readiness gate NOT RUN -- deploy health NOT verified."
fi

# The gateway's policy on the argocd route exists only once Argo has synced the
# gateway, which on a first bootstrap is after [6/7]. The readiness gate has now
# seen every Application converge, so the login is read again against it.
if [[ "${argocd_apply}" == "true" && "${DFE_DRY_RUN:-false}" != "true" ]]; then
  echo ""
  echo "==> Argo CD login against the converged gateway"
  if [[ "${POST_READINESS}" != "true" ]]; then
    echo "  [argocd] readiness gate not run -- the login stays as read at [6/7], and a provider"
    echo "           the gateway syncs later reaches Argo on the next bootstrap run"
  else
    if ! argocd_login_now="$(dfe_argocd_login_values)"; then
      echo "  [argocd] WARNING: login not re-read (see above), Argo keeps the login set at [6/7]"
    elif [[ "${argocd_login_now}" == "${ARGOCD_LOGIN_VALUES}" ]]; then
      echo "  [argocd] login unchanged since [6/7]"
    else
      ARGOCD_LOGIN_VALUES="${argocd_login_now}"
      dfe_argocd_upgrade
    fi
  fi
fi

echo ""
if [ "${POST_INTEGRATION}" = "true" ]; then
  # Hand the suite the namespaces + tier THIS deploy actually used. Without them it
  # falls back to its own defaults, which silently point at namespaces the deploy
  # never created (DFE_NAMESPACE is deployer-chosen), and the checks assert nothing.
  if ! DFE_NS="${DFE_NAMESPACE}" \
       DFE_PROFILE="${DFE_PROFILE:-}" \
       "${SCRIPT_DIR}/smoke-test-integration.sh" "${KUBECONFIG:-}"; then
    echo ""
    echo "  DEPLOY PODS HEALTHY but a CORE PIPELINE is NOT flowing -- see failures above."
    echo "  Fix them and re-run, or set DFE_POST=readiness to stand up without the e2e proof."
    exit 1
  fi
else
  echo "  POST integration gate NOT RUN -- data flow NOT verified."
fi

# Post-deploy ACCESS SUMMARY -- endpoints + how to log in + how to fetch creds.
# Reached once every POST gate that was ENABLED has passed -- so under
# DFE_POST=readiness the pipelines are unproven, and under DFE_POST=off nothing
# was verified at all. Printed here AND written to a file.
echo ""
# Both summaries default into this repo's gitignored .tmp/, never the caller's cwd.
ACCESS_OUT="${DFE_ACCESS_OUT:-${REPO_ROOT}/.tmp/dfe-access.md}"
mkdir -p "$(dirname "${ACCESS_OUT}")"
"${SCRIPT_DIR}/access-summary.sh" "${KUBECONFIG:-}" "${ACCESS_OUT}" || \
  echo "  (access-summary skipped -- run bootstrap/access-summary.sh manually)"

# The launcher's own copy: the two minted passwords in plaintext, 0600, on the
# machine that ran the deploy. The summary above gives fetch commands, which
# need a cluster login the operator does not have yet.
echo ""
python3 "$(cd "${SCRIPT_DIR}/.." && pwd)/scripts/dfe-ops" access-summary \
  --out "${DFE_ACCESS_SUMMARY_OUT:-${REPO_ROOT}/.tmp/access-summary.md}" \
  --namespace "${DFE_NAMESPACE:-}" || \
  echo "  (login summary skipped -- run scripts/dfe-ops access-summary manually)"
