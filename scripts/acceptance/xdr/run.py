#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         acceptance/xdr/run.py
#  Purpose:      Install the xdr pack, send recorded endpoint events as their
#                shippers do, and hold the detections and alerts to known answers.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2027 HYPERI PTY LIMITED
#
#  Usage:
#    python3 scripts/acceptance/xdr/run.py --samples /path/to/sample-data \
#        --listener-url http://this-host.example:9099
#    (the engine, receiver, datastore and login come from the DFE_E2E_* env
#     that dfe-ops acceptance --suite xdr exports)
"""xdr.run -- the order the detection replay happens in."""

import argparse
import http.client
import os
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from acceptance.clients import Datastore, Engine
from acceptance.onboarding.wizard import StepResult, redact
from acceptance.source import steps, syslog
from acceptance.source.listener import Listener
from acceptance.source.run import report
from acceptance.xdr import events, judge

PACK = "/packs/xdr"
#: The table a hunt writes to when it names none.
RESULTS_TABLE = "detection"
#: How long after a hunt's own log buffer a fire must come to have read every row.
FIRE_MARGIN = 60
DONE = (200, 201, 202, 204)
WANTED = ("DFE_E2E_ENGINE_URL", "DFE_E2E_RECEIVER_URL", "DFE_E2E_ADMIN_PASSWORD")
#: What a call raises when its far end is busy, restarting or gone.
UNREACHED = (OSError, RuntimeError, ValueError, http.client.HTTPException)
LASTING = (
    "These stay after the run: the rows it sends, their detections, and the tables "
    "and Kafka topics of any source the pack creates."
)


class StopError(RuntimeError):
    """The run can't go on. Holds the failed row's slug and detail."""


def exit_code(rows: Sequence[StepResult]) -> int:
    """0 when every row passed, 1 when one failed, 3 when none failed and one was skipped."""
    states = {row.status for row in rows}
    if "failed" in states:
        return 1
    return 0 if states <= {"done", "kept"} else 3


class Replay:
    """One run: its rows, and the calls that put back what it made."""

    def __init__(
        self,
        args: argparse.Namespace,
        engine: Engine,
        store: Datastore,
        corpus: events.Corpus,
        marker: str,
    ) -> None:
        """Hold the run's parts, and the slice's rules by platform."""
        self.args, self.engine, self.store = args, engine, store
        self.corpus, self.marker = corpus, marker
        self.rows: list[StepResult] = []
        self.undo: list[tuple[str, str, str]] = []
        # A Listener writes its rows through its run's driver.
        self.driver = self
        self.listener = Listener(
            "receiver-syslog", syslog.SYSLOG_SWITCHES, syslog.SYSLOG_ENV
        )
        self.rules: dict[str, set[events.Rule]] = {}
        for event in corpus.events:
            rules = self.rules.setdefault(event["platform"], set())
            rules.update(corpus.expected.get(event["id"], ()))

    def record(self, slug: str, status: str, detail: str) -> None:
        """Add a row and print it."""
        self.rows.append(StepResult(slug, status, detail))
        self.say(f"{slug}: {status}: {detail}")

    def say(self, text: str) -> None:
        """Print *text* as progress, without the run's secrets."""
        print(f"  {redact(text, self.secrets())}", file=sys.stderr)

    def secrets(self) -> tuple[str, ...]:
        """The passwords and tokens the run holds now."""
        engine = self.engine
        receiver = os.environ.get("DFE_E2E_RECEIVER_TOKEN", "")
        held = (engine.password, engine.new_password, engine.token)
        return (*held, self.store.password, receiver)

    def ask(
        self,
        slug: str,
        method: str,
        path: str,
        body: object = None,
        undo: tuple[str, str, str] | None = None,
    ) -> dict:
        """Make one engine call, raising StopError on any status but a 2xx.

        *undo* is kept unless the engine turned the call down, since a call that
        timed out can still have been applied.
        """
        if undo:
            self.undo.append(undo)
        reply = self.engine.call(method, path, body)
        if undo and 400 <= reply.status < 500:
            self.undo.remove(undo)
        if reply.status not in DONE:
            said = f"{method} {path} answered {reply.status}: {reply.body}"
            raise StopError(slug, said)
        return reply.body if isinstance(reply.body, dict) else {}

    def wait(self, what: str, seconds: float, lacking: Callable[[], str]) -> str:
        """Poll until *lacking* returns nothing, returning what it still said at the deadline."""

        def still() -> str:
            try:
                return lacking()
            except UNREACHED as exc:
                return f"{type(exc).__name__}: {exc}"

        end, said = time.monotonic() + seconds, ""
        while why := still():
            if why != said:
                self.say(f"waiting for {what}: {why}")
                said = why
            if time.monotonic() >= end:
                return f"waited {seconds:g}s for {what}: {why}"
            time.sleep(self.args.poll)
        return ""

    def install(self, door: events.Door) -> None:
        """Check each part is there, then install the pack unless it is."""
        pack = self.ask("engine-with-xdr-pack", "GET", PACK)
        status = events.post(door.url, door.verify, [])
        if status in (401, 403, 404, 405) or status >= 500:
            fix = "set DFE_E2E_RECEIVER_URL to its /ingest, and DFE_E2E_RECEIVER_TOKEN"
            raise StopError("receiver", f"{door.url} answered {status}: {fix}")
        org, orgs = self.args.org, pack.get("orgs") or []
        if not pack.get("installed_version"):
            body = {"orgs": [org], "parameters": {}}
            undo = ("pack-removed", "POST", f"{PACK}/remove")
            self.ask("install", "POST", f"{PACK}/install", body, undo)
            self.record("install", "done", f"installed for {org}")
        elif org in orgs:
            self.record("install", "done", "it was installed already, so it stays")
        else:
            raise StopError("install", f"installed for {orgs}: pass one as --org")
        if why := self.wait("the rules", self.args.ready_timeout, self.not_ready):
            raise StopError("rules", why)
        self.record("rules", "done", "every expected rule is in its platform's hunt")

    def not_ready(self) -> str:
        """Name the first table, group, hunt or expected rule that isn't there yet."""
        group = self.engine.call("GET", "/rule-groups/xdr-core")
        if group.status != 200:
            return f"rule group xdr-core ({group.status})"
        counts = f"group counts {group.body}"
        for platform, rules in self.rules.items():
            if not self.store.table_exists(platform):
                return f"table {platform}"
            hunt = self.engine.call("GET", f"/hunts/feeds_{platform}")
            if hunt.status != 200:
                return f"hunt feeds_{platform} ({hunt.status}), {counts}"
            on = [
                rule["rule_name"].lower()
                for rule in hunt["rules"]
                if not rule.get("fault")
                and self.args.org not in (rule.get("held") or {})
            ]
            off = [r.title for r in rules if not any(r.item in name for name in on)]
            if off:
                return f"{sorted(off)} to run in feeds_{platform}, {counts}"
        return ""

    def aim_alerts(self) -> None:
        """Point each platform's hunt at its own address on the suite's listener."""
        # The engine takes an HTTP listener as json://.
        base = self.args.listener_url.replace("http", "json", 1).rstrip("/")
        for platform in self.rules:
            name = f"{self.marker}-{platform}"
            body = {"name": name, "url": f"{base}/{platform}"}
            path = f"/alerts/destinations/{name}"
            undo = (f"{platform}-destination-removed", "DELETE", path)
            self.ask("destination", "POST", "/alerts/destinations", body, undo)
            link = f"/hunts/feeds_{platform}/alert-destinations/{name}"
            undo = (f"{platform}-destination-unlinked", "DELETE", link)
            self.ask("destination", "PUT", link, undo=undo)
        self.record("destination", "done", f"one for each of {len(self.rules)} hunts")

    def open_syslog(self, sends: Sequence[events.Send]) -> None:
        """Switch the receiver's syslog listener on when a record goes that way."""
        if not any(one.form == "syslog" for one in sends):
            return
        hints = self.listener.open(self)
        if hints is None:
            raise StopError("syslog", "the receiver's listener didn't open")
        status, said = steps.restart_outcome(shlex.split(self.args.restart_exec), hints)
        if status == "failed":
            raise StopError("syslog", said)

    def send(self, door: events.Door, sends: Sequence[events.Send]) -> None:
        """Send both halves with the restart between them."""
        middle = len(sends) // 2
        for slug, half in (("send-1", sends[:middle]), ("send-2", sends[middle:])):
            for what, batch in door.batches(half):
                # Delivery is at least once, so a batch whose answer was lost goes again.
                if why := self.wait(what, self.args.send_timeout, batch):
                    raise StopError(slug, why)
            self.record(slug, "done", f"{len(half)} records")
            if slug == "send-1":
                self.restart(shlex.split(self.args.restart_cmd))

    def restart(self, command: Sequence[str]) -> None:
        """Run *command* and wait for the engine, or say the step was skipped."""
        if not command:
            self.record("restart", "skipped", "no --restart-cmd given")
            return
        code = subprocess.run(command, check=False, timeout=600).returncode
        if code:
            raise StopError("restart", f"the command exited {code}")

        def down() -> str:
            status = self.engine.call("GET", PACK).status
            return "" if status == 200 else f"it answers {status}"

        if why := self.wait("the engine after the restart", 300, down):
            raise StopError("restart", why)
        self.record("restart", "done", "the command exited 0 and the engine answers")

    def results(self, sends: Sequence[events.Send], alerts: judge.Alerts) -> None:
        """Wait for the rows, a fire of each hunt over them and the alerts, then judge."""

        def unstored() -> str:
            held = judge.stored(self.store, list(self.rules), self.marker)
            gone = len(judge.missing(sends, held))
            return f"{gone} of {len(sends)} records not stored" if gone else ""

        def unnamed() -> str:
            left = [rule.title for rule in judge.unalerted(self.rules, alerts)]
            return f"{sorted(left)} in no alert" if left else ""

        late = self.wait("the rows", self.args.store_timeout, unstored)
        self.record("rows", "failed" if late else "done", late or "every record landed")
        loaded, tables, fires = time.time(), {}, {}
        for platform in self.rules:
            hunt = self.ask("hunts", "GET", f"/hunts/feeds_{platform}")
            tables[platform] = hunt.get("global_target_table_name") or RESULTS_TABLE
            fires[platform] = loaded + (hunt.get("log_buffer") or 0) + FIRE_MARGIN
        late = self.wait(
            "the hunts", self.args.hunt_timeout, lambda: self.unfired(fires)
        )
        said = late or "each fired after the last row landed"
        self.record("hunts", "failed" if late else "done", said)
        self.wait("the alerts", self.args.alert_timeout, unnamed)
        held = judge.stored(self.store, list(self.rules), self.marker)
        found = judge.detected(self.store, tables, self.marker)
        rows = judge.verdict(sends, held, found, self.corpus)
        for row in (*rows, judge.alerted(self.rules, alerts)):
            self.record(row.slug, row.status, row.detail)

    def unfired(self, fires: Mapping[str, float]) -> str:
        """Name the hunts with no clean execution since the time *fires* gives each."""
        late = []
        for platform, after in fires.items():
            page = self.ask("hunts", "GET", f"/hunts/feeds_{platform}/executions")
            errors = [x.get("error") for x in page["items"] if x["fire"] >= after]
            if None not in errors:
                late.append(f"feeds_{platform} {errors or 'has not fired yet'}")
        return ", ".join(late)

    def put_back(self) -> None:
        """Undo what the run made, newest first, a failure never stopping the rest."""
        for slug, method, path in reversed(self.undo):
            if slug == "pack-removed" and self.args.keep:
                self.record(slug, "kept", "--keep leaves the pack installed")
                continue

            def refused(method: str = method, path: str = path) -> str:
                reply = self.engine.call(method, path)
                gone = reply.status in (*DONE, 404)
                return "" if gone else f"{reply.status} {reply.body}"

            why = self.wait(slug, self.args.undo_timeout, refused)
            self.record(slug, "failed" if why else "done", why or path)
        if self.listener.is_open:
            try:
                row = self.listener.close(self)
            except UNREACHED as exc:
                row = StepResult("receiver-syslog-restored", "failed", str(exc))
            self.record(row.slug, row.status, row.detail)

    def walk(self, door: events.Door) -> None:
        """Run every step, a failure ending them and never the teardown."""
        try:
            port = self.args.listener_port or urlsplit(self.args.listener_url).port
            with judge.Alerts(self.args.listener_bind, port or 80) as alerts:
                try:
                    self.install(door)
                    self.aim_alerts()
                    sends = events.plan(self.corpus, self.marker, datetime.now(UTC))
                    self.open_syslog(sends)
                    self.send(door, sends)
                    self.results(sends, alerts)
                finally:
                    self.put_back()
        except StopError as exc:
            self.record(exc.args[0], "failed", exc.args[1])
        except (*UNREACHED, LookupError, subprocess.SubprocessError) as exc:
            self.record("run", "failed", f"{type(exc).__name__}: {exc}")


def preview(sends: Sequence[events.Send]) -> str:
    """Every send and what it must set off, by id alone."""
    lines = []
    for one in sends:
        rules = ", ".join(f"{rule.title} ({rule.item})" for rule in one.expected)
        name = f"line {one.line} {one.platform} {one.form} event {one.event_id}"
        lines.append(f"{name}: {rules or 'no rule'}")
    pairs = sum(len(one.expected) for one in sends)
    return "\n".join([*lines, f"{len(sends)} records, {pairs} detections expected"])


def run(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Replay the slice and return the exit code."""
    marker, began = f"xdr{uuid.uuid4().hex[:10]}", datetime.now(UTC)
    try:
        corpus = events.load(Path(args.samples))
    except ValueError as exc:
        print(f"xdr: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(preview(events.plan(corpus, marker, began)))
        return 0
    unset = [name for name in WANTED if not env.get(name)]
    if unset or not args.listener_url.startswith("http://"):
        wanted = unset or "--listener-url to an http:// URL"
        print(f"xdr: set {wanted}", file=sys.stderr)
        return 2
    url, receiver, password = (env[name] for name in WANTED)
    user = env.get("DFE_E2E_ENGINE_USER", "admin")
    changed = env.get("DFE_E2E_ADMIN_NEW_PASSWORD", "")
    engine = Engine(url, user, password, not args.insecure, new_password=changed)
    store = Datastore.from_env(env)
    prefix = tuple(shlex.split(args.syslog_exec))
    lines = (args.syslog_host, args.syslog_port, prefix)
    replay = Replay(args, engine, store, corpus, marker)
    engine.rows = replay.rows
    print(f"xdr: run {marker}. {LASTING}", file=sys.stderr)
    replay.walk(events.Door(receiver, not args.insecure, *lines))
    secrets = (password, *replay.secrets())
    print(report(replay.rows, Path(args.shots_dir), secrets=secrets))
    if skipped := [row.slug for row in replay.rows if row.status == "skipped"]:
        print(f"\nSKIPPED, not passed: {', '.join(skipped)}")
    span = f"{began:%Y-%m-%dT%H:%M:%SZ} to {datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"
    print(f"\nmarker {marker}, {span}")
    return exit_code(replay.rows)


def build_parser(env: Mapping[str, str]) -> argparse.ArgumentParser:
    """The suite's flags, whose defaults come from *env*."""
    listener = "this machine as the hunt runner reaches it, such as http://host:9099"
    restart = "restarts the engine or hunt runner halfway, and returns once it's back"
    compose = "prefix that restarts a Compose app whose config changed"
    flags = (
        ("--samples", env.get("DFE_E2E_SAMPLES", "."), "sample-data checkout"),
        ("--org", env.get("DFE_E2E_ORG", "acceptance"), "org to install for"),
        ("--listener-url", env.get("DFE_E2E_LISTENER_URL", ""), listener),
        ("--listener-bind", "0.0.0.0", "address the listener binds"),  # noqa: S104
        ("--listener-port", 0, "port the listener binds, when not the URL's"),
        ("--restart-cmd", env.get("DFE_E2E_RESTART_CMD", ""), restart),
        ("--restart-exec", "", compose),
        ("--syslog-host", "dfe-receiver", "the receiver's syslog host"),
        ("--syslog-port", 514, "the receiver's TCP syslog port"),
        ("--syslog-exec", "", "prefix that runs bash where that port is reachable"),
        ("--ready-timeout", 1800.0, "seconds for the rules to run"),
        ("--send-timeout", 300.0, "seconds for the receiver to take each batch"),
        ("--store-timeout", 600.0, "seconds for the rows to land"),
        ("--hunt-timeout", 1200.0, "seconds for the hunts to fire"),
        ("--alert-timeout", 300.0, "seconds for the alerts to arrive"),
        ("--undo-timeout", 120.0, "seconds for each removal"),
        ("--poll", 10.0, "seconds between polls"),
        ("--shots-dir", ".tmp/xdr", "where the report goes"),
    )
    parser = argparse.ArgumentParser(
        prog="xdr", formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    for flag, default, text in flags:
        parser.add_argument(flag, type=type(default), default=default, help=text)
    for flag, text in (
        ("--keep", "leave the pack installed"),
        ("--dry-run", "print the sends and their answers, then stop"),
        ("--insecure", "accept an untrusted certificate"),
    ):
        parser.add_argument(flag, action="store_true", help=text)
    return parser


if __name__ == "__main__":
    sys.exit(run(build_parser(os.environ).parse_args(), os.environ))
