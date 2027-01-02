// Small and Medium planned on the tfvars scripts/resolve_sizing.py writes for them, with the toolbox and the tunnel forwarder on.
// scripts/tests/test_fixed_tiers.py holds each fixture to a fresh resolve. Providers are mocked and every module is planned for real.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "000000000000"
      arn        = "arn:aws:iam::000000000000:role/mock"
    }
  }

  mock_data "aws_iam_session_context" {
    defaults = {
      issuer_arn = "arn:aws:iam::000000000000:role/mock"
    }
  }

  mock_data "aws_partition" {
    defaults = {
      partition = "aws"
    }
  }

  mock_data "aws_region" {
    defaults = {
      region = "us-west-2"
    }
  }

  mock_data "aws_availability_zones" {
    defaults = {
      names = ["us-west-2a", "us-west-2b", "us-west-2c"]
    }
  }

  // A generated policy document or ARN is a random string the provider refuses.
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::000000000000:role/mock"
    }
  }

  mock_resource "aws_iam_policy" {
    defaults = {
      arn = "arn:aws:iam::000000000000:policy/mock"
    }
  }

  mock_resource "aws_eks_cluster" {
    defaults = {
      certificate_authority = [{ data = "bW9jaw==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-west-2.amazonaws.com/id/MOCK" }] }]
    }
  }

  mock_resource "aws_sqs_queue" {
    defaults = {
      arn = "arn:aws:sqs:us-west-2:000000000000:mock"
    }
  }

  mock_resource "aws_kms_key" {
    defaults = {
      arn = "arn:aws:kms:us-west-2:000000000000:key/00000000-0000-0000-0000-000000000000"
    }
  }

  mock_resource "aws_secretsmanager_secret" {
    defaults = {
      arn = "arn:aws:secretsmanager:us-west-2:000000000000:secret:AmazonMSK_mock-aBcDeF"
    }
  }

  mock_resource "aws_msk_configuration" {
    defaults = {
      arn = "arn:aws:kafka:us-west-2:000000000000:configuration/dfe-example/00000000-0000-0000-0000-000000000000-3"
    }
  }

  mock_resource "aws_msk_cluster" {
    defaults = {
      arn                          = "arn:aws:kafka:us-west-2:000000000000:cluster/dfe-example/00000000-0000-0000-0000-000000000000-3"
      cluster_uuid                 = "00000000-0000-0000-0000-000000000000-3"
      bootstrap_brokers_sasl_scram = "b-1.mock.kafka.us-west-2.amazonaws.com:9096"
      bootstrap_brokers_sasl_iam   = "b-1.mock.kafka.us-west-2.amazonaws.com:9098"
    }
  }

  // The toolbox refuses a tunnel address that is not an IPv4 address.
  mock_resource "aws_eip" {
    defaults = {
      id        = "eipalloc-0000000000000000f"
      public_ip = "198.51.100.42"
    }
  }
}

mock_provider "random" {}

mock_provider "confluent" {}

mock_provider "redpanda" {}

// RFC 5737 addresses and the reserved example domain only: this repository is
// public.
variables {
  provision = {
    cloud   = "aws"
    account = "000000000000"
    region  = "us-west-2"
    cidr    = "10.90.0.0/16"
  }

  name               = "dfe-example"
  env                = "test"
  kubernetes_version = "1.36"

  node_image       = { family = "AL2023_ARM_64_STANDARD", version = "1.36.4-20261012" }
  instance_ami_id  = "ami-0123456789abcdef0"
  forwarder_ami_id = "ami-0123456789abcdef1"

  eks_addon_versions = jsondecode(file("example.tfvars.json")).eks_addon_versions
  lambda_runtimes    = jsondecode(file("example.tfvars.json")).lambda_runtimes

  network   = { nat = "single", az_count = 3, subnet_newbits = 4 }
  endpoint  = { public = false, allowed_cidrs = [] }
  dns       = { private_zone = "dfe-example.internal", public_zone = "" }
  telemetry = { sink = "otel", retention_days = 2, forced_retention_days = 1, eks_log_types = ["audit"] }

  storage_class = "gp3"

  edge = {
    enabled = true
    tunnel = {
      address = { mode = "forwarder", shape_ref = "toolbox" }
    }
  }
  cloudtrail = { enabled = false }

  kafka = { provider = "strimzi" }

  toolbox = {
    enabled                    = true
    aws                        = { shape_ref = "toolbox", operator_role_arn = "arn:aws:iam::000000000000:role/example-operator" }
    ttl_minutes                = 60
    session                    = { idle_timeout_minutes = 15, max_duration_minutes = 240 }
    session_log_retention_days = 90
    tool_versions = {
      kubectl                    = "1"
      helm                       = "1"
      argocd-cli                 = "1"
      tofu                       = "1"
      yq                         = "1"
      aws-cli                    = "1"
      aws-session-manager-plugin = "1"
      clickhouse-client          = "1"
      psql                       = "1"
      kafka-cli                  = "1"
      argocd-cli-arm64-sha256    = "1111111111111111111111111111111111111111111111111111111111111111"
      yq-arm64-sha256            = "2222222222222222222222222222222222222222222222222222222222222222"
      kafka-cli-signer           = "1:3333333333333333333333333333333333333333"
    }
  }

  secrets = { backend = "aws-sm", ref = "" }

  seeds = {
    "kafka/strimzi" = { password = "" }
    "ui/nextauth"   = { secret = "" }
  }

  endpoints = {
    clickhouse_host = "dfe-clickhouse.clickhouse.svc.cluster.local"
    kafka_bootstrap = "dfe-kafka-bootstrap.strimzi.svc.cluster.local:9092"
  }

  repo_url        = "https://github.com/example/dfe-deploy.git"
  target_revision = "main"

  state = {
    bucket = "example-tfstate"
    key    = "dfe/test/aws.tfstate"
    region = "us-west-2"
  }

  tags = {
    service-name      = "dfe"
    service-namespace = "example"
    environment       = "test"
    owner             = "owner@example.com"
    cost-center       = "experiments"
    lifecycle         = "ephemeral"
    iac-source        = "dfe-infra/terraform/environments/aws"
  }
}

run "small_plans_on_the_resolvers_tfvars" {
  command = plan

  variables {
    profile         = "slim"
    node_pools      = jsondecode(file("tests/fixtures/slim-strimzi.json")).node_pools
    resolved_shapes = jsondecode(file("tests/fixtures/slim-strimzi.json")).resolved_shapes
  }

  assert {
    condition     = module.edge[0].tunnel_zone != ""
    error_message = "the forwarder must plan on the toolbox shape the resolver wrote"
  }
}

run "medium_with_strimzi_plans_on_the_resolvers_tfvars" {
  command = plan

  variables {
    profile         = "single"
    node_pools      = jsondecode(file("tests/fixtures/single-strimzi.json")).node_pools
    resolved_shapes = jsondecode(file("tests/fixtures/single-strimzi.json")).resolved_shapes
  }

  assert {
    condition     = length(module.kafka) == 0
    error_message = "a strimzi broker runs on the general pool, so MSK builds nothing"
  }
}

// The resolver gives MSK its type and volume, and render_dial.py fills the dial's blanks from the floors, a 20 GiB volume included.
run "medium_with_msk_plans_on_the_resolvers_tfvars" {
  command = plan

  variables {
    profile         = "single"
    node_pools      = jsondecode(file("tests/fixtures/single-msk.json")).node_pools
    resolved_shapes = jsondecode(file("tests/fixtures/single-msk.json")).resolved_shapes

    kafka = {
      provider = "msk"
      msk = merge(jsondecode(file("example.tfvars.json")).kafka.msk, {
        broker_count       = 3
        num_partitions     = 12
        broker_storage_gib = 20
      })
    }

    seeds = { "ui/nextauth" = { secret = "" } }
  }

  assert {
    condition     = module.kafka[0].broker_count == 3 && module.kafka[0].broker_storage_gib == 725
    error_message = "the dial's count and the resolved volume must both reach MSK"
  }
}
