#  Project:      dfe-infra
#  File:         _observe_frame.py
#  Purpose:      A stand-in for HyperDX's search frame, for the tests of the
#                acceptance suites' Observe step.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""HyperDX's search page as the Observe step drives it.

It keeps the two habits that make its results count worthless as evidence: the
last search's count stays on screen while the next one runs or fails, and a
search ends on rows, on a no-results note or on an error panel.
"""

import contextlib
import re
from collections.abc import Callable, Iterator, Sequence
from types import SimpleNamespace
from urllib.parse import quote

QUERY_URL = "https://hyperdx.example/api/clickhouse-proxy/?query="


class SearchFrame:
    """The frame, open on *source* and showing an earlier search's rows.

    Attributes:
        rows: What each stored row reads as on screen.
        refuse: Gives the reply ClickHouse refuses a term with, or None.
        ignores_term: Whether a search returns every row, whatever was typed.
        panel: An error the page shows although ClickHouse accepted the query.
        language: The where box's language, SQL for a profile that never chose.
        shown: The rows on screen, the earlier search's to begin with.
        searched: Each term Run was pressed on.
        visited: Each locator asked for, and each click, in order.
    """

    url = "https://hyperdx.example/search?embed=1"

    def __init__(
        self,
        rows: Sequence[str] = ("a row",),
        *,
        source: str = "main",
        language: str = "SQL",
        refuse: Callable[[str], str | None] = lambda term: None,
        ignores_term: bool = False,
        panel: str = "",
    ) -> None:
        self.rows = list(rows)
        self.source = source
        self.language = language
        self.refuse = refuse
        self.ignores_term = ignores_term
        self.panel = panel
        self.shown = ["an earlier search's row"]
        self.count_line = "1 Results"
        self.error = ""
        self.where = ""
        self.searched: list[str] = []
        self.visited: list[str] = []
        self._replies: list[SimpleNamespace] = []

    @property
    def page(self) -> SearchFrame:
        return self

    def wait_for_load_state(self, *_args: object, **_kwargs: object) -> None:
        return None

    @contextlib.contextmanager
    def expect_response(
        self, wanted: Callable[[object], bool], timeout: float
    ) -> Iterator[SimpleNamespace]:
        self._replies.clear()
        got = SimpleNamespace(value=None)
        yield got
        got.value = next((r for r in self._replies if wanted(r)), None)
        if got.value is None:
            raise TimeoutError(f"Timeout {timeout:.0f}ms exceeded")

    def get_by_placeholder(self, name: str) -> Part:
        return self._part(f"placeholder:{name}")

    def get_by_test_id(self, name: str) -> Part:
        return self._part(f"testid:{name}")

    def get_by_role(self, role: str, name: str = "", exact: bool = False) -> Part:
        return self._part(f"{role}:{name}")

    def get_by_text(self, text: str | re.Pattern[str], exact: bool = False) -> Part:
        return self._part("count" if isinstance(text, re.Pattern) else f"text:{text}")

    def locator(self, selector: str) -> Part:
        return self._part(selector)

    def _part(self, at: str) -> Part:
        self.visited.append(at)
        return Part(self, at)

    def run(self) -> None:
        """Press Run: ask ClickHouse, then show what the page shows for its reply."""
        term = self.where
        self.searched.append(term)
        refusal = self.refuse(term)
        request = SimpleNamespace(url=QUERY_URL + quote(term), post_data_buffer=None)
        self._replies.append(
            SimpleNamespace(
                request=request,
                ok=refusal is None,
                status=200 if refusal is None else 500,
                text=lambda: refusal or "",
            )
        )
        self.error = refusal or self.panel
        if self.error:
            self.shown = []
            return
        self.shown = [r for r in self.rows if self.ignores_term or term in r]
        self.count_line = f"{len(self.shown)} Results"


class Part:
    """One locator on a SearchFrame."""

    def __init__(self, frame: SearchFrame, at: str) -> None:
        self.frame = frame
        self.at = at

    @property
    def first(self) -> Part:
        return self

    def get_by_label(self, name: str) -> Part:
        return self.frame._part(f"label:{name}")

    def filter(self, has_text: str = "") -> Part:
        return self.frame._part(f"option:{has_text}")

    def locator(self, selector: str) -> Part:
        return Part(self.frame, "error message")

    def wait_for(self, **_kwargs: object) -> None:
        return None

    def input_value(self, **_kwargs: object) -> str:
        return (
            self.frame.language if self.at.startswith("label:") else self.frame.source
        )

    def fill(self, value: str, **_kwargs: object) -> None:
        if self.at == "testid:search-input":
            self.frame.where = value
        else:
            self.frame.source = value

    def press(self, key: str, **_kwargs: object) -> None:
        self.frame.visited.append(f"press:{key}")

    def click(self, **_kwargs: object) -> None:
        self.frame.visited.append(f"click:{self.at}")
        if self.at == "option:Lucene":
            self.frame.language = "Lucene"
        if self.at == "button:Run":
            self.frame.run()

    def count(self) -> int:
        frame = self.frame
        if self.at == "text:Error Message:":
            return int(bool(frame.error))
        if self.at == "testid:chart-error-state":
            return 0
        if self.at == "testid:db-row-table-no-results":
            return int(not frame.shown and not frame.error)
        if "table-row-" in self.at:
            return len(frame.shown)
        return 1

    def inner_text(self, **_kwargs: object) -> str:
        return self.frame.error if self.at == "error message" else self.frame.count_line

    def all_inner_texts(self) -> list[str]:
        return list(self.frame.shown)
