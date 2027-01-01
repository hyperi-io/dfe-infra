#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_cycle_backend.py
#  Purpose:      Guard the per-run backend overlay: it merges without dropping
#                any part of the dial, reads account values from the environment
#                only, and writes a dial render_dial.py turns into the root's
#                variables.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Tests for scripts/cycle_backend.py.

python3 -m pytest scripts/tests/test_cycle_backend.py -q
"""

import itertools
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO_ROOT / "scripts"
EXAMPLE = REPO_ROOT / "deployment.example.yaml"

sys.path.insert(0, str(SCRIPTS))
import cloud_run  # noqa: E402
import cycle_backend  # noqa: E402
import render_dial  # noqa: E402
from test_render_dial_tofu import DIAL  # noqa: E402
from yaml_subset import at  # noqa: E402
from yaml_subset import parse as parse_dial  # noqa: E402


def _in_cluster_broker(dial: str) -> str:
    """The render fixture with its kafka block cut back to an in-cluster broker."""
    head, _, rest = dial.partition("\nkafka:\n")
    _, _, tail = rest.partition("\nstate:\n")
    return f"{head}\nkafka:\n  provider: strimzi\n  controller_pool: combined\n\nstate:\n{tail}"


# The e2e-runner dial's own shape, so the overlay is what turns MSK on. RFC 5737
# addresses and the reserved example domain only.
STRIMZI_DIAL = _in_cluster_broker(DIAL)

# The secrets the overlays read, shaped as each vendor's ids, on the reserved example domain.
CYCLE_ENV = {
    "DFE_CYCLE_CONFLUENT_ENVIRONMENT_ID": "env-example1",
    "DFE_CYCLE_REDPANDA_RESOURCE_GROUP_ID": "00000000-0000-4000-8000-000000000000",
    "DFE_CYCLE_CH_HOST": "ch.example.com",
    "DFE_CYCLE_CH_USER": "example_user",
}


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "deployment.yaml"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def render_with(tmp_path: Path, backend: str) -> dict[str, object]:
    """The aws root's variables for the e2e-runner dial with `backend` applied over it."""
    path = write(tmp_path, STRIMZI_DIAL)
    cycle_backend.apply(path, backend, CYCLE_ENV)
    _, variables = render_dial._tofu_vars(parse_dial(path.read_text(encoding="utf-8")))
    return variables


def test_default_leaves_the_dial_byte_for_byte(tmp_path: Path) -> None:
    path = write(tmp_path, STRIMZI_DIAL)
    assert cycle_backend.apply(path, "default", {}) == []
    assert path.read_text(encoding="utf-8") == STRIMZI_DIAL


def test_msk_turns_the_broker_into_msk_and_renders_for_the_root(tmp_path: Path) -> None:
    path = write(tmp_path, STRIMZI_DIAL)
    changed = cycle_backend.apply(path, "msk", {})

    assert "kafka.provider" in changed
    assert "kafka.msk.broker_version" in changed
    _, variables = render_dial._tofu_vars(parse_dial(path.read_text(encoding="utf-8")))
    assert variables["kafka"]["provider"] == "msk"
    assert variables["kafka"]["msk"]["broker_count"] is None
    assert variables["kafka"]["msk"]["bootstrap_job"] == {
        "namespace": "strimzi",
        "service_account": "dfe-kafka-bootstrap",
    }
    # No kafka seed: MSK's own AmazonMSK_ secret is the one copy of the credential.
    assert variables["seeds"] == {"ui/nextauth": {"secret": ""}}


def test_the_merge_keeps_every_key_the_overlay_does_not_name(tmp_path: Path) -> None:
    before = parse_dial(STRIMZI_DIAL)
    path = write(tmp_path, STRIMZI_DIAL)
    cycle_backend.apply(path, "msk", {})
    after = parse_dial(path.read_text(encoding="utf-8"))

    assert after["kafka"].pop("msk")
    after["kafka"]["provider"] = "strimzi"
    assert after == before


# STRIMZI_DIAL leaves these empty and each is a name an account holds once.
OPTIONAL_NAMES = """
registry_cache:
  namespace: dfe-cache

edge:
  product:
    domain: dfe.example.com
"""


@pytest.mark.parametrize("extra", ["", OPTIONAL_NAMES], ids=["defaults", "named"])
def test_two_run_names_leave_two_deployments_no_name_in_common(
    tmp_path: Path, extra: str
) -> None:
    runs = []
    for run in ("", "r1", "r2"):
        path = write(tmp_path, STRIMZI_DIAL + extra)
        cycle_backend.apply(path, "default", {}, run)
        dial = parse_dial(path.read_text(encoding="utf-8"))
        runs.append((dial, render_dial._tofu_vars(dial)[1]))
    for (one, vars_one), (other, vars_other) in itertools.combinations(runs, 2):
        assert cloud_run.shared_names(vars_one, vars_other) == []
        assert vars_one["state"]["key"] != vars_other["state"]["key"]
        for zone in cycle_backend.ZONES:
            assert not at(one, zone) or at(one, zone) != at(other, zone), zone


def test_a_run_name_moves_names_and_nothing_else(tmp_path: Path) -> None:
    path = write(tmp_path, STRIMZI_DIAL)
    changed = cycle_backend.apply(path, "default", {}, "r1")
    assert changed == ["metadata.name", "secrets.ref", "state.key", "dns.public_zone"]


@pytest.mark.parametrize("name", ["R1", "r_1", "-r1", "r1-", "a" * 13, "r1.x"])
def test_a_run_name_that_is_no_dns_label_is_refused(tmp_path: Path, name: str) -> None:
    path = write(tmp_path, STRIMZI_DIAL)
    with pytest.raises(cycle_backend.BackendError, match="run name"):
        cycle_backend.apply(path, "default", {}, name)
    assert path.read_text(encoding="utf-8") == STRIMZI_DIAL


@pytest.mark.parametrize("name", cycle_backend.SECRET_FOLDERS)
def test_a_run_name_that_is_a_shared_secrets_folder_is_refused(name: str) -> None:
    with pytest.raises(cycle_backend.BackendError, match="secrets"):
        cycle_backend.name_overlay(parse_dial(STRIMZI_DIAL), name)


@pytest.mark.parametrize(
    ("cache", "refused"),
    [
        ({"namespace": "a" * 16}, False),
        ({"namespace": "a" * 17}, True),
        ({"namespace": "a" * 17, "enabled": "false"}, False),
    ],
    ids=["at-ecrs-limit", "one-over", "no-cache"],
)
def test_a_run_name_is_refused_when_ecr_would_reject_the_cache(
    cache: dict[str, str], refused: bool
) -> None:
    dial = {**parse_dial(STRIMZI_DIAL), "registry_cache": cache}
    if refused:
        with pytest.raises(cycle_backend.BackendError, match="registry cache"):
            cycle_backend.name_overlay(dial, "r1")
    else:
        assert cycle_backend.name_overlay(dial, "r1")


def test_a_runs_zones_sit_beside_the_dials_and_keep_their_nesting() -> None:
    dial = {
        "metadata": {"name": "dfe"},
        "dns": {"public_zone": "dfe.example.com"},
        "k8s": {"domain": "aws.dfe.example.com"},
        "edge": {"product": {"domain": "logs.example.net"}},
    }
    overlay = cycle_backend.name_overlay(dial, "r1")
    assert at(overlay, ("dns", "public_zone")) == "r1-dfe.example.com"
    assert at(overlay, ("k8s", "domain")) == "aws.r1-dfe.example.com"
    assert at(overlay, ("edge", "product", "domain")) == "r1-logs.example.net"


@pytest.mark.parametrize("path", cycle_backend.PUBLIC_ZONES)
def test_expected_fail_a_registered_domain_gets_no_run_zone(path: tuple) -> None:
    """The run's zone would sit beside it, under a registry's own suffix."""
    dial = {"metadata": {"name": "dfe"}}
    node = dial
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = "example.com"
    with pytest.raises(cycle_backend.BackendError, match=r"r1-example\.com"):
        cycle_backend.name_overlay(dial, "r1")


def test_the_cache_limit_is_the_one_the_module_checks() -> None:
    module = REPO_ROOT / "terraform/modules/registry-cache/aws/variables.tf"
    assert 'length("${var.namespace}/${prefix}") <= 30' in module.read_text(
        encoding="utf-8"
    )


def test_the_shared_secrets_folders_are_the_secrets_modules_own() -> None:
    module = REPO_ROOT / "terraform/modules/secrets/aws-sm/main.tf"
    text = module.read_text(encoding="utf-8")
    for folder in cycle_backend.SECRET_FOLDERS:
        assert f'_name_prefix = "${{local.path}}/{folder}"' in text


@pytest.mark.parametrize("ref", ["", "team/dfe-secrets"])
def test_a_runs_secrets_sit_outside_the_dials_own_folder(ref: str) -> None:
    dial = {
        "metadata": {"name": "dfe"},
        "k8s": {"env": "staging"},
        "secrets": {"ref": ref},
    }
    held = cloud_run.secrets_path(ref, "staging")
    moved = at(cycle_backend.name_overlay(dial, "r1"), ("secrets", "ref"))
    assert not cloud_run.secrets_path(moved, "staging").startswith(f"{held}/")
    assert moved.startswith(ref or "dfe/")


def test_a_run_named_for_the_environment_is_refused_where_it_would_nest() -> None:
    dial = {"metadata": {"name": "dfe"}, "k8s": {"env": "dev"}}
    with pytest.raises(cycle_backend.BackendError, match="inside the dial's own"):
        cycle_backend.name_overlay(dial, "dev")


def test_the_secrets_path_is_joined_as_the_module_joins_it() -> None:
    module = REPO_ROOT / "terraform/modules/secrets/aws-sm/main.tf"
    assert 'join("/", compact([var.prefix, var.project, var.env]))' in module.read_text(
        encoding="utf-8"
    )


def test_the_default_secrets_path_is_the_roots_own() -> None:
    main = (REPO_ROOT / "terraform/environments/aws/main.tf").read_text(
        encoding="utf-8"
    )
    assert f'project = "{cloud_run.SECRETS_PROJECT}"' in main


def test_the_msk_overlay_is_the_shape_the_example_dial_documents() -> None:
    overlay = cycle_backend.load_overlay("msk")["kafka"]["msk"]
    example = parse_dial(EXAMPLE.read_text(encoding="utf-8"))
    for key in (
        "shape_ref",
        "broker_count",
        "broker_version",
        "num_partitions",
        "log_retention_ms",
        "message_max_bytes",
        "scram_username",
    ):
        assert overlay[key] == at(example, ("kafka", "msk", key)), key
    assert overlay["bootstrap_job"] == at(example, ("kafka", "msk", "bootstrap_job"))


def test_the_backends_a_run_may_name_are_default_and_every_committed_overlay() -> None:
    assert cycle_backend.available() == (
        "default",
        "clickhouse-cloud",
        "confluent-cloud",
        "edgestream",
        "msk",
        "redpanda-cloud",
    )


@pytest.mark.parametrize("backend", cycle_backend.available()[1:])
def test_every_committed_overlay_renders_for_the_root(
    tmp_path: Path, backend: str
) -> None:
    variables = render_with(tmp_path, backend)
    assert variables["provision"]["cloud"] == "aws"


def test_confluent_cloud_is_public_basic_in_the_standing_environment(
    tmp_path: Path,
) -> None:
    variables = render_with(tmp_path, "confluent-cloud")

    assert variables["kafka"] == {
        "provider": "confluent-cloud",
        "message_max_bytes": 8388608,
        "log_retention_ms": 259200000,
        "connectivity": "public",
        "confluent_tier": "basic",
        "confluent_environment_id": "env-example1",
        "confluent_rest_ready": {
            "successes": 12,
            "timeout_seconds": 900,
            "interval_seconds": 5,
        },
    }
    assert variables["seeds"]["kafka/confluent-cloud"] == {
        "username": "",
        "password": "",
    }
    assert variables["clickhouse"] == {"mode": "in_cluster"}


def test_redpanda_cloud_is_public_serverless_in_the_standing_group(
    tmp_path: Path,
) -> None:
    variables = render_with(tmp_path, "redpanda-cloud")

    assert variables["kafka"] == {
        "provider": "redpanda-cloud",
        "message_max_bytes": 16777216,
        "log_retention_ms": 259200000,
        "connectivity": "public",
        "redpanda_tier": "serverless",
        "redpanda_resource_group_id": "00000000-0000-4000-8000-000000000000",
    }
    assert variables["seeds"]["kafka/redpanda-cloud"] == {"password": ""}
    assert variables["clickhouse"] == {"mode": "in_cluster"}


def test_clickhouse_cloud_is_the_standing_service_beside_the_dials_broker(
    tmp_path: Path,
) -> None:
    variables = render_with(tmp_path, "clickhouse-cloud")

    assert variables["clickhouse"] == {
        "mode": "external",
        "port": 8443,
        "native_port": 9440,
        "secure": True,
        "user": "example_user",
    }
    assert variables["endpoints"]["clickhouse_host"] == "ch.example.com"
    assert variables["seeds"]["clickhouse/external"] == {"password": ""}
    assert variables["kafka"] == {"provider": "strimzi"}


def test_edgestream_builds_the_tunnel_an_address_and_changes_nothing_else(
    tmp_path: Path,
) -> None:
    dialled = render_with(tmp_path, "default")
    variables = render_with(tmp_path, "edgestream")

    assert dialled["edge"]["tunnel"]["address"]["mode"] == "byo"
    dialled["edge"]["tunnel"]["address"]["mode"] = "forwarder"
    assert variables == dialled


@pytest.mark.parametrize("backend", ["confluent-cloud", "redpanda-cloud"])
def test_a_saas_overlay_carries_the_engines_topic_settings_alone(backend: str) -> None:
    """dfe-engine creates every topic, so a SaaS overlay names no topic, only the
    size and retention the engine creates them with, as the example dial does."""
    kafka = cycle_backend.load_overlay(backend)["kafka"]
    example = parse_dial(EXAMPLE.read_text(encoding="utf-8"))
    assert set(kafka["msk"]) == {"message_max_bytes", "log_retention_ms"}
    assert kafka["msk"]["log_retention_ms"] == at(
        example, ("kafka", "msk", "log_retention_ms")
    )
    assert "landing_topics" not in kafka


def test_redpanda_cloud_carries_the_message_size_the_example_dial_documents() -> None:
    kafka = cycle_backend.load_overlay("redpanda-cloud")["kafka"]
    example = parse_dial(EXAMPLE.read_text(encoding="utf-8"))
    assert kafka["msk"]["message_max_bytes"] == at(
        example, ("kafka", "msk", "message_max_bytes")
    )


def test_confluent_cloud_stays_inside_the_basic_message_size_cap() -> None:
    kafka = cycle_backend.load_overlay("confluent-cloud")["kafka"]
    assert kafka["confluent_tier"] == "basic"
    assert (
        int(kafka["msk"]["message_max_bytes"])
        <= render_dial.CONFLUENT_BASIC_MAX_MESSAGE_BYTES
    )


@pytest.mark.parametrize(
    ("backend", "refusals"),
    [
        (
            "confluent-cloud",
            ["DFE_CYCLE_CONFLUENT_ENVIRONMENT_ID (for kafka.confluent_environment_id)"],
        ),
        (
            "redpanda-cloud",
            [
                "DFE_CYCLE_REDPANDA_RESOURCE_GROUP_ID (for kafka.redpanda_resource_group_id)"
            ],
        ),
        (
            "clickhouse-cloud",
            [
                "DFE_CYCLE_CH_HOST (for clickhouse.host)",
                "DFE_CYCLE_CH_USER (for clickhouse.user)",
                "DFE_CYCLE_CH_HOST (for endpoints.clickhouse_host)",
            ],
        ),
    ],
)
def test_an_overlay_whose_secret_is_unset_refuses_by_name_and_leaves_the_dial(
    tmp_path: Path, backend: str, refusals: list[str]
) -> None:
    path = write(tmp_path, STRIMZI_DIAL)
    with pytest.raises(cycle_backend.BackendError) as error:
        cycle_backend.apply(path, backend, {})
    for refusal in refusals:
        assert refusal in str(error.value)
    assert path.read_text(encoding="utf-8") == STRIMZI_DIAL


def test_an_unknown_backend_is_refused_by_name(tmp_path: Path) -> None:
    with pytest.raises(cycle_backend.BackendError, match="no backend 'confluent' --"):
        cycle_backend.apply(write(tmp_path, STRIMZI_DIAL), "confluent", {})


def test_an_env_value_is_read_from_the_environment_and_never_committed() -> None:
    tree = {
        "endpoints": {
            "clickhouse_host": "env:DFE_CYCLE_TEST_HOST",
            "kafka_bootstrap": "x",
        }
    }
    resolved = cycle_backend.resolve(tree, {"DFE_CYCLE_TEST_HOST": "ch.example.com"})
    assert resolved == {
        "endpoints": {"clickhouse_host": "ch.example.com", "kafka_bootstrap": "x"}
    }


def test_an_unset_env_value_refuses_the_run_naming_the_secret_and_the_key() -> None:
    tree = {"endpoints": {"clickhouse_host": "env:DFE_CYCLE_TEST_HOST"}}
    with pytest.raises(cycle_backend.BackendError) as error:
        cycle_backend.resolve(tree, {"DFE_CYCLE_TEST_HOST": ""})
    assert "DFE_CYCLE_TEST_HOST (for endpoints.clickhouse_host)" in str(error.value)


def test_a_scalar_over_a_map_is_refused() -> None:
    with pytest.raises(cycle_backend.BackendError, match=r"kafka\.msk"):
        cycle_backend.merge(
            {"kafka": {"msk": {"broker_count": "3"}}}, {"kafka": {"msk": "none"}}
        )


def test_a_map_over_a_value_is_refused_unless_the_value_is_an_empty_map() -> None:
    with pytest.raises(cycle_backend.BackendError, match=r"kafka\.msk"):
        cycle_backend.merge({"kafka": {"msk": "set"}}, {"kafka": {"msk": {"a": "1"}}})
    dial: dict[str, object] = {"sizing": {"overrides": "{}"}}
    assert cycle_backend.merge(dial, {"sizing": {"overrides": {"a": "1"}}}) == [
        "sizing.overrides.a"
    ]


def test_the_dump_reads_back_unchanged_through_the_dials_own_parser() -> None:
    tree = {
        "a": {"b": "", "c": "[22, 443]", "d": '{"k": "v"}', "e": "x # not a comment"},
        "f": {},
    }
    assert parse_dial(cycle_backend.dump(tree)) == {**tree, "f": "{}"}


def test_a_value_the_subset_cannot_carry_is_refused() -> None:
    with pytest.raises(cycle_backend.BackendError, match=r"a\.b"):
        cycle_backend.dump({"a": {"b": 'it\'s "both"'}})


def test_the_rewritten_dial_is_private(tmp_path: Path) -> None:
    path = write(tmp_path, STRIMZI_DIAL)
    cycle_backend.apply(path, "msk", {})
    assert path.stat().st_mode & 0o077 == 0
