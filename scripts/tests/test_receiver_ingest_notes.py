#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_receiver_ingest_notes.py
#  Purpose:      Pin the dfe-extras NOTES warning for a receiver that takes
#                plaintext ingest on its own load balancer.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The receiver's ingest NOTES, as dfe-extras prints them.

On `door: loadbalancer` the receiver gets its own load balancer, which passes TCP
through to the receiver's HTTP listener. With `server.tls` off that listener takes
plain HTTP, so the NOTES warn and name the two remedies: `door: gateway`, or
`server.tls`. The chart sees the receiver's config only through the `config` and
`configOverrides` values.

    python3 -m pytest scripts/tests/test_receiver_ingest_notes.py -q

Needs `helm` on PATH. `helm template` never prints NOTES, so this is a client dry run.
"""

import subprocess

import pytest

from _charts import chart_dir

PLAINTEXT = "WARNING: ingest is plaintext."
EVERY_ADDRESS = "which admits every"
CLOSED = "INGEST CLOSED"

SENDERS = ("exposure.groups.ingest.allow={198.51.100.0/24}",)
EVERYONE = ("exposure.groups.ingest.allow={0.0.0.0/0}",)
LOADBALANCER = ("exposure.groups.ingest.door=loadbalancer",)
TWO_DOORS = ("exposure.groups.ingest.door={tunnel,loadbalancer}",)
TLS_ON = ("config.server.tls.enabled=true",)


def notes(*sets: str, chart: str = "dfe-receiver") -> str:
    """The NOTES a dry-run install of dfe-extras prints for one component."""
    cmd = [
        "helm",
        "install",
        "dfe-extras",
        str(chart_dir("dfe-extras")),
        "--dry-run=client",
        "--kubeconfig",
        "/dev/null",
        "--set",
        f"chartName={chart}",
        "--set",
        "exposure.groups.ingest.enabled=true",
    ]
    for s in sets:
        cmd += ["--set", s]
    out = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.partition("\nNOTES:\n")[2]


@pytest.mark.parametrize(
    ("sets", "plaintext", "also"),
    [
        pytest.param(
            (*LOADBALANCER, *SENDERS), True, "refuses every other", id="listed"
        ),
        pytest.param(
            (*LOADBALANCER, *EVERYONE), True, EVERY_ADDRESS, id="every-address"
        ),
        pytest.param(
            (*LOADBALANCER, *SENDERS, *TLS_ON),
            False,
            "refuses every other",
            id="tls-in-config",
        ),
        pytest.param(
            (*LOADBALANCER, *SENDERS, "configOverrides.server.tls.enabled=true"),
            False,
            "refuses every other",
            id="tls-in-overrides",
        ),
        pytest.param(
            (*LOADBALANCER, *SENDERS, "config.server.tls.enabled=false"),
            True,
            "refuses every other",
            id="tls-disabled",
        ),
        pytest.param(LOADBALANCER, False, CLOSED, id="closed-no-load-balancer"),
        pytest.param(
            ("exposure.groups.ingest.door=gateway", *SENDERS), False, "", id="gateway"
        ),
        pytest.param(
            ("exposure.groups.ingest.door=tunnel", *SENDERS), False, "", id="tunnel"
        ),
        pytest.param(
            (*TWO_DOORS, *SENDERS), True, "refuses every other", id="two-doors"
        ),
        pytest.param(
            TWO_DOORS, False, f"{CLOSED} on the load balancer.", id="two-doors-closed"
        ),
    ],
)
def test_the_notes_warn_of_plaintext_ingest_where_the_load_balancer_renders(
    sets: tuple[str, ...], plaintext: bool, also: str
) -> None:
    text = notes(*sets)
    assert (PLAINTEXT in text) is plaintext, text
    assert also in text, text


def test_the_warning_names_both_remedies() -> None:
    text = notes(*LOADBALANCER, *SENDERS)
    assert "door: gateway" in text, text
    assert "server.tls" in text, text


def test_another_component_prints_no_receiver_notes() -> None:
    assert notes(*LOADBALANCER, *SENDERS, chart="dfe-loader").strip() == ""
