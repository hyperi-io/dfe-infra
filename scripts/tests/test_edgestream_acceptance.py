#  Project:      dfe-infra
#  File:         scripts/tests/test_edgestream_acceptance.py
#  Purpose:      Regression for the edgestream suite: what it writes to the
#                deploy repo and what each row decides from an answer.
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
import types
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from ruamel.yaml import YAML

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))

from acceptance.deploy_repo import DeployRepoError, admitting  # noqa: E402
from acceptance.edgestream import hub, overlay, pods, run, steps  # noqa: E402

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


# --- what it removes --------------------------------------------------------------


def _quick(wait: Callable) -> Callable:
    return lambda check, deadline: wait(check, deadline, 0.0)


class Values:
    """A deploy repo that restores and says whether it held a tunnel."""

    def __init__(self, tunnel: str | None) -> None:
        self._tunnel = tunnel

    def original(self, path: str) -> str | None:
        return self._tunnel if path == overlay.TUNNEL else "exposure: {}\n"

    def change(self, path: str, _text: str, _message: str) -> None:
        if path == overlay.TUNNEL:
            raise DeployRepoError("far enough")

    def restore(self) -> tuple[bool, list[str]]:
        return True, ["restored"]


@pytest.mark.parametrize(
    ("tunnel", "namespace", "applications", "deleted", "held"),
    [
        (None, (0, "", ""), (0, "", ""), True, True),
        (None, (0, "namespace/culvert", ""), (0, "", ""), False, None),
        (None, (1, "", "refused"), (0, "", ""), False, None),
        ("pki: {}\n", (0, "", ""), (0, "", ""), False, None),
        (None, (0, "", ""), (1, "", "no route to host"), False, False),
    ],
    ids=["ours", "already there", "unread", "theirs", "applications unread"],
)
def test_the_tunnels_namespace_goes_only_when_the_run_made_it(
    tunnel: str | None,
    namespace: tuple,
    applications: tuple,
    deleted: bool,
    held: bool | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def kubectl(_kube: list[str], *argv: str) -> tuple[int, str, str]:
        calls.append(argv)
        if argv[:2] == ("get", "namespace"):
            return namespace
        return applications if "applications" in argv else (0, "", "")

    monkeypatch.setattr(run.edge, "kubectl", kubectl)
    monkeypatch.setattr(run.edge, "kubectl_text", kubectl)
    monkeypatch.setattr(run.hub, "sweep", lambda _run_id: None)
    monkeypatch.setattr(run.argo_sync, "hard_refresh", lambda *_: None)
    monkeypatch.setattr(run, "CLOSE_DEADLINE", 0.0)
    args = types.SimpleNamespace(
        kubectl="kubectl", argocd_namespace="argocd", allow=[SENDER], keep=False
    )
    suite = run.Suite(args, Values(tunnel), None)
    with pytest.raises(DeployRepoError, match="far enough"):
        suite.open()
    suite.close()
    assert any(argv[0] == "delete" for argv in calls) is deleted
    removed = [one for one in suite.results if one.slug == "tunnel-removed"]
    assert [one.status == "done" for one in removed] == ([] if held is None else [held])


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
    ("named", "after"),
    [("[443/tcp]", ["443/tcp", "8080/tcp", "6000/tcp"]), ("[]", [])],
    ids=["some ports", "every port"],
)
def test_a_tunnel_that_names_its_ports_opens_the_receivers(
    named: str, after: list[str]
) -> None:
    text = overlay.tunnel(f"routes:\n  allowedPorts: {named}\n")
    assert _yaml(text)["routes"]["allowedPorts"] == after


@pytest.mark.parametrize(
    ("allowed", "open_"),
    [
        ("192.0.2.0/24:8080/tcp,192.0.2.0/24:6000/tcp", True),
        ("192.0.2.0/24", True),
        ("2001:db8::/64", True),
        ("192.0.2.0/24:8080/tcp,192.0.2.0/24:6000/udp", False),
        ("", False),
    ],
)
def test_the_tunnel_pod_opens_the_vector_port(allowed: str, open_: bool) -> None:
    assert steps.reaches(allowed, 6000) is open_


@pytest.mark.parametrize(
    ("reading", "stored", "held"),
    [
        (hub.Reading(0, ""), True, True),
        (hub.Reading(0, ""), False, False),
        (hub.Reading(1, "", "bad config"), False, False),
        (hub.Reading(0, "200"), False, True),
    ],
    ids=["vector-landed", "vector-lost", "vector-failed", "http-lost"],
)
def test_a_send_nobody_answered_is_judged_by_the_datastore(
    monkeypatch: pytest.MonkeyPatch, reading: hub.Reading, stored: bool, held: bool
) -> None:
    """Vector exits 0 whether or not the far end took the events."""
    monkeypatch.setattr(run.steps, "wait_until", lambda check, _deadline: check())
    monkeypatch.setattr(run.steps, "landed", lambda *_: (stored, "rows"))
    rows: dict[str, tuple[bool, str]] = {}
    suite = object.__new__(run.Suite)
    suite.store, suite.run_id = None, "r1"
    suite.row = rows.__setitem__
    suite.sends("vpn", (("way", lambda _where, _events: reading, "host"),))
    assert rows["vpn-way"][0] is held
    assert rows["vpn-landed"][0] is (stored and reading.exit == 0)


def test_a_failure_of_any_kind_still_prints_the_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = types.SimpleNamespace(password="")
    monkeypatch.setattr(run.Datastore, "from_env", lambda _env: store)
    monkeypatch.setattr(run.Suite, "close", lambda _self: None)
    args = types.SimpleNamespace(
        deploy_values="dfe-ops deploy-values",
        shots_dir=str(tmp_path),
        kubectl="kubectl",
        argocd_namespace="argocd",
        allow=[SENDER],
        keep=False,
    )
    for error in (ValueError("no JSON"), run.YAMLError("mapping values")):

        def prove(_self: run.Suite, error: Exception = error) -> None:
            raise error

        monkeypatch.setattr(run.Suite, "prove", prove)
        assert run.run(args) != 0
        assert type(error).__name__ in capsys.readouterr().out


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
        ((DROPPED, TAKEN), (TAKEN,), False, "still sends after"),
        ((DROPPED,), (DROPPED,), False, "stopped too"),
    ],
    ids=["revoked", "not revoked", "one send lost", "everything stopped"],
)
def test_a_revocation_stops_one_appliance_and_not_the_other(
    gone: tuple,
    kept: tuple,
    held: bool,
    said: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(steps, "REVOKED_DEADLINE", 0.2)
    monkeypatch.setattr(steps, "wait_until", _quick(steps.wait_until))
    verdict, detail = steps.revoked(
        TUNNEL, Box(sends=gone), Box("100.64.2.3", sends=kept), [{}]
    )
    assert verdict is held
    assert said in detail


# --- the admin path -----------------------------------------------------------------

KUBE = ["kubectl", "--context", "a-context"]
HUB = """
import pathlib, sys, time
if "gone" in sys.argv:
    sys.exit("dfe-ops bastion: no live tunnel for 'gone'")
if "rolled" in sys.argv:
    sys.exit('dfe-ops bastion: pods "dfe-culvert-0" not found')
flags = "--context" in sys.argv and "kubectl" not in sys.argv
print("starting", file=sys.stderr)
print(f"127.0.0.1:{4000 + flags} reaches", *sys.argv[1:], file=sys.stderr, flush=True)
time.sleep(60)
pathlib.Path(__file__).with_name("ran-out").touch()
"""


@pytest.fixture
def a_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Stand in for `dfe-ops bastion hub`: it listens, or says why it can't."""
    script = tmp_path / "dfe-ops"
    script.write_text(HUB, encoding="utf-8")
    monkeypatch.setattr(steps, "DFE_OPS", script)
    yield
    assert not (tmp_path / "ran-out").exists(), "nothing stopped the hub"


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
        pytest.raises(steps.SuiteError),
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


# --- several pods -------------------------------------------------------------------

ALLOCATIONS = '{"gone-a": "100.64.2.4/32", "kept-c": "100.64.2.6/32"}'
ALLOWED = "KEYA=\t100.64.2.4/32\nKEYC=\t100.64.2.6/32\nOLD=\t100.64.2.9/32\n"
PEERS = """\
name                         tunnel address   last seen                        pod
box-one                      100.64.0.2       connected 2026-01-02T03:04:05Z   {one}
box-two                      100.64.0.2       connected 2026-01-02T03:04:05Z   {two}
"""


def _restarted(name: str, count: int) -> dict:
    pod = _pod(name, "True")
    pod["status"]["containerStatuses"] = [{"name": "culvert", "restartCount": count}]
    return pod


def test_several_pods_keep_the_tunnels_ports_and_take_the_shared_identity() -> None:
    doc = _yaml(overlay.shared(overlay.tunnel(None), pods.SECRET, 2))
    assert doc["keda"] == {
        "enabled": True,
        "minReplicaCount": 2,
        "maxReplicaCount": 2,
    }
    assert doc["pki"] == {
        "mode": "external",
        "existingSecret": pods.SECRET,
        "sharedWireguard": True,
    }
    assert doc["exposure"] == {"externalTrafficPolicy": "Cluster"}
    assert {entry["port"] for entry in doc["ingest"]["ports"]} == set(overlay.SENT_TO)


def test_the_shared_peers_are_the_clients_culvert_issued() -> None:
    blocks = pods.peer_blocks(ALLOCATIONS, ALLOWED)
    assert list(blocks) == ["gone-a", "kept-c"]
    assert blocks["kept-c"].splitlines() == [
        "# kept-c",
        "[Peer]",
        "PublicKey = KEYC=",
        "AllowedIPs = 100.64.2.6/32",
    ]


def test_no_key_of_the_shared_identity_is_on_a_command_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def kubectl(_kube: list[str], *argv: str, stdin: str = "") -> tuple[int, str, str]:
        calls.append((argv, stdin))
        return 0, "", ""

    monkeypatch.setattr(pods, "kubectl", kubectl)
    pods.write_secret(KUBE, {"server.key": "PRIVATE"})
    ((argv, stdin),) = calls
    assert "PRIVATE" not in " ".join(argv)
    manifest = _yaml(stdin)
    assert manifest["stringData"] == {"server.key": "PRIVATE"}
    # Without it Reloader restarts every pod on a revoke and each client drops.
    assert manifest["metadata"]["annotations"] == {
        "reloader.stakater.com/ignore": "true"
    }


@pytest.mark.parametrize(
    ("items", "own", "running", "said"),
    [
        ([_pod("b", "True"), _pod("a", "True")], (), {"a": 0, "b": 0}, ""),
        ([_restarted("a", 2)], (), {"a": 2}, ""),
        ([_pod("a", "True"), _pod("b", "False")], (), {}, "b is not Ready"),
        (
            [_pod("a", "True"), _pod("b", "True", deletionTimestamp="now")],
            (),
            {},
            "b is not Ready, or is going",
        ),
        ([_pod("a", "True"), _pod("b", "True")], ("b",), {}, "b serves an identity"),
        ([], (), {}, "no culvert pod runs"),
    ],
    ids=["serving", "restarted", "starting", "going", "minted it", "none"],
)
def test_only_pods_on_the_shared_identity_count(
    items: list[dict],
    own: tuple[str, ...],
    running: dict[str, int],
    said: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pods, "kubectl_json", lambda *_: (0, {"items": items}, ""))
    monkeypatch.setattr(
        pods, "kubectl", lambda _kube, *argv: (int(argv[3] in own), "", "")
    )
    found, waiting = pods.serving(KUBE)
    assert found == running
    assert said in waiting


class Moving(Box):
    """An appliance `dfe-ops bastion peers` lists on the next pod after each redial."""

    def __init__(self, name: str, *where: str) -> None:
        super().__init__(opens=((RECEIVER, overlay.HTTP_PORT),))
        self.name, self.where = name, list(where)

    def restart(self) -> None:
        self.where.pop(0)


@pytest.mark.parametrize(
    ("where", "held", "said"),
    [
        (("pod-b",), True, "box-one on pod-a, box-two on pod-b, on dial 1"),
        (("pod-a", "pod-a", "pod-b"), True, "on dial 3"),
        (("pod-a",) * 10, False, "never on two pods in 10 dials"),
    ],
    ids=["at once", "after two redials", "never"],
)
def test_expected_fail_two_clients_on_one_pod_prove_nothing(
    where: tuple[str, ...], held: bool, said: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair = Moving("box-one", "pod-a"), Moving("box-two", *where)

    def holders(_kube: list[str]) -> dict[str, str]:
        one, two = (box.where[0] for box in pair)
        return pods.held_on(PEERS.format(one=one, two=two))

    monkeypatch.setattr(pods, "holders", holders)
    # Each pod hands out OpenVPN addresses of its own so both hold one here.
    assert pair[0].address() == pair[1].address()
    verdict, detail = pods.apart(KUBE, TUNNEL, pair)
    assert verdict is held
    assert said in detail


@pytest.mark.parametrize(
    ("breaks", "held"),
    [(None, True), ("deploy repo", True), ("last write", False)],
)
def test_the_revoked_leave_the_secret_and_the_run_ends_with_no_client_valid(
    breaks: str | None, held: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    revoked: list[str] = []

    def in_pod(_kube: list[str], _pod: str, *argv: str) -> str:
        if argv[0] == "revoke-client":
            revoked.append(argv[1])
        if argv[:1] == ("wg",):
            return ALLOWED
        return {
            pods.ALLOCATIONS: ALLOCATIONS,
            pods.IDENTITY[pods.CRL]: f"CRL {revoked}",
        }.get(argv[-1], "")

    written, changed = [], {}
    monkeypatch.setattr(steps, "in_pod", in_pod)
    monkeypatch.setattr(steps, "issue_client", lambda *_: "a client file")
    monkeypatch.setattr(run.hub, "sweep", lambda _run_id: None)
    monkeypatch.setattr(run.Suite, "nudge", lambda _self: None)

    def write_secret(_kube: list[str], files: dict[str, str]) -> None:
        if written and breaks == "last write":
            raise steps.SuiteError("the shared identity: refused")
        written.append(files)

    def change(path: str, text: str, _why: str) -> None:
        if breaks == "deploy repo":
            raise DeployRepoError("refused")
        changed[path] = text

    monkeypatch.setattr(pods, "write_secret", write_secret)
    args = types.SimpleNamespace(
        kubectl=" ".join(KUBE), allow=[SENDER], keep=False, tunnel_pods=2
    )
    repo = types.SimpleNamespace(
        original=lambda _path: None, change=change, restore=lambda: (True, ["restored"])
    )
    suite = run.Suite(args, repo, None)
    suite.pod, suite.clients = "dfe-culvert-0", ["wireguard-b"]
    names = {
        "gone-a": hub.WIREGUARD,
        "kept-c": hub.WIREGUARD,
        "vpn-a": hub.OPENVPN,
        "vpn-c": hub.OPENVPN,
    }

    if breaks == "deploy repo":
        with pytest.raises(DeployRepoError):
            suite.share(names)
    else:
        _, after = suite.share(names)
        assert after[pods.CRL] == "CRL ['gone-a', 'vpn-a']"
        assert "KEYA=" not in after[pods.PEERS]
        assert "KEYC=" in after[pods.PEERS]
        assert _yaml(changed[overlay.TUNNEL])["keda"]["enabled"] is True
    (before,) = written
    assert before[pods.CRL] == "CRL []"
    assert "KEYA=" in before[pods.PEERS]

    suite.close()
    # The one pod's claim outlives it where the namespace does.
    assert sorted(revoked) == sorted([*names, "wireguard-b"])
    failed = [one.slug for one in suite.results if one.status != "done"]
    assert failed == ([] if held else ["clients"])
    if held:
        last = written[-1]
        assert last[pods.CRL] == f"CRL {revoked}"
        assert not [peer for peer in names if peer in last[pods.PEERS]]
        # culvert keeps its last good list over an empty file.
        assert last[pods.PEERS].startswith("#")


def test_a_client_that_was_never_shared_is_revoked_on_its_own_pod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revoked: list[str] = []

    def issue(_kube: list[str], _pod: str, name: str, _protocol: str) -> str:
        if name == "second":
            raise steps.SuiteError("generate-client: refused")
        return "a client file"

    monkeypatch.setattr(steps, "issue_client", issue)
    monkeypatch.setattr(steps, "in_pod", lambda *argv: revoked.append(argv[-1]) or "")
    monkeypatch.setattr(run.hub, "sweep", lambda _run_id: None)
    monkeypatch.setattr(run.Suite, "nudge", lambda _self: None)
    args = types.SimpleNamespace(kubectl="kubectl", keep=False, tunnel_pods=2)
    repo = types.SimpleNamespace(restore=lambda: (True, ["restored"]))
    suite = run.Suite(args, repo, None)
    with pytest.raises(steps.SuiteError, match="refused"):
        suite.share({"first": hub.OPENVPN, "second": hub.OPENVPN})
    suite.close()
    assert "first" in revoked


def test_expected_fail_a_deployments_own_tunnel_keeps_its_identity() -> None:
    suite = object.__new__(run.Suite)
    suite.args = types.SimpleNamespace(tunnel_pods=2)
    suite.repo = types.SimpleNamespace(original=lambda _path: "pki: {mode: external}\n")
    with pytest.raises(steps.SuiteError, match="this deployment's own tunnel"):
        suite.prove()


@pytest.mark.parametrize(
    ("suite", "count", "refused"),
    [("edgestream", 2, False), ("all", 1, False), ("all", 2, True), (None, 2, True)],
)
def test_several_pods_need_the_edgestream_suite(
    suite: str | None, count: int, refused: bool
) -> None:
    assert bool(dfeops.tunnel_pods_problem(suite, count)) is refused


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
    # On a host with no dfe-engine checkout, which every other suite needs.
    monkeypatch.setattr(dfeops, "_sibling_repo", lambda _name, _variable: None)
    parser = dfeops.build_parser()
    args = parser.parse_args(["acceptance", "--suite", "edgestream"])
    assert dfeops.cmd_acceptance(args) == 1
    assert "edgestream suite cannot run" in capsys.readouterr().err
    args = parser.parse_args(["acceptance", "--suite", "source"])
    assert dfeops.cmd_acceptance(args) == 2
    assert "set DFE_ENGINE_REPO" in capsys.readouterr().err
