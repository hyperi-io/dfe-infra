#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_receiver_relay.py
#  Purpose:      Hold dfe-receiver and dfe-loader to a dead-letter queue that
#                keeps a remote site's records, on every profile.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""A deployment that takes a relay, set by the cluster secret's dfe.hyperi.io/relay.

dfe-engine writes the relay's binding, the durable file and held answers into the
receiver's overlay, so a case with a relay carries all three.

    python3 -m pytest scripts/tests/test_receiver_relay.py -q
"""

import re

import pytest

from _weave import REPO_ROOT, appset, deploy_repo, helm, render_app, weave

RELAY = {"dfe.hyperi.io/relay": "true"}
WEC_FILE = {"dfe.hyperi.io/wec_store": "file"}
APPS = ("dfe-receiver", "dfe-loader")
DIRECT = [("slim", "local"), ("slim", "aws"), ("mesh", "aws")]
BUS = [("single", "local"), ("scale", "aws")]
DLQ_PATH = "/var/spool/dfe/dlq"
SINGLE = ("single", "local")
SLIM = ("slim", "local")
KEPT = {"routing": {"dlq": {"file_durable": True}}}
BOUND = {
    "config": {
        **KEPT,
        "server": {"acknowledgements": {"enabled": True}},
        "ingest_bindings": {
            "credentials": {"site-a": {"orgs": ["acme"], "relay": {"site": "site-a"}}}
        },
    }
}


def _named(docs: list[dict], kind: str, name: str) -> dict | None:
    return next(
        (d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name), None
    )


def _found(docs: list[dict], kind: str, name: str) -> dict:
    found = _named(docs, kind, name)
    assert found is not None, f"no {kind} {name}"
    return found


def _queue(docs: list[dict], app: str) -> dict[str, str]:
    """The dead-letter queue's own environment names, less the app's prefix."""
    prefix = f"{app.upper().replace('-', '_')}_DLQ_"
    data = _found(docs, "ConfigMap", f"{app}-env")["data"]
    return {k.removeprefix(prefix): v for k, v in data.items() if k.startswith(prefix)}


def _dead_letter_claim(docs: list[dict], app: str) -> dict | None:
    """The claim behind the dead-letter path, None where the pod's own disk is."""
    pod = _found(docs, "Deployment", app)["spec"]["template"]["spec"]
    mounts = {m["mountPath"]: m["name"] for m in pod["containers"][0]["volumeMounts"]}
    volume = next(v for v in pod["volumes"] if v["name"] == mounts[DLQ_PATH])
    if "persistentVolumeClaim" not in volume:
        assert "emptyDir" in volume
        return None
    claim = volume["persistentVolumeClaim"]["claimName"]
    return _found(docs, "PersistentVolumeClaim", claim)


def _refused(app: str, profile: str, cloud: str, said: str, **options: object) -> None:
    with pytest.raises(weave().WeaveError, match=re.escape(said)) as refusal:
        render_app(app, profile, cloud, **options)
    assert "dfe.hyperi.io/relay" in str(refusal.value)


@pytest.mark.parametrize("app", [*APPS, "dfe-engine"])
@pytest.mark.parametrize(("profile", "cloud"), [*DIRECT, *BUS])
def test_without_the_annotation_the_render_is_as_it_was(app, profile, cloud) -> None:
    docs = render_app(app, profile, cloud, overlay={})

    assert docs == render_app(
        app, profile, cloud, overlay={}, annotations={"dfe.hyperi.io/relay": "false"}
    )
    if app == "dfe-engine":
        env = _found(docs, "ConfigMap", "dfe-engine-env")["data"]
        assert "DFE_ENGINE_INGEST_RELAY_READY" not in env
        return
    if (profile, cloud) in BUS:
        assert _queue(docs, app)["MODE"] == "kafka_only"
    else:
        off = {"dfe-receiver": {"ENABLED": "false"}, "dfe-loader": {"MODE": "disabled"}}
        assert _queue(docs, app) == off[app]
    assert _dead_letter_claim(docs, app) is None


@pytest.mark.parametrize("app", APPS)
@pytest.mark.parametrize("bound", [False, True], ids=["no relay yet", "relay bound"])
@pytest.mark.parametrize(("profile", "cloud"), DIRECT)
def test_with_no_kafka_dead_letters_go_to_a_claim_one_replica_owns(
    app, bound, profile, cloud
) -> None:
    overlay = BOUND if bound and app == "dfe-receiver" else {}
    docs = render_app(app, profile, cloud, overlay=overlay, annotations=RELAY)

    queue = _queue(docs, app)
    assert queue["MODE"] == "file_only"
    assert queue.get("ENABLED", "true") == "true"
    claim = _dead_letter_claim(docs, app)
    assert claim is not None
    assert claim["spec"]["resources"]["requests"]["storage"] == "2Gi"
    kept = claim["metadata"]["annotations"]["argocd.argoproj.io/sync-options"]
    assert kept == "Prune=false"
    assert _found(docs, "Deployment", app)["spec"]["strategy"] == {"type": "Recreate"}
    scaled = next(d for d in docs if d["kind"] == "ScaledObject")["spec"]
    assert (scaled["minReplicaCount"], scaled["maxReplicaCount"]) == (1, 1)


@pytest.mark.parametrize("app", APPS)
@pytest.mark.parametrize("bound", [False, True], ids=["no relay yet", "relay bound"])
@pytest.mark.parametrize(("profile", "cloud"), BUS)
def test_with_a_kafka_a_file_takes_what_it_turns_away_at_any_scale(
    app, bound, profile, cloud
) -> None:
    overlay = BOUND if bound and app == "dfe-receiver" else {}
    docs = render_app(app, profile, cloud, overlay=overlay, annotations=RELAY)
    before = render_app(app, profile, cloud, overlay={})

    queue = _queue(docs, app)
    assert queue["MODE"] == "cascade"
    assert queue.get("ENABLED", "true") == "true"
    assert _dead_letter_claim(docs, app) is None
    if app == "dfe-receiver":
        pod = _found(docs, "Deployment", app)["spec"]["template"]["spec"]
        limits = {v["name"]: v.get("emptyDir") for v in pod["volumes"]}
        assert limits["writable-dlq"] == {"sizeLimit": "1536Mi"}
    for kind, field in (("ScaledObject", None), ("Deployment", "strategy")):
        was, now = (next(d for d in r if d["kind"] == kind) for r in (before, docs))
        if field is None:
            assert now == was
        else:
            assert now["spec"][field] == was["spec"][field]


@pytest.mark.parametrize(("profile", "cloud"), [*DIRECT, *BUS])
def test_the_annotation_tells_the_engine(profile, cloud) -> None:
    docs = render_app("dfe-engine", profile, cloud, overlay={}, annotations=RELAY)

    env = _found(docs, "ConfigMap", "dfe-engine-env")["data"]
    assert env["DFE_ENGINE_INGEST_RELAY_READY"] == "true"


@pytest.mark.parametrize(("profile", "cloud"), [*DIRECT, *BUS])
def test_expected_fail_a_relay_with_no_annotation(profile, cloud) -> None:
    _refused("dfe-receiver", profile, cloud, "binds a relay", overlay=BOUND)


@pytest.mark.parametrize(("profile", "cloud"), [*DIRECT, *BUS])
def test_a_durable_file_alone_does_not_bring_the_guard(profile, cloud) -> None:
    docs = render_app("dfe-receiver", profile, cloud, overlay={"config": KEPT})

    assert _queue(docs, "dfe-receiver") == _queue(
        render_app("dfe-receiver", profile, cloud, overlay={}), "dfe-receiver"
    )


def test_both_annotations_share_the_receiver_s_claim() -> None:
    docs = render_app(
        "dfe-receiver",
        "slim",
        "local",
        overlay=BOUND,
        annotations={**RELAY, **WEC_FILE},
    )

    assert _queue(docs, "dfe-receiver") == {"ENABLED": "true", "MODE": "file_only"}
    claim = _dead_letter_claim(docs, "dfe-receiver")
    assert claim is not None
    assert claim["spec"]["resources"]["requests"]["storage"] == "2Gi"
    held = [d for d in docs if d["kind"] == "PersistentVolumeClaim"]
    assert held.count(claim) == 1
    strategy = _found(docs, "Deployment", "dfe-receiver")["spec"]["strategy"]
    assert strategy == {"type": "Recreate"}


def _set(path: str, value: object) -> dict:
    """``a.b.c`` set to ``value``, as a deploy repo's values would hold it."""
    for key in reversed(path.split(".")):
        value = {key: value}
    return value


def _env(name: str, value: object, key: str = "extraEnv") -> dict:
    """One variable, ``{P}`` standing for the app's own prefix."""
    return {key: {name: value}}


def _bound(path: str, value: object) -> dict:
    return {"config": {**BOUND["config"], **_set(path, value)}}


def _size(size: str) -> dict:
    return _set("writablePaths.dlq.persistence.size", size)


RECEIVER = ("dfe-receiver",)
LOADER = ("dfe-loader",)
FILE_PATH = "config.routing.dlq.file_path"
NESTED = "{P}_ROUTING__DLQ__"
ACK = "acknowledgements.enabled"
# A path off the dead-letter volume, which the guard refuses.
OFF_VOLUME = "/tmp"  # noqa: S108

# (name, apps, where, the deploy repo's values, what the refusal says)
REFUSED = [
    ("KEDA's ceiling", APPS, SLIM, {"keda": {"maxReplicaCount": 3}}, "3 replicas"),
    ("replicaCount", APPS, SLIM, {"replicaCount": 2}, "may run 2 replicas"),
    ("rolling", APPS, SLIM, _set("strategy.type", "RollingUpdate"), "not Recreate"),
    (
        "claim off",
        APPS,
        SLIM,
        _set("writablePaths.dlq.persistence.enabled", False),
        "not on a claim",
    ),
    ("path off", APPS, SLIM, _set("writablePaths.dlq.enabled", False), "no file"),
    ("file off", APPS, SLIM, _set("config.routing.dlq.file_enabled", False), "no file"),
    (
        "file off by env",
        APPS,
        SLIM,
        _env(NESTED + "FILE_ENABLED", False),
        "no file",
    ),
    ("path in config", APPS, SLIM, _set(FILE_PATH, OFF_VOLUME + "/dlq"), "not under"),
    (
        "path in configOverrides",
        APPS,
        SLIM,
        _set("configOverrides.routing.dlq.file_path", OFF_VOLUME + "/dlq"),
        "not under",
    ),
    ("path by env", APPS, SLIM, _env("{P}_DLQ_FILE_PATH", OFF_VOLUME), "not under"),
    ("path nested", APPS, SLIM, _env(NESTED + "FILE_PATH", OFF_VOLUME), "not under"),
    (
        "path by integrationEnv",
        APPS,
        SLIM,
        _env("{P}_DLQ_FILE_PATH", OFF_VOLUME, "integrationEnv"),
        "not under",
    ),
    ("path climbs out", APPS, SLIM, _set(FILE_PATH, DLQ_PATH + "/../x"), "not under"),
    ("path beside", APPS, SLIM, _set(FILE_PATH, DLQ_PATH + "-old"), "not under"),
    ("path empty", APPS, SLIM, _set(FILE_PATH, ""), "not under"),
    (
        "path on a Kafka",
        APPS,
        SINGLE,
        _set(FILE_PATH, OFF_VOLUME + "/dlq"),
        "not under",
    ),
    ("claim of 1Gi", APPS, SLIM, _size("1Gi"), "2Gi or more"),
    ("claim of 1Mi", APPS, SLIM, _size("1Mi"), "2Gi or more"),
    ("claim of 2G", APPS, SLIM, _size("2G"), "2Gi or more"),
    (
        "server acks",
        RECEIVER,
        SLIM,
        _bound("server." + ACK, False),
        "server.acknowledgements",
    ),
    (
        "grpc acks",
        RECEIVER,
        SINGLE,
        _set("configOverrides.grpc." + ACK, False),
        "grpc.acknowledgements",
    ),
    (
        "webhook acks by env",
        RECEIVER,
        SLIM,
        _env("{P}_WEBHOOK__ACKNOWLEDGEMENTS__ENABLED", False),
        "webhook.acknowledgements",
    ),
    (
        "loader's gRPC acks",
        LOADER,
        SLIM,
        _set("config.grpc." + ACK, False),
        "grpc.acknowledgements",
    ),
    (
        "loader's Kafka acks",
        LOADER,
        SINGLE,
        _set("config.kafka." + ACK, False),
        "kafka.acknowledgements",
    ),
    ("mode", APPS, SINGLE, _set("dlq.mode", "kafka_only"), "kafka_only"),
    ("mode empty", APPS, SINGLE, _set("dlq.mode", ""), "mode is"),
    ("file alone", APPS, SINGLE, _set("dlq.mode", "file_only"), "not on a claim"),
    ("off", APPS, SINGLE, _set("config.routing.dlq.enabled", False), "queue is off"),
    (
        "kafka off",
        APPS,
        SINGLE,
        _set("config.routing.dlq.kafka_enabled", False),
        "not on a claim",
    ),
    ("mode by env", APPS, SINGLE, _env("{P}_DLQ_MODE", "kafka_only"), "kafka_only"),
    ("mode nested", APPS, SINGLE, _env(NESTED + "MODE", "kafka_only"), "kafka_only"),
    ("mode empty by env", APPS, SINGLE, _env("{P}_DLQ_MODE", ""), 'mode is ""'),
    ("off by env", APPS, SINGLE, _env("{P}_DLQ_ENABLED", "false"), "queue is off"),
    ("off unquoted", APPS, SINGLE, _env("{P}_DLQ_ENABLED", False), "queue is off"),
    ("off empty", APPS, SINGLE, _env("{P}_DLQ_ENABLED", ""), "queue is off"),
    ("off nested", APPS, SINGLE, _env(NESTED + "ENABLED", False), "queue is off"),
    (
        "kafka off by env",
        APPS,
        SINGLE,
        _env("{P}_DLQ_KAFKA_ENABLED", False),
        "not on a claim",
    ),
    (
        "durable off by env",
        RECEIVER,
        SINGLE,
        {**BOUND, **_env(NESTED + "FILE_DURABLE", False)},
        "file_durable is not true",
    ),
    (
        "no durable file",
        RECEIVER,
        SINGLE,
        {"config": {k: v for k, v in BOUND["config"].items() if k != "routing"}},
        "file_durable is not true",
    ),
]


def _for(app: str, values: dict) -> dict:
    prefix = app.upper().replace("-", "_")
    maps = ("extraEnv", "integrationEnv")
    return {
        key: {n.format(P=prefix): v for n, v in value.items()} if key in maps else value
        for key, value in values.items()
    }


@pytest.mark.parametrize(
    ("app", "where", "values", "said"),
    [
        pytest.param(app, where, values, said, id=f"{app}-{name}")
        for name, apps, where, values, said in REFUSED
        for app in apps
    ],
)
def test_expected_fail_values_that_could_lose_a_dead_letter(
    app, where, values, said
) -> None:
    _refused(app, *where, said, overlay=_for(app, values), annotations=RELAY)


ALLOWED = [
    ("path below the mount", APPS, SLIM, _set(FILE_PATH, DLQ_PATH + "/relay")),
    ("claim of 3Gi", APPS, SLIM, _size("3Gi")),
    ("claim of 2048Mi", APPS, SLIM, _size("2048Mi")),
    ("Kafka acks with no Kafka", LOADER, SLIM, _set("config.kafka." + ACK, False)),
    ("gRPC acks on a Kafka", LOADER, SINGLE, _set("config.grpc." + ACK, False)),
]


@pytest.mark.parametrize(
    ("app", "where", "values"),
    [
        pytest.param(app, where, values, id=f"{app}-{name}")
        for name, apps, where, values in ALLOWED
        for app in apps
    ],
)
def test_values_that_keep_every_dead_letter_render(app, where, values) -> None:
    render_app(app, *where, overlay=_for(app, values), annotations=RELAY)


@pytest.mark.parametrize("app", APPS)
def test_the_annotation_alone_says_a_relay_is_ready(app) -> None:
    docs = render_app(
        app, *SLIM, overlay={"relay": {"ready": False}}, annotations=RELAY
    )

    assert _queue(docs, app)["MODE"] == "file_only"


@pytest.mark.parametrize("app", APPS)
@pytest.mark.parametrize(
    ("profile", "annotations", "ignored"),
    [
        ("mesh", RELAY, False),
        ("slim", RELAY, False),
        ("scale", RELAY, True),
        ("mesh", {}, True),
    ],
)
def test_argo_sets_one_replica_beside_a_claim_with_keda_off(
    app, profile, annotations, ignored
) -> None:
    values = {"keda": {"enabled": False}}
    docs = render_app(app, profile, "aws", overlay=values, annotations=annotations)
    with deploy_repo(app, overlay=values) as repo:
        target = weave().Target(
            app, profile, "aws", annotations=tuple(sorted(annotations.items()))
        )
        application = weave().application(REPO_ROOT, appset(), target, repo, helm())

    rules = application["spec"]["ignoreDifferences"]
    pointers = next(r for r in rules if r.get("kind") == "Deployment")["jsonPointers"]
    assert ("/spec/replicas" in pointers) is ignored
    if not ignored:
        assert _found(docs, "Deployment", app)["spec"]["replicas"] == 1
