#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         _smoke.py
#  Purpose:      Run bootstrap/smoke-test-integration.sh against a fake kubectl
#                that answers from a fixture, so its tests need no cluster.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A fake `kubectl` first on PATH, and the smoke suite run under it.

The fake answers every ClickHouse query with 1, except the OTel freshness query,
which answers 0 for the first `otel_zero_answers` asks, and the queries over the
landing table, which answer from the POSTs the fake received. Each ask of the OTel
query is counted, so a test can tell polling from sampling.

A `kafka` fixture adds a broker namespace: its `pods` (name, labels, phase and a
role of broker, redpanda or other), the `topics` it holds, the `group_output`
a broker prints for `kafka-consumer-groups.sh` and the `dlq_retention_ms` its
topic describe shows (604800000 when absent, an authorisation error when None).
A pod with the role `other` ships
the Kafka tools and runs no broker, as Strimzi's cruise-control pod does. Every
exec into one of its pods is counted as `kafka_exec:<pod>`, and each groups read
as `groups_asked:<group>` (`--all-groups` for every group). A redpanda pod answers
`rpk topic describe -p` with `rpk_partitions` (one RF 3 partition at a high watermark
of 5 when absent), `rpk group list` with `rpk_groups` and `rpk group describe <group>`
with `rpk_describe`, each describe counted as `rpk_described:<group>`.

An exec of `python3 -` in dfe-engine runs the script it is handed for real, against
a stand-in `confluent_kafka` that answers OffsetFetch from `engine_offsets`: a group
id to its `[topic, partition, offset]` rows, or `{"error": text}` to raise. Its env
is `engine_env`, each run is counted as `engine_offsets` and the client config the
script built lands in the counts as `engine_conf`. Absent, the exec prints an error.

`hyperdx_store` adds a dfe-hyperdx deployment whose store probe answers the ping when
it is true, and otherwise prints that string and fails. The script handed to node is
syntax-checked by the real node, and lands in the counts as `hyperdx_probe`.
`documentdb_collections` adds a DocumentDB primary in cnpg whose psql counts that many
hyperdx collections, answering only an exec naming its postgres container. `engine_schema` adds a
dfe-engine deployment whose /readyz reports that schema verdict, and `engine_readyz`
one whose /readyz is that body verbatim. Each answers only
an exec naming its thin-chart container (`-c dfe-hyperdx`, `-c dfe-engine`).
`engine_contracts` maps each app with a contract init container to whether it wrote one, and the
check's own shell script runs over those files.
`workloads` adds the ready deployments of the app namespace (name, ready and the endpoint
they export to), and `metric_services` the ServiceNames with a fresh metric row, after
`metric_zero_answers` asks that find none, each ask counted as `metrics`.
`loader_copies_payload_to_raw` makes the landing table hold the whole payload in
_raw on every row.

The leading underscore keeps pytest from collecting this module as a test file.

    from _smoke import run_smoke

    out, counts = run_smoke({"otel_zero_answers": 0}, DFE_OTEL_WAIT="10")
"""

import json
import os
import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SMOKE = REPO_ROOT / "bootstrap" / "smoke-test-integration.sh"

# One ClickHouse pod that answers every query. `otel_zero_answers` is how many
# times the freshness query returns 0 before it returns 1, which is the collector
# that has not exported yet; the call count lands in FAKE_KUBECTL_CALLS.
FAKE_KUBECTL = """#!/usr/bin/env python3
import json, os, re, subprocess, sys, tempfile, time

args = sys.argv[1:]
with open(os.environ["FAKE_KUBECTL_FIXTURE"], encoding="utf-8") as fh:
    fixture = json.load(fh)
counts_file = os.environ["FAKE_KUBECTL_CALLS"]
try:
    with open(counts_file, encoding="utf-8") as fh:
        counts = json.load(fh)
except (OSError, ValueError):
    counts = {}
kafka = fixture.get("kafka")
# rpk topic describe -p at RF 3: REPLICAS prints as `[0 1 2]`, and HIGH-WATERMARK is always last.
RPK_PARTITIONS = (
    "PARTITION  LEADER  EPOCH  REPLICAS  LOG-START-OFFSET  HIGH-WATERMARK\\n"
    "0          1       2      [0 1 2]   0                 5"
)


def bump(key):
    counts[key] = counts.get(key, 0) + 1
    with open(counts_file, "w", encoding="utf-8") as fh:
        json.dump(counts, fh)
    return counts[key]


def namespace():
    return args[args.index("-n") + 1] if "-n" in args else ""


def exec_target():
    return next(a for a in args[args.index("exec") + 1:] if not a.startswith("-"))


def selected(labels, selector):
    for term in filter(None, selector.split(",")):
        if term.startswith("!"):
            if term[1:] in labels:
                return False
        elif "=" in term:
            key, value = term.split("=", 1)
            if labels.get(key) != value:
                return False
        elif term not in labels:
            return False
    return True


def kafka_pod(name):
    return next((p for p in kafka["pods"] if p["name"] == name), None)


def container_is(name):
    # kubectl refuses a -c naming no container in the pod.
    return "-c" not in args or args[args.index("-c") + 1] == name


def kafka_tool(pod, script):
    broker = pod["role"] == "broker"
    if "kafka-consumer-groups.sh" in script:
        asked = re.search(r"--group (\\S+)", script)
        bump("groups_asked:" + (asked[1] if asked else "--all-groups"))
        if broker:
            print(kafka.get("group_output", ""))
        else:
            print("Error: Executing consumer group command failed due to "
                  "Failed to create new KafkaAdminClient")
    elif broker and "kafka-topics.sh" in script and "--list" in script:
        print("\\n".join(kafka["topics"]))
    elif broker and "kafka-topics.sh" in script and "--describe" in script:
        # A broker that withholds DescribeConfigs prints the error, not the configs.
        retention = kafka.get("dlq_retention_ms", "604800000")
        if retention is None:
            print("Error while executing topic command : Topic authorization failed.")
        else:
            print(f"Topic: dfe_loader_dlq\\tPartitionCount: 3\\tReplicationFactor: 3\\t"
                  f"Configs: min.insync.replicas=2,retention.ms={retention}")
    elif broker and "kafka-get-offsets.sh" in script:
        print("main_land:0:5")
    sys.exit(0)


def kafka_rpk(rest):
    if rest[:2] == ["topic", "list"]:
        print("\\n".join(kafka["topics"]))
    elif rest[:2] == ["topic", "describe"]:
        print(kafka.get("rpk_partitions", RPK_PARTITIONS))
    elif rest[:2] == ["group", "list"]:
        print(kafka.get("rpk_groups", ""))
    elif rest[:2] == ["group", "describe"]:
        bump("rpk_described:" + rest[2])
        print(kafka.get("rpk_describe", ""))
    sys.exit(0)


if kafka and namespace() == kafka["namespace"]:
    if "exec" in args:
        pod = kafka_pod(exec_target())
        if pod is None:
            sys.exit(1)
        if "command -v rpk" in args:
            sys.exit(0 if pod["role"] == "redpanda" else 1)
        bump("kafka_exec:" + pod["name"])
        if "rpk" in args:
            kafka_rpk(args[args.index("rpk") + 1:])
        kafka_tool(pod, sys.stdin.read())
    if "pods" in args:
        selector = args[args.index("-l") + 1] if "-l" in args else ""
        columns = args[args.index("-o") + 1] if "-o" in args else ""
        for pod in kafka["pods"]:
            if selected(pod["labels"], selector):
                print(*([pod["name"], pod["phase"]] if "status.phase" in columns else [pod["name"]]))
        sys.exit(0)
    if "secret" in args:
        print("cHc=")
        sys.exit(0)
if kafka and args[:2] == ["get", "ns"]:
    sys.exit(0 if args[2] == kafka["namespace"] else 1)
if "hyperdx_store" in fixture and args[-3:] == ["get", "deploy", "dfe-hyperdx"]:
    sys.exit(0)
if "documentdb_collections" in fixture and namespace() == "cnpg":
    if "pods" in args:
        print("pod/dfe-documentdb-1")
        sys.exit(0)
    if "exec" in args and exec_target() == "pod/dfe-documentdb-1" and "psql" in args:
        if not container_is("postgres"):
            sys.exit(1)
        print(fixture["documentdb_collections"])
        sys.exit(0)
if ("engine_schema" in fixture or "engine_readyz" in fixture) and args[-3:] == [
    "get", "deploy", "dfe-engine"
]:
    sys.exit(0)
if "engine_contracts" in fixture and "get" in args and "initContainers" in args[-1]:
    print(*(f"content-{app}-contract" for app in fixture["engine_contracts"]), "auth-config-seed", sep="\\n")
    sys.exit(0)

def engine_python():
    bump("engine_offsets")
    answer = fixture.get("engine_offsets")
    if answer is None:
        print("Error: KafkaException: this fixture has no engine_offsets")
        sys.exit(1)
    conf_file = os.environ["FAKE_ENGINE_CONF"]
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.environ["FAKE_CONFLUENT_KAFKA"],
        "FAKE_ENGINE_OFFSETS": json.dumps(answer),
        "FAKE_ENGINE_CONF": conf_file,
        **fixture.get("engine_env", {}),
    }
    rest = args[args.index("python3") + 1:]
    done = subprocess.run([sys.executable, *rest], input=sys.stdin.read(), capture_output=True,
                          text=True, env=env, check=False)
    if os.path.exists(conf_file):
        with open(conf_file, encoding="utf-8") as fh:
            counts["engine_conf"] = json.load(fh)
        with open(counts_file, "w", encoding="utf-8") as fh:
            json.dump(counts, fh)
    sys.stdout.write(done.stdout)
    sys.exit(done.returncode)


def engine_contracts():
    with tempfile.TemporaryDirectory() as mount:
        for app in (a for a, wrote in fixture["engine_contracts"].items() if wrote):
            os.mkdir(os.path.join(mount, app))
            with open(os.path.join(mount, app, "config-schema.json"), "w", encoding="utf-8") as fh:
                fh.write("{}")
        env = {"PATH": os.environ["PATH"], "DFE_ENGINE_APP_CONTRACT_DIR": mount}
        done = subprocess.run(args[args.index("--") + 1:], env=env, check=False)
    sys.exit(done.returncode)


if "exec" in args:
    if exec_target() == "deploy/dfe-engine":
        if not container_is("dfe-engine"):
            sys.exit(1)
        if "python3" in args:
            engine_python()
        if "sh" in args:
            engine_contracts()
        checks = {"clickhouse": True, "schema": fixture.get("engine_schema", False)}
        print(json.dumps(fixture.get("engine_readyz", {"status": "ready", "checks": checks})))
        sys.exit(0)
    if exec_target() == "deploy/dfe-receiver":
        posted = sys.stdin.read()
        bump("posted")
        if '"_raw"' in posted:
            bump("posted_raw")
        sys.exit(0)
    if exec_target() == "deploy/dfe-hyperdx" and "node" in args:
        script = sys.stdin.read()
        counts["hyperdx_probe"] = script
        with open(counts_file, "w", encoding="utf-8") as fh:
            json.dump(counts, fh)
        checked = subprocess.run(["node", "--check", "-"], input=script, capture_output=True,
                                 text=True, check=False)
        if checked.returncode != 0:
            sys.stdout.write(checked.stderr)
            sys.exit(1)
        store = fixture.get("hyperdx_store")
        if not container_is("dfe-hyperdx") or store is None:
            sys.exit(1)
        print("ping ok: 1" if store is True else store)
        sys.exit(0 if store is True else 1)
    if "mongosh" in args or "wget" in args:
        sys.exit(1)
    query = args[args.index("--query") + 1] if "--query" in args else ""
    if "dfe.provider_log.source" in query:
        # Rows per provider-log source, e.g. {"eks-audit": 3}; a source not named has none.
        rows = fixture.get("provider_log_rows", {})
        print(next((n for source, n in rows.items() if "'" + source + "'" in query), 0))
        sys.exit(0)
    if "otel_logs" in query:
        # A real query runs through kubectl exec and takes seconds; this is how long one takes here.
        counts.setdefault("otel_times", []).append(time.time())
        time.sleep(fixture.get("otel_query_seconds", 0))
        asked = bump("otel")
        print(0 if asked <= fixture.get("otel_zero_answers", 0) else 1)
        sys.exit(0)
    if "otel_metrics" in query:
        # The services with a fresh metric row, after `metric_zero_answers` asks that find none.
        asked = bump("metrics")
        if asked > fixture.get("metric_zero_answers", 0):
            print("\\n".join(fixture.get("metric_services", [])))
        sys.exit(0)
    if "SHOW DATABASES" in query:
        print("dfe")
        sys.exit(0)
    # The landing table holds one row per POST, and a POST that carries a _raw
    # field of its own lands with it set. A loader that copies the payload into
    # _raw leaves no row with it NULL and none holding a line that is not JSON.
    copies_payload = fixture.get("loader_copies_payload_to_raw")
    if "_raw IS NULL" in query:
        print(0 if copies_payload else counts.get("posted", 0) - counts.get("posted_raw", 0))
    elif "length(_raw)" in query:
        print(0 if copies_payload else counts.get("posted_raw", 0))
    elif "LIKE" in query:
        print(counts.get("posted", 0))
    else:
        print(1)
    sys.exit(0)
if "workloads" in fixture and "deploy,statefulset" in args:
    for w in fixture["workloads"]:
        print(w["name"], w.get("ready", 1), w.get("endpoint", ""), sep="\t")
    sys.exit(0)
if "pods" in args:
    print("dfe-clickhouse-0")
    sys.exit(0)
if "secret" in args or "get" in args and "ns" in args:
    sys.exit(1)
sys.exit(1)
"""


# The confluent_kafka surface the engine's OffsetFetch script uses, answering from the fixture.
FAKE_CONFLUENT_KAFKA = """
class KafkaException(Exception):
    pass


class TopicPartition:
    def __init__(self, topic, partition=-1, offset=-1001, error=None):
        self.topic, self.partition, self.offset, self.error = topic, partition, offset, error


class ConsumerGroupTopicPartitions:
    def __init__(self, group_id, topic_partitions=None):
        self.group_id, self.topic_partitions = group_id, topic_partitions
"""
FAKE_CONFLUENT_ADMIN = """
import json, os
from concurrent.futures import Future

from confluent_kafka import ConsumerGroupTopicPartitions, KafkaException, TopicPartition


class AdminClient:
    def __init__(self, conf):
        with open(os.environ["FAKE_ENGINE_CONF"], "w", encoding="utf-8") as fh:
            json.dump(conf, fh)

    def list_consumer_group_offsets(self, request, **_kwargs):
        answer = json.loads(os.environ["FAKE_ENGINE_OFFSETS"])
        futures = {}
        for item in request:
            future = Future()
            if "error" in answer:
                future.set_exception(KafkaException(answer["error"]))
            else:
                rows = [TopicPartition(*row) for row in answer.get(item.group_id, [])]
                future.set_result(ConsumerGroupTopicPartitions(item.group_id, rows))
            futures[item.group_id] = future
        return futures
"""


def run_smoke(
    fixture: dict, **env_overrides: str
) -> tuple[subprocess.CompletedProcess, dict]:
    """The smoke suite against a fixed ClickHouse reading, and the call counts."""
    with tempfile.TemporaryDirectory() as tmp:
        bindir = Path(tmp)
        kubectl = bindir / "kubectl"
        kubectl.write_text(FAKE_KUBECTL, encoding="utf-8", newline="\n")
        kubectl.chmod(0o755)
        fixture_file = bindir / "fixture.json"
        fixture_file.write_text(json.dumps(fixture), encoding="utf-8", newline="\n")
        counts_file = bindir / "counts.json"
        package = bindir / "py" / "confluent_kafka"
        (package / "admin").mkdir(parents=True)
        (package / "__init__.py").write_text(
            FAKE_CONFLUENT_KAFKA, encoding="utf-8", newline="\n"
        )
        admin = package / "admin" / "__init__.py"
        admin.write_text(FAKE_CONFLUENT_ADMIN, encoding="utf-8", newline="\n")

        env = dict(os.environ)
        env["PATH"] = f"{bindir}{os.pathsep}{env['PATH']}"
        env["FAKE_KUBECTL_FIXTURE"] = str(fixture_file)
        env["FAKE_KUBECTL_CALLS"] = str(counts_file)
        env["FAKE_CONFLUENT_KAFKA"] = str(bindir / "py")
        env["FAKE_ENGINE_CONF"] = str(bindir / "engine-conf.json")
        env["DFE_OTEL_WAIT_INTERVAL"] = "1"
        env.update(env_overrides)
        out = subprocess.run(
            ["bash", str(SMOKE)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
        counts = (
            json.loads(counts_file.read_text(encoding="utf-8"))
            if counts_file.exists()
            else {}
        )
        return out, counts
