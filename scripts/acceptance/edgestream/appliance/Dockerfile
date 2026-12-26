# A stand-in for an EdgeStream Hub appliance: the Hub's distro, VPN clients and Vector.
# Built by scripts/acceptance/edgestream/hub.py for one acceptance run and never published.
FROM docker.io/timberio/vector:0.64.0-debian@sha256:7082f74b3b403057f75fdde4233a61e91c665b3c94106cd1792b86c2a5042a63 AS vector

FROM docker.io/library/debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
# Unpinned: the image lives for one run and trixie moves these with its security updates.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates curl iproute2 netcat-openbsd openresolv openssh-server openssl openvpn \
        wireguard-tools \
    && rm -rf /var/lib/apt/lists/* /etc/ssh/ssh_host_*
COPY --from=vector /usr/bin/vector /usr/local/bin/vector
COPY appliance.sh /usr/local/bin/appliance
COPY vector.yaml /etc/vector/hub.yaml
# `vector validate` wants the data_dir its own image ships.
RUN chmod 0755 /usr/local/bin/appliance && mkdir -p /var/lib/vector
ENTRYPOINT ["/usr/local/bin/appliance", "run"]
