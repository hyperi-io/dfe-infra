# Default composition: which apps a profile deploys

`apps.yaml` is the source of truth. Each app carries `profiles` (where it may run) and `default_in` (where it runs when nobody says otherwise). No `default_in` means the same set as `profiles`. An empty list means the app is deployed on demand and never seeded.

Each cell says whether the app runs in that profile by default (`yes`), is offered there but not seeded (`-`) or is not offered (`no`):

| App | slim | single | scale | mesh | docker-slim | docker-single |
|---|---|---|---|---|---|---|
| `dfe-receiver` | yes | yes | yes | yes | yes | yes |
| `dfe-loader` | yes | yes | yes | yes | yes | yes |
| `dfe-archiver` | yes | yes | yes | yes | - | yes |
| `dfe-engine` | yes | yes | yes | yes | yes | yes |
| `dfe-ui` | yes | yes | yes | yes | yes | yes |
| `dfe-hyperdx` | yes | yes | yes | yes | yes | yes |
| `dfe-fetcher` | - | - | - | - | no | yes |
| `dfe-transform-vrl` | - | yes | yes | - | - | yes |
| `dfe-transform-elastic` | - | yes | yes | - | - | yes |
| `dfe-transform-vector` | - | - | - | - | - | yes |
| `culvert` | no | no | - | - | no | no |

`python3 scripts/composition.py` prints the same sets from the manifest, one list per profile.

A fetcher instance is a source's processing step, so it arrives when the engine writes the source, not with the tier. The fetcher and each transform declare `idle_when` and `per_config`. A transform instance exists while a source binds it, and the engine removes any instance no active, deployed source binds, so a tier that lists a transform runs none until its first source does. culvert is offered on the two HA tiers and enabled by an operator adding its values file.

On Compose one fetcher container serves every fetcher source and `docker-single` starts it idle. A transform starts one container per source when the engine binds a source to one, and none starts idle. dfe-docker's `single-kafka` profile runs one archiver as well. `docker-slim` runs the core data path alone.

The six profile names come from `scripts/profiles.py`: four Kubernetes tiers and two Compose ones. An app can be default on a cluster and opt-in on a laptop.

## How it reaches a deployment

Helm can't read `apps.yaml`, so the derived set is rendered into each tier's values file:

    python3 scripts/composition.py --write-seed

That writes `deployRepo.seedApps` into `argocd/values/profile-<tier>.yaml`. The bundled deploy repo seeds it on a fresh deployment, with one `values/<app>-<instance>-values.yaml` per app and one Argo Application per file. The forgejo chart's default is empty on purpose, because a list there would be a second copy of the composition that nothing keeps in step.

The engine reflects the whole manifest, not the derived set alone, so the chart that mounts it has a copy of its own:

    python3 scripts/composition.py --write-catalogue

That writes `helm/charts/dfe-extras/files/apps.yaml`, the manifest byte for byte under a generated banner. dfe-extras mounts it as a ConfigMap and points `DFE_ENGINE_APP_CATALOGUE_FILE` at it. Reloader restarts the engine when that ConfigMap changes, and after the restart `GET /api/v1/apps` returns the updated catalogue.

An engine with no mount falls back to the snapshot baked into its image, and adding an app would then need an engine release. So `dfe-ops stack-deploy` fails its pre-flight when the copy is stale or the render has no catalogue.

dfe-docker keeps its profiles in `service_profiles.yaml` by hand, and nothing generates them. `scripts/dfe-stack render --docker-profile <slim|single>` prints the projection of `default_in` for the matching `docker-<mode>` profile, to compare against that file. `dfe-engine` and `dfe-ui` become the `core` footprint key, `dfe-hyperdx` becomes `hyperdx`, and every other app becomes a `services:` entry.

## Deployed before it has work

An app in the default composition is deployed whether or not anything has configured it, so an unconfigured one starts rather than crash-loops. Those apps declare `idle_when`, the config paths that mean no work when empty, and the matching predicate lives in each app's code. The Rust apps never read this manifest.

An idle app is Ready, serves health and metrics, opens no broker connection and binds no listener. It reports the `work_config` health component Degraded with the reason, holds the `pipeline_idle` gauge at 1, and starts the moment a config change gives it work. `dfe-ops acceptance --mode <tier>` asserts that against a live deploy, because the readiness gate passes an idle app by design.

An app whose work can arrive without a config change declares no `idle_when`. The loader is the case: an empty topic list is auto-discovery, so a topic appearing on the broker gives it work, and the gate wakes on a config change alone.

## The mesh tier

Not supported in this release. The pieces below render and pass their chart tests, but no mesh deploy has run against a live cluster.

`mesh` is `scale` without a broker. The stages hand records to each other over gRPC. `mesh.enabled` puts a Gateway API listener in front of every stage pool. A Kubernetes Service balances per connection and gRPC holds one open, so without the listener a sender pins itself to one pod however many replicas KEDA adds. Each pool's route has its policy (`mesh.routePolicy`): a request timeout at or above the sender's 30 s deadline, retries on connect failure and resource exhausted alone, and ejection of a pod that keeps answering unavailable.

With `acknowledgements.enabled` (the default) the receiver answers a sender once the loader confirms delivery, and builds no buffer or spool. A loader outage reaches senders as a 503 once the hold expires, and they retry from their copy. With acknowledgements off, the raised receiver buffer is the one slack in the chain. An outage shorter than it is invisible to senders. A held record has had its 2xx, so it dies with the pod.
