#  Project:      dfe-infra
#  File:         acceptance/edgestream/steps.py
#  Purpose:      What each row of the edgestream suite decides: the tunnel an
#                appliance dials, what it may reach, and what it may not.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""edgestream.steps -- the decisions behind the suite's rows.

Each reads what kubectl, an appliance or the datastore answered, so the tests
make them with recorded answers.
"""

import contextlib
import ipaddress
import re
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from kubectl_cli import kubectl_json

from acceptance.clients import Datastore, table_ref
from acceptance.edge.steps import kubectl
from acceptance.edgestream import hub, overlay
from acceptance.source import edgestream
from acceptance.source import steps as source_steps

NAMESPACE = "culvert"
SELECTOR = "app.kubernetes.io/name=dfe-culvert"
RECEIVER_SERVICE = "dfe-receiver"
TUNNEL_POLICY = "dfe-receiver-ingest-tunnel"
# On AWS the tunnel is a NodePort behind an address only the cluster secret names.
CLUSTER_SECRET = ("argocd", "dfe-cluster")
TUNNEL_ADDRESS = "dfe.hyperi.io/tunnel_address"
CLIENTS = "/etc/vpn/clients"
# The Hub's own web console, which the appliance image listens on.
CONSOLE_PORT = 443
CONSOLE_CERTIFICATE = "/etc/ssl/private/console.crt"
SSH_PORT = 22
SSH_HOST_KEY = "/etc/ssh/ssh_host_ecdsa_key.pub"
DFE_OPS = Path(__file__).resolve().parents[2] / "dfe-ops"
# What `dfe-ops bastion hub` prints once it is listening.
LISTENING = re.compile(r"127\.0\.0\.1:(\d+) reaches ")
HUB_DEADLINE = 60.0
HANDSHAKE_SECONDS = 15
# The landing table, and the one the engine's edgestream-hub preset routes to.
TABLES = ("main", "edgestream-hub-syslog")
DIAL_DEADLINE = 120.0
LANDED_DEADLINE = 180.0
# culvert rereads its revocations each minute, and several pods first wait on the kubelet's
# refresh of the Secret that holds them.
REVOKED_DEADLINE = 300.0
POLL = 5.0


class SuiteError(RuntimeError):
    """The cluster did not give the suite what it needs to go on."""


@dataclass(frozen=True, slots=True)
class Tunnel:
    """The VPN an appliance dials, and what it sends to down it."""

    pod: str
    server: str
    address: str
    destination: str
    receiver: str
    forbidden: Mapping[str, tuple[str, int]]

    @property
    def ingest_url(self) -> str:
        """Where the Hub's ``http`` destination posts."""
        return f"http://{self.receiver}:{overlay.HTTP_PORT}/ingest"

    @property
    def push_target(self) -> str:
        """Where the Hub's ``vector`` destination connects."""
        return f"{self.receiver}:{overlay.GRPC_PORT}"


def wait_until(
    check: Callable[[], str], deadline: float, interval: float = POLL
) -> str:
    """Call *check* until it returns nothing or *deadline* passes, and return its last complaint."""
    until = time.monotonic() + deadline
    while True:
        problem = check()
        if not problem or time.monotonic() >= until:
            return problem
        time.sleep(interval)


def steady(check: Callable[[], str], times: int = 3) -> Callable[[], str]:
    """Return *check*, passing only once it has passed *times* calls in a row."""
    passed = 0

    def steadied() -> str:
        nonlocal passed
        problem = check()
        passed = 0 if problem else passed + 1
        return problem or ("" if passed >= times else "it stopped only just now")

    return steadied


# --- the tunnel -------------------------------------------------------------------


def ready_pod(pods: Mapping) -> str:
    """Return the first tunnel pod that is Ready and staying, or empty."""
    for item in pods.get("items") or []:
        meta, status = item.get("metadata") or {}, item.get("status") or {}
        ready = any(
            one.get("type") == "Ready" and one.get("status") == "True"
            for one in status.get("conditions") or []
        )
        if ready and not meta.get("deletionTimestamp"):
            return str(meta.get("name") or "")
    return ""


def held_by(pods: Mapping) -> str:
    """Return why the first container still waiting has not started, or empty."""
    for item in pods.get("items") or []:
        status = item.get("status") or {}
        for kind in ("initContainerStatuses", "containerStatuses"):
            for one in status.get(kind) or []:
                waiting = (one.get("state") or {}).get("waiting") or {}
                if waiting.get("reason"):
                    return f"{one.get('name')} is in {waiting['reason']}"
    return ""


def balancer_address(services: Mapping) -> str:
    """Return the address of the first LoadBalancer listed that has one, or empty."""
    for item in services.get("items") or []:
        balancer = (item.get("status") or {}).get("loadBalancer") or {}
        for entry in balancer.get("ingress") or []:
            if entry.get("ip") or entry.get("hostname"):
                return str(entry.get("ip") or entry.get("hostname"))
    return ""


def destination_for(address: str, routes: str) -> str:
    """Return the pushed network that holds *address*, or empty."""
    for entry in routes.replace(",", " ").split():
        if ipaddress.ip_address(address) in ipaddress.ip_network(entry, strict=False):
            return entry
    return ""


def cluster_ip(kube: list[str], namespace: str, name: str) -> tuple[str, list[dict]]:
    """Return a Service's ClusterIP and ports, both empty where it has none."""
    _, doc, _ = kubectl_json(kube, "-n", namespace, "get", "service", name)
    spec = doc.get("spec") or {}
    address = str(spec.get("clusterIP") or "")
    return ("" if address == "None" else address), spec.get("ports") or []


def policy_opens(policy: Mapping, ports: Sequence[int]) -> bool:
    """Whether a NetworkPolicy's ingress names every one of *ports*."""
    rules = (policy.get("spec") or {}).get("ingress") or []
    named = {port.get("port") for rule in rules for port in rule.get("ports") or []}
    return set(ports) <= named


def find_tunnel(
    kube: list[str], namespace: str, forbidden: Mapping[str, tuple[str, str, int]]
) -> Tunnel:
    """Read the tunnel an appliance dials off the live cluster.

    Args:
        kube: kubectl and the flags that aim it at the cluster.
        namespace: The namespace the receiver runs in.
        forbidden: What a client must not reach: a label to (namespace, Service, port).

    Raises:
        SuiteError: Something is not there yet. The message says what.
    """
    listing = ["-n", NAMESPACE, "get", "pods", "-l", SELECTOR]
    _, pods, err = kubectl_json(kube, *listing)
    pod = ready_pod(pods)
    if not pod:
        raise SuiteError(
            f"no Ready culvert pod in {NAMESPACE}: {err or held_by(pods) or 'not yet'}"
        )
    _, policy, _ = kubectl_json(
        kube, "-n", namespace, "get", "networkpolicy", TUNNEL_POLICY
    )
    if not policy_opens(policy, overlay.SENT_TO):
        raise SuiteError(f"{TUNNEL_POLICY} doesn't open {overlay.SENT_TO} yet")
    _, services, _ = kubectl_json(kube, "-n", NAMESPACE, "get", "service")
    address = balancer_address(services)
    if not address:
        home, name = CLUSTER_SECRET
        _, secret, _ = kubectl_json(kube, "-n", home, "get", "secret", name)
        notes = (secret.get("metadata") or {}).get("annotations") or {}
        address = str(notes.get(TUNNEL_ADDRESS) or "")
    if not address:
        raise SuiteError("the tunnel has no address: set DFE_TUNNEL_ADDRESS")
    receiver, _ = cluster_ip(kube, namespace, RECEIVER_SERVICE)
    server, routes, allowed = (
        in_pod(kube, pod, "printenv", f"CULVERT_{name}").strip()
        for name in ("SERVER_CN", "PUSH_ROUTES", "ALLOWED_DESTINATIONS")
    )
    if not reaches(allowed, overlay.GRPC_PORT):
        raise SuiteError(f"{pod} started before its clients could reach 6000")
    destination = destination_for(receiver, routes) if receiver else ""
    if not destination:
        raise SuiteError(f"culvert pushes {routes}, which doesn't hold {receiver}")
    closed = {}
    for label, (home, service, port) in forbidden.items():
        where, _ = cluster_ip(kube, home, service)
        if where:
            closed[label] = (where, port)
    return Tunnel(pod, server, address, destination, receiver, closed)


def reaches(allowed: str, port: int) -> bool:
    """Whether culvert's allowed destinations open *port* over TCP, a bare CIDR opening every one."""
    entries = [entry.strip() for entry in allowed.split(",") if entry.strip()]
    return any(
        entry.endswith(f":{port}/tcp") or not entry.endswith(("/tcp", "/udp"))
        for entry in entries
    )


def in_pod(kube: list[str], pod: str, *argv: str) -> str:
    """Run a command in the tunnel pod and return what it printed.

    Raises:
        SuiteError: The command failed.
    """
    code, out, err = kubectl(kube, "-n", NAMESPACE, "exec", pod, "--", *argv)
    if code:
        raise SuiteError(f"{argv[0]} in {pod}: {hub.last_line(err) or f'exit {code}'}")
    return out


def issue_client(kube: list[str], pod: str, name: str, protocol: str) -> str:
    """Have culvert issue *name* a client file, and return its text."""
    in_pod(kube, pod, "generate-client", "--protocol", protocol, "--name", name)
    path = (
        f"{name}/wg-split.conf"
        if protocol == hub.WIREGUARD
        else f"{name}-udp-split.ovpn"
    )
    return in_pod(kube, pod, "cat", f"{CLIENTS}/{path}")


# --- what an appliance may do -------------------------------------------------------


def dialed(tunnel: Tunnel, appliances: Sequence[hub.Appliance]) -> tuple[bool, str]:
    """Whether every appliance holds an address and sends the receiver's network down its tunnel."""

    def check() -> str:
        for one in appliances:
            address = one.address()
            if not address:
                return f"{one.name} has no tunnel address: {one.log()}"
            # The address comes up before the route the appliance adds behind it.
            route = one.route(tunnel.receiver)
            if address not in route:
                return f"{one.name} sends {tunnel.receiver} elsewhere: {route}"
        return ""

    problem = wait_until(check, DIAL_DEADLINE)
    if problem:
        return False, problem
    addresses = [one.address() for one in appliances]
    if len(set(addresses)) != len(addresses):
        return False, f"two appliances hold one address: {', '.join(addresses)}"
    return True, f"{', '.join(addresses)} on {tunnel.server} at {tunnel.address}"


def sample(run_id: str, kind: str) -> list[dict]:
    """Return the Hub's recorded events, marked as this run's *kind*."""
    return edgestream.stamped(edgestream.recorded_events(), run_id, kind)


def landed(store: Datastore, run_id: str, kind: str, wanted: int) -> tuple[bool, str]:
    """Whether *wanted* events of *kind* reached a table a Hub's events land in."""
    where = source_steps.marked(run_id, kind)
    until = time.monotonic() + LANDED_DEADLINE
    while True:
        found = {
            table: store.scalar(f"SELECT count() FROM {table_ref(table)} WHERE {where}")
            for table in TABLES
            if store.table_exists(table)
        }
        if max(found.values(), default=0) >= wanted or time.monotonic() >= until:
            break
        time.sleep(POLL)
    counts = ", ".join(f"{count} in {table}" for table, count in found.items())
    return max(found.values(), default=0) >= wanted, f"{kind}: {counts} of {wanted}"


def fenced(tunnel: Tunnel, appliance: hub.Appliance) -> tuple[bool, str]:
    """Whether the receiver answers and nothing else does, down one tunnel."""
    if not appliance.connects(tunnel.receiver, overlay.HTTP_PORT):
        return False, "the receiver didn't answer, so a refusal proves nothing"
    if not tunnel.forbidden:
        return False, "no Service was found to be refused at"
    reached = [
        f"{label} at {address}:{port}"
        for label, (address, port) in tunnel.forbidden.items()
        if appliance.connects(address, port)
    ]
    if reached:
        return False, f"reached {', '.join(reached)}"
    return True, f"the receiver answers, {' and '.join(tunnel.forbidden)} don't"


def isolated(one: hub.Appliance, other: hub.Appliance) -> tuple[bool, str]:
    """Whether *other* is kept off *one*'s web console, which *one* itself reaches."""
    address = one.address()
    if not one.connects(address, CONSOLE_PORT):
        return (
            False,
            f"nothing listens on {address}:{CONSOLE_PORT}, so no refusal is proven",
        )
    if other.connects(address, CONSOLE_PORT):
        return False, f"{other.name} reached {address}:{CONSOLE_PORT}"
    route = other.route(address)
    return True, f"{address}:{CONSOLE_PORT} is closed to the other, sent by {route}"


def killed(
    tunnel: Tunnel, appliance: hub.Appliance, events: Sequence[dict]
) -> tuple[bool, str]:
    """Whether nothing leaves for the receiver once the tunnel is down."""
    stopped, why = appliance.down()
    if not stopped:
        return False, f"the tunnel didn't stop: {why}"
    if appliance.address():
        return False, "the tunnel still has an address"
    route = appliance.route(tunnel.receiver)
    if " dev " in route:
        return False, f"{tunnel.receiver} still has a way out: {route}"
    sent = appliance.post(tunnel.ingest_url, events)
    if sent.accepted:
        return False, "a send was accepted with the tunnel down"
    return True, f"no route ({route}), and a send got {sent}"


def revoked(
    tunnel: Tunnel, gone: hub.Appliance, kept: hub.Appliance, events: Sequence[dict]
) -> tuple[bool, str]:
    """Whether a revoked appliance stops sending while another carries on."""
    started = time.monotonic()

    def check() -> str:
        sent = gone.post(tunnel.ingest_url, events)
        return "the revoked appliance still sends" if sent.accepted else ""

    problem = wait_until(steady(check), REVOKED_DEADLINE)
    if problem:
        return False, f"{problem} after {REVOKED_DEADLINE:.0f}s"
    elapsed = time.monotonic() - started
    still = kept.post(tunnel.ingest_url, events)
    if not still.accepted:
        return False, f"the other appliance stopped too: {still}"
    return True, f"refused within {elapsed:.0f}s, and the other appliance still sends"


# --- the admin path -----------------------------------------------------------------


@contextlib.contextmanager
def bastion_hub(kube: list[str], client: str, port: int) -> Iterator[int]:
    """Run `dfe-ops bastion hub`, and yield the local port it listens on.

    Raises:
        SuiteError: It never listened. The message is the last thing it said.
    """
    argv = [sys.executable, str(DFE_OPS), "bastion", "hub", client]
    argv += ["--port", str(port), *kube[1:]]
    with subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as relay:
        overdue = threading.Timer(HUB_DEADLINE, relay.kill)
        overdue.start()
        try:
            said = ""
            for line in relay.stderr or ():
                if listening := LISTENING.search(line):
                    break
                said = line.strip() or said
            else:
                raise SuiteError(said or "dfe-ops bastion hub said nothing")
            yield int(listening[1])
        finally:
            overdue.cancel()
            relay.terminate()


def served_certificate(port: int) -> str:
    """Return the certificate a TLS server on this machine's *port* shows."""
    return ssl.get_server_certificate(("127.0.0.1", port), timeout=HANDSHAKE_SECONDS)


def served_host_key(port: int) -> str:
    """Return the ssh host key on this machine's *port*, as `type key`.

    Raises:
        SuiteError: No key came back, or ssh-keyscan isn't installed.
    """
    argv = ["ssh-keyscan", "-T", str(HANDSHAKE_SECONDS), "-t", "ecdsa"]
    try:
        done = subprocess.run(
            [*argv, "-p", str(port), "127.0.0.1"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=2 * HANDSHAKE_SECONDS,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise SuiteError(f"ssh-keyscan: {exc}") from exc
    # OpenSSH 9.8 and later write the server's banner to stdout as a `#` line.
    keys = [line for line in done.stdout.splitlines() if not line.startswith("#")]
    fields = keys[0].split() if keys else []
    if len(fields) < 3:
        raise SuiteError(f"no ssh host key: {hub.last_line(done.stderr)}")
    return " ".join(fields[1:3])


def administered(kube: list[str], appliance: hub.Appliance) -> tuple[bool, str]:
    """Whether `dfe-ops bastion hub` reaches this appliance's own ssh and web console."""
    try:
        with bastion_hub(kube, appliance.name, SSH_PORT) as port:
            key = served_host_key(port)
        with bastion_hub(kube, appliance.name, CONSOLE_PORT) as port:
            certificate = served_certificate(port)
    except (SuiteError, OSError) as exc:
        return False, f"{appliance.name}: {exc}"
    if key.split() != appliance.read(SSH_HOST_KEY).split()[:2]:
        return False, f"ssh showed a host key that isn't {appliance.name}'s"
    if certificate.split() != appliance.read(CONSOLE_CERTIFICATE).split():
        return False, f"the console showed a certificate that isn't {appliance.name}'s"
    return True, f"ssh and the web console showed {appliance.name}'s own keys"


def cut_off(
    kube: list[str], gone: hub.Appliance, kept: hub.Appliance
) -> tuple[bool, str]:
    """Whether `dfe-ops bastion hub` can't reach a revoked appliance, and reaches another."""
    said = ""

    def check() -> str:
        nonlocal said
        try:
            with bastion_hub(kube, gone.name, SSH_PORT):
                return f"dfe-ops bastion hub still reaches {gone.name}"
        except SuiteError as exc:
            said = str(exc)
            # Any other failure says nothing about the revoke.
            return "" if "no live tunnel" in said else said

    problem = wait_until(check, REVOKED_DEADLINE)
    if problem:
        return False, f"{problem} after {REVOKED_DEADLINE:.0f}s"
    held, detail = administered(kube, kept)
    return held, f"{said}. {detail}"
