# Apache NiFi

NiFi feeds DFE in two ways. It pushes records to `dfe-receiver` over HTTP with InvokeHTTP, or it writes NDJSON files that `dfe-fetcher` tails. DFE is not a NiFi node, and Site-to-Site is out of scope.

Everything below was tested on `2026-11-13` with NiFi `2.12.0` on the Docker install, running the app versions stack `2.2.2` pins (`dfe-receiver` `v1.15.67`, `dfe-fetcher` `v1.4.54`).

The results of that run, one row per test:

| Item | Result | Number |
| --- | --- | --- |
| Push, six runs | every record arrived, 4,555 of them twice | 1,220,000 sent, 1,220,000 distinct, 1,224,555 rows |
| Broker paused during a 100,000 record run | every batch answered 503 and was retried, then accepted | 400 x 503, 100,000 distinct rows, 555 duplicates |
| One oversize batch | refused with 413, kept whole in NiFi, 0 rows | 8,988,890 bytes |
| Receiver restarted mid-flow | nothing lost, requests re-sent | 800,000 sent, 800,000 distinct, 4,000 duplicates |
| Pull, NDJSON files | every row landed | 30,000 of 30,000 |

## Push with InvokeHTTP

Mint an ingest credential through the engine, `PUT /api/v1/orgs/{org}/ingest-credentials/{name}` with `If-None-Match: *`. The engine renders it into the receiver's config and the receiver needs no restart: a POST with no token answered 401 and the same POST with the token answered 202.

| InvokeHTTP property | Value |
|---|---|
| `HTTP Method` | `POST` |
| `HTTP URL` | `/ingest`, `http://dfe-receiver:8080/ingest` on Docker |
| `Request Content-Type` | `application/x-ndjson` |
| `Request Content-Encoding` | `GZIP` |
| `Socket Read Timeout` | `60 secs`, over the receiver's 25 s hold |
| `Authorization` (dynamic, sensitive) | `Bearer <token>` |
| Penalty | `5 sec`, with 4 concurrent tasks |

NDJSON, a JSON array and gzipped NDJSON all answered 202.

A token bound to one org puts every record in that org and no other. A record sent with `"_org_id":"default"` in its body answered 202 and landed under the token's org, because `routing.source_org_id` is `disallow` by default.

The receiver's answers, and the relationship each lands on in NiFi:

- `202` (Original): every destination confirmed the records, or with `server.acknowledgements.enabled: false` the receiver queued them in memory, and disk spillover is opt-in through `buffer.spillover.enabled`. A record refused for good that the DLQ holds also answers 202.
- `400` (No Retry): the JSON is invalid, or a record was refused for good with no DLQ to hold it.
- `503` with `Retry-After: 5` (Retry): the records weren't confirmed within the hold. Re-send, and a record a broker took late arrives twice.
- `413` (No Retry): the batch is over `server.max_body_size`.
- `429` (No Retry): the per-client `server.rate_limit`, off by default, is exhausted.
- A connection error (Failure): the receiver was down.

Wire Retry and Failure back into InvokeHTTP. Wire No Retry to somewhere that keeps the batch, such as PutFile. InvokeHTTP doesn't penalise a 4xx by default (`Request Failure Penalization Enabled` is false), so a 413 goes straight there and never loops. With the rate limit on, a 429 arrives on No Retry as well. Set the property to true, test `${invokehttp.status.code}` and send the 429 batches back into InvokeHTTP, so each waits out the penalty first. A record refused for good doesn't stop the batch, so a retained 400 batch can hold valid records the receiver already took. Deduplicate before replaying it.

The receiver's default `server.max_body_size` is 10,485,760 bytes and the Docker install sets 8,000,000 (`DFE_RECEIVER_MAX_BODY_SIZE`). It measures the body after gzip is undone, so compression doesn't get a batch past it. NiFi doesn't split a refused batch, so cap batch size upstream of InvokeHTTP. Batches of 152 to 154 KB (about 1,000 records) were all accepted.

A stopped loader doesn't cause a 503, because Kafka holds the records and the receiver confirms them. A broker that stops answering does.

On Kubernetes the receiver's ingest door is the deployment's edge ([the ingest edge](ingest-edge.md)). The Docker install serves `/ingest` over plain HTTP, and the receiver logs `tls=false` at startup.

## Pull with the fetcher

NiFi's PutFile writes `*.ndjson` into a directory. A fetcher source tails it. Create it with `POST /api/v1/sources`, then `POST /api/v1/sources/{name}/deploy`, with this `fetcher` block and the `header` and `schema` any source carries:

```yaml
fetcher:
  source_type: file
  topic: own
  config:
    interval_secs: 5
    units:
      - unit: nifi
        tail:
          include: ["/mnt/input/*.ndjson"]
          read_from: beginning
          decoder: ndjson
          data_dir: /var/lib/dfe-fetcher/tail/nifi
```

`data_dir` is required. The engine accepts and deploys a tail unit without it, and the fetcher rejects it and keeps its old config.

On Docker, set `DFE_FETCHER_INPUT_DIR` to the absolute host directory NiFi writes to, readable by uid 1000, and run `make apply SERVICES=dfe-fetcher`. The dfe-docker `make` mounts it read-only at `/mnt/input` in `dfe-fetcher`, which is why the `include` above names that path.

No ingest credential is involved. The engine stamps each record's `_org_id` from the source's `fetcher.org`, or with none from your org's first tenant id, or `unassigned` while no org is named as yours.
