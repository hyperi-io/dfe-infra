#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_vault_ca.py
#  Purpose:      Prove which CA bootstrap puts in the External Secrets store
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""bootstrap/vault_ca.py against TLS servers holding real P-384 chains.

    python3 -m pytest scripts/tests/test_vault_ca.py -q

Needs openssl on PATH.
"""

import base64
import socket
import ssl
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "bootstrap"))
import vault_ca  # noqa: E402

type Serve = Callable[[Path, Path], str]

NAMED = "AB" * 48


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=30)


def _authority(root: Path, name: str, *extra: str) -> tuple[Path, Path]:
    """A self-signed P-384 CA as (certificate, key), with no key usage extension unless *extra* adds one."""
    cert, key = root / f"{name}.pem", root / f"{name}.key"
    _openssl(
        *("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-384"),
        *("-sha384", "-nodes", "-days", "2", "-subj", f"/CN={name}"),
        *extra,
        *("-keyout", str(key), "-out", str(cert)),
    )
    return cert, key


def _server(
    root: Path,
    authority: tuple[Path, Path],
    extra: str = "",
    name: str = "localhost",
    *,
    alone: bool = False,
) -> tuple[Path, Path]:
    """A server certificate from *authority* as (chain, key), *extra* PEM appended.

    With *alone* the chain leaves *authority* out.
    """
    cert, key = root / "server.pem", root / "server.key"
    _openssl(
        *("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-384"),
        *("-sha384", "-nodes", "-days", "2", "-subj", f"/CN={name}"),
        *("-addext", f"subjectAltName=DNS:{name}"),
        *("-addext", "basicConstraints=critical,CA:FALSE"),
        *("-CA", str(authority[0]), "-CAkey", str(authority[1])),
        *("-keyout", str(key), "-out", str(cert)),
    )
    chain = root / "chain.pem"
    chain.write_text(
        cert.read_text(encoding="ascii")
        + ("" if alone else authority[0].read_text(encoding="ascii"))
        + extra,
        encoding="ascii",
    )
    return chain, key


@pytest.fixture
def serve() -> Iterator[Serve]:
    """Start a TLS server on a chain and key, and return its https address."""
    listeners: list[socket.socket] = []

    def start(chain: Path, key: Path) -> str:
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(chain, key)
        listener = socket.create_server(("127.0.0.1", 0))
        listeners.append(listener)

        def answer() -> None:
            while True:
                try:
                    raw, _ = listener.accept()
                except OSError:
                    return
                try:
                    with context.wrap_socket(raw, server_side=True) as tls:
                        tls.recv(1)
                except OSError:
                    raw.close()

        threading.Thread(target=answer, daemon=True).start()
        return f"https://localhost:{listener.getsockname()[1]}"

    yield start
    for listener in listeners:
        listener.shutdown(socket.SHUT_RDWR)
        listener.close()


def _fingerprint(cert: Path) -> str:
    """What `openssl x509 -fingerprint -sha384` prints, `sha384 Fingerprint=` included."""
    done = subprocess.run(
        ["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha384"],
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    return done.stdout.strip()


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("ascii")).decode("ascii")


def _bundle(out: str) -> str:
    return base64.b64decode(out).decode("ascii")


def test_a_first_use_takes_the_chain_and_prints_its_fingerprint(
    tmp_path: Path, serve: Serve, capsys: pytest.CaptureFixture[str]
) -> None:
    ca = _authority(tmp_path, "ca")
    assert vault_ca.main(["--addr", serve(*_server(tmp_path, ca))]) == 0
    out, err = capsys.readouterr()
    assert _bundle(out) == ca[0].read_text(encoding="ascii")
    assert "WARNING" in err
    assert _fingerprint(ca[0]).partition("=")[2] in err


def test_a_named_ca_is_the_only_one_trusted(
    tmp_path: Path, serve: Serve, capsys: pytest.CaptureFixture[str]
) -> None:
    ca, other = _authority(tmp_path, "ca"), _authority(tmp_path, "other")
    addr = serve(*_server(tmp_path, ca, other[0].read_text(encoding="ascii")))
    assert vault_ca.main(["--addr", addr, "--fingerprint", _fingerprint(ca[0])]) == 0
    out, err = capsys.readouterr()
    assert _bundle(out) == ca[0].read_text(encoding="ascii")
    assert "WARNING" not in err


def test_sending_the_named_ca_without_chaining_to_it_is_refused(
    tmp_path: Path, serve: Serve, capsys: pytest.CaptureFixture[str]
) -> None:
    """A CA certificate is public, so anyone can append it to a chain of their own."""
    real, attacker = _authority(tmp_path, "real"), _authority(tmp_path, "attacker")
    addr = serve(*_server(tmp_path, attacker, real[0].read_text(encoding="ascii")))
    assert vault_ca.main(["--addr", addr, "--fingerprint", _fingerprint(real[0])]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "does not chain" in err


def test_a_ca_other_than_the_named_one_is_refused(
    tmp_path: Path, serve: Serve, capsys: pytest.CaptureFixture[str]
) -> None:
    ca, other = _authority(tmp_path, "ca"), _authority(tmp_path, "other")
    addr = serve(*_server(tmp_path, ca))
    assert vault_ca.main(["--addr", addr, "--fingerprint", _fingerprint(other[0])]) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("named", [False, True], ids=["first-use", "named"])
def test_a_ca_this_host_trusts_is_stored_as_its_root(
    named: bool,
    tmp_path: Path,
    serve: Serve,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Servers send their intermediate alone, and a renewal may come from another one."""
    root = _authority(tmp_path, "root")
    issuer = _authority(tmp_path, "issuer", "-CA", str(root[0]), "-CAkey", str(root[1]))
    monkeypatch.setenv("SSL_CERT_FILE", str(root[0]))
    args = ["--addr", serve(*_server(tmp_path, issuer))]
    args += ["--fingerprint", _fingerprint(root[0])] if named else []
    assert vault_ca.main(args) == 0
    assert _bundle(capsys.readouterr().out) == root[0].read_text(encoding="ascii")


def test_a_leaf_sent_alone_is_trusted_only_as_its_own_ca(
    tmp_path: Path, serve: Serve, capsys: pytest.CaptureFixture[str]
) -> None:
    ca = _authority(tmp_path, "ca")
    assert vault_ca.main(["--addr", serve(*_server(tmp_path, ca, alone=True))]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "DFE_VAULT_CA_BUNDLE" in err

    own = _authority(tmp_path, "own", "-addext", "subjectAltName=DNS:localhost")
    assert vault_ca.main(["--addr", serve(*own)]) == 0
    assert _bundle(capsys.readouterr().out) == own[0].read_text(encoding="ascii")


def test_the_stored_ca_stays_while_the_server_verifies(
    tmp_path: Path, serve: Serve, capsys: pytest.CaptureFixture[str]
) -> None:
    ca = _authority(tmp_path, "ca")
    stored = _b64(ca[0].read_text(encoding="ascii"))
    addr = serve(*_server(tmp_path, ca))
    assert vault_ca.main(["--addr", addr, "--stored", stored]) == 0
    assert capsys.readouterr().out == ""


def test_a_replaced_ca_stops_the_run_until_it_is_named(
    tmp_path: Path, serve: Serve, capsys: pytest.CaptureFixture[str]
) -> None:
    old, new = _authority(tmp_path, "old"), _authority(tmp_path, "new")
    args = ["--addr", serve(*_server(tmp_path, new))]
    args += ["--stored", _b64(old[0].read_text(encoding="ascii"))]
    assert vault_ca.main(args) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "DFE_VAULT_CA_FINGERPRINT" in err

    assert vault_ca.main([*args, "--fingerprint", _fingerprint(new[0])]) == 0
    assert _bundle(capsys.readouterr().out) == new[0].read_text(encoding="ascii")


def test_a_certificate_for_another_name_is_refused(
    tmp_path: Path, serve: Serve, capsys: pytest.CaptureFixture[str]
) -> None:
    ca = _authority(tmp_path, "ca")
    addr = serve(*_server(tmp_path, ca, name="other.example.com"))
    assert vault_ca.main(["--addr", addr]) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("args", "code", "said"),
    [
        (["--addr", "http://vault.example.com:8200"], 0, "plain http"),
        (["--addr", "https://vault.invalid"], 0, "vault.invalid:443"),
        (["--addr", "vault.example.com:8200"], 2, "not an http or https URL"),
        (["--addr", "https://vault.example.com:port"], 2, "ERROR"),
        (["--addr", "https://vault.invalid", "--stored", "%%"], 2, "ERROR"),
        (["--addr", "https://vault.invalid", "--fingerprint", "AB:CD"], 2, "SHA-384"),
        (["--addr", "https://vault.invalid", "--fingerprint", NAMED], 1, "not checked"),
        (
            [
                *("--addr", "https://vault.invalid", "--fingerprint", NAMED),
                *("--stored", "Q0E="),
            ],
            0,
            "as it was",
        ),
    ],
)
def test_no_bundle_without_a_tls_server(
    args: list[str], code: int, said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert vault_ca.main(args) == code
    out, err = capsys.readouterr()
    assert out == ""
    assert said in err


def test_a_server_that_never_answers_is_given_up_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:
        addr = f"https://localhost:{silent.getsockname()[1]}"
        assert vault_ca.main(["--addr", addr, "--timeout", "0.5"]) == 0
    out, err = capsys.readouterr()
    assert out == ""
    assert "WARNING" in err
