#  Project:      dfe-infra
#  File:         acceptance/source/steps.py
#  Purpose:      The steps every source case shares -- login, sweep, deploy,
#                the instance and reporting waits, routing, the archive, the
#                HyperDX read-back -- written once and called by both cases.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""source.steps -- what is the same whatever the source is.

A filebeat source and a fetched AWS source differ in how they are created, how
records reach them and what proves the records arrived. Everything between those
halves is identical, so it lives here: one deploy with one 502/504 read-back, one
instance wait, one archive assertion. A case supplies its service name and its
deadlines; the polling is not written twice.
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from types import ModuleType
from urllib.parse import unquote

from acceptance import review
from acceptance.clients import (
    RECORD_TEXT,
    RUN_NAME,
    Datastore,
    Engine,
    receiver_headers,
    remove_source,
    setup_status,
    table_ref,
    tls_context,
)
from acceptance.onboarding import run as onboarding
from acceptance.onboarding import wizard
from acceptance.source import beats

STEP_TIMEOUT_MS = onboarding.STEP_TIMEOUT_MS
# How long pick_source waits for the frame to fill its source picker, and how often it looks.
SOURCE_LIST_WAIT_S = STEP_TIMEOUT_MS / 1000
SOURCE_LIST_POLL_S = 1.0
# The receiver rolls onto a new rule and a per-source instance is spawned by
# Argo, so the first record can take minutes to arrive.
ROUTING_DEADLINE = 900.0
INGEST_RETRY_WINDOW = 180.0
# The archiver discovers a new landing topic on scalo's 60 s refresh and flushes
# its buffer on the archiver's own flush_age_secs (60 s by default), so a file
# for a topic created mid-run is two intervals away.
ARCHIVE_DEADLINE = 300.0
# How far back an idle reading still describes the app as it is now: scalo
# registers pipeline_idle only while it holds no work, and drops it on the next
# export once it does.
IDLE_WINDOW = 120
# How long the reporting row keeps re-reading after the feed, for an export to land
# while the instance holds work. scalo exports on a 60 s interval.
WORK_DEADLINE = 180.0
WORK_POLL_SECONDS = 15.0
# A held delete finishes on the engine's converge tick after its review merges,
# the same tick as a merged deploy, so the HyperDX listing gets the deploy's bound.
HYPERDX_GONE_DEADLINE = review.DEPLOY_DEADLINE
# The wrapper an Elastic Agent puts round each vendor line, in the shape of
# dfe-transform-elastic's tests/envelopes/beats/agent_cisco_ios.json.
AGENT_NAME = "dfe-acceptance"
AGENT_INPUT = "tcp"
DATA_STREAM_NAMESPACE = "default"
# Every record the suite sends carries this root object, naming its run and its role, because
# each branch of the bundled filebeat program replaces `.tags` but keeps root fields.
MARKER = "_e2e"

#: Longer than any run, so a count never misses its own rows.
MARKED_WITHIN_HOURS = 6
CORPUS = "corpus"
PROBE = "probe"
# The DFE-wide record cap, the dfe-extras chart's dfe-receiver maxBodySize.
RECORD_CAP = 8_000_000
# The two records the ceiling step sends either side of the receiver's door.
CEILING_UNDER = "ceiling-under"
CEILING_OVER = "ceiling-over"
# How far each ceiling record sits from the door, in bytes of request body.
CEILING_MARGIN = 1024
CEILING_DEADLINE = 300.0
# The app that keeps an archived source's raw records.
ARCHIVER_SERVICE = "dfe-archiver"
# A recipe make reports as failed, which names the target and never the cause.
_MAKE_RECIPE_FAILED = re.compile(r"^make(\[\d+\])?: \*\*\* \[")


# --- console helpers ---------------------------------------------------------


def field_select(field: str) -> str:
    """The locator for the Ant Design select bound to the form field *field*."""
    return f'input[role="combobox"][id$="{field}"]'


def select_field(page, field: str, text: str) -> None:
    """Pick *text* from the Ant Design select bound to the form field *field*.

    By field rather than by position or label: the source form force-renders
    every tab, so the page's combobox order counts controls the operator cannot
    see, and a required field's label carries a `*` into its accessible name.
    Ant Design ids a Form.Item's control by its field path joined with `_`
    (`schema_meta_schema` for ``['schema', 'meta_schema']``).
    """
    page.locator(field_select(field)).first.click(timeout=STEP_TIMEOUT_MS)
    _pick_open_option(page, text)


def _pick_open_option(page, text: str) -> None:
    option = page.locator(
        ".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option-content",
        has_text=text,
    )
    option.first.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
    option.first.click(timeout=STEP_TIMEOUT_MS)


FAILURE_LINE_MAX = 240


def failure_line(exc: Exception) -> str:
    """The error's headline plus the call-log line that names the control it waited on.

    A Playwright timeout headline reads only "Locator.click: Timeout 30000ms
    exceeded."; the locator is on the first "waiting for" line of the call log.
    """
    lines = str(exc).splitlines() or [""]
    waiting = next((ln.strip(" -") for ln in lines[1:] if "waiting for" in ln), "")
    line = f"{type(exc).__name__}: {lines[0]}"
    if waiting:
        line = f"{line} ({waiting})"
    if len(line) > FAILURE_LINE_MAX:
        line = line[: FAILURE_LINE_MAX - 3] + "..."
    return line


def refusal(exc: Exception) -> str:
    """One line naming what the console could not do, for an api-fallback row."""
    return f"the console could not: {failure_line(exc)}"


def console_outcome(
    console_detail: str, refused: str, api_detail: str
) -> tuple[str, str]:
    """The (status, detail) a console-first step records.

    The console doing the work is the pass. A control the console does not have
    is a finding about the console, not a failed run, so the API does the work
    and the row says so -- which is what lets an older console still pass.

    Args:
        console_detail: What the console did, when it could.
        refused: Why it could not; empty when it did.
        api_detail: What the API did instead.

    Returns:
        The status and detail for ``Driver.record``.
    """
    if not refused:
        return "done", console_detail
    return "api-fallback", f"{api_detail} ({refused})"


def open_console(
    driver,
    engine: Engine,
    admin_user: str,
    password: str,
    org: str,
    first_user: str,
    new_password: str = "",
) -> None:
    """Sign in, completing the first-login wizard when the deployment still owes it.

    The wizard sits behind the login and holds the console there until it is
    finished, so a deployment nobody has onboarded has no Sources page for this
    suite to test against. The walk is the onboarding suite's own, not a second
    copy of it, and it records the login and each screen as it goes. So is the
    forced change of the admin's issued password, to ``new_password``.
    """
    status = setup_status(engine.base, engine.verify)
    if wizard.setup_complete(status):
        onboarding.sign_in_as_admin(driver, admin_user, password, new_password)
        driver.page.wait_for_url("**/sources", timeout=STEP_TIMEOUT_MS * 2)
        driver.record("login", "done", f"signed in as {admin_user}")
        return
    admin_password = onboarding.walk_wizard(
        driver,
        wizard.expected_slugs(
            wizard.engine_steps(status), wizard.pending_steps(status)
        ),
        org,
        first_user,
        password,
        password,
        admin_user,
        password,
        new_password,
    )
    # The wizard hands the console to the account it just made; the rest of this
    # run is the admin's, which is who its API calls are. The console sends a
    # signed-in session away from /login, so that session is dropped first.
    driver.page.context.clear_cookies()
    onboarding.sign_in(driver, admin_user, admin_password)
    driver.page.wait_for_url("**/sources", timeout=STEP_TIMEOUT_MS * 2)
    driver.record(
        "console", "done", f"the console opened for {admin_user} after the setup wizard"
    )


def open_console_settled(
    driver,
    engine: Engine,
    admin_user: str,
    password: str,
    org: str,
    first_user: str,
    new_password: str = "",
) -> None:
    """``open_console``, once more after Chrome's first-navigation certificate hiccup.

    Chrome reconfigures its certificate verifier right after launch and fails
    the first navigation with ERR_CERT_VERIFIER_CHANGED.
    """
    try:
        open_console(
            driver, engine, admin_user, password, org, first_user, new_password
        )
    except Exception as exc:
        if "ERR_CERT_VERIFIER_CHANGED" not in str(exc):
            raise
        driver.page.wait_for_timeout(3000)
        open_console(
            driver, engine, admin_user, password, org, first_user, new_password
        )


def sweep_strays(engine: Engine, verify: bool) -> str:
    """Remove sources an earlier run left behind, so this run starts clean.

    A name is this suite's only when it carries a run prefix and the hex a mint
    appends, so a source the deployment authored is never removed.
    """
    listing = engine.call("GET", "/sources")
    names = [str(item["name"]) for item in (listing.body or {}).get("items", [])]
    strays = [n for n in names if RUN_NAME.fullmatch(n)]
    removed = [
        remove_source(engine.base, verify, engine.token, n, 60.0) for n in strays
    ]
    return "; ".join(removed) if removed else "no strays"


# --- the source's own lifecycle ----------------------------------------------


def merged_deploy(engine: Engine, name: str, version: object) -> dict:
    """The deploy record the engine wrote when it applied a deploy whose review merged.

    A held deploy answers with the record as held, applied false. The engine
    applies it on its next converge tick and overwrites that record with what the
    apply did, so the topics and apps the deploy made are read from there.

    Args:
        engine: The engine client.
        name: The source.
        version: The version the held deploy named.

    Returns:
        The applied record, in the shape a direct deploy answers with.
    """
    current = engine.call("GET", f"/sources/{name}").body
    versions = current.get("versions") if isinstance(current, dict) else None
    record = ((versions or {}).get(str(version)) or {}).get("source_deployment")
    return dict(record or {"applied": True, "apps_synced": []})


def deploy(engine: Engine, name: str) -> dict:
    reply = engine.call("POST", f"/sources/{name}/deploy")
    if reply.settled is not None:
        return _applied(merged_deploy(engine, name, (reply.body or {}).get("version")))
    if reply.status in (502, 504):
        # A deploy commits to the deploy repo and reconciles the apps, which can
        # outlast a gateway's upstream timeout; the read-back is the verdict.
        until = time.monotonic() + 180
        while time.monotonic() < until:
            current = engine.call("GET", f"/sources/{name}")
            if current.status == 200 and current.body.get("deployed_version"):
                # No topic lists: the read-back cannot say which topics the deploy made.
                return {
                    "applied": True,
                    "apps_synced": [f"read back after a {reply.status}"],
                }
            time.sleep(5)
    if reply.status != 200 or not reply.body.get("applied"):
        raise RuntimeError(f"deploy did not apply: {reply.status} {reply.body}")
    return _applied(reply.body)


def _applied(body: dict) -> dict:
    """*body* once its deploy is known to have applied, refused when the apps could not follow."""
    if body.get("apps_sync_error"):
        raise RuntimeError(
            f"the apps could not follow the source: {body['apps_sync_error']}"
        )
    return body


def carries_bus(engine: Engine) -> bool | None:
    """Whether this deployment carries a Kafka bus, or None when the engine does not say."""
    reply = engine.call("GET", "/system/deployment")
    body = reply.body if reply.status == 200 and isinstance(reply.body, dict) else {}
    transports = body.get("transports")
    available = transports.get("available") if isinstance(transports, dict) else None
    if not isinstance(available, list):
        return None
    return "bus" in available


def topic_outcome(deployed: dict, bus: bool | None) -> tuple[str, str]:
    """The deploy row's status, and what it says about the source's Kafka topics.

    The engine never fails a deploy on a topic it could not create, so this row
    does. Otherwise the first sign is the receiver answering 503 for every record,
    because the topic it produces to does not exist.

    Args:
        deployed: The engine's deploy reply.
        bus: Whether the deployment carries a bus, or None when the engine did not say.

    Returns:
        The status and the topic half of the row's detail.
    """
    if "topics_ensured" not in deployed and "topics_failed" not in deployed:
        return "done", "topics not reported"
    ensured = sorted(deployed.get("topics_ensured") or [])
    failed = sorted(deployed.get("topics_failed") or [])
    if failed:
        return "failed", (
            f"topics NOT created {failed}: the broker refused them or could not be reached, "
            f"and the engine log has its reason; topics ensured {ensured}"
        )
    if bus and not ensured:
        return (
            "failed",
            "topics ensured []: this deployment carries a bus and the deploy made no topic for the source",
        )
    return "done", f"topics ensured {ensured}"


def record_deploy(driver, engine: Engine, name: str) -> dict:
    """The deploy step, and the body the steps after it read."""
    deployed = deploy(engine, name)
    status, topics = topic_outcome(deployed, carries_bus(engine))
    driver.record(
        "deploy",
        status,
        f"applied; {topics}; apps synced {deployed.get('apps_synced')}",
    )
    return deployed


def listed_apps(body: object) -> list[dict]:
    """The catalogue entries a GET /apps reply carries.

    The engine answers with a page, ``{"items": [...]}``. An engine from before
    that answered with the bare list.
    """
    entries = body.get("items") if isinstance(body, dict) else body
    return [entry for entry in entries or [] if isinstance(entry, dict)]


def wait_instance(
    engine: Engine, service: str, name: str, deadline: float
) -> tuple[str, bool]:
    """The instance the source owns appears in the apps list.

    The outcome comes back beside the line rather than being read back out of
    it, because a message is not a verdict.
    """
    until = time.monotonic() + deadline
    while True:
        apps = engine.call("GET", "/apps")
        entry = next(
            (a for a in listed_apps(apps.body) if a.get("service") == service), None
        )
        instances = [str(i) for i in (entry or {}).get("instances", [])]
        if name in instances:
            return f"{service}/{name} is an instance the engine knows", True
        if time.monotonic() >= until:
            return (
                f"no {service}/{name} instance after {deadline:.0f}s; instances: {instances}",
                False,
            )
        time.sleep(5)


def wait_reporting(
    engine: Engine, service: str, name: str, deadline: float
) -> tuple[str, dict]:
    """The instance is up and reporting telemetry through the engine.

    The status body comes back with the line, because ``reporting`` alone does
    not say whose telemetry answered it.
    """
    until = time.monotonic() + deadline
    last = ""
    while True:
        reply = engine.call("GET", f"/apps/{service}/{name}/status")
        if reply.status == 200 and reply.body.get("reporting"):
            uptime = int(reply.body.get("uptime_seconds") or 0)
            return f"{service}/{name} reporting after {uptime}s up", dict(reply.body)
        last = f"{reply.status} {reply.body}"
        if time.monotonic() >= until:
            return (
                f"{service}/{name} not reporting after {deadline:.0f}s; last {last[:160]}",
                {},
            )
        time.sleep(10)


# The otel tables live beside the data tables in the database this run was given,
# which is where the collector writes them. A hardcoded `otel` database reads as
# an empty result on every deployment that does not have one.
GAUGE_TABLE = "otel_metrics_gauge"


def gauge_samples(
    store: Datastore, service_name: str, metric: str, window_seconds: int
) -> tuple[int, int | None]:
    """Samples of one gauge for one telemetry name, and seconds since the last."""
    rows = store.query(
        "SELECT count(), toUInt32(dateDiff('second', max(TimeUnix), now())) "
        f"FROM {GAUGE_TABLE} "
        f"WHERE ServiceName = '{service_name}' AND MetricName = '{metric}' "
        f"AND TimeUnix >= now() - INTERVAL {window_seconds} SECOND"
    )
    if not rows or not rows[0]:
        return 0, None
    samples = int(rows[0][0])
    return samples, (int(rows[0][1]) if samples else None)


def idle_history(
    store: Datastore, service_name: str, window_seconds: int
) -> tuple[int, int | None]:
    """How many idle samples the instance published, and how many seconds since the last.

    scalo registers ``pipeline_idle`` only while the app has NO work, so the series
    starting and then stopping is the instance going from idle to working. Read out
    of the otel tables, which is where every other telemetry reading in this suite
    comes from.
    """
    return gauge_samples(store, service_name, "pipeline_idle", window_seconds)


def reporting_verdict(
    store: Datastore, service: str, detail: str, status: dict, window: int = IDLE_WINDOW
) -> tuple[str, str]:
    """The status a reporting wait earns, once the telemetry has been attributed.

    An app reports whether or not the instance this run created is doing any of
    the work, so ``reporting`` on its own says the container is up and nothing
    about this instance. What rules that out is the ``pipeline_idle`` series,
    which scalo publishes only while the app holds NO work.

    Which series carries it depends on the tier. On Kubernetes each instance is
    its own deployment and publishes under ``<app>-<instance>``. On Compose one
    container serves the app and every instance of it, so the only series that
    ever exists is the app's own -- and reading nothing there would make the row
    permanently ``unproven`` on that tier (#340). The app series IS the
    instance's series there, so it is read and the row says which one answered.

    Args:
        store: The datastore this run can read the otel tables from.
        service: The app the instance belongs to.
        detail: The line ``wait_reporting`` produced.
        status: The engine's status body for the instance.
        window: How many seconds back the series are read.

    Returns:
        The status and detail for ``Driver.record``.
    """
    if not status.get("reporting"):
        return "failed", detail
    telemetry = str(status.get("telemetry_name") or "")
    # One container per app: no per-instance series exists to prefer over it.
    shared = telemetry in ("", service)
    whose = (
        f"{service}, the app's own series -- one container serves every instance here"
        if shared
        else telemetry
    )
    if not store.host:
        return (
            "unproven",
            f"{detail}; no datastore access in this run, so an idle app reads the same",
        )
    try:
        if not store.table_exists(GAUGE_TABLE):
            return "unproven", (
                f"{detail}; {store.database}.{GAUGE_TABLE} is not in this run's reach, "
                "so the telemetry behind that answer cannot be read"
            )
        seen, _ = gauge_samples(store, telemetry or service, "info", window)
        samples, since = idle_history(store, telemetry or service, window)
    except Exception as exc:  # an unreadable otel table is the finding, not a traceback
        return (
            "unproven",
            f"{detail}; the otel tables did not answer: {type(exc).__name__}",
        )
    if not seen:
        # The engine answers `reporting` off max(TimeUnix), which ClickHouse
        # returns as the epoch rather than NULL when nothing matched, so the
        # series has to be looked for rather than taken on the engine's word.
        return "unproven", (
            f"{detail}; no {telemetry or service} series in {store.database}.{GAUGE_TABLE} "
            f"in the last {window}s, so the engine's answer is not backed by telemetry "
            "this run can see"
        )
    if samples >= seen:
        return "unproven", (
            f"{detail}; {telemetry or service} published {samples} pipeline_idle sample(s) "
            f"in the last {window}s"
            + (f", the last {since}s ago" if since is not None else "")
            + ", which is an app holding no work"
        )
    if samples:
        return "done", (
            f"{detail}; pipeline_idle in {samples} of {seen} sample(s) in the last {window}s, "
            f"so the app held work for the rest, read from {whose}"
        )
    return "done", (
        f"{detail}; no pipeline_idle sample in the last {window}s, read from {whose}"
    )


def record_instance_up(
    driver,
    engine: Engine,
    service: str,
    name: str,
    instance_step: str,
    instance_deadline: float,
    reporting_deadline: float,
) -> tuple[str, dict]:
    """Wait for the instance and for its first telemetry, recording the instance row.

    The reporting row is not recorded here. An instance that has had no records
    publishes ``pipeline_idle`` whatever its health, so ``record_reporting`` reads
    it once the run has fed the source.

    Returns:
        The line ``wait_reporting`` produced and the engine's status body.
    """
    detail, found = wait_instance(engine, service, name, instance_deadline)
    driver.record(instance_step, "done" if found else "failed", detail)
    return wait_reporting(engine, service, name, reporting_deadline)


def record_reporting(
    driver,
    store: Datastore,
    service: str,
    step: str,
    reported: tuple[str, dict],
    fed_at: float,
) -> None:
    """Record the reporting row from what the instance published since the feed began.

    Re-reads until an export shows the instance holding work, or the deadline
    passes with it idle, which stays ``unproven``.

    Args:
        driver: The run's driver.
        store: The datastore this run can read the otel tables from.
        service: The app the instance belongs to.
        step: The row to record.
        reported: What ``record_instance_up`` returned.
        fed_at: ``time.monotonic()`` when the feed began.
    """
    detail, status = reported
    until = time.monotonic() + WORK_DEADLINE
    while True:
        window = int(time.monotonic() - fed_at) + 1
        state, text = reporting_verdict(store, service, detail, status, window)
        if state != "unproven" or not store.host or time.monotonic() >= until:
            break
        time.sleep(WORK_POLL_SECONDS)
    driver.record(step, state, text)


def record_table(driver, store: Datastore, name: str) -> None:
    """The source's own table exists, when this run can read the datastore."""
    exists = store.table_exists(name) if store.host else None
    driver.record(
        "table",
        "done" if exists else ("skipped" if exists is None else "failed"),
        f"dfe.{name} {'exists' if exists else 'is missing'}"
        if exists is not None
        else "no datastore access in this run",
    )


# --- feeding and proving -----------------------------------------------------


def corpus_reader(engine_repo: Path) -> ModuleType:
    """dfe-engine's synthetic filebeat corpus and its reader, off the engine checkout.

    The reader owns the corpus file (``CORPUS``) and each module's data stream
    (``DATASETS``), so every pushed case reads the lines the engine's own e2e
    suite replays.
    """
    sys.path.insert(0, str(engine_repo))
    from tests.e2e import filebeat_corpus  # type: ignore[import-not-found]

    return filebeat_corpus


def corpus_lines(
    engine_repo: Path, per_module: int, modules: tuple[str, ...] = ()
) -> list[str]:
    """The raw log lines, unwrapped, for an agent that reads them off disk."""
    corpus = corpus_reader(engine_repo)
    items = corpus.samples(modules=modules or corpus.MODULES, limit=per_module)
    return [item.line for item in items]


def run_marker(run: str, kind: str) -> dict[str, str]:
    """The ``_e2e`` object one record carries: the run that sent it, and as what."""
    return {"run": run, "kind": kind}


def marked(run: str, kind: str) -> str:
    """The WHERE condition keeping the rows *run* sent as *kind*, read off ``_json``.

    By the field rather than by rows gained between two counts: a probe posted
    before a count can land after it, so a gain says nothing about whose rows
    arrived. Bounded on ``_timestamp_load``, the first sorting key, because
    rebuilding every row's JSON in a large dfe.main outlasts the query timeout.
    """
    return (
        f"_timestamp_load >= now() - INTERVAL {MARKED_WITHIN_HOURS} HOUR "
        f"AND JSONExtractString({RECORD_TEXT}, '{MARKER}', 'run') = '{run}' "
        f"AND JSONExtractString({RECORD_TEXT}, '{MARKER}', 'kind') = '{kind}'"
    )


def agent_envelope(line: str, tags: list[str], dataset: str) -> dict:
    """One vendor line as an Elastic Agent ships it, routed on ``data_stream.dataset``.

    Args:
        line: The vendor's own log line.
        tags: The record's tags, as dfe-engine's corpus wrapper mints them.
        dataset: The data stream the line belongs to.

    Returns:
        The body the receiver is posted.
    """
    return {
        "agent": {
            "type": beats.AGENT_TYPE,
            "name": AGENT_NAME,
            "version": beats.SHIPPER_VERSION,
        },
        "data_stream": {
            "dataset": dataset,
            "namespace": DATA_STREAM_NAMESPACE,
            "type": "logs",
        },
        "input": {"type": AGENT_INPUT},
        "message": line,
        "tags": tags,
    }


def corpus_bodies(
    engine_repo: Path,
    run: str,
    per_module: int,
    modules: tuple[str, ...] = (),
    kind: str = CORPUS,
) -> list[dict]:
    """The corpus lines a case feeds, each in the Elastic Agent envelope plus this run's marker.

    dfe-engine's wrapper mints each record's tags. The counts read the ``_e2e``
    marker instead, because the transform replaces the tags and keeps root fields.
    """
    corpus = corpus_reader(engine_repo)
    items = corpus.samples(modules=modules or corpus.MODULES, limit=per_module)
    if not items:
        return []
    wrapped = corpus.wrap_all(items, run=run)
    return [
        {
            **agent_envelope(item.line, record["tags"], corpus.DATASETS[item.module]),
            MARKER: run_marker(run, kind),
        }
        for item, record in zip(items, wrapped, strict=True)
    ]


def expected_carrying(
    engine_repo: Path,
    per_module: int,
    modules: tuple[str, ...],
    dotted: str,
) -> int:
    """How many of the lines a case feeds carry *dotted* in the corpus's own expected output.

    The wrapper keys each sample's expected events by the sample's name and reads
    a name's lines in order, so the n-th line a name contributes is graded against
    its n-th event. A line whose event has no such field is one the transform is
    not asked to set it on.

    Args:
        engine_repo: The dfe-engine checkout holding the corpus wrapper.
        per_module: Lines read per module, as the feed read them.
        modules: The modules the feed was narrowed to; empty is every one.
        dotted: The field, as a dotted path into the expected event.

    Returns:
        The count of fed lines whose expected event carries the field.
    """
    corpus = corpus_reader(engine_repo)
    wanted = modules or corpus.MODULES
    items = corpus.samples(modules=wanted, limit=per_module)
    expected = corpus.goldens(modules=wanted)
    seen: dict[str, int] = {}
    carrying = 0
    for item in items:
        ordinal = seen.get(item.name, 0)
        seen[item.name] = ordinal + 1
        events = expected.get(f"{item.name}-expected.json", {}).get("expected") or []
        node: object = events[ordinal] if ordinal < len(events) else None
        for key in dotted.split("."):
            node = node.get(key) if isinstance(node, dict) else None
        if node is not None:
            carrying += 1
    return carrying


def post_corpus(
    receiver_url: str,
    verify: bool,
    engine_repo: Path,
    run: str,
    per_module: int,
    modules: tuple[str, ...] = (),
    kind: str = CORPUS,
) -> int:
    """POST the corpus in the Elastic Agent envelope, one request per record.

    ``modules`` narrows the corpus to the modules a case's transform handles;
    empty is every module the wrapper names. ``kind`` is the role the marker
    gives every record, so a probe is never counted as corpus.
    """
    bodies = corpus_bodies(engine_repo, run, per_module, modules, kind)

    for body in bodies:
        request = urllib.request.Request(
            receiver_url,
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Content-Type": "application/json", **receiver_headers()},
        )
        # The receiver rolls onto a new rule mid-run, so a dropped connection
        # or a 5xx from a pod on its way out is retried; a 4xx is a rejection.
        until = time.monotonic() + INGEST_RETRY_WINDOW
        while True:
            try:
                with urllib.request.urlopen(
                    request, timeout=30, context=tls_context(verify)
                ) as response:
                    if response.status >= 300:
                        raise RuntimeError(
                            f"the receiver refused a record: {response.status}"
                        )
                break
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    raise RuntimeError(
                        f"the receiver rejected a record: {exc.code} {exc.read()[:200]!r}"
                    ) from exc
                if time.monotonic() >= until:
                    raise RuntimeError(
                        f"the receiver kept failing for {INGEST_RETRY_WINDOW:.0f}s: {exc.code}"
                    ) from exc
            except (urllib.error.URLError, ConnectionError, OSError) as exc:
                if time.monotonic() >= until:
                    raise RuntimeError(
                        f"the receiver never answered within {INGEST_RETRY_WINDOW:.0f}s: {exc}"
                    ) from exc
            time.sleep(2)
    return len(bodies)


def wait_routed(
    receiver_url: str,
    verify: bool,
    engine_repo: Path,
    store: Datastore,
    name: str,
    run: str,
    deadline: float,
    modules: tuple[str, ...] = (),
) -> str:
    """Probe until one of this run's probes actually reaches the source's table.

    Before the receiver has rolled onto the new rule the probes land in the
    catch-all, so the run's own payload is sent only once this returns.

    The proof is a probe row found by its marker, which the transform keeps.
    Each probe is marked as one, so the corpus count after this never takes a
    late probe for a corpus row. Either way the line ends on how many probes
    reached dfe.main: probes there mean the receiver had not taken the source's
    rule, and none there or in the source's table mean they were lost after it.
    """
    until = time.monotonic() + deadline
    passes = 0
    while True:
        post_corpus(receiver_url, verify, engine_repo, run, 1, modules, PROBE)
        passes += 1
        if store.scalar(
            f"SELECT count() FROM {table_ref(name)} WHERE {marked(run, PROBE)}"
        ):
            return (
                f"routed into dfe.{name} after {passes} probe pass(es), "
                f"{probes_in_main(store, run)}"
            )
        if time.monotonic() >= until:
            return (
                f"NOT routed into dfe.{name} within {deadline:.0f}s ({passes} probe passes), "
                f"{probes_in_main(store, run)}"
            )
        time.sleep(20)


def strayed_rows(store: Datastore, run_id: str, kind: str = CORPUS) -> int:
    """Rows of this run marked as *kind* that landed in the catch-all, found by the marker.

    Corpus rows by default. The first probes land in the catch-all by design,
    before the receiver rolls onto the new rule.
    """
    return store.scalar(f"SELECT count() FROM main WHERE {marked(run_id, kind)}")


def probes_in_main(store: Datastore, run_id: str) -> str:
    """How many of this run's probes reached dfe.main, as the routed row's last clause."""
    try:
        return f"{strayed_rows(store, run_id, PROBE)} probe(s) landed in dfe.main"
    except (
        RuntimeError,
        OSError,
        ValueError,
    ) as exc:  # Datastore.query's three ways to fail
        return f"dfe.main could not be read: {type(exc).__name__}"


def dataset_outcome(store: Datastore, table: str, dataset: str) -> tuple[str, str]:
    """The step result for every row in *table* carrying the dataset it is matched on.

    ``_json`` is the record as the loader took it, so a row without the field
    either reached the table some other way or lost it in the transform.

    Args:
        store: The datastore.
        table: The source's own table, which holds this run's rows alone.
        dataset: The ``data_stream.dataset`` value the source matches.

    Returns:
        The status and detail for ``Driver.record``.
    """
    total = store.scalar(f"SELECT count() FROM {table_ref(table)}")
    carrying = store.scalar(
        f"SELECT count() FROM {table_ref(table)} "
        f"WHERE JSONExtractString({RECORD_TEXT}, 'data_stream', 'dataset') = '{dataset}'"
    )
    detail = (
        f"{carrying} of {total} rows in dfe.{table} carry data_stream.dataset {dataset}"
    )
    return ("done" if total and carrying == total else "failed"), detail


def wait_rows(
    store: Datastore,
    table: str,
    wanted: int,
    deadline: float,
    where: str = "",
    interval: float = 5.0,
) -> int:
    """Rows in *table* meeting *where*, polled until *wanted* are there or the deadline passes."""
    clause = f" WHERE {where}" if where else ""
    until = time.monotonic() + deadline
    while True:
        found = store.scalar(f"SELECT count() FROM {table_ref(table)}{clause}")
        if found >= wanted or time.monotonic() >= until:
            return found
        time.sleep(interval)


# --- the record ceiling ------------------------------------------------------


def ceiling_body(run: str, kind: str, size: int) -> bytes:
    """A JSON record of exactly *size* bytes, marked as *kind*, matching no source's rule.

    Raises:
        ValueError: When *size* is smaller than the record's own framing.
    """
    shell = {MARKER: run_marker(run, kind), "message": ""}
    framing = len(json.dumps(shell).encode())
    if size < framing:
        raise ValueError(
            f"a {size}-byte record cannot hold its own {framing}-byte framing"
        )
    return json.dumps({**shell, "message": "x" * (size - framing)}).encode()


def post_body(
    receiver_url: str,
    verify: bool,
    body: bytes,
    window: float = INGEST_RETRY_WINDOW,
    headers: tuple[str, ...] = (),
) -> int:
    """POST one body at the receiver and return its status, retrying only what is not an answer.

    *headers* are sent beside the JSON content type, each as ``Name: value``.

    Through curl with ``Expect: 100-continue``, because the receiver refuses an
    oversize body on its Content-Length before reading it, and a client that
    sends the body anyway can be reset mid-send and never see the 413.

    A 4xx is the receiver's verdict and returns at once. A 5xx or no answer is a
    pod on its way out, retried for *window* seconds.

    Raises:
        RuntimeError: When curl is not on PATH, or the receiver never answers.
    """
    curl = shutil.which("curl")
    if curl is None:
        raise RuntimeError(
            "the record-ceiling step posts through curl, which is not on PATH"
        )
    extra: list[str] = []
    for header in headers:
        extra += ["-H", header]
    # Read from a file so the token stays out of the process list.
    auth = "".join(f"{name}: {value}\n" for name, value in receiver_headers().items())
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".headers"
    ) as header_file:
        header_file.write(auth)
        header_file.flush()
        if auth:
            extra += ["-H", f"@{header_file.name}"]
        return _post_with_curl(curl, extra, receiver_url, verify, body, window)


def _post_with_curl(
    curl: str,
    extra: list[str],
    receiver_url: str,
    verify: bool,
    body: bytes,
    window: float,
) -> int:
    """Run one curl POST, retrying a 5xx or no answer for *window* seconds."""
    argv = [
        curl,
        "-sS",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "--max-time",
        "60",
        "-X",
        "POST",
        "-H",
        "Content-Type: application/json",
        "-H",
        "Expect: 100-continue",
        *extra,
        "--data-binary",
        "@-",
        *([] if verify else ["--insecure"]),
        receiver_url,
    ]
    until = time.monotonic() + window
    while True:
        done = subprocess.run(
            argv, input=body, capture_output=True, check=False, timeout=90
        )
        status = int(done.stdout or b"0")
        if 0 < status < 500 or (status and time.monotonic() >= until):
            return status
        if time.monotonic() >= until:
            why = done.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"the receiver never answered within {window:.0f}s: {why}"
            )
        time.sleep(2)


def ceiling_outcome(
    door: int, over_status: int, under_status: int, under_landed: int, over_landed: int
) -> tuple[str, str]:
    """The step result for one record over the receiver's door and one under it.

    Over must be refused with 413 and never land. Under must be accepted and land
    in dfe.main, which is the proof that every hop behind the door, the broker
    topic included, takes a record the door admits.
    """
    over, under = door + CEILING_MARGIN, door - CEILING_MARGIN
    detail = (
        f"door {door} bytes: {over}-byte record answered {over_status}, {over_landed} landed; "
        f"{under}-byte record answered {under_status}, {under_landed} landed in dfe.main"
    )
    refused = over_status == 413 and over_landed == 0
    # At least once, so a redelivered copy is not a failure.
    admitted = 200 <= under_status < 300 and under_landed >= 1
    return ("done" if refused and admitted else "failed"), detail


def record_ceiling(
    driver,
    store: Datastore,
    receiver_url: str,
    verify: bool,
    run: str,
    door: int,
    deadline: float = CEILING_DEADLINE,
) -> None:
    """Send one record just over the receiver's door and one just under, and prove where each went.

    The under record names no dataset, so it lands in the catch-all whatever
    the source routes. A door of 0 is a run that asked for the step to be left
    out.
    """
    if not receiver_url or door <= 0:
        why = (
            "no receiver URL"
            if not receiver_url
            else "--receiver-door-bytes 0 leaves it out"
        )
        driver.record("record-ceiling", "skipped", why)
        return
    over_status = post_body(
        receiver_url, verify, ceiling_body(run, CEILING_OVER, door + CEILING_MARGIN)
    )
    under_status = post_body(
        receiver_url, verify, ceiling_body(run, CEILING_UNDER, door - CEILING_MARGIN)
    )
    wanted = 1 if 200 <= under_status < 300 else 0
    under_landed = (
        wait_rows(store, "main", wanted, deadline, marked(run, CEILING_UNDER))
        if wanted
        else 0
    )
    over_landed = store.scalar(
        f"SELECT count() FROM main WHERE {marked(run, CEILING_OVER)}"
    )
    driver.record(
        "record-ceiling",
        *ceiling_outcome(door, over_status, under_status, under_landed, over_landed),
    )


# --- the archive -------------------------------------------------------------


def archiver_runs(engine: Engine) -> bool:
    """Whether this deployment runs a dfe-archiver to keep an archived source's records.

    The engine lists every catalogued app whether or not it is deployed, so the
    instances decide: the Compose slim tier lists dfe-archiver with none. A
    source asking to be archived there is refused at its receiver on every
    record, because the copy it sends to the archiver has nowhere to land.
    """
    reply = engine.call("GET", "/apps")
    if reply.status != 200:
        raise RuntimeError(
            f"the engine did not list its apps: {reply.status} {reply.body}"
        )
    return any(
        entry.get("service") == ARCHIVER_SERVICE and bool(entry.get("instances"))
        for entry in listed_apps(reply.body)
    )


def in_archiver(prefix: list[str], script: str) -> tuple[int, str]:
    """Run *script* under a shell inside the archiver, wherever it runs.

    The prefix is the whole of what makes this k8s or Compose: `kubectl exec
    deploy/dfe-archiver --` or `docker exec dfe-archiver`. Nothing else in this
    step knows which one it is.
    """
    done = subprocess.run(
        [*prefix, "sh", "-c", script], capture_output=True, text=True, check=False
    )
    return done.returncode, (done.stdout or done.stderr).strip()


def archive_directory(prefixes: list[list[str]]) -> tuple[str, str]:
    """The local directory the archiver writes to, or why this step cannot run.

    Read from the container rather than passed in, so the runner carries no
    second copy of a path the chart owns.
    """
    for prefix in prefixes:
        code, out = in_archiver(prefix, "printenv DFE_ARCHIVER_DESTINATION")
        if code != 0 or not out:
            continue
        if not out.startswith("file://"):
            return (
                "",
                f"destination {out} is not local disk; this step proves the file path only",
            )
        return out[len("file://") :], ""
    return "", "the archiver names no destination, so it archives nothing"


def wait_archived(
    prefixes: list[list[str]], directory: str, name: str, deadline: float
) -> tuple[str, bool]:
    """Files under the run's own landing topic, polled until the archiver flushes.

    The topic directory carries the source name, which is minted per run, so a
    file below it belongs to this run and nothing else. Its CONTENT is
    zstd-compressed and the image ships no decompressor, so the proof is the
    path and a non-zero size. Every replica is asked: the consumer group splits
    the topic's partitions, so the run's records are archived by whichever
    replicas hold them.
    """
    topic = f"{name}_land"
    # -printf is GNU findutils, which every DFE app image carries (debian-slim).
    script = f"find {directory}/{topic} -type f -size +0c -printf '%s %p\\n'"
    until = time.monotonic() + deadline
    while True:
        found: list[str] = []
        for prefix in prefixes:
            code, out = in_archiver(prefix, script)
            if code == 0:
                found += [line for line in out.splitlines() if line.strip()]
        if found:
            total = sum(int(line.split(" ", 1)[0]) for line in found)
            return (
                f"{len(found)} file(s) across {len(prefixes)} replica(s), {total} bytes "
                f"under {topic}, first {found[0].split(' ', 1)[1]}",
                True,
            )
        if time.monotonic() >= until:
            return (
                f"no archive file under {directory}/{topic} on any of {len(prefixes)} "
                f"replica(s) within {deadline:.0f}s",
                False,
            )
        time.sleep(15)


def record_archive(driver, archive_exec: list[list[str]], name: str) -> None:
    """The archive step, shared by every case: the source's own landing topic on disk."""
    if not archive_exec:
        driver.record(
            "archived", "skipped", "no --archive-exec: nothing to look inside"
        )
        return
    directory, refused = archive_directory(archive_exec)
    if refused:
        driver.record("archived", "skipped", refused)
        return
    detail, wrote = wait_archived(archive_exec, directory, name, ARCHIVE_DEADLINE)
    driver.record("archived", "done" if wrote else "failed", detail)


_HINT_SERVICE = re.compile(r"SERVICES=(\S+)")
_LEGACY_RESTART = "docker compose restart "


def hinted_service(hint: str) -> str:
    """The Compose service one engine restart hint names, empty when it names none.

    appconfig.RESTART_HINT and RECREATE_HINT name it as ``make apply
    SERVICES=<service>``. An engine from before that ended the hint on
    ``docker compose restart <service>``. A ``not run:`` note and the bare
    ``removal required: make apply`` name no service, so nothing is restarted for them.
    """
    found = _HINT_SERVICE.search(hint)
    if found:
        return found.group(1)
    if _LEGACY_RESTART in hint:
        return hint.rsplit(" ", 1)[-1]
    return ""


def reply_hints(body: object) -> list[str]:
    """The restart commands one engine reply carries, empty when it names none."""
    if not isinstance(body, dict):
        return []
    return [str(hint) for hint in body.get("restart_required") or [] if hint]


def refused_line(reply: subprocess.CompletedProcess[str]) -> str:
    """The line a refused restart said why on, bounded for the step table.

    The last line make prints is its own summary of which recipe failed, and the
    first is whatever the target printed before it started, so neither names the
    cause. The last line that is not a recipe summary does.
    """
    said = (reply.stderr or "").strip() or (reply.stdout or "").strip()
    lines = [line.strip() for line in said.splitlines() if line.strip()]
    if not lines:
        return f"exit {reply.returncode} and nothing printed"
    causes = [line for line in lines if not _MAKE_RECIPE_FAILED.match(line)]
    line = (causes or lines)[-1]
    if len(line) > FAILURE_LINE_MAX:
        line = line[: FAILURE_LINE_MAX - 3] + "..."
    return line


def restart_outcome(prefix: list[str], reported: list[str]) -> tuple[str, str]:
    """Restart the apps the engine says cannot take a write where they stand.

    The engine computes this, so the runner does not have to: a hint appears only
    where the engine renders the app's config itself -- a Compose deployment that
    named a config directory -- and only where the write changed something the
    running process cannot pick up. A Kubernetes deploy therefore reports none,
    because the chart's checksum rolls the pod.

    Without it the app takes the new file and goes on consuming the topics it
    started with, so the source it was just given never moves a record.

    Args:
        prefix: The --restart-exec command prefix, split.
        reported: The hints the engine's replies carried.

    Returns:
        The status and detail of the restart step.
    """
    hints = sorted({str(hint) for hint in reported if hint})
    services = sorted({hinted_service(hint) for hint in hints} - {""})
    # Notes the engine attaches about other apps and sources, never a command to run.
    noted = [hint for hint in hints if not hinted_service(hint)]
    aside = f"; not commands, so not run: {noted}" if noted else ""
    if not services:
        return "skipped", f"the engine reports every write taken where it stands{aside}"
    if not prefix:
        commands = [hint for hint in hints if hinted_service(hint)]
        return (
            "failed",
            f"{len(services)} app(s) need restarting and this run was given no --restart-exec: {commands}",
        )
    done = []
    for service in services:
        reply = subprocess.run(
            [*prefix, service],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        done.append(
            f"{service} {'restarted' if reply.returncode == 0 else f'REFUSED: {refused_line(reply)}'}"
        )
    return (
        "done" if all("restarted" in entry for entry in done) else "failed"
    ), "; ".join(done) + aside


def apply_restarts(driver, prefix: list[str], reported: list[str]) -> None:
    """Record :func:`restart_outcome` as the run's restart step."""
    driver.record("restart", *restart_outcome(prefix, reported))


# --- HyperDX -----------------------------------------------------------------


def hyperdx_teams_holding(engine: Engine, name: str) -> tuple[list[str], int, str]:
    """Teams carrying the HyperDX source *name*, how many hold any, and why not.

    The engine reads this back off the fork, so it is the fork's own account of
    where the source landed rather than the deploy's word for it.
    """
    reply = engine.call("GET", "/hyperdx/sources")
    if reply.status == 404:
        return [], 0, "this engine build has no HyperDX source listing"
    if reply.status != 200:
        return [], 0, f"the listing answered {reply.status}"

    teams = (reply.body or {}).get("teams") or []
    holding = [
        str(team.get("team_name") or team.get("team"))
        for team in teams
        if any(source.get("name") == name for source in team.get("sources") or [])
    ]
    with_any = sum(1 for team in teams if team.get("sources"))
    return holding, with_any, ""


def assert_hyperdx_source(engine: Engine, name: str) -> tuple[str, str]:
    """The step result for `name` being present on the teams a human reads from."""
    holding, with_any, refused = hyperdx_teams_holding(engine, name)
    if refused:
        return "skipped", refused
    if holding:
        return (
            "done",
            f"HyperDX source {name} on {len(holding)} team(s): {', '.join(holding)}",
        )
    if with_any == 0:
        # A team is created on first HyperDX sign-in and gets its ClickHouse
        # connection with it, so a deployment nobody has signed into has no team
        # for the source to land on and the write had nowhere to go.
        return (
            "skipped",
            "no HyperDX team holds any DFE source yet; nobody has signed in",
        )
    return (
        "failed",
        f"no HyperDX team carries {name}, though {with_any} hold other DFE sources",
    )


def assert_hyperdx_source_gone(
    engine: Engine, name: str, deadline: float
) -> tuple[str, str]:
    """The step result for `name` being off every team after teardown.

    The listing is read until the source goes or *deadline* seconds pass, because
    a delete held for review leaves HyperDX to the engine's next converge tick.
    """
    started = time.monotonic()
    while True:
        holding, _, refused = hyperdx_teams_holding(engine, name)
        if refused:
            return "skipped", refused
        waited = time.monotonic() - started
        if not holding:
            return (
                "done",
                f"HyperDX source {name} is gone from every team after {waited:.0f}s",
            )
        if waited >= deadline:
            return (
                "failed",
                f"HyperDX source {name} still on {', '.join(holding)} "
                f"{deadline:.0f}s after the delete",
            )
        time.sleep(review.POLL_SECONDS)


def record_hyperdx_source(driver, engine: Engine, name: str, deployed: dict) -> None:
    """Read the source back off the fork rather than trusting the deploy's own report.

    The deploy counts what it wrote, the listing says what is there, and only the
    second is what a human opens HyperDX to.
    """
    state, detail = assert_hyperdx_source(engine, name)
    if state == "failed" and deployed.get("hyperdx_source_error"):
        detail = f"{detail}; the deploy said: {deployed['hyperdx_source_error']}"
    driver.record("hyperdx-source", state, detail)


# --- the console's Observe page ----------------------------------------------

# The rows were fed minutes ago and HyperDX searches the last fifteen by default,
# so the wait is for the query to run, not for data to arrive.
OBSERVE_DEADLINE = 90.0
# What the frame's results table shows once a search has ended. The results count
# is no evidence: HyperDX keeps the last search's count on screen while the next
# one runs, and shows a failed search as 0 Results.
RESULT_ROW = '[data-testid="search-results-table"] [data-testid^="table-row-"]'
NO_RESULTS = "db-row-table-no-results"
CHART_ERROR = "chart-error-state"
ERROR_LABEL = "Error Message:"
# Where the frame sends every ClickHouse query.
QUERY_PATH = "/clickhouse-proxy"
# The search page's where box, by the test id HyperDX's own page objects drive it by.
# Only the Lucene box carries it.
WHERE_INPUT = "search-input"
# The language switch beside the where box, present in both languages. The fork
# opens the box on SQL for a profile that never chose (SearchWhereInput.tsx).
WHERE_SWITCH = "where-language-switch"
WHERE_LANGUAGE_LABEL = "Query language"
LUCENE = "Lucene"


class SearchError(Exception):
    """An Observe search that errored, or ended without the rows it should show."""


def observe_outcome(
    name: str,
    frame_url: str,
    blocked: str,
    picked: bool,
    found: bool,
    detail: str,
    marker: str = "",
) -> tuple[str, str]:
    """The step result for the console's Observe search over *name*.

    Args:
        name: The source the search should show rows for.
        frame_url: Where the HyperDX frame ended up; a chrome-error URL is a frame the browser refused.
        blocked: The console's own error line when it refused the frame.
        picked: Whether the frame's source picker offered the source.
        found: Whether the search showed the rows it should.
        detail: What the search showed, or why it stopped.
        marker: The term the search was narrowed to; empty searches every row.

    Returns:
        The status and detail for ``Driver.record``.
    """
    if not frame_url or frame_url.startswith("chrome-error://"):
        return (
            "failed",
            f"the HyperDX frame did not load ({blocked or 'no frame on the page'})",
        )
    if not picked:
        # A refusal in *detail* is the exception that stopped the pick, and it
        # names the cause where "does not offer" alone would hide it.
        why = f" ({detail})" if detail else ""
        return "failed", f"the frame's source picker does not offer {name}{why}"
    searched = f"{name} for {marker}" if marker else name
    return "done" if found else "failed", f"Observe search over {searched}: {detail}"


def hyperdx_frame(page):
    """The HyperDX frame the console embeds, once the browser has settled it."""
    page.locator("iframe").first.wait_for(state="attached", timeout=STEP_TIMEOUT_MS)
    handle = page.locator("iframe").first.element_handle()
    frame = handle.content_frame() if handle else None
    if frame is not None and not frame.url.startswith("chrome-error://"):
        frame.wait_for_load_state("domcontentloaded", timeout=STEP_TIMEOUT_MS)
    return frame


def where_on_lucene(frame) -> None:
    """Put the frame's where box on Lucene, where a bare term searches the source's implicit column."""
    switch = frame.get_by_test_id(WHERE_SWITCH).first
    switch.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
    language = switch.get_by_label(WHERE_LANGUAGE_LABEL)
    if language.input_value(timeout=STEP_TIMEOUT_MS).strip() == LUCENE:
        return
    language.click(timeout=STEP_TIMEOUT_MS)
    # The dropdown is portalled out of the switch, so its option is found from the frame.
    option = frame.get_by_role("option", name=LUCENE, exact=True)
    option.click(timeout=STEP_TIMEOUT_MS)
    # An open dropdown covers the box it is about to fill.
    option.wait_for(state="hidden", timeout=STEP_TIMEOUT_MS)


def search_results(frame, name: str, marker: str = "") -> tuple[bool, bool, str]:
    """Pick *name* in the frame's source picker, and search it for *marker*.

    A search for a word no row carries goes first. It must end empty, which
    clears the table, so a row the second search shows is that search's own.

    Args:
        frame: The HyperDX frame the console embeds.
        name: The source to pick.
        marker: A term to type in the where box; empty searches every row.

    Returns:
        Whether the picker offered the source, whether the search showed its
        rows, and what it showed or why it stopped.
    """
    if not pick_source(frame, name):
        return False, False, ""
    absent = f"absent{uuid.uuid4().hex[:16]}"
    try:
        run_search(frame, absent)
        wait_no_rows(frame, absent)
        run_search(frame, marker)
        rows = wait_found(frame, marker)
    except SearchError as exc:
        return True, False, str(exc)
    except (
        Exception
    ) as exc:  # a timeout after the pick is the search failing, not the picker
        return True, False, refusal(exc)
    return True, True, f"{rows} row(s) on screen, and none for {absent}"


def pick_source(frame, name: str) -> bool:
    """Pick *name* in the frame's source picker; False when the picker does not offer it."""
    picker = frame.get_by_placeholder("Data Source")
    picker.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
    # The frame fills its source list after the page paints, so an empty picker
    # is one still loading, and a picker already on this source has nothing to pick.
    until = time.monotonic() + SOURCE_LIST_WAIT_S
    while not picker.input_value().strip() and time.monotonic() < until:
        time.sleep(SOURCE_LIST_POLL_S)
    if picker.input_value().strip() != name:
        picker.click(timeout=STEP_TIMEOUT_MS)
        # The dropdown lists nothing until the frame's source list arrives, and a
        # name typed before then filters an empty list.
        try:
            frame.get_by_role("option").first.wait_for(
                state="visible", timeout=STEP_TIMEOUT_MS
            )
        except Exception:  # an empty list is decided by count() below, not this wait
            pass
        picker.fill(name)
        option = frame.get_by_role("option").filter(has_text=name)
        # count() takes no auto-wait, so right after fill() it can read the dropdown
        # before a slow render populates it. A genuinely absent option still falls
        # through to the count() check below.
        try:
            option.first.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
        except Exception:  # absence is decided by count() below, not this wait
            pass
        if not option.count():
            return False
        option.first.click(timeout=STEP_TIMEOUT_MS)
    return True


def asks_for(request, term: str) -> bool:
    """Whether *request* is a ClickHouse query from the frame that carries *term*."""
    if QUERY_PATH not in request.url:
        return False
    body = (request.post_data_buffer or b"").decode("utf-8", errors="replace")
    # HyperDX can search with a regex, which puts backslashes inside a term such as an address.
    asked = f"{unquote(request.url)}\n{body}".replace("\\", "")
    return term.replace("\\", "") in asked


def run_search(frame, term: str) -> None:
    """Put *term* in the where box and press Run.

    A *term* is one no search in this frame has used, so its query is never
    served from the frame's cache and ClickHouse's reply to it is waited for.

    Raises:
        SearchError: ClickHouse refused the query.
    """
    where_on_lucene(frame)
    where = frame.get_by_test_id(WHERE_INPUT)
    where.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)

    def submit() -> None:
        where.fill(term, timeout=STEP_TIMEOUT_MS)
        # The box's suggestion popover sits over the Run button until it is dismissed.
        where.press("Escape")
        run = frame.get_by_role("button", name="Run", exact=True)
        run.click(timeout=STEP_TIMEOUT_MS)

    if not term:
        submit()
        return
    with frame.page.expect_response(
        lambda response: asks_for(response.request, term),
        timeout=OBSERVE_DEADLINE * 1000,
    ) as replied:
        submit()
    reply = replied.value
    if not reply.ok:
        said = " ".join(reply.text().split())[:300]
        raise SearchError(f"the search for {term} got HTTP {reply.status}: {said}")


def query_error(frame) -> str:
    """The query error the frame shows, or an empty string."""
    label = frame.get_by_text(ERROR_LABEL, exact=True)
    if label.count():
        shown = label.first.locator("xpath=following-sibling::*[1]")
    else:
        shown = frame.get_by_test_id(CHART_ERROR)
        if not shown.count():
            return ""
    return " ".join(shown.first.inner_text(timeout=2000).split())[:300] or ERROR_LABEL


def wait_no_rows(frame, term: str) -> None:
    """Wait for the search for *term* to end with no rows.

    Raises:
        SearchError: The frame showed a query error, or rows were still there at the deadline.
    """
    until = time.monotonic() + OBSERVE_DEADLINE
    while True:
        if error := query_error(frame):
            raise SearchError(f"the search for {term} failed: {error}")
        if frame.get_by_test_id(NO_RESULTS).count():
            return
        if time.monotonic() >= until:
            rows = frame.locator(RESULT_ROW).count()
            raise SearchError(
                f"the search for {term}, which no row carries, did not end empty: {rows} row(s) on screen"
            )
        time.sleep(1)


def wait_found(frame, marker: str) -> int:
    """Wait for the search to show a row, one holding *marker* when there is one, and count the rows on screen.

    Raises:
        SearchError: The frame showed a query error, or no such row by the deadline.
    """
    until = time.monotonic() + OBSERVE_DEADLINE
    while True:
        if error := query_error(frame):
            raise SearchError(f"the search failed: {error}")
        rows = frame.locator(RESULT_ROW).all_inner_texts()
        if any(marker in row for row in rows):
            return len(rows)
        if time.monotonic() >= until:
            what = f"none holding {marker}" if rows else "no result"
            raise SearchError(f"{len(rows)} row(s) on screen, {what}")
        time.sleep(1)


# Padding either side of a run's own event times in the Observe search window.
OBSERVE_WINDOW_MARGIN_MS = 60_000


def observe_window(store: Datastore, name: str, run: str) -> tuple[int, int] | None:
    """The epoch-ms span of *run*'s corpus rows in *name* by event time, padded, or None when it has none.

    HyperDX searches on ``_timestamp``, the event time a transform parses, which
    for a replayed corpus can be months before the rows were received.
    """
    where = marked(run, CORPUS)
    low = store.scalar(
        f"SELECT toUnixTimestamp64Milli(min(_timestamp)) FROM {table_ref(name)} WHERE {where}"
    )
    high = store.scalar(
        f"SELECT toUnixTimestamp64Milli(max(_timestamp)) FROM {table_ref(name)} WHERE {where}"
    )
    if low <= 0 or high <= 0:
        return None
    return low - OBSERVE_WINDOW_MARGIN_MS, high + OBSERVE_WINDOW_MARGIN_MS


def observe_url(ui: str, window: tuple[int, int] | None) -> str:
    """The console's Observe search, over *window* when given. The console passes from and to on to HyperDX."""
    base = f"{ui}/observe/search"
    return f"{base}?from={window[0]}&to={window[1]}" if window else base


def record_observe(
    driver, name: str, marker: str = "", window: tuple[int, int] | None = None
) -> None:
    """Open the console's Observe search on the source and see its rows.

    The console iframes HyperDX from a second origin, so this one step meets
    what a tester meets: the embed's frame-ancestors, the login shared across
    the two origins, and the source's own view, together. A *marker* narrows
    the search to the rows that carry it, and *window* sets its time range.
    """
    page = driver.page
    blocked: list[str] = []

    def on_console(message) -> None:
        if message.type == "error" and "frame-ancestors" in message.text:
            blocked.append(message.text.splitlines()[0])

    page.on("console", on_console)
    frame_url, picked, found, detail = "", False, False, ""
    try:
        page.goto(
            observe_url(driver.ui, window),
            wait_until="domcontentloaded",
            timeout=STEP_TIMEOUT_MS * 2,
        )
        frame = hyperdx_frame(page)
        frame_url = frame.url if frame is not None else ""
        if frame is not None and not frame_url.startswith("chrome-error://"):
            picked, found, detail = search_results(frame, name, marker)
    except Exception as exc:
        detail = refusal(exc)
    finally:
        page.remove_listener("console", on_console)
    driver.record(
        "observe",
        *observe_outcome(
            name, frame_url, "; ".join(blocked), picked, found, detail, marker
        ),
    )
