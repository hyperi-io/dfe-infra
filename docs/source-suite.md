# The post-deploy source tests (`acceptance --suite source`)

These aren't part of the stock POST. The default E2E tests prove the deploy moved data. These prove an operator can add a source and watch it work. Run them on demand after a deploy, here and on docker through dfe-docker's `make test-source`, which calls the same runner. The cycle they hang off is [testing-cycle.md](testing-cycle.md).

```bash
python3 scripts/dfe-ops acceptance --suite source --source-case <case>
```

## Each case covers one way a source gets data

`--source-case` picks one, and `filebeat` is the default. What each case sends and what proves it is in [source-suite-reference.md](source-suite-reference.md).

- <a name="filebeat-the-default-case"></a>[`filebeat`](source-suite-reference.md#filebeat-the-default-case) -- an Elastic Agent envelope, through the bundled VRL
- <a name="elastic"></a>[`elastic`](source-suite-reference.md#elastic) -- the same envelope, to a compiled-in transform
- <a name="vector"></a>[`vector`](source-suite-reference.md#vector) -- the filebeat program, run by a supervised Vector
- <a name="syslog"></a>[`syslog`](source-suite-reference.md#syslog) -- raw RFC 3164 at the receiver's syslog listeners (<a name="syslog-transports-and-counts"></a>[transports and counts](source-suite-reference.md#syslog-transports-and-counts))
- <a name="edgestream-hub"></a>[`edgestream-hub`](source-suite-reference.md#edgestream-hub) -- an EdgeStream Hub's syslog feed, as a gzip JSON array
- <a name="flow"></a>[`flow`](source-suite-reference.md#flow) -- NetFlow, IPFIX and sFlow datagrams at the UDP listener
- <a name="cloudwatch-and-cloudtrail"></a>[`cloudwatch`](source-suite-reference.md#cloudwatch-and-cloudtrail) -- CloudWatch Logs or CloudTrail, polled by a fetcher

dfe-docker's `make test-source` takes `filebeat`, `cloudwatch`, `elastic` and `vector`. `syslog`, `edgestream-hub` and `flow` run through `scripts/acceptance/source/run.py` or `dfe-ops acceptance`, and the `flow` section says what to watch for there. The `filebeat` case and the cases built on it can also push through a real filebeat agent (`--via logstash`, `--via beats`), described under <a name="through-a-filebeat-agent"></a>[Through a filebeat agent](source-suite-reference.md#through-a-filebeat-agent).

## <a name="what-runs-it"></a>What runs it, and the record ceiling

The code is in `scripts/acceptance/source/`. `run.py` is the order the steps happen in, `steps.py` what every source shares, `cases.py` the kinds, and `fetcher.py` the AWS upstreams. They sit over `acceptance/clients.py`, the engine and datastore both suites use. dfe-ops supplies the port-forwards, the `DFE_E2E_*` env, the archiver exec prefix (`--archive-selector` names the pods, one exec per replica since each archives only its own partitions) and the restart prefix.

Every step lands a screenshot under `--shots-dir`, and the run removes the source it made (`--keep` leaves it). A step the console can't do goes through the API and is recorded as `api-fallback`, so the report says which half of the product was driven.

<a name="the-record-ceiling-record-ceiling-every-case"></a>Every case ends with the `record-ceiling` step. After the case's proof it probes the receiver's request body limit. One record 1 KiB over the limit must be answered 413 and never land. One 1 KiB under must be accepted and land in `main`, which proves every hop behind the receiver, the broker topic included, takes what the receiver admits.

The limit is the DFE-wide record cap, 8,000,000 bytes, which the dfe-extras chart sets on every receiver whatever the broker. So the step sends a 7,998,976-byte record that must land and an 8,001,024-byte record that must be refused. `--receiver-door-bytes` names another limit, and `--receiver-door-bytes 0` records the step `skipped`.

## <a name="the-detection-replay"></a>The detection replay (`--suite xdr`)

`scripts/acceptance/xdr/` proves that recorded endpoint events become the right detections and alerts. It installs the `xdr` pack, switches the receiver's syslog listener on, sends the events as hyperi-agent and syslog do, and checks each expected rule fires once for each stored row and no other judged rule fires.

```bash
python3 scripts/dfe-ops acceptance --suite xdr -- --samples DIR --listener-url http://this-host:9099 --restart-cmd '<command>'
```

- `--samples` is a sample-data checkout with `slices/xdr-replay.v1.expect.json`.
- `--listener-url` is this machine as the hunt runner reaches it.
- `--restart-cmd` has to return only once the restart is finished, such as `kubectl rollout status` after the restart.
- `--restart-exec` is needed on Compose, where the syslog switch takes a receiver restart.
- `--dry-run` prints each event and its expected rules.
- `--keep` leaves the pack installed.

Exit 0 means every row passed, 1 that one failed and 3 that one was skipped. Without `--restart-cmd` the restart is skipped. The pack and alert destinations are removed and the syslog listener goes back to what it was. The rows, detections, tables and Kafka topics stay.

Run one replay at a time, on a stack no live endpoint reports to. An alert names a rule and not its host, so a live endpoint that sets off the same rule would count as the replay's alert.

## A deployment that holds writes for review

In production with `gitops.mode` team and auto-merge off, the engine answers a governed write with a review on the deploy repo's forgejo and leaves main alone. It says so in the `X-DFE-Review-Required` and `X-DFE-PR-Url` headers, or in `review_required` and `pr_url` in the body. The onboarding, source and edge suites all finish such a write with `acceptance/review.py`.

- `Engine.call` merges the review of any write it sees held. The console steps do the same for the create, file commit and schema a browser makes.
- The merge is `POST /api/v1/repos/{owner}/{repo}/pulls/{index}/merge` with `{"Do": "merge"}`, made as the login in the `dfe-deploy-repo-auth` Secret (the engine's own push credential, in the app namespace). Only the owner, repo and number are taken from the engine's link, so it goes to the forge `dfe-ops acceptance` forwards (`--git-target`, `--git-namespace`, `--git-port`) and never to the host in the link.
- dfe-ops reads that Secret when the run starts and passes `DFE_E2E_FORGE_URL`, `DFE_E2E_FORGE_USER` and `DFE_E2E_FORGE_PASSWORD` to every suite.
- A merged create must read back within 60 seconds. A merged deploy must show its deploy record `applied` within 180 seconds, three of the engine's default 60 second `gitops.converge_interval_seconds`.
- Each held write is a `review-merge` row with the review link, the merge result and the seconds until the engine showed it.
- With no `DFE_E2E_FORGE_URL`, a held write fails its step and the row says the forge isn't reachable.

A direct write (a dev environment, or auto-merge on) opens no review, so it makes no forge call and doesn't wait.

## Restarting an app the writes cannot reach

The create reply, the deploy reply and each file-set write carry `restart_required`: one command per app whose running process can't take that change where it stands. The engine works it out, so the runner doesn't. It's non-empty where the engine renders the app's config itself, which is a Compose deployment that named a config directory, and where the write changed something the process can't pick up, and nowhere else. A Kubernetes deploy reports none, because the chart's checksum rolls the pod.

On the direct transport the create is the write that adds the source's destination to the receiver, and the receiver builds its senders once at startup, so the create's reply alone names it. The console makes that create and shows no hint, so the runner reads the reply the console was handed.

`--restart-exec` is the command prefix that applies one. The runner appends the service the hint's `make apply SERVICES=<service>` names. On Compose the prefix must run that same `make apply` in the deployment's checkout, as dfe-docker's does. A source's transform is a container the engine declares on the deploy, and `make apply` alone creates it, where `docker compose restart` answers "no such service". A run that is handed a hint and no prefix fails the step rather than passing quietly. Without the restart the app takes the new file and goes on consuming the topics it started with, and the source never moves a record.
