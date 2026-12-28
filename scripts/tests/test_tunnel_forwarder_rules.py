#  Project:      dfe-infra
#  File:         scripts/tests/test_tunnel_forwarder_rules.py
#  Purpose:      Run the AWS tunnel forwarder's rules script against stand-in tools
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""The rules the AWS tunnel forwarder loads, for the node lists EC2 can answer with."""

import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

TEMPLATES = (
    Path(__file__).resolve().parents[2]
    / "terraform"
    / "modules"
    / "edge"
    / "aws"
    / "templates"
)
RULES = TEMPLATES / "forwarder-rules.sh"
VPC = "192.0.2.0/24"
LISTENERS = {"51820": "31820", "1194": "31194"}
FORWARDING = "sysctl -qw net.ipv4.ip_forward=1"

# Each stand-in logs its arguments. iptables -S answers with the rules a last run left.
TOOLS = {
    "aws": 'printf "%b" "$NODES"; exit "$AWS_RC"',
    "iptables": 'case " $* " in *" -S "*) printf "%b" "$HELD" ;; *" -C "*) exit 1 ;; esac',
    "iptables-restore": 'cat >> "$LOG"; exit "$RESTORE_RC"',
    "conntrack": ":",
    "logger": ":",
    "sysctl": ":",
}


def run(
    tmp_path: Path, nodes: str, held: str = "", aws_rc: int = 0, restore_rc: int = 0
) -> tuple[int, list[str]]:
    """Run the script with EC2 answering *nodes* and return its exit code and what the tools were given."""
    log = tmp_path / "log"
    for name, body in TOOLS.items():
        tool = tmp_path / name
        tool.write_text(
            f'#!/bin/bash\necho "{name} $*" >> "$LOG"\n{body}\n', encoding="utf-8"
        )
        tool.chmod(0o755)
    done = subprocess.run(
        ["bash", str(RULES)],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "LOG": str(log),
            "NODES": nodes,
            "HELD": held,
            "AWS_RC": str(aws_rc),
            "RESTORE_RC": str(restore_rc),
            "REGION": "ap-southeast-2",
            "CLUSTER_NAME": "dfe",
            "VPC_ID": "vpc-1",
            "VPC_CIDR": VPC,
            "PORT_MAP": " ".join(f"{a}:{b}" for a, b in LISTENERS.items()),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return done.returncode, log.read_text(encoding="utf-8").splitlines()


def dnat(lines: Sequence[str]) -> list[tuple[str, ...]]:
    """The DNAT rules as (listen port, share, target)."""
    rule = re.compile(
        r"-A DFE_TUNNEL -p udp --dport (\d+) .*--probability (\S+) -j DNAT --to-destination (\S+)"
    )
    return [found.groups() for line in lines if (found := rule.fullmatch(line))]


@pytest.mark.parametrize("name", ["forwarder-rules.sh", "forwarder.sh.tftpl"])
def test_each_script_parses_and_leaves_no_doubled_dollar(name: str) -> None:
    """OpenTofu unescapes `$${` in a template alone and bash reads `$$` as its process id."""
    text = (TEMPLATES / name).read_text(encoding="utf-8")
    assert not re.search(r"\$\$(?!\{)" if name.endswith(".tftpl") else r"\$\$", text)
    done = subprocess.run(
        ["bash", "-n"],
        input=text,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert done.returncode == 0


@pytest.mark.parametrize(
    ("answer", "shares"),
    [
        pytest.param("192.0.2.11\\n", {"192.0.2.11": "1.000000"}, id="one node"),
        pytest.param(
            "192.0.2.13\\t192.0.2.11\\n192.0.2.12\\n",
            {
                "192.0.2.11": "0.333333",
                "192.0.2.12": "0.500000",
                "192.0.2.13": "1.000000",
            },
            id="three nodes",
        ),
    ],
)
def test_every_listener_is_shared_evenly_over_the_running_nodes(
    tmp_path: Path, answer: str, shares: dict[str, str]
) -> None:
    rc, lines = run(tmp_path, answer)
    assert rc == 0
    assert dnat(lines) == [
        (listen, share, f"{ip}:{node_port}")
        for listen, node_port in LISTENERS.items()
        for ip, share in shares.items()
    ]


@pytest.mark.parametrize(
    ("answer", "aws_rc", "want"),
    [
        pytest.param("", 0, 0, id="no node"),
        pytest.param("None\\n", 0, 0, id="a node with no address"),
        pytest.param("", 254, 254, id="EC2 refuses"),
    ],
)
def test_the_rest_of_the_rules_load_before_a_node_is_known(
    tmp_path: Path, answer: str, aws_rc: int, want: int
) -> None:
    """A listener with no node drops what reaches it and the nodes a last run found stay."""
    rc, lines = run(tmp_path, answer, aws_rc=aws_rc)
    assert rc == want
    assert ":DFE_TUNNEL - [0:0]" not in lines
    to_node = [f"-p udp -d {VPC} --dport {port}" for port in LISTENERS.values()]
    # In order: the last rule drops what the ones before it did not take.
    for chain, rules in (
        ("DFE_TUNNEL_IN", [f"-p udp --dport {port} -j DROP" for port in LISTENERS]),
        (
            "DFE_TUNNEL_FWD",
            [
                "-m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT",
                *(f"{rule} -j ACCEPT" for rule in to_node),
                "-j DROP",
            ],
        ),
        ("DFE_TUNNEL_POST", [f"{rule} -j MASQUERADE" for rule in to_node]),
    ):
        loaded = [line for line in lines if line.startswith(f"-A {chain} ")]
        assert loaded == [f"-A {chain} {rule}" for rule in rules]
    for table, chain, ours in (
        ("filter", "INPUT", "DFE_TUNNEL_IN"),
        ("filter", "FORWARD", "DFE_TUNNEL_FWD"),
        ("nat", "PREROUTING", "DFE_TUNNEL"),
        ("nat", "POSTROUTING", "DFE_TUNNEL_POST"),
    ):
        assert f"iptables -t {table} -I {chain} 1 -j {ours}" in lines
    # A packet that meets tracking before the drop pins its client to no node.
    drop = lines.index("iptables -t filter -I INPUT 1 -j DFE_TUNNEL_IN")
    assert drop < lines.index("iptables-restore --noflush")
    fence = lines.index("iptables -t filter -I FORWARD 1 -j DFE_TUNNEL_FWD")
    assert fence < lines.index(FORWARDING), "it forwards before the drop is in"


def test_expected_fail_a_host_whose_rules_did_not_load_forwards_nothing(
    tmp_path: Path,
) -> None:
    rc, lines = run(tmp_path, "192.0.2.11\\n", restore_rc=1)
    assert rc == 1
    assert FORWARDING not in lines


def test_clients_of_a_node_that_has_gone_are_let_go(tmp_path: Path) -> None:
    held = "".join(
        f"-A DFE_TUNNEL -p udp -j DNAT --to-destination 192.0.2.{host}:31820\\n"
        for host in (11, 12)
    )
    _, lines = run(tmp_path, "192.0.2.12\\n192.0.2.13\\n", held=held)
    assert [line for line in lines if line.startswith("conntrack")] == [
        "conntrack -D -p udp --reply-src 192.0.2.11"
    ]


def test_real_iptables_takes_the_rules_twice(tmp_path: Path) -> None:
    """Each run is in a network namespace of its own so this host's rules are never touched."""
    # GitHub's runner refuses an unprivileged namespace and gives its user sudo.
    apart = (
        ["sudo", "-n", "unshare", "-n"] if "CI" in os.environ else ["unshare", "-rn"]
    )
    usable = (
        shutil.which(apart[0]) is not None
        and subprocess.run(
            [*apart, "iptables", "-S"], capture_output=True, check=False, timeout=60
        ).returncode
        == 0
    )
    if not usable and "CI" not in os.environ:
        pytest.skip("no unprivileged network namespace with iptables on this host")
    for name, body in {
        "aws": "echo 192.0.2.11 192.0.2.12",
        "conntrack": ":",
        "logger": ":",
    }.items():
        tool = tmp_path / name
        tool.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        tool.chmod(0o755)
    ports = " ".join(f"{listen}:{node}" for listen, node in LISTENERS.items())
    done = subprocess.run(
        [
            *apart,
            "env",
            f"PATH={tmp_path}:/usr/sbin:/usr/bin:/sbin:/bin",
            *("REGION=ap-southeast-2", "CLUSTER_NAME=dfe", "VPC_ID=vpc-1"),
            *(f"VPC_CIDR={VPC}", f"PORT_MAP={ports}"),
            *("bash", "-ec", 'bash "$1" && bash "$1" && iptables-save', "-", RULES),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    loaded = done.stdout.splitlines()
    assert sum("--to-destination" in rule for rule in loaded) == 2 * len(LISTENERS)
    for jump in (
        "-A INPUT -j DFE_TUNNEL_IN",
        "-A FORWARD -j DFE_TUNNEL_FWD",
        "-A PREROUTING -j DFE_TUNNEL",
        "-A POSTROUTING -j DFE_TUNNEL_POST",
    ):
        assert loaded.count(jump) == 1, done.stdout
