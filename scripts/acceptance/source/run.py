#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         acceptance/source/run.py
#  Purpose:      Create a real source through the console (meta schema, receiver
#                match, transform, archive), feed it real data, and prove every
#                hop: its own table, the transform's columns, the archive.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
#
#  Usage:
#    python3 scripts/acceptance/source/run.py \
#        --ui-url https://dfe.example --engine-url https://dfe.example \
#        --engine-repo /path/to/dfe-engine --shots-dir .tmp/source --insecure
#    (the receiver, the datastore and the admin login come from the DFE_E2E_*
#     env that dfe-ops acceptance --suite source exports; --access-summary
#     is the stand-alone alternative for the login)
"""source.run -- the post-deploy source test, in a browser.

Runs AFTER the deploy's own POST has passed. It is the first thing an operator
does with a working deployment: add a source for real data, and see it land.

This file is the order the steps happen in and nothing else. What every source
has in common is in ``steps``; what is true of one kind of source is in
``cases``. Every step is a row in the report and a screenshot; a step the
console cannot do falls back to the engine API and says so, because that is a
finding about the console.
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import access_summary as access_summary_file
import argo_sync

from acceptance import footprint, review
from acceptance.clients import Datastore, Engine, companion, remove_source
from acceptance.onboarding import run as onboarding
from acceptance.onboarding import wizard
from acceptance.source import beats, cases, fetcher, steps

# The report's file name in the screenshot directory.
STEP_TABLE = "steps.txt"


def walk(
    run: cases.Run,
    case: cases.Case,
    archive_exec: list[list[str]],
    restart_exec: list[str],
) -> None:
    """Every source's journey, in one order, with the case filling in its own halves."""
    created = case.create(run)
    deployed = steps.record_deploy(run.driver, run.engine, case.name)
    steps.record_hyperdx_source(run.driver, run.engine, case.name, deployed)
    hints = case.provision(run)
    # After the case's files, not before: a restart that beats them to disk
    # leaves the app idling on a transform it has no program for.
    steps.apply_restarts(
        run.driver, restart_exec, [*created, *steps.reply_hints(deployed), *hints]
    )
    steps.record_table(run.driver, run.store, case.name)
    # A source with no transform and no fetcher has no app to wait for.
    reported = None
    if case.service:
        reported = steps.record_instance_up(
            run.driver,
            run.engine,
            case.service,
            case.name,
            case.instance_step,
            case.instance_deadline,
            case.reporting_deadline,
        )
    fed_at = time.monotonic()
    case.feed(run)
    if reported is not None:
        steps.record_reporting(
            run.driver, run.store, case.service, case.reporting_step, reported, fed_at
        )
    case.prove(run)
    steps.record_ceiling(
        run.driver,
        run.store,
        run.receiver_url,
        run.verify,
        run.run_id,
        run.args.receiver_door_bytes,
    )
    if case.archives:
        steps.record_archive(run.driver, archive_exec, case.name)
    if case.observes:
        steps.record_observe(
            run.driver,
            case.name,
            window=steps.observe_window(run.store, case.name, run.run_id),
        )


def teardown(run: cases.Run, case: cases.Case, api_url: str) -> None:
    """Remove what the run made, and prove HyperDX lost the view with it.

    The case's own cleanup runs on every path out, because it closes the receiver's
    unauthenticated listener and stops the beats pair, and an unreachable engine
    must not leave either behind.
    """
    try:
        remove_run_source(run, case, api_url)
    finally:
        try:
            run.driver.results.extend(case.cleanup(run))
        except (OSError, RuntimeError) as exc:
            run.driver.results.append(
                wizard.StepResult(
                    "cleanup", "failed", f"{case.name} cleanup did not finish: {exc}"
                )
            )


def remove_run_source(run: cases.Run, case: cases.Case, api_url: str) -> None:
    """Delete the run's source through the engine API and check HyperDX dropped its view."""
    driver = run.driver
    try:
        created = run.engine.call("GET", f"/sources/{case.name}").status == 200
    except (OSError, RuntimeError) as exc:
        # The step table is what this run produces; an engine that has gone away or
        # refused the login is a finding to print, not a traceback that loses every row above it.
        refused = f"the engine did not serve the run: {exc}"
        driver.results.append(wizard.StepResult("teardown", "failed", refused))
        return
    if created and not case.owns_source:
        driver.results.append(
            wizard.StepResult(
                "teardown",
                "kept",
                f"{case.name} was on the stack before the run, so it is left deployed",
            )
        )
    elif created and not run.args.keep:
        detail = remove_source(
            api_url,
            run.engine.verify,
            run.engine.token or "",
            case.name,
            onboarding.TEARDOWN_DEADLINE,
        )
        driver.results.append(
            wizard.StepResult(
                "teardown", "done" if detail.startswith("removed") else "failed", detail
            )
        )
        # A delete that leaves the source behind gives every team a view over a
        # table that no longer exists.
        state, detail = steps.assert_hyperdx_source_gone(
            run.engine, case.name, steps.HYPERDX_GONE_DEADLINE
        )
        driver.results.append(
            wizard.StepResult("hyperdx-source-removed", state, detail)
        )
    elif created:
        driver.results.append(
            wizard.StepResult("teardown", "kept", f"{case.name} left deployed (--keep)")
        )


def capture_diagnostics(
    prefix: list[str], label: str, timeout: float
) -> wizard.StepResult:
    """Run the capture --diagnostics-exec names, labelled *label*, stopped at *timeout* seconds.

    Returns:
        The diagnostics row. A capture that fails is skipped rather than failed: the run
        has already failed, and the bundle is only evidence of why.
    """
    command = [*prefix, "--label", label]
    try:
        proc = subprocess.Popen(command)
    except OSError as exc:
        why = f"could not start {prefix[0]}: {exc.strerror or exc}"
        return wizard.StepResult("diagnostics", "skipped", why)
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        why = f"the capture passed its {timeout:g}s and was stopped"
        return wizard.StepResult("diagnostics", "skipped", why)
    if code != 0:
        return wizard.StepResult("diagnostics", "skipped", f"the capture exited {code}")
    return wizard.StepResult(
        "diagnostics", "done", f"bundle {label} written before the teardown"
    )


def close_out(run: cases.Run, case: cases.Case, api_url: str) -> None:
    """Capture a failed run's diagnostics, then remove what the run made, whatever the capture did.

    The capture comes first because the teardown deletes the source, and the source's
    own transform pods with it.
    """
    driver, args = run.driver, run.args
    try:
        if args.diagnostics_exec and wizard.exit_code(driver.results):
            prefix = shlex.split(args.diagnostics_exec)
            row = capture_diagnostics(
                prefix, f"source-{case.name}", args.diagnostics_timeout
            )
            driver.results.append(row)
    finally:
        teardown(run, case, api_url)


def attempt(
    current: cases.Run,
    case: cases.Case,
    archive_exec: list[list[str]],
    restart_exec: list[str],
    prepare: Callable[[], None],
    read: Callable[[], footprint.Footprint],
    settled: Callable[[], str] | None = None,
) -> footprint.Footprint | None:
    """Sign in, read the deployment, then walk the case, turning any exception into a failed row.

    Args:
        current: The run.
        case: The case being walked.
        archive_exec: The archive assertion's command prefixes.
        restart_exec: The restart command prefix.
        prepare: Signs in and sweeps strays, before anything is read.
        read: Takes a footprint reading.
        settled: Waits for the writes `prepare` made to land, returning why not when they
            did not. None reads the deployment as it stands.

    Returns:
        The reading taken before the walk, or None when the run never got that far.
    """
    driver = current.driver
    before = None
    try:
        prepare()
        before, rows = footprint.baseline(read, settled)
        driver.results.extend(rows)
        walk(current, case, archive_exec, restart_exec)
    except Exception as exc:  # a Playwright timeout IS the finding
        driver.record("run", "failed", steps.failure_line(exc))
    return before


def conclude(
    current: cases.Run,
    case: cases.Case,
    api_url: str,
    before: footprint.Footprint | None,
    read: Callable[[], footprint.Footprint],
    settled: Callable[[], str] | None = None,
) -> None:
    """Capture and remove what the run made, then diff the deployment against its state before the run.

    Args:
        current: The run.
        case: The case that was walked.
        api_url: The engine API the teardown deletes through.
        before: The reading taken before the walk, or None when there was none to diff against.
        read: Takes a footprint reading.
        settled: Waits for the teardown's writes to land before the diff, returning why not
            when they did not. None reads the deployment as it stands.
    """
    close_out(current, case, api_url)
    if before is not None:
        keep = case.name if current.args.keep else ""
        rows = footprint.settle(before, read, keep_name=keep, settled=settled)
        current.driver.results.extend(rows)


def argo_settler(args: argparse.Namespace, kube: list[str]) -> Callable[[], str] | None:
    """The wait that lets Argo CD apply what the run wrote, or None where no cluster is read.

    A fresh deployment's first sign-in runs onboarding, and deleting a source removes its routing.
    Argo applies both at its next poll, so a reading taken straight after either is the deployment
    from before it.

    Args:
        args: The run's flags.
        kube: kubectl and the flags aiming it at the cluster. Empty on a target where nothing is captured.

    Returns:
        A function returning an empty string once the Applications settled, else why not.
    """
    if not kube:
        return None

    def settled() -> str:
        ok, detail = argo_sync.settle(
            kube, args.argocd_namespace, args.argo_settle_timeout
        )
        return "" if ok else detail

    return settled


def run(args: argparse.Namespace) -> int:
    from playwright.sync_api import sync_playwright

    admin_user = os.environ.get("DFE_E2E_ENGINE_USER", "admin")
    password = os.environ.get("DFE_E2E_ADMIN_PASSWORD", "")
    if args.access_summary:
        rows = access_summary_file.parse(
            Path(args.access_summary).read_text(encoding="utf-8")
        )
        admin_user, password = rows[access_summary_file.ADMIN_LABEL]
    if not password:
        print(
            "source: no login; pass --access-summary or run through dfe-ops acceptance",
            file=sys.stderr,
        )
        return 2
    store = Datastore.from_env(os.environ)
    case = cases.build(args)
    engine_repo = Path(args.engine_repo).resolve()
    if args.transform_repo:
        transform_repo = Path(args.transform_repo).resolve()
    elif case.companion_repo:
        transform_repo = companion(engine_repo, case.companion_repo)
    else:
        transform_repo = engine_repo
    # The vector case reads its program out of its own app's checkout, whatever --transform-repo names.
    if args.program_repo:
        program_repo = Path(args.program_repo).resolve()
    elif case.program_repo:
        program_repo = companion(engine_repo, case.program_repo)
    else:
        program_repo = None
    verify = not args.insecure
    # The API calls go straight to the engine when a forward is up: a deploy or a
    # delete can outlast a gateway's timeout. The console still goes through the gateway.
    api_url = os.environ.get("DFE_E2E_ENGINE_URL") or args.engine_url
    # What a fresh deployment's admin is changed to at its forced first-login change.
    new_password = os.environ.get("DFE_E2E_ADMIN_NEW_PASSWORD", "")
    engine = Engine(
        api_url,
        admin_user,
        password,
        verify or api_url != args.engine_url,
        new_password=new_password,
    )
    archive_exec = [shlex.split(one) for one in args.archive_exec]
    restart_exec = shlex.split(args.restart_exec)

    shots = Path(args.shots_dir)
    kube = shlex.split(args.kubectl)
    settled = argo_settler(args, kube)

    def read() -> footprint.Footprint:
        return footprint.capture(kube, args.namespace, engine)

    with sync_playwright() as play:
        browser = play.chromium.launch(
            channel=args.channel,
            headless=not args.headed,
            args=onboarding.resolver_args(args.resolve),
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 900}, ignore_https_errors=args.insecure
        )
        driver = onboarding.Driver(context.new_page(), args.ui_url, shots)
        # The reviews a held write opens are rows beside the steps that made them.
        engine.rows = driver.results
        current = cases.Run(
            driver=driver,
            engine=engine,
            store=store,
            args=args,
            name=case.name,
            run_id=f"src-{uuid.uuid4().hex[:12]}",
            engine_repo=engine_repo,
            transform_repo=transform_repo,
            program_repo=program_repo,
            receiver_url=os.environ.get("DFE_E2E_RECEIVER_URL", ""),
            verify=verify,
        )

        def prepare() -> None:
            if case.console:
                steps.open_console_settled(
                    driver,
                    engine,
                    admin_user,
                    password,
                    args.org,
                    args.first_user,
                    new_password,
                )
            else:
                engine.login()
                driver.record(
                    "login",
                    "done",
                    f"signed in to the engine API as {admin_user}, no console needed",
                )
            driver.record("sweep", "done", steps.sweep_strays(engine, verify))

        try:
            before = attempt(
                current, case, archive_exec, restart_exec, prepare, read, settled
            )
        finally:
            context.close()
            browser.close()

    conclude(current, case, api_url, before, read, settled)

    held = (
        password,
        new_password,
        store.password,
        engine.password,
        engine.token,
        os.environ.get(review.FORGE_PASSWORD_VAR, ""),
    )
    print()
    print(report(driver.results, shots, secrets=held))
    print(f"\nscreenshots: {shots}")
    return wizard.exit_code(driver.results)


def report(
    results: list[wizard.StepResult], shots: Path, secrets: tuple[str, ...] = ()
) -> str:
    """The step table plus a line naming each failed and each unproven row.

    Also written to STEP_TABLE beside the screenshots, so the two travel together
    as one record of the run. A detail is free text, an exception's first line
    among them, and the table is printed to a job log that can be public, so
    every secret the run holds is replaced before either copy is made.

    Args:
        results: The run's step rows, in the order they happened.
        shots: The screenshot directory.
        secrets: The run's passwords and token; an empty one is skipped.

    Returns:
        The report text.
    """
    lines = [wizard.report_table(results)]
    failed = [row.slug for row in results if row.status == "failed"]
    if failed:
        # By name, so a stage summary that says only "failed" points at the step that did.
        lines.append(f"\nFAILED: {', '.join(failed)}")
    unproven = [row.slug for row in results if row.status == "unproven"]
    if unproven:
        # A row that ran and could not decide is neither a pass nor a failure,
        # and is said again here so a long table cannot be read as green.
        lines.append(
            f"\nUNPROVEN: {', '.join(unproven)} -- read the detail before claiming the source works"
        )
    text = wizard.redact("\n".join(lines), secrets)
    shots.mkdir(parents=True, exist_ok=True)
    (shots / STEP_TABLE).write_text(text + "\n", encoding="utf-8")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="source",
        description="Create a source through the console and prove it end to end.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--ui-url", required=True, help="console base URL")
    parser.add_argument("--engine-url", required=True, help="engine API base URL")
    parser.add_argument(
        "--engine-repo",
        required=True,
        help="dfe-engine checkout (its e2e tests hold the synthetic filebeat corpus and its reader)",
    )
    parser.add_argument(
        "--transform-repo",
        default="",
        help="checkout holding the program the filebeat case uploads, dfe-transform-vrl (default: the case's own, beside the engine repo)",
    )
    parser.add_argument(
        "--program-repo",
        default="",
        help="checkout holding the program a case uploads, when its app ships one of its own; only the vector case needs it (default: dfe-transform-vector beside the engine repo)",
    )
    parser.add_argument(
        "--access-summary",
        default="",
        metavar="FILE",
        help="the deploy's own summary, for the login when not run through dfe-ops",
    )
    parser.add_argument(
        "--org",
        default="acceptance",
        help="organisation to create when the deployment still owes its setup wizard",
    )
    parser.add_argument(
        "--first-user",
        default="operator",
        help="first user to create when the deployment still owes its setup wizard",
    )
    parser.add_argument(
        "--archive-exec",
        action="append",
        default=[],
        metavar="PREFIX",
        help="command prefix that runs a shell inside one archiver replica, for the "
        "archive assertion; repeatable, one per replica (k8s: kubectl -n <ns> "
        "exec <pod> --; docker: docker exec dfe-archiver)",
    )
    parser.add_argument(
        "--restart-exec",
        default="",
        metavar="PREFIX",
        help="command prefix the runner appends one service name to, for the apps "
        "the engine reports it cannot apply where they stand; on Compose it "
        "runs the engine hint's own `make apply SERVICES=<service>` in the "
        "deployment's checkout, because that also creates a source's own "
        "container and a plain restart cannot; unused on Kubernetes, where "
        "the controller rolls the pod",
    )
    parser.add_argument(
        "--case",
        default="filebeat",
        choices=tuple(cases.CASES),
        help="filebeat pushes dfe-engine's synthetic lines at the receiver through the bundled VRL; "
        "vector pushes the same lines through the same program run by a "
        "supervised Vector; elastic pushes cisco_ios lines at a transform "
        "compiled into its app; syslog sends the demo's cisco-asa and fortinet "
        "lines to the receiver's syslog listeners; cloudwatch authors a meta "
        "schema and lets a fetcher pull an AWS upstream",
    )
    parser.add_argument(
        "--aws-service",
        default="cloudwatch_logs",
        choices=tuple(sorted(fetcher.AWS_CASES)),
        help="the AWS service the cloudwatch case's fetcher polls",
    )
    parser.add_argument(
        "--aws-region",
        default=os.environ.get("DFE_E2E_AWS_REGION", ""),
        help="region the fetcher signs for (default: DFE_E2E_AWS_REGION)",
    )
    parser.add_argument(
        "--aws-log-group",
        default=os.environ.get("DFE_E2E_AWS_LOG_GROUP", ""),
        help="CloudWatch log group to poll (default: DFE_E2E_AWS_LOG_GROUP)",
    )
    parser.add_argument(
        "--poll-interval-secs",
        type=int,
        default=60,
        help="how often the fetcher polls its upstream",
    )
    parser.add_argument(
        "--per-module",
        type=int,
        default=20,
        help="corpus lines per filebeat module to feed",
    )
    parser.add_argument(
        "--receiver-door-bytes",
        type=int,
        default=steps.RECORD_CAP,
        metavar="BYTES",
        help="the receiver's request body limit, the DFE-wide record cap by default; "
        "the record-ceiling step sends one record just over it, which must be "
        "refused with 413, and one just under, which must land in dfe.main "
        "(0 leaves the step out)",
    )
    parser.add_argument(
        "--via",
        default="post",
        choices=("post", *cases.SHIPPED),
        help="how the pushed cases reach the receiver: post wraps each corpus line "
        "and POSTs it, logstash stands a real filebeat and logstash pair beside "
        "a compose deployment and pushes the envelope a deployment sends, and "
        "beats stands a filebeat alone shipping lumberjack straight to the "
        "receiver, whose listener the run switches on and puts back",
    )
    parser.add_argument(
        "--beats-network",
        default="",
        metavar="NETWORK",
        help="docker network the stack runs on, which the --via logstash and "
        "--via beats containers join",
    )
    parser.add_argument(
        "--beats-receiver-url",
        default="http://dfe-receiver:8080/ingest",
        metavar="URL",
        help="the receiver's ingest URL as seen from that network",
    )
    parser.add_argument(
        "--beats-lumberjack",
        default=f"dfe-receiver:{beats.BEATS_PORT}",
        metavar="HOST:PORT",
        help="the receiver's lumberjack listener as seen from that network, which "
        "--via beats ships to",
    )
    parser.add_argument(
        "--syslog-host",
        default="dfe-receiver",
        metavar="HOST",
        help="the receiver as the syslog sender reaches it; the syslog case sends here",
    )
    parser.add_argument(
        "--syslog-port", type=int, default=514, help="the receiver's TCP syslog port"
    )
    parser.add_argument(
        "--syslog-udp-port",
        type=int,
        default=514,
        help="the receiver's UDP syslog port",
    )
    parser.add_argument(
        "--syslog-exec",
        default="",
        metavar="PREFIX",
        help="command prefix that runs bash where the receiver's syslog ports are "
        "reachable, as the syslog case's sender (k8s: kubectl -n <ns> exec -i "
        "<pod> --; docker: docker exec -i <container>). Empty sends from this machine",
    )
    parser.add_argument(
        "--syslog-lines",
        type=int,
        default=20,
        help="lines per vendor each transport sends, from the vendored demo corpus",
    )
    parser.add_argument(
        "--flow-host",
        default="",
        metavar="HOST",
        help="where the flow case sends NetFlow, IPFIX and sFlow datagrams over UDP "
        "(default: the host of the receiver's ingest URL)",
    )
    parser.add_argument(
        "--flow-netflow-port",
        type=int,
        default=2055,
        help="the receiver's UDP port for NetFlow v5, v9 and IPFIX, which it senses per datagram",
    )
    parser.add_argument(
        "--flow-sflow-port",
        type=int,
        default=6343,
        help="the receiver's UDP port for sFlow v5",
    )
    parser.add_argument(
        "--receiver-metrics-url",
        default=os.environ.get("DFE_E2E_RECEIVER_METRICS_URL", ""),
        metavar="URL",
        help="the receiver's /metrics, whose syslog counters the syslog case "
        "asserts (default: DFE_E2E_RECEIVER_METRICS_URL)",
    )
    parser.add_argument(
        "--receiver-metrics-selector",
        default="",
        metavar="SELECTOR",
        help="label selector of the receiver's pods. With --kubectl, the syslog case "
        "sums the counters of every running pod in --namespace instead of "
        "reading --receiver-metrics-url",
    )
    parser.add_argument(
        "--shots-dir", default=".tmp/source", help="where the per-step screenshots go"
    )
    parser.add_argument(
        "--channel",
        default="chrome",
        help="browser channel; chrome is the testing browser",
    )
    parser.add_argument("--headed", action="store_true", help="show the browser")
    parser.add_argument("--keep", action="store_true", help="leave the source deployed")
    parser.add_argument(
        "--kubectl",
        default="",
        metavar="PREFIX",
        help="kubectl and the flags that aim it at the deployment's cluster, as one string. "
        "Given, the run reads the receiver's ConfigMaps, the Deployments and the "
        "harness namespaces before and after, and fails on any difference. Without "
        "it only the engine's sources and the receiver overlay are compared",
    )
    parser.add_argument(
        "--namespace", default="dfe", help="the app namespace --kubectl reads"
    )
    parser.add_argument(
        "--argocd-namespace",
        default="argocd",
        help="namespace holding the Argo Applications --kubectl hard-refreshes before the "
        "baseline and the final reading are taken, so what the run wrote has landed",
    )
    parser.add_argument(
        "--argo-settle-timeout",
        type=float,
        default=600.0,
        metavar="SECONDS",
        help="seconds the Applications have to settle before each reading; a run that "
        "outlasts it fails its no-trace row",
    )
    parser.add_argument(
        "--diagnostics-exec",
        default="",
        metavar="PREFIX",
        help="command the runner appends `--label source-<name>` to and runs "
        "once, when a step failed and before the teardown removes the "
        "source and its transform pods (k8s: dfe-ops diagnostics --dir DIR "
        "<kubectl flags>). Empty captures nothing",
    )
    parser.add_argument(
        "--diagnostics-timeout",
        type=float,
        default=360.0,
        metavar="SECONDS",
        help="seconds the capture runs before it is stopped",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="accept a certificate this machine does not trust",
    )
    parser.add_argument(
        "--resolve",
        action="append",
        default=[],
        metavar="HOST:IP",
        type=onboarding._host_ip,
        help="resolve HOST to IP inside the browser (repeatable)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
