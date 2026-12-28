#  Project:      dfe-infra
#  File:         scripts/tests/test_app_validators_tls.py
#  Purpose:      Hold validate_app.py and verify_embed.py to verifying the app's certificate
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""validate_app.py and verify_embed.py against an HTTPS server whose certificate a private CA signed."""

import base64
import hashlib
import http.server
import ssl
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import validate_app  # noqa: E402
import verify_embed  # noqa: E402


class _Answers(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        """Keep the request lines out of the test output."""


class _Server(http.server.ThreadingHTTPServer):
    def handle_error(self, *_args: object) -> None:
        """A client that refuses the certificate hangs up, which is the case under test."""


@pytest.fixture(scope="module")
def app(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[int, Path]]:
    """An HTTPS server whose certificate names localhost alone, as (port, that certificate)."""
    folder = tmp_path_factory.mktemp("app")
    cert, key = folder / "tls.crt", folder / "tls.key"
    subprocess.run(
        [
            *("openssl", "req", "-x509", "-noenc", "-days", "1", "-sha384"),
            *("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-384"),
            *("-subj", "/CN=dfe-hyperdx", "-addext", "subjectAltName=DNS:localhost"),
            *("-addext", "keyUsage=critical,digitalSignature,keyCertSign"),
            *("-keyout", str(key), "-out", str(cert)),
        ],
        check=True,
        capture_output=True,
    )
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(cert, key)
    server = _Server(("localhost", 0), _Answers)
    server.socket = context.wrap_socket(
        server.socket, server_side=True, do_handshake_on_connect=False
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port, cert
    server.shutdown()
    server.server_close()


def test_an_app_the_ca_file_vouches_for_is_read(app: tuple[int, Path]) -> None:
    port, ca = app
    url = f"https://localhost:{port}"
    assert validate_app._get(url, validate_app.tls_context(str(ca), False)) == (200, "")
    pem = subprocess.run(
        ["openssl", "x509", "-in", str(ca), "-pubkey", "-noout"],
        check=True,
        capture_output=True,
    ).stdout
    spki = subprocess.run(
        ["openssl", "pkey", "-pubin", "-outform", "der"],
        input=pem,
        check=True,
        capture_output=True,
    ).stdout
    pin = base64.b64encode(hashlib.sha256(spki).digest()).decode()
    assert verify_embed.verified_key(url, str(ca)) == pin


@pytest.mark.parametrize(
    ("host", "named"),
    [
        pytest.param("localhost", False, id="no CA"),
        pytest.param("127.0.0.1", True, id="another host's certificate"),
    ],
)
def test_expected_fail_a_certificate_that_does_not_verify_stops_both(
    app: tuple[int, Path], host: str, named: bool
) -> None:
    port, ca = app
    url, ca_file = f"https://{host}:{port}", str(ca) if named else ""
    with pytest.raises(SystemExit, match=r"certificate verify failed.*--ca-file"):
        validate_app._get(url, validate_app.tls_context(ca_file, False))
    with pytest.raises(SystemExit, match=r"certificate verify failed.*--ca-file"):
        verify_embed.verified_key(url, ca_file)


def test_insecure_reads_it_unverified(app: tuple[int, Path]) -> None:
    url = f"https://127.0.0.1:{app[0]}"
    assert validate_app._get(url, validate_app.tls_context("", True)) == (200, "")
