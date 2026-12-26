#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         scripts/dfe_ops_bastion.py
#  Purpose:      `dfe-ops bastion` -- up/peers/hub/shell/forward/down/
#                status for the on-demand SSM-managed toolbox instance
#                (terraform/modules/toolbox/aws). Split into its own module
#                the way tester_idp.py and resolve_pins.py already are, and
#                imported into dfe-ops's build_parser() the same way.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""dfe-ops bastion -- the on-demand toolbox and the way to one appliance.

    dfe-ops bastion up [--ttl MIN]     flip toolbox.enabled on in the dial,
                                       re-resolve the newest AL2023 AMI,
                                       apply just the toolbox target and wait
                                       for SSM to report PingStatus Online.
    dfe-ops bastion peers              the hub's clients: name, tunnel address,
                                       when last seen and the pod holding each.
    dfe-ops bastion hub <peer>         serve one appliance's port on 127.0.0.1.
    dfe-ops bastion shell              open the logged shell Session.
    dfe-ops bastion forward <t> <p>    port-forward to a named target on local
                                       port <p> -- NOT recorded by Session
                                       Manager (toolbox/aws/CONTRACT.md #6).
    dfe-ops bastion down               flip toolbox.enabled off, destroy the
                                       toolbox target, then PROVE nothing
                                       remains.
    dfe-ops bastion status             report the toolbox's current state.

`up`/`down` edit deployment.yaml (the dial) in place, then shell out to
render_dial.py --tofu and tofu -- the same steps an operator would run by hand,
just for the toolbox target alone. `up` runs `resolve_sizing.py images --only
instance_ami_id` between the two, so the rebuilt instance launches the newest
AMI rather than the one the last resolve wrote. `up` applies and `down` DESTROYS that target,
because an apply has to reconcile every other resource in the target set first
and a failure there would leave the instance running and billing.
`shell`/`forward` shell out to
the real `aws ssm start-session`, inheriting this process's stdio, because a
Session Manager session needs a real terminal.

`peers` and `hub` need kubectl and no toolbox. `hub` execs into the culvert pod
that holds the appliance's tunnel, because no other pod or node can reach it, and
each local connection is one exec to that appliance's address and port.
"""

import argparse
import json
import re
import shutil
import socketserver
import subprocess
import sys
import time
from pathlib import Path

import aws_cli
import private_file

REPO_ROOT = Path(__file__).resolve().parent.parent
DIAL = REPO_ROOT / "deployment.yaml"
DIAL_TEMPLATE = REPO_ROOT / "deployment.example.yaml"
RENDER_DIAL = REPO_ROOT / "scripts" / "render_dial.py"
RESOLVE_SIZING = REPO_ROOT / "scripts" / "resolve_sizing.py"
AWS_ROOT = REPO_ROOT / "terraform" / "environments" / "aws"

# The one key `up` re-resolves: the node groups' release and the forwarder's AMI wait for a full resolve.
TOOLBOX_IMAGE_KEY = "instance_ami_id"
SCRATCH_KUBECONFIG = REPO_ROOT / ".tmp" / "toolbox-eks-api.kubeconfig"

# What `up`/`down` apply -- the toolbox module and nothing else at the aws root.
# A targeted apply still refreshes whatever the target DEPENDS on and evaluates
# their outputs; what it skips is every other resource in the root.
# The two EKS access-entry resources (kubernetes-cluster/aws/eks.tf, "Toolbox
# operator") are deliberately NOT targeted: either one failing aborts the apply
# with the instance already created and billing, and before the toolbox's own
# forward documents and target egress rules exist. They belong to the full
# apply that builds the cluster, which is also the apply that knows whether the
# principal already holds the creator entry.
# A root OUTPUT whose dependencies fall entirely outside the target set is not
# written at all, so a deployment whose first-ever apply was `bastion up`
# carries no value for one until a full apply runs.
TOOLBOX_TARGETS = ("-target=module.toolbox",)

DEFAULT_WAIT_TIMEOUT = 300.0
DEFAULT_POLL_INTERVAL = 5.0

# --- the fleet tunnel ---------------------------------------------------------
# The hub is culvert (its thin chart, beside dfe-extras), and everything below reaches it
# through its own CLI in its own pod.

# dfe-common.selectorLabels on the culvert chart -- {project}-{component}.
CULVERT_SELECTOR = "app.kubernetes.io/name=dfe-culvert"
# The namespace appsets/layer2-edge.yaml deploys the tunnel to.
CULVERT_NAMESPACE = "culvert"
# The peer allocation map culvert's WireGuard half writes.
CULVERT_ALLOCATIONS = "/etc/vpn/pki/wireguard/allocations.json"
# Where culvert keeps the peer list it applied last, when several pods share one.
CULVERT_SHARED_PEERS = "/etc/vpn/pki/wireguard/shared/peers.conf"
SHARED_PEERS_ENV = "CULVERT_SECRETS_WG_PEERS_PATH"
HUB_INTERFACE = "wg0"
# The /24 each tunnel takes out of vpn.clientCIDR, as the pod runs with it
# rather than recomputed here (dfe-extras culvert-env.yaml).
WG_NETWORK_ENV = "CULVERT_WG_NETWORK"
# Each OpenVPN listener's network and the status file listing its clients.
OPENVPN_LISTENERS = {
    "CULVERT_UDP_NETWORK": "/var/log/vpn/status.log",
    "CULVERT_TCP_NETWORK": "/var/log/vpn/status-tcp.log",
}
SSH_PORT = 22
HTTPS_PORT = 443
LOOPBACK = "127.0.0.1"
RELAY_CONNECT_SECONDS = 5
# WireGuard's REJECT_AFTER_TIME: a session is dead this long after its last handshake.
WG_SESSION_SECONDS = 180
# Joins its stdin and stdout to one TCP port, from inside the pod that holds the tunnel.
RELAY = """
import contextlib, os, socket, sys, threading
host, port, wait, *check = sys.argv[1:]
def send(far):
    with contextlib.suppress(OSError):
        while data := os.read(0, 65536):
            far.sendall(data)
        far.shutdown(socket.SHUT_WR)
try:
    far = socket.create_connection((host, int(port)), float(wait))
    if check:
        sys.exit()
    far.settimeout(None)
    threading.Thread(target=send, args=(far,), daemon=True).start()
    while data := far.recv(65536):
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
except OSError as error:
    sys.exit(f"relay: {error}")
"""


class BastionError(RuntimeError):
    """A bastion verb cannot proceed -- the message is what dfe-ops prints."""


# --- the dial editor ----------------------------------------------------------


_KEY_LINE = re.compile(
    r"^(?P<indent> *)(?P<key>[A-Za-z_][A-Za-z0-9_-]*):(?P<rest>\s*(#.*)?$|\s+\S.*$)"
)


def _set_toolbox_field(
    text: str, field: str, value: str, *, quoted: bool = True
) -> str:
    """Set a scalar field inside the dial's top-level `toolbox:` block.

    `quoted` is the caller's statement about the field's TYPE, not a style
    choice: render_dial.py reads `enabled` as a quoted string, while
    `ttl_minutes` is a number the toolbox module validates against a numeric
    range, and the dial's own comment records that the chart refuses a quoted
    boolean -- the same coercion in the other direction.

    A focused editor, not a general YAML writer: it walks from the `toolbox:`
    line (column 0) to the next column-0, non-blank line, tracking the key path
    by indentation, and replaces the line whose path relative to `toolbox:`
    equals `field`. `field` is a dotted path -- `enabled` is the top-level
    toggle, `pod.enabled` is the in-cluster pod's own, and the dial holds both.
    Matching on the bare key instead hit whichever came first in the file, which
    is `pod.enabled`, so `bastion up` wrote a quoted "true" into a field the
    chart's validate.yaml refuses and left the real toggle alone.

    Every OTHER line -- comments, sibling fields, the `aws:`/`session:`
    sub-blocks -- survives verbatim, the same guarantee render_dial.py's own
    `_merge_env` makes for the env file. Raises BastionError by name when the
    block or field is missing, so `up`/`down` fail loudly on a dial copied
    before this field existed rather than silently doing nothing.
    """
    wanted = field.split(".")
    lines = text.splitlines()
    out: list[str] = []
    in_block = False
    found = False
    # (indent, key) for each open map level inside the toolbox: block.
    path: list[tuple[int, str]] = []
    for line in lines:
        if not in_block:
            if re.match(r"^toolbox:\s*(#.*)?$", line):
                in_block = True
                path = []
            out.append(line)
            continue
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if stripped and indent == 0:
            in_block = False
            out.append(line)
            continue
        match = (
            _KEY_LINE.match(line) if stripped and not stripped.startswith("#") else None
        )
        if match is None:
            out.append(line)
            continue
        while path and path[-1][0] >= indent:
            path.pop()
        path.append((indent, match.group("key")))
        if not found and [key for _, key in path] == wanted:
            rendered_value = f'"{value}"' if quoted else value
            out.append(f"{match.group('indent')}{match.group('key')}: {rendered_value}")
            found = True
            continue
        out.append(line)

    if not found:
        raise BastionError(
            f"no toolbox.{field} field in {DIAL.name} -- copy the toolbox: block from "
            f"{DIAL_TEMPLATE.name} before running dfe-ops bastion"
        )
    rendered = "\n".join(out)
    return rendered + "\n" if text.endswith("\n") else rendered


def _read_dial() -> str:
    if not DIAL.is_file():
        raise BastionError(
            f"no deployment dial at {DIAL} -- copy {DIAL_TEMPLATE.name} to "
            f"{DIAL.name} and populate it, including a toolbox: block"
        )
    return DIAL.read_text(encoding="utf-8")


def _set_toolbox_enabled(enabled: bool, *, ttl_minutes: int | None = None) -> None:
    text = _set_toolbox_field(_read_dial(), "enabled", "true" if enabled else "false")
    if ttl_minutes is not None:
        text = _set_toolbox_field(text, "ttl_minutes", str(ttl_minutes), quoted=False)
    DIAL.write_text(text, encoding="utf-8")
    print(
        f"dfe-ops bastion: set toolbox.enabled = {str(enabled).lower()} in {DIAL.name}",
        file=sys.stderr,
    )


# --- the tofu boundary --------------------------------------------------------
# One function every tofu/render_dial.py call in this module shares, so a test
# mocks exactly one boundary for both -- the same shape aws_cli.run_aws is for
# the AWS CLI half.


def _run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, **kwargs)  # type: ignore[call-overload]


def _run_interactive(cmd: list[str]) -> int:
    """Run a command that needs a real terminal (a live Session Manager
    session), inheriting this process's stdio rather than capturing it."""
    return _run(cmd).returncode


def _render_dial_tofu() -> bool:
    result = _run([sys.executable, str(RENDER_DIAL), "--tofu"], cwd=REPO_ROOT)
    return result.returncode == 0


def _resolve_toolbox_image() -> bool:
    """Re-read the newest gated AL2023 AMI into node-images.auto.tfvars.json before the apply.

    The instance is rebuilt on every `up`, so the AMI an earlier resolve wrote
    is stale by then, or absent on a deployment that never resolved one. A
    lookup that fails holds the AMI sizing/node-images.json records, or drops
    the key when nothing is recorded, and a pinned dial empties the file, so the
    apply takes terraform.tfvars' instance_ami_id or refuses by name. The exit
    status is non-zero only for a dial it cannot read.
    """
    result = _run(
        [
            sys.executable,
            str(RESOLVE_SIZING),
            "images",
            "--dial",
            str(DIAL),
            "--out",
            str(AWS_ROOT),
            "--only",
            TOOLBOX_IMAGE_KEY,
        ],
        cwd=REPO_ROOT,
    )
    return result.returncode == 0


def _apply_toolbox() -> bool:
    result = _run(
        ["tofu", f"-chdir={AWS_ROOT}", "apply", "-auto-approve", *TOOLBOX_TARGETS]
    )
    return result.returncode == 0


def _destroy_toolbox() -> bool:
    """Take the toolbox down with `tofu destroy -target=module.toolbox`.

    An apply would have to CREATE or UPDATE every other resource in the target
    set before it got to the instance, so a resource broken anywhere in that
    set leaves the instance running and billing. A targeted destroy creates
    nothing, so the only thing that can stop it is the toolbox itself.
    """
    result = _run(
        ["tofu", f"-chdir={AWS_ROOT}", "destroy", "-auto-approve", *TOOLBOX_TARGETS]
    )
    return result.returncode == 0


def _read_outputs() -> dict[str, object] | None:
    """`tofu output -json` from the aws root, or None when it can't be read."""
    result = _run(
        ["tofu", f"-chdir={AWS_ROOT}", "output", "-json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _tofu_outputs() -> dict[str, object]:
    """The root's outputs, none when they can't be read, so `status` on a
    deployment never applied says "not enabled" rather than crashing."""
    return _read_outputs() or {}


def _output(outputs: dict[str, object], name: str, default: object = "") -> object:
    entry = outputs.get(name)
    if not isinstance(entry, dict):
        return default
    return entry.get("value", default)


# --- the kubectl boundary -----------------------------------------------------
# One function every culvert call goes through, so a test mocks exactly this for
# the hub verbs the way it mocks _run for tofu.


def _kubectl(args: list[str]) -> subprocess.CompletedProcess:
    if shutil.which("kubectl") is None:
        raise BastionError("kubectl is not on PATH")
    return subprocess.run(
        ["kubectl", "--request-timeout=20s", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _kube(args: argparse.Namespace) -> list[str]:
    """The flags that aim kubectl at the tunnel's namespace on the chosen cluster."""
    flags = ["-n", getattr(args, "namespace", None) or CULVERT_NAMESPACE]
    for name in ("kubeconfig", "context", "server"):
        if value := getattr(args, name, None):
            flags += [f"--{name}", value]
    return flags


def _culvert_pods(kube: list[str]) -> list[str]:
    """The running culvert pods, by the chart's own selector labels."""
    result = _kubectl(
        [
            *kube,
            "get",
            "pods",
            "-l",
            CULVERT_SELECTOR,
            "--field-selector=status.phase=Running",
            "-o",
            "jsonpath={.items[*].metadata.name}",
        ]
    )
    pods = result.stdout.split()
    if result.returncode != 0 or not pods:
        raise BastionError(
            f"no running culvert pod in namespace {kube[1]} -- the fleet tunnel is"
            " an opt-in app (docs/deployment/edge-vpn.md), so deploy it first"
        )
    return pods


def _culvert(kube: list[str], pod: str, argv: list[str]) -> str:
    """Run one of culvert's own commands in its pod and return its stdout."""
    result = _kubectl([*kube, "exec", pod, "--", *argv])
    if result.returncode != 0:
        raise BastionError(
            f"culvert `{' '.join(argv)}` failed: {result.stderr.strip()}"
        )
    return result.stdout


def _pod_setting(kube: list[str], pod: str, name: str) -> str:
    """One setting culvert is running with, or "" when it is unset.

    Asked of the pod rather than read off its spec, because the chart passes the
    settings through a ConfigMap the spec only names.
    """
    result = _kubectl([*kube, "exec", pod, "--", "printenv", name])
    if result.returncode == 0:
        return result.stdout.strip()
    # printenv exits 1 for an unset name, which kubectl reports on stderr.
    if re.search(r"exit code 1\b", result.stderr):
        return ""
    raise BastionError(
        f"cannot read {name} from the culvert pod {pod}: {result.stderr.strip()}"
    )


# --- the hub's peers ----------------------------------------------------------


def _wg_table(text: str) -> dict[str, str]:
    """`wg show <if> <field>` output -- one tab-separated pair per line."""
    table: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].strip():
            table[parts[0].strip()] = parts[1].strip()
    return table


def _handshake(epoch: str) -> str:
    try:
        seconds = int(epoch)
    except TypeError, ValueError:
        seconds = 0
    if seconds <= 0:
        return "never"
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def _openvpn_clients(status: str) -> list[dict[str, str]]:
    """The clients in one OpenVPN status file (version 3, tab separated)."""
    clients: list[dict[str, str]] = []
    for line in status.splitlines():
        fields = line.split("\t")
        if fields[0] != "CLIENT_LIST" or len(fields) < 9 or not fields[8].isdigit():
            continue
        clients.append(
            {
                "name": fields[1],
                "address": fields[3],
                "seen": f"connected {_handshake(fields[8])}",
                "since": fields[8],
            }
        )
    return clients


def _fleet(kube: list[str]) -> list[dict[str, str]]:
    """Every client on every pod, with the pod holding it.

    A client that moved stays listed on its old pod until that pod times it out,
    so the newest connection under an OpenVPN name wins. Pods sharing a WireGuard
    key each list every peer, so the newest handshake under an address wins.
    """
    newest: dict[tuple[str, str], dict[str, str]] = {}
    pods = _culvert_pods(kube)
    silent = 0
    for pod in pods:
        try:
            held = _pod_clients(kube, pod)
        except BastionError as error:
            # A pod on a lost node still reads as Running and the others hold clients.
            silent += 1
            if silent == len(pods):
                raise
            print(f"dfe-ops bastion: skipped {pod}: {error}", file=sys.stderr)
            continue
        for key, client in held:
            if key not in newest or int(client["since"]) > int(newest[key]["since"]):
                newest[key] = {**client, "pod": pod}
    return sorted(newest.values(), key=lambda peer: peer["name"])


def _pod_clients(
    kube: list[str], pod: str
) -> list[tuple[tuple[str, str], dict[str, str]]]:
    """One pod's clients, each with the protocol and the name or address it is known by."""
    held = []
    if _pod_setting(kube, pod, WG_NETWORK_ENV):
        for peer in _peers(kube, pod):
            seen = f"handshake {peer['handshake']}"
            held.append((("wireguard", peer["address"]), {**peer, "seen": seen}))
    for name, status_file in OPENVPN_LISTENERS.items():
        if _pod_setting(kube, pod, name):
            status = _culvert(kube, pod, ["cat", status_file])
            held += [(("openvpn", c["name"]), c) for c in _openvpn_clients(status)]
    return held


def _peer_names(kube: list[str], pod: str) -> dict[str, str]:
    """Tunnel address to peer name, from the list this pod applied."""
    if _pod_setting(kube, pod, SHARED_PEERS_ENV):
        return _shared_peer_names(_culvert(kube, pod, ["cat", CULVERT_SHARED_PEERS]))
    # culvert's own allocations file, read as a flat name -> tunnel address map.
    # Any other shape leaves every peer named "(unallocated)" rather than raising,
    # because the handshake table is the half that matters here.
    try:
        allocations = json.loads(
            _culvert(kube, pod, ["cat", CULVERT_ALLOCATIONS]) or "{}"
        )
    except json.JSONDecodeError:
        return {}
    if not isinstance(allocations, dict):
        return {}
    return {
        str(address): str(name)
        for name, address in allocations.items()
        if isinstance(address, str)
    }


def _shared_peer_names(text: str) -> dict[str, str]:
    """Tunnel address to name in a shared peers file: `# name` above each [Peer]."""
    names: dict[str, str] = {}
    comment = name = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            comment = line[1:].strip()
        elif line == "[Peer]":
            name, comment = comment, ""
        elif not line:
            comment = ""
        elif line.partition("=")[0].strip() == "AllowedIPs" and name:
            address = line.partition("=")[2].strip().partition("/")[0]
            names[address] = name
    return names


def _peers(kube: list[str], pod: str) -> list[dict[str, str]]:
    """Every WireGuard peer on the hub: name, tunnel address and last handshake.

    Joined on the tunnel address rather than read out of wg0.conf, because that
    file carries the server's own private key and none of this needs it.
    """
    allowed = _wg_table(
        _culvert(kube, pod, ["wg", "show", HUB_INTERFACE, "allowed-ips"])
    )
    handshakes = _wg_table(
        _culvert(kube, pod, ["wg", "show", HUB_INTERFACE, "latest-handshakes"])
    )
    by_address = _peer_names(kube, pod)

    peers: list[dict[str, str]] = []
    for pubkey, allowed_ips in allowed.items():
        address = allowed_ips.split(",")[0].strip().split("/")[0]
        peers.append(
            {
                "name": by_address.get(address, "(unallocated)"),
                "address": address,
                "handshake": _handshake(handshakes.get(pubkey, "0")),
                "since": handshakes.get(pubkey, "0"),
            }
        )
    return peers


# --- peers --------------------------------------------------------------------


def cmd_bastion_peers(args: argparse.Namespace) -> int:
    kube = _kube(args)
    try:
        peers = _fleet(kube)
    except BastionError as error:
        print(f"dfe-ops bastion: {error}", file=sys.stderr)
        return 1
    if not peers:
        print("dfe-ops bastion: the hub has no peers", file=sys.stderr)
        return 0
    print(f"{'name':<28} {'tunnel address':<16} {'last seen':<32} pod", file=sys.stderr)
    for peer in peers:
        print(
            f"{peer['name']:<28} {peer['address']:<16} {peer['seen']:<32} {peer['pod']}",
            file=sys.stderr,
        )
    return 0


# --- hub ----------------------------------------------------------------------


def _relay(kube: list[str], peer: dict[str, str], port: int) -> list[str]:
    """kubectl's arguments that join stdin and stdout to one port on one client.

    The connection leaves from the pod holding the client's tunnel, so the client
    sees culvert's own tunnel address. Another pod has no way to it.
    """
    relay = ["python3", "-I", "-c", RELAY, peer["address"], str(port)]
    relay.append(str(RELAY_CONNECT_SECONDS))
    return [*kube, "exec", "-i", peer["pod"], "--", *relay]


def _refusal(peer: dict[str, str], port: int, stderr: str) -> str:
    """Why the client can't be reached, from what the relay said."""
    said = [line for line in stderr.splitlines() if line.startswith("relay: ")]
    if not said:
        return f"cannot relay through {peer['pod']}: {stderr.strip()}"
    reason = said[-1].removeprefix("relay: ")
    where = f"{peer['name']} at {peer['address']}:{port}"
    if "refused" in reason:
        return f"{where} refused the connection: its tunnel is up and nothing listens there"
    quiet = time.time() - int(peer["since"])
    if "handshake" in peer and quiet > WG_SESSION_SECONDS:
        return f"{peer['name']} has no live tunnel: last {peer['seen']} ({reason})"
    return (
        f"{where} didn't answer ({reason}), {peer['seen']}: its firewall drops the port"
        " or its tunnel has just gone"
    )


def _relay_server(
    command: list[str], local_port: int
) -> socketserver.ThreadingTCPServer:
    """Listen on this machine alone and run one relay for each connection."""

    class Relay(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            _run(["kubectl", *command], stdin=self.request, stdout=self.request)

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
        # A second run on one port, while the last one's connections are closing.
        allow_reuse_address = True

    return Server((LOOPBACK, local_port), Relay)


def cmd_bastion_hub(args: argparse.Namespace) -> int:
    """Serve one client's port on this machine until interrupted."""
    kube = _kube(args)
    try:
        peers = _fleet(kube)
        # One name may have a WireGuard peer and an OpenVPN certificate.
        named = [p for p in peers if p["name"] == args.peer]
        peer = max(named, key=lambda p: int(p["since"]), default=None)
        if peer is None:
            names = ", ".join(p["name"] for p in peers) or "(none)"
            raise BastionError(
                f"no live tunnel for {args.peer!r} -- the hub carries: {names}"
            )
        command = _relay(kube, peer, args.port)
        probe = _kubectl([*command, "check"])
        if probe.returncode != 0:
            raise BastionError(_refusal(peer, args.port, probe.stderr))
    except BastionError as error:
        print(f"dfe-ops bastion: {error}", file=sys.stderr)
        return 1

    try:
        server = _relay_server(command, args.local_port)
    except OSError as error:
        print(
            f"dfe-ops bastion: cannot listen on {LOOPBACK}:{args.local_port}: {error}",
            file=sys.stderr,
        )
        return 1
    local = server.server_address[1]
    print(
        f"dfe-ops bastion: {LOOPBACK}:{local} reaches {peer['name']} at"
        f" {peer['address']}:{args.port} through {peer['pod']}, until you press Ctrl-C",
        file=sys.stderr,
    )
    reach = {
        SSH_PORT: f"ssh -p {local} -o HostKeyAlias={peer['name']} <user>@{LOOPBACK}",
        HTTPS_PORT: f"https://{LOOPBACK}:{local}/",
    }.get(args.port, f"{LOOPBACK}:{local}")
    print(f"  {reach}", file=sys.stderr)
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("dfe-ops bastion: relay closed", file=sys.stderr)
    return 0


# --- up ------------------------------------------------------------------


def _wait_for_online(
    instance_id: str, *, timeout: float, poll: float = DEFAULT_POLL_INTERVAL
) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        result = aws_cli.run_aws(
            [
                "ssm",
                "describe-instance-information",
                "--filters",
                f"Key=InstanceIds,Values={instance_id}",
                "--output",
                "json",
            ],
            timeout=30,
        )
        if result.returncode == 0:
            try:
                entries = json.loads(result.stdout or "{}").get(
                    "InstanceInformationList", []
                )
            except json.JSONDecodeError:
                entries = []
            if entries and entries[0].get("PingStatus") == "Online":
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def cmd_bastion_up(args: argparse.Namespace) -> int:
    try:
        _set_toolbox_enabled(True, ttl_minutes=args.ttl)
    except BastionError as error:
        print(f"dfe-ops bastion: {error}", file=sys.stderr)
        return 1

    if not _render_dial_tofu():
        print("dfe-ops bastion: render_dial.py --tofu failed", file=sys.stderr)
        return 1

    if not _resolve_toolbox_image():
        print(
            f"dfe-ops bastion: resolve_sizing.py images could not read {DIAL.name}, so no AMI "
            "was resolved and nothing was applied",
            file=sys.stderr,
        )
        return 1

    if not _apply_toolbox():
        print("dfe-ops bastion: tofu apply failed", file=sys.stderr)
        return 1

    outputs = _tofu_outputs()
    instance_id = str(_output(outputs, "toolbox_instance_id"))
    if not instance_id:
        print(
            "dfe-ops bastion: apply succeeded but toolbox_instance_id is empty",
            file=sys.stderr,
        )
        return 1

    print(
        f"dfe-ops bastion: waiting for {instance_id} to report PingStatus Online...",
        file=sys.stderr,
    )
    if not _wait_for_online(instance_id, timeout=args.wait_timeout):
        print(
            f"dfe-ops bastion: {instance_id} did not report Online within {args.wait_timeout:.0f}s -- "
            f"check the instance's user-data log (/var/log/cloud-init-output.log) once you can reach it",
            file=sys.stderr,
        )
        return 1

    print(f"dfe-ops bastion: {instance_id} is Online", file=sys.stderr)

    print("  dfe-ops bastion shell", file=sys.stderr)
    targets = _output(outputs, "toolbox_targets", {})
    for name in sorted(targets) if isinstance(targets, dict) else []:
        print(f"  dfe-ops bastion forward {name} <local-port>", file=sys.stderr)
    return 0


# --- shell -----------------------------------------------------------------


def cmd_bastion_shell(args: argparse.Namespace) -> int:
    outputs = _tofu_outputs()
    instance_id = str(_output(outputs, "toolbox_instance_id"))
    document = str(_output(outputs, "toolbox_ssm_session_document"))
    if not instance_id:
        print(
            "dfe-ops bastion: no toolbox instance -- run `dfe-ops bastion up` first",
            file=sys.stderr,
        )
        return 1

    return _run_interactive(
        [
            "aws",
            "ssm",
            "start-session",
            "--target",
            instance_id,
            "--document-name",
            document,
        ]
    )


# --- forward -----------------------------------------------------------------


def _write_scratch_kubeconfig(
    *, local_port: int, server_host: str, cluster_name: str, region: str
) -> Path:
    """A per-session scratch kubeconfig, 0600 before its first byte (never a
    chmod after the fact -- that has a window). tls-server-name keeps
    certificate verification intact through the tunnel; insecure-skip-tls-verify
    is never written here, on purpose."""
    content = (
        "apiVersion: v1\n"
        "kind: Config\n"
        "clusters:\n"
        "- name: toolbox-forward\n"
        "  cluster:\n"
        f"    server: https://127.0.0.1:{local_port}\n"
        f"    tls-server-name: {server_host}\n"
        "contexts:\n"
        "- name: toolbox-forward\n"
        "  context:\n"
        "    cluster: toolbox-forward\n"
        "    user: toolbox-forward\n"
        "current-context: toolbox-forward\n"
        "users:\n"
        "- name: toolbox-forward\n"
        "  user:\n"
        "    exec:\n"
        "      apiVersion: client.authentication.k8s.io/v1beta1\n"
        "      command: aws\n"
        "      args:\n"
        "      - eks\n"
        "      - get-token\n"
        "      - --cluster-name\n"
        f"      - {cluster_name}\n"
        "      - --region\n"
        f"      - {region}\n"
    )
    return private_file.write_private(SCRATCH_KUBECONFIG, content)


def cmd_bastion_forward(args: argparse.Namespace) -> int:
    outputs = _tofu_outputs()
    instance_id = str(_output(outputs, "toolbox_instance_id"))
    if not instance_id:
        print(
            "dfe-ops bastion: no toolbox instance -- run `dfe-ops bastion up` first",
            file=sys.stderr,
        )
        return 1

    targets = _output(outputs, "toolbox_targets", {})
    target = targets.get(args.target) if isinstance(targets, dict) else None
    if target is None:
        names = (
            ", ".join(sorted(targets))
            if isinstance(targets, dict) and targets
            else "(none)"
        )
        print(
            f"dfe-ops bastion: unknown target {args.target!r} -- known targets: {names}",
            file=sys.stderr,
        )
        return 1

    document_name = str(target.get("document_name", ""))
    if not document_name:
        print(
            f"dfe-ops bastion: target {args.target!r} has no forward document",
            file=sys.stderr,
        )
        return 1

    # Not a suggestion -- Session Manager genuinely writes no transcript for a
    # Port session, by AWS's own design (toolbox/aws/CONTRACT.md #6).
    print(
        "dfe-ops bastion: this forward session is NOT recorded by Session Manager. "
        "CloudTrail records that a session started and against which document; the "
        "traffic inside the tunnel is not logged.",
        file=sys.stderr,
    )

    if args.target == "eks-api":
        cluster_name = str(_output(outputs, "cluster_name"))
        region = str(_output(outputs, "DFE_REGION"))
        kubeconfig_path = _write_scratch_kubeconfig(
            local_port=args.local_port,
            server_host=str(target.get("host", "")),
            cluster_name=cluster_name,
            region=region,
        )
        print(
            f"dfe-ops bastion: wrote {kubeconfig_path} (0600, expires with this session -- "
            f"use it with `kubectl --kubeconfig {kubeconfig_path} ...`)",
            file=sys.stderr,
        )

    return _run_interactive(
        [
            "aws",
            "ssm",
            "start-session",
            "--target",
            instance_id,
            "--document-name",
            document_name,
            "--parameters",
            f"localPortNumber={args.local_port}",
        ]
    )


# --- down ------------------------------------------------------------------


def _aws_json(region: str, args: list[str]) -> object:
    """What one AWS query returned.

    Raises:
        BastionError: The query failed, so it says nothing about what is left.
    """
    flags = ["--region", region] if region else []
    result = aws_cli.run_aws([*args, *flags, "--output", "json"], timeout=30)
    if result.returncode != 0:
        raise BastionError(result.stderr.strip() or f"exit {result.returncode}")
    try:
        return json.loads(result.stdout or "null")
    except json.JSONDecodeError as error:
        raise BastionError(f"not JSON: {error}") from error


def _attached(region: str, instance_id: str) -> tuple[list[str], list[str]]:
    """The volume and network interface ids on the instance, which carry no tag of their own."""
    query = (
        "Reservations[].Instances[].{v:BlockDeviceMappings[].Ebs.VolumeId,"
        "n:NetworkInterfaces[].NetworkInterfaceId}"
    )
    found = _aws_json(
        region,
        [
            *("ec2", "describe-instances", "--query", query),
            # --instance-ids is an error for one that shut itself down and AWS has forgotten.
            *("--filters", f"Name=instance-id,Values={instance_id}"),
        ],
    )
    held = found if isinstance(found, list) else []
    return (
        [volume for entry in held for volume in entry["v"] or []],
        [interface for entry in held for interface in entry["n"] or []],
    )


def _left(region: str, what: str, args: list[str]) -> int:
    """Print whether AWS still holds any of *what*, 1 when it does or can't say."""
    try:
        found = _aws_json(region, args) or []
    except BastionError as error:
        print(f"  [FAIL] {what}: not checked: {error}", file=sys.stderr)
        return 1
    print(f"  [{'FAIL' if found else 'ok'}] {what}: {found or 'none'}", file=sys.stderr)
    return 1 if found else 0


def _prove_teardown(
    region: str, instance_id: str, volumes: list[str], interfaces: list[str]
) -> int:
    """Ask AWS for each thing a leak would leave running or billing."""

    def ids(names: list[str]) -> str:
        return ",".join(names)

    live = "Reservations[].Instances[?State.Name!='terminated'][].State.Name"
    checks = {
        f"instance {instance_id}": [
            *("ec2", "describe-instances", "--query", live),
            *("--filters", f"Name=instance-id,Values={instance_id}"),
        ],
        "active sessions": [
            *("ssm", "describe-sessions", "--state", "Active"),
            *("--filters", f"key=Target,value={instance_id}"),
            *("--query", "Sessions[].SessionId"),
        ],
    }
    if volumes:
        checks["volumes"] = [
            *("ec2", "describe-volumes", "--query", "Volumes[].VolumeId"),
            *("--filters", f"Name=volume-id,Values={ids(volumes)}"),
        ]
    if interfaces:
        checks["network interfaces"] = [
            *("ec2", "describe-network-interfaces"),
            *("--query", "NetworkInterfaces[].NetworkInterfaceId"),
            *("--filters", f"Name=network-interface-id,Values={ids(interfaces)}"),
        ]
    return sum(_left(region, what, query) for what, query in checks.items())


def cmd_bastion_down(args: argparse.Namespace) -> int:
    """Destroy the toolbox, then prove from AWS that nothing of it is left."""
    outputs = _read_outputs()
    region = str(_output(outputs or {}, "DFE_REGION"))
    instance_id = str(_output(outputs or {}, "toolbox_instance_id"))
    volumes: list[str] = []
    interfaces: list[str] = []
    unread = "" if outputs is not None else "OpenTofu's outputs could not be read"
    if instance_id:
        try:
            volumes, interfaces = _attached(region, instance_id)
        except BastionError as error:
            unread = f"the instance's volumes could not be read: {error}"
    try:
        _set_toolbox_enabled(False)
    except BastionError as error:
        print(f"dfe-ops bastion: {error}", file=sys.stderr)
        return 1

    if not _render_dial_tofu():
        print("dfe-ops bastion: render_dial.py --tofu failed", file=sys.stderr)
        return 1

    if not _destroy_toolbox():
        print("dfe-ops bastion: tofu destroy failed", file=sys.stderr)
        return 1

    if SCRATCH_KUBECONFIG.exists():
        SCRATCH_KUBECONFIG.unlink()
        print(f"dfe-ops bastion: removed {SCRATCH_KUBECONFIG}", file=sys.stderr)

    problems = 0
    if unread:
        print(f"  [FAIL] {unread}", file=sys.stderr)
        problems = 1
    if instance_id:
        problems += _prove_teardown(region, instance_id, volumes, interfaces)
    elif not unread:
        print("  [ok] instance: never brought up", file=sys.stderr)
    verdict = "INCOMPLETE" if problems else "CLEAN"
    print(f"=== bastion down {verdict} ({problems} problem(s)) ===", file=sys.stderr)
    return 1 if problems else 0


# --- status ------------------------------------------------------------------


def cmd_bastion_status(args: argparse.Namespace) -> int:
    outputs = _tofu_outputs()
    instance_id = str(_output(outputs, "toolbox_instance_id"))
    if not instance_id:
        print("dfe-ops bastion: not enabled -- no toolbox instance", file=sys.stderr)
        return 0

    ping = aws_cli.run_aws(
        [
            "ssm",
            "describe-instance-information",
            "--filters",
            f"Key=InstanceIds,Values={instance_id}",
            "--output",
            "json",
        ],
        timeout=30,
    )
    try:
        entries = (
            json.loads(ping.stdout or "{}").get("InstanceInformationList", [])
            if ping.returncode == 0
            else []
        )
    except json.JSONDecodeError:
        entries = []
    ping_status = (
        entries[0].get("PingStatus", "Unknown") if entries else "not registered"
    )
    print(f"instance:        {instance_id} ({ping_status})", file=sys.stderr)

    sessions = aws_cli.run_aws(
        [
            "ssm",
            "describe-sessions",
            "--state",
            "Active",
            "--filters",
            f"key=Target,value={instance_id}",
            "--output",
            "json",
        ],
        timeout=30,
    )
    try:
        active = (
            json.loads(sessions.stdout or "{}").get("Sessions", [])
            if sessions.returncode == 0
            else []
        )
    except json.JSONDecodeError:
        active = []
    print(f"active sessions: {len(active)}", file=sys.stderr)

    targets = _output(outputs, "toolbox_targets", {})
    names = (
        ", ".join(sorted(targets))
        if isinstance(targets, dict) and targets
        else "(none)"
    )
    print(f"forward targets: {names}", file=sys.stderr)

    return 0


# --- parser ------------------------------------------------------------------


def _port(text: str) -> int:
    """A TCP port off the command line."""
    port = int(text)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{port} is not between 1 and 65535")
    return port


def _free_or_port(text: str) -> int:
    """A TCP port off the command line, or 0 for whichever one is free."""
    return 0 if text == "0" else _port(text)


def add_bastion_subparser(sub: argparse._SubParsersAction) -> None:
    """Register `dfe-ops bastion` and its actions."""
    bastion = sub.add_parser(
        "bastion",
        help="up/peers/hub/shell/forward/down/status for the on-demand SSM-managed toolbox instance",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    actions = bastion.add_subparsers(
        dest="bastion_action", required=True, metavar="<action>"
    )

    def on_cluster(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
        """Which cluster and namespace, for a verb that goes through culvert's pod."""
        parser.add_argument(
            "--namespace",
            default=None,
            help=f"namespace the fleet tunnel runs in (default: {CULVERT_NAMESPACE})",
        )
        parser.add_argument("--kubeconfig", default=None, help="kubeconfig file")
        parser.add_argument("--context", default=None, help="kubeconfig context")
        parser.add_argument("--server", default=None, help="API server address")
        return parser

    up = actions.add_parser(
        "up",
        help="flip toolbox.enabled on, apply the toolbox target, wait for PingStatus Online",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    up.add_argument(
        "--ttl",
        type=int,
        default=None,
        metavar="MIN",
        help="override toolbox.ttl_minutes for this call",
    )
    up.add_argument(
        "--wait-timeout",
        type=float,
        default=DEFAULT_WAIT_TIMEOUT,
        help="seconds to wait for the instance to report PingStatus Online",
    )
    up.set_defaults(func=cmd_bastion_up)

    peers = on_cluster(
        actions.add_parser(
            "peers",
            help="the hub's clients: name, tunnel address, when last seen and the pod holding each",
            formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        )
    )
    peers.set_defaults(func=cmd_bastion_peers)

    hub = on_cluster(
        actions.add_parser(
            "hub",
            help="serve one appliance's port on this machine, through the culvert pod holding its tunnel",
            formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        )
    )
    hub.add_argument("peer", help="a name from `dfe-ops bastion peers`")
    hub.add_argument(
        "--port", type=_port, default=SSH_PORT, help="the appliance's TCP port"
    )
    hub.add_argument(
        "--local-port",
        type=_free_or_port,
        default=0,
        help=f"the port to listen on at {LOOPBACK}, 0 for a free one",
    )
    hub.set_defaults(func=cmd_bastion_hub)

    shell = actions.add_parser(
        "shell",
        help="open the logged interactive shell Session",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    shell.set_defaults(func=cmd_bastion_shell)

    forward = actions.add_parser(
        "forward",
        help="port-forward to a named target -- NOT recorded by Session Manager",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    forward.add_argument(
        "target", help="a name from `dfe-ops bastion status`'s forward targets"
    )
    forward.add_argument(
        "local_port", type=int, help="local port to bind on this machine"
    )
    forward.set_defaults(func=cmd_bastion_forward)

    down = actions.add_parser(
        "down",
        help="flip toolbox.enabled off, destroy the toolbox target, and prove nothing remains",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    down.set_defaults(func=cmd_bastion_down)

    status = actions.add_parser(
        "status",
        help="report the toolbox's current state",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    status.set_defaults(func=cmd_bastion_status)
