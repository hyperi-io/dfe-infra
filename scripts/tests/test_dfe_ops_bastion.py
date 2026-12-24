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

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO_ROOT / "scripts"

sys.path.insert(0, str(SCRIPTS))
import dfe_ops_bastion as bastion  # noqa: E402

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
    import argparse

    default = argparse.Namespace(namespace=None)
    assert bastion._namespace(default) == "culvert"
    assert bastion._namespace(argparse.Namespace(namespace="elsewhere")) == "elsewhere"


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


@pytest.fixture(autouse=True)
def _isolated_admin_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reads or writes the repo's own recorded admin peer, so a
    developer who has actually joined a hub does not change what these assert."""
    monkeypatch.setattr(bastion, "ADMIN_STATE", tmp_path / "isolated-admin-peer.json")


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

ISSUED_CONFIG = """[Interface]
PrivateKey = YOUR_PRIVATE_KEY_HERE
Address = 100.64.2.5/32
DNS = 1.1.1.1, 1.0.0.1
MTU = 1420

[Peer]
PublicKey = c2VydmVycHVibGlja2V5MDAwMDAwMDAwMDAwMDAwMDAw
Endpoint = vpn.example.com:51820
AllowedIPs = 198.19.0.0/16, 100.64.2.0/24
PersistentKeepalive = 25
"""

APPLIANCE_KEY = "YXBwbGlhbmNlMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAw"
ADMIN_KEY = "YWRtaW4wMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMA"


class FakeCulvert:
    """culvert's pod, answering the calls the hub verbs actually make.

    Mutable, so a revocation really removes the peer and the proof that follows
    it reads the changed state rather than a fixture that never moves.
    """

    def __init__(
        self,
        *,
        tunnel_address: str = "198.51.100.7",
        handshake: str = "1789000000",
        pod_ip: str = "10.20.30.40",
        wg_network: str = "100.64.2.0/24",
        admin_cidr: str = "",
        openvpn: dict[str, list[tuple[str, str, int]]] | None = None,
    ) -> None:
        # The OpenVPN clients each pod holds: name, tunnel address, connected since.
        self.openvpn = openvpn or {}
        self.pods = list(self.openvpn) or ["dfe-culvert-7d9f"]
        self.tunnel_address = tunnel_address
        self.allocations = {
            "hub-appliance-1": "100.64.2.2",
            bastion.ADMIN_PEER_NAME: "100.64.2.5",
        }
        self.allowed = {APPLIANCE_KEY: "100.64.2.2/32", ADMIN_KEY: "100.64.2.5/32"}
        self.handshakes = {APPLIANCE_KEY: handshake, ADMIN_KEY: handshake}
        self.pod_ip = pod_ip
        self.wg_network = wg_network
        # Pods sharing one WireGuard key: the last handshake each has per peer.
        self.shared: dict[str, dict[str, str]] = {}
        self.revoke_sticks = True
        # The range culvert is RUNNING with, and whether an annotation reaches
        # it -- a chart that never re-renders is the failure `up` has to report.
        self.admin_cidr = admin_cidr
        self.annotation_sticks = True
        self.calls: list[list[str]] = []

    def _table(self, rows: dict[str, str]) -> str:
        return "".join(f"{key}\t{value}\n" for key, value in rows.items())

    def _setting(self, name: str) -> subprocess.CompletedProcess:
        """printenv in the pod, where the chart's ConfigMap settings land."""
        value = {
            bastion.WG_NETWORK_ENV: self.wg_network,
            bastion.ADMIN_CIDR_ENV: self.admin_cidr,
            "CULVERT_UDP_NETWORK": "100.64.0.0" if self.openvpn else "",
            bastion.SHARED_PEERS_ENV: "/wg-peers.conf" if self.shared else "",
        }.get(name, "")
        if value:
            return _text(f"{value}\n")
        return subprocess.CompletedProcess(
            args=["kubectl"],
            returncode=1,
            stdout="",
            stderr="command terminated with exit code 1",
        )

    def _status(self, pod: str) -> str:
        """OpenVPN's version 3 status file, with the lines a reader has to skip."""
        rows = [
            f"CLIENT_LIST\t{name}\t203.0.113.9:4711\t{address}\t\t1\t1\tnow\t{since}\tUNDEF"
            for name, address, since in self.openvpn[pod]
        ]
        return "\n".join(["TITLE\tOpenVPN", "HEADER\tCLIENT_LIST\tName", *rows, "END"])

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(args)
        if "printenv" in args:
            return self._setting(args[-1])
        if "/var/log/vpn/status.log" in args:
            return _text(self._status(args[args.index("--") - 1]))
        if "pods" in args:
            return _text(" ".join(self.pods))
        if "pod" in args:
            index = self.pods.index(args[args.index("pod") + 1])
            address = self.pod_ip if index == 0 else f"10.20.30.{40 + index}"
            return _text(f"{address} node-{index}")
        if "annotate" in args:
            written = next(
                arg for arg in args if arg.startswith(bastion.ADMIN_CIDR_ANNOTATION)
            )
            if self.annotation_sticks:
                self.admin_cidr = (
                    "" if written.endswith("-") else written.split("=", 1)[1]
                )
            return _text("")
        if bastion.CLUSTER_SECRET in args:
            return _text(self.tunnel_address)
        if "allowed-ips" in args:
            return _text(self._table(self.allowed))
        if "latest-handshakes" in args:
            pod = args[args.index("--") - 1]
            return _text(self._table(self.shared.get(pod, self.handshakes)))
        if bastion.CULVERT_SHARED_PEERS in args:
            return _text(
                "# The fleet's appliances\n\n# hub-appliance-1\n[Peer]\n"
                f"PublicKey = {APPLIANCE_KEY}\nAllowedIPs = 100.64.2.2/32\n\n"
                f"[Peer]\nPublicKey = {ADMIN_KEY}\nAllowedIPs = 100.64.2.5/32\n"
            )
        if bastion.CULVERT_ALLOCATIONS in args:
            return _text(json.dumps(self.allocations))
        if "generate-client" in args:
            return _text("")
        if f"{bastion.CULVERT_CLIENTS}/{bastion.ADMIN_PEER_NAME}-wg-split.conf" in args:
            return _text(ISSUED_CONFIG)
        if "revoke-client" in args:
            if self.revoke_sticks:
                self.allocations.pop(bastion.ADMIN_PEER_NAME, None)
                self.allowed.pop(ADMIN_KEY, None)
            return _text("")
        return _text("")


def _text(stdout: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["kubectl"], returncode=0, stdout=stdout, stderr=""
    )


def _mock_kubectl(
    monkeypatch: pytest.MonkeyPatch, hub: FakeCulvert | None = None
) -> FakeCulvert:
    hub = hub or FakeCulvert()
    monkeypatch.setattr(bastion, "_kubectl", hub)
    return hub


def _ssm(*outputs: str) -> list[subprocess.CompletedProcess]:
    """One send-command plus one get-command-invocation per Run Command."""
    responses: list[subprocess.CompletedProcess] = []
    for out in outputs:
        responses.append(_ok({"Command": {"CommandId": "c-0123456789abcdef0"}}))
        responses.append(_ok({"Status": "Success", "StandardOutputContent": out}))
    return responses


def _mock_admin_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "bastion-admin-peer.json"
    monkeypatch.setattr(bastion, "ADMIN_STATE", state)
    return state


def _join_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The join path as it behaves once hyperi-io/culvert#40 lands, which is
    what keeps it exercised while the verb itself refuses."""
    monkeypatch.setattr(bastion, "ADMIN_PEER_SUPPORTED", True)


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
    hub = FakeCulvert()
    hub.handshakes[APPLIANCE_KEY] = "0"
    _mock_kubectl(monkeypatch, hub)
    bastion.cmd_bastion_peers(_args())
    assert "never" in capsys.readouterr().err


def test_peers_refuses_when_the_tunnel_is_not_deployed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(bastion, "_kubectl", lambda args: _text(""))
    assert bastion.cmd_bastion_peers(_args()) == 1
    assert "no running culvert pod" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# join
# ---------------------------------------------------------------------------


def test_admin_config_pins_the_endpoint_drops_dns_and_narrows_allowed_ips() -> None:
    out = bastion._admin_config(ISSUED_CONFIG, "198.51.100.7")
    assert "Endpoint = 198.51.100.7:51820" in out
    assert "DNS = " not in out
    assert "AllowedIPs = 100.64.2.0/24" in out
    # The service range must not follow the tunnel, or the instance loses its
    # own route to anything the deployment runs in the VPC.
    assert "198.19.0.0/16" not in out
    assert bastion.PRIVATE_KEY_PLACEHOLDER in out


def test_join_refuses_and_names_the_upstream_change_it_waits_on(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A minted peer that every isolation rule then drops looks like a working
    join and reaches nothing, so the verb refuses and points at the route."""
    _mock_kubectl(monkeypatch)
    _mock_outputs(monkeypatch)
    assert bastion.cmd_bastion_join(_args()) == 1
    err = capsys.readouterr().err
    assert "hyperi-io/culvert#40" in err
    assert "bastion hub" in err


def test_join_mints_the_private_key_on_the_instance_and_ships_only_the_public_half(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _join_enabled(monkeypatch)
    hub = _mock_kubectl(monkeypatch)
    _mock_admin_state(tmp_path, monkeypatch)
    _mock_outputs(monkeypatch)
    aws_calls = _mock_aws(
        monkeypatch, *_ssm(ADMIN_KEY, "", f"{ADMIN_KEY}\t1789000000\n")
    )

    assert bastion.cmd_bastion_join(_args()) == 0

    # culvert is handed the PUBLIC key and nothing else of the pair.
    issue = next(call for call in hub.calls if "generate-client" in call)
    assert "--pubkey" in issue
    assert issue[issue.index("--pubkey") + 1] == ADMIN_KEY
    # Nothing sent to SSM carries a private key -- only the placeholder culvert
    # wrote, which the instance substitutes from its own file.
    sent = " ".join(" ".join(call) for call in aws_calls)
    assert bastion.PRIVATE_KEY_PLACEHOLDER in sent
    assert "wg genkey" in sent


def test_join_refuses_with_no_tunnel_address_on_the_cluster_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """byo brings an address this deployment never sees, so there is nothing to
    dial and no UDP egress rule aimed at it."""
    _join_enabled(monkeypatch)
    _mock_kubectl(monkeypatch, FakeCulvert(tunnel_address=""))
    _mock_admin_state(tmp_path, monkeypatch)
    _mock_outputs(monkeypatch)
    assert bastion.cmd_bastion_join(_args()) == 1
    assert "no dfe.hyperi.io/tunnel_address" in capsys.readouterr().err


def test_join_refuses_when_no_handshake_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """wg-quick reports success on a config that reaches nothing."""
    _join_enabled(monkeypatch)
    _mock_kubectl(monkeypatch)
    state = _mock_admin_state(tmp_path, monkeypatch)
    _mock_outputs(monkeypatch)
    _mock_aws(monkeypatch, *_ssm(ADMIN_KEY, "", f"{ADMIN_KEY}\t0\n"))

    assert bastion.cmd_bastion_join(_args()) == 1
    assert "completed no handshake" in capsys.readouterr().err
    assert not state.exists()


def test_join_records_the_peer_and_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _join_enabled(monkeypatch)
    _mock_kubectl(monkeypatch)
    state = _mock_admin_state(tmp_path, monkeypatch)
    _mock_outputs(monkeypatch)
    _mock_aws(monkeypatch, *_ssm(ADMIN_KEY, "", f"{ADMIN_KEY}\t1789000000\n"))

    assert bastion.cmd_bastion_join(_args(ttl=30)) == 0
    recorded = json.loads(state.read_text(encoding="utf-8"))
    assert recorded["name"] == bastion.ADMIN_PEER_NAME
    assert recorded["ttl_minutes"] == 30
    assert recorded["expires_at"] > 0
    assert state.stat().st_mode & 0o777 == 0o600


def test_join_refuses_without_an_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _join_enabled(monkeypatch)
    _mock_kubectl(monkeypatch)
    _mock_admin_state(tmp_path, monkeypatch)
    _mock_outputs(monkeypatch, {})
    assert bastion.cmd_bastion_join(_args()) == 1
    assert "bastion up" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# hub
# ---------------------------------------------------------------------------


def test_hub_routes_the_client_range_at_the_pod_then_opens_the_logged_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The route is what reaches the appliance, and it is re-programmed here
    rather than assumed, because a roll gives the pod a new address."""
    _mock_kubectl(monkeypatch)
    _mock_outputs(monkeypatch)
    aws_calls = _mock_aws(monkeypatch, *_ssm(""))
    calls: list[list[str]] = []
    monkeypatch.setattr(bastion, "_run_interactive", lambda cmd: calls.append(cmd) or 0)

    assert bastion.cmd_bastion_hub(_args(peer="hub-appliance-1", port=22)) == 0
    err = capsys.readouterr().err

    sent = " ".join(" ".join(call) for call in aws_calls)
    assert "ip route replace 100.64.2.0/24 via 10.20.30.40" in sent
    assert "100.64.2.2:22" in err
    assert calls[0][:3] == ["aws", "ssm", "start-session"]
    assert "--document-name" in calls[0]
    assert calls[0][calls[0].index("--document-name") + 1] == "dfe-test-toolbox-shell"


def test_hub_names_the_vpc_route_the_instance_route_does_not_cover(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A VPC delivers on the destination address, so the instance route alone
    reaches nothing and an operator hitting silence needs to be told where."""
    _mock_kubectl(monkeypatch)
    _mock_outputs(monkeypatch)
    _mock_aws(monkeypatch, *_ssm(""))
    monkeypatch.setattr(bastion, "_run_interactive", lambda cmd: 0)

    assert bastion.cmd_bastion_hub(_args(peer="hub-appliance-1", port=22)) == 0
    err = capsys.readouterr().err
    assert "source/destination check" in err


def test_hub_refuses_a_peer_outside_the_range_the_hub_forwards(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A route to a range the peer does not sit in is a reach-back that times
    out against a tunnel reporting healthy."""
    _mock_kubectl(monkeypatch, FakeCulvert(wg_network="100.64.9.0/24"))
    _mock_outputs(monkeypatch)
    assert bastion.cmd_bastion_hub(_args(peer="hub-appliance-1", port=22)) == 1
    assert "outside the 100.64.9.0/24" in capsys.readouterr().err


def test_hub_routes_one_openvpn_client_at_the_pod_that_holds_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Every pod hands out one range, and a client that moved is still listed on
    the pod it left, so the route is its own address at the newest holder."""
    hub = FakeCulvert(
        wg_network="",
        openvpn={
            "dfe-culvert-a": [
                ("hub-1", "100.64.0.2", 100),
                ("hub-2", "100.64.0.3", 90),
            ],
            "dfe-culvert-b": [("hub-1", "100.64.0.4", 200)],
        },
    )
    _mock_kubectl(monkeypatch, hub)
    _mock_outputs(monkeypatch)
    aws_calls = _mock_aws(monkeypatch, *_ssm(""))
    monkeypatch.setattr(bastion, "_run_interactive", lambda cmd: 0)

    assert bastion.cmd_bastion_hub(_args(peer="hub-1", port=22)) == 0
    sent = " ".join(" ".join(call) for call in aws_calls)
    assert "ip route replace 100.64.0.4/32 via 10.20.30.41" in sent
    assert "node node-1's network interface" in capsys.readouterr().err


def test_hub_routes_one_wireguard_client_at_the_newest_handshake(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Pods on one key each list every peer, and an old holder keeps its handshake."""
    hub = FakeCulvert()
    hub.pods = ["dfe-culvert-a", "dfe-culvert-b", "dfe-culvert-c"]
    hub.shared = {
        "dfe-culvert-a": {APPLIANCE_KEY: "1789000000", ADMIN_KEY: "0"},
        "dfe-culvert-b": {APPLIANCE_KEY: "1789000100", ADMIN_KEY: "0"},
        "dfe-culvert-c": {APPLIANCE_KEY: "0", ADMIN_KEY: "0"},
    }
    _mock_kubectl(monkeypatch, hub)
    _mock_outputs(monkeypatch)
    aws_calls = _mock_aws(monkeypatch, *_ssm(""))
    monkeypatch.setattr(bastion, "_run_interactive", lambda cmd: 0)

    assert bastion.cmd_bastion_hub(_args(peer="hub-appliance-1", port=22)) == 0
    sent = " ".join(" ".join(call) for call in aws_calls)
    assert "ip route replace 100.64.2.2/32 via 10.20.30.41" in sent
    capsys.readouterr()

    assert bastion.cmd_bastion_peers(_args()) == 0
    listed = capsys.readouterr().err
    assert listed.count("100.64.2.2 ") == 1
    assert "(unallocated)" in listed


def test_an_admin_range_the_pod_cannot_answer_for_is_not_reported_gone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    hub = _mock_kubectl(monkeypatch)
    unreachable = subprocess.CompletedProcess(
        args=["kubectl"], returncode=1, stdout="", stderr="unable to upgrade connection"
    )
    monkeypatch.setattr(hub, "_setting", lambda name: unreachable)
    assert bastion._close_admin_hole("culvert", timeout=0) == 1
    assert "[FAIL] admin range" in capsys.readouterr().err


def test_hub_refuses_a_port_outside_the_admin_classs_reach(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _mock_kubectl(monkeypatch)
    _mock_outputs(monkeypatch)
    assert bastion.cmd_bastion_hub(_args(peer="hub-appliance-1", port=9000)) == 1
    assert "outside the admin class's reach" in capsys.readouterr().err


def test_hub_refuses_an_unknown_peer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _mock_kubectl(monkeypatch)
    _mock_outputs(monkeypatch)
    assert bastion.cmd_bastion_hub(_args(peer="not-a-peer", port=443)) == 1
    assert "unknown peer" in capsys.readouterr().err


def test_covers_reads_a_range_rather_than_matching_text() -> None:
    assert bastion._covers("100.64.2.0/24", "100.64.2.2")
    assert not bastion._covers("100.64.2.0/24", "100.64.20.2")
    assert not bastion._covers("100.64.2.0/24", "not-an-address")


# ---------------------------------------------------------------------------
# down -- revoke before terminate
# ---------------------------------------------------------------------------


def _joined_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = _mock_admin_state(tmp_path, monkeypatch)
    state.write_text(
        json.dumps(
            {
                "name": bastion.ADMIN_PEER_NAME,
                "namespace": "dfe",
                "ttl_minutes": 60,
                "expires_at": 1789003600,
            }
        ),
        encoding="utf-8",
    )
    return state


def test_down_revokes_the_admin_peer_before_the_destroy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    state = _joined_state(tmp_path, monkeypatch)
    hub = _mock_kubectl(monkeypatch)
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: TOOLBOX_OUTPUTS)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=["render"], returncode=0),
        subprocess.CompletedProcess(args=["tofu"], returncode=0),
    )
    _mock_aws(monkeypatch, _ok(["terminated"]), _ok({"Sessions": []}), _ok([]), _ok([]))

    rc = bastion.cmd_bastion_down(_args())
    err = capsys.readouterr().err

    assert rc == 0
    assert "revoked and off the hub" in err
    assert "CLEAN" in err
    assert not state.exists()
    revoke_at = next(i for i, call in enumerate(hub.calls) if "revoke-client" in call)
    proof_at = next(i for i, call in enumerate(hub.calls) if "allowed-ips" in call)
    assert revoke_at < proof_at


def test_down_reports_non_zero_when_the_peer_survives_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A peer left on the hub is a credential nobody tracks, and the instance is
    still terminated -- it is what bills, and it holds the private key."""
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    state = _joined_state(tmp_path, monkeypatch)
    hub = FakeCulvert()
    hub.revoke_sticks = False
    _mock_kubectl(monkeypatch, hub)
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: TOOLBOX_OUTPUTS)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=["render"], returncode=0),
        subprocess.CompletedProcess(args=["tofu"], returncode=0),
    )
    _mock_aws(monkeypatch, _ok(["terminated"]), _ok({"Sessions": []}), _ok([]), _ok([]))

    rc = bastion.cmd_bastion_down(_args())
    err = capsys.readouterr().err

    assert rc == 1
    assert "still on the hub" in err
    assert "INCOMPLETE" in err
    assert state.exists()


def test_down_with_no_admin_peer_touches_the_cluster_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Nothing joined means nothing to revoke, and no kubectl call at all."""
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    _mock_admin_state(tmp_path, monkeypatch)
    hub = _mock_kubectl(monkeypatch)
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: TOOLBOX_OUTPUTS)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=["render"], returncode=0),
        subprocess.CompletedProcess(args=["tofu"], returncode=0),
    )
    _mock_aws(monkeypatch, _ok(["terminated"]), _ok({"Sessions": []}), _ok([]), _ok([]))

    assert bastion.cmd_bastion_down(_args()) == 0
    assert hub.calls == []
    assert "none joined from this machine" in capsys.readouterr().err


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
    assert "-target=module.toolbox" in tofu_calls[2]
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


def test_up_targets_the_toolbox_module_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every extra target is one more resource whose failure aborts the apply
    with the instance already created and billing, and before the toolbox's own
    forward documents exist."""
    _dial_file(tmp_path, monkeypatch)
    tofu_calls = _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_outputs(monkeypatch)
    _mock_aws(monkeypatch, _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}))

    assert bastion.cmd_bastion_up(_args()) == 0
    assert [part for part in tofu_calls[2] if str(part).startswith("-target=")] == [
        "-target=module.toolbox"
    ]


# ---------------------------------------------------------------------------
# The admin hole -- one instance, opened by `up` and closed by `down`
# ---------------------------------------------------------------------------

ADMIN_CIDR = "10.42.1.37/32"
REACH_BACK_OUTPUTS = {
    **TOOLBOX_OUTPUTS,
    bastion.ADMIN_CIDR_OUTPUT: {"value": ADMIN_CIDR},
}


def _annotations_written(hub: FakeCulvert) -> list[str]:
    """Every annotation argument `up`/`down` put on the cluster secret."""
    return [
        arg
        for call in hub.calls
        if "annotate" in call
        for arg in call
        if arg.startswith(bastion.ADMIN_CIDR_ANNOTATION)
    ]


def test_up_admits_the_instances_own_slash_32_and_nothing_wider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subnet a bastion sits in is shared with the node groups, Karpenter
    and every pod under the VPC CNI, so the range written is one address."""
    _dial_file(tmp_path, monkeypatch)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_outputs(monkeypatch, REACH_BACK_OUTPUTS)
    _mock_aws(monkeypatch, _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}))
    hub = _mock_kubectl(monkeypatch)

    assert bastion.cmd_bastion_up(_args()) == 0
    assert _annotations_written(hub) == [
        f"{bastion.ADMIN_CIDR_ANNOTATION}={ADMIN_CIDR}"
    ]
    assert ADMIN_CIDR.endswith("/32")
    # The cluster secret, not the Application: an ApplicationSet controller
    # reconciles a generated Application back to its own template.
    assert any(
        bastion.CLUSTER_SECRET in call for call in hub.calls if "annotate" in call
    )


def test_up_waits_until_culvert_itself_carries_the_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Argo reporting Synced is not the same fact as the pod running with the
    range, so the wait reads culvert's own environment."""
    _dial_file(tmp_path, monkeypatch)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_outputs(monkeypatch, REACH_BACK_OUTPUTS)
    _mock_aws(monkeypatch, _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}))
    hub = _mock_kubectl(monkeypatch)

    assert bastion.cmd_bastion_up(_args()) == 0
    assert hub.admin_cidr == ADMIN_CIDR
    assert "culvert admits this instance alone" in capsys.readouterr().err


def test_up_reports_non_zero_when_the_range_never_reaches_culvert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _dial_file(tmp_path, monkeypatch)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_outputs(monkeypatch, REACH_BACK_OUTPUTS)
    _mock_aws(monkeypatch, _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}))
    hub = FakeCulvert()
    hub.annotation_sticks = False
    _mock_kubectl(monkeypatch, hub)
    monkeypatch.setattr(bastion.time, "sleep", lambda _seconds: None)

    assert bastion.cmd_bastion_up(_args(wait_timeout=0.0)) == 1
    assert bastion.ADMIN_CIDR_ENV in capsys.readouterr().err


def test_up_opens_no_hole_when_the_dial_declines_the_reach_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _dial_file(tmp_path, monkeypatch)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_outputs(monkeypatch)
    _mock_aws(monkeypatch, _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}))
    hub = _mock_kubectl(monkeypatch)

    assert bastion.cmd_bastion_up(_args()) == 0
    assert _annotations_written(hub) == []
    assert "admin range: none" in capsys.readouterr().err


def test_down_removes_the_range_before_the_destroy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The address goes back to the subnet the moment the instance terminates,
    so the range naming it comes off first."""
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: REACH_BACK_OUTPUTS)
    hub = _mock_kubectl(monkeypatch, FakeCulvert(admin_cidr=ADMIN_CIDR))
    tofu_calls = _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_aws(monkeypatch, _ok(["terminated"]), _ok({"Sessions": []}), _ok([]), _ok([]))

    assert bastion.cmd_bastion_down(_args()) == 0
    assert _annotations_written(hub) == [f"{bastion.ADMIN_CIDR_ANNOTATION}-"]
    assert hub.admin_cidr == ""
    # The annotation is off the secret before tofu is asked to destroy anything.
    assert "destroy" in tofu_calls[1]


def test_down_reports_non_zero_when_the_range_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: REACH_BACK_OUTPUTS)
    hub = FakeCulvert(admin_cidr=ADMIN_CIDR)
    hub.annotation_sticks = False
    _mock_kubectl(monkeypatch, hub)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_aws(monkeypatch, _ok(["terminated"]), _ok({"Sessions": []}), _ok([]), _ok([]))
    monkeypatch.setattr(bastion.time, "sleep", lambda _seconds: None)

    assert bastion.cmd_bastion_down(_args(wait_timeout=0.0)) == 1
    assert "INCOMPLETE" in capsys.readouterr().err


def test_the_hole_is_skipped_rather_than_failed_where_no_tunnel_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The fleet tunnel is an opt-in app, and no tunnel is no hole."""
    _dial_file(tmp_path, monkeypatch)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_outputs(monkeypatch, REACH_BACK_OUTPUTS)
    _mock_aws(monkeypatch, _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}))
    monkeypatch.setattr(bastion, "_kubectl", lambda args: _text(""))

    assert bastion.cmd_bastion_up(_args()) == 0
    assert "no tunnel is deployed" in capsys.readouterr().err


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
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: TOOLBOX_OUTPUTS)
    tofu_calls = _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    aws_calls = _mock_aws(
        monkeypatch,
        _ok(["terminated"]),  # describe-instances
        _ok({"Sessions": []}),  # describe-sessions
        _ok([]),  # describe-volumes
        _ok([]),  # describe-network-interfaces
    )

    rc = bastion.cmd_bastion_down(_args())

    assert rc == 0
    assert '  enabled: "false"' in dial.read_text(encoding="utf-8")
    assert len(aws_calls) == 4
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
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: TOOLBOX_OUTPUTS)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=1),
    )

    assert bastion.cmd_bastion_down(_args()) == 1


def test_down_reports_non_zero_when_a_volume_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: TOOLBOX_OUTPUTS)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_aws(
        monkeypatch,
        _ok(["terminated"]),
        _ok({"Sessions": []}),
        _ok(["vol-0123456789abcdef0"]),  # a volume survived
        _ok([]),
    )

    assert bastion.cmd_bastion_down(_args()) == 1


def test_down_reports_non_zero_when_the_instance_has_not_terminated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: TOOLBOX_OUTPUTS)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_aws(
        monkeypatch,
        _ok(["shutting-down"]),  # not yet terminated
        _ok({"Sessions": []}),
        _ok([]),
        _ok([]),
    )

    assert bastion.cmd_bastion_down(_args()) == 1


def test_down_reports_non_zero_on_an_active_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: TOOLBOX_OUTPUTS)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_aws(
        monkeypatch,
        _ok(["terminated"]),
        _ok({"Sessions": [{"SessionId": "s-1"}]}),
        _ok([]),
        _ok([]),
    )

    assert bastion.cmd_bastion_down(_args()) == 1


def test_down_removes_the_scratch_kubeconfig_if_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dial_file(
        tmp_path,
        monkeypatch,
        text=DIAL_WITH_TOOLBOX.replace('enabled: "false"', 'enabled: "true"'),
    )
    monkeypatch.setattr(bastion, "_tofu_outputs", lambda: TOOLBOX_OUTPUTS)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    _mock_aws(monkeypatch, _ok(["terminated"]), _ok({"Sessions": []}), _ok([]), _ok([]))

    scratch = tmp_path / "toolbox-eks-api.kubeconfig"
    scratch.write_text("stale", encoding="utf-8")
    monkeypatch.setattr(bastion, "SCRATCH_KUBECONFIG", scratch)

    bastion.cmd_bastion_down(_args())

    assert not scratch.exists()


def test_down_with_no_prior_instance_reports_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bastion down on a toolbox that was never brought up: nothing to prove
    wrong, and the two instance-scoped checks are never even queried."""
    _dial_file(tmp_path, monkeypatch)
    monkeypatch.setattr(bastion, "_tofu_outputs", dict)
    _mock_run(
        monkeypatch,
        subprocess.CompletedProcess(args=[], returncode=0),
        subprocess.CompletedProcess(args=[], returncode=0),
    )
    aws_calls = _mock_aws(monkeypatch, _ok([]), _ok([]))

    assert bastion.cmd_bastion_down(_args()) == 0
    assert len(aws_calls) == 2  # volumes + network interfaces only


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
    assert "none joined from this machine" in err


def test_status_reports_an_admin_peer_past_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A recorded deadline is the only bound there is: culvert issues a
    WireGuard peer with no expiry of its own."""
    _mock_outputs(monkeypatch)
    state = _mock_admin_state(tmp_path, monkeypatch)
    state.write_text(
        json.dumps(
            {
                "name": bastion.ADMIN_PEER_NAME,
                "namespace": "dfe",
                "ttl_minutes": 60,
                "expires_at": 1,
            }
        ),
        encoding="utf-8",
    )
    _mock_aws(
        monkeypatch,
        _ok({"InstanceInformationList": [{"PingStatus": "Online"}]}),
        _ok({"Sessions": []}),
    )

    assert bastion.cmd_bastion_status(_args()) == 0
    assert "OVERDUE" in capsys.readouterr().err
