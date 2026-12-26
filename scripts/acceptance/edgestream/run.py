#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         acceptance/edgestream/run.py
#  Purpose:      Prove an EdgeStream Hub's way into DFE: its data over the VPN,
#                over the internet and over both and nothing else over either.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
#
#  Usage:
#    dfe-ops acceptance --suite edgestream --insecure --env-file run.env
#    (it forwards the datastore and the deploy repo and passes everything below)
"""edgestream.run -- the order the suite's rows happen in.

Each protocol gets two appliances, so a row about one can use the other as its
control. A row that cannot run because one before it failed is recorded failed,
so the table can't be read as green. What each decides is in ``steps``.
"""

import argparse
import os
import shlex
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import argo_sync
from ruamel.yaml.error import YAMLError

from acceptance.clients import Datastore
from acceptance.deploy_repo import COMMON, DeployRepo, admitting
from acceptance.edge import steps as edge
from acceptance.edgestream import hub, overlay, pods, steps
from acceptance.onboarding import wizard
from acceptance.source import steps as source_steps
from acceptance.source.run import report

PROTOCOLS = (hub.WIREGUARD, hub.OPENVPN)
TUNNEL_ROWS = (
    "http",
    "vector",
    "landed",
    "fenced",
    "isolated",
    "admin",
    "killswitch",
    "restart",
    "revoked",
    "admin-revoked",
)
INTERNET_ROWS = ("http", "landed", "vector", "shut")
POD_ROWS = ("apart", "http", "admin", "revoked", "admin-revoked")
# Of each protocol's three clients, two sit on different pods and are revoked.
REVOKED_SLOTS, KEPT_SLOT = ("a", "b"), "c"
type Send = Callable[[str, Sequence[dict]], hub.Reading]
# Argo renders the change, the tunnel's image is pulled, and its CA is made.
OPEN_DEADLINE = 900.0
CLOSE_DEADLINE = 600.0
NUDGE_EVERY = 60.0


class Suite:
    """One run: what it opened, what it started, and the rows it recorded."""

    def __init__(
        self,
        args: argparse.Namespace,
        repo: DeployRepo,
        store: Datastore,
    ) -> None:
        self.args = args
        self.kube = shlex.split(args.kubectl)
        self.repo = repo
        self.store = store
        self.run_id = edge.new_run_id()
        self.results: list[wizard.StepResult] = []
        self.clients: list[str] = []
        # The several pods' Secret with every client out, once one is written.
        self.ended: dict[str, str] = {}
        self.allow: list[str] = []
        self.pod = ""
        self.made_namespace = False

    def row(self, slug: str, verdict: tuple[bool, str]) -> bool:
        """Record one row and return whether it held."""
        held, detail = verdict
        edge.row(self.results, slug, "done" if held else "failed", detail)
        return held

    # --- the doors ----------------------------------------------------------------

    def nudge(self) -> None:
        """Have Argo read the deploy repo now rather than at its next poll."""
        argo_sync.hard_refresh(self.kube, self.args.argocd_namespace)
        refresh = "argocd.argoproj.io/application-set-refresh=true"
        namespace = ["-n", self.args.argocd_namespace]
        annotate = ["annotate", "applicationset", "--all", refresh, "--overwrite"]
        edge.kubectl(self.kube, *namespace, *annotate)

    def nudged(self, check: Callable[[], str], deadline: float) -> str:
        """Wait on *check*, nudging Argo as it goes, and return its last complaint."""
        last = -NUDGE_EVERY

        def nudging() -> str:
            nonlocal last
            if time.monotonic() - last >= NUDGE_EVERY:
                self.nudge()
                last = time.monotonic()
            return check()

        return steps.wait_until(nudging, deadline)

    def set_doors(self, *doors: str) -> None:
        """Write the receiver's doors and the run's senders, to the deploy repo."""
        text, self.allow = admitting(self.repo.original(COMMON), self.args.allow, doors)
        self.repo.change(
            COMMON, text, f"acceptance: open the {' and '.join(doors)} door"
        )

    def open(self) -> tuple[steps.Tunnel | None, edge.Endpoint | None]:
        """Open the VPN and the internet door at once and wait for both."""
        self.set_doors("tunnel", "loadbalancer")
        original = self.repo.original(overlay.TUNNEL)
        self.made_namespace = original is None and self.no_namespace()
        text = overlay.tunnel(original)
        self.repo.change(overlay.TUNNEL, text, "acceptance: an EdgeStream VPN")
        _, serving = steps.cluster_ip(
            self.kube, self.args.namespace, steps.RECEIVER_SERVICE
        )
        text = overlay.receiver(self.repo.original(overlay.RECEIVER), serving)
        self.repo.change(overlay.RECEIVER, text, "acceptance: open the Vector listener")
        found: list[steps.Tunnel] = []

        def check() -> str:
            try:
                found.append(
                    steps.find_tunnel(self.kube, self.args.namespace, self.forbidden())
                )
            except steps.SuiteError as exc:
                return str(exc)
            return ""

        problem = self.nudged(check, OPEN_DEADLINE)
        self.row("vpn-door", (not problem, problem or f"{found[0].server} is up"))
        endpoint, detail = edge.wait_endpoint(
            self.kube, self.args.namespace, self.allow, edge.ENDPOINT_DEADLINE
        )
        self.row("internet-door", (endpoint is not None, detail))
        if found:
            self.pod = found[0].pod
        return (found[0] if found else None), endpoint

    def forbidden(self) -> dict[str, tuple[str, str, int]]:
        """What a tunnel client must be refused at."""
        return {
            "dfe-engine": (self.args.namespace, "dfe-engine", 8000),
            "the deploy repo": ("forgejo", "dfe-forgejo", 3000),
        }

    # --- the VPN ------------------------------------------------------------------

    def appliance(
        self, tunnel: steps.Tunnel, name: str, protocol: str
    ) -> hub.Appliance:
        """Issue a client and boot an appliance on its file."""
        client = f"{self.run_id}-{name}"
        self.clients.append(client)
        text = steps.issue_client(self.kube, tunnel.pod, client, protocol)
        one = hub.Appliance(self.run_id, name, protocol)
        hosts = {tunnel.server: tunnel.address}
        one.start(self.args.appliance_network, text, tunnel.destination, hosts)
        return one

    def revoke(self, client: str) -> None:
        """Revoke a client on the pod that issued it."""
        steps.in_pod(self.kube, self.pod, "revoke-client", client)
        self.clients.remove(client)

    def over_tunnel(self, tunnel: steps.Tunnel, protocol: str) -> hub.Appliance | None:
        """Every row of one protocol, returning the appliance still connected at the end."""
        one = self.appliance(tunnel, f"{protocol}-a", protocol)
        other = self.appliance(tunnel, f"{protocol}-b", protocol)
        if not self.row(f"{protocol}-dial", steps.dialed(tunnel, (one, other))):
            for slug in TUNNEL_ROWS:
                self.row(f"{protocol}-{slug}", (False, "not tried: no tunnel"))
            return None
        ways = (
            ("http", one.post, tunnel.ingest_url),
            ("vector", one.push, tunnel.push_target),
        )
        self.sends(protocol, ways)
        probe = steps.sample(self.run_id, f"{protocol}-probe")
        self.row(f"{protocol}-fenced", steps.fenced(tunnel, one))
        self.row(f"{protocol}-isolated", steps.isolated(one, other))
        self.row(f"{protocol}-admin", steps.administered(self.kube, one))
        self.row(f"{protocol}-killswitch", steps.killed(tunnel, one, probe))
        one.restart()
        back, detail = steps.dialed(tunnel, (one, other))
        if back:
            sent = one.post(tunnel.ingest_url, probe)
            back, detail = sent.accepted, f"back on {one.address()}, a send got {sent}"
        self.row(f"{protocol}-restart", (back, detail))
        if back:
            self.revoke(f"{self.run_id}-{protocol}-a")
            self.row(f"{protocol}-revoked", steps.revoked(tunnel, one, other, probe))
            self.row(f"{protocol}-admin-revoked", steps.cut_off(self.kube, one, other))
        else:
            for slug in ("revoked", "admin-revoked"):
                self.row(f"{protocol}-{slug}", (False, "not tried: it never came back"))
        return other

    def sends(self, slug: str, ways: Sequence[tuple[str, Send, str]]) -> None:
        """Send the Hub's events each way given and look for each in the datastore."""
        landed = []
        for way, send, where in ways:
            kind = f"{slug}-{way}"
            events = steps.sample(self.run_id, kind)
            reading = hub.Reading(1)

            def check(send=send, where=where, events=events) -> str:
                nonlocal reading
                reading = send(where, events)
                return "" if reading.accepted else str(reading)

            # A new load balancer drops connections until its targets are healthy.
            problem = steps.wait_until(check, edge.ACCEPT_DEADLINE)
            arrived = (
                (False, f"{kind}: not sent")
                if problem
                else steps.landed(self.store, self.run_id, kind, len(events))
            )
            # A sender that hears no answer has sent only what the datastore holds.
            held = not problem and (reading.answered or arrived[0])
            self.row(kind, (held, f"{len(events)} event(s) to {where}: {reading}"))
            landed.append(arrived)
        held = all(ok for ok, _ in landed)
        self.row(f"{slug}-landed", (held, "; ".join(detail for _, detail in landed)))

    # --- the internet -------------------------------------------------------------

    def direct(self) -> hub.Appliance:
        """Boot an appliance with no tunnel."""
        one = hub.Appliance(self.run_id, "direct", hub.DIRECT)
        one.start(self.args.appliance_network)
        return one

    def over_internet(
        self, endpoint: edge.Endpoint | None, tunnelled: hub.Appliance | None
    ) -> None:
        """The Hub's events over the public door, then that door shut with the VPN left open."""
        if endpoint is None:
            for slug in INTERNET_ROWS:
                self.row(f"internet-{slug}", (False, "not tried: no public door"))
            return
        one = self.direct()
        self.sends("internet", (("http", one.post, endpoint.ingest_url),))
        # The receiver's contract keeps Vector's plaintext gRPC off every public door.
        opened = one.connects(endpoint.address, overlay.GRPC_PORT)
        where = f"{endpoint.address}:{overlay.GRPC_PORT}"
        detail = f"{where} {'opens' if opened else 'refuses'} a connection"
        self.row("internet-vector", (not opened, detail))
        self.set_doors("tunnel")
        probe = steps.sample(self.run_id, "shut-probe")

        def check() -> str:
            sent = one.post(endpoint.ingest_url, probe)
            return "the public door still answers" if sent.exit == 0 else ""

        problem = self.nudged(steps.steady(check), CLOSE_DEADLINE)
        if problem or tunnelled is None:
            why = problem or "no tunnel is up to show the receiver still answers"
            self.row("internet-shut", (False, why))
            return
        receiver, _ = steps.cluster_ip(
            self.kube, self.args.namespace, steps.RECEIVER_SERVICE
        )
        sent = tunnelled.post(f"http://{receiver}:{overlay.HTTP_PORT}/ingest", probe)
        detail = f"the public door is gone, and a send down the VPN got {sent}"
        self.row("internet-shut", (sent.accepted, detail))

    # --- several pods -------------------------------------------------------------

    def share(self, names: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
        """Issue clients from the one pod, then have several pods serve its identity.

        Args:
            names: Each client's protocol, by its name.

        Returns:
            Each client's file by name, and the Secret's files once the revoked are out.
        """
        texts = {}
        for name, protocol in names.items():
            self.clients.append(name)
            texts[name] = steps.issue_client(self.kube, self.pod, name, protocol)
        files = pods.identity(self.kube, self.pod)
        blocks = pods.live_blocks(self.kube, self.pod)
        going = [name for name in names if name.endswith(REVOKED_SLOTS)]
        # The pods to come hold no CA key so this one signs each list that revokes their clients.
        for name in going:
            self.revoke(name)
        after = files | {
            pods.CRL: self.revocations(),
            pods.PEERS: "\n".join(
                blocks[name] for name in names if name in blocks and name not in going
            ),
        }
        for name in list(self.clients):
            self.revoke(name)
        self.ended = files | {pods.CRL: self.revocations(), pods.PEERS: pods.NOBODY}
        files[pods.PEERS] = "\n".join(blocks[name] for name in names if name in blocks)
        pods.write_secret(self.kube, files)
        text = overlay.tunnel(self.repo.original(overlay.TUNNEL))
        text = overlay.shared(text, pods.SECRET, self.args.tunnel_pods)
        self.repo.change(overlay.TUNNEL, text, "acceptance: several tunnel pods")
        return texts, after

    def revocations(self) -> str:
        """The revocation list the one pod has signed so far."""
        return steps.in_pod(self.kube, self.pod, "cat", pods.IDENTITY[pods.CRL])

    def over_pods(self, tunnel: steps.Tunnel) -> None:
        """Clients on different pods of one tunnel, each reached and each revoked."""
        hub.sweep(self.run_id)
        names = {
            f"{self.run_id}-{protocol}-pod-{slot}": protocol
            for protocol in PROTOCOLS
            for slot in (*REVOKED_SLOTS, KEPT_SLOT)
        }
        texts, after = self.share(names)
        up: dict[str, int] = {}

        def check() -> str:
            nonlocal up
            up, waiting = pods.serving(self.kube)
            few = f"{len(up)} of {self.args.tunnel_pods} pods are up"
            return waiting or (few if len(up) < self.args.tunnel_pods else "")

        problem = self.nudged(check, OPEN_DEADLINE)
        detail = problem or f"{len(up)} pods on one identity: {', '.join(up)}"
        if not self.row("pods-up", (not problem, detail)):
            self.untried(PROTOCOLS, POD_ROWS, "the pods never came up")
            return
        fleet: dict[str, list[hub.Appliance]] = {protocol: [] for protocol in PROTOCOLS}
        for name, protocol in names.items():
            slot = name.removeprefix(f"{self.run_id}-")
            one = hub.Appliance(self.run_id, slot, protocol)
            hosts = {tunnel.server: tunnel.address}
            network = self.args.appliance_network
            one.start(network, texts[name], tunnel.destination, hosts)
            fleet[protocol].append(one)
        placed = [p for p in PROTOCOLS if self.on_pods(tunnel, p, fleet[p])]
        pods.write_secret(self.kube, after)
        for protocol in placed:
            *going, kept = fleet[protocol]
            probe = steps.sample(self.run_id, f"pods-{protocol}-probe")
            refused = [steps.revoked(tunnel, one, kept, probe) for one in going]
            self.row(f"pods-{protocol}-revoked", pods.every(refused))
            cut = [steps.cut_off(self.kube, one, kept) for one in going]
            self.row(f"pods-{protocol}-admin-revoked", pods.every(cut))
        still, waiting = pods.serving(self.kube)
        detail = waiting or f"restarts by pod: {up} before the revokes, {still} after"
        self.row("pods-stayed", (still == up, detail))

    def on_pods(
        self, tunnel: steps.Tunnel, protocol: str, fleet: Sequence[hub.Appliance]
    ) -> bool:
        """One protocol's clients on two pods, each sending and each reached."""
        *going, kept = fleet
        verdict = pods.apart(self.kube, tunnel, going)
        if verdict[0]:
            verdict = pods.every((verdict, pods.connected(tunnel, kept)))
        if not self.row(f"pods-{protocol}-apart", verdict):
            self.untried((protocol,), POD_ROWS[1:], "its clients aren't on two pods")
            return False
        probe = steps.sample(self.run_id, f"pods-{protocol}-http")
        sent = [(one.name, one.post(tunnel.ingest_url, probe)) for one in going]
        got = [(said.accepted, f"{name}: {said}") for name, said in sent]
        self.row(f"pods-{protocol}-http", pods.every(got))
        reached = [steps.administered(self.kube, one) for one in going]
        self.row(f"pods-{protocol}-admin", pods.every(reached))
        return True

    def untried(self, protocols: Sequence[str], slugs: Sequence[str], why: str) -> None:
        """Record several-pod rows that could not run as failed."""
        for protocol in protocols:
            for slug in slugs:
                self.row(f"pods-{protocol}-{slug}", (False, f"not tried: {why}"))

    # --- the run ------------------------------------------------------------------

    def prove(self) -> None:
        """Every row, in order."""
        several = self.args.tunnel_pods > 1
        if several and self.repo.original(overlay.TUNNEL) is not None:
            raise steps.SuiteError(
                f"--tunnel-pods replaces the tunnel's identity, and {overlay.TUNNEL} "
                "is this deployment's own tunnel"
            )
        hub.build()
        tunnel, endpoint = self.open()
        tunnelled = None
        for protocol in PROTOCOLS:
            if tunnel is None:
                for slug in ("dial", *TUNNEL_ROWS):
                    self.row(f"{protocol}-{slug}", (False, "not tried: no VPN"))
                continue
            tunnelled = self.over_tunnel(tunnel, protocol) or tunnelled
        self.over_internet(endpoint, tunnelled)
        if several and tunnel is not None:
            self.over_pods(tunnel)
        elif several:
            self.untried(PROTOCOLS, POD_ROWS, "no VPN")

    def close(self) -> None:
        """Remove what the run made and put the deploy repo back."""
        hub.sweep(self.run_id)
        if self.args.keep:
            print("  --keep: the deploy repo still opens both doors", file=sys.stderr)
            return
        for client in self.clients:
            try:
                steps.in_pod(self.kube, self.pod, "revoke-client", client)
            except steps.SuiteError as exc:
                self.row("clients", (False, f"{client} may still be valid: {exc}"))
        if self.ended:
            try:
                pods.write_secret(self.kube, self.ended)
            except steps.SuiteError as exc:
                why = f"the several pods' clients may still be valid: {exc}"
                self.row("clients", (False, why))
        restored, said = self.repo.restore()
        self.row("restored", (restored, "; ".join(said)))
        if restored:
            self.nudge()
        if restored and self.made_namespace:
            self.row("tunnel-removed", self.remove_tunnel())

    def no_namespace(self) -> bool:
        """Whether the cluster is known to hold no tunnel namespace yet."""
        read = ["get", "namespace", steps.NAMESPACE, "--ignore-not-found"]
        code, out, _ = edge.kubectl_text(self.kube, *read, "-o", "name")
        return code == 0 and not out.strip()

    def remove_tunnel(self) -> tuple[bool, str]:
        """Remove the tunnel's namespace once Argo no longer owns anything in it."""
        listing = [
            "-n",
            self.args.argocd_namespace,
            "get",
            "applications",
            "-o",
            "name",
        ]

        def check() -> str:
            code, out, err = edge.kubectl_text(self.kube, *listing)
            if code:
                return f"its Application can't be read: {hub.last_line(err)}"
            return "its Application is still there" if "/culvert-" in out else ""

        problem = self.nudged(check, CLOSE_DEADLINE)
        if problem:
            return False, problem
        delete = ["delete", "namespace", steps.NAMESPACE, "--ignore-not-found"]
        code, _, err = edge.kubectl(self.kube, *delete)
        return code == 0, hub.last_line(err) or f"namespace {steps.NAMESPACE} removed"


def run(args: argparse.Namespace) -> int:
    """Run the suite and return 0 only when every row held."""
    store = Datastore.from_env(os.environ)
    repo = DeployRepo(shlex.split(args.deploy_values))
    suite = Suite(args, repo, store)
    print(f"  edgestream run {suite.run_id}", file=sys.stderr)
    try:
        suite.prove()
    # Datastore.query raises the first three and a values file that is no YAML the last.
    except (RuntimeError, OSError, ValueError, YAMLError) as exc:
        suite.row("run", (False, source_steps.failure_line(exc)))
    finally:
        suite.close()
    print()
    print(report(suite.results, Path(args.shots_dir), secrets=(store.password,)))
    return wizard.exit_code(suite.results)


def build_parser() -> argparse.ArgumentParser:
    """Build the runner's arguments, which `dfe-ops acceptance` fills in."""
    parser = argparse.ArgumentParser(
        prog="edgestream",
        description="Prove an EdgeStream Hub's way into DFE, over the VPN and over the internet.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--namespace", required=True, help="the receiver's namespace")
    parser.add_argument("--argocd-namespace", default="argocd", help="Argo's namespace")
    parser.add_argument(
        "--kubectl", required=True, metavar="PREFIX", help="kubectl and its flags"
    )
    parser.add_argument(
        "--deploy-values",
        required=True,
        metavar="PREFIX",
        help="`dfe-ops deploy-values` and its flags",
    )
    parser.add_argument(
        "--allow",
        action="append",
        required=True,
        metavar="CIDR",
        help="a network the internet door admits, this machine's among them (repeatable)",
    )
    parser.add_argument(
        "--appliance-network",
        default="bridge",
        help="the docker network the appliances sit on",
    )
    parser.add_argument(
        "--tunnel-pods",
        type=int,
        default=1,
        metavar="N",
        help="above 1, also prove N culvert pods sharing one identity",
    )
    parser.add_argument(
        "--shots-dir", default=".tmp/edgestream", help="where the step table goes"
    )
    parser.add_argument(
        "--keep", action="store_true", help="leave the doors open, for a look"
    )
    return parser


if __name__ == "__main__":
    sys.exit(run(build_parser().parse_args()))
