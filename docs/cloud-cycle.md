# Cloud cycles

Running the [validation cycle](testing-cycle.md) against a cloud account: batching, unattended runs, the edge stage and the managed backends.

## Batching a full cloud cycle

A full cloud cycle runs once per BATCH of changes to the managed-Kafka path, never once per finding. A cycle tests a batch. Stage every test job before `tofu apply`, so no cluster time is spent authoring one. The managed cluster is the long pole, so it comes up first and goes down first, and its tests run the moment it reports ACTIVE. Tests needing the Kubernetes side alone run during its waits. A broker-count change runs one direction. Teardown starts the moment the last proof lands.

## When a candidate gets a cloud cycle

The cloud cycle is the GA candidate's last stage. An rc gets one earlier only to chase an issue that shows on AWS alone. `dfe-stack cloud-delta <last cloud stack> <candidate>` exits 1 when the release carries a change only AWS tests, and then the cycle before GA is mandatory.

It lists those changes first: an AWS pin, a tofu module an AWS root reaches, a chart or bootstrap line under an AWS block, or an app's cloud-only source. The other cloud inputs follow, because the k8s deploy and the docker VM test them too.

## Unattended cloud runs

Run an unattended cloud cycle with `dfe-ops cloud-cycle --tf-dir <root> --run-length 3h -- <cycle args>`. The cycle's mode is the dial's profile. The guard adds `--mode <profile>`, and before anything is created it rejects a `--mode` that names another profile and any argument `dfe-ops cycle`'s parser rejects.

It creates nothing unless `dfe-ops cloud-preflight` passes:

- The account's guardrails are readable.
- The credential outlives the run plus its teardown.
- No earlier run is left that shares a name with this one: no run record, and no run-tagged resource. An expired resource stops it whatever its names. A NAT gateway, VPC endpoint, instance, network interface, volume, subnet, security group, security group rule, route table, internet gateway, VPC, launch template or Elastic IP that EC2 reports deleted, terminated or not found doesn't count. Nor does a KMS key scheduled for deletion or an EKS pod identity association whose cluster is gone, and the check says how many such hits it dropped.
- The runner has every command bootstrap.sh and destroy.sh run, on the PATH the run's children get. `bootstrap/check_tools.py` is the one list of them, and bootstrap.sh runs it again before its first cluster call.

The run gets a state key of its own and `dfe-e2e`/`expires-at` tags (`scripts/cloud_run.py`), and every exit short of SIGKILL tears it down. `scripts/cloud_reaper.py reap` removes what an expired run left, skips the same already-deleted resources the tagging API goes on listing, and does nothing while `DFE_REAPER_AWS_ROLE` is unset. `scripts/cloud_reaper.py reap --run <run id>` reaps that one run now, whatever its expiry, for a run cancelled before its teardown finished. It refuses a run whose record hasn't expired unless `--force` is given, and exits 3 when the id has no run record. Read `scripts/dfe_ops_cloud_guard.py` and `scripts/cloud_reaper.py` for the flags, variables and refusals.

## Credentials, logs and teardown

Preflight rejects a session credential (`AWS_SESSION_TOKEN`) with an expiry it can't read. Every child of a run gets the dial's region as `AWS_REGION`, so a call that names no region never lands outside the run's. A runner outside the VPC hands the guard its address as `DFE_RUN_ENDPOINT_CIDR` (one /32). The run then opens the Kubernetes API's public endpoint to that address alone, in place of the dial's endpoint, and fences the public gateway to that address plus the cluster's NAT addresses. The private endpoint stays on, and the allowance goes with the cluster at teardown.

The GitHub Actions workflows that dispatch a cycle and schedule the reaper aren't in this repository. Their logs carry the account's resource ids and domain, so they run from a private repository that checks this one out and holds the GitHub environments the runner and reaper roles trust by OIDC.

A provider's error body can quote a credential it created a moment before, and an Actions log keeps it. `dfe-ops redact` writes stdin to stdout a line at a time through the failure-evidence redactor, so the step pipes its output through it: `set -o pipefail; tofu apply ... 2>&1 | scripts/dfe-ops redact`. Without `pipefail` the step exits with the redactor's status, 0 whatever tofu exited with. The redactor ignores SIGINT, SIGTERM and SIGHUP and ends at end of input, so a teardown running after the runner cancels the step still has a pipe to write to. A private key block is masked across its lines, and a line past 1 MiB is cut and ends in `***TRUNCATED***`.

The run length is a deadline that apply and the cycle share. A cycle still running at it is stopped with its process tree and the run exits 124, leaving the whole margin (`--teardown-margin`, default 45m) to the teardown. The workload teardown gets half of it, so `tofu destroy` always runs. When that destroy fails, the teardown deletes the network interfaces carrying the run's tag and runs `tofu destroy` once more. The VPC CNI allocates them outside tofu, and one whose node terminated mid-destroy holds its subnet. Nothing else is swept while state remains, and an interface EC2 won't delete is named and left.

## Acceptance stages

`dfe-ops cycle --acceptance-suite <suite>` runs `acceptance` as a stage after smoke and before ui, from the deploy's terraform outputs and as its minted admin. A failed stage skips the rest and destroy still runs. With the source suite it runs the filebeat case. `--acceptance-source-case <case>` picks another, and repeated it runs one stage per case in order, so `--acceptance-source-case syslog` twice runs the second on topics the first deleted. On the guarded cloud cycle, pass it through `cycle_args`.

The suite runs from the dfe-engine checkout `acceptance --repo` names, and that checkout must be the exact tag the stack under test pins (`apps.dfe-engine` in versions.yaml) on a clean tree. The same goes for the checkouts the source suite reads its programs from (`dfe-transform-vrl`, and `dfe-transform-vector` for the vector case) and for the dfe-ui checkout the `ui` stage runs. The source suite's corpus comes from the engine checkout. Otherwise `acceptance`, `ui` and the cycle (before it deploys anything) stop, naming both versions. `--dev` runs a local tree on purpose and prints a WARNING with both versions.

The source and edge suites leave nothing behind. Each reads the deployment before the run and again after its teardown: the receiver's ConfigMaps, every Deployment and its replicas (one an HPA scales is left out), the sources the engine lists, the receiver's lumberjack overlay and the harness namespaces. Any difference fails the run with a `no-trace-<part>` row, on a pass and on a failure alike. `--keep` leaves its source and the apps named after it, nothing else. The edge suite leaves out the receiver ConfigMaps, which `dfe-ops` rolls with the allow list and restores after the run.

## The edge stage

`--acceptance-suite edge` tests that the receiver's public door lets in the address on the allow list and no other. It admits one address on the ingest door and sends a record from it. The send has to be accepted, the row has to land in `dfe.main`, and both of the DFE console's search views have to find it. Then it sends from the cluster's NAT egress, which the list doesn't name, and expects a refusal. That tests the list rather than a dead door.

The stage writes the allow list to the deploy repo's overlay and puts it back afterwards (`--keep` leaves it). A cloud lane alone has a public load balancer to send to, so `all` never includes it. It reads two inputs:

- `DFE_RUN_INGEST_ALLOW_CIDRS` is the allow list, comma or space separated, taken from the environment or an `--env-file`. The suite's sender has to sit inside one entry, and the cluster's egress outside every entry. No entry may be `/0`, because a refusal can't prove a list that admits everyone. `DFE_RUN_INGEST_ALLOW_CIDR`, one network, is read when the list is unset.
- `DFE_EGRESS_CIDRS` is the cluster's NAT egress as /32s, taken from the cloud root's tofu output through `--from-terraform`.

A missing or `/0` allow address is rejected before it costs a cluster: `dfe-ops cloud-cycle` rejects it ahead of the preflight and the apply, and `dfe-ops cycle` ahead of the deploy.

## Two runs at once

A second run needs names of its own, and a checkout of its own because each writes its tfvars into the root. A run stops before it creates anything where the root holds another run's `zz-dfe-run.auto.tfvars.json`, which a failed teardown leaves behind too. Name it on its copy of the dial, before the tofu render and the sizing read it:

```bash
python3 scripts/cycle_backend.py --dial "$RUNNER_TEMP/deployment.yaml" --run-name r2
```

That moves the deployment's name, its state key, its secrets path, the zones it publishes in and a named registry cache. The preflight compares the name, the secrets path, the registry cache and `dns.public_zone` with every live run's record and rejects a run that shares one. `dfe.example.com` becomes `r2-dfe.example.com`, so with no `dns.parent_zone_id` you delegate it yourself. `engine`, `pki` and a name that makes the registry cache's longer than ECR takes are rejected.

## Choosing the backend for one run

`scripts/cycle_backend.py --dial <file> --backend <name>` picks what a run deploys against without editing the one dial. `default` runs the dial as written. Any other name applies `scripts/cycle-backends/<name>.yaml` over it, so it has to run before the tofu render and the sizing read the dial. An overlay commits the settings alone (`msk` sets `kafka.provider: msk` and the `kafka.msk` block), and a value written `env:<NAME>` is read from the environment, so no host or cluster id reaches the repository or its logs.

| Backend | Deploys against | Env vars |
|---|---|---|
| `msk` | AWS MSK brokers the run creates | - |
| `confluent-cloud` | a Confluent Cloud Basic cluster per run | `DFE_CYCLE_CONFLUENT_ENVIRONMENT_ID` |
| `redpanda-cloud` | a Redpanda Cloud Serverless cluster per run | `DFE_CYCLE_REDPANDA_RESOURCE_GROUP_ID` |
| `clickhouse-cloud` | the standing ClickHouse Cloud service | `DFE_CYCLE_CH_HOST`, `DFE_CYCLE_CH_USER` |
| `edgestream` | the dial's own broker and datastore, with the [tunnel forwarder](deployment/edge-vpn.md) the [EdgeStream suite](edgestream-suite.md) dials on AWS | - |

The Confluent Cloud and Redpanda Cloud clusters use a public endpoint, in a standing environment and a standing resource group. Confluent Cloud topics are capped at 8388608 bytes. `clickhouse-cloud` runs beside the broker the dial names.

Every backend a run names is its AWS instance, and the plan rejects one on another cloud ([deployment/managed-backends.md](deployment/managed-backends.md)).

### MSK runs last, and rarely

An MSK cluster is the slowest thing a run builds: one run took 41m14s to create, and the EKS cluster sat built and idle for about 27 minutes of that wait. Brokers bill by the broker-hour and the cluster, nodes and NAT gateways bill by the hour through all of it, for no test value. So iterate on `confluent-cloud` or `redpanda-cloud`, and run `msk` once, after the shared external-Kafka changes have passed on one of them.

An MSK cluster can't be paused either, so it bills from create to delete whether a test is running or not. MSK is re-tested on explicit approval alone, for a change that needs a live MSK cluster to test.
