---
sidebar_position: 1.5
sidebar_label: Where to look
---

# Where to look in the demo

Each demo pack opens its console at http://localhost:3000 with its dashboards, saved searches and hunts already made. The pointers below name what to open, what it shows and how the data got there. Start a pack from [the demo quickstart](demo.md).

Dashboards are under **Dashboards** in the console's left bar, hunt hits under **Hunt Results** (http://localhost:3000/observe/hunt-results) and each source's flow and sample events under **Sources** (http://localhost:3000/sources).

Three paths bring the data in:

- Pushed: syslog or JSON arrives at dfe-receiver, dfe-transform-elastic parses it where the source names a parser, and dfe-loader writes one ClickHouse table per source.
- Pulled: dfe-fetcher polls a public API on a schedule, and dfe-loader writes the rows to that source's table.
- Hunts: the hunt runner queries the stored rows on a schedule and writes each hit to Hunt Results.

## demo: firewall syslog and a live threat feed

Raw ASA and FortiGate syslog goes to dfe-receiver, and dfe-transform-elastic works out which product sent each line and parses it, with no Elastic Agent. The two feed dashboards read what dfe-fetcher pulls from public APIs.

| Open | What it shows | Fed by |
|---|---|---|
| `demo-cisco-asa` | Allowed and denied over time, top addresses and ports | ASA syslog, parsed into `cisco-asa` |
| `demo-fortinet` | FortiGate traffic and SSH denies | FortiGate syslog, parsed into `fortinet` |
| `demo-syslog` | Lines no product parser claimed | Kept as sent, in `demo-syslog` |
| `demo-feodo-c2` | Botnet control servers by malware, country and network | The abuse.ch Feodo Tracker blocklist, every 5 minutes |
| `demo-component-releases` | The latest release of each DFE component | The GitHub releases API, every 15 minutes |

Hunt Results holds hits from `demo-asa-logon-failed` and `demo-fortinet-ssh-denied`, which the hunt runner reads from the ASA and FortiGate tables.

![demo-feodo-c2: five command-and-control servers, by malware family, country and network](img/demo-feodo-c2.png)

![demo-cisco-asa: events per second, allowed and denied over time, top sources, destinations and ports](img/demo-cisco-asa.png)

## demo-cyber: a SOC's day on Elastic integration data

Okta, CrowdStrike and Microsoft 365 records reach dfe-receiver in the envelope an Elastic Agent ships. The receiver routes each on `data_stream.dataset`, and dfe-transform-elastic parses it into the table in the Fed by column.

| Open | What it shows | Fed by |
|---|---|---|
| `demo-cyber-sign-ins` | Okta sign-ins, failures by country, user and address | `okta` |
| `demo-cyber-edr` | CrowdStrike Falcon detections | `crowdstrike` |
| `demo-cyber-o365-admin` | Microsoft 365 admin activity | `o365` |
| `demo-cyber-denied` | Firewall denies | ASA and FortiGate syslog, as in `demo` |
| `demo-cyber-bad-networks` | Traffic from known-bad networks | Same syslog, some outside addresses on known-bad networks |

Hunt Results holds hits from `demo-cyber-bad-network-sign-in`, `demo-cyber-anonymous-link` and `demo-cyber-ransomware`, which the hunt runner reads from `okta`, `o365` and `crowdstrike`.

![demo-cyber-sign-ins: Okta sign-ins per minute, failures by country and by user](img/cyber-sign-ins.png)

![Hunt Results: hits from the three cyber hunts, by severity and source table](img/cyber-hunt-results.png)

## demo-telco: a mobile network and the routes around it

dfe-fetcher polls RIPEstat every minute for BGP updates to four well-known prefixes. RIPEstat publishes hours behind, so each poll reads a minute from at least 12 hours ago. The cell counters and probe records are generated, posted to dfe-receiver as JSON and loaded with no parser.

| Open | What it shows | Fed by |
|---|---|---|
| `demo-telco-bgp-paths` | AS path changes and path churn per prefix | RIPEstat, into `bgp-updates` |
| `demo-telco-bgp-peers` | Announcements, withdrawals and flaps per peer | RIPEstat, into `bgp-updates` |
| `demo-telco-cells` | Signal (RSRP), throughput, load and users per cell | `ran-kpis`, 5-minute counters from 20 cells on 7 sites |
| `demo-telco-probes` | NGAP, GTPv2-C and Diameter results, causes and latency | `core-probes` |
| `demo-telco-rfo` | A reason-for-outage timeline across cells and probes | `ran-kpis` and `core-probes` |

Hunt Results holds hits from `demo-telco-weak-signal`, `demo-telco-hss-too-busy` and `demo-telco-peer-withdrawals`, which the hunt runner reads from the three tables.

The replay puts a full generated day behind the moment the pack starts, then sends each record as its time comes. The three cell faults and the probe failure burst repeat every 30 minutes, so any 30-minute range on the cell, probe and RFO dashboards shows each of them.

![demo-telco-bgp-paths: the latest AS path changes, path churn per prefix and changes per minute](img/telco-bgp-paths.png)

## demo-theatre: live aircraft and ships

dfe-fetcher polls adsb.lol for aircraft within 100 nautical miles of Sydney airport, and Fintraffic's Digitraffic for ships within 60 km of Helsinki. Each poll writes one row per aircraft or ship, and every dashboard below reads those two track tables.

| Open | What it shows |
|---|---|
| `demo-theatre-picture` | The air and sea picture: the last report per track |
| `demo-theatre-altitude` | Aircraft by altitude band, climbing and descending |
| `demo-theatre-tracks-seen` | Tracks seen per 5 minutes, by feed |
| `demo-theatre-churn` | Track turnover: new, dropped and returning tracks |
| `demo-theatre-vessel-moves` | Ship course and speed changes |

Hunt Results holds hits from `demo-theatre-aircraft-low` and `demo-theatre-vessel-silent`, which the hunt runner reads from the two track tables.

When a feed is down or has nothing to report, the pack serves a captured poll with its times moved to now, so the picture never sits empty.

![demo-theatre-picture: aircraft and ships in the picture, reports by feed, the last report per track](img/theatre-picture.png)

## Tiles that stay empty

The docker stack doesn't collect ClickHouse's own server and process metrics, so those tiles read "No data found" on the stock DFE dashboards and on `demo-syslog`.
