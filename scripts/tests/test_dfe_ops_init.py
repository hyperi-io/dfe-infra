#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_dfe_ops_init.py
#  Purpose:      Guard `dfe-ops init` -- the wizard writes a dial render_dial.py
#                actually accepts, every non-trivial answer is validated by
#                CALLING the renderer's own functions rather than a second
#                copy of their rules, the OIDC and overwrite refusals hold,
#                and a bad answer re-asks interactively but refuses outright
#                through --answers.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for scripts/dfe_ops_init.py.

    python3 -m pytest scripts/tests/test_dfe_ops_init.py -q

Two levels: whitebox calls into dfe_ops_init's own functions (the fast,
focused majority), and a handful of real subprocess calls into
render_dial.py / resolve_sizing.py so "the dial render_dial.py accepts" is
proven against the actual renderer, not a mocked one.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO_ROOT / "scripts"

sys.path.insert(0, str(SCRIPTS))
import dfe_ops_init as wiz  # noqa: E402
import propagate_stack_pin as propagate  # noqa: E402

FIXTURES = SCRIPTS / "tests" / "fixtures" / "sizing"

ONPREM_ANSWERS = {
    "name": "dfe-test",
    "target": "on-prem",
    "existing_cluster_ref": "rke2-onprem",
    "existing_namespace": "dfe",
    "profile": "single",
    "ingest_gb_per_day": "",
    "focus": "economy",
    "kafka_provider": "strimzi",
    "ui_dfe_ui": "n",
    "ui_kafbat": "n",
    "ui_cruise_control": "n",
    "ui_hyperdx": "n",
    "ui_argocd": "n",
    "ui_links": "n",
    "lifecycle": "ephemeral",
    "az_count": "3",
    "toolbox_pod_enabled": "n",
}

AWS_MSK_ANSWERS = {
    "name": "dfe-test-aws",
    "target": "aws",
    "aws_account": "123456789012",
    "aws_region": "us-west-2",
    "aws_cidr": "10.42.0.0/16",
    "profile": "single",
    "ingest_gb_per_day": "500",
    "focus": "economy",
    "kafka_provider": "msk",
    "ui_dfe_ui": "y",
    "ui_kafbat": "n",
    "ui_cruise_control": "n",
    "ui_hyperdx": "n",
    "ui_argocd": "n",
    "ui_links": "n",
    "oidc_confirmed": "y",
    "public_zone": "dfe.example.com",
    "telemetry_sink": "otel",
    "lifecycle": "ephemeral",
    "az_count": "3",
    "toolbox_pod_enabled": "n",
    "toolbox_aws_enabled": "n",
}


def _fill_estate_fields(text: str) -> str:
    """What a thin caller (or an operator by hand) fills in after the wizard --
    deployment.example.yaml ships these blank on purpose, so a test proving
    `render_dial.py --tofu` accepts the dial supplies them the same way."""
    text = text.replace(
        'repo_url: ""', 'repo_url: "https://example.invalid/deploy.git"'
    )
    text = text.replace('bucket: ""', 'bucket: "dfe-test-state-bucket"')
    text = text.replace('region: ""\n', "region: us-west-2\n", 1)  # state.region only
    return text


# ---------------------------------------------------------------------------
# End-to-end: the full flow through --answers, producing a dial the real
# renderer accepts.
# ---------------------------------------------------------------------------


def test_onprem_strimzi_answers_produce_a_dial_render_dial_accepts(
    tmp_path: Path,
) -> None:
    io = wiz.WizardIO(answers=dict(ONPREM_ANSWERS))
    answers = wiz.run_wizard(io)
    text = wiz.build_dial_text(answers)
    assert "\nsecrets:\n  backend: openbao\n" in text

    dial_path = tmp_path / "deployment.yaml"
    dial_path.write_text(text, encoding="utf-8")
    env_path = tmp_path / "bootstrap.env"

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "render_dial.py"),
            "--dial",
            str(dial_path),
            "--out",
            str(env_path),
        ],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert env_path.is_file()
    env_text = env_path.read_text(encoding="utf-8")
    assert 'DFE_KUBE_CONTEXT="rke2-onprem"' in env_text
    assert 'DFE_NAMESPACE="dfe"' in env_text


def test_the_wizards_otel_block_renders_off_with_no_deprecation(tmp_path: Path) -> None:
    """The wizard writes the edge block the example ships, so neither may lag the other."""
    for answers in (ONPREM_ANSWERS, AWS_MSK_ANSWERS):
        text = wiz.build_dial_text(wiz.run_wizard(wiz.WizardIO(answers=dict(answers))))
        dial_path = tmp_path / "deployment.yaml"
        dial_path.write_text(text, encoding="utf-8")
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "render_dial.py"),
                "--dial",
                str(dial_path),
                "--out",
                str(tmp_path / "bootstrap.env"),
            ],
            capture_output=True,
            text=True,
        )
        target = answers["target"]
        assert result.returncode == 0, (target, result.stderr)
        assert "render_dial: deprecated" not in result.stderr, (target, result.stderr)
        assert "(edge.ingest.otel.enabled): off" in result.stderr, (
            target,
            result.stderr,
        )


@pytest.mark.parametrize(
    ("answers", "door"),
    [(ONPREM_ANSWERS, "gateway"), (AWS_MSK_ANSWERS, "loadbalancer")],
    ids=["onprem", "aws"],
)
def test_the_wizard_writes_the_ingest_door_its_target_defaults_to(
    answers: dict, door: str, tmp_path: Path
) -> None:
    """The cloud overlays decide the same doors, so the dial must not report another."""
    text = wiz.build_dial_text(wiz.run_wizard(wiz.WizardIO(answers=dict(answers))))
    assert "      mode: vpn" not in text, text
    assert "      mode: internal" not in text, text
    dial_path = tmp_path / "deployment.yaml"
    dial_path.write_text(text, encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "render_dial.py"),
            "--dial",
            str(dial_path),
            "--out",
            str(tmp_path / "bootstrap.env"),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (
        f"(edge.groups.ingest, pasted as exposure.groups.ingest): {door}"
        in result.stderr
    ), result.stderr


def test_aws_msk_answers_produce_a_tofu_dial_once_estate_fields_are_filled(
    tmp_path: Path,
) -> None:
    io = wiz.WizardIO(answers=dict(AWS_MSK_ANSWERS, parent_zone_id="Z0PARENT"))
    answers = wiz.run_wizard(io)
    text = wiz.build_dial_text(answers)

    dial_path = tmp_path / "deployment.yaml"
    dial_path.write_text(text, encoding="utf-8")
    tfvars_path = tmp_path / "dial.auto.tfvars.json"

    # Before estate fields are supplied, the renderer refuses by NAME on the
    # one field the wizard deliberately leaves blank -- never a surprise.
    refused = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "render_dial.py"),
            "--dial",
            str(dial_path),
            "--tofu",
            "--out",
            str(tfvars_path),
        ],
        capture_output=True,
        text=True,
    )
    assert refused.returncode == 1
    assert "k8s.repo_url" in refused.stderr

    dial_path.write_text(_fill_estate_fields(text), encoding="utf-8")
    accepted = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "render_dial.py"),
            "--dial",
            str(dial_path),
            "--tofu",
            "--out",
            str(tfvars_path),
        ],
        capture_output=True,
        text=True,
    )
    assert accepted.returncode == 0, accepted.stderr
    tfvars = json.loads(tfvars_path.read_text(encoding="utf-8"))
    assert tfvars["kafka"]["provider"] == "msk"
    msk = tfvars["kafka"]["msk"]
    assert msk["broker_count"] == 3
    assert msk["num_partitions"] == 12
    assert msk["autoscaling"]["max_brokers"] is None
    assert msk["autoscaling"]["per_broker_capacity_mb_s"] is None
    assert tfvars["network"]["az_count"] == 3
    # The AWS root accepts only aws-sm (terraform/environments/aws/variables.tf, var.secrets).
    assert tfvars["secrets"]["backend"] == "aws-sm"
    assert tfvars["dns"]["public_zone"] == "dfe.example.com"
    assert tfvars["dns"]["parent_zone_id"] == "Z0PARENT"


@pytest.mark.parametrize(
    ("answers", "kafka", "clickhouse"),
    [
        ({}, ("standard", "MSK-TLSv1.3-Only-2026"), ("in_cluster", "")),
        ({"msk_broker_type": "express"}, ("express", None), ("in_cluster", "")),
        (
            {"clickhouse_mode": "external", "clickhouse_host": "ch.example.com"},
            ("standard", "MSK-TLSv1.3-Only-2026"),
            ("external", "ch.example.com"),
        ),
    ],
    ids=["defaults", "msk-express", "external-clickhouse"],
)
def test_the_managed_choices_reach_the_tofu_root(
    tmp_path: Path, answers: dict, kafka: tuple, clickhouse: tuple
) -> None:
    given = {**AWS_MSK_ANSWERS, "parent_zone_id": "Z0PARENT", **answers}
    text = wiz.build_dial_text(wiz.run_wizard(wiz.WizardIO(answers=given)))
    dial = tmp_path / "deployment.yaml"
    dial.write_text(_fill_estate_fields(text), encoding="utf-8")
    out = tmp_path / "dial.auto.tfvars.json"
    render = [sys.executable, str(SCRIPTS / "render_dial.py"), "--dial", str(dial)]
    done = subprocess.run(
        [*render, "--tofu", "--out", str(out)], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    tfvars = json.loads(out.read_text(encoding="utf-8"))
    msk = tfvars["kafka"]["msk"]
    assert (msk["broker_type"], msk["tls_security_policy"]) == kafka
    got = (tfvars["clickhouse"]["mode"], tfvars["endpoints"]["clickhouse_host"])
    assert got == clickhouse


@pytest.mark.parametrize(
    ("changes", "message", "code"),
    [
        ({"name": "qa"}, "name must be 3 to 58", 2),
        ({"name": "logs_eu"}, "name must be 3 to 58", 2),
        ({"kafka_provider": "msk-standard"}, "kafka provider must be one of", 2),
        ({"kafka_provider": "msk-express"}, "kafka provider must be one of", 2),
        ({"az_count": "4"}, "MSK Standard takes 2-3 zones, got 4", 2),
        (
            {"msk_broker_type": "express", "az_count": "2"},
            "MSK Express takes 3 zones, got 2",
            2,
        ),
        (
            {"clickhouse_mode": "external", "clickhouse_host": "ch.db.svc"},
            "outside the cluster",
            2,
        ),
        (
            {
                "kafka_provider": "strimzi",
                "override.kafka-broker.disk_gb": "bad",
            },
            "'bad' is not a number",
            1,
        ),
    ],
)
def test_an_answer_the_deploy_would_refuse_writes_no_dial(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    changes: dict[str, str],
    message: str,
    code: int,
) -> None:
    answers_file = tmp_path / "answers.env"
    answers_file.write_text(_answers_as_file({**AWS_MSK_ANSWERS, **changes}))
    dial = tmp_path / "deployment.yaml"

    assert wiz.cmd_init(_args(out=str(dial), answers=str(answers_file))) == code

    assert message in capsys.readouterr().err
    assert not dial.exists()


@pytest.mark.parametrize("module", ["msk", "confluent-cloud", "redpanda-cloud"])
def test_every_name_the_wizard_takes_passes_the_kafka_module(module: str) -> None:
    variables = REPO_ROOT / "terraform/modules/managed-kafka" / module / "variables.tf"
    block = variables.read_text().split('variable "name"', 1)[1]
    rule = re.search(r'regex\("([^"]+)"', block).group(1)
    for name in ("dfe", "a" * 58, "logs-eu", "0-9"):
        assert wiz.DEPLOYMENT_NAME.fullmatch(name)
        assert re.search(rule, name), (module, name)


@pytest.mark.parametrize("profile", ["slim", "single"])
def test_a_fixed_tier_is_not_asked_for_a_clickhouse_machine(profile: str) -> None:
    given = {"profile": profile, "clickhouse_instance_override": "r9gd.4xlarge"}
    io = wiz.WizardIO(answers={**AWS_MSK_ANSWERS, **given})
    assert "instance_type" not in wiz.build_dial_text(wiz.run_wizard(io))
    assert "clickhouse_instance_override" in io.ignored()


@pytest.mark.parametrize("provider", ["msk", "confluent-cloud", "redpanda-cloud"])
def test_a_managed_kafka_is_refused_on_prem(provider: str) -> None:
    io = wiz.WizardIO(answers={"kafka_provider": provider})
    with pytest.raises(wiz.InitError, match=f"{provider} is a managed Kafka"):
        wiz.step_kafka(io, wiz.Answers(target="local", profile="scale"))


def test_an_external_clickhouse_host_with_a_scheme_is_refused() -> None:
    given = {
        "clickhouse_mode": "external",
        "clickhouse_host": "https://ch.example.com",
    }
    with pytest.raises(wiz.InitError, match="bare host name"):
        wiz.step_clickhouse_mode(wiz.WizardIO(answers=given), wiz.Answers(target="aws"))


@pytest.mark.parametrize(
    ("profile", "ingest", "told"),
    [("single", "500", True), ("scale", "500", False), ("single", "", False)],
)
def test_a_tier_that_sizes_no_volume_says_so(
    profile: str, ingest: str, told: bool
) -> None:
    io, _, messages = _scripted([profile, ingest, ""])
    wiz.step_tier(io, wiz.Answers())
    assert any("aren't sized from the estimate" in m for m in messages) is told


# ---------------------------------------------------------------------------
# The OIDC refusal
# ---------------------------------------------------------------------------


def test_public_ui_without_oidc_confirmation_refuses() -> None:
    answers = dict(ONPREM_ANSWERS)
    answers["ui_dfe_ui"] = "y"  # public, and oidc_confirmed left unset (default false)
    io = wiz.WizardIO(answers=answers)

    with pytest.raises(wiz.InitError, match="OIDC"):
        wiz.run_wizard(io)


def test_no_public_ui_needs_no_oidc_confirmation() -> None:
    io = wiz.WizardIO(answers=dict(ONPREM_ANSWERS))  # every ui_* flag is "n"
    answers = wiz.run_wizard(io)
    assert not any(answers.ui_public.values())


# ---------------------------------------------------------------------------
# The overwrite refusal
# ---------------------------------------------------------------------------


def test_cmd_init_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    out = tmp_path / "deployment.yaml"
    out.write_text("# pre-existing\n", encoding="utf-8")
    answers_file = tmp_path / "answers.env"
    answers_file.write_text(_answers_as_file(ONPREM_ANSWERS), encoding="utf-8")

    rc = wiz.cmd_init(_args(out=str(out), answers=str(answers_file)))

    assert rc == 2
    assert out.read_text(encoding="utf-8") == "# pre-existing\n"  # untouched


def test_cmd_init_overwrites_with_force(tmp_path: Path) -> None:
    out = tmp_path / "deployment.yaml"
    out.write_text("# pre-existing\n", encoding="utf-8")
    answers_file = tmp_path / "answers.env"
    answers_file.write_text(_answers_as_file(ONPREM_ANSWERS), encoding="utf-8")

    rc = wiz.cmd_init(_args(out=str(out), answers=str(answers_file), force=True))

    assert rc == 0
    assert "platform: k8s" in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# --dry-run writes nothing
# ---------------------------------------------------------------------------


def test_dry_run_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    out = tmp_path / "deployment.yaml"
    answers_file = tmp_path / "answers.env"
    answers_file.write_text(_answers_as_file(ONPREM_ANSWERS), encoding="utf-8")

    rc = wiz.cmd_init(_args(out=str(out), answers=str(answers_file), dry_run=True))

    assert rc == 0
    assert not out.exists()
    assert "platform: k8s" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# An invalid answer re-asks interactively, and refuses outright non-interactively
# ---------------------------------------------------------------------------


def test_invalid_kafka_provider_is_reasked_interactively() -> None:
    answers = wiz.Answers(target="on-prem")
    # strimzi asks for the metadata quorum and nothing else, and the blank
    # third answer takes that question's default -- the re-ask itself is what
    # this test proves.
    responses = iter(["bogus-provider", "strimzi", ""])
    messages: list[str] = []
    io = wiz.WizardIO(
        read_line=lambda _prompt: next(responses), write_out=messages.append
    )

    wiz.step_kafka(io, answers)

    assert answers.kafka_provider == "strimzi"
    assert any("bogus-provider" in m for m in messages)


def test_invalid_kafka_provider_refuses_immediately_through_answers() -> None:
    io = wiz.WizardIO(answers={"kafka_provider": "not-a-real-provider"})
    answers = wiz.Answers(target="on-prem")

    with pytest.raises(wiz.InitError, match="not-a-real-provider"):
        wiz.step_kafka(io, answers)


# ---------------------------------------------------------------------------
# kafka.controller_pool -- asked for an in-cluster broker only, and written
# into the dial the resolver reads it from.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"kafka_provider": "strimzi"}, "separate"),
        ({"kafka_provider": "redpanda"}, "combined"),
        ({"kafka_provider": "redpanda", "controller_pool": "separate"}, "combined"),
        ({"kafka_provider": "strimzi", "controller_pool": "combined"}, "combined"),
        # Medium runs one combined broker whatever the answer.
        ({"profile": "single", "controller_pool": "separate"}, "combined"),
    ],
)
def test_the_quorum_answer_reaches_the_dial(
    overrides: dict[str, str], expected: str
) -> None:
    """Strimzi defaults to its own controllers, and the operator's answer wins."""
    io = wiz.WizardIO(answers={**ONPREM_ANSWERS, "profile": "scale", **overrides})
    answers = wiz.run_wizard(io)
    assert f"controller_pool: {expected}" in wiz.build_dial_text(answers)


def test_a_managed_broker_is_never_asked_where_its_quorum_runs() -> None:
    """MSK, Confluent Cloud and Redpanda Cloud each run a quorum of their own,
    so the dial carries no answer for one DFE does not place."""
    io = wiz.WizardIO(answers=dict(AWS_MSK_ANSWERS))
    answers = wiz.run_wizard(io)
    assert "controller_pool" not in wiz.build_dial_text(answers)


def test_an_invalid_quorum_refuses_immediately_through_answers() -> None:
    io = wiz.WizardIO(
        answers={"kafka_provider": "strimzi", "controller_pool": "dedicated"}
    )
    answers = wiz.Answers(target="on-prem", profile="scale")

    with pytest.raises(wiz.InitError, match="dedicated"):
        wiz.step_kafka(io, answers)


# ---------------------------------------------------------------------------
# Validator reuse -- the wizard calls the renderer's own functions
# ---------------------------------------------------------------------------


def _scripted(responses: list[str]) -> tuple[wiz.WizardIO, list[str], list[str]]:
    """An interactive IO fed `responses` in order, recording prompts and messages."""
    feed = iter(responses)
    prompts: list[str] = []
    messages: list[str] = []

    def _read(prompt: str) -> str:
        prompts.append(prompt)
        return next(feed)

    return wiz.WizardIO(read_line=_read, write_out=messages.append), prompts, messages


@pytest.mark.parametrize("target", ["on-prem", "aws"])
def test_small_asks_nothing_about_kafka_and_builds_no_broker(target: str) -> None:
    """Small (slim) runs no broker, so a managed one would be built for nothing."""
    io, prompts, _ = _scripted([])
    answers = wiz.Answers(target=target, profile="slim")
    wiz.step_kafka(io, answers)
    assert prompts == []
    assert answers.kafka_provider not in wiz.render_dial.MANAGED_KAFKA_PROVIDERS


@pytest.mark.parametrize(
    ("step", "fields"),
    [
        (wiz.step_lifecycle, ("lifecycle", "az_count")),
        (wiz.step_clickhouse_storage, ("clickhouse_instance_override",)),
    ],
    ids=["lifecycle-and-az", "instance-override"],
)
def test_on_prem_is_not_asked_what_only_the_tofu_root_reads(step, fields) -> None:
    io, prompts, _ = _scripted([""] * 5)
    answers = wiz.Answers(target="on-prem")
    defaults = {name: getattr(answers, name) for name in fields}
    step(io, answers)
    assert not any(
        "az_count" in p or "Lifecycle" in p or "instance type" in p for p in prompts
    )
    assert {name: getattr(answers, name) for name in fields} == defaults


def test_every_default_taken_interactively_finishes_with_every_ui_private() -> None:
    """Enter at every prompt used to loop on the OIDC confirmation for ever."""
    io, prompts, messages = _scripted([""] * 40)
    answers = wiz.run_wizard(io)
    assert not any(answers.ui_public.values())
    assert sum("confirm OIDC" in p for p in prompts) == 1
    assert any("every UI stays private" in m for m in messages)
    # The allow-list, proxy ranges and public zone serve public UIs alone.
    assert not any("allow-list" in p or "Public DNS zone" in p for p in prompts)


def test_an_answers_key_no_question_reads_is_named() -> None:
    """A stale or misspelt key must not quietly change what an answers file means."""
    answers = {
        "target": "on-prem",
        "profile": "slim",
        "kafka_provider": "msk",
        "oidc_confirmed": "y",
        "bogus": "1",
    }
    io = wiz.WizardIO(answers=answers)
    wiz.run_wizard(io)
    assert io.ignored() == ["kafka_provider", "bogus"]


def test_confirming_oidc_interactively_keeps_the_public_ui() -> None:
    io, _, _ = _scripted(["", "n", "n", "n", "n", "n", "y", "", ""])
    answers = wiz.Answers()
    wiz.step_public_uis(io, answers)
    assert answers.ui_public["dfe_ui"] is True


def test_a_yes_no_prompt_shows_its_default_once() -> None:
    io, prompts, _ = _scripted([""])
    wiz.ask_bool(io, "toolbox_pod_enabled", "Enable the in-cluster toolbox pod", False)
    assert prompts == ["Enable the in-cluster toolbox pod [y/N]: "]


@pytest.mark.parametrize(("target", "tier"), sorted(wiz.DEFAULT_BROKER_TEXT))
def test_the_tier_list_names_the_broker_the_default_dial_builds(
    target: str, tier: str
) -> None:
    """AWS Medium defaults to MSK, so a tier line promising an in-cluster broker misleads."""
    provider = wiz._default_kafka_provider(target, tier)
    named = {"msk": "Amazon MSK", "confluent-cloud": "Confluent Cloud"}.get(provider)
    line = wiz._tier_line(target, tier)
    if named:
        assert named in line
    else:
        assert "MSK" not in line
        assert "Confluent" not in line


def test_az_count_uses_render_dial_validator() -> None:
    io = wiz.WizardIO(answers={"az_count": "7"})  # render_dial._az_count caps at 6
    answers = wiz.Answers(target="aws")
    with pytest.raises(wiz.InitError, match="between 2 and 6"):
        wiz.step_lifecycle(io, answers)


def test_telemetry_sink_uses_render_dial_validator() -> None:
    io = wiz.WizardIO(answers={"telemetry_sink": "splunk"})
    answers = wiz.Answers(target="aws")
    with pytest.raises(wiz.InitError, match="otel or cloudwatch"):
        wiz.step_telemetry(io, answers)


def test_a_trusted_proxy_range_of_every_address_is_refused_through_answers() -> None:
    answers = {
        "ui_allowed_cidrs": "198.51.100.0/24",
        "ui_trusted_proxy_cidrs": "192.0.2.0/25, ::/0",
        "ui_dfe_ui": "y",
        "oidc_confirmed": "y",
        "public_zone": "",
    }
    with pytest.raises(wiz.InitError, match="trusts every address"):
        wiz.step_public_uis(wiz.WizardIO(answers=answers), wiz.Answers())


def test_a_cdn_range_is_accepted_through_answers() -> None:
    answers = {
        "ui_allowed_cidrs": "198.51.100.0/24",
        "ui_trusted_proxy_cidrs": "192.0.2.0/25",
        "ui_dfe_ui": "y",
        "oidc_confirmed": "y",
        "public_zone": "",
    }
    collected = wiz.Answers()
    wiz.step_public_uis(wiz.WizardIO(answers=answers), collected)
    assert collected.ui_trusted_proxy_cidrs == "192.0.2.0/25"


def test_ingest_gb_per_day_uses_resolve_sizing_validator() -> None:
    io = wiz.WizardIO(answers={"ingest_gb_per_day": "not-a-number"})
    answers = wiz.Answers()
    with pytest.raises(wiz.InitError):
        wiz.step_tier(io, answers)


def test_ingest_gb_per_day_blank_means_no_estimate() -> None:
    io = wiz.WizardIO(
        answers={"profile": "single", "focus": "economy", "ingest_gb_per_day": ""}
    )
    answers = wiz.Answers()
    wiz.step_tier(io, answers)
    assert answers.ingest_gb_per_day == ""


# ---------------------------------------------------------------------------
# The default Kafka provider per tier/target
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "tier", "expected"),
    [
        ("on-prem", "slim", "strimzi"),
        ("on-prem", "scale", "strimzi"),
        ("aws", "slim", "strimzi"),
        ("aws", "single", "msk"),
        ("aws", "scale", "confluent-cloud"),
    ],
)
def test_default_kafka_provider(target: str, tier: str, expected: str) -> None:
    assert wiz._default_kafka_provider(target, tier) == expected


# ---------------------------------------------------------------------------
# Sizing overrides -- collected via --answers, validated through the SAME
# function resolve_sizing.py's own read_dial calls.
# ---------------------------------------------------------------------------


def test_overrides_from_answers_collects_dotted_keys() -> None:
    raw = {
        "override.kafka-broker.cpu": "16",
        "override.kafka-broker.memory": "64",
        "override.clickhouse.instance_type": "r9gd.4xlarge",
        "unrelated": "ignored",
    }
    collected = wiz._overrides_from_answers(raw)
    assert collected == {
        "kafka-broker": {"cpu": "16", "memory": "64"},
        "clickhouse": {"instance_type": "r9gd.4xlarge"},
    }


def test_step_overrides_refuses_an_unknown_workload() -> None:
    io = wiz.WizardIO(answers={"override.not-a-workload.cpu": "16"})
    answers = wiz.Answers()
    with pytest.raises(wiz.InitError, match="not a use case"):
        wiz.step_overrides(io, answers)


def test_step_overrides_refuses_an_unknown_field() -> None:
    io = wiz.WizardIO(answers={"override.kafka-broker.bogus_field": "16"})
    answers = wiz.Answers()
    with pytest.raises(wiz.InitError, match="not a field"):
        wiz.step_overrides(io, answers)


def test_clickhouse_instance_override_folds_into_sizing_overrides() -> None:
    answers = wiz.Answers(clickhouse_instance_override="r9gd.4xlarge")
    text = wiz.build_dial_text(answers)
    assert "clickhouse:\n      instance_type: r9gd.4xlarge" in text


# ---------------------------------------------------------------------------
# ClickHouse storage model -- auto is the default, the other two are the
# explicit override, and an unknown token is refused the same way a bad
# kafka provider is.
# ---------------------------------------------------------------------------


def test_clickhouse_storage_model_defaults_to_auto() -> None:
    io = wiz.WizardIO(answers=dict(ONPREM_ANSWERS))
    answers = wiz.run_wizard(io)
    assert answers.clickhouse_storage_model == "auto"
    assert "  storage_model: auto\n" in wiz.build_dial_text(answers)


@pytest.mark.parametrize("value", wiz.STORAGE_MODEL_CHOICES)
def test_clickhouse_storage_model_accepts_the_three_values(value: str) -> None:
    io = wiz.WizardIO(answers={"clickhouse_storage_model": value})
    answers = wiz.Answers()
    wiz.step_clickhouse_storage(io, answers)
    assert answers.clickhouse_storage_model == value
    assert f"  storage_model: {value}\n" in wiz.build_dial_text(answers)


def test_clickhouse_storage_model_refuses_an_unknown_value() -> None:
    io = wiz.WizardIO(answers={"clickhouse_storage_model": "glacier"})
    answers = wiz.Answers()
    with pytest.raises(wiz.InitError, match="auto, cached-object, local"):
        wiz.step_clickhouse_storage(io, answers)


def test_clickhouse_storage_model_reaches_what_resolve_sizing_parses(
    tmp_path: Path,
) -> None:
    """The written dial is not just compared as text -- resolve_sizing.py's own
    reader has to come back with the same answer the wizard collected."""
    answers = wiz.Answers(target="on-prem", clickhouse_storage_model="local")
    dial_path = tmp_path / "deployment.yaml"
    dial_path.write_text(wiz.build_dial_text(answers), encoding="utf-8")

    dial = wiz.resolve_sizing.read_dial(dial_path)

    assert dial.storage_model == "local"


# ---------------------------------------------------------------------------
# version.pin -- versions.yaml's `current` pointer, never a literal left behind
# when the stack moves.
# ---------------------------------------------------------------------------


def _pinned(text: str) -> str | None:
    """The stack a dial pins, read the way render_dial.py derives `--stack` from it."""
    return wiz.render_dial._scalar(wiz.yaml_subset.parse(text), ("version", "pin"))


def test_the_dial_pins_the_current_stack() -> None:
    answers = wiz.run_wizard(wiz.WizardIO(answers=dict(ONPREM_ANSWERS)))
    current = propagate.current_stack(
        propagate.VERSIONS_FILE.read_text(encoding="utf-8")
    )
    assert _pinned(wiz.build_dial_text(answers)) == current


def test_the_pin_moves_with_the_current_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A literal that happens to equal today's `current` still fails here."""
    versions = tmp_path / "versions.yaml"
    versions.write_text(
        'current: "9.9.9"\nstacks:\n  9.9.9:\n    maturity: rc\n', encoding="utf-8"
    )
    monkeypatch.setattr(wiz.render_dial, "VERSIONS_FILE", versions)
    assert _pinned(wiz.build_dial_text(wiz.Answers())) == "9.9.9"


@pytest.mark.parametrize(
    "versions_text",
    [None, "stacks:\n  9.9.9:\n    maturity: rc\n"],
    ids=["no-versions-file", "no-current-pointer"],
)
def test_no_stack_to_pin_refuses_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    versions_text: str | None,
) -> None:
    versions = tmp_path / "versions.yaml"
    if versions_text is not None:
        versions.write_text(versions_text, encoding="utf-8")
    monkeypatch.setattr(wiz.render_dial, "VERSIONS_FILE", versions)
    out = tmp_path / "deployment.yaml"
    answers_file = tmp_path / "answers.env"
    answers_file.write_text(_answers_as_file(ONPREM_ANSWERS), encoding="utf-8")

    rc = wiz.cmd_init(_args(out=str(out), answers=str(answers_file)))

    assert rc == 2
    assert not out.exists()
    assert "versions.yaml" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# run_resolve -- skipped on-prem for the fixed tiers, and the report survives a fatal finding
# ---------------------------------------------------------------------------


def test_run_resolve_skips_a_fixed_tier_on_prem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dial = tmp_path / "deployment.yaml"
    dial.write_text(
        wiz.build_dial_text(wiz.Answers(profile="single")), encoding="utf-8"
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(
        wiz,
        "_run",
        lambda cmd, **_kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0),
    )

    rc = wiz.run_resolve(dial, fixtures=FIXTURES, live=False, out_dir=tmp_path)

    assert rc == 0
    assert calls == []


@pytest.mark.parametrize("written", [True, False])
def test_run_resolve_prints_a_failed_runs_own_report_and_no_earlier_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    written: bool,
) -> None:
    dial = tmp_path / "deployment.yaml"
    dial.write_text(wiz.build_dial_text(wiz.Answers(profile="scale")), encoding="utf-8")
    report_dir = tmp_path / "sizing"
    report_dir.mkdir()
    (report_dir / "scale.report.md").write_text(
        "| **total compute** | | | | | | **M** |\n",
        encoding="utf-8",
    )
    os.utime(report_dir / "scale.report.md", (0, 0))

    def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess:
        if written:
            os.utime(report_dir / "scale.report.md")
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="resolve_sizing: A4 fatal\n"
        )

    monkeypatch.setattr(wiz, "_run", fake_run)

    rc = wiz.run_resolve(dial, fixtures=FIXTURES, live=False, out_dir=tmp_path)

    assert rc == 1
    err = capsys.readouterr().err
    assert ("**M**" in err) == written
    assert ("no report written" in err) != written


# Each AWS tier with its broker, and the rate the wizard states before a resolve.
AWS_TIERS = [
    ("slim", "strimzi", "Small carries about 169 GB/day, set by ClickHouse."),
    ("single", "strimzi", "Medium carries about 580 GB/day, set by ClickHouse."),
    ("single", "msk", "Medium carries about 760 GB/day, set by ClickHouse."),
    ("scale", "msk", None),
]


@pytest.mark.parametrize("out", ["deployment.yaml", "a folder/deployment.yaml"])
@pytest.mark.parametrize(("profile", "provider", "rate"), AWS_TIERS)
def test_the_printed_resolve_runs_from_the_folder_the_wizard_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    profile: str,
    provider: str,
    rate: str | None,
    out: str,
) -> None:
    """The dial is found from there whatever folder the wizard itself ran in."""
    answers_file = tmp_path / "answers.env"
    answers = {**AWS_MSK_ANSWERS, "profile": profile, "kafka_provider": provider}
    answers_file.write_text(_answers_as_file(answers), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert wiz.cmd_init(_args(out=out, answers=str(answers_file))) == 0

    before, _, steps = capsys.readouterr().err.partition("Next, from the repo root:\n")
    lines = [line.strip() for line in steps.splitlines()]
    (command,) = [line for line in lines if "resolve_sizing.py resolve" in line]
    python, script, *argv = shlex.split(command)
    assert python == "python3"
    assert (REPO_ROOT / script).is_file()
    parsed = wiz.resolve_sizing.build_parser().parse_args(argv)
    assert parsed.func is wiz.resolve_sizing.run_resolve
    assert parsed.live
    assert (REPO_ROOT / parsed.dial).read_text() == (tmp_path / out).read_text()
    assert (REPO_ROOT / parsed.out).resolve() == wiz.render_dial.TOFU_ROOTS / "aws"
    (images,) = [line for line in lines if "resolve_sizing.py images" in line]
    parsed = wiz.resolve_sizing.build_parser().parse_args(shlex.split(images)[2:])
    assert (REPO_ROOT / parsed.out).resolve() == wiz.render_dial.TOFU_ROOTS / "aws"
    plan = next(i for i, line in enumerate(lines) if " plan " in line)
    assert max(lines.index(command), lines.index(images)) < plan
    assert not [line for line in lines if "<" in line or "DFE_SIZING_DIR" in line]
    if rate:
        assert rate in before.splitlines()
        sized = tmp_path / "sized"
        dial = tmp_path / out
        wiz.run_resolve(dial, fixtures=FIXTURES, live=False, out_dir=sized)
        report = (sized / "sizing" / f"{profile}.report.md").read_text()
        assert f"- {rate}\n" in report
    else:
        assert "GB/day" not in before


@pytest.mark.parametrize("sizing_out", [None, "elsewhere"])
@pytest.mark.parametrize(("profile", "provider", "rate"), AWS_TIERS)
def test_cmd_init_writes_the_sizing_tfvars_where_the_printed_plan_reads_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    profile: str,
    provider: str,
    rate: str | None,
    sizing_out: str | None,
) -> None:
    root = tmp_path / "environments" / "aws"
    root.mkdir(parents=True)
    monkeypatch.setattr(wiz.render_dial, "TOFU_ROOTS", root.parent)
    answers_file = tmp_path / "answers.env"
    answers = {**AWS_MSK_ANSWERS, "profile": profile, "kafka_provider": provider}
    answers_file.write_text(_answers_as_file(answers), encoding="utf-8")

    rc = wiz.cmd_init(
        _args(
            out=str(tmp_path / "deployment.yaml"),
            answers=str(answers_file),
            fixtures=str(FIXTURES),
            sizing_out=sizing_out and str(tmp_path / sizing_out),
        )
    )

    assert rc == 0
    shapes = json.loads((root / "sizing.auto.tfvars.json").read_text())
    assert ("msk-broker" in shapes["resolved_shapes"]) == (provider == "msk")
    err = capsys.readouterr().err
    assert "resolve_sizing.py resolve" not in err
    # bootstrap.sh reads its own default folder unless the command names another.
    moved = tmp_path / "elsewhere"
    for step in (
        f"DFE_SIZING_DIR={moved} python3",
        f"cp {moved}/sizing.auto.tfvars.json {moved}/node-images.auto.tfvars.json ",
    ):
        assert (step in err) == bool(sizing_out)


@pytest.mark.parametrize(
    ("answers", "folder", "sizing_file", "locked"),
    [
        (
            {**AWS_MSK_ANSWERS, "profile": "scale"},
            "aws",
            "sizing.auto.tfvars.json",
            {"kafka_provider": "strimzi"},
        ),
        (
            {**ONPREM_ANSWERS, "profile": "scale"},
            "local",
            "sizing/scale.data-charts.values.yaml",
            {"controller_pool": "combined"},
        ),
    ],
)
def test_a_second_run_holds_what_the_first_one_sized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    answers: dict[str, str],
    folder: str,
    sizing_file: str,
    locked: dict[str, str],
) -> None:
    root = tmp_path / "environments" / folder
    root.mkdir(parents=True)
    monkeypatch.setattr(wiz.render_dial, "TOFU_ROOTS", root.parent)
    previous = root / "sizing" / "resolved.yaml"
    answers_file = tmp_path / "answers.env"

    def run(*, resolve: bool = True, **changes: str) -> tuple[int, str]:
        answers_file.write_text(_answers_as_file({**answers, **changes}))
        args = _args(
            out=str(tmp_path / "deployment.yaml"),
            answers=str(answers_file),
            force=True,
            fixtures=str(FIXTURES) if resolve else None,
        )
        return wiz.cmd_init(args), capsys.readouterr().err

    def brokers() -> list[int]:
        sized = previous.read_text()
        return [
            int(re.search(rf"^  broker_{name}: (\d+)$", sized, re.M)[1])
            for name in ("replicas", "vcpu")
        ]

    assert f"No sizing file in {root} yet" in run(resolve=False)[1]

    rc, err = run(ingest_gb_per_day="20000")
    assert rc == 0, err
    assert "sizing against" not in err
    first = brokers()
    assert first > [3, 2]
    (report,) = re.findall(r"sizing report at (\S+)", err)
    assert Path(report).is_file()

    name = answers["name"]
    rc, err = run(ingest_gb_per_day="1000")
    assert (rc, brokers()) == (0, first)
    assert f"sizing against {previous}, for deployment {name!r}" in err

    err = run(resolve=False)[1]
    assert f"{root / sizing_file} is already there, for deployment {name!r}" in err
    assert f"--previous {previous}" in err

    rc, err = run(ingest_gb_per_day="1000", **locked)
    assert rc == wiz.resolve_sizing.EXIT_LOCKED_CHANGE
    assert "resolve_sizing: LOCKED" in err
    assert f"--previous {previous} --migrate" in err
    assert "sizing report at" not in err

    rc, err = run(name="dfe-other")
    assert rc == 1
    assert f"sizes deployment {name!r}, and this dial is for 'dfe-other'" in err


@pytest.mark.parametrize("provider", ["strimzi", "redpanda"])
def test_redpanda_names_the_licence_setting_its_chart_waits_for(
    tmp_path: Path, capsys: pytest.CaptureFixture, provider: str
) -> None:
    answers_file = tmp_path / "answers.env"
    answers = {**ONPREM_ANSWERS, "kafka_provider": provider}
    answers_file.write_text(_answers_as_file(answers))
    out = str(tmp_path / "deployment.yaml")
    assert wiz.cmd_init(_args(out=out, answers=str(answers_file))) == 0
    setting = "kafka.redpanda.acceptLicense: true"
    assert (setting in capsys.readouterr().err) == (provider == "redpanda")


def test_a_rejected_clickhouse_host_is_never_printed_back(tmp_path: Path) -> None:
    url = "https://user:hunter2@ch.example.org"
    io = wiz.WizardIO(
        answers={
            **AWS_MSK_ANSWERS,
            "clickhouse_mode": "external",
            "clickhouse_host": url,
        }
    )

    with pytest.raises(wiz.InitError, match="bare host name") as raised:
        wiz.run_wizard(io)

    assert "hunter2" not in str(raised.value)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _answers_as_file(answers: dict[str, str]) -> str:
    return "\n".join(f"{key}={value}" for key, value in answers.items()) + "\n"


def _args(**overrides: object) -> argparse.Namespace:
    base: dict[str, object] = {
        "out": str(wiz.DEFAULT_DIAL_OUT),
        "force": False,
        "answers": None,
        "dry_run": False,
        "fixtures": None,
        "live": False,
        "sizing_out": None,
    }
    base.update(overrides)
    return argparse.Namespace(**base)
