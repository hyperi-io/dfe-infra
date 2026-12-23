#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         vault_ca.py
#  Purpose:      Decide which CA External Secrets trusts for OpenBao
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Print the base64 PEM bundle to put in the store's caBundle, or nothing to leave it as it is.

External Secrets cannot skip TLS verification, so a private CA has to be in the
store, and whoever holds that CA receives the AppRole SecretID. In order:

- An http address has no certificate, so nothing is printed.
- --fingerprint names the one CA to trust. A server that does not chain to it is refused.
- --stored is the bundle already in the cluster. It stays while the server still
  verifies against it, and the run stops when it does not.
- A chain this host's trust store verifies is used as sent.
- Anything else is a first use: the chain is used, and each fingerprint is printed
  to compare with OpenBao's own.

An address this host cannot reach prints a warning and no bundle, because the
cluster may still reach it.

Usage:
    python3 bootstrap/vault_ca.py --addr https://vault.example.com:8200

Exit codes:
    0  the bundle to patch in is on stdout, or stdout is empty
    1  the server's CA is not the one expected
    2  the address or an option is malformed
"""

import argparse
import base64
import binascii
import hashlib
import re
import socket
import ssl
import sys
from urllib.parse import urlsplit

# Last resort for a host that drops packets, as --timeout sets it.
DEFAULT_TIMEOUT_SECONDS = 10.0
FINGERPRINT = re.compile(r"[0-9A-F]{96}")


class UntrustedServerError(Exception):
    """The server's certificate does not chain to the CA it has to."""


def say(message: str) -> None:
    """Print to stderr, because stdout is the bundle."""
    print(f"  {message}", file=sys.stderr)


def fingerprint(der: bytes) -> str:
    """SHA-384 as `openssl x509 -fingerprint -sha384` prints it."""
    return hashlib.sha384(der).digest().hex(":").upper()


def normalized(value: str) -> str:
    """A fingerprint as bare upper-case hex, whatever separators it came with."""
    return re.sub(r"[\s:]", "", value.rpartition("=")[2]).upper()


def bundle_pem(certificates: list[bytes]) -> str:
    """The certificates as one PEM text."""
    return "".join(ssl.DER_cert_to_PEM_cert(der) for der in certificates)


def client_context(pem: str | None = None) -> ssl.SSLContext:
    """A context that verifies against *pem*, or this host's trust store."""
    context = ssl.create_default_context(cadata=pem)
    # The floor of the Go client External Secrets connects with.
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def server_chain(host: str, port: int, timeout: float) -> list[bytes]:
    """The certificates the server sends, leaf first, as DER, with nothing verified."""
    context = client_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with (
        socket.create_connection((host, port), timeout=timeout) as raw,
        context.wrap_socket(raw, server_hostname=host) as tls,
    ):
        return tls.get_unverified_chain()


def verify_problem(host: str, port: int, timeout: float, pem: str | None) -> str:
    """Why the server does not verify against *pem*, or this host's trust store, else ""."""
    context = client_context(pem)
    # External Secrets verifies with Go, which takes a CA that has no key usage extension.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    try:
        with (
            socket.create_connection((host, port), timeout=timeout) as raw,
            context.wrap_socket(raw, server_hostname=host),
        ):
            return ""
    except ssl.SSLCertVerificationError as exc:
        return exc.verify_message or str(exc)


def choose_bundle(
    host: str, port: int, timeout: float, stored: str, expected: str
) -> str:
    """The PEM bundle to store, or "" to leave the store as it is.

    Args:
        host: The server's name, which its certificate has to carry.
        port: The server's port.
        timeout: Seconds for each connection.
        stored: The PEM bundle in the cluster now, or "".
        expected: The one CA to trust, as bare hex SHA-384, or "".

    Returns:
        The PEM bundle to patch in, or "".

    Raises:
        UntrustedServerError: The server does not chain to *expected*, or to
            *stored* when there is no *expected*.
        OSError: The server cannot be reached, or does not speak TLS.
    """
    chain = server_chain(host, port, timeout)
    # A server that sends its leaf alone may be its own CA.
    authorities = chain[1:] or chain
    seen = "\n".join(f"    {fingerprint(der)}" for der in authorities)

    if expected:
        named = [der for der in authorities if normalized(fingerprint(der)) == expected]
        if not named:
            raise UntrustedServerError(
                f"{host}:{port} did not send the CA in DFE_VAULT_CA_FINGERPRINT. It sent:\n{seen}"
            )
        # The rest of the chain is the server's claim, so only the named CA is trusted.
        pem = bundle_pem(named)
        if problem := verify_problem(host, port, timeout, pem):
            raise UntrustedServerError(
                f"{host}:{port} does not chain to the CA in DFE_VAULT_CA_FINGERPRINT: {problem}"
            )
        say("OpenBao chains to the CA in DFE_VAULT_CA_FINGERPRINT")
        return pem

    if stored:
        if problem := verify_problem(host, port, timeout, stored):
            raise UntrustedServerError(
                f"{host}:{port} no longer verifies against the CA in the store: {problem}. It sent:\n"
                f"{seen}\n  If OpenBao's CA was replaced, set DFE_VAULT_CA_FINGERPRINT to the new one "
                "and run this again."
            )
        say("OpenBao still verifies against the CA in the store, so it stays")
        return ""

    pem = bundle_pem(authorities)
    if not verify_problem(host, port, timeout, None):
        say("OpenBao's CA is in this host's trust store")
        return pem
    if problem := verify_problem(host, port, timeout, pem):
        raise UntrustedServerError(
            f"{host}:{port} does not verify against the chain it sends: {problem}. "
            "Set DFE_VAULT_CA_BUNDLE to its CA as base64 PEM."
        )
    say(
        f"WARNING: nothing vouches for OpenBao's CA at {host}:{port}, so this run trusts"
    )
    say("what the server sent. Compare the SHA-384 fingerprints with OpenBao's own CA:")
    print(seen, file=sys.stderr)
    say("Set DFE_VAULT_CA_FINGERPRINT to one of them to refuse any other.")
    return pem


def main(argv: list[str] | None = None) -> int:
    """Run the command line."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--addr", required=True, help="OpenBao's URL")
    parser.add_argument(
        "--stored", default="", help="the caBundle in the cluster, as base64 PEM"
    )
    parser.add_argument(
        "--fingerprint", default="", help="SHA-384 of the one CA to trust"
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="seconds for each connection (default: %(default)s)",
    )
    args = parser.parse_args(argv)

    expected = normalized(args.fingerprint)
    if expected and not FINGERPRINT.fullmatch(expected):
        say(
            "ERROR: DFE_VAULT_CA_FINGERPRINT is not a SHA-384 fingerprint (96 hex digits)"
        )
        return 2
    try:
        url = urlsplit(args.addr)
        host, port = url.hostname, url.port or 443
        stored = base64.b64decode(args.stored, validate=True).decode("ascii")
    except (ValueError, binascii.Error) as exc:
        say(f"ERROR: {exc}")
        return 2
    if url.scheme == "http":
        say("OpenBao is on plain http, so there is no CA to trust")
        return 0
    if url.scheme != "https" or not host:
        say(f"ERROR: {args.addr!r} is not an http or https URL")
        return 2

    try:
        pem = choose_bundle(host, port, args.timeout, stored, expected)
    except UntrustedServerError as exc:
        say(f"ERROR: {exc}")
        return 1
    except OSError as exc:
        say(
            f"WARNING: no CA read from {host}:{port} ({exc}), so the store's caBundle is as it was"
        )
        return 0
    sys.stdout.write(base64.b64encode(pem.encode("ascii")).decode("ascii"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
