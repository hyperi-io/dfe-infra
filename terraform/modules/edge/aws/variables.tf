// The edge module's AWS flavour: everything whose job is to decide whether
// traffic from outside the cluster may reach a DFE workload. The cluster module
// keeps the private zone, because nothing crosses that line.
//
// The whole module is gated by the root's `count` (terraform/environments/aws/
// main.tf), so nothing here carries an `enabled` input -- a disabled edge is a
// module instance that does not exist, not one full of zero-count resources.

variable "name" {
  description = "Name prefix for every resource this module creates -- the same deployment name the cluster module is given, so a role reads as this deployment's."
  type        = string

  // It goes into a security group description, which takes 255 characters and few symbols.
  validation {
    condition     = can(regex("^[a-zA-Z0-9_-]{1,64}$", var.name))
    error_message = "name must be 1 to 64 letters, digits, hyphens and underscores."
  }
}

variable "env" {
  description = "Deployment environment, echoed into tags and descriptions."
  type        = string

  // It goes into a security group description, which takes 255 characters and few symbols.
  validation {
    condition     = can(regex("^[a-zA-Z0-9_-]{1,64}$", var.env))
    error_message = "env must be 1 to 64 letters, digits, hyphens and underscores."
  }
}

variable "cluster_name" {
  description = "The EKS cluster every Pod Identity association here binds against (kubernetes-cluster/aws's cluster_name output). Pod Identity resolves a credential by cluster, namespace and service account, so an association naming the wrong cluster hands the controller nothing and the controller still reports Ready."
  type        = string
}

variable "network" {
  description = "Where the tunnel forwarder lands (kubernetes-cluster/aws's network output). cidr scopes the forwarder's egress to the cluster's own nodes; azs and public_subnet_ids are parallel lists, so the zone the forwarder pins to selects the subnet it launches in. The forwarder holds an Elastic IP, which is only delivered where the subnet's route table sends 0.0.0.0/0 at an internet gateway, so it takes the PUBLIC list. The IAM half of this module needs no network at all."
  type = object({
    vpc_id            = string
    cidr              = string
    azs               = list(string)
    public_subnet_ids = list(string)
  })
}

variable "node_security_group_id" {
  description = "The group every cluster node carries (kubernetes-cluster/aws's cluster_security_group_id). EKS attaches that one group to a managed node group's instances, because no launch template gives them one of their own, and its ingress admits its own members alone -- so a packet the forwarder DNATs at a nodePort is dropped at the node until this module names the forwarder's group on it. Read only on address.mode forwarder; byo adds no rule to it at all."
  type        = string
}

variable "kms_key_arn" {
  description = "The deployment's customer-managed key (kubernetes-cluster/aws's kms_key_arn output), encrypting the forwarder's root volume. This module NEVER writes to the key's own resource policy -- aws_kms_key_policy replaces the whole policy and the cluster module is its one owner."
  type        = string
}

variable "pod_identity_trust_policy_json" {
  description = "The trust policy an in-cluster workload identity assumes (kubernetes-cluster/aws's pod_identity_trust_policy_json output). Taken from the cluster module rather than rebuilt here, so this module mints a role without knowing how this cloud expresses cluster trust."
  type        = string
}

variable "private_zone_arn" {
  description = "The cluster module's private hosted zone (its private_zone_arn output). external-dns is ONE controller writing both zones, so its role lives here with the public zone and is granted the private one by ARN -- narrowing this to the public zone alone would leave every internal record unwritten."
  type        = string
}

variable "dns" {
  description = "public_zone is the delegated zone the exposed UIs answer on, created when non-empty. Empty means no public names, no public zone, and no DNS-01 identity for cert-manager to assume. parent_zone_id is the Route 53 zone in this account that public_zone sits under. When it is set, the apply writes the parent's NS record for public_zone and destroy removes it. Empty leaves the delegation to the deployer."
  type = object({
    public_zone    = string
    parent_zone_id = optional(string, "")
  })
}

variable "tunnel" {
  description = <<-DESCRIPTION
    The fleet tunnel's cloud-side address (the dial's edge.ingest.tunnel).

    address.mode is `byo` -- an address the deployer already has in front of
    culvert's NodePort -- or `forwarder`, which is this module's own Elastic IP
    on a small instance that DNATs to the cluster's nodes. The tier-2 opt-in is
    one instance and one static address, both billed hourly.

    address.instance_type and address.root_volume are auto-selected by the
    shape resolver, newest arm64 generation in the region: the root reads them
    from the resolved shape the dial's edge.ingest.tunnel.address.shape_ref
    names, the `toolbox` use case by default. Both are read on mode forwarder
    alone. The forwarder is sized by BANDWIDTH, since it moves every tunnel
    byte and does nothing else, and within a burstable family the baseline
    network bandwidth rises with the size.

    address.ami_id is the newest AL2023 arm64 AMI in the region that clears
    the release gates in versions.yaml's node-images block, auto-selected by
    scripts/resolve_sizing.py images from the family of the SSM parameter
    /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64, else
    the root's tfvars forwarder_ami_id. Read on mode forwarder alone, and
    refused there when null.

    address.zone pins the instance to one availability zone, because a hop to a
    node in another zone crosses a boundary billed per GB. Empty takes the
    network's first zone, and the public subnet in that zone is what the
    instance launches in.

    openvpn follows the culvert chart's own listeners list, which exposes
    WireGuard and OpenVPN over UDP by default -- false opens 51820 alone.

    source_ranges is the tunnel's allow-list, the same list the chart's
    exposure.loadBalancerSourceRanges carries. Empty is 0.0.0.0/0 by design: an
    edge fleet dialling in from anywhere is the normal case.

    node_ports must match the nodePort the culvert chart pins for each listener
    -- a DNAT aimed at a port nothing listens on is a tunnel that never
    connects, and Kubernetes would otherwise allocate a port tofu cannot know.
  DESCRIPTION

  type = object({
    address = optional(object({
      mode          = optional(string, "byo")
      instance_type = optional(string)
      ami_id        = optional(string)
      root_volume = optional(object({
        type     = string
        size_gib = number
      }))
      zone = optional(string, "")
    }), {})
    openvpn       = optional(bool, true)
    source_ranges = optional(list(string), [])
    node_ports = optional(object({
      wireguard = optional(number, 31820)
      openvpn   = optional(number, 31194)
    }), {})
  })

  default = {}

  validation {
    condition     = contains(["byo", "forwarder"], var.tunnel.address.mode)
    error_message = "tunnel.address.mode must be byo (an address the deployer brings) or forwarder (this module's own Elastic IP)."
  }

  validation {
    condition     = var.tunnel.address.mode != "forwarder" || can(regex("^[a-z][a-z0-9]*g[a-z]*\\.[a-z0-9-]+$", var.tunnel.address.instance_type))
    error_message = "tunnel.address.instance_type must name a Graviton (arm64) family on mode forwarder -- the generation letter is followed by a literal 'g' (t4g, m7g, c8gn, ...) -- to match the AL2023 arm64 AMI this module launches. Got ${coalesce(var.tunnel.address.instance_type, "nothing")}."
  }

  validation {
    condition     = var.tunnel.address.mode != "forwarder" || var.tunnel.address.root_volume != null
    error_message = "tunnel.address.root_volume must carry the forwarder's root disk type and size on mode forwarder -- the root reads both from the resolved shape."
  }

  validation {
    condition     = var.tunnel.address.mode != "forwarder" || can(regex("^ami-([0-9a-f]{8}|[0-9a-f]{17})$", var.tunnel.address.ami_id))
    error_message = "tunnel.address.ami_id must be an AMI id on mode forwarder, and none was resolved. Run scripts/resolve_sizing.py images, or set forwarder_ami_id in terraform.tfvars. Got ${coalesce(var.tunnel.address.ami_id, "nothing")}."
  }

  validation {
    condition = alltrue([
      for port in [var.tunnel.node_ports.wireguard, var.tunnel.node_ports.openvpn] :
      port >= 30000 && port <= 32767
    ])
    error_message = "every tunnel.node_ports entry must sit in the Kubernetes node-port range 30000-32767 -- the API server refuses a Service asking for anything else."
  }
}

variable "receiver" {
  description = "The receiver's own NLB (argocd/values/apps/dfe-receiver/aws.yaml), which the chart renders on exposure.groups.ingest.door loadbalancer once the ingest group names its senders. eips allocates one Elastic IP per public subnet for it, on by default, because an NLB takes Elastic IPs at creation only and Shield Advanced protects an NLB through them alone. Each address is billed hourly whether or not the NLB exists, the same rate the NLB's own public addresses carry. false allocates none, and the NLB takes AWS-assigned addresses that change when it is recreated."
  type = object({
    eips = optional(bool, true)
  })
  default = {}
}

variable "extra_self_ranges" {
  description = "Addresses beyond egress_addresses that this deployment's own tooling reaches the public gateway from, such as a guarded test run's runner. They join self_ranges, which every web exposure group admits. Never a deployer's allow list: those are the gateway chart's exposure.groups, in the deploy repo."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.extra_self_ranges : can(cidrhost(cidr, 0))])
    error_message = "every extra_self_ranges entry must be a CIDR range with its prefix length -- a load balancer security group refuses a bare address."
  }

  // Every web group admits these, so a /0 would open the console, api and admin groups alike.
  validation {
    condition     = alltrue([for cidr in var.extra_self_ranges : !endswith(trimspace(cidr), "/0")])
    error_message = "an extra_self_ranges entry of /0 is every address, and every web exposure group admits self_ranges. Name the one address the tooling calls from."
  }
}

variable "gateway_trusted_proxy_cidrs" {
  description = "L7 proxies in front of the load balancer whose X-Forwarded-For names the client, such as a CDN's: the dial's edge.product.trusted_proxy_cidrs. Empty trusts no forwarded header."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.gateway_trusted_proxy_cidrs : can(cidrhost(cidr, 0))])
    error_message = "every gateway_trusted_proxy_cidrs entry must be a CIDR range with its prefix length."
  }

  // Every peer inside a /0 is trusted, so Envoy takes the client from the leftmost X-Forwarded-For entry, which the caller writes.
  validation {
    condition     = alltrue([for cidr in var.gateway_trusted_proxy_cidrs : !endswith(trimspace(cidr), "/0")])
    error_message = "a gateway_trusted_proxy_cidrs entry of /0 trusts every address, so the fence becomes an X-Forwarded-For header the client writes. Name only the ranges of the CDN or other L7 proxy in front."
  }
}

variable "egress_addresses" {
  description = "The public addresses the cluster's own pods leave from (kubernetes-cluster/aws's nat_public_ips). A caller inside the cluster that uses the gateway's public hostname arrives from one of these, so a fence without them refuses the deployment's own traffic."
  type        = list(string)
  default     = []
}

variable "tags" {
  description = "The governance tag set, applied to every taggable resource through the provider's default_tags. Merged here only where a resource takes a Name of its own."
  type        = map(string)
}

variable "permissions_boundary" {
  description = "IAM policy ARN set as the permissions boundary on every role this module creates, or null for none."
  type        = string
  default     = null
}

variable "iam_path" {
  description = "IAM path for every role, policy and instance profile this module creates, or null for the default \"/\"."
  type        = string
  default     = null
}
