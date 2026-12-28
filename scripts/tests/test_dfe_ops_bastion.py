#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_dfe_ops_bastion.py
#  Purpose:      Guard `dfe-ops bastion` -- the dial edit is surgical, up/down
#                shell out to render_dial.py and tofu in the right order,
#                forward refuses an unknown target and never writes
#                insecure-skip-tls-verify, and down's teardown proof reads
#                every one of the four checks it claims to.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for scripts/dfe_ops_bastion.py.

    python3 -m pytest scripts/tests/test_dfe_ops_bastion.py -q

Every AWS CLI call is mocked at aws_cli.run_aws (the same boundary
test_cloud_sweep.py mocks); every tofu/render_dial.py call is mocked at this
module's own `_run` -- no network call and no real account is touched.
"""

import argparse
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO_ROOT / "scripts"

sys.path.insert(0, str(SCRIPTS))
import dfe_ops_bastion as bastion  # noqa: E402


@pytest.fixture(autouse=True)
def _own_scratch_kubeconfig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`down` deletes the file and the real one may serve a live `forward eks-api`."""
    monkeypatch.setattr(bastion, "SCRATCH_KUBECONFIG", tmp_path / "eks-api.kubeconfig")


# ---------------------------------------------------------------------------
# _set_toolbox_field -- the dial editor
# ---------------------------------------------------------------------------

DIAL_WITH_TOOLBOX = """platform: k8s

toolbox:
  ## The in-cluster troubleshooting pod, which has an `enabled` of its own.
  pod:
    enabled: false
    kubeApiAccess: false
    ttlSeconds: ""
  enabled: "false"
  aws:
    shape_ref: toolbox
    operator_role_arn: ""
  ttl_minutes: 60
  session:
    idle_timeout_minutes: 15
    max_duration_minutes: 240
  session_log_retention_days: 90

kafka:
  provider: strimzi
"""


def test_the_tunnel_is_reached_in_its_own_namespace_unless_told_otherwise() -> None:
    assert bastion._kube(_args(namespace=None)) == ["-n", "culvert"]
    assert bastion._kube(_args(namespace="edge")) == ["-n", "edge"]


def test_set_toolbox_field_flips_enabled_and_leaves_everything_else() -> None:
    updated = bastion._set_toolbox_field(DIAL_WITH_TOOLBOX, "enabled", "true")
    assert '  enabled: "true"' in updated
    # Every sibling field, and the block AFTER toolbox:, survive verbatim.
    assert "shape_ref: toolbox" in updated
    assert "ttl_minutes: 60" in updated
    assert "provider: strimzi" in updated


def test_set_toolbox_field_sets_ttl_minutes() -> None:
    updated = bastion._set_toolbox_field(DIAL_WITH_TOOLBOX, "ttl_minutes", "45")
    assert '  ttl_minutes: "45"' in updated


def test_set_toolbox_field_does_not_touch_a_same_named_field_outside_the_block() -> (
    None
):
    dial = DIAL_WITH_TOOLBOX + '\nother:\n  enabled: "false"\n'
    updated = bastion._set_toolbox_field(dial, "enabled", "true")
    lines = updated.splitlines()
    other_at = lines.index("other:")
    # toolbox.enabled flips; other.enabled (outside the toolbox: block) does not.
    assert '  enabled: "true"' in lines
    assert lines[other_at + 1] == '  enabled: "false"'


def test_set_toolbox_field_addresses_the_top_level_toggle_not_the_nested_one() -> None:
    """toolbox.pod.enabled comes FIRST in the dial and is not the bastion's own
    toggle -- matching on the bare key edited it and left the real one alone."""
    updated = bastion._set_toolbox_field(DIAL_WITH_TOOLBOX, "enabled", "true")
    assert '  enabled: "true"' in updated.splitlines()
    assert "    enabled: false" in updated.splitlines(), (
        "toolbox.pod.enabled must survive verbatim"
    )


def test_set_toolbox_field_reaches_the_nested_key_by_its_dotted_path() -> None:
    updated = bastion._set_toolbox_field(DIAL_WITH_TOOLBOX, "pod.enabled", "true")
    assert '    enabled: "true"' in updated.splitlines()
    assert '  enabled: "false"' in updated.splitlines(), (
        "the bastion toggle must survive verbatim"
    )


def test_set_toolbox_field_refuses_a_path_the_block_does_not_carry() -> None:
    with pytest.raises(bastion.BastionError, match=r"toolbox\.aws\.enabled"):
        bastion._set_toolbox_field(DIAL_WITH_TOOLBOX, "aws.enabled", "true")


def test_up_and_down_both_address_the_top_level_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live cycle hit this in BOTH directions, so both are pinned here."""
    dial = tmp_path / "deployment.yaml"
    for enabled in (True, False):
        dial.write_text(DIAL_WITH_TOOLBOX, encoding="utf-8")
        monkeypatch.setattr(bastion, "DIAL", dial)
        bastion._set_toolbox_enabled(enabled)
        lines = dial.read_text(encoding="utf-8").splitlines()
        assert f'  enabled: "{str(enabled).lower()}"' in lines
        assert "    enabled: false" in lines


def test_set_toolbox_field_refuses_a_dial_with_no_toolbox_block() -> None:
    with pytest.raises(bastion.BastionError, match=r"toolbox\.enabled"):
        bastion._set_toolbox_field(
            "platform: k8s\nkafka:\n  provider: strimzi\n", "enabled", "true"
        )


def test_set_toolbox_field_refuses_an_unknown_field() -> None:
    with pytest.raises(bastion.BastionError, match=r"toolbox\.bogus_field"):
        bastion._set_toolbox_field(DIAL_WITH_TOOLBOX, "bogus_field", "true")


# ---------------------------------------------------------------------------
# Shared mocking helpers
# ---------------------------------------------------------------------------


def _ok(stdout_obj: object = None) -> subprocess.CompletedProcess:
    stdout = json.dumps(stdout_obj) if stdout_obj is not None else ""
    return subprocess.CompletedProcess(
        args=["aws"], returncode=0, stdout=stdout, stderr=""
    )


def _fail() -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["aws"], returncode=1, stdout="", stderr="boom"
    )


def _mock_aws(
    monkeypatch: pytest.MonkeyPatch, *responses: subprocess.CompletedProcess
) -> list[list[str]]:
    """Replace aws_cli.run_aws with one that returns `responses` in call order
    and records each call's argv."""
    queue = list(responses)
    calls: list[list[str]] = []

    def fake_run_aws(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        calls.append(args)
        return queue.pop(0)

    monkeypatch.setattr(bastion.aws_cli, "run_aws", fake_run_aws)
    return calls


def _mock_run(
    monkeypatch: pytest.MonkeyPatch, *responses: subprocess.CompletedProcess
) -> list[list[str]]:
    """Replace this module's own tofu/render_dial subprocess boundary."""
    queue = list(responses)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        calls.append(cmd)
        return queue.pop(0)

    monkeypatch.setattr(bastion, "_run", fake_run)
    return calls


TOOLBOX_OUTPUTS = {
    "toolbox_instance_id": {"value": "i-0123456789abcdef0"},
    "toolbox_ssm_session_document": {"value": "dfe-test-toolbox-shell"},
    "toolbox_targets": {
        "value": {
            "eks-api": {
                "host": "abc123.gr7.us-west-2.eks.amazonaws.com",
                "port": 443,
                "document_name": "dfe-test-toolbox-forward-eks-api",
            },
            "kafka": {
                "host": "b-1.mock.kafka.us-west-2.amazonaws.com",
                "port": 9096,
                "document_name": "dfe-test-toolbox-forward-kafka",
            },
        }
    },
    "cluster_name": {"value": "dfe-test"},
    "DFE_REGION": {"value": "us-west-2"},
}
ATTACHED = [{"v": ["vol-0123456789abcdef0"], "n": ["eni-0123456789abcdef0"]}]


def _mock_outputs(
    monkeypatch: pytest.MonkeyPatch, outputs: dict[str, object] = TOOLBOX_OUTPUTS
) -> None:
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: outputs)


# ---------------------------------------------------------------------------
# up
# ---------------------------------------------------------------------------


def _dial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str = DIAL_WITH_TOOLBOX
) -> Path:
    dial = tmp_path / "deployment.yaml"
    dial.write_text(text, encoding="utf-8")
    monkeypatch.setattr(bastion, "DIAL", dial)
    return dial


def _args(**overrides: object) -> bastion.argparse.Namespace:
    import argparse

    base: dict[str, object] = {
        "ttl": None,
        "wait_timeout": 1.0,
        "target": None,
        "local_port": None,
        "namespace": "dfe",
        "peer": None,
        "port": 22,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


# ---------------------------------------------------------------------------
# The hub -- a fake culvert behind the one kubectl boundary
# ---------------------------------------------------------------------------


APPLIANCE_KEY = "YXBwbGlhbmNlMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAw"
UNNAMED_KEY = "dW5uYW1lZDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAw"


class FakeCulvert:
    """culvert's pods, answering the calls the hub verbs make."""

    def __init__(
        self,
        *,
        handshake: str = "1789000000",
        wireguard: bool = True,
        openvpn: dict[str, list[tuple[str, str, int]]] | None = None,
        relay: str = "",
    ) -> None:
        # The OpenVPN clients each pod holds: name, tunnel address, connected since.
        self.openvpn = openvpn or {}
        self.pods = list(self.openvpn) or ["dfe-culvert-7d9f"]
        self.allocations = {"hub-appliance-1": "100.64.2.2"}
        self.allowed = {APPLIANCE_KEY: "100.64.2.2/32", UNNAMED_KEY: "100.64.2.5/32"}
        self.handshakes = {APPLIANCE_KEY: handshake, UNNAMED_KEY: "0"}
        self.wireguard = wireguard
        # Pods sharing one WireGuard key: the last handshake each has per peer.
        self.shared: dict[str, dict[str, str]] = {}
        # What the relay says on stderr when it can't connect.
        self.relay = relay
        # Pods that read as Running and answer no exec.
        self.silent: set[str] = set()
        self.calls: list[list[str]] = []

    def _table(self, rows: dict[str, str]) -> str:
        return "".join(f"{key}\t{value}\n" for key, value in rows.items())

    def _setting(self, name: str) -> subprocess.CompletedProcess:
        """printenv in the pod, where the chart's ConfigMap settings land."""
        value = {
            bastion.WG_NETWORK_ENV: "100.64.2.0/24" if self.wireguard else "",
            "CULVERT_UDP_NETWORK": "100.64.0.0" if self.openvpn else "",
            bastion.SHARED_PEERS_ENV: "/wg-peers.conf" if self.shared else "",
        }.get(name, "")
        if value:
            return _text(f"{value}\n")
        return _refused("command terminated with exit code 1")

    def _status(self, pod: str) -> str:
        """OpenVPN's version 3 status file, with the lines a reader has to skip."""
        rows = [
            f"CLIENT_LIST\t{name}\t203.0.113.9:4711\t{address}\t\t1\t1\tnow\t{since}\tUNDEF"
            for name, address, since in self.openvpn[pod]
        ]
        return "\n".join(["TITLE\tOpenVPN", "HEADER\tCLIENT_LIST\tName", *rows, "END"])

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(args)
        if "--" in args and args[args.index("--") - 1] in self.silent:
            return _refused("unable to upgrade connection")
        if "printenv" in args:
            return self._setting(args[-1])
        if bastion.RELAY in args:
            return _refused(self.relay) if self.relay else _text("")
        if "/var/log/vpn/status.log" in args:
            return _text(self._status(args[args.index("--") - 1]))
        if "pods" in args:
            return _text(" ".join(self.pods))
        if "allowed-ips" in args:
            return _text(self._table(self.allowed))
        if "latest-handshakes" in args:
            pod = args[args.index("--") - 1]
            return _text(self._table(self.shared.get(pod, self.handshakes)))
        if bastion.CULVERT_SHARED_PEERS in args:
            return _text(
                "# The fleet's appliances\n\n# hub-appliance-1\n[Peer]\n"
                f"PublicKey = {APPLIANCE_KEY}\nAllowedIPs = 100.64.2.2/32\n\n"
                f"[Peer]\nPublicKey = {UNNAMED_KEY}\nAllowedIPs = 100.64.2.5/32\n"
            )
        if bastion.CULVERT_ALLOCATIONS in args:
            return _text(json.dumps(self.allocations))
        return _text("")

    @property
    def relayed(self) -> list[str]:
        """The arguments of the last relay asked for."""
        return [call for call in self.calls if bastion.RELAY in call][-1]


def _text(stdout: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["kubectl"], returncode=0, stdout=stdout, stderr=""
    )


def _refused(stderr: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["kubectl"], returncode=1, stdout="", stderr=stderr
    )


def _mock_kubectl(
    monkeypatch: pytest.MonkeyPatch, hub: FakeCulvert | None = None
) -> FakeCulvert:
    hub = hub or FakeCulvert()
    monkeypatch.setattr(bastion, "_kubectl", hub)
    return hub


# ---------------------------------------------------------------------------
# peers
# ---------------------------------------------------------------------------


def test_peers_joins_the_allocations_to_the_live_handshakes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _mock_kubectl(monkeypatch)
    rc = bastion.cmd_bastion_peers(_args())
    err = capsys.readouterr().err

    assert rc == 0
    assert "hub-appliance-1" in err
    assert "100.64.2.2" in err
    assert "2026-" in err


def test_peers_never_reads_the_file_carrying_the_servers_private_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """wg0.conf would name every peer in one read and carries the server key."""
    hub = _mock_kubectl(monkeypatch)
    bastion.cmd_bastion_peers(_args())
    assert not any("wg0.conf" in " ".join(call) for call in hub.calls)


def test_peers_reports_a_peer_that_has_never_handshaken(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _mock_kubectl(monkeypatch, FakeCulvert(handshake="0"))
    bastion.cmd_bastion_peers(_args())
    assert "never" in capsys.readouterr().err


def test_peers_refuses_when_the_tunnel_is_not_deployed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(bastion, "_kubectl", lambda args: _text(""))
    assert bastion.cmd_bastion_peers(_args()) == 1
    assert "no running culvert pod" in capsys.readouterr().err


def test_every_call_goes_to_the_cluster_and_namespace_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = _mock_kubectl(monkeypatch)
    bastion.cmd_bastion_peers(_args(kubeconfig="/k", context="c"))
    aim = ["-n", "dfe", "--kubeconfig", "/k", "--context", "c"]
    assert hub.calls
    assert all(call[: len(aim)] == aim for call in hub.calls)


# ---------------------------------------------------------------------------
# hub
# ---------------------------------------------------------------------------


@pytest.fixture
def _interrupted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl-C the moment the relay starts to serve."""

    def stop(_server: object, *_args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(bastion.socketserver.BaseServer, "serve_forever", stop)


# Pods on one key each list every peer and an old holder keeps its handshake.
SHARED = {
    "dfe-culvert-a": {APPLIANCE_KEY: "1789000000", UNNAMED_KEY: "0"},
    "dfe-culvert-b": {APPLIANCE_KEY: "1789000100", UNNAMED_KEY: "0"},
    "dfe-culvert-c": {APPLIANCE_KEY: "0", UNNAMED_KEY: "0"},
}
# A client that moved is still listed on the pod it left.
MOVED = {
    "dfe-culvert-a": [("hub-1", "100.64.0.2", 100), ("hub-2", "100.64.0.3", 90)],
    "dfe-culvert-b": [("hub-1", "100.64.0.4", 200), ("hub-2", "100.64.0.5", 80)],
}


@pytest.mark.usefixtures("_interrupted")
@pytest.mark.parametrize(
    ("protocol", "peer", "port", "address"),
    [
        ("wireguard", "hub-appliance-1", 22, "100.64.2.2"),
        ("openvpn", "hub-1", 443, "100.64.0.4"),
        ("openvpn", "hub-2", 443, "100.64.0.3"),
        ("openvpn-beside-a-silent-pod", "hub-1", 443, "100.64.0.4"),
        ("openvpn-beside-an-idle-wireguard-peer", "hub-1", 443, "100.64.0.4"),
    ],
)
def test_hub_relays_through_the_pod_holding_the_newest_connection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    protocol: str,
    peer: str,
    port: int,
    address: str,
) -> None:
    if protocol.startswith("openvpn"):
        idle = "idle" in protocol
        hub = FakeCulvert(handshake="0", wireguard=idle, openvpn=MOVED)
        hub.allocations = {"hub-1": "100.64.2.2"}
        hub.silent = {"dfe-culvert-a"} if "silent" in protocol else set()
    else:
        hub = FakeCulvert()
        hub.pods, hub.shared = list(SHARED), SHARED
    _mock_kubectl(monkeypatch, hub)

    assert bastion.cmd_bastion_hub(_args(peer=peer, port=port, local_port=0)) == 0
    asked = hub.relayed
    holder = "dfe-culvert-a" if peer == "hub-2" else "dfe-culvert-b"
    assert asked[asked.index("--") - 1] == holder
    after = asked[asked.index(bastion.RELAY) + 1 :]
    assert after[:2] == [address, str(port)], "it goes to that one client and port"
    said = capsys.readouterr().err
    assert "127.0.0.1:" in said
    assert ("ssh -p" if port == 22 else "https://127.0.0.1:") in said


@pytest.mark.parametrize(
    ("hub", "peer", "says"),
    [
        (FakeCulvert(), "not-a-peer", "no live tunnel for 'not-a-peer'"),
        (
            FakeCulvert(relay="relay: timed out\ncommand terminated"),
            "hub-appliance-1",
            "hub-appliance-1 has no live tunnel: last handshake 2026-",
        ),
        (
            FakeCulvert(handshake="0", relay="relay: [Errno 126] Required key"),
            "hub-appliance-1",
            "no live tunnel: last handshake never",
        ),
        (
            FakeCulvert(relay="relay: [Errno 111] Connection refused"),
            "hub-appliance-1",
            "its tunnel is up and nothing listens there",
        ),
        (
            FakeCulvert(wireguard=False, openvpn=MOVED, relay="relay: timed out"),
            "hub-1",
            "its firewall drops the port or its tunnel has just gone",
        ),
        (
            FakeCulvert(relay='pods "x" is forbidden: cannot create "pods/exec"'),
            "hub-appliance-1",
            "is forbidden",
        ),
    ],
)
def test_hub_says_why_an_appliance_cannot_be_reached(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    hub: FakeCulvert,
    peer: str,
    says: str,
) -> None:
    _mock_kubectl(monkeypatch, hub)
    assert bastion.cmd_bastion_hub(_args(peer=peer, port=22, local_port=0)) == 1
    assert says in capsys.readouterr().err


class _Echo(socketserver.StreamRequestHandler):
    """Answers once its caller has stopped sending, as a request and reply do."""

    timeout = 10

    def handle(self) -> None:
        self.wfile.write(self.rfile.read()[::-1])


@pytest.fixture
def appliance() -> Iterator[int]:
    """A port that answers, standing in for the appliance's."""
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Echo) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.server_address[1]
        server.shutdown()


def test_the_relay_joins_a_local_port_to_the_appliance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, appliance: int
) -> None:
    """The real program behind a kubectl that runs the pod's command here."""
    shim = tmp_path / "kubectl"
    shim.write_text(
        '#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    peer = {"name": "hub-1", "address": "127.0.0.1", "pod": "p"}
    command = bastion._relay([], peer, appliance)
    # Larger than one read and not text.
    sent = bytes(range(256)) * 1024

    with bastion._relay_server(command, 0) as server:
        assert server.server_address[0] == "127.0.0.1"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for _ in range(2):
            with socket.create_connection(server.server_address, 10) as client:
                client.sendall(sent)
                client.shutdown(socket.SHUT_WR)
                with client.makefile("rb") as answer:
                    assert answer.read() == sent[::-1]
        server.shutdown()


def test_the_relay_check_connects_and_leaves(appliance: int) -> None:
    program = [sys.executable, "-I", "-c", bastion.RELAY, "127.0.0.1"]
    up = subprocess.run([*program, str(appliance), "5", "check"], check=False)
    assert up.returncode == 0
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    down = subprocess.run(
        [*program, str(port), "5", "check"],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert down.returncode == 1
    assert down.stderr.startswith("relay: ")
    assert "refused" in down.stderr


# ---------------------------------------------------------------------------
# down -- revoke before terminate
# ---------------------------------------------------------------------------


def test_up_sets_enabled_applies_and_waits_for_online(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dial = _dial_file(tmp_path, monkeypatch)
    tofu_calls = _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),  # render_dial.py --tofu
        subprocess.CompletedProcess(args=[], returncode=0),  # resolve_sizing.py images
        subprocess.CompletedProcess(args=[], returncode=0),  # tofu apply
    )
    _mock_outputs(monkeypatch)
    aws_calls = _mock_aws(
        monkeypatch,
        _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}),
    )

    rc = bastion.cmd_bastion_up(_args())

    assert rc == 0
    assert '  enabled: "true"' in dial.read_text(encoding="utf-8")
    assert any("render_dial.py" in str(part) for part in tofu_calls[0])
    assert "apply" in tofu_calls[2]
    # Any other target could fail the apply with the instance created and billing.
    assert [part for part in tofu_calls[2] if str(part).startswith("-target=")] == [
        "-target=module.toolbox"
    ]
    assert any("describe-instance-information" in call for call in aws_calls)


def test_up_resolves_the_toolbox_ami_after_the_render_and_before_the_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The instance is rebuilt on every up, so the AMI the last resolve wrote is stale by now."""
    dial = _dial_file(tmp_path, monkeypatch)
    tofu_calls = _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_outputs(monkeypatch)
    _mock_aws(monkeypatch, _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}))

    assert bastion.cmd_bastion_up(_args()) == 0
    resolve = [str(part) for part in tofu_calls[1]]
    assert resolve[1:3] == [str(bastion.RESOLVE_SIZING), "images"]
    assert resolve[resolve.index("--dial") + 1] == str(dial)
    assert resolve[resolve.index("--out") + 1] == str(bastion.AWS_ROOT)
    # The node groups' release is a full apply's to move, never a bastion's.
    assert resolve[resolve.index("--only") + 1] == "instance_ami_id"
    assert resolve.count("--only") == 1
    assert "apply" in tofu_calls[2]


def test_up_applies_nothing_when_the_ami_resolve_cannot_read_the_dial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _dial_file(tmp_path, monkeypatch)
    tofu_calls = _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=1),
    )

    assert bastion.cmd_bastion_up(_args()) == 1
    assert len(tofu_calls) == 2, "a failed resolve must stop before tofu apply"
    assert "no AMI was resolved and nothing was applied" in capsys.readouterr().err


def _recorded_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, pin: str
) -> Path:
    """A dial and an aws root holding an earlier resolve's file, with `_run` answering from recorded SSM."""
    dial = tmp_path / "deployment.yaml"
    dial.write_text(
        'target:\n  provision:\n    cloud: aws\n    account: "000000000000"\n    region: us-west-2\n'
        f'kubernetes_version: "1.36"\nnode_image:\n  pin: "{pin}"\n',
        encoding="utf-8",
    )
    root = tmp_path / "aws"
    root.mkdir()
    path = root / "node-images.auto.tfvars.json"
    path.write_text(
        json.dumps(
            {
                "forwarder_ami_id": "ami-11111111111111111",
                "instance_ami_id": "ami-00000000000000000",
                "node_image": {
                    "family": "AL2023_ARM_64_STANDARD",
                    "version": "1.36.1-20260901",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(bastion, "DIAL", dial)
    monkeypatch.setattr(bastion, "AWS_ROOT", root)
    fixtures = SCRIPTS / "tests" / "fixtures" / "node-images"

    # The day the recorded answers were captured, so the release-age cooldown reads them the same every run.
    captured = "2026-10-24T00:00:00Z"

    def run_with_recorded_answers(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess:
        argv = [*cmd, "--fixtures", str(fixtures), "--now", captured]
        return subprocess.run(argv, check=False, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(bastion, "_run", run_with_recorded_answers)
    return path


def test_up_resolves_the_ami_into_the_root_tofu_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real subcommand: the toolbox AMI moves, the node release and the forwarder's AMI stay."""
    path = _recorded_resolve(tmp_path, monkeypatch, pin="false")

    assert bastion._resolve_toolbox_image() is True
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "forwarder_ami_id": "ami-11111111111111111",
        "instance_ami_id": "ami-0957e38de3db270cc",
        "node_image": {
            "family": "AL2023_ARM_64_STANDARD",
            "version": "1.36.1-20260901",
        },
    }


def test_up_on_a_pinned_dial_leaves_terraform_tfvars_in_charge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier resolve's keys would beat the operator's hold, so a pin empties the file."""
    path = _recorded_resolve(tmp_path, monkeypatch, pin="true")

    assert bastion._resolve_toolbox_image() is True
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_up_with_ttl_overrides_ttl_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dial = _dial_file(tmp_path, monkeypatch)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_outputs(monkeypatch)
    _mock_aws(monkeypatch, _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}))

    rc = bastion.cmd_bastion_up(_args(ttl=30))

    assert rc == 0
    # A NUMBER, unquoted: the toolbox module validates ttl_minutes against a
    # numeric range, where enabled is a string render_dial.py reads quoted.
    text = dial.read_text(encoding="utf-8")
    assert "  ttl_minutes: 30" in text
    assert 'ttl_minutes: "30"' not in text
    assert '  enabled: "true"' in text


def test_up_fails_when_tofu_apply_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dial_file(tmp_path, monkeypatch)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=1),
    )

    assert bastion.cmd_bastion_up(_args()) == 1


def test_up_fails_when_the_instance_never_goes_online(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dial_file(tmp_path, monkeypatch)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_outputs(monkeypatch)
    # A deterministic clock: three polls, then the deadline (10) is reached.
    # time.sleep is a no-op so the bounded wait loop runs instantly under test.
    clock = iter([0, 1, 2, 11])
    monkeypatch.setattr(bastion.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(bastion.time, "sleep", lambda _seconds: None)
    _mock_aws(monkeypatch, *([_ok({"InstanceInformationList": []})] * 3))

    assert bastion.cmd_bastion_up(_args(wait_timeout=10.0)) == 1


def test_up_refuses_a_dial_with_no_toolbox_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dial_file(
        tmp_path, monkeypatch, text="platform: k8s\nkafka:\n  provider: strimzi\n"
    )
    assert bastion.cmd_bastion_up(_args()) == 1


# ---------------------------------------------------------------------------
# shell
# ---------------------------------------------------------------------------


def test_shell_invokes_start_session_with_the_shell_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_outputs(monkeypatch)
    calls: list[list[str]] = []
    monkeypatch.setattr(bastion, "_run_interactive", lambda cmd: calls.append(cmd) or 0)

    rc = bastion.cmd_bastion_shell(_args())

    assert rc == 0
    assert calls[0] == [
        "aws",
        "ssm",
        "start-session",
        "--target",
        "i-0123456789abcdef0",
        "--document-name",
        "dfe-test-toolbox-shell",
    ]


def test_shell_refuses_when_no_instance_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_outputs(monkeypatch, {})
    assert bastion.cmd_bastion_shell(_args()) == 1


# ---------------------------------------------------------------------------
# forward
# ---------------------------------------------------------------------------


def test_forward_invokes_start_session_with_the_named_targets_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_outputs(monkeypatch)
    calls: list[list[str]] = []
    monkeypatch.setattr(bastion, "_run_interactive", lambda cmd: calls.append(cmd) or 0)

    rc = bastion.cmd_bastion_forward(_args(target="kafka", local_port=19096))

    assert rc == 0
    assert calls[0] == [
        "aws",
        "ssm",
        "start-session",
        "--target",
        "i-0123456789abcdef0",
        "--document-name",
        "dfe-test-toolbox-forward-kafka",
        "--parameters",
        "localPortNumber=19096",
    ]


def test_forward_refuses_an_unknown_target(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _mock_outputs(monkeypatch)
    rc = bastion.cmd_bastion_forward(_args(target="not-a-real-target", local_port=8080))
    assert rc == 1
    assert "unknown target" in capsys.readouterr().err


def test_forward_prints_that_the_session_is_not_recorded(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _mock_outputs(monkeypatch)
    monkeypatch.setattr(bastion, "_run_interactive", lambda cmd: 0)
    bastion.cmd_bastion_forward(_args(target="kafka", local_port=19096))
    assert "NOT recorded" in capsys.readouterr().err


def test_forward_to_eks_api_writes_a_0600_kubeconfig_with_no_insecure_skip_tls_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_outputs(monkeypatch)
    monkeypatch.setattr(bastion, "_run_interactive", lambda cmd: 0)
    scratch = tmp_path / "toolbox-eks-api.kubeconfig"
    monkeypatch.setattr(bastion, "SCRATCH_KUBECONFIG", scratch)

    bastion.cmd_bastion_forward(_args(target="eks-api", local_port=18443))

    assert scratch.exists()
    mode = scratch.stat().st_mode & 0o777
    assert mode == 0o600
    content = scratch.read_text(encoding="utf-8")
    assert "server: https://127.0.0.1:18443" in content
    assert "tls-server-name: abc123.gr7.us-west-2.eks.amazonaws.com" in content
    assert "insecure-skip-tls-verify" not in content
    assert "--cluster-name" in content
    assert "dfe-test" in content


def test_forward_to_kafka_writes_no_kubeconfig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_outputs(monkeypatch)
    monkeypatch.setattr(bastion, "_run_interactive", lambda cmd: 0)
    scratch = tmp_path / "toolbox-eks-api.kubeconfig"
    monkeypatch.setattr(bastion, "SCRATCH_KUBECONFIG", scratch)

    bastion.cmd_bastion_forward(_args(target="kafka", local_port=19096))

    assert not scratch.exists()


# ---------------------------------------------------------------------------
# down -- the teardown proof
# ---------------------------------------------------------------------------


def test_down_flips_enabled_destroys_and_proves_clean_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dial = _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    # Outputs BEFORE the destroy (still carries the instance id) are read once,
    # then render_dial.py + tofu destroy run.
    monkeypatch.setattr(bastion, "_read_outputs", lambda: TOOLBOX_OUTPUTS)
    tofu_calls = _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    aws_calls = _mock_aws(
        monkeypatch,
        _ok(ATTACHED),
        _ok([]),  # the instance
        _ok([]),  # its sessions
        _ok([]),  # its volumes
        _ok([]),  # its network interfaces
    )

    rc = bastion.cmd_bastion_down(_args())

    assert rc == 0
    assert '  enabled: "false"' in dial.read_text(encoding="utf-8")
    assert len(aws_calls) == 5
    assert all(call[call.index("--region") + 1] == "us-west-2" for call in aws_calls)
    assert "Name=volume-id,Values=vol-0123456789abcdef0" in aws_calls[3]
    assert "Name=network-interface-id,Values=eni-0123456789abcdef0" in aws_calls[4]
    # A targeted DESTROY creates nothing, so a resource broken anywhere else in
    # the root cannot leave the instance running and billing.
    assert "destroy" in tofu_calls[1]
    assert "apply" not in tofu_calls[1]
    assert [part for part in tofu_calls[1] if str(part).startswith("-target=")] == [
        "-target=module.toolbox"
    ]


def test_down_fails_when_the_targeted_destroy_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    monkeypatch.setattr(bastion, "_read_outputs", lambda: TOOLBOX_OUTPUTS)
    monkeypatch.setattr(bastion, "_attached", lambda *_: ([], []))
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=1),
    )

    assert bastion.cmd_bastion_down(_args()) == 1


@pytest.mark.parametrize(
    ("row", "answer", "said"),
    [
        (0, _fail(), "the instance's volumes could not be read: boom"),
        (1, _ok(["shutting-down"]), "['shutting-down']"),
        (1, _fail(), "not checked: boom"),
        (2, _ok(["s-1"]), "active sessions: ['s-1']"),
        (2, _fail(), "active sessions: not checked: boom"),
        (3, _ok(["vol-0123456789abcdef0"]), "volumes: ['vol-0123456789abcdef0']"),
        (3, _fail(), "volumes: not checked: boom"),
        (4, _ok(["eni-0123456789abcdef0"]), "eni-0123456789abcdef0"),
    ],
)
def test_down_is_incomplete_when_anything_survives_or_goes_unread(
    row: int,
    answer: subprocess.CompletedProcess,
    said: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _dial_file(tmp_path, monkeypatch, text=DIAL_WITH_TOOLBOX)
    monkeypatch.setattr(bastion, "_read_outputs", lambda: TOOLBOX_OUTPUTS)
    done = subprocess.CompletedProcess(args=[], returncode=0)
    _mock_run(monkeypatch, done, done)
    answers = [_ok(ATTACHED), _ok([]), _ok([]), _ok([]), _ok([])]
    answers[row] = answer
    _mock_aws(monkeypatch, *answers)

    assert bastion.cmd_bastion_down(_args()) == 1
    err = capsys.readouterr().err
    assert said in err
    assert "INCOMPLETE (1 problem(s))" in err


def test_down_is_clean_for_a_toolbox_that_shut_itself_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AWS forgets a terminated instance: a filter then finds nothing, and --instance-ids is an error."""
    _dial_file(tmp_path, monkeypatch, text=DIAL_WITH_TOOLBOX)
    monkeypatch.setattr(bastion, "_read_outputs", lambda: TOOLBOX_OUTPUTS)
    done = subprocess.CompletedProcess(args=[], returncode=0)
    _mock_run(monkeypatch, done, done)
    aws_calls = _mock_aws(monkeypatch, _ok([]), _ok([]), _ok([]))

    assert bastion.cmd_bastion_down(_args()) == 0
    assert not [call for call in aws_calls if "--instance-ids" in call]


def test_down_is_incomplete_when_the_outputs_go_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The toolbox is still destroyed, since it is billing."""
    _dial_file(tmp_path, monkeypatch, text=DIAL_WITH_TOOLBOX)
    done = subprocess.CompletedProcess(args=[], returncode=0)
    unread = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
    tofu_calls = _mock_run(monkeypatch, unread, done, done)

    assert bastion.cmd_bastion_down(_args()) == 1
    assert "destroy" in tofu_calls[2]
    assert "outputs could not be read" in capsys.readouterr().err


def test_down_removes_the_scratch_kubeconfig_if_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    monkeypatch.setattr(bastion, "_read_outputs", lambda: TOOLBOX_OUTPUTS)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_aws(monkeypatch, _ok(ATTACHED), *[_ok([])] * 4)

    scratch = tmp_path / "toolbox-eks-api.kubeconfig"
    scratch.write_text("stale", encoding="utf-8")
    monkeypatch.setattr(bastion, "SCRATCH_KUBECONFIG", scratch)

    bastion.cmd_bastion_down(_args())

    assert not scratch.exists()


def test_down_with_no_prior_instance_reports_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bastion down on a toolbox that was never brought up: nothing to prove
    wrong, so AWS is never queried."""
    _dial_file(tmp_path, monkeypatch)
    monkeypatch.setattr(bastion, "_read_outputs", dict)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    aws_calls = _mock_aws(monkeypatch)

    assert bastion.cmd_bastion_down(_args()) == 0
    assert aws_calls == []


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def test_status_reports_not_enabled_with_no_instance(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _mock_outputs(monkeypatch, {})
    assert bastion.cmd_bastion_status(_args()) == 0
    assert "not enabled" in capsys.readouterr().err


def test_status_reports_ping_and_active_sessions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _mock_outputs(monkeypatch)
    _mock_aws(
        monkeypatch,
        _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}),
        _ok({"Sessions": [{"SessionId": "s-1"}]}),
    )

    rc = bastion.cmd_bastion_status(_args())
    err = capsys.readouterr().err

    assert rc == 0
    assert "Online" in err
    assert "active sessions: 1" in err
    assert "eks-api" in err
    assert "kafka" in err


@pytest.mark.parametrize("code", [126, 127, 137])
def test_only_exit_code_1_reads_as_an_unset_setting(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """printenv missing, or killed, is no answer about the setting."""
    said = f"command terminated with exit code {code}"
    monkeypatch.setattr(bastion, "_kubectl", lambda _args: _refused(said))
    with pytest.raises(bastion.BastionError, match=str(code)):
        bastion._pod_setting([], "dfe-culvert-0", bastion.WG_NETWORK_ENV)


def test_a_missing_kubectl_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bastion.shutil, "which", lambda _name: None)
    with pytest.raises(bastion.BastionError, match="kubectl is not on PATH"):
        bastion._kubectl(["get", "pods"])


@pytest.mark.parametrize(
    ("flag", "port", "accepted"),
    [
        ("--port", "443", True),
        ("--port", "0", False),
        ("--port", "70000", False),
        ("--local-port", "0", True),
        ("--local-port", "70000", False),
        ("--local-port", "-1", False),
    ],
)
def test_a_port_out_of_range_is_refused_on_the_command_line(
    flag: str, port: str, accepted: bool
) -> None:
    parser = argparse.ArgumentParser()
    bastion.add_bastion_subparser(parser.add_subparsers())
    argv = ["bastion", "hub", "hub-appliance-1", f"{flag}={port}"]
    if accepted:
        parser.parse_args(argv)
        return
    with pytest.raises(SystemExit):
        parser.parse_args(argv)
