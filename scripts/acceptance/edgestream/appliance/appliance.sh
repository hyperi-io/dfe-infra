#!/usr/bin/env bash
#  Project:      dfe-infra
#  File:         appliance.sh
#  Purpose:      Run a VPN client the way an EdgeStream Hub runs one
#  Language:     Bash
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
#
#  PROTOCOL is wireguard, openvpn or none. DESTINATION is the Hub's Destination
#  Routing, the network that must go down the tunnel. The client file is the one
#  culvert issued, unedited: /etc/wireguard/hub.conf or /etc/openvpn/client/hub.ovpn.
set -euo pipefail

TABLE=200
CONSOLE=/etc/ssl/private/console
case "${PROTOCOL}" in
  wireguard) IFACE="hub" ;;
  openvpn) IFACE="tun-es-hub" ;;
  *) IFACE="" ;;
esac

# The kill switch: with no tunnel, the destination goes nowhere rather than out of eth0.
block() { ip route replace blackhole "${DESTINATION}" table "${TABLE}"; }

up() {
  [[ "$(ip rule show)" == *"lookup ${TABLE}"* ]] || ip rule add to "${DESTINATION}" table "${TABLE}"
  block
  if [[ "${PROTOCOL}" == "wireguard" ]]; then
    wg-quick up hub
  else
    # openvpn-client@.service's own command line, plus the device name the Hub sets.
    openvpn --suppress-timestamps --nobind --config /etc/openvpn/client/hub.ovpn \
      --dev "${IFACE}" --dev-type tun --daemon --log /var/log/openvpn.log --writepid /run/openvpn.pid
  fi
  for _ in $(seq 1 60); do
    if [[ "$(ip -4 addr show dev "${IFACE}" 2>/dev/null)" == *inet* ]]; then
      ip route replace "${DESTINATION}" dev "${IFACE}" table "${TABLE}"
      return 0
    fi
    sleep 1
  done
  echo "no address on ${IFACE} after 60s" >&2
  tail -20 /var/log/openvpn.log >&2 || true
  return 1
}

down() {
  block
  if [[ "${PROTOCOL}" == "wireguard" ]]; then
    wg-quick down hub
  else
    kill "$(cat /run/openvpn.pid)"
    # OpenVPN takes its device away as it exits, after kill has returned.
    for _ in $(seq 1 20); do
      ip link show dev "${IFACE}" >/dev/null 2>&1 || return 0
      sleep 0.5
    done
    echo "${IFACE} is still up 10s after the stop" >&2
    return 1
  fi
}

# The Hub's own ssh and web console, on keys this appliance alone has and keeps over a reboot.
admin_ports() {
  if [[ ! -f "${CONSOLE}.crt" ]]; then
    ssh-keygen -q -t ecdsa -b 384 -N "" -f /etc/ssh/ssh_host_ecdsa_key
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-384 -noenc -days 2 \
      -subj "/CN=$(hostname)" -keyout "${CONSOLE}.key" -out "${CONSOLE}.crt" 2>/dev/null
  fi
  mkdir -p /run/sshd
  /usr/sbin/sshd -h /etc/ssh/ssh_host_ecdsa_key
  openssl s_server -accept 443 -cert "${CONSOLE}.crt" -key "${CONSOLE}.key" -www >/dev/null 2>&1 &
}

case "${1:-}" in
  run)
    admin_ports
    [[ -z "${IFACE}" ]] || up || true
    exec sleep infinity
    ;;
  up) up ;;
  down) down ;;
  address) ip -4 -o addr show dev "${IFACE}" | awk '{sub("/.*", "", $4); print $4}' ;;
  *)
    echo "usage: appliance run|up|down|address" >&2
    exit 2
    ;;
esac
