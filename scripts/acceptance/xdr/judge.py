#  Project:      dfe-infra
#  File:         acceptance/xdr/judge.py
#  Purpose:      Hear the alerts, read what was stored and detected, and hold
#                both to the slice's answer file.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2027 HYPERI PTY LIMITED
"""xdr.judge -- what the replay must have made."""

import json
import re
import threading
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Self, override

from acceptance.clients import Datastore, table_ref
from acceptance.onboarding.wizard import StepResult
from acceptance.xdr.events import FORMS, Corpus, Rule, Send


class Alerts:
    """An HTTP listener that keeps each alert's text under the platform it came for."""

    def __init__(self, host: str, port: int) -> None:
        """Bind *host* and *port*, where port 0 takes a free one."""
        texts: defaultdict[str, list[str]] = defaultdict(list)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                try:
                    alert = json.loads(raw)
                    text = f"{alert['title']}\n{alert['message']}"
                except ValueError, KeyError, TypeError:
                    text = raw.decode(errors="replace")
                texts[self.path.strip("/").split("/")[-1]].append(text)
                self.send_response(200)
                self.end_headers()

            @override
            def log_message(self, format: str, *args: object) -> None:
                return

        self.texts = texts
        self._server = ThreadingHTTPServer((host, port), Handler)
        self.port = self._server.server_address[1]

    def __enter__(self) -> Self:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def names(self, platform: str, rule: Rule) -> bool:
        """Return True when an alert from *platform*'s hunt has a line for *rule*."""
        title = re.escape(" ".join(rule.title.split()))
        line = re.compile(rf"^\W*(?:\w+: )?{title} \(\d+\)\s*$", re.MULTILINE)
        return any(line.search(text) for text in self.texts[platform])

    def unnamed(self, platform: str) -> int:
        """The most rules one of *platform*'s alerts only counts.

        An alert names its first ten. Counts aren't added up, since two alerts can
        leave out the same rules.
        """
        cuts = re.findall(
            r"^and (\d+) more$", "\n".join(self.texts[platform]), re.MULTILINE
        )
        return max(map(int, cuts), default=0)


@dataclass(frozen=True, slots=True)
class Found:
    """How often one rule was detected on one host."""

    rule_id: str
    rule_name: str
    host: str
    count: int


def stored(
    store: Datastore, platforms: Sequence[str], marker: str
) -> dict[tuple[str, str], int]:
    """Rows in each platform's typed table, by platform and host."""
    held = {}
    for platform in platforms:
        rows = store.query(
            f"SELECT host_name, count() FROM {table_ref(platform)} "
            f"WHERE startsWith(host_name, '{marker}-') GROUP BY host_name"
        )
        held |= {(platform, host): int(count) for host, count in rows}
    return held


def detected(store: Datastore, tables: Mapping[str, str], marker: str) -> list[Found]:
    """Every detection on the run's rows, *tables* naming each platform's results table."""
    found = []
    for platform, results in tables.items():
        target = ".".join(table_ref(part) for part in results.split("."))
        rows = store.query(
            f"SELECT d.rule_id, d.rule_name, s.host_name, count() FROM {target} AS d "
            f"INNER JOIN (SELECT toString(_uuid) AS row_id, host_name FROM {table_ref(platform)} "
            f"WHERE startsWith(host_name, '{marker}-')) AS s "
            "ON toString(d.matched_uuid) = s.row_id "
            "GROUP BY d.rule_id, d.rule_name, s.host_name"
        )
        found += [Found(row[0], row[1], row[2], int(row[3])) for row in rows]
    return found


def missing(sends: Sequence[Send], held: Mapping[tuple[str, str], int]) -> list[Send]:
    """The sends with no row in their own platform's table."""
    return [one for one in sends if not held.get((one.platform, one.host))]


def _rows(slug: str, problems: Sequence[str], passed: str) -> list[StepResult]:
    """One failed row a problem, or one done row."""
    if problems:
        return [StepResult(slug, "failed", problem) for problem in problems]
    return [StepResult(slug, "done", passed)]


def verdict(
    sends: Sequence[Send],
    held: Mapping[tuple[str, str], int],
    found: Sequence[Found],
    corpus: Corpus,
) -> list[StepResult]:
    """Hold what was stored and detected to the slice's answers."""
    rows: list[StepResult] = []
    for platform, forms in FORMS.items():
        total = sum(event["platform"] == platform for event in corpus.events)
        for form in forms:
            mine = [o for o in sends if (o.platform, o.form) == (platform, form)]
            rows += _judge_form(
                f"{platform}-{form}", mine, total, held, found, corpus.judged
            )
    return rows


def unalerted(rules: Mapping[str, Set[Rule]], alerts: Alerts) -> list[Rule]:
    """The rules no alert of their platform's hunt names or can have only counted."""
    left: list[Rule] = []
    for platform, wanted in rules.items():
        silent = [rule for rule in wanted if not alerts.names(platform, rule)]
        if len(silent) > alerts.unnamed(platform):
            left += silent
    return left


def alerted(rules: Mapping[str, Set[Rule]], alerts: Alerts) -> StepResult:
    """Hold the alerts to *rules*, by platform."""
    if left := unalerted(rules, alerts):
        names = ", ".join(sorted(f"{rule.title} ({rule.item})" for rule in left))
        return StepResult("alerts", "failed", f"no alert names {names}")
    named = sum(alerts.names(name, rule) for name in rules for rule in rules[name])
    total = sum(map(len, rules.values()))
    return StepResult(
        "alerts", "done", f"{named} rules named, {total - named} only counted"
    )


def _judge_form(
    name: str,
    sends: Sequence[Send],
    total: int,
    held: Mapping[tuple[str, str], int],
    found: Sequence[Found],
    judged: Set[str],
) -> list[StepResult]:
    """Judge one platform in one form, or say that the slice has nothing for it."""
    if not sends:
        return [StepResult(name, "skipped", "the slice holds no event in this form")]
    gone = [
        f"event {one.event_id} (line {one.line}) has no row in {one.platform}"
        for one in missing(sends, held)
    ]
    said = f"{len(sends)} records, of the slice's {total} events for the platform"
    rows = _rows(f"{name}-stored", gone, said)
    by_host = {one.host: one for one in sends}
    counts: Counter[tuple[str, str]] = Counter()
    wrong: list[str] = []
    newer: set[str] = set()
    for hit in found:
        one = by_host.get(hit.host)
        if one is None:
            continue
        # A feed rule's id is its source, its id in the feed and a hash.
        rule = next((r for r in one.expected if r.item in hit.rule_id.lower()), None)
        if rule is not None:
            counts[one.host, rule.item] += hit.count
            continue
        # The pack follows its feed's main branch, so it can hold rules the answers never judged.
        if not any(item in hit.rule_id.lower() for item in judged):
            newer.add(hit.rule_name)
            continue
        kind = "expected for other rules alone" if one.expected else "a normal event"
        wrong.append(
            f"{hit.rule_name} ({hit.rule_id}) fired {hit.count} times on event "
            f"{one.event_id} (line {one.line}), {kind}"
        )
    pairs = [(one, rule) for one in sends for rule in one.expected]
    if pairs:
        off = []
        for one, rule in pairs:
            hits = counts[one.host, rule.item]
            copies = held.get((one.platform, one.host), 0)
            # Delivery is at least once, and each stored copy of a record is detected.
            if not 1 <= hits <= max(copies, 1):
                off.append(
                    f"{rule.title} ({rule.item}) on event {one.event_id} (line {one.line}): "
                    f"{hits} detections from {copies} stored rows"
                )
        said = f"{len(pairs)} pairs, each once a stored row at most"
        rows += _rows(f"{name}-detected", off, said)
    else:
        why = "the answer file names no rule for this form"
        rows.append(StepResult(f"{name}-detected", "skipped", why))
    quiet = "no other judged rule fired"
    if newer:
        quiet += f", and these the answers don't cover did: {', '.join(sorted(newer))}"
    return rows + _rows(f"{name}-quiet", wrong, quiet)
