<!--
Project:   DFE (Data Fusion Engine) - product suite
File:      docs/deployment/aws-teardown.md
Purpose:   Operator guide for tearing a DFE cluster on AWS down -- lifecycle
           tags, the teardown order, and sweeping what is left.
Language:  Markdown
License:   see repository LICENSE
Copyright: HyperI / DFE contributors
-->

# DFE on AWS -- Teardown

Provisioning is in [aws.md](aws.md). Running the cluster is in [aws-operations.md](aws-operations.md).

## Lifecycle tags

- `tags.lifecycle: ephemeral` (tyre-kick, provision-test-destroy) is the one governance tag that changes what gets built and not just what gets labelled. It sets the secret recovery windows on the deployment's secrets and the Kafka SCRAM credential to 0 days instead of 30. It sets redpanda-cloud's `allow_deletion` to true instead of Redpanda's default refusal. So a tyre-kick deployment tears down cleanly, anything else keeps the provider's normal deletion protection, and nobody has to remember a per-resource flag.
- The tag also decides what a destroy keeps. An ephemeral deployment's KMS key is scheduled for deletion (7 days) and its ClickHouse object-store, CloudTrail and session-log buckets go with their objects. Any other deployment keeps the key and all three buckets, each with its policy, encryption and lifecycle, because tofu forgets them and doesn't delete them. A bare `tofu destroy` then ends with `Destroy was successful but left behind forgotten instances` unless you pass `-suppress-forget-errors`. `dfe-ops teardown --with-terraform` passes it on a persistent deployment alone, read from the root's `retained_on_destroy` output, and its last lines name the kept key and each kept bucket. Delete the buckets once nothing needs what they hold, then schedule the key's deletion.
- The tag decides what happens to the internal CA root external-secrets pushed under `<project>/<env>/pki/`. On an ephemeral deployment the root's `pushed_secrets_prefix` output names that path and `dfe-ops teardown --with-terraform` force-deletes everything under it once `tofu destroy` succeeds. A persistent deployment leaves the output empty so its root outlives the destroy and a rebuild under the same name keeps its trust.
- Every `dfe-ops` command against an ephemeral dial that provisions a cloud opens with one stderr line. It gives the resolved `compute_bucket` from `sizing/resolved.yaml` (a T-shirt bucket, never a rate) and how long the cluster has been up. <!-- doc-paths: ignore --> Deployment age comes from the root's `cluster_created_at` output. A dial with no cluster behind it reports the age as unavailable. Neither reading may fail the command.
- A managed node group gets a launch template when the registry cache writes a node script. Adding one to an existing node group replaces the group.

## Tearing down

- Start teardown as soon as your last check succeeds. The managed Kafka cluster takes longest to create and to delete, so it goes down first. When you're testing, batch your checks into one full cloud cycle and don't run one per finding ([cloud-cycle.md](../cloud-cycle.md#batching-a-full-cloud-cycle)).
- `bootstrap/destroy.sh` deletes the node pools' Application, `karpenter-pools-<cluster>` found by its name, once the load balancers are released. It keeps Karpenter itself until every NodeClaim and the pools' Application are gone (up to 600s). Only Karpenter clears the finalizers on its pools, and a node left running holds its subnets so `tofu destroy` fails on them. On a test run its last step terminates any node a Karpenter pool launched for that run and cluster.
- The dfe-hyperdx store keeps its volumes (reclaim policy `Retain`) while it runs. Once the DocumentDB operator has gone, `bootstrap/destroy.sh` sets the volumes labelled `documentdb.io/cluster=dfe-documentdb,documentdb.io/namespace=cnpg` to `Delete` so the EBS CSI driver deletes each one with its disk. A disk any deleted namespace still claims after 180 seconds is named and the teardown exits 4. The one exception is a storage class that sets `Retain` itself: its volumes stay and each is named with the command that deletes it.
- A `tofu destroy` run without `bootstrap/destroy.sh` leaves the claimed disks behind.
- Tear down with `tofu destroy` in `terraform/environments/aws`, and delete the Kubernetes workloads first. Anything that made a load balancer, a volume or a DNS record did so through a controller, and `tofu destroy` doesn't know about it.
- The cluster module orders its own destroy: node groups, then the vpc-cni add-on, then a sweep of pod network interfaces the CNI leaked, then the cluster, then the private zone's record cleanup. A leaked `available` interface holds the cluster security group, EKS can't delete that group with the cluster, and the VPC delete fails on it. The sweep deletes only `available` interfaces tagged `node.k8s.amazonaws.com/instance_id` in the deployment's VPC, retries while one is still detaching, then fails the destroy where it stands, not later as the VPC's `DependencyViolation`. The zone cleanup sends one change batch, which Route 53 caps at 1000 changes. A bigger zone is rejected whole and the destroy ends on `HostedZoneNotEmpty`, which names the remaining records.

## Rebuilding a persistent deployment under the same name

A persistent destroy leaves the key and the three buckets in the account, so an apply under the same dial name fails creating them (`BucketAlreadyOwnedByYou`). Import them first, from `terraform/environments/aws`, so the new deployment takes over the kept data and doesn't start beside it. The key and each bucket are in the `kept` lines the teardown printed. The key's ID is its ARN after `key/`, and a bucket's name is its ARN after `arn:aws:s3:::`.

Each address, with the ID it imports:

- `module.cluster.aws_kms_key.retained[0]` takes the key's ID.
- `module.cluster.module.clickhouse_object_store.<resource>.retained[0]` takes the ClickHouse bucket's name.
- `module.cloudtrail_bucket[0].<resource>.retained[0]` takes the CloudTrail bucket's name, and exists only with `cloudtrail.enabled`.
- `module.toolbox_session_logs.<resource>.retained[0]` takes the session-log bucket's name.

`<resource>` is each of `aws_s3_bucket`, `aws_s3_bucket_public_access_block`, `aws_s3_bucket_ownership_controls`, `aws_s3_bucket_policy`, `aws_s3_bucket_server_side_encryption_configuration` and `aws_s3_bucket_lifecycle_configuration`, all imported by the bucket's name, plus `aws_s3_bucket_versioning` on the CloudTrail and session-log buckets. For example:

```bash
tofu import 'module.cluster.aws_kms_key.retained[0]' 00000000-0000-0000-0000-000000000000
tofu import 'module.toolbox_session_logs.aws_s3_bucket.retained[0]' dfe-toolbox-session-logs-000000000000
```

Then `tofu plan` shows the imported resources unchanged and everything else to create. The key's alias is recreated, pointing at the imported key.

## Sweeping what is left

- Run `python3 scripts/cloud_sweep.py --region <region>` read-only to see what's left. Add `--exclude-bucket <state bucket>` so the state store is never a candidate. Add `--delete` once you've read the listing, and not before.
- `--delete` needs `--account <12-digit>`, checked against `aws sts get-caller-identity` before anything is touched. It stops on a mismatch or a missing `--account`, the same guard both tofu roots have against running in the wrong account. It prints the full eligible list and asks for a typed `yes` before deleting anything. `--yes` skips that prompt for a CI run.
- `--include-untagged` widens the sweep to every resource the listers found, tagged or not, which turns `--delete` into a region-wide wipe of the account (`--exclude-bucket` and any `--protected-tag`, default `lifecycle=permanent`, are exempt). Without it, `--delete` removes resources matching the tag filter and nothing else. The AWS account defaults are never listed or touched: the default VPC and everything that comes with it, and AWS-managed KMS aliases.
- `--expired` selects resources with a `dfe-e2e` run tag that has an `expires-at` past `--grace` (default 1h), plus any non-default security group with no run tag inside a VPC so selected. EKS creates its cluster security group untagged and outside tofu state, and the VPC can't be deleted while it stands. Unattended runs and their reaper are in [cloud-cycle.md](../cloud-cycle.md#unattended-cloud-runs).
