#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_dfe_ops_engine_https.py
#  Purpose:      Prove dfe-ops verifies the engine's HTTPS API over a forward, and
#                hands the suites it starts the CA to verify it with.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""dfe-ops against an engine whose API port serves its in-cluster certificate.

    python3 -m pytest scripts/tests/test_dfe_ops_engine_https.py -q

A real HTTPS server stands in for the forwarded port, and a child Python for a suite.
"""

import http.server
import importlib.machinery
import importlib.util
import os
import ssl
import subprocess
import sys
import threading
import types
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_vault_ca import _authority, _server

from _gate import render_app

REPO_ROOT = Path(__file__).resolve().parents[2]
_loader = importlib.machinery.SourceFileLoader(
    "dfeops_engine_https", str(REPO_ROOT / "scripts" / "dfe-ops")
)
_spec = importlib.util.spec_from_loader("dfeops_engine_https", _loader)
dfeops = importlib.util.module_from_spec(_spec)
sys.modules["dfeops_engine_https"] = dfeops
_loader.exec_module(dfeops)

CERT_FILE = "/etc/dfe-tls/tls.crt"
FETCH = (
    "import sys, urllib.request as r; print(r.urlopen(sys.argv[1], timeout=5).status)"
)


class _Answers(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        """Keep the request lines out of the test output."""


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[tuple[int, Path]]:
    """An HTTPS server on localhost, as (port, its CA's file)."""
    usage = ("-addext", "keyUsage=critical,keyCertSign,cRLSign")
    ca = _authority(tmp_path, "in-cluster-ca", *usage)
    chain, key = _server(tmp_path, ca)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(chain, key)
    server = http.server.ThreadingHTTPServer(("localhost", 0), _Answers)
    # The handshake runs on the handler's thread, so a client that stalls in it can't hold up accept().
    server.socket = context.wrap_socket(
        server.socket, server_side=True, do_handshake_on_connect=False
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port, ca[0]
    server.shutdown()
    server.server_close()


def _cluster(monkeypatch: pytest.MonkeyPatch, cert_file: str, ca: str) -> list[str]:
    """Answer the engine's config with *cert_file* and its Secret with *ca*, and return the names read."""
    read: list[str] = []

    def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        read.append(cmd[cmd.index("configmap") + 1])
        return subprocess.CompletedProcess(cmd, 0, cert_file, "")

    def secret(_kube: list[str], _namespace: str, name: str, _key: str) -> str:
        read.append(name)
        return ca

    monkeypatch.setattr(dfeops.subprocess, "run", run)
    monkeypatch.setattr(dfeops, "_secret_value", secret)
    return read


def test_a_plain_engine_is_dialled_over_http(monkeypatch: pytest.MonkeyPatch) -> None:
    read = _cluster(monkeypatch, "", "")
    api = dfeops._engine_api(["kubectl"], "dfe", "svc/dfe-engine", 18000)
    assert api == ("http://localhost:18000", "")
    assert read == ["dfe-engine-env"]
    assert dfeops._trusting("", {}) == {}


def test_an_https_engine_is_verified_here_and_by_the_suites(
    monkeypatch: pytest.MonkeyPatch, engine: tuple[int, Path]
) -> None:
    port, ca = engine
    with monkeypatch.context() as patched:
        read = _cluster(patched, CERT_FILE, ca.read_text(encoding="utf-8"))
        url, ca_file = dfeops._engine_api(["kubectl"], "dfe", "svc/dfe-engine", port)
    assert read == ["dfe-engine-env", "dfe-engine-tls"]
    assert url == f"https://localhost:{port}"

    trust = ssl.create_default_context(cafile=ca_file)
    assert dfeops._forward_ready(f"{url}/livez", "engine", 5.0, trust)
    assert not dfeops._forward_ready(f"{url}/livez", "engine", 0.1), "unverified"

    def fetch(extra: dict[str, str]) -> int:
        env = {"PATH": os.environ["PATH"], **extra}
        done = subprocess.run(
            [sys.executable, "-c", FETCH, url],
            env=env,
            capture_output=True,
            timeout=30,
        )
        return done.returncode

    handed = dfeops._trusting(ca_file, {})
    assert fetch(handed) == 0
    assert fetch({}) != 0
    assert Path(handed["NODE_EXTRA_CA_CERTS"]).read_bytes() == ca.read_bytes()


def test_a_refused_config_read_is_not_a_plain_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guessing HTTP reports a working engine as never ready."""

    def refused(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "Error: configmaps is forbidden")

    monkeypatch.setattr(dfeops.subprocess, "run", refused)
    with pytest.raises(SystemExit, match="configmaps is forbidden"):
        dfeops._engine_api(["kubectl"], "dfe", "svc/dfe-engine", 18000)
    monkeypatch.setattr(dfeops, "_cluster_annotation", lambda *_args: "")
    _console, engine = dfeops._console_urls(["kubectl"], "dfe")
    assert engine.startswith("https://localhost:8000 ")
    assert "configmaps is forbidden" in engine


def test_a_callers_own_node_ca_is_kept(tmp_path: Path) -> None:
    """NODE_EXTRA_CA_CERTS names one file, and an inspecting proxy's CA may be in it."""
    files = {}
    for name in ("roots", "proxy", "ca"):
        files[name] = tmp_path / f"{name}.pem"
        files[name].write_text(name, encoding="utf-8")
    env = {
        "SSL_CERT_FILE": str(files["roots"]),
        "NODE_EXTRA_CA_CERTS": str(files["proxy"]),
    }
    handed = dfeops._trusting(str(files["ca"]), env)
    extra = Path(handed["NODE_EXTRA_CA_CERTS"]).read_text(encoding="utf-8")
    assert extra.split("\n") == ["proxy", "ca"]


@pytest.mark.parametrize("variable", ["SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS"])
def test_expected_fail_a_stale_ca_path_is_named(tmp_path: Path, variable: str) -> None:
    ca = tmp_path / "ca.pem"
    ca.write_text("ca", encoding="utf-8")
    env = {"SSL_CERT_FILE": str(ca), variable: str(tmp_path / "gone.pem")}
    with pytest.raises(SystemExit, match=f"{variable} names .*gone.pem"):
        dfeops._trusting(str(ca), env)


def test_the_suites_keep_the_public_roots(tmp_path: Path) -> None:
    """SSL_CERT_FILE replaces a client's roots, so the bundle has to hold both."""
    roots, ca = tmp_path / "roots.pem", tmp_path / "ca.pem"
    roots.write_text("public roots", encoding="utf-8")
    ca.write_text("in-cluster CA", encoding="utf-8")
    handed = dfeops._trusting(str(ca), {"SSL_CERT_FILE": str(roots)})
    bundle = Path(handed["SSL_CERT_FILE"]).read_text(encoding="utf-8")
    assert bundle.split("\n") == ["public roots", "in-cluster CA"]


@pytest.mark.parametrize("by_env", [True, False])
def test_the_public_roots_come_from_a_directory_where_there_is_no_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by_env: bool
) -> None:
    """A uv-managed Python's OpenSSL names certificate directories and no file."""
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "0a1b2c3d.0").write_text("root one", encoding="utf-8")
    (second / "4e5f6071.0").write_text("root two", encoding="utf-8")
    (first / "ca-certificates.crt").write_text("the same roots", encoding="utf-8")
    both = os.pathsep.join([str(first), str(second)])
    capath = None if by_env else both
    found = types.SimpleNamespace(cafile=None, capath=capath)
    monkeypatch.setattr(dfeops.ssl, "get_default_verify_paths", lambda: found)
    env = {"SSL_CERT_DIR": both} if by_env else {}
    assert dfeops._public_roots(env) == "root one\nroot two"


def test_expected_fail_a_host_with_no_public_roots_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = types.SimpleNamespace(cafile=None, capath=str(tmp_path))
    monkeypatch.setattr(dfeops.ssl, "get_default_verify_paths", lambda: found)
    with pytest.raises(SystemExit, match="set SSL_CERT_FILE"):
        dfeops._public_roots({})


def test_expected_fail_an_unreadable_ca_says_so_and_leaves_https_on(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cluster(monkeypatch, CERT_FILE, "")
    api = dfeops._engine_api(["kubectl"], "dfe", "svc/dfe-engine", 18000)
    assert api == ("https://localhost:18000", "")
    assert "dfe/dfe-engine-tls has no readable ca.crt" in capsys.readouterr().err


@pytest.mark.parametrize("profile", ["slim", "single", "scale", "mesh"])
def test_the_engines_certificate_names_localhost(profile: str) -> None:
    docs = render_app("dfe-engine", profile, "local")
    (cert,) = [d for d in docs if d["kind"] == "Certificate"]
    assert "localhost" in cert["spec"]["dnsNames"]
