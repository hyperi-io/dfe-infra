#  Project:      dfe-infra
#  File:         scripts/tests/test_ui_engine_url.py
#  Purpose:      Prove the console's server side is pointed at the engine in the
#                namespace the release actually lands in.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""Where dfe-ui's server side looks for the engine.

The console's login and every server-rendered page fetch INTERNAL_API_URL. A host
derived from {project}-{env} is the namespace only when DFE_NAMESPACE happens to
be dfe-<DFE_ENV>: with DFE_ENV=test and DFE_NAMESPACE=dfe-local it names
dfe-engine.dfe-test, and the login page fails before it draws the form.
The deployed dfe-ui Application takes its namespace and posture from the cluster
secret, and a deployer names an engine elsewhere in its instance values, through
config.internalApiUrl or the env itself. HYPERDX_URL, the embedded HyperDX the
console frames, follows config.hyperdxUrl and config.hyperdxHostname the same way.
The URL is https and Node trusts the in-cluster CA, or plain http with inClusterTls.engine off.

    python3 -m pytest scripts/tests/test_ui_engine_url.py -q

Needs `helm` on PATH and the scalo-service library (_weave.library).
"""

import pytest

from _gate import effective_env
from _weave import render_app


def _internal_api_url(namespace: str, env: str, overlay: dict | None = None) -> object:
    docs = render_app(
        "dfe-ui", "slim", "local", namespace=namespace, env=env, overlay=overlay
    )
    return effective_env(docs, "Deployment/dfe-ui")["INTERNAL_API_URL"]


@pytest.mark.parametrize(
    ("namespace", "env"), [("dfe-local", "test"), ("dfe-prod", "prod")]
)
def test_the_engine_is_found_in_the_release_namespace_not_one_built_from_env(
    namespace: str, env: str
) -> None:
    assert _internal_api_url(namespace, env) == (
        f"https://dfe-engine.{namespace}.svc.cluster.local:8000"
    )


def test_an_explicit_url_still_wins() -> None:
    overlay = {"extraEnv": {"INTERNAL_API_URL": "http://engine.example:8000"}}
    assert (
        _internal_api_url("dfe-local", "test", overlay) == "http://engine.example:8000"
    )


def test_config_internal_api_url_names_an_engine_elsewhere() -> None:
    overlay = {"config": {"internalApiUrl": "http://engine.example:8000"}}
    assert (
        _internal_api_url("dfe-local", "test", overlay) == "http://engine.example:8000"
    )


def test_the_ui_trusts_the_in_cluster_ca_for_the_engine() -> None:
    off = {"inClusterTls": {"otlp": False}}
    docs = render_app("dfe-ui", "slim", "local", namespace="dfe-local", overlay=off)
    env = effective_env(docs, "Deployment/dfe-ui")
    assert env["NODE_EXTRA_CA_CERTS"] == "/etc/dfe-tls/ca.crt"
    cert = next(d for d in docs if d["kind"] == "Certificate")
    assert cert["spec"]["secretName"] == "dfe-ui-tls"
    pod = next(d for d in docs if d["kind"] == "Deployment")["spec"]["template"]["spec"]
    (volume,) = [v["secret"] for v in pod["volumes"] if v["name"] == "dfe-tls"]
    assert volume["secretName"] == "dfe-ui-tls"
    assert volume["items"] == [{"key": "ca.crt", "path": "ca.crt"}], "never the key"
    for container in [*pod["initContainers"], *pod["containers"]]:
        paths = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
        if container["name"] != "wait-for-engine":
            assert paths["dfe-tls"] == "/etc/dfe-tls", container["name"]


def test_with_both_its_hops_off_no_ca_is_named_and_no_cert_is_issued() -> None:
    off = {"inClusterTls": {"engine": False, "otlp": False}}
    docs = render_app("dfe-ui", "slim", "local", namespace="dfe-local", overlay=off)
    env = effective_env(docs, "Deployment/dfe-ui")
    assert env["INTERNAL_API_URL"] == (
        "http://dfe-engine.dfe-local.svc.cluster.local:8000"
    )
    assert "NODE_EXTRA_CA_CERTS" not in env
    assert not [d for d in docs if d["kind"] == "Certificate"]


def _hyperdx_url(domain: str, config: dict | None = None) -> object:
    overlay = {"config": config} if config is not None else None
    docs = render_app("dfe-ui", "slim", "local", domain=domain, overlay=overlay)
    return effective_env(docs, "Deployment/dfe-ui")["HYPERDX_URL"]


def test_the_hyperdx_url_follows_the_domain_and_its_config_keys() -> None:
    assert _hyperdx_url("example.test") == "https://hyperdx.example.test"
    assert (
        _hyperdx_url("example.test", {"hyperdxHostname": "logs"})
        == "https://logs.example.test"
    )
    explicit = {"hyperdxUrl": "https://observe.example.test", "hyperdxHostname": "logs"}
    assert _hyperdx_url("example.test", explicit) == "https://observe.example.test"
    assert _hyperdx_url("") == ""
