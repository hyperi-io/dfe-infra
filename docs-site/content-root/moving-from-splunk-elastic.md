---
sidebar_position: 1.55
sidebar_label: Moving from Splunk or Elastic
slug: /moving-from-splunk-elastic
---

# Moving from Splunk or Elastic

How to run DFE beside Splunk or Elastic and move feeds across one at a time. [Coming from Splunk or Elastic](coming-from.md) says what's different and why.

## Run it alongside what you have

You don't rip anything out to start. dfe-receiver speaks the protocols your agents already use: Beats, Splunk HEC, syslog, OTLP, Fluent Forward, GELF and plain HTTP JSON. Filebeat, Logstash, Vector, Fluent Bit and the OpenTelemetry Collector are tested sending to it as they are ([dfe-receiver](dfe-receiver/architecture.md)).

So point a copy of one feed at DFE and keep the rest where it is. Logstash, Vector, Fluent Bit and the OpenTelemetry Collector can send to two outputs at once. Filebeat sends to one, so copy its feed at a relay. Compare the two side by side, then move the next feed.

Two limits to know. Elastic Agent isn't tested yet. And DFE doesn't write back into an Elastic cluster, so it runs beside one rather than in front of it.

Running more than one of Splunk, Elastic and OpenSearch? DFE can take the place of several, with one platform to run. From DFE's side the one difference between Elastic and OpenSearch is licensing: OpenSearch is Apache-2.0, the more permissive of the two.

## Carrying Elastic data across

dfe-transform-elastic is built to carry Elastic data across unchanged, from the shipper to the ECS fields. Beats data arrives in its own protocol, and dfe-transform-elastic runs the Elastic ingest pipelines for each supported Beats and Elastic Agent integration, with the same ECS field mapping, type coercion and enrichment Elastic's own pipeline gives it ([parity](dfe-transform-elastic/parity.md)). For the integrations it covers, anything downstream that expects ECS fields finds them.

Saved searches need rewriting. SPL, KQL and Lucene queries don't translate on their own, so each becomes ClickHouse SQL, and one that alerts becomes a rule on its source. Sigma rules are the shortcut where you have them: the Sigma pipeline turns a selected rule into a DFE rule and a hunt (off by default in this release, see [detections and hunts](operate/detections-and-hunts.md)).

## Doing it the DFE way

### Parsing a new source

In Splunk you'd define a sourcetype and props before data arrives, and in Elastic an index template and ingest pipeline. In DFE you create a source from the catalogue ([sources](operate/sources.md)). Parsing comes with it, and a mapping is optional.

### Extracting a field

In Splunk you'd extract a field at search time with `rex`. In Elastic you'd change the mapping and reindex. In DFE you query the `_json` path straight away (`_json.a.b`). When it's hot, add it to the meta schema. No reindex.

### Lookups and enrichment

In Splunk you'd keep a CSV lookup, and in Elastic an enrich processor. In DFE you load the reference data (with a fetcher, or your own pipeline in) as a dimension table and join it in SQL ([sources join](coming-from.md#sources-join)). GeoIP, ASN, IP reputation, Community ID and user-agent parsing are built in, switched on per source.

### Alerting

In Splunk you'd schedule a saved search to alert, and in Elastic a Watcher. In DFE you write a rule (SQL on a source) and run it on a schedule with a hunt. Correlation is a rule over `alerts`.

### Retention and tiers

In Elastic you'd run ILM through hot, warm, cold and frozen. In Splunk you'd thaw frozen buckets before you can search them. In DFE you set the table's retention and pick a storage model. With `cached-object` the data lives in object storage behind a local cache, so there's nothing to thaw ([storage](dfe-infra/deployment/storage.md)).

### One customer, one index

In either you'd give each customer an index and a role per index. In DFE you keep one table. Every row carries an `_org_id`, and ClickHouse row policies keep each organisation, your customers' customers included, to its own rows.

### Keeping config

In either you'd click config into a console, then export saved objects to keep it. In DFE you change it in the console or the API, and it's already a commit in your deploy repo.

## What maps to what

- An index, or a sourcetype -> a source, landed as its own ClickHouse table.
- An ingest pipeline, or props and transforms -> a transform: VRL, Vector, or dfe-transform-elastic.
- SPL, KQL or Lucene queries -> SQL on ClickHouse, and search in the DFE console.
- A saved search that alerts -> a rule (a SQL query on a source), run on a schedule by a hunt.
- Hot, warm and cold tiers -> ClickHouse storage tiering ([guide](dfe-infra/deployment/clickhouse-tiering.md)).
