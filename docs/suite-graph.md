<!--
  Project:      dfe-infra
  File:         docs/suite-graph.md
  Purpose:      The DFE suite as a graph - which repos are members, what each
                one is to an outside reader, and what moves when one of them
                releases. The human view of suite.yaml, and the diagrams are
                generated from it and checked against it.
  Language:     Markdown
  License:      BUSL-1.1
  Copyright:    (c) 2026 HYPERI PTY LIMITED
-->

# The DFE suite graph

Three files at the root of this repo, one question each:

- `versions.yaml` - which VERSION of each thing a stack pins.
- `apps.yaml` - what KIND of app each deployed workload is.
- `suite.yaml` - which REPOS are ours, what each one IS, and what MOVES when one of them releases.

`suite.yaml` carries no version literal, so it can never become a second place to look a pin up. Membership is declared there and nowhere else, so a repo absent from the file isn't a member, whatever its name. The test is release authority: if we don't cut its releases, it's not in.

The diagrams on this page and every page in `docs/suite-graph/` are generated from `suite.yaml` by `scripts/dfe-stack suite --render-docs` and compared against it by `scripts/check_suite_drift.py`. Edit the file, not the diagrams. The overview blocks deviate from the diagram standard's generated-diagram rule 5, which asks for a membership table at this size, until the standard says otherwise.

That drift check has two halves. The in-repo half (structure, the charts, the pins, the generated pages) is binding wherever it runs. The cross-repo half reads each member's own cited file and its `Cargo.lock` and `uv.lock`. On a bare checkout with no member clones beside it, which is what CI has, that half is SKIPPED and says so. Run it on a box with the clones on disk and it gets checked, and `--strict` there turns a skip into a failure.

The lock files catch an edge nobody drew. A member whose lock resolves a producer's `package` with no edge from that producer fails the check. A node marked `unconsumed` warns when a lock resolves its package anyway, so its note stops claiming no member uses it.

## Reading a node

Each node is one repo we own and release. It declares what it is (`role`), who it's for (`audience`), what it ships (`artefacts`, each with its own `public` flag), and its licence and classification. `licence` is what the repo itself states, and `none-declared` there is a reading of the repo, not an omission in the graph. `classification` always has an answer. `classification_source` says which rung gave it: `in-repo` for a marker in the repo itself, `org-property` for the hyperi-io custom property that answers when the repo declares nothing.

`audience` is the tag written for the reader we'll have at OSS GA:

- `general` - stands alone. Someone with no DFE deployment can install it and get value. scalo-rs, factbook-rs, scalo-py, logreducer, vector-vrl, dfe-clickhouse-rs, grippo-rs, and culvert, the optional VPN.
- `suite` - only makes sense inside a DFE deployment.

It's kept apart from whether the artefact is public, because those come apart: dfe-schemas publishes to PyPI for anyone to install and is useless outside DFE.

## The members

Colour says what a box is, the same as on every other DFE diagram. Receiver and fetcher are teal, transforms purple, loader and archiver blue, UIs orange, and the engine, culvert, deploy repos and infra slate. Schemas are green and libraries grey. Audience is in the list above, not the colour. A box that is optional says `optional` under its name.

The services are mostly Rust, with dfe-engine and the optional culvert the two in Python.

<!-- suite-graph:begin overview:services -->
```mermaid
---
config:
  theme: base
  look: neo
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  flowchart:
    curve: linear
    nodeSpacing: 40
    rankSpacing: 64
    padding: 18
    wrappingWidth: 280
    htmlLabels: true
  elk:
    preset: modelOrder
    nodePlacementStrategy: BRANDES_KOEPF
    nodePlacementAlignment: BALANCED
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    nodeBorder: "#334155"
    clusterBorder: "#0072B2"
    edgeLabelBackground: "#FFFFFF"
  themeCSS: >-
    p{margin:0}
    .node[data-look] rect,.node[data-look] path,.node[data-look] polygon,.node[data-look] .outer-path{filter:drop-shadow(0 1px 2px rgba(15,23,42,.10)) drop-shadow(0 6px 14px rgba(15,23,42,.10))}
    .node rect{rx:10px;ry:10px}
    .cluster rect{rx:16px;ry:16px}
    .node .label div{min-width:150px}
    .node.decision .label div{min-width:0}
    .cluster[data-look] rect{filter:none}
    .nodeLabel{line-height:1.35}
    .nodeLabel b{font-weight:600;font-size:15px;letter-spacing:-0.01em}
    .nodeLabel span{font-size:12.5px;font-weight:400;color:#334155}
    .cluster-label span.nodeLabel{display:inline-block;background:#FFFFFF;color:#0B2A3F;border:1.5px solid #0072B2;border-radius:999px;padding:2px 12px;font-size:11.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase}
    .flowchart-link{stroke-width:1.75px}
    .labelBkg{background:transparent!important}
    span.edgeLabel{display:inline-block;background:#FFFFFF!important;color:#1E293B;border:1px solid #94A3B8;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:500}
    span.edgeLabel p{background:transparent!important}
    span.edgeLabel:empty{display:none}
    .label-icon{width:20px;height:20px;vertical-align:-4px;margin-right:6px}
    .icon-shape path[stroke-width="0"][fill="none"]{fill:#FFFFFF;stroke:#FFFFFF;stroke-width:12px;stroke-linejoin:round}
    .icon-shape p{background:transparent!important;color:#0F172A}
    .ingest .label-icon{color:#0E8A7D}
    .xform .label-icon{color:#7B4FB0}
    .load .label-icon{color:#0072B2}
    .bus .label-icon{color:#A8517F}
    .store .label-icon{color:#00785A}
    .ui .label-icon{color:#D9480F}
    .ext .label-icon{color:#64748B}
---
flowchart TB
    accTitle: L4 Detail -- Suite overview, services
    accDescr: The suite has 9 services, in 2 boxes. dfe-archiver, dfe-fetcher, dfe-loader, dfe-receiver, dfe-transform-elastic, dfe-transform-vector and dfe-transform-vrl sit in Rust services. culvert (optional) and dfe-engine sit in Python services.

    subgraph rust_services["Rust services"]
        direction LR
        dfe_archiver("<b>dfe-archiver</b>")
        dfe_fetcher("<b>dfe-fetcher</b>")
        dfe_loader("<b>dfe-loader</b>")
        dfe_receiver("<b>dfe-receiver</b>")
        dfe_transform_elastic("<b>dfe-transform-elastic</b>")
        dfe_transform_vector("<b>dfe-transform-vector</b>")
        dfe_transform_vrl("<b>dfe-transform-vrl</b>")
        dfe_archiver ~~~ dfe_fetcher ~~~ dfe_loader
        dfe_receiver ~~~ dfe_transform_elastic
        dfe_transform_vector ~~~ dfe_transform_vrl
    end
    subgraph python_services["Python services"]
        direction LR
        culvert("<b>culvert</b><br/><span>optional</span>")
        dfe_engine("<b>dfe-engine</b>")
    end
    rust_services ~~~ python_services

    class culvert,dfe_engine control
    class dfe_fetcher,dfe_receiver ingest
    class dfe_archiver,dfe_loader load
    class dfe_transform_elastic,dfe_transform_vector,dfe_transform_vrl xform
    %% merrow:begin
    classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
    classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
    classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
    classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
    classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
    classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
    classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
    classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
    classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
    classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
    classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
    style rust_services fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
    style python_services fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
    %% merrow:end
```
<!-- suite-graph:end overview:services -->

*Figure 1. L4 Detail -- Suite overview, services. Boxes group the services by language.* Up: [L2 Services -- DFE suite](architecture.md).

The libraries are what the services build on.

<!-- suite-graph:begin overview:libraries -->
```mermaid
---
config:
  theme: base
  look: neo
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  flowchart:
    curve: linear
    nodeSpacing: 40
    rankSpacing: 64
    padding: 18
    wrappingWidth: 280
    htmlLabels: true
  elk:
    preset: modelOrder
    nodePlacementStrategy: BRANDES_KOEPF
    nodePlacementAlignment: BALANCED
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    nodeBorder: "#334155"
    clusterBorder: "#0072B2"
    edgeLabelBackground: "#FFFFFF"
  themeCSS: >-
    p{margin:0}
    .node[data-look] rect,.node[data-look] path,.node[data-look] polygon,.node[data-look] .outer-path{filter:drop-shadow(0 1px 2px rgba(15,23,42,.10)) drop-shadow(0 6px 14px rgba(15,23,42,.10))}
    .node rect{rx:10px;ry:10px}
    .cluster rect{rx:16px;ry:16px}
    .node .label div{min-width:150px}
    .node.decision .label div{min-width:0}
    .cluster[data-look] rect{filter:none}
    .nodeLabel{line-height:1.35}
    .nodeLabel b{font-weight:600;font-size:15px;letter-spacing:-0.01em}
    .nodeLabel span{font-size:12.5px;font-weight:400;color:#334155}
    .cluster-label span.nodeLabel{display:inline-block;background:#FFFFFF;color:#0B2A3F;border:1.5px solid #0072B2;border-radius:999px;padding:2px 12px;font-size:11.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase}
    .flowchart-link{stroke-width:1.75px}
    .labelBkg{background:transparent!important}
    span.edgeLabel{display:inline-block;background:#FFFFFF!important;color:#1E293B;border:1px solid #94A3B8;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:500}
    span.edgeLabel p{background:transparent!important}
    span.edgeLabel:empty{display:none}
    .label-icon{width:20px;height:20px;vertical-align:-4px;margin-right:6px}
    .icon-shape path[stroke-width="0"][fill="none"]{fill:#FFFFFF;stroke:#FFFFFF;stroke-width:12px;stroke-linejoin:round}
    .icon-shape p{background:transparent!important;color:#0F172A}
    .ingest .label-icon{color:#0E8A7D}
    .xform .label-icon{color:#7B4FB0}
    .load .label-icon{color:#0072B2}
    .bus .label-icon{color:#A8517F}
    .store .label-icon{color:#00785A}
    .ui .label-icon{color:#D9480F}
    .ext .label-icon{color:#64748B}
---
flowchart TB
    accTitle: L4 Detail -- Suite overview, libraries
    accDescr: The suite has 7 libraries, in 1 box. dfe-clickhouse-rs, factbook-rs, grippo-rs, logreducer, scalo-py, scalo-rs and vector-vrl sit in Libraries.

    subgraph libraries["Libraries"]
        direction LR
        dfe_clickhouse_rs("<b>dfe-clickhouse-rs</b>")
        factbook_rs("<b>factbook-rs</b>")
        grippo_rs("<b>grippo-rs</b>")
        logreducer("<b>logreducer</b>")
        scalo_py("<b>scalo-py</b>")
        scalo_rs("<b>scalo-rs</b>")
        vector_vrl("<b>vector-vrl</b>")
        dfe_clickhouse_rs ~~~ factbook_rs ~~~ grippo_rs
        logreducer ~~~ scalo_py
        scalo_rs ~~~ vector_vrl
    end

    class dfe_clickhouse_rs,factbook_rs,grippo_rs,logreducer,scalo_py,scalo_rs,vector_vrl part
    %% merrow:begin
    classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
    classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
    classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
    classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
    classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
    classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
    classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
    classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
    classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
    classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
    classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
    style libraries fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
    %% merrow:end
```
<!-- suite-graph:end overview:libraries -->

*Figure 2. L4 Detail -- Suite overview, libraries.* Up: [L2 Services -- DFE suite](architecture.md).

The rest is infra, content or a UI.

<!-- suite-graph:begin overview:platform -->
```mermaid
---
config:
  theme: base
  look: neo
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  flowchart:
    curve: linear
    nodeSpacing: 40
    rankSpacing: 64
    padding: 18
    wrappingWidth: 280
    htmlLabels: true
  elk:
    preset: modelOrder
    nodePlacementStrategy: BRANDES_KOEPF
    nodePlacementAlignment: BALANCED
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    nodeBorder: "#334155"
    clusterBorder: "#0072B2"
    edgeLabelBackground: "#FFFFFF"
  themeCSS: >-
    p{margin:0}
    .node[data-look] rect,.node[data-look] path,.node[data-look] polygon,.node[data-look] .outer-path{filter:drop-shadow(0 1px 2px rgba(15,23,42,.10)) drop-shadow(0 6px 14px rgba(15,23,42,.10))}
    .node rect{rx:10px;ry:10px}
    .cluster rect{rx:16px;ry:16px}
    .node .label div{min-width:150px}
    .node.decision .label div{min-width:0}
    .cluster[data-look] rect{filter:none}
    .nodeLabel{line-height:1.35}
    .nodeLabel b{font-weight:600;font-size:15px;letter-spacing:-0.01em}
    .nodeLabel span{font-size:12.5px;font-weight:400;color:#334155}
    .cluster-label span.nodeLabel{display:inline-block;background:#FFFFFF;color:#0B2A3F;border:1.5px solid #0072B2;border-radius:999px;padding:2px 12px;font-size:11.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase}
    .flowchart-link{stroke-width:1.75px}
    .labelBkg{background:transparent!important}
    span.edgeLabel{display:inline-block;background:#FFFFFF!important;color:#1E293B;border:1px solid #94A3B8;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:500}
    span.edgeLabel p{background:transparent!important}
    span.edgeLabel:empty{display:none}
    .label-icon{width:20px;height:20px;vertical-align:-4px;margin-right:6px}
    .icon-shape path[stroke-width="0"][fill="none"]{fill:#FFFFFF;stroke:#FFFFFF;stroke-width:12px;stroke-linejoin:round}
    .icon-shape p{background:transparent!important;color:#0F172A}
    .ingest .label-icon{color:#0E8A7D}
    .xform .label-icon{color:#7B4FB0}
    .load .label-icon{color:#0072B2}
    .bus .label-icon{color:#A8517F}
    .store .label-icon{color:#00785A}
    .ui .label-icon{color:#D9480F}
    .ext .label-icon{color:#64748B}
---
flowchart TB
    accTitle: L4 Detail -- Suite overview, platform
    accDescr: The suite has 6 platform members, in 3 boxes. dfe-deploy and dfe-schemas sit in Content. dfe-docker and dfe-infra sit in Infra. dfe-hyperdx and dfe-ui sit in UI.

    subgraph content["Content"]
        direction LR
        dfe_deploy("<b>dfe-deploy</b>")
        dfe_schemas("<b>dfe-schemas</b>")
    end
    subgraph infra["Infra"]
        direction LR
        dfe_docker("<b>dfe-docker</b>")
        dfe_infra("<b>dfe-infra</b>")
    end
    subgraph ui["UI"]
        direction LR
        dfe_hyperdx("<b>dfe-hyperdx</b>")
        dfe_ui("<b>dfe-ui</b>")
    end
    content ~~~ infra
    content ~~~ ui

    class dfe_deploy,dfe_docker,dfe_infra control
    class dfe_schemas store
    class dfe_hyperdx,dfe_ui ui
    %% merrow:begin
    classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
    classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
    classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
    classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
    classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
    classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
    classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
    classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
    classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
    classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
    classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
    style content fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
    style infra fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
    style ui fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
    %% merrow:end
```
<!-- suite-graph:end overview:platform -->

*Figure 3. L4 Detail -- Suite overview, platform. Boxes group the members by role.* Up: [L2 Services -- DFE suite](architecture.md).

## Reading an edge

An edge points PRODUCER -> CONSUMER and means: when the producer releases, the consumer is CHECKED. Checked, not bumped.

- `potential` is the default. The consumer declares a range or holds a copy. Run the check, and usually nothing moves.
- `lockstep` means the consumer can't stay behind. Every lockstep edge carries its evidence: a gate that fails the build, or a stated policy that the two are tagged together.
- `derived` means the consumer holds no copy at all. dfe-docker renders its pins from dfe-infra at build time, so there's nothing to drift. It's recorded so the tooling knows to walk past it.

The `kind` says HOW the two are tied, and `edge_kinds` in the file carries the check and the gates once per kind.

Every edge cites the consumer's own file, at a line where one applies. A whole-file committed copy (`vendored-file`) cites the file, because no one line of it is the evidence. A `cargo-dep` or `python-dep` edge cites the consumer's manifest alone. The tooling reads it as TOML and finds every declaration of the producer's `package`, so a dependency added above the declaration can't move the citation off it.

That citation is `evidence` and it's always the consumer's side. Where the producer keeps its own copy of the same content, that copy is the edge's `source`, and it's the only second reference an edge carries. An edge nobody could cite from the consumer side isn't in the file.

## The build cycles

Every producer has a page, listed in [the build cycles index](suite-graph/README.md), and the drift check fails when one is missing, stale or written for no producer. Solid arrows are lockstep or potential and dotted arrows are derived.

A release of dfe-ui or dfe-hyperdx moves its image pin here (the tag, the image digest and the thin chart's digest) and nothing else. A release of a Rust service moves its image pin and puts dfe-engine's committed copy of its config schema in motion. dfe-engine also holds a hand-written copy of the loader's and receiver's routing config, which the drift check can't compare.

`scripts/dfe-stack suite --cycles` prints the build-cycle table from the file: one row per producer and edge kind, the consumers merged, with the check text and the gates that prove it. The tooling that walks a release walks that table. It isn't a listing of cycles in the graph. The graph has several, and every one runs through dfe-infra, so the lanes are what resolve them.

`scripts/dfe-stack suite --consumer <node>` answers the other direction: the in-edges. Someone picking up one member sees every producer whose release puts work on their desk.

## Backing-service pins in the members

`scripts/check_member_pins.py` (also `dfe-suite pins`, and part of `dfe-suite signals`) holds every member's test, compose and script image pins to `versions.yaml`'s current stack. It reads each member's main from a local checkout after a fetch, or through `gh api` from the repo its node names when there is no checkout or with `--api`. It compares tag and digest, and exits 1 with each edit as `file:line  image  field: old -> new`. A pin with no digest is drift. dfe-infra and the dfe-hyperdx fork are not scanned, and a managed Kafka version (MSK's `3.9.x.kraft`) is not an image.

Adding a service is a data edit in the current stack's block of `versions.yaml`:

- annotate its key (`# renovate: datasource=docker depName=<ref>` or `# image: <ref>`) and give it a `services-digests:` entry under the same key. An undigested pin is not checked.
- `aliases=<ref>` on the annotation line names the same image under another registry, once both resolve to one index digest.
- `rejects=<ref>` names a look-alike that is a different image: apache/kafka rejects apache/kafka-native.

A member that has to pin something else gets a `pin_waivers:` entry in `suite.yaml`: member, file, image and reason, with no version. A waiver that excuses nothing fails the scan.

## Lanes

A full suite pass runs the lanes in this order: `toolchain` (dfe-infra, dfe-docker), `libraries`, `consumers`, `deployment`. The order is declared in the file, not derived from the edges, because dfe-infra sits at both ends. It feeds the catalogue out first and consumes the new app versions last, and no sort can place a node at both ends.

## What is deliberately not here

Runtime dependencies sit in `runtime_edges`: the UI calling the engine's API, the engine driving the components through their management API. They're real, and recorded so an outside reader sees the whole picture. But a release on either side changes no file in the other, so a build pass has nothing to check.

dfe-transform-wasm and dfe-transform-splack aren't members, because neither has a release tag. Their `versions.yaml` pins are commented out and neither has a chart here, so each joins the file when its first tag exists.

dfe-toolbox and dfe-extras are charts this repo builds itself, so neither is a member. Both are listed under `non_members` with the reason. Without the listing, a chart with no member is an advisory on every drift-check run, and an advisory nobody can act on trains the reader to skip the ones that mean something. The listing is checked, not trusted. `check_suite_drift.py` fails when an entry is also a node, and when an entry names no chart and no app pin, so it can't outlive what it silences.

Transitive packages have no edge: dfe-engine's and culvert's `uv.lock` resolve grippo-rs's PyPI wheel only through scalo-py, and the lock check reads a producer's `package` in its own language's lock.

## Swept but not in the graph

`scripts/dfe-sweep` reads every unarchived repo in the org that carries one of its `member_topics` (`dfe-suite`, `hyperi-common`, `hyperi-tools`), whether or not suite.yaml has a node for it. A repo with a topic and no node is swept for open findings and work items, and that's all. It has no edge, no lane and no place in a release pass. macbash, which checks and fixes bash scripts for macOS, is one, tagged `hyperi-tools`. The sweep prints every reason a repo is in, so the topic says why.
