#  Project:      dfe-infra
#  File:         tests/test_acceptance_xdr.py
#  Purpose:      The xdr replay suite against an HTTP stand-in for the engine,
#                the receiver and the datastore.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2027 HYPERI PTY LIMITED
"""Every record here is made up, on example.com names."""

import gzip
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))

from acceptance.xdr import events, judge, run  # noqa: E402

RULE = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"
TITLE = "Made Up Rule"
NOW = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)


def slice_events() -> list[dict]:
    """Two events a platform, the first of each the one to detect."""
    made = []
    for platform in events.FORMS:
        for number in (1, 2):
            at = f"2026-03-01T10:00:0{number}.250Z"
            host = f"{platform}.example.com"
            text = f"{host} at {at} audit(1772359200.123:7) built 2020-01-01T00:00:00Z"
            event = {
                "id": f"{platform}-{number}",
                "platform": platform,
                "time": at,
                "host": host,
                "dataset": f"{platform}.audit",
                "source": {"type": "file", "name": "made"},
                "event": {"message": text, "deep": [{"computer": host}]},
            }
            if platform == "linux":
                event["syslog"] = {"pri": 134, "tag": "auditd ", "message": text}
            if platform == "macos":
                names = {"app": "hyperi-audit", "msgid": "made"}
                event["syslog"] = {"pri": 182, **names, "message": text}
            made.append(event)
    return made


def write_slice(root: Path, made: list[dict], fire: list[str]) -> Path:
    """Write *made* and an answer for each id in *fire* under *root*."""
    rows = [{"event": name, "rule": RULE, "title": TITLE} for name in fire]
    path = root / events.EXPECTED_FILE
    path.parent.mkdir(parents=True)
    answers = {"events": "made.jsonl", "must_fire": rows, "judged": [RULE, OTHER]}
    path.write_text(json.dumps(answers))
    lines = "".join(json.dumps(event) + "\n" for event in made)
    (path.parent / "made.jsonl").write_text(lines)
    return root


class Stack:
    """A stand-in for the stack, which *fault* breaks in one way."""

    def __init__(self, fault: str = "") -> None:
        self.fault = fault
        self.calls: list[str] = []
        self.hosts: list[str] = []
        self.installed = fault == "installed"
        self.sinks: dict[str, str] = {}
        self.alerted: set[str] = set()
        self.blips = 2 if fault == "blip" else 0
        self.syslog_on = False

    def engine(self, method: str, path: str, body: dict) -> tuple[int, object]:
        """Answer one engine call."""
        self.calls.append(f"{method} {path}")
        if path.endswith("/login"):
            return 200, {"access_token": "made-up"}
        if path == "/packs/xdr":
            version = "1" if self.installed else None
            return 200, {"installed_version": version, "orgs": ["acceptance"]}
        if path == "/apps":
            return 200, {"items": [{"service": "dfe-receiver", "instances": ["one"]}]}
        if path.startswith("/apps/") and method in ("PUT", "DELETE"):
            self.syslog_on = method == "PUT"
        if method == "POST" and path == "/alerts/destinations":
            self.sinks[body["name"].split("-")[-1]] = body["url"]
        if path.endswith("/executions"):
            if self.blips:
                self.blips -= 1
                return 503, {}
            self.alert(path.split("/")[2].removeprefix("feeds_"))
            return 200, {"items": [{"fire": time.time() + 9999, "error": None}]}
        if path.startswith("/hunts/feeds_") and method == "GET":
            source = path.removeprefix("/hunts/feeds_")
            rules = [{"rule_name": f"{source}_{RULE}_abc123", "held": None}]
            return 200, {"rules": [] if self.fault == "no-rule" else rules}
        return 200, {"counts": None}

    def alert(self, platform: str) -> None:
        """Post the platform's alert once, as its hunt's first fire does."""
        if platform in self.alerted or self.fault == "no-alert":
            return
        if (platform, self.fault) == ("linux", "one-silent"):
            return
        self.alerted.add(platform)
        named = "and 1 more" if self.fault == "cut-alert" else f"- high: {TITLE} (1)"
        text = {"title": "Made", "message": f"Hunt\n\n{named}"}
        data = json.dumps(text).encode()
        url = self.sinks[platform].replace("json", "http", 1)
        urllib.request.urlopen(urllib.request.Request(url, data), timeout=5).close()

    def rows(self, sql: str) -> list[list]:
        """Answer one datastore query from the hosts the receiver took."""
        if "system.tables" in sql:
            return [[1]]
        table = re.search(r"FROM `(windows|linux|macos)`", sql)[1]
        mine = [host for host in self.hosts if f"-{table}-" in host]
        if "matched_uuid" not in sql:
            copies = 2 if self.fault == "stored-twice" else 1
            return [[h, copies] for h in mine[self.fault == "lost-row" :]]
        first = int(mine[0][-5:])
        count = {"twice": 2, "stored-twice": 2, "undetected": 0}.get(self.fault, 1)
        fired = [host for host in mine if count and int(host[-5:]) == first]
        hits = [[f"{table}_{RULE}_abc123", TITLE, host, count] for host in fired]
        if self.fault in ("noisy", "newer"):
            quiet = next(host for host in mine if int(host[-5:]) != first)
            item = OTHER if self.fault == "noisy" else "not-in-the-answers"
            hits.append([f"{table}_{item}_abc123", "Other Rule", quiet, 1])
        return hits


@pytest.fixture
def serve() -> Iterator:
    """Serve a Stack on one port: /ingest, the engine's API, and ClickHouse at /."""
    servers = []

    def start(stack: Stack) -> str:
        class Handler(BaseHTTPRequestHandler):
            def answer(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                status, body = 200, {}
                if self.path == "/ingest":
                    lines = gzip.decompress(raw).splitlines()
                    status = 503 if stack.fault == "receiver-down" else 202
                    status = 400 if stack.fault == "refused" and lines else status
                    stack.hosts += [json.loads(line)["host"]["name"] for line in lines]
                elif self.path.startswith("/?"):
                    body = {"data": stack.rows(raw.decode())}
                else:
                    sent = json.loads(raw) if raw else {}
                    path = self.path.removeprefix("/api/v1")
                    status, body = stack.engine(self.command, path, sent)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            do_GET = do_POST = do_PUT = do_DELETE = answer  # noqa: N815

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def syslog(stack: Stack) -> int:
        class Lines(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                found = re.findall(
                    r"xdr\w+-\w+-syslog-\d{5}", self.rfile.read().decode()
                )
                stack.hosts += dict.fromkeys(found) if stack.syslog_on else ()

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Lines)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1]

    start.syslog = syslog
    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("fault", "restart", "code", "says"),
    [
        ("", "true", 0, "restart  *done"),
        ("installed", "true", 0, "it was installed already"),
        ("", "", 3, "SKIPPED, not passed: restart"),
        ("", "false", 1, "the command exited 1"),
        ("receiver-down", "true", 1, "/ingest answered 503: set DFE_E2E_RECEIVER_URL"),
        ("refused", "true", 1, "windows agent records 1 to 2: .* answered 400"),
        ("no-rule", "true", 1, rf"\['{TITLE}'\] to run in feeds_windows"),
        ("lost-row", "true", 1, r"event windows-1 \(line 1\) has no row in windows"),
        ("undetected", "true", 1, rf"{RULE}\) on event windows-1 .* 0 detections"),
        (
            "twice",
            "true",
            1,
            rf"{RULE}\) on event windows-1 .* 2 detections from 1 stored",
        ),
        ("stored-twice", "true", 0, "1 pairs, each once a stored row at most"),
        ("newer", "true", 0, "the answers don't cover did: Other Rule"),
        ("noisy", "true", 1, r"Other Rule .* event windows-2 .* a normal event"),
        ("blip", "true", 0, "each fired after the last row landed"),
        ("cut-alert", "true", 0, "0 rules named, 3 only counted"),
        ("one-silent", "true", 1, rf"no alert names {TITLE}"),
        ("no-alert", "true", 1, rf"no alert names {TITLE}"),
    ],
)
def test_run(serve, tmp_path, capsys, fault, restart, code, says) -> None:
    """Each fault fails its own row, and the teardown runs whatever happened."""
    fire = [f"{name}-1" for name in events.FORMS]
    root = write_slice(tmp_path, slice_events(), fire)
    stack = Stack(fault)
    url = serve(stack)
    port = free_port()
    env = {
        "DFE_E2E_ENGINE_URL": url,
        "DFE_E2E_RECEIVER_URL": f"{url}/ingest",
        "DFE_E2E_ADMIN_PASSWORD": "made-up",
        "DFE_E2E_CH_HOST": "127.0.0.1",
        "DFE_E2E_CH_PORT": url.rsplit(":", 1)[1],
    }
    flags = ["--samples", str(root), "--listener-url", f"http://127.0.0.1:{port}"]
    flags += ["--restart-cmd", restart, "--shots-dir", str(tmp_path), "--poll", "0.01"]
    flags += ["--syslog-host", "127.0.0.1", "--syslog-port", str(serve.syslog(stack))]
    for name in ("ready", "send", "store", "hunt", "alert", "undo"):
        flags += [f"--{name}-timeout", "0.3"]
    assert run.run(run.build_parser({}).parse_args(flags), env) == code
    assert re.search(says, capsys.readouterr().out)
    removed = "POST /packs/xdr/remove" in stack.calls
    assert removed is (fault not in ("installed", "receiver-down"))
    links = [c.split(" ")[1] for c in stack.calls if c.startswith("PUT /hunts/")]
    named = [link.split("/")[-1] for link in links]
    made = [*links, *(f"/alerts/destinations/{name}" for name in named)]
    assert all(f"DELETE {path}" in stack.calls for path in made)
    assert not stack.syslog_on


def free_port() -> int:
    """Return a port nothing listens on, below the range the kernel hands out itself."""
    for port in range(20000 + os.getpid() % 10000, 32000):
        try:
            with ThreadingHTTPServer(("127.0.0.1", port), BaseHTTPRequestHandler):
                return port
        except OSError:
            continue
    raise RuntimeError("no free port under 32000")


def test_alert_counts_are_kept_apart() -> None:
    """Two alerts cut the same way, or another platform's, excuse no extra rule."""
    rules = {"windows": {events.Rule(str(n), f"Rule {n}") for n in range(3)}}
    with judge.Alerts("127.0.0.1", 0) as alerts:
        alerts.texts["windows"] += ["Hunt\n\n- high: Rule 0 (4)\nand 1 more"] * 2
        alerts.texts["linux"].append("Hunt\n\nand 5 more")
    assert {rule.item for rule in judge.unalerted(rules, alerts)} == {"1", "2"}
    rules["windows"].remove(events.Rule("2", "Rule 2"))
    assert judge.alerted(rules, alerts).detail == "1 rules named, 1 only counted"


def test_a_secret_never_reaches_the_progress_lines(capsys) -> None:
    """An engine answer that repeats the password is printed without it."""
    engine = run.Engine("http://127.0.0.1:1", "admin", "made-up-secret")
    args = run.build_parser({}).parse_args([])
    corpus = events.Corpus((), {}, frozenset())
    store = run.Datastore("127.0.0.1", 1, "default")
    replay = run.Replay(args, engine, store, corpus, "xdrmade")
    replay.record("login", "failed", "400 for made-up-secret")
    assert capsys.readouterr().err == "  login: failed: 400 for [redacted]\n"


@pytest.mark.parametrize(("status", "kept"), [(504, 1), (409, 0)])
def test_undo_of_a_failed_write(serve, status, kept) -> None:
    """A write the engine may still have applied is undone, one it turned down isn't."""
    stack = Stack()
    stack.engine = lambda method, path, body: (
        (200, {"access_token": "made-up"}) if path.endswith("/login") else (status, {})
    )
    engine = run.Engine(serve(stack), "admin", "made-up")
    args = run.build_parser({}).parse_args([])
    corpus = events.Corpus((), {}, frozenset())
    replay = run.Replay(
        args, engine, run.Datastore("127.0.0.1", 1, "default"), corpus, "xdrmade"
    )
    with pytest.raises(run.StopError):
        replay.ask("install", "POST", "/x", {}, ("removed", "DELETE", "/x"))
    assert len(replay.undo) == kept


def test_plan(tmp_path) -> None:
    """Times move with their gaps, hosts take the marker, and each form keeps its frame."""
    corpus = events.load(write_slice(tmp_path, slice_events(), ["linux-1"]))
    sends = events.plan(corpus, "xdrmade", NOW)
    assert len({one.host for one in sends}) == len(sends) == 10
    assert all(one.host.startswith("xdrmade-") for one in sends)
    assert not any(b"example.com" in one.body for one in sends)
    assert [one.event_id for one in sends if one.expected] == ["linux-1"] * 2
    agent, syslog, later, _ = (one for one in sends if one.platform == "linux")
    record = json.loads(agent.body)
    assert record["time"] == "2027-01-02T03:04:03.250000Z"
    assert json.loads(later.body)["time"] == "2027-01-02T03:04:04.250000Z"
    assert record["_tags"]["hyperi"]["dataset"] == "linux.audit"
    assert "2027-01-02T03:04:03.250Z" in record["event"]["message"]
    assert "built 2020-01-01T00:00:00Z" in record["event"]["message"]
    assert "audit(1772359200" not in record["event"]["message"]
    assert syslog.body.startswith(
        f"<134>Jan  2 03:04:03 {syslog.host} auditd {syslog.host} at".encode()
    )
    mac = next(o for o in sends if (o.platform, o.form) == ("macos", "syslog"))
    head = f"<182>1 2027-01-02T03:04:03.250000Z {mac.host} hyperi-audit - made - "
    assert mac.body.startswith(head.encode())


@pytest.mark.parametrize(
    ("change", "fire", "says"),
    [
        ({}, ["absent"], "must_fire names absent"),
        ({}, [], "needs events that must be detected"),
        ({"platform": "plan9"}, ["linux-1"], "the platform 'plan9'"),
        ({"time": "2026-03-01T10:00:00"}, ["linux-1"], "no offset"),
        ({"id": "linux-1"}, ["linux-1"], "repeats the id"),
        ({"host": ""}, ["linux-1"], "has no host"),
        ({"syslog": {"message": "made"}}, ["linux-1"], "no pri, message or app"),
    ],
)
def test_load_refuses(tmp_path, change, fire, says) -> None:
    """A slice the run can't judge is refused before anything is sent."""
    made = slice_events()
    made[0] |= change
    with pytest.raises(ValueError, match=says):
        events.load(write_slice(tmp_path, made, fire))


def test_dry_run_through_dfe_ops(tmp_path) -> None:
    """The dry run lists every send and its answer, and needs no deployment."""
    root = write_slice(tmp_path, slice_events(), ["macos-2"])
    command = [sys.executable, str(SCRIPTS / "dfe-ops"), "acceptance", "--suite"]
    command += ["xdr", "--", "--dry-run", "--samples", str(root)]
    # An empty PATH holds no kubectl, so a run that isn't dry reaches no cluster.
    done = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": ""},
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert f"line 6 macos syslog event macos-2: {TITLE} ({RULE})" in done.stdout
    assert "line 1 windows agent event windows-1: no rule" in done.stdout
    assert "10 records, 2 detections expected" in done.stdout
