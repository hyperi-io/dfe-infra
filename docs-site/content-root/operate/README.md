---
sidebar_position: 1
sidebar_label: Operate
---

# Operate

DFE is deployed. Now it needs people, data, and a way to tell it's healthy.

## The first week

In this order:

1. Sign in as `admin` and change the password. Where the logins are: [Users and OIDC](users-and-oidc.md).
2. Connect your identity provider, so your people sign in as themselves. Same page.
3. Add a source. Events land in `main` until you do. [A source](../dfe-engine/data-plane/source.md) is one stream of events, with its routing, its table and its detections in one definition.
4. Reshape the stream if the record as it lands isn't enough: [Transforms](transforms.md).
5. If you want scheduled rules and alerts: [Detections and hunts](detections-and-hunts.md).
6. Find out how you'll know when something breaks: [Monitoring](monitoring.md).

## Sources

A source has one origin. Either the receiver matches pushed events to it, or a fetcher pulls them.

- Pushed: your agents and devices send to dfe-receiver, which terminates their protocols at the edge. Start at [the source definition](../dfe-engine/data-plane/source-definition.md), then [webhook callers](../dfe-receiver/WEBHOOK-SETUP.md) for products that push alerts.
- Fetched: dfe-fetcher dials out to a SaaS or cloud API on an interval. Start at the [cloud and SaaS setup guides](../dfe-fetcher/cloud-setup/README.md).

[Sources](sources.md) is how you browse the catalogue of ready-made ones and create them in one call.

A source is active, dormant or disabled. [Storing and operating a source](../dfe-engine/data-plane/source-registry.md) says what each state does to its table. [Data evolution](../dfe-engine/data-evolution.md) is how a stream goes from landing raw to having its own columns, one field at a time.

> **Coming from Splunk or Elastic?** You don't define a schema before data flows. Every field from a new source works from the first event. Then you put schema effort only into the fields that pay you back: promote them in the meta schema, tighten their definitions, and name the searches you need so DFE picks the right indexes. Promotion doesn't backfill: new records land in the column, older ones stay readable where they were. Nothing that already works breaks along the way. More in [what's different](../coming-from.md#nothing-breaks-when-a-source-changes).

## Everything else

- [Configuration](configuration.md) is where each setting comes from, and where to change it.
- [Transforms](transforms.md) reshape events on the way in.
- [Users and OIDC](users-and-oidc.md) lets people in and decides what they can do.
- [The console](../dfe-ui/console-and-the-flow.md) is where you search, build dashboards and define rules and hunts. Its menu runs in the order the data moves: Observe, Data flow, Detect, Stack, Access.
- [Detections and hunts](detections-and-hunts.md) run rules on a schedule.
- [Monitoring](monitoring.md) is where the stack reports on its health.
- [Autoscaling](../dfe-infra/autoscaling.md) grows the stack. Pods scale on KEDA on every target, and node scaling differs per target.
- [Day to day and troubleshooting](day-to-day.md) is how you keep it running, and fix it when it isn't.
- [Upgrades](../dfe-infra/deployment/upgrades.md) take it to a newer release, and the [rollback runbook](../dfe-infra/deployment/upgrade-rollback.md) undoes one.
- [The source flow](../dfe-engine/data-plane/source-flow.md) takes `archive: true` to keep the raw copy of every record, and says what that needs.
