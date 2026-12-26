#!/bin/bash
# Point the tunnel listeners at the cluster's running nodes. The dfe-tunnel-forwarder timer runs this every minute.
#
# The unit's env file sets REGION, CLUSTER_NAME, VPC_ID, VPC_CIDR and PORT_MAP, one "listen:nodeport" pair per listener.
# The rules are rebuilt whole on every run, so a reboot gets them back.
#
# The node list comes from ec2:DescribeInstances, the one grant this instance has, so a node that runs in EC2 but is
# NotReady in Kubernetes is still a target. culvert runs with externalTrafficPolicy: Cluster
# (argocd/values/edge-aws.yaml), so any node forwards to its pod.
set -euo pipefail

jump() { # table, built-in chain, our chain
  iptables -t "$1" -C "$2" -j "$3" 2>/dev/null || iptables -t "$1" -I "$2" 1 -j "$3"
}

# The nat table turns connection tracking on, so the drop has to be in place before it loads.
iptables -N DFE_TUNNEL_IN 2>/dev/null || true
jump filter INPUT DFE_TUNNEL_IN

# Each iptables-restore replaces only the chains it names, in one step, so a client never meets half a rule set.
{
  echo '*filter'
  echo ':DFE_TUNNEL_IN - [0:0]'
  echo ':DFE_TUNNEL_FWD - [0:0]'
  echo '-A DFE_TUNNEL_FWD -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT'
  for pair in $PORT_MAP; do
    # A packet no DNAT rule took is dropped here, before conntrack keeps it. Kept, it pins that client to no node for as
    # long as the client redials.
    echo "-A DFE_TUNNEL_IN -p udp --dport ${pair%%:*} -j DROP"
    echo "-A DFE_TUNNEL_FWD -p udp -d $VPC_CIDR --dport ${pair##*:} -j ACCEPT"
  done
  # The EC2 source/destination check is off, so nothing else may pass through.
  echo '-A DFE_TUNNEL_FWD -j DROP'
  echo COMMIT
  echo '*nat'
  echo ':DFE_TUNNEL_POST - [0:0]'
  for pair in $PORT_MAP; do
    # The node's reply has to come back through this instance, so the node must see it as the source.
    echo "-A DFE_TUNNEL_POST -p udp -d $VPC_CIDR --dport ${pair##*:} -j MASQUERADE"
  done
  echo COMMIT
} | iptables-restore --noflush
iptables -t nat -N DFE_TUNNEL 2>/dev/null || true
jump filter FORWARD DFE_TUNNEL_FWD
# Only once the drop above is in, so a run whose rules fail to load forwards nothing.
sysctl -qw net.ipv4.ip_forward=1
jump nat PREROUTING DFE_TUNNEL
jump nat POSTROUTING DFE_TUNNEL_POST

# EKS managed node groups and Karpenter both tag an instance kubernetes.io/cluster/<name>. The vpc-id filter keeps out an
# instance tagged in another VPC, because ec2:DescribeInstances takes no resource scope.
found=$(aws ec2 describe-instances \
  --region "$REGION" \
  --filters \
  "Name=tag:kubernetes.io/cluster/$CLUSTER_NAME,Values=owned,shared" \
  "Name=vpc-id,Values=$VPC_ID" \
  "Name=instance-state-name,Values=running" \
  --query 'Reservations[].Instances[].PrivateIpAddress' \
  --output text)
nodes=$(tr -s '[:space:]' '\n' <<<"$found" | sed -e '/^$/d' -e '/^None$/d' | sort)
if [ -z "$nodes" ]; then
  logger -t dfe-tunnel-forwarder "no running node has the cluster tag, so the rules stay as they are"
  exit 0
fi
count=$(wc -l <<<"$nodes")
before=$(iptables -t nat -S DFE_TUNNEL | sed -n 's/.*--to-destination \([0-9.]*\):.*/\1/p' | sort -u)

{
  echo '*nat'
  echo ':DFE_TUNNEL - [0:0]'
  for pair in $PORT_MAP; do
    left=$count
    for ip in $nodes; do
      # Each rule takes 1/(nodes left) of what reaches it, so every node gets the same share.
      share=$(awk -v n="$left" 'BEGIN { printf "%.6f", 1 / n }')
      echo "-A DFE_TUNNEL -p udp --dport ${pair%%:*} -m statistic --mode random --probability $share -j DNAT --to-destination $ip:${pair##*:}"
      left=$((left - 1))
    done
  done
  echo COMMIT
} | iptables-restore --noflush

# conntrack holds a client on its node while the client keeps sending, so a node that has gone has its entries deleted.
for ip in $before; do
  grep -qxF "$ip" <<<"$nodes" || conntrack -D -p udp --reply-src "$ip" >/dev/null 2>&1 || true
done

logger -t dfe-tunnel-forwarder "$count node(s), listeners $PORT_MAP"
