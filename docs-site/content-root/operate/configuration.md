---
sidebar_position: 2
sidebar_label: Configuration
---

# Configuration

DFE's data services (the receiver, the loader, the fetcher, the archiver and the transforms) all take their settings in one order. A built-in default comes first, then a config file, then environment variables. The last one to name a key wins. The engine takes the same idea with one layer fewer.

Both ends stay simple:

- A scaled-out deploy needs nothing extra. Every replica reads the same file and the same variables so scaling is a replica count.
- On a small local one you write the keys you change, in one short file or a couple of variables.

## The order

Later beats earlier:

1. **Built-in default.** A key you never mention keeps it.
2. **Config file**, named with `--config`. DFE starts each data service's container this way and the named file is the only config file read.
3. **Long variable**, `DFE_<SERVICE>_<SECTION>__<KEY>`, with two underscores between the levels. A list goes in brackets: `[a:9092,b:9092]`.
4. **Short variable**, `DFE_<SERVICE>_<NAME>`, for a fixed list of common keys that each service documents. A list is comma-separated. dfe-transform-elastic reads its Kafka connection from bare `KAFKA_*` names.

Leave `--config` off and a service goes looking for files in its working directory, plus `.env`. Which file names it looks for differs by service so name the file.

### One setting, four layers

The loader's `buffer.flush_age_secs` is how many seconds a table's buffer waits since its last flush before it flushes anyway. Set each layer in turn, keeping the ones above it:

| Layer | What you set | The loader uses |
|---|---|---:|
| Built-in default | nothing | 5 |
| Config file | `flush_age_secs: 10` under `buffer:` | 10 |
| Long variable | `DFE_LOADER_BUFFER__FLUSH_AGE_SECS=15` | 15 |
| Short variable | `DFE_LOADER_BUFFER_FLUSH_AGE_SECS=20` | 20 |

Each service's repository has a `docs/config-schema.yaml` listing its keys and their defaults. The full rules for the cascade are in [scalo-rs configuration](../scalo-rs/core-pillars/config.md).

## The engine is different

dfe-engine is built on scalo-py and its own settings skip the config file. Its cascade differs from the data services' like this:

| | Data services | dfe-engine |
|---|---|---|
| Config file for its settings | named with `--config` | - |
| Variable names | long form and a short list | each one named individually |
| `.env` | only without `--config` | fills variables not already set |

So an engine setting is a `DFE_ENGINE_` variable, such as `DFE_ENGINE_CLICKHOUSE_HOST`. Its logging, metrics, tracing, Kafka TLS and release-check settings go through scalo-py's cascade, under `DFE_ENGINE_API_`.

scalo-py reads a `<name>.local.yaml` beside each file and treats a variable starting `@` as a type token and scalo-rs does neither. The detail is in [scalo-py configuration](../scalo-py/core-pillars/config.md).

The console, ClickHouse and Kafka are not on either cascade. They are configured their own way.

## Where to make a change

### On Kubernetes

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
flowchart LR
  accTitle: L2 Services -- Settings on Kubernetes
  accDescr: You and dfe-engine commit to the deploy repo. Argo CD applies it and gives each service a config file and environment variables, and puts back any edit made to the live objects.
  you("<b>You</b><br/><span>commit a change</span>")
  engine("<b>dfe-engine</b><br/><span>commits routing</span>")
  repo("<b>Deploy repo</b><br/><span>the only place to edit</span>")
  argo("<b>Argo CD</b><br/><span>applies and self-heals</span>")
  service("<b>DFE service</b><br/><span>every replica alike</span>")
  you --> repo
  engine --> repo
  repo --> argo
  argo -->|file and variables| service
  class you,engine,repo,argo,service part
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
```

*Figure 1. L2 Services -- Settings on Kubernetes.* Up: [Operate](README.md).

Change the deploy repo. Argo CD puts a hand edit back, except a replica count.

- An app's own setting goes under `config:` in its values file, such as `values/dfe-loader-default-values.yaml`. That file is the last one read and becomes the app's config file.
- `configOverrides:` beats `config:` key by key, whichever file each is in. The platform's own files use it for the keys that go with a tier, such as the receiver's `loader.transport`. Put your value for one of those there too.
- The few values Argo CD takes from the cluster secret beat every file, an external ClickHouse's `host` and `port` among them. Change those in the dial or the bootstrap settings.
- Some keys arrive as environment variables set by the platform, the broker address and the warehouse login among them. A variable beats the file so a `config:` entry for one does nothing, except the fetcher's `kafka.brokers`. Change it where the platform sets it, usually `infra/common.yaml`. The console and the API reject a change to one and name what sets it.
- An engine setting with a values key of its own, such as `api.docsEnabled`, goes there, because other pods read it too. Any other goes under `extraEnv:` in the engine's values file.

The full order of the values files is in [deployment](../dfe-infra/deployment/README.md).

### On Docker Compose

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
flowchart LR
  accTitle: L2 Services -- Settings on Docker Compose
  accDescr: dfe-engine merges the deploy repo overlay over your committed config file and writes the file the service reads. Compose hands the service your env files and its own environment block, and a variable beats the file.
  base("<b>Your config file</b><br/><span>in the config folder</span>")
  repo("<b>Deploy repo</b><br/><span>console changes</span>")
  envfiles("<b>Your env files</b><br/><span>in the env folder</span>")
  engine("<b>dfe-engine</b><br/><span>merges and writes</span>")
  compose("<b>Compose</b><br/><span>builds the environment</span>")
  service("<b>DFE service</b><br/><span>reads both</span>")
  base --> engine
  repo --> engine
  envfiles --> compose
  engine -->|file| service
  compose -->|variables win| service
  class base,repo,envfiles,engine,compose,service part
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
```

*Figure 2. L2 Services -- Settings on Docker Compose.* Up: [Operate](README.md).

Compose runs no Helm chart so the engine does that step: it merges the deploy repo over your `config/<app>/<transport>.yaml` and writes the file the app reads.

- For the receiver, loader and archiver, edit `config/`. The change reaches the app when the engine next writes the file, at its start or on a change made in the console. Some keys also need `make apply`.
- For one key, a variable in `env/<app>.env`, such as `env/loader.env`, is quicker and beats the file. Apply it with `make apply SERVICES=dfe-loader`, because a restart keeps the old environment.
- A variable in the `environment:` block of `docker-compose.yml` beats both env files.
- Engine settings go in `env/engine.env`.

The `.env` file at the top of the checkout feeds Compose itself so a variable there reaches a service only where `docker-compose.yml` passes it on. Every variable is listed in [dfe-docker configuration](../dfe-docker/configuration.md).

### On your own machine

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
flowchart LR
  accTitle: L2 Services -- Settings on your own machine
  accDescr: A service starts from its built-in defaults, takes the keys your one config file names, then takes any environment variable you export over both.
  defaults("<b>Built-in defaults</b><br/><span>in the binary</span>")
  file("<b>Your config file</b><br/><span>the keys you change</span>")
  env("<b>Exported variables</b><br/><span>one-off overrides</span>")
  service("<b>DFE service</b><br/><span>one process</span>")
  defaults -->|then| file
  file -->|then| env
  env -->|wins| service
  class defaults,file,env,service part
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
```

*Figure 3. L2 Services -- Settings on your own machine.* Up: [Operate](README.md).

One file and a variable are all the configuration a service needs:

```bash
env DFE_LOADER_BUFFER_FLUSH_AGE_SECS=20 dfe-loader --config loader.yaml
```

## What gets written over

Four kinds of edit don't last:

| You edit | What happens |
|---|---|
| A live Kubernetes object | Argo CD restores it, except a replica count and the Secrets the engine writes |
| Compiled routing in a values file | Rewritten at the next source change |
| The engine's rendered file on Compose | Rewritten by the engine |
| `env/*.custom.env` on Compose | Rewritten by the engine |

Compiled routing is what the engine works out from your sources: the receiver's rules, the loader's table map and the archiver's topic list. Change the source. The deploy repo keeps the rest of your edits and [state and repositories](https://github.com/hyperi-io/dfe-infra/blob/main/docs/deployment/state-and-repos.md) says who writes what.
