#  Project:      dfe-infra
#  File:         acceptance/edgestream/hub.py
#  Purpose:      A container that stands in for an EdgeStream Hub appliance: it
#                dials with culvert's client file, and sends as the Hub sends.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""edgestream.hub -- one appliance outside the cluster, driven through docker.

What runs inside is ``appliance/appliance.sh``. The client file goes in through
``docker cp``, so no key is ever on a command line.
"""

import gzip
import io
import json
import subprocess
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from argo_sync import last_line

CONTEXT = Path(__file__).resolve().parent / "appliance"
IMAGE = "dfe-acceptance-appliance"
LABEL = "dfe.hyperi.io/acceptance"
WIREGUARD, OPENVPN, DIRECT = "wireguard", "openvpn", "none"
# Where each client reads its file, under the name the Hub's own unit would take.
CLIENT_FILES = {
    WIREGUARD: "etc/wireguard/hub.conf",
    OPENVPN: "etc/openvpn/client/hub.ovpn",
}
BUILD_TIMEOUT = 900
COMMAND_TIMEOUT = 120
CONNECT_SECONDS = 5


class ApplianceError(RuntimeError):
    """Docker could not build, start or drive an appliance."""


@dataclass(frozen=True, slots=True)
class Reading:
    """What a sender said: its exit code, the HTTP status, and its last line of complaint.

    The status is empty for a sender that hears no answer, as Vector's is.
    """

    exit: int
    status: str = "000"
    detail: str = ""

    @property
    def answered(self) -> bool:
        """Whether the sender hears what the far end made of a send."""
        return bool(self.status)

    @property
    def accepted(self) -> bool:
        """Whether the far end answered 2xx, or the sender that hears nothing raised no error."""
        return self.exit == 0 and self.status[:1] in ("", "2")

    def __str__(self) -> str:
        said = f" ({self.detail})" if self.detail else ""
        status = f"HTTP {self.status}" if self.answered else "no answer to read"
        return f"{status}, exit {self.exit}{said}"


def docker(
    *argv: str, stdin: bytes | None = None, timeout: int = COMMAND_TIMEOUT
) -> tuple[int, str, str]:
    """Run docker and return (exit code, stdout, stderr), a timeout reading as exit 124.

    Raises:
        ApplianceError: Docker is not installed.
    """
    try:
        done = subprocess.run(
            ["docker", *argv],
            input=stdin,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"docker {argv[0]} gave no answer in {timeout}s"
    except FileNotFoundError as exc:
        raise ApplianceError("docker is not on PATH") from exc
    return (
        done.returncode,
        done.stdout.decode("utf-8", "replace"),
        done.stderr.decode("utf-8", "replace"),
    )


def build() -> None:
    """Build the appliance image.

    Raises:
        ApplianceError: The build failed.
    """
    code, _, err = docker("build", "-t", IMAGE, str(CONTEXT), timeout=BUILD_TIMEOUT)
    if code:
        raise ApplianceError(f"the appliance image did not build: {last_line(err)}")


def client_archive(path: str, content: str) -> bytes:
    """Return a tar holding *content* at *path*, readable by root alone."""
    data = content.encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        entry = tarfile.TarInfo(path)
        entry.size, entry.mode = len(data), 0o600
        archive.addfile(entry, io.BytesIO(data))
    return buffer.getvalue()


class Appliance:
    """One stand-in Hub: its container, its tunnel and what it sends."""

    def __init__(self, run_id: str, name: str, protocol: str) -> None:
        self.run_id = run_id
        self.name = f"{run_id}-{name}"
        self.protocol = protocol

    def start(
        self,
        network: str,
        client: str = "",
        destination: str = "",
        hosts: Mapping[str, str] | None = None,
    ) -> None:
        """Create the container, hand it culvert's file, and boot it.

        Args:
            network: The docker network it sits on.
            client: The client file's text, empty for an appliance with no tunnel.
            destination: The Hub's Destination Routing, a CIDR.
            hosts: Names it must resolve to a given address.

        Raises:
            ApplianceError: Docker refused a step.
        """
        create = ["create", "--name", self.name, "--init", "--network", network]
        create += ["--label", f"{LABEL}={self.run_id}", "--cap-add", "NET_ADMIN"]
        create += ["--device", "/dev/net/tun", "-e", f"PROTOCOL={self.protocol}"]
        create += ["-e", f"DESTINATION={destination}"]
        for host, address in (hosts or {}).items():
            create += ["--add-host", f"{host}:{address}"]
        self._must(*create, IMAGE)
        if client:
            archive = client_archive(CLIENT_FILES[self.protocol], client)
            self._must("cp", "-", f"{self.name}:/", stdin=archive)
        self._must("start", self.name)

    def _must(self, *argv: str, stdin: bytes | None = None) -> None:
        code, _, err = docker(*argv, stdin=stdin)
        if code:
            raise ApplianceError(f"docker {argv[0]} {self.name}: {last_line(err)}")

    def run(
        self, *argv: str, stdin: bytes | None = None, env: Sequence[str] = ()
    ) -> tuple[int, str, str]:
        """Run a command inside the appliance."""
        flags = [flag for pair in env for flag in ("-e", pair)]
        return docker("exec", "-i", *flags, self.name, *argv, stdin=stdin)

    def address(self) -> str:
        """Return its address on the tunnel, empty while it has none."""
        code, out, _ = self.run("appliance", "address")
        return out.strip() if code == 0 else ""

    def route(self, address: str) -> str:
        """Return the kernel's answer for where a packet to *address* goes."""
        _, out, err = self.run("ip", "route", "get", address)
        lines = out.strip().splitlines()
        return lines[0].strip() if lines else last_line(err)

    def read(self, path: str) -> str:
        """Return a file's text, empty where there is none."""
        code, out, _ = self.run("cat", path)
        return out if code == 0 else ""

    def log(self) -> str:
        """Return the last thing the appliance said about its tunnel."""
        _, out, err = docker("logs", "--tail", "5", self.name)
        return last_line(err) or last_line(out)

    def down(self) -> tuple[bool, str]:
        """Stop the tunnel, and say whether it stopped."""
        code, _, err = self.run("appliance", "down")
        return code == 0, last_line(err)

    def restart(self) -> None:
        """Reboot the appliance.

        Raises:
            ApplianceError: Docker refused to restart it.
        """
        self._must("restart", "-t", "1", self.name)

    def post(self, url: str, events: Sequence[dict]) -> Reading:
        """Send *events* as the Hub's ``http`` destination does, one gzip JSON array."""
        body = gzip.compress(json.dumps(list(events)).encode())
        quiet = ["-sS", "-o", "/dev/null", "-w", "%{http_code}"]
        limits = ["--connect-timeout", str(CONNECT_SECONDS), "--max-time", "30"]
        headers = ["-H", "Content-Type: application/json"]
        headers += ["-H", "Content-Encoding: gzip"]
        argv = ["curl", *quiet, *limits, *headers, "--data-binary", "@-", url]
        code, out, err = self.run(*argv, stdin=body)
        return Reading(code, out.strip()[-3:] or "000", last_line(err))

    def push(self, target: str, events: Sequence[dict]) -> Reading:
        """Send *events* as the Hub's ``vector`` destination does, over Vector's gRPC.

        Vector exits 0 once its input ends whether or not the far end took it, so
        only the row in the datastore proves this send.
        """
        body = "".join(f"{json.dumps(event)}\n" for event in events).encode()
        # Vector leaves ${RECEIVER} as text without this flag.
        fill = "--dangerously-allow-env-var-interpolation"
        argv = ["vector", "--quiet", fill, "--config", "/etc/vector/hub.yaml"]
        code, out, err = self.run(*argv, stdin=body, env=[f"RECEIVER={target}"])
        return Reading(code, "", last_line(err) or last_line(out))

    def connects(self, address: str, port: int) -> bool:
        """Return whether a TCP connection to *address* opens."""
        wait = str(CONNECT_SECONDS)
        return self.run("nc", "-z", "-w", wait, address, str(port))[0] == 0


def sweep(run_id: str) -> None:
    """Remove every container this run made."""
    _, out, _ = docker("ps", "-aq", "--filter", f"label={LABEL}={run_id}")
    if out.split():
        docker("rm", "-f", *out.split())
