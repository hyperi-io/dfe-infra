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

from _weave import render_app, weave

RELAY = {"dfe.hyperi.io/relay": "true"}
WEC_FILE = {"dfe.hyperi.io/wec_store": "file"}
APPS = ("dfe-receiver", "dfe-loader")
DIRECT = [("slim", "local"), ("slim", "aws"), ("mesh", "aws")]
BUS = [("single", "local"), ("scale", "aws")]
DLQ_PATH = "/var/spool/dfe/dlq"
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
    assert claim["spec"]["resources"]["requests"]["storage"] == "1Gi"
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
def test_expected_fail_a_durable_file_with_no_annotation(profile, cloud) -> None:
    said = "kafka_only" if (profile, cloud) in BUS else "queue is off"
    _refused("dfe-receiver", profile, cloud, said, overlay={"config": KEPT})


def test_both_annotations_share_the_receiver_s_claim() -> None:
    docs = render_app(
        "dfe-receiver",
        "slim",
        "local",
        overlay=BOUND,
        annotations={**RELAY, **WEC_FILE},
    )

    assert _queue(docs, "dfe-receiver") == {"ENABLED": "true", "MODE": "file_only"}
    held = [d for d in docs if d["kind"] == "PersistentVolumeClaim"]
    assert held.count(_dead_letter_claim(docs, "dfe-receiver")) == 1
    strategy = _found(docs, "Deployment", "dfe-receiver")["spec"]["strategy"]
    assert strategy == {"type": "Recreate"}


@pytest.mark.parametrize("app", APPS)
@pytest.mark.parametrize(
    ("overlay", "said"),
    [
        ({"keda": {"maxReplicaCount": 3}}, "may run 3 replicas"),
        ({"replicaCount": 2}, "may run 2 replicas"),
        ({"strategy": {"type": "RollingUpdate"}}, "not Recreate"),
        (
            {"writablePaths": {"dlq": {"persistence": {"enabled": False}}}},
            "not on a claim",
        ),
        ({"writablePaths": {"dlq": {"enabled": False}}}, "has no file"),
        ({"config": {"routing": {"dlq": {"file_enabled": False}}}}, "has no file"),
    ],
    ids=[
        "KEDA's ceiling",
        "replicaCount",
        "rolling",
        "claim off",
        "path off",
        "file off",
    ],
)
def test_expected_fail_values_that_undo_the_claim(app, overlay, said) -> None:
    _refused(app, "slim", "local", said, overlay=overlay, annotations=RELAY)


@pytest.mark.parametrize("app", APPS)
@pytest.mark.parametrize(
    ("overlay", "said"),
    [
        ({"dlq": {"mode": "kafka_only"}}, "kafka_only"),
        ({"dlq": {"mode": "file_only"}}, "not on a claim"),
        ({"config": {"routing": {"dlq": {"enabled": False}}}}, "queue is off"),
        ({"config": {"routing": {"dlq": {"kafka_enabled": False}}}}, "not on a claim"),
        ({"extraEnv": {"{app}_DLQ_MODE": "kafka_only"}}, "kafka_only"),
        ({"extraEnv": {"{app}_DLQ_ENABLED": "false"}}, "queue is off"),
    ],
    ids=["mode", "file alone", "off", "kafka off", "mode by env", "off by env"],
)
def test_expected_fail_values_that_undo_the_cascade(app, overlay, said) -> None:
    if "extraEnv" in overlay:
        prefix = app.upper().replace("-", "_")
        env = {k.format(app=prefix): v for k, v in overlay["extraEnv"].items()}
        overlay = {"extraEnv": env}
    _refused(app, "single", "local", said, overlay=overlay, annotations=RELAY)


def test_expected_fail_a_relay_with_no_durable_file() -> None:
    config = {k: v for k, v in BOUND["config"].items() if k != "routing"}
    _refused(
        "dfe-receiver",
        "single",
        "local",
        "file_durable is not true",
        overlay={"config": config},
        annotations=RELAY,
    )
