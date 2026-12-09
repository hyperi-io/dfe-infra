#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_clickhouse_server_log.py
#  Purpose:      Prove every ClickHouse and Keeper server the chart deploys
#                ships a bounded log at a production level and a TTL on each
#                of its system log tables, and that a setting the server would
#                reject fails the render instead.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Assertions for clickhouse.serverLog, clickhouse.keeper.log and clickhouse.systemLogTTLDays.

Left unset, the operator writes a trace-level log of 50 files x 1000M onto each
server's data PVC and prints the same trace to stdout, where the otel collector
picks it up, and it switches on five system log tables with no TTL. A deploy
with no traffic filled its disk that way (dfe-infra#371). The render is the only
place the bound can be checked before a cluster pays for it, so each server's
logger and system log TTLs are read back out of what the chart emits.

    python3 scripts/tests/test_clickhouse_server_log.py

Needs `helm` on PATH.
"""

import re
import subprocess
import sys
from pathlib import Path

import yaml

from _charts import chart_dir
from _expect import expect, standalone, summary

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
VALUES = REPO_ROOT / "argocd" / "values"
CHART = chart_dir("clickhouse-cluster")

CLUSTER_CASCADE = [
    VALUES / "common.yaml",
    VALUES / "local.yaml",
    VALUES / "profile-scale.yaml",
]
SINGLE_CASCADE = [
    VALUES / "common.yaml",
    VALUES / "local.yaml",
    VALUES / "profile-single.yaml",
]

# "A few hundred MB" per server, for the log and the err.log together.
CEILING_BYTES = 512 * 1024**2
SHIPPED_LEVEL = "information"
# What an unset logger means, per server, for the failure message.
OPERATOR_DEFAULT = (
    "the operator's applies: information, 10 files of 100M, on the data PVC"
)
IMAGE_DEFAULT = (
    "the image's config.xml applies: trace, 10 files of 1000M, on the node's disk"
)
SINGLE_LOGGER_PATH = "/etc/clickhouse-server/config.d/dfe-logger.yaml"
SINGLE_SYSTEM_LOGS_PATH = "/etc/clickhouse-server/config.d/dfe-system-logs.yaml"
# The system log tables the pinned operator (0.0.8) switches on, from its
# internal/controller/clickhouse/templates/log_tables.yaml.tmpl, and their shipped days.
SHIPPED_TTL_DAYS = {
    "asynchronous_metric_log": 7,
    "metric_log": 7,
    "part_log": 7,
    "query_log": 30,
    "text_log": 7,
}
# Switched off outright: nothing in DFE reads it, and only single mode's image turns it on.
SHIPPED_OFF = ("trace_log",)
REMOVED = {"@remove": "remove"}
_TTL = re.compile(r"^event_date \+ INTERVAL (\d+) DAY DELETE$")
_SIZE = re.compile(r"^\s*(\d+)\s*([KM]?)\s*$")
_UNIT = {"": 1, "K": 1024, "M": 1024**2}


def _cmd(cascade: list[Path], sets: tuple[str, ...]) -> list[str]:
    cmd = [
        "helm",
        "template",
        "clickhouse-cluster",
        str(CHART),
        "--set",
        "appNamespace=dfe-local",
    ]
    for v in cascade:
        cmd += ["-f", str(v)]
    for s in sets:
        cmd += ["--set", s]
    return cmd


def render(cascade: list[Path], *sets: str) -> list[dict]:
    out = subprocess.run(
        _cmd(cascade, sets),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if out.returncode != 0:
        raise SystemExit(f"helm template failed for {sets}:\n{out.stderr}")
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def render_error(*sets: str) -> str:
    """The stderr of a render that MUST fail. Empty string means it did not."""
    out = subprocess.run(
        _cmd(CLUSTER_CASCADE, sets),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return "" if out.returncode == 0 else out.stderr


def one(docs: list[dict], kind: str) -> dict:
    # The <name>-openssl ConfigMap holds the TLS groups, never the server config read here.
    matches = [
        d
        for d in docs
        if d.get("kind") == kind
        and not (d.get("metadata") or {}).get("name", "").endswith("-openssl")
    ]
    if len(matches) != 1:
        raise SystemExit(f"expected exactly one {kind}, got {len(matches)}")
    return matches[0]


def size_bytes(size: object) -> int | None:
    """Bytes for a size-based rotation (`50M`, `512K`, `1048576`); None for anything else."""
    match = _SIZE.match(str(size))
    if not match:
        return None
    return int(match.group(1)) * _UNIT[match.group(2)]


def disk_bound(logger: dict) -> int | None:
    """Most bytes the log and the err.log can hold: each keeps a live file plus count archives."""
    size = size_bytes(logger.get("size"))
    count = logger.get("count")
    if size is None or not isinstance(count, int) or count < 1:
        return None
    return 2 * (count + 1) * size


def check_logger(where: str, logger: dict | None, unset: str) -> None:
    expect(
        f"{where} sets its own logger", isinstance(logger, dict), f"absent, so {unset}"
    )
    if not isinstance(logger, dict):
        return
    expect(
        f"{where} logs at {SHIPPED_LEVEL}",
        logger.get("level") == SHIPPED_LEVEL,
        f"got {logger.get('level')!r}",
    )
    bound = disk_bound(logger)
    expect(
        f"{where} keeps its log under {CEILING_BYTES // 1024**2} MiB",
        bound is not None and bound <= CEILING_BYTES,
        f"size {logger.get('size')!r} x count {logger.get('count')!r} bounds it at {bound}",
    )


def cr_logger(docs: list[dict], kind: str) -> dict | None:
    return (one(docs, kind)["spec"].get("settings") or {}).get("logger")


def single_logger(docs: list[dict]) -> dict | None:
    config_map = one(docs, "ConfigMap")
    fragment = (config_map.get("data") or {}).get("dfe-logger.yaml")
    return (yaml.safe_load(fragment) or {}).get("logger") if fragment else None


def test_cluster_mode_bounds_the_server_log() -> None:
    check_logger(
        "the ClickHouseCluster",
        cr_logger(render(CLUSTER_CASCADE), "ClickHouseCluster"),
        OPERATOR_DEFAULT,
    )


def test_keeper_bounds_its_log() -> None:
    check_logger(
        "the KeeperCluster",
        cr_logger(render(CLUSTER_CASCADE), "KeeperCluster"),
        OPERATOR_DEFAULT,
    )


def test_single_mode_bounds_the_server_log() -> None:
    docs = render(SINGLE_CASCADE)
    check_logger("the single-mode server", single_logger(docs), IMAGE_DEFAULT)
    mounts = one(docs, "StatefulSet")["spec"]["template"]["spec"]["containers"][0][
        "volumeMounts"
    ]
    expect(
        "the single-mode server reads the logger from config.d",
        any(m.get("mountPath") == SINGLE_LOGGER_PATH for m in mounts),
        f"mounts: {[m.get('mountPath') for m in mounts]}",
    )


def test_one_value_reaches_every_server_it_names() -> None:
    sets = (
        "clickhouse.serverLog.level=warning",
        "clickhouse.serverLog.size=20M",
        "clickhouse.serverLog.count=5",
    )
    cluster = render(CLUSTER_CASCADE, *sets)
    want = {"level": "warning", "size": "20M", "count": 5}
    expect(
        "an overridden serverLog reaches the ClickHouseCluster",
        cr_logger(cluster, "ClickHouseCluster") == want,
    )
    expect(
        "an overridden serverLog reaches single mode",
        single_logger(render(SINGLE_CASCADE, *sets)) == want,
    )
    expect(
        "serverLog leaves Keeper on its own value",
        (cr_logger(cluster, "KeeperCluster") or {}).get("level") == SHIPPED_LEVEL,
    )
    keeper_only = render(CLUSTER_CASCADE, "clickhouse.keeper.log.level=warning")
    keeper = cr_logger(keeper_only, "KeeperCluster") or {}
    expect("keeper.log reaches the KeeperCluster", keeper.get("level") == "warning")


def test_a_setting_the_server_would_reject_fails_the_render() -> None:
    for value in ("verbose", "Information", ""):
        err = render_error(f"clickhouse.serverLog.level={value}")
        expect(
            f"serverLog.level={value!r} is refused", "must be one of" in err, err[:200]
        )
    err = render_error("clickhouse.keeper.log.level=verbose")
    expect(
        "keeper.log.level=verbose is refused",
        "clickhouse.keeper.log.level" in err,
        err[:200],
    )
    for value in ("0", "-1"):
        err = render_error(f"clickhouse.serverLog.count={value}")
        expect(
            f"serverLog.count={value} is refused", "must be 1 or more" in err, err[:200]
        )
    expect("the shipped values pass", render_error() == "")


def ttl_days(section: object) -> int | None:
    """Days in a system log section's `event_date + INTERVAL <n> DAY DELETE`, else None."""
    ttl = section.get("ttl") if isinstance(section, dict) else None
    match = _TTL.match(str(ttl)) if ttl else None
    return int(match.group(1)) if match else None


def cr_sections(docs: list[dict]) -> dict:
    return one(docs, "ClickHouseCluster")["spec"]["settings"].get("extraConfig") or {}


def single_sections(docs: list[dict]) -> dict:
    fragment = (one(docs, "ConfigMap").get("data") or {}).get("dfe-system-logs.yaml")
    return (yaml.safe_load(fragment) or {}) if fragment else {}


def cr_system_logs(docs: list[dict]) -> dict:
    extra = cr_sections(docs)
    return {table: ttl_days(extra.get(table)) for table in SHIPPED_TTL_DAYS}


def single_system_logs(docs: list[dict]) -> dict:
    sections = single_sections(docs)
    return {table: ttl_days(sections.get(table)) for table in SHIPPED_TTL_DAYS}


def test_every_system_log_table_carries_a_ttl() -> None:
    single = render(SINGLE_CASCADE)
    for where, found in (
        ("the ClickHouseCluster", cr_system_logs(render(CLUSTER_CASCADE))),
        ("the single-mode server", single_system_logs(single)),
    ):
        for table, days in SHIPPED_TTL_DAYS.items():
            expect(
                f"{where} keeps {table} for {days} days",
                found[table] == days,
                f"got {found[table]!r}; with no ttl the table grows for the life of the server",
            )
    mounts = one(single, "StatefulSet")["spec"]["template"]["spec"]["containers"][0][
        "volumeMounts"
    ]
    expect(
        "the single-mode server reads the system log TTLs from config.d",
        any(m.get("mountPath") == SINGLE_SYSTEM_LOGS_PATH for m in mounts),
        f"mounts: {[m.get('mountPath') for m in mounts]}",
    )


def test_a_system_log_ttl_can_be_moved_or_dropped() -> None:
    sets = (
        "clickhouse.systemLogTTLDays.query_log=90",
        "clickhouse.systemLogTTLDays.part_log=0",
    )
    for where, found in (
        ("the ClickHouseCluster", cr_system_logs(render(CLUSTER_CASCADE, *sets))),
        ("single mode", single_system_logs(render(SINGLE_CASCADE, *sets))),
    ):
        expect(f"a moved query_log TTL reaches {where}", found["query_log"] == 90)
        expect(
            f"part_log=0 leaves {where} with no part_log TTL", found["part_log"] is None
        )
        expect(
            f"the others stay put on {where}",
            found["metric_log"] == SHIPPED_TTL_DAYS["metric_log"],
        )
    added = render(CLUSTER_CASCADE, "clickhouse.systemLogTTLDays.error_log=3")
    expect(
        "a table added to the map gets its TTL",
        ttl_days(cr_sections(added).get("error_log")) == 3,
    )
    all_zero = [f"clickhouse.systemLogTTLDays.{table}=0" for table in SHIPPED_TTL_DAYS]
    none_at_all = render(SINGLE_CASCADE, *all_zero, "clickhouse.systemLogsOff=null")
    container = one(none_at_all, "StatefulSet")["spec"]["template"]["spec"][
        "containers"
    ][0]
    mounts = container["volumeMounts"]
    expect(
        "no TTL and nothing off renders no config.d file and no mount",
        "dfe-system-logs.yaml" not in (one(none_at_all, "ConfigMap").get("data") or {})
        and not any(m.get("mountPath") == SINGLE_SYSTEM_LOGS_PATH for m in mounts),
    )


def test_an_external_server_gets_no_server_config() -> None:
    external = ("clickhouse.mode=external", "clickhouse.external.host=ch.example.com")
    docs = render(CLUSTER_CASCADE, *external)
    kinds = {d.get("kind") for d in docs}
    expect(
        "external mode renders no ClickHouse server, Keeper or config.d overlay",
        not kinds & {"ClickHouseCluster", "KeeperCluster", "StatefulSet", "ConfigMap"},
        f"rendered {sorted(k for k in kinds if k)}",
    )


def test_trace_log_is_switched_off() -> None:
    for where, sections in (
        ("the ClickHouseCluster", cr_sections(render(CLUSTER_CASCADE))),
        ("the single-mode server", single_sections(render(SINGLE_CASCADE))),
    ):
        for table in SHIPPED_OFF:
            expect(
                f"{where} removes the {table} section",
                sections.get(table) == REMOVED,
                f"got {sections.get(table)!r}",
            )
    err = render_error("clickhouse.systemLogTTLDays.trace_log=7")
    expect(
        "a TTL on a table that is also switched off is refused",
        "drop one" in err,
        err[:200],
    )


def test_keeper_liveness_probe_asks_ruok_instead_of_a_bare_connect() -> None:
    plain = one(
        render(CLUSTER_CASCADE, "clickhouse.tls.required=false"), "KeeperCluster"
    )
    probe = plain["spec"]["containerTemplate"].get("livenessProbe") or {}
    command = " ".join((probe.get("exec") or {}).get("command") or [])
    expect(
        "with 2181 open, the KeeperCluster's liveness probe sends ruok there and wants imok",
        "ruok" in command and "2181" in command and "imok" in command,
        f"got {probe!r}; the operator's TCP probe logs a Warning every 5 seconds",
    )
    required = one(render(CLUSTER_CASCADE), "KeeperCluster")
    expect(
        "with TLS required, 2181 is closed and ruok has no TLS client, so the operator's probe stays",
        "livenessProbe" not in required["spec"]["containerTemplate"],
        f"got {required['spec']['containerTemplate'].get('livenessProbe')!r}",
    )
    emptied = one(
        render(CLUSTER_CASCADE, "clickhouse.keeper.livenessProbe=null"), "KeeperCluster"
    )
    expect(
        "an emptied livenessProbe leaves the operator's own",
        "livenessProbe" not in emptied["spec"]["containerTemplate"],
    )


def test_a_ttl_that_is_not_whole_days_fails_the_render() -> None:
    for value in ("7.5", "-1", "week", '""'):
        err = render_error(f"clickhouse.systemLogTTLDays.query_log={value}")
        expect(
            f"systemLogTTLDays.query_log={value} is refused",
            "whole days" in err,
            err[:200],
        )


def main() -> int:
    with standalone():
        test_cluster_mode_bounds_the_server_log()
        test_keeper_bounds_its_log()
        test_single_mode_bounds_the_server_log()
        test_one_value_reaches_every_server_it_names()
        test_a_setting_the_server_would_reject_fails_the_render()
        test_every_system_log_table_carries_a_ttl()
        test_a_system_log_ttl_can_be_moved_or_dropped()
        test_an_external_server_gets_no_server_config()
        test_trace_log_is_switched_off()
        test_keeper_liveness_probe_asks_ruok_instead_of_a_bare_connect()
        test_a_ttl_that_is_not_whole_days_fails_the_render()
        return summary()


if __name__ == "__main__":
    sys.exit(main())
