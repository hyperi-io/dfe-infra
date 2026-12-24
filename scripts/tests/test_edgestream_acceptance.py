#  Project:      dfe-infra
#  File:         scripts/tests/test_edgestream_acceptance.py
#  Purpose:      Regression for the edgestream suite: what it writes to the
#                deploy repo, and what each row decides from an answer.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Every row needs a way to fail: a refusal with no control, a send taken with the tunnel down."""

import importlib.machinery
import importlib.util
import io
import re
import sys
import tarfile
from pathlib import Path

import pytest
from ruamel.yaml import YAML

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))

from acceptance.deploy_repo import DeployRepoError, admitting  # noqa: E402
from acceptance.edgestream import hub, overlay, steps  # noqa: E402

_loader = importlib.machinery.SourceFileLoader("dfeops_es", str(SCRIPTS / "dfe-ops"))
_spec = importlib.util.spec_from_loader("dfeops_es", _loader)
dfeops = importlib.util.module_from_spec(_spec)
sys.modules["dfeops_es"] = dfeops
_loader.exec_module(dfeops)

RECEIVER = "198.51.100.20"
SENDER = "203.0.113.7/32"
SERVING = [
    {"name": "http", "port": 8080, "protocol": "TCP", "targetPort": 8080},
    {"name": "grpc", "port": 8443, "protocol": "TCP", "targetPort": 8443},
    {"name": "pushgrpc", "port": 6000, "targetPort": 6000},
]
TUNNEL = steps.Tunnel(
    pod="dfe-culvert-0",
    server="vpn.example.com",
    address="192.0.2.9",
    destination="198.51.100.0/24",
    receiver=RECEIVER,
    forbidden={"dfe-engine": ("198.51.100.30", 8000)},
)
TAKEN, DROPPED = hub.Reading(0, "200"), hub.Reading(28, "000", "timed out")


def _yaml(text: str) -> dict:
    return YAML(typ="safe").load(text)


class Box:
    """An appliance that answers from what it was given."""

    def __init__(
        self,
        address: str = "100.64.2.2",
        *,
        opens: tuple[tuple[str, int], ...] = (),
        route: str = "",
        sends: tuple[hub.Reading, ...] = (DROPPED,),
        stops: bool = True,
    ) -> None:
        self.name = f"box-{address}"
        self._address, self._opens = address, opens
        self._route = route or f"{RECEIVER} dev hub table 200 src {address} uid 0"
        self._sends, self._stops = list(sends), stops

    def address(self) -> str:
        return self._address

    def route(self, _address: str) -> str:
        return self._route

    def log(self) -> str:
        return "no address on hub after 60s"

    def down(self) -> tuple[bool, str]:
        if self._stops:
            self._address = ""
        return self._stops, "" if self._stops else "hub is not a WireGuard interface"

    def read(self, path: str) -> str:
        return {
            steps.SSH_HOST_KEY: "ecdsa-sha2-nistp384 OWN root@box\n",
            steps.CONSOLE_CERTIFICATE: "own certificate\n",
        }[path]

    def connects(self, address: str, port: int) -> bool:
        return (address, port) in self._opens

    def post(self, _url: str, _events: list[dict]) -> hub.Reading:
        return self._sends.pop(0) if len(self._sends) > 1 else self._sends[0]


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DIAL_DEADLINE", "REVOKED_DEADLINE", "LANDED_DEADLINE"):
        monkeypatch.setattr(steps, name, 0.0)


# --- what it writes ---------------------------------------------------------------


def test_both_doors_open_for_the_run() -> None:
    text, allow = admitting(None, [SENDER], ("tunnel", "loadbalancer"))
    ingest = _yaml(text)["exposure"]["groups"]["ingest"]
    assert ingest == {
        "enabled": True,
        "door": ["tunnel", "loadbalancer"],
        "allow": [SENDER],
    }
    assert allow == [SENDER]


def test_a_deployment_with_no_tunnel_gets_one_on_a_ca_of_its_own() -> None:
    doc = _yaml(overlay.tunnel(None))
    assert doc["deploy"] == {"service": "culvert", "instance": "default"}
    assert doc["pki"] == {"mode": "local"}
    assert [port["port"] for port in doc["ingest"]["ports"]] == [8080, 6000]


def test_a_deployments_own_tunnel_keeps_its_ca_and_its_ports() -> None:
    mine = "# ours\npki:\n  mode: external\ningest:\n  ports:\n    - {port: 8080, protocol: TCP}\n"
    text = overlay.tunnel(mine)
    assert "# ours" in text
    assert _yaml(text)["pki"] == {"mode": "external"}
    assert [p["port"] for p in _yaml(text)["ingest"]["ports"]] == [8080, 6000]


@pytest.mark.parametrize(
    "original",
    [
        "deploy: {service: dfe-receiver}\n",
        (
            "listeners:\n  - {name: http, port: 8080, exposed: true}\n"
            "  - {name: grpc, port: 8443, exposed: false}\n"
            "  - {name: pushgrpc, port: 6000, exposed: false}\n"
        ),
    ],
    ids=["from the live Service", "from the file"],
)
def test_the_vector_listener_opens_and_no_listener_is_lost(original: str) -> None:
    listeners = _yaml(overlay.receiver(original, SERVING))["listeners"]
    assert {one["port"]: one["exposed"] for one in listeners} == {
        8080: True,
        8443: False,
        6000: True,
    }


@pytest.mark.parametrize(
    ("original", "serving", "said"),
    [(None, SERVING, "holds no"), ("deploy: {}\n", SERVING[:2], "no listener on 6000")],
)
def test_expected_fail_a_receiver_it_cannot_open_is_refused(
    original: str | None, serving: list[dict], said: str
) -> None:
    with pytest.raises(DeployRepoError, match=said):
        overlay.receiver(original, serving)


def test_the_client_file_reaches_the_container_readable_by_root_alone() -> None:
    archive = hub.client_archive(hub.CLIENT_FILES[hub.WIREGUARD], "[Interface]\n")
    with tarfile.open(fileobj=io.BytesIO(archive)) as opened:
        (entry,) = opened.getmembers()
        assert (entry.name, entry.mode) == ("etc/wireguard/hub.conf", 0o600)


# --- what it reads off the cluster ------------------------------------------------


def _pod(name: str, ready: str, **meta: str) -> dict:
    return {
        "metadata": {"name": name, **meta},
        "status": {"conditions": [{"type": "Ready", "status": ready}]},
    }


@pytest.mark.parametrize(
    ("pods", "found"),
    [
        ([], ""),
        ([_pod("starting", "False")], ""),
        ([_pod("leaving", "True", deletionTimestamp="now")], ""),
        ([_pod("leaving", "True", deletionTimestamp="now"), _pod("up", "True")], "up"),
    ],
)
def test_the_tunnel_pod_is_one_that_is_ready_and_staying(
    pods: list[dict], found: str
) -> None:
    assert steps.ready_pod({"items": pods}) == found


def test_a_crash_looping_tunnel_is_named_rather_than_waited_on() -> None:
    pod = _pod("looping", "False")
    assert steps.held_by({"items": [pod]}) == ""
    state = {"waiting": {"reason": "CrashLoopBackOff"}}
    pod["status"]["containerStatuses"] = [{"name": "culvert", "state": state}]
    assert steps.held_by({"items": [pod]}) == "culvert is in CrashLoopBackOff"


@pytest.mark.parametrize(
    ("routes", "found"),
    [
        ("192.0.2.0/24,198.51.100.0/24", "198.51.100.0/24"),
        ("192.0.2.0/24", ""),
        ("", ""),
    ],
)
def test_destination_routing_is_the_pushed_network_holding_the_receiver(
    routes: str, found: str
) -> None:
    assert steps.destination_for(RECEIVER, routes) == found


@pytest.mark.parametrize(
    ("ports", "opens"), [([8080], False), ([8080, 6000], True), ([], False)]
)
def test_the_tunnel_policy_has_to_open_both_listeners(
    ports: list[int], opens: bool
) -> None:
    policy = {"spec": {"ingress": [{"ports": [{"port": port} for port in ports]}]}}
    assert steps.policy_opens(policy, overlay.SENT_TO) is opens


# --- what each row decides ----------------------------------------------------------


@pytest.mark.parametrize(
    ("boxes", "held", "said"),
    [
        ((Box("100.64.2.2"), Box("100.64.2.3")), True, "100.64.2.2, 100.64.2.3"),
        ((Box("100.64.2.2"), Box("")), False, "no address on hub"),
        ((Box("100.64.2.2"), Box("100.64.2.2")), False, "hold one address"),
        (
            (Box("100.64.2.2", route=f"{RECEIVER} via 172.17.0.1 dev eth0"),),
            False,
            "elsewhere",
        ),
    ],
    ids=["both", "one never connected", "one address twice", "out of eth0"],
)
def test_a_dial_needs_an_address_each_and_the_route_down_it(
    boxes: tuple[Box, ...], held: bool, said: str
) -> None:
    verdict, detail = steps.dialed(TUNNEL, boxes)
    assert verdict is held
    assert said in detail


ANSWERS = ((RECEIVER, 8080),)
ENGINE = (("198.51.100.30", 8000),)


@pytest.mark.parametrize(
    ("opens", "held", "said"),
    [
        (ANSWERS, True, "dfe-engine don't"),
        (ANSWERS + ENGINE, False, "reached dfe-engine"),
        ((), False, "proves nothing"),
    ],
    ids=["fenced", "engine reached", "no control"],
)
def test_the_fence_is_proven_only_while_the_receiver_answers(
    opens: tuple[tuple[str, int], ...], held: bool, said: str
) -> None:
    verdict, detail = steps.fenced(TUNNEL, Box(opens=opens))
    assert verdict is held
    assert said in detail


CONSOLE = (("100.64.2.2", 443),)


@pytest.mark.parametrize(
    ("own", "other", "held"),
    [(CONSOLE, (), True), (CONSOLE, CONSOLE, False), ((), (), False)],
    ids=["isolated", "reached", "nothing listening"],
)
def test_isolation_needs_a_console_that_answers_its_own_appliance(
    own: tuple, other: tuple, held: bool
) -> None:
    assert steps.isolated(Box(opens=own), Box("100.64.2.3", opens=other))[0] is held


BLACKHOLE = "RTNETLINK answers: Invalid argument"


@pytest.mark.parametrize(
    ("box", "held"),
    [
        (Box(route=BLACKHOLE), True),
        (Box(route=BLACKHOLE, sends=(TAKEN,)), False),
        (Box(route=f"{RECEIVER} via 172.17.0.1 dev eth0"), False),
        (Box(route=BLACKHOLE, stops=False), False),
    ],
    ids=["nothing leaves", "a send got through", "a way out", "never stopped"],
)
def test_the_kill_switch_leaves_no_route_and_takes_no_send(
    box: Box, held: bool
) -> None:
    assert steps.killed(TUNNEL, box, [{}])[0] is held


@pytest.mark.parametrize(
    ("gone", "kept", "held", "said"),
    [
        ((DROPPED,), (TAKEN,), True, "other appliance still sends"),
        ((TAKEN,), (TAKEN,), False, "still sends after"),
        ((DROPPED,), (DROPPED,), False, "stopped too"),
    ],
    ids=["revoked", "not revoked", "everything stopped"],
)
def test_a_revocation_stops_one_appliance_and_not_the_other(
    gone: tuple, kept: tuple, held: bool, said: str
) -> None:
    verdict, detail = steps.revoked(
        TUNNEL, Box(sends=gone), Box("100.64.2.3", sends=kept), [{}]
    )
    assert verdict is held
    assert said in detail


# --- the admin path -----------------------------------------------------------------

KUBE = ["kubectl", "--context", "a-context"]
HUB = """
import sys, time
if "gone" in sys.argv:
    sys.exit("dfe-ops bastion: no live tunnel for 'gone'")
if "rolled" in sys.argv:
    sys.exit('dfe-ops bastion: pods "dfe-culvert-0" not found')
flags = "--context" in sys.argv and "kubectl" not in sys.argv
print("starting", file=sys.stderr)
print(f"127.0.0.1:{4000 + flags} reaches", *sys.argv[1:], file=sys.stderr, flush=True)
time.sleep(60)
"""


@pytest.fixture
def a_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for `dfe-ops bastion hub`: it listens, or says why it can't."""
    script = tmp_path / "dfe-ops"
    script.write_text(HUB, encoding="utf-8")
    monkeypatch.setattr(steps, "DFE_OPS", script)


@pytest.mark.usefixtures("a_hub")
def test_the_hub_runs_on_the_suites_cluster_and_stops_with_its_row() -> None:
    with steps.bastion_hub(KUBE, "box", 22) as port:
        assert port == 4001
    with (
        pytest.raises(steps.SuiteError, match="no live tunnel for 'gone'"),
        steps.bastion_hub(KUBE, "gone", 22),
    ):
        pass


@pytest.mark.usefixtures("a_hub")
def test_a_hub_that_hangs_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steps, "HUB_DEADLINE", 0.5)
    monkeypatch.setattr(steps, "LISTENING", re.compile("never said"))
    with (
        pytest.raises(steps.SuiteError, match="reaches"),
        steps.bastion_hub(KUBE, "box", 22),
    ):
        pass


@pytest.mark.usefixtures("a_hub")
@pytest.mark.parametrize(
    ("key", "certificate", "held", "said"),
    [
        ("ecdsa-sha2-nistp384 OWN", "own certificate", True, "own keys"),
        ("ecdsa-sha2-nistp384 OTHER", "own certificate", False, "host key"),
        ("ecdsa-sha2-nistp384 OWN", "another certificate", False, "certificate"),
    ],
)
def test_the_admin_path_ends_at_the_appliance_named(
    key: str,
    certificate: str,
    held: bool,
    said: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(steps, "served_host_key", lambda _port: key)
    monkeypatch.setattr(steps, "served_certificate", lambda _port: certificate)
    verdict, detail = steps.administered(KUBE, Box())
    assert verdict is held
    assert said in detail


@pytest.mark.usefixtures("a_hub")
@pytest.mark.parametrize(
    ("gone", "kept", "held", "said"),
    [
        ("gone", "kept", True, "no live tunnel for 'gone'"),
        ("still-there", "kept", False, "still reaches still-there"),
        ("rolled", "kept", False, "not found"),
        ("gone", "gone", False, "no live tunnel"),
    ],
    ids=["cut off", "still reached", "another failure", "nothing is reached"],
)
def test_a_revoked_appliance_is_out_of_the_hubs_reach(
    gone: str, kept: str, held: bool, said: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        steps, "served_host_key", lambda _port: "ecdsa-sha2-nistp384 OWN"
    )
    monkeypatch.setattr(steps, "served_certificate", lambda _port: "own certificate")
    boxes = Box(), Box()
    for box, name in zip(boxes, (gone, kept), strict=True):
        box.name = name
    verdict, detail = steps.cut_off(KUBE, *boxes)
    assert verdict is held
    assert said in detail


@pytest.mark.parametrize(
    "said",
    [
        "127.0.0.1 ecdsa-sha2-nistp384 OWN\n",
        "# 127.0.0.1:22 SSH-2.0-OpenSSH_10.0p2\n127.0.0.1 ecdsa-sha2-nistp384 OWN\n",
        "# 127.0.0.1:22 SSH-2.0-OpenSSH_10.0p2\n",
    ],
    ids=["key alone", "banner first", "no key"],
)
def test_the_host_key_is_read_past_the_banner(
    said: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = steps.subprocess.CompletedProcess([], 0, said, "")
    monkeypatch.setattr(steps.subprocess, "run", lambda *_args, **_kw: done)
    if "OWN" in said:
        assert steps.served_host_key(2222) == "ecdsa-sha2-nistp384 OWN"
        return
    with pytest.raises(steps.SuiteError, match="no ssh host key"):
        steps.served_host_key(2222)


# --- the stage ----------------------------------------------------------------------


def test_the_suite_is_opt_in_and_needs_no_browser() -> None:
    assert dfeops.EDGESTREAM_SUITE in dfeops.SUITES
    assert dfeops.EDGESTREAM_SUITE not in dfeops.suite_steps("all")
    assert dfeops.EDGESTREAM_SUITE not in dfeops.BROWSER_SUITES
    assert dfeops.EDGESTREAM_RUNNER.is_file()


def test_expected_fail_a_run_with_no_senders_named_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in (dfeops.INGEST_ALLOW_VAR, dfeops.INGEST_ALLOW_ONE_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(dfeops, "_checkout_gate", lambda *_args: 0)
    argv = ["acceptance", "--suite", "edgestream", "--repo", str(SCRIPTS)]
    args = dfeops.build_parser().parse_args(argv)
    assert dfeops.cmd_acceptance(args) == 1
    assert "edgestream suite cannot run" in capsys.readouterr().err
