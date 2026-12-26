#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_deploy_repo_session.py
#  Purpose:      Prove `dfe-ops upgrade --bundled-forgejo` reaches the bundled
#                deploy repo with its own credential, kept off argv and out of
#                the checkout.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""scripts/deploy_repo_session.py and the upgrade verbs that use it.

    python3 -m pytest scripts/tests/test_deploy_repo_session.py -q

Real git against a local bare repo, and a kubectl stand-in on PATH. No cluster.
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
import deploy_repo_session as drs  # noqa: E402
import dfe_ops_upgrade as u  # noqa: E402

USER, PASSWORD = "dfe-admin", "s3cret-value"


def git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            **(env or {}),
        },
    ).stdout.strip()


@pytest.fixture
def bare(tmp_path: Path) -> Path:
    origin = tmp_path / "deploy.git"
    subprocess.run(
        ["git", "init", "--quiet", "--bare", "-b", "main", str(origin)], check=True
    )
    seed = tmp_path / "seed"
    subprocess.run(
        ["git", "clone", "--quiet", str(origin), str(seed)],
        check=True,
        capture_output=True,
    )
    (seed / "pins.yaml").write_text("base: {}\n", encoding="utf-8")
    git(seed, "add", "pins.yaml")
    git(seed, "commit", "-q", "-m", "chore: seed")
    git(seed, "push", "-q", "origin", "main")
    return origin


@pytest.fixture
def fake_kubectl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A kubectl whose `get secret` prints $SECRET_JSON, or fails when $SECRET_FAILS is set."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "kubectl"
    script.write_text(
        '#!/bin/sh\n[ -n "$SECRET_FAILS" ] && { echo "Error from server (NotFound)" >&2; exit 1; }\n'
        'printf "%s" "$SECRET_JSON"\n',
        encoding="utf-8",
        newline="\n",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return script


def secret_json(**data: str) -> str:
    return json.dumps(
        {"data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}}
    )


def test_the_credential_rides_the_environment_and_nothing_else() -> None:
    env = drs.git_auth_env(USER, PASSWORD)
    header = env["GIT_CONFIG_VALUE_0"]
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert (
        base64.b64decode(header.removeprefix("Authorization: Basic ")).decode()
        == f"{USER}:{PASSWORD}"
    )
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_the_admin_secret_is_read_in_process(
    fake_kubectl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SECRET_JSON", secret_json(username=USER, password=PASSWORD))
    assert drs.read_admin(None, "forgejo", "dfe-forgejo-admin") == (USER, PASSWORD)


@pytest.mark.parametrize(
    ("env", "why"),
    [
        ({"SECRET_FAILS": "1"}, "cannot read secret"),
        ({"SECRET_JSON": secret_json(username=USER)}, "lacks a username and password"),
        ({"SECRET_JSON": "not json"}, "lacks a username and password"),
    ],
)
def test_an_unreadable_or_incomplete_secret_is_refused(
    fake_kubectl: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], why: str
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(drs.SessionError, match=why):
        drs.read_admin(None, "forgejo", "dfe-forgejo-admin")


def test_an_absent_checkout_is_cloned_and_a_present_one_is_retargeted(
    bare: Path, tmp_path: Path
) -> None:
    checkout = tmp_path / "work" / "deploy"
    with drs.BundledRepo(url_override=str(bare)).open(checkout):
        assert (checkout / "pins.yaml").exists()
    elsewhere = tmp_path / "moved.git"
    bare.rename(elsewhere)
    with drs.BundledRepo(url_override=str(elsewhere)).open(checkout):
        assert git(checkout, "remote", "get-url", "origin") == str(elsewhere)
        git(checkout, "pull", "-q")


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(f"{name}\n", encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", f"chore: {name}")


@pytest.mark.parametrize(
    ("remote_moves", "local_moves", "outcome"),
    [
        (False, False, "unchanged"),
        (True, False, "fast-forwarded"),
        (False, True, "kept"),
        (True, True, "refused"),
    ],
)
def test_a_kept_checkout_is_brought_up_to_date_or_refused(
    bare: Path, tmp_path: Path, remote_moves: bool, local_moves: bool, outcome: str
) -> None:
    checkout = tmp_path / "work" / "deploy"
    repo = drs.BundledRepo(url_override=str(bare))
    with repo.open(checkout):
        pass
    if remote_moves:
        other = tmp_path / "other"
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True)
        _commit(other, "values-sync.yaml")
        git(other, "push", "-q", "origin", "main")
    if local_moves:
        _commit(checkout, "pins-bump.yaml")
    local_head = git(checkout, "rev-parse", "HEAD")
    if outcome == "refused":
        with pytest.raises(drs.SessionError, match=r"1 commit.*lacks.*1 it lacks"):
            with repo.open(checkout):
                pass
        return
    with repo.open(checkout):
        pass
    head = git(checkout, "rev-parse", "HEAD")
    if outcome == "fast-forwarded":
        assert (checkout / "values-sync.yaml").exists()
        assert head == git(checkout, "rev-parse", "origin/main")
    else:
        assert head == local_head


def test_a_checkout_that_cannot_be_attached_says_why(tmp_path: Path) -> None:
    with pytest.raises(drs.SessionError, match="cannot attach"):
        with drs.BundledRepo(url_override=str(tmp_path / "missing.git")).open(
            tmp_path / "work"
        ):
            pass


def test_the_credential_never_reaches_the_checkouts_config(
    bare: Path, tmp_path: Path, fake_kubectl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SECRET_JSON", secret_json(username=USER, password=PASSWORD))
    checkout = tmp_path / "deploy"
    repo = drs.BundledRepo(url_override=str(bare))
    session = drs.Session(str(bare), drs.git_auth_env(USER, PASSWORD))
    repo._attach(checkout, session)
    config = (checkout / ".git" / "config").read_text(encoding="utf-8")
    assert PASSWORD not in config
    assert base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode() not in config


def test_git_calls_carry_the_session_environment_only_while_it_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, str] | None] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        seen.append(kwargs.get("env"))  # type: ignore[arg-type]
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(u, "_run", fake_run)
    session = drs.Session("http://127.0.0.1:1/x.git", {"GIT_CONFIG_COUNT": "1"})
    monkeypatch.setattr(u, "_session", session)
    u._git(Path("d"), "push")
    assert seen[-1] is not None
    assert seen[-1]["GIT_CONFIG_COUNT"] == "1"
    monkeypatch.setattr(u, "_session", None)
    u._git(Path("d"), "push")
    assert seen[-1] is None


# A forward that serves one pod. It answers 503 while that pod's file reads `starting`, and drops
# every request once the file is gone.
FORWARD_TO_ONE_POD = """#!/usr/bin/env python3
import base64, http.server, json, os, sys
from pathlib import Path
if "get" in sys.argv:
    word = base64.b64encode(b"x").decode()
    print(json.dumps({"data": {"username": word, "password": word}}))
    sys.exit()
pod = next(Path(os.environ["PODS"]).iterdir(), None)
if pod is None:
    sys.exit("error: no running pod")
class Forward(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if not pod.exists():
            return
        if pod.read_text() == "starting":
            self.send_error(503)
        elif self.path == "/api/healthz":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            super().do_GET()
    def log_message(self, *_):
        pass
os.chdir(os.environ["SERVED"])
port = int(sys.argv[-1].split(":")[0])
http.server.ThreadingHTTPServer(("127.0.0.1", port), Forward).serve_forever()
"""


@pytest.fixture
def pods(
    bare: Path, fake_kubectl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """The running Forgejo pods, one file each, behind a kubectl that forwards to one."""
    git(bare, "update-server-info")
    fake_kubectl.write_text(FORWARD_TO_ONE_POD, encoding="utf-8", newline="\n")
    folder = tmp_path / "pods"
    folder.mkdir()
    (folder / "forgejo-old").touch()
    monkeypatch.setenv("PODS", str(folder))
    monkeypatch.setenv("SERVED", str(bare.parent))
    return folder


def _route(restart_timeout: float) -> drs.BundledRepo:
    return drs.BundledRepo(
        owner=".", repo="deploy", ready_timeout=10, restart_timeout=restart_timeout
    )


@pytest.mark.parametrize("between", ["not-running", "starting", "dying"])
def test_a_pull_waits_for_the_replaced_forgejo_pod(
    pods: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, between: str
) -> None:
    """A forward to a pod that goes mid-wait is dropped for one to the next pod."""
    checkout = tmp_path / "checkout"
    with _route(restart_timeout=20).open(checkout) as session:
        monkeypatch.setattr(u, "_session", session)
        (pods / "forgejo-old").unlink()
        dead = u._git(checkout, "ls-remote", "origin")
        assert "Empty reply from server" in dead.stderr
        new = pods / "forgejo-new"
        if between == "starting":
            new.write_text("starting", encoding="utf-8")
        dying = pods / "forgejo-dying"
        if between == "dying":
            dying.write_text("starting", encoding="utf-8")

        def replace() -> None:
            dying.unlink(missing_ok=True)
            new.write_text("", encoding="utf-8")

        up = threading.Timer(1.5, replace)
        up.start()
        pulled = u._git(checkout, "pull")
        up.join()
        assert pulled.returncode == 0, pulled.stderr


@pytest.mark.parametrize(
    ("starting", "why"),
    [(False, "no running pod"), (True, "/api/healthz answered 503")],
)
def test_a_forgejo_that_never_answers_fails_the_push_with_the_reason(
    pods: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    starting: bool,
    why: str,
) -> None:
    checkout = tmp_path / "checkout"
    with _route(restart_timeout=2).open(checkout) as session:
        monkeypatch.setattr(u, "_session", session)
        (pods / "forgejo-old").unlink()
        if starting:
            (pods / "forgejo-new").write_text("starting", encoding="utf-8")
        pushed = u._git(checkout, "push")
        assert pushed.returncode == 1
        assert why in u._push_failure(pushed)


def test_an_interrupted_wait_stops_its_forward(
    pods: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[subprocess.Popen] = []
    forward = drs.BundledRepo._forward

    def recorded(self: drs.BundledRepo, port: int) -> subprocess.Popen:
        started.append(forward(self, port))
        return started[-1]

    def interrupted(*_args: object) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(drs.BundledRepo, "_forward", recorded)
    monkeypatch.setattr(drs.BundledRepo, "_unanswered", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _route(restart_timeout=2)._connect(drs.free_port(), 2)
    (process,) = started
    assert process.poll() is not None


def _args(**over: object) -> argparse.Namespace:
    base = {
        "bundled_forgejo": True,
        "deploy": "deploy",
        "kubeconfig": None,
        "forgejo_repo": "deploy",
        "forgejo_owner": None,
    }
    return argparse.Namespace(**{**base, **over})


def test_the_verb_runs_inside_the_session_and_leaves_no_credential_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inside: list[dict[str, str]] = []

    class FakeRepo:
        def __init__(self, **_: object) -> None: ...

        def open(self, _checkout: Path):
            import contextlib

            @contextlib.contextmanager
            def cm():
                yield drs.Session(
                    "http://127.0.0.1:1/x/deploy.git", {"GIT_CONFIG_COUNT": "1"}
                )

            return cm()

    monkeypatch.setattr(u, "BundledRepo", FakeRepo)

    def verb(_args: argparse.Namespace) -> int:
        assert u._session is not None
        inside.append(dict(u._session.git_env))
        raise RuntimeError("the verb blew up")

    with pytest.raises(RuntimeError):
        u._with_bundled_repo(verb)(_args())
    assert inside == [{"GIT_CONFIG_COUNT": "1"}]
    assert u._session is None


def test_a_session_that_cannot_open_fails_the_verb_before_it_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class FailingRepo:
        def __init__(self, **_: object) -> None: ...

        def open(self, _checkout: Path):
            raise drs.SessionError("port-forward to forgejo/svc/dfe-forgejo exited")

    monkeypatch.setattr(u, "BundledRepo", FailingRepo)
    ran: list[bool] = []
    code = u._with_bundled_repo(lambda _a: ran.append(True) or 0)(_args())
    assert code == u.EXIT_PREFLIGHT_FAILED
    assert not ran
    assert "port-forward" in capsys.readouterr().err


def test_without_the_flag_the_verb_is_untouched() -> None:
    assert u._with_bundled_repo(lambda _a: 7)(_args(bundled_forgejo=False)) == 7
