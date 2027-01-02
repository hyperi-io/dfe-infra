#  Project:      dfe-infra
#  File:         acceptance/xdr/events.py
#  Purpose:      Read the replay slice, move its events to now under the run's
#                marker, and send them as hyperi-agent and syslog do.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2027 HYPERI PTY LIMITED
"""xdr.events -- what the replay sends, and how."""

import gzip
import json
import re
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from acceptance.clients import receiver_headers, tls_context
from acceptance.source import syslog

#: The answer file in a sample-data checkout, which names its events file.
EXPECTED_FILE = Path("slices") / "xdr-replay.v1.expect.json"
#: Every way in the suite covers. Windows has no syslog edge integration.
FORMS = {
    "windows": ("agent",),
    "linux": ("agent", "syslog"),
    "macos": ("agent", "syslog"),
}
REQUIRED = ("id", "platform", "time", "host", "dataset", "source", "event")
BATCH = 100
DELIVERED = (200, 201, 202, 204)
#: A time in an event this far from the event's own is a fact about a file, not the clock.
NEAR = timedelta(days=1)
ISO_TIME = re.compile(
    r"(?<!\d)(\d{4}-\d\d-\d\d)([T ])(\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:?\d\d)?(?!\d)"
)
AUDIT_TIME = re.compile(r"(?<=audit\()\d{10}(?=[.:])")


@dataclass(frozen=True, slots=True)
class Rule:
    """One rule the slice must set off, by its id in the feed and its title."""

    item: str
    title: str


@dataclass(frozen=True, slots=True)
class Corpus:
    """The slice's events in file order, the rules each must set off, and every rule id judged."""

    events: tuple[dict, ...]
    expected: Mapping[str, tuple[Rule, ...]]
    judged: frozenset[str]


@dataclass(frozen=True, slots=True)
class Send:
    """One event in one shipper's form, under a host name no other send has."""

    line: int
    event_id: str
    platform: str
    form: str
    host: str
    body: bytes
    expected: tuple[Rule, ...]


def load(samples: Path) -> Corpus:
    """Read the answer file and the events it names.

    Raises:
        ValueError: A file is missing or malformed, or an answer names no event.
    """
    path = samples / EXPECTED_FILE
    try:
        answers = json.loads(path.read_text(encoding="utf-8"))
        text = (path.parent / Path(answers["events"]).name).read_text(encoding="utf-8")
        # Not splitlines(), which also breaks on a separator inside a JSON string.
        events = [json.loads(line) for line in text.split("\n") if line.strip()]
        pairs = [
            (row["event"], Rule(row["rule"].lower(), row["title"]))
            for row in answers["must_fire"]
        ]
        judged = frozenset(rule.lower() for rule in answers["judged"])
    except OSError as exc:
        raise ValueError(
            f"{exc.filename} can't be read: point --samples at a sample-data checkout that has it"
        ) from exc
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError(f"{path} or its events file is malformed: {exc!r}") from exc
    if "" in judged or any("" in (rule.item, rule.title) for _, rule in pairs):
        raise ValueError(f"{path} holds an empty rule id or title")
    _check(events)
    known = {event["id"] for event in events}
    expected: dict[str, tuple[Rule, ...]] = {}
    for event_id, rule in pairs:
        if event_id not in known:
            raise ValueError(
                f"must_fire names {event_id}, which the slice doesn't hold"
            )
        expected[event_id] = (*expected.get(event_id, ()), rule)
    if not expected or len(expected) == len(known):
        raise ValueError("the slice needs events that must be detected and normal ones")
    return Corpus(tuple(events), expected, judged)


def _check(events: Sequence[dict]) -> None:
    """Raise ValueError on the first event the senders can't carry."""
    seen = set()
    for line, event in enumerate(events, 1):
        absent = [key for key in REQUIRED if not event.get(key)]
        if absent:
            raise ValueError(f"event {line} has no {', '.join(absent)}")
        if event["platform"] not in FORMS:
            raise ValueError(f"event {line} has the platform {event['platform']!r}")
        if event["id"] in seen:
            raise ValueError(f"event {line} repeats the id {event['id']}")
        if datetime.fromisoformat(event["time"]).tzinfo is None:
            raise ValueError(f"event {line} has a time with no offset")
        header = event.get("syslog")
        if header and not (
            {"pri", "message"} <= header.keys()
            and ("app" in header or "msgid" not in header)
        ):
            raise ValueError(
                f"event {line} has a syslog form with no pri, message or app"
            )
        seen.add(event["id"])


def _shift_text(text: str, near: datetime, seconds: int) -> str:
    """Move every time in *text* that is near the event's own by *seconds*."""

    def moved(match: re.Match[str]) -> str:
        day, gap, clock, fraction, offset = match.groups()
        try:
            at = datetime.fromisoformat(f"{day}T{clock}{offset or '+00:00'}")
        except ValueError:
            return match[0]
        if abs(at - near) > NEAR:
            return match[0]
        at += timedelta(seconds=seconds)
        return f"{at:%Y-%m-%d}{gap}{at:%H:%M:%S}{fraction or ''}{offset or ''}"

    text = ISO_TIME.sub(moved, text)
    return AUDIT_TIME.sub(lambda match: str(int(match[0]) + seconds), text)


def _rewrite(value: Any, near: datetime, seconds: int, old: str, new: str) -> Any:
    """Return *value* with its times moved and its host renamed, at any depth."""
    if isinstance(value, dict):
        return {k: _rewrite(v, near, seconds, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_rewrite(item, near, seconds, old, new) for item in value]
    if not isinstance(value, str):
        return value
    named = rf"(?<![\w.-]){re.escape(old)}(?![\w-])"
    renamed = re.sub(named, new, value, flags=re.IGNORECASE)
    return _shift_text(renamed, near, seconds)


def _stamp(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def _agent_body(event: dict, body: object, at: datetime, host: str, seq: int) -> bytes:
    """One record as hyperi-agent's http sink writes it."""
    source = event["source"]
    host_id = uuid.uuid5(uuid.NAMESPACE_DNS, host).hex
    record = {
        "id": uuid.uuid4().hex,
        "time": _stamp(at),
        "collected": _stamp(at),
        "host": {"id": host_id, "name": host, "os": event["platform"]},
        "agent": {"id": host_id, "version": "0.6.7"},
        "source": source,
        "_tags": {"hyperi": {"product": "hyperi-agent", "dataset": event["dataset"]}},
        "stream": f"{source['type']}:{source.get('name', '')}",
        "seq": seq,
        "event": body,
    }
    return json.dumps(record, ensure_ascii=False).encode()


def _syslog_body(header: dict, message: str, at: datetime, host: str) -> bytes:
    """One message under RFC 5424 where the slice gives a msgid, else RFC 3164."""
    pri = f"<{header['pri']}>"
    if header.get("msgid"):
        names = f"{header['app']} - {header['msgid']} -"
        return f"{pri}1 {_stamp(at)} {host} {names} {message}".encode()
    return f"{pri}{at:%b %e %H:%M:%S} {host} {header.get('tag', '')}{message}".encode()


def plan(corpus: Corpus, marker: str, now: datetime) -> list[Send]:
    """Every send in file order, each recording's last event moved to *now*."""
    last: dict[str, datetime] = {}
    for event in corpus.events:
        at = datetime.fromisoformat(event["time"])
        name = event.get("recording", "")
        last[name] = max(last.get(name, at), at)
    sends = []
    for line, event in enumerate(corpus.events, 1):
        at = datetime.fromisoformat(event["time"])
        # Whole seconds, so every fraction stays as recorded.
        seconds = int((now - last[event.get("recording", "")]).total_seconds())
        moved = (at + timedelta(seconds=seconds)).astimezone(UTC)
        platform = event["platform"]
        for form in FORMS[platform]:
            carried = event.get("syslog") if form == "syslog" else event["event"]
            if not carried:
                continue
            host = f"{marker}-{platform}-{form}-{line:05d}"
            body = _rewrite(carried, at, seconds, event["host"], host)
            if form == "syslog":
                wire = _syslog_body(body, body["message"], moved, host)
            else:
                wire = _agent_body(event, body, moved, host, line)
            expected = corpus.expected.get(event["id"], ())
            sends.append(Send(line, event["id"], platform, form, host, wire, expected))
    return sends


def post(url: str, verify: bool, bodies: Sequence[bytes]) -> int:
    """POST *bodies* as one gzip NDJSON batch and return the receiver's status."""
    request = urllib.request.Request(
        url,
        data=gzip.compress(b"".join(body + b"\n" for body in bodies)),
        method="POST",
        headers={
            "Content-Type": "application/x-ndjson",
            "Content-Encoding": "gzip",
            **receiver_headers(),
        },
    )
    context = tls_context(verify)
    try:
        with urllib.request.urlopen(request, timeout=60, context=context) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


@dataclass(frozen=True, slots=True)
class Door:
    """Where the receiver takes each form."""

    url: str
    verify: bool
    syslog_host: str
    syslog_port: int
    syslog_exec: tuple[str, ...] = ()

    def batches(self, sends: Sequence[Send]) -> Iterator[tuple[str, Callable[[], str]]]:
        """Each batch of each form in order: its name, and the call that sends it.

        The call returns why the receiver didn't take it, or an empty string.
        """
        for platform, forms in FORMS.items():
            for form in forms:
                bodies = [
                    one.body
                    for one in sends
                    if (one.platform, one.form) == (platform, form)
                ]
                for start in range(0, len(bodies), BATCH):
                    batch = bodies[start : start + BATCH]
                    span = f"{start + 1} to {start + len(batch)}"
                    what = f"{platform} {form} records {span}"
                    yield what, partial(self._batch, form, batch)

    def _batch(self, form: str, bodies: Sequence[bytes]) -> str:
        if form == "syslog":
            octet = next(one for one in syslog.TRANSPORTS if one.octet_counted)
            frames = [syslog.frame(octet, body) for body in bodies]
            return syslog.send_tcp(
                self.syslog_host, self.syslog_port, frames, self.syslog_exec
            )
        status = post(self.url, self.verify, bodies)
        return "" if status in DELIVERED else f"the receiver answered {status}"
