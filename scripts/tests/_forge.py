#  Project:      dfe-infra
#  File:         scripts/tests/_forge.py
#  Purpose:      A forgejo on a loopback port that merges pulls over its API, for
#                the acceptance tests that finish a write the engine held
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""The slice of forgejo's API the suites merge reviews through.

A real HTTP server rather than a stubbed opener, so the suites' own request
code runs: the Basic login, the merge body, the refusal to follow a redirect.
It answers as forgejo does where the suites depend on it: a merge is 200, a
pull already merged or closed is 405, one still being checked is 405 with
"Please try again later", an unknown pull is 404, and a wrong login is 401 with
a body that quotes what it was sent.
"""

import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Self

_PULL = re.compile(r"/api/v1/repos/([^/]+)/([^/]+)/pulls/(\d+)(/merge)?")


class FakeForge:
    """One forge, its pulls and every call it took."""

    USER = "dfe-admin"
    PASSWORD = "forge-pass-0123456789"

    def __init__(self, busy: int = 0) -> None:
        #: Merge calls answered "try again later" before one takes.
        self.busy = busy
        #: (owner, repo, number) -> open, closed or merged.
        self.pulls: dict[tuple[str, str, int], str] = {}
        #: Every request, as (method, path).
        self.calls: list[tuple[str, str]] = []
        self._server: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}"

    def open_pull(
        self, index: int, owner: str = "dfe-admin", repo: str = "deploy"
    ) -> str:
        """A pull awaiting review, and its link as the engine reports it: the in-cluster forge host."""
        self.pulls[(owner, repo, index)] = "open"
        return f"http://dfe-forgejo.forgejo.svc.cluster.local:3000/{owner}/{repo}/pulls/{index}"

    def merges(self) -> list[tuple[str, str]]:
        """The merge calls the forge took."""
        return [call for call in self.calls if call[1].endswith("/merge")]

    def __enter__(self) -> Self:
        forge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _reply(self, status: int, body: object = None) -> None:
                raw = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _serve(self, method: str) -> None:
                forge.calls.append((method, self.path))
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                login = base64.b64encode(
                    f"{forge.USER}:{forge.PASSWORD}".encode()
                ).decode()
                sent = self.headers.get("Authorization", "")
                if sent != f"Basic {login}":
                    # As forgejo does, the refusal quotes the password it was sent.
                    typed = base64.b64decode(
                        sent.removeprefix("Basic ") or "Og=="
                    ).decode(errors="replace")
                    self._reply(401, {"message": f"user does not exist [{typed}]"})
                    return
                found = _PULL.fullmatch(self.path)
                if not found:
                    self._reply(404, {"message": "not found"})
                    return
                key = (found[1], found[2], int(found[3]))
                state = forge.pulls.get(key)
                if state is None:
                    self._reply(404, {"message": "pull does not exist"})
                elif found[4] is None:
                    self._reply(
                        200,
                        {
                            "merged": state == "merged",
                            "state": "open" if state == "open" else "closed",
                        },
                    )
                elif state != "open":
                    self._reply(405, {"message": f"pull request is {state}"})
                elif forge.busy > 0:
                    forge.busy -= 1
                    self._reply(405, {"message": "Please try again later"})
                else:
                    forge.pulls[key] = "merged"
                    self._reply(200)

            def do_GET(self) -> None:
                self._serve("GET")

            def do_POST(self) -> None:
                self._serve("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()
