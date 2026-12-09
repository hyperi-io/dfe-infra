#!/usr/bin/env python3
#  Project:      dfe-infra
#  File:         test_appset_app_chart_split.py
#  Purpose:      Pin the Application NAME an appset generates apart from the
#                chart DIRECTORY it renders, and pin the edge module's gate, so
#                moving a chart adopts its live objects instead of deleting them.
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""`app` is the Application name; `chart` is only where the chart lives.

Nothing under argocd/ sets preserveResourcesOnDeletion, so an ApplicationSet
that stops generating an Application DELETES that Application's resources.
Argo's tracking id embeds the Application NAME, so a chart directory that moves
is adoption-safe only while the name it generates stays put -- which is what
these pin. A rename shows up here as a changed NAMES entry, and a directory move
shows up as a changed path and nothing else.

The edge module's two Applications are gated on the cluster secret's own
dfe.hyperi.io/edge, and its culvert half was moved out of layer2-apps. Both
halves of that are pinned too: two appsets generating one name is a fight
between controllers, and zero generating it is a deletion.

The deploy-repo-driven appsets deploy every component from a thin chart pulled
over OCI. Their Application names are pinned per service, instance and cluster,
so a chart source that moves leaves Argo adopting the live objects.

    python3 scripts/tests/test_appset_app_chart_split.py

No test runner, matching the other checks here.
"""

import re
import sys
import tempfile
from pathlib import Path

import yaml

from _charts import CHART_TREES, chart_dir
from _expect import expect, standalone, summary

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO_ROOT / "scripts"
APPSETS = REPO_ROOT / "argocd" / "appsets"
CLUSTER_SECRET = REPO_ROOT / "bootstrap" / "templates" / "cluster-secret.yaml.tpl"

sys.path.insert(0, str(SCRIPTS))
import render_dial  # noqa: E402
from yaml_subset import parse as parse_dial  # noqa: E402

# The labels bootstrap.sh writes on every cluster secret, minus the module
# switch, which each render case below supplies.
BASE_LABELS = {
    "argocd.argoproj.io/secret-type": "cluster",
    "dfe.hyperi.io/managed": "true",
    "dfe.hyperi.io/profile": "scale",
    "dfe.hyperi.io/cloud": "aws",
    "dfe.hyperi.io/dns-provider": "route53",
    "dfe.hyperi.io/bundled-deploy-repo": "false",
}

# The appsets that deploy a first-party dfe-infra chart by path from a list
# element keyed on `app`. layer1-addons and layer-scale name an UPSTREAM chart
# instead, so their `chart` key is the chart's own published name and no split
# applies; layer2-apps and the edge module's culvert half are driven by a
# deploy-repo file rather than an element, and are pinned separately below.
BY_ELEMENT = ("layer2-platform.yaml", "layer2-edge.yaml")

# The Application names those appsets generate, before the cluster suffix. This
# list is the outage guard: an entry that changes deletes and recreates every
# object that Application owns, so a move must leave it untouched.
NAMES = {
    "dfe-toolbox",
    "envoy-gateway-config",
    "internal-ca",
    "karpenter-pools",
    "network-policies",
}

# Where each of those names renders from. Unlike NAMES, a path here is expected
# to change when a chart moves.
PATHS = {
    "dfe-toolbox": "helm/charts/dfe-toolbox",
    "envoy-gateway-config": "helm/edge/gateway",
    "internal-ca": "helm/charts/internal-ca",
    "karpenter-pools": "helm/charts/node-pools",
    "network-policies": "helm/charts/network-policies",
}

# The deploy-repo overlay each of those names reads. Like PATHS, an entry here
# moves only when the file a deployer writes is meant to move.
OVERLAYS = {
    "dfe-toolbox": {"$values/infra/dfe-toolbox.yaml"},
    "envoy-gateway-config": {"$values/infra/envoy-gateway-config.yaml"},
    "internal-ca": {"$values/infra/internal-ca.yaml"},
    "karpenter-pools": {"$values/infra/node-pools.yaml"},
    "network-policies": {"$values/infra/network-policies.yaml"},
}

# The expression a path must use. A bare `.chart` field lookup would fail the
# render on an element that states none, because goTemplateOptions is
# missingkey=error; `index` answers nil for an absent key instead, which is the
# same read layer2-platform.yaml already does for the node_pools annotation
# bootstrap.sh writes only sometimes.
CHART_EXPR = '{{ index . "chart" | default (printf "charts/%s" .app) }}'
# The same read for the overlay an element names apart from its app.
OVERLAY_EXPR = '{{ index . "overlay" | default .app }}'

# The deploy-repo glob the tunnel is enabled by. The engine writes one of these
# files to turn culvert on, and exactly one appset may fan it out.
CULVERT_GLOB = "values/culvert-*-values.yaml"

# The name every deploy-repo-driven appset generates: one Application per
# instance file, named for its service and instance and the cluster.
DEPLOY_REPO_NAME = "{{ .deploy.service }}-{{ .deploy.instance }}-{{ .name }}"
# Those appsets, which deploy their components from thin charts.
DEPLOY_REPO_APPSETS = ("layer2-apps.yaml", "layer2-edge.yaml")
# The ApplicationSets among them a deploy-repo file fans out, by name.
DEPLOY_REPO_SETS = {"dfe-layer2-apps", "dfe-layer2-edge-culvert"}

EDGE_KEY = "dfe.hyperi.io/edge"


def docs(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def appsets(name: str, root: Path = APPSETS) -> list[dict]:
    return [d for d in docs(root / name) if d.get("kind") == "ApplicationSet"]


def deploy_repo_names(root: Path) -> dict[str, str]:
    """ApplicationSet name -> the Application name it generates, for each git-files one."""
    return {
        appset["metadata"]["name"]: appset["spec"]["template"]["metadata"]["name"]
        for name in DEPLOY_REPO_APPSETS
        for appset in appsets(name, root)
        if any(git_paths(appset))
    }


def elements(appset: dict) -> list[dict]:
    found: list[dict] = []
    for generator in appset["spec"]["generators"]:
        for child in generator.get("matrix", {}).get("generators", []):
            found.extend(child.get("list", {}).get("elements", []))
    return found


def element_appsets() -> list[tuple[str, dict]]:
    """Every (file, ApplicationSet) that fans out from a list element."""
    return [
        (name, appset)
        for name in BY_ELEMENT
        for appset in appsets(name)
        if any(elements(appset))
    ]


def generated() -> dict[str, str]:
    """app name -> chart path, across every element-driven appset."""
    out: dict[str, str] = {}
    for _, appset in element_appsets():
        template = appset["spec"]["template"]
        prefix = template["spec"]["sources"][0]["path"].replace(CHART_EXPR, "")
        for element in elements(appset):
            out[element["app"]] = prefix + element.get(
                "chart", f"charts/{element['app']}"
            )
    return out


def cluster_selectors(appset: dict) -> list[dict]:
    return [
        child["clusters"]["selector"]
        for generator in appset["spec"]["generators"]
        for child in generator.get("matrix", {}).get("generators", [])
        if "clusters" in child
    ]


def git_paths(appset: dict) -> list[dict]:
    return [
        entry
        for generator in appset["spec"]["generators"]
        for child in generator.get("matrix", {}).get("generators", [])
        for entry in child.get("git", {}).get("files", [])
    ]


def test_the_application_name_comes_from_app_alone() -> None:
    for name, appset in element_appsets():
        rendered = appset["spec"]["template"]["metadata"]["name"]
        expect(
            f"{name} names the Application from .app",
            rendered == "{{ .app }}-{{ .name }}",
            rendered,
        )


def test_the_chart_path_is_read_with_index_not_a_field_lookup() -> None:
    for name, appset in element_appsets():
        source = appset["spec"]["template"]["spec"]["sources"][0]["path"]
        expect(
            f"{name} defaults the chart to the app name", CHART_EXPR in source, source
        )
        expect(
            f"{name} never looks the chart key up as a field",
            "{{ .chart }}" not in source,
            source,
        )


def test_every_generated_application_name_is_pinned() -> None:
    expect(
        "the generated names are the pinned set",
        set(generated()) == NAMES,
        sorted(generated()),
    )


def test_every_generated_chart_path_is_pinned() -> None:
    expect("the generated paths are the pinned set", generated() == PATHS, generated())


def test_an_element_stating_no_chart_falls_back_to_its_app_name() -> None:
    """network-policies carries no `chart`, so its path proves the default."""
    platform = appsets("layer2-platform.yaml")[0]
    entry = next(e for e in elements(platform) if e["app"] == "network-policies")
    expect("the element states no chart", "chart" not in entry, entry)
    expect(
        "and still renders under its own name",
        generated()["network-policies"] == "helm/charts/network-policies",
        generated(),
    )


def generated_overlays() -> dict[str, set[str]]:
    """app name -> the per-app deploy-repo overlays it reads, across every element-driven appset."""
    out: dict[str, set[str]] = {}
    for _, appset in element_appsets():
        files = appset["spec"]["template"]["spec"]["sources"][0]["helm"]["valueFiles"]
        per_app = [f for f in files if f.startswith("$values/infra/") and "{{" in f]
        for element in elements(appset):
            for template in per_app:
                rendered = template.replace(
                    OVERLAY_EXPR, element.get("overlay", element["app"])
                )
                out.setdefault(element["app"], set()).add(
                    rendered.replace("{{ .app }}", element["app"])
                )
    return out


def test_every_deployer_overlay_is_pinned() -> None:
    """A moved chart must not orphan the `infra/<app>.yaml` a deployer wrote."""
    expect(
        "the generated overlays are the pinned set",
        generated_overlays() == OVERLAYS,
        generated_overlays(),
    )
    for name, appset in element_appsets():
        files = appset["spec"]["template"]["spec"]["sources"][0]["helm"]["valueFiles"]
        expect(
            f"{name} never looks the overlay key up as a field",
            not any("{{ .overlay }}" in f for f in files),
            files,
        )


def test_every_edge_applicationset_is_gated_on_the_module_switch() -> None:
    """Absent renders nothing: In alone would match a secret without the key."""
    edge = appsets("layer2-edge.yaml")
    expect("the edge file carries both ApplicationSets", len(edge) == 2, len(edge))
    for appset in edge:
        selectors = cluster_selectors(appset)
        expect(
            f"{appset['metadata']['name']} selects a cluster",
            selectors != [],
            selectors,
        )
        for selector in selectors:
            operators = {
                e["operator"]
                for e in selector.get("matchExpressions", [])
                if e["key"] == EDGE_KEY
            }
            expect(
                f"{appset['metadata']['name']} requires the key to exist",
                "Exists" in operators,
                operators,
            )
            expect(
                f"{appset['metadata']['name']} requires it to be true",
                any(
                    e["key"] == EDGE_KEY
                    and e["operator"] == "In"
                    and e["values"] == ["true"]
                    for e in selector.get("matchExpressions", [])
                ),
                selector.get("matchExpressions"),
            )


def test_every_first_party_chart_is_reachable_through_the_shared_resolver() -> None:
    """A chart tree left out of _charts is a silent hole rather than a failure:
    the repo-wide sweeps that run over CHART_TREES stop covering it, and the
    name-keyed lookups resolve to a path that does not exist."""
    trees = {tree.name for tree in CHART_TREES}
    on_disk = {
        chart_file.parent
        for chart_file in (REPO_ROOT / "helm").glob("*/*/Chart.yaml")
        # helm/library holds the shared template library, which renders no
        # chart of its own here.
        if chart_file.parent.parent.name != "library"
    }
    expect(
        "every first-party chart sits in a tree _charts sweeps",
        {d.parent.name for d in on_disk} <= trees,
        sorted({d.parent.name for d in on_disk} - trees),
    )
    # The same map is restated in bash, and a chart that moves has to move in
    # both: validate-charts.sh prints [SKIP] rather than failing when a path is wrong.
    validate = (SCRIPTS / "validate-charts.sh").read_text(encoding="utf-8")
    for directory in sorted(on_disk):
        declared = yaml.safe_load(
            (directory / "Chart.yaml").read_text(encoding="utf-8")
        )["name"]
        expect(
            f"chart_dir({declared!r}) resolves to where it actually lives",
            chart_dir(declared) == directory,
            f"{chart_dir(declared)} != {directory}",
        )
        if directory.parent.name == "charts":
            continue
        relative = str(directory.relative_to(REPO_ROOT))
        expect(
            f"validate-charts.sh resolves {declared} to {relative}",
            re.search(
                rf"^\s*{re.escape(declared)}\)\s+echo \"{re.escape(relative)}\"",
                validate,
                re.M,
            )
            is not None,
            f"no {declared} case naming {relative}",
        )


def test_the_gateway_keeps_the_wave_the_load_balancer_controller_needs() -> None:
    """The controller is a wave-1 addon and the gateway config is wave 2, so the
    door goes in after the thing that provisions its load balancer -- and before
    the workloads its routes name, which report NotFound until they exist."""
    gateway = next(
        element
        for appset in appsets("layer2-edge.yaml")
        for element in elements(appset)
        if element.get("app") == "envoy-gateway-config"
    )
    expect("the gateway element pins wave 2", gateway.get("wave") == "2", gateway)

    controller = next(
        element
        for appset in appsets("layer1-addons.yaml")
        for element in elements(appset)
        if element.get("chart") == "aws-load-balancer-controller"
    )
    expect(
        "and the load balancer controller is on an earlier wave",
        int(controller["wave"]) < int(gateway["wave"]),
        (controller, gateway),
    )


def test_the_tunnel_keeps_the_name_and_the_wave_layer2_apps_gave_it() -> None:
    culvert = next(a for a in appsets("layer2-edge.yaml") if any(git_paths(a)))
    template = culvert["spec"]["template"]
    expect(
        "the tunnel's Application name is unchanged",
        template["metadata"]["name"]
        == "{{ .deploy.service }}-{{ .deploy.instance }}-{{ .name }}",
        template["metadata"]["name"],
    )
    expect(
        "and stays on wave 7",
        template["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "7",
        template["metadata"]["annotations"],
    )
    chart = template["spec"]["sources"][0]
    expect(
        "and renders its own thin chart over OCI",
        chart["repoURL"].startswith("oci://")
        and chart["repoURL"].endswith("/charts/{{ .deploy.service }}")
        and chart["path"] == ".",
        chart,
    )


def name_problems(names: dict[str, str]) -> list[str]:
    """How the deploy-repo appsets' Application names depart from the pinned ones."""
    problems = []
    if set(names) != DEPLOY_REPO_SETS:
        problems.append(
            f"deploy-repo ApplicationSets {sorted(names)}, not {sorted(DEPLOY_REPO_SETS)}"
        )
    problems += [
        f"{appset} generates {name!r}, not {DEPLOY_REPO_NAME!r}"
        for appset, name in sorted(names.items())
        if name != DEPLOY_REPO_NAME
    ]
    return problems


def test_the_deploy_repo_appsets_name_each_application_per_instance() -> None:
    """A name that changed would delete every object the Application owns, PVCs
    included, and create them again empty."""
    problems = name_problems(deploy_repo_names(APPSETS))
    expect(
        "each deploy-repo appset names its Application per service, instance and cluster",
        problems == [],
        f"{problems}",
    )


def test_a_renamed_application_is_caught() -> None:
    """The check above fails on a name that drops its instance segment."""
    with tempfile.TemporaryDirectory(prefix="appset-names-") as tmp:
        for name in DEPLOY_REPO_APPSETS:
            text = (APPSETS / name).read_text(encoding="utf-8")
            renamed = text.replace(
                DEPLOY_REPO_NAME, "{{ .deploy.service }}-{{ .name }}"
            )
            (Path(tmp) / name).write_text(renamed, encoding="utf-8", newline="\n")
        found = deploy_repo_names(Path(tmp))
    expect(
        "a renamed Application is caught",
        set(found.values()) == {"{{ .deploy.service }}-{{ .name }}"}
        and len(name_problems(found)) == len(DEPLOY_REPO_SETS),
        f"{found}",
    )


def test_every_component_renders_from_its_thin_chart() -> None:
    for name in DEPLOY_REPO_APPSETS:
        for appset in appsets(name):
            if not any(git_paths(appset)):
                continue
            chart = appset["spec"]["template"]["spec"]["sources"][0]
            expect(
                f"{appset['metadata']['name']} pulls a thin chart over OCI",
                chart["repoURL"].startswith("oci://")
                and "/charts/" in chart["repoURL"]
                and chart["path"] == ".",
                chart["repoURL"],
            )
            expect(
                f"{appset['metadata']['name']} names no helm/charts directory",
                "helm/" not in chart["repoURL"] + chart["path"],
                chart,
            )


def test_exactly_one_applicationset_fans_out_the_tunnels_values_file() -> None:
    """Two would have the controllers fight over one Application; zero deletes it.

    Two appsets carry the glob while the bridge for edge-less cluster secrets
    stands (dfe-infra#342), so the count that matters is per CLUSTER rather than
    per file -- proved by the label cases in
    test_neither_door_is_generated_twice_for_any_cluster.
    """
    including = []
    for name in ("layer2-apps.yaml", "layer2-edge.yaml"):
        for appset in appsets(name):
            for entry in git_paths(appset):
                if entry["path"] == CULVERT_GLOB and not entry.get("exclude"):
                    including.append(appset["metadata"]["name"])
    expect(
        "the tunnel is generated by the edge appset and the bridge, and nothing else",
        len(including) == 2,
        including,
    )

    apps = appsets("layer2-apps.yaml")[0]
    expect(
        "and layer2-apps still excludes the glob its own wildcard would catch",
        any(e["path"] == CULVERT_GLOB and e.get("exclude") for e in git_paths(apps)),
        git_paths(apps),
    )


def test_the_platform_appset_still_bridges_the_gateway() -> None:
    """layer2-platform keeps generating it, for the clusters layer2-edge cannot see.

    Deleting the bridge before every cluster secret carries the module switch
    takes the live Gateway, every HTTPRoute and every public Certificate with it.
    The two generators are disjoint by label, so no cluster gets it twice.
    """
    platform = appsets("layer2-platform.yaml")[0]
    apps = {e["app"] for e in elements(platform)}
    expect(
        "layer2-platform still generates the gateway",
        "envoy-gateway-config" in apps,
        sorted(apps),
    )
    gateway_selectors = [
        selector
        for generator in platform["spec"]["generators"]
        for child in generator.get("matrix", {}).get("generators", [])
        if "clusters" in child
        for selector in [child["clusters"]["selector"]]
        if any(
            e.get("app") == "envoy-gateway-config"
            for sibling in generator["matrix"]["generators"]
            for e in sibling.get("list", {}).get("elements", [])
        )
    ]
    expect(
        "its generator is gated on the switch being absent",
        gateway_selectors != []
        and all(
            any(
                term["key"] == EDGE_KEY and term["operator"] == "DoesNotExist"
                for term in selector.get("matchExpressions", [])
            )
            for selector in gateway_selectors
        ),
        gateway_selectors,
    )


def selects(selector: dict, labels: dict[str, str]) -> bool:
    """Kubernetes label-selector semantics, for the keys the appsets use."""
    for key, value in (selector.get("matchLabels") or {}).items():
        if labels.get(key) != value:
            return False
    for term in selector.get("matchExpressions") or []:
        key, operator = term["key"], term["operator"]
        present = key in labels
        if operator == "Exists" and not present:
            return False
        if operator == "DoesNotExist" and present:
            return False
        if operator == "In" and (not present or labels[key] not in term["values"]):
            return False
        if operator == "NotIn" and present and labels[key] in term["values"]:
            return False
    return True


def generated_by(appset: dict, labels: dict[str, str]) -> set[str]:
    """The Application names ONE ApplicationSet generates for a cluster with those labels."""
    out: set[str] = set()
    template = appset["spec"]["template"]["metadata"]["name"]
    for generator in appset["spec"]["generators"]:
        children = generator.get("matrix", {}).get("generators", [])
        if not all(
            selects(child["clusters"]["selector"], labels)
            for child in children
            if "clusters" in child
        ):
            continue
        for child in children:
            for element in child.get("list", {}).get("elements", []):
                out.add(
                    template.replace("{{ .app }}", element.get("app", ""))
                    .replace("{{ .chart }}", element.get("chart", ""))
                    .replace("{{ .name }}", "CLUSTER")
                )
            for entry in child.get("git", {}).get("files", []):
                if entry["path"] == CULVERT_GLOB and not entry.get("exclude"):
                    out.add(
                        template.replace("{{ .deploy.service }}", "culvert")
                        .replace("{{ .deploy.instance }}", "default")
                        .replace("{{ .name }}", "CLUSTER")
                    )
    return out


def generated_for(labels: dict[str, str]) -> set[str]:
    """Every Application name the appsets generate against a cluster with those labels."""
    out: set[str] = set()
    for path in sorted(APPSETS.glob("*.yaml")):
        for appset in (d for d in docs(path) if d.get("kind") == "ApplicationSet"):
            out |= generated_by(appset, labels)
    return out


EDGE_APPS = {"envoy-gateway-config-CLUSTER", "culvert-default-CLUSTER"}


def test_the_module_on_generates_both_doors() -> None:
    on = generated_for({**BASE_LABELS, EDGE_KEY: "true"})
    expect("both edge Applications generate", EDGE_APPS <= on, sorted(on))


def test_the_module_off_generates_no_door_at_all() -> None:
    """The whole-module switch: off renders no Gateway, no route and no tunnel."""
    off = generated_for({**BASE_LABELS, EDGE_KEY: "false"})
    expect("neither edge Application generates", EDGE_APPS & off == set(), sorted(off))
    expect(
        "and the platform apps are untouched",
        {"network-policies-CLUSTER", "dfe-toolbox-CLUSTER"} <= off,
        sorted(off),
    )


def test_a_cluster_secret_without_the_key_still_gets_both_doors() -> None:
    """The bridge: an existing cluster keeps its Gateway and its tunnel.

    Its secret predates the module, so layer2-edge's Exists gate never matches it.
    layer2-platform and layer2-apps generate the same two Applications, under the
    same names, so Argo adopts what is already running.
    """
    absent = generated_for(BASE_LABELS)
    expect("both edge Applications still generate", EDGE_APPS <= absent, sorted(absent))


def test_neither_door_is_generated_twice_for_any_cluster() -> None:
    """Two ApplicationSets on one Application is a fight between controllers."""
    for label, labels in (
        ("absent", BASE_LABELS),
        ("true", {**BASE_LABELS, EDGE_KEY: "true"}),
        ("false", {**BASE_LABELS, EDGE_KEY: "false"}),
    ):
        owners: dict[str, list[str]] = {}
        for path in sorted(APPSETS.glob("*.yaml")):
            for appset in (d for d in docs(path) if d.get("kind") == "ApplicationSet"):
                for name in generated_by(appset, labels) & EDGE_APPS:
                    owners.setdefault(name, []).append(appset["metadata"]["name"])
        doubled = {name: who for name, who in owners.items() if len(who) > 1}
        expect(
            f"edge={label} gives each door at most one generator",
            doubled == {},
            doubled,
        )


def test_the_module_switch_changes_nothing_outside_the_edge() -> None:
    on = generated_for({**BASE_LABELS, EDGE_KEY: "true"})
    off = generated_for({**BASE_LABELS, EDGE_KEY: "false"})
    expect(
        "the switch moves exactly the two edge Applications",
        on - off == EDGE_APPS and off - on == set(),
        sorted(on ^ off),
    )


def test_the_dial_carries_the_switch_to_the_bootstrap_env_key() -> None:
    dial = parse_dial("edge:\n  enabled: false\n", source="test")
    updates = render_dial._env_updates(dial)
    expect(
        "edge.enabled reaches DFE_EDGE_ENABLED",
        updates.get("DFE_EDGE_ENABLED") == "false",
        updates.get("DFE_EDGE_ENABLED"),
    )


def test_the_cluster_secret_carries_the_switch_as_a_label_and_an_annotation() -> None:
    """A cluster selector matches labels only, so the label is the one that gates."""
    body = CLUSTER_SECRET.read_text(encoding="utf-8")
    expect(
        "the switch is written twice",
        body.count(f"{EDGE_KEY}: ") == 2,
        body.count(EDGE_KEY),
    )
    label_block, _, annotation_block = body.partition("  annotations:")
    expect("once as a label", f"{EDGE_KEY}: " in label_block, "missing from the labels")
    expect(
        "once as an annotation",
        f"{EDGE_KEY}: " in annotation_block,
        "missing from the annotations",
    )


def main() -> int:
    with standalone():
        test_the_application_name_comes_from_app_alone()
        test_the_chart_path_is_read_with_index_not_a_field_lookup()
        test_every_generated_application_name_is_pinned()
        test_every_generated_chart_path_is_pinned()
        test_an_element_stating_no_chart_falls_back_to_its_app_name()
        test_every_deployer_overlay_is_pinned()
        test_every_edge_applicationset_is_gated_on_the_module_switch()
        test_every_first_party_chart_is_reachable_through_the_shared_resolver()
        test_the_gateway_keeps_the_wave_the_load_balancer_controller_needs()
        test_the_tunnel_keeps_the_name_and_the_wave_layer2_apps_gave_it()
        test_the_deploy_repo_appsets_name_each_application_per_instance()
        test_a_renamed_application_is_caught()
        test_every_component_renders_from_its_thin_chart()
        test_exactly_one_applicationset_fans_out_the_tunnels_values_file()
        test_neither_door_is_generated_twice_for_any_cluster()
        test_the_platform_appset_still_bridges_the_gateway()
        test_the_module_on_generates_both_doors()
        test_the_module_off_generates_no_door_at_all()
        test_a_cluster_secret_without_the_key_still_gets_both_doors()
        test_the_module_switch_changes_nothing_outside_the_edge()
        test_the_dial_carries_the_switch_to_the_bootstrap_env_key()
        test_the_cluster_secret_carries_the_switch_as_a_label_and_an_annotation()
        return summary()


if __name__ == "__main__":
    sys.exit(main())
