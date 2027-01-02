# Kafka wire compression -- security logs in zstd batches

Run: 2027-01-02. Each data set is cut into batches of 16, 64 and 256 KiB of raw JSON, and each batch is compressed on its own with zstd level 3, as a Kafka producer does. Python 3.15's `compression.zstd`, up to 12 MB a data set, a plain text line wrapped as `{"message": ...}`, and 8 zero bytes after each record standing in for its Kafka framing.

## Measurements

Raw bytes over compressed bytes, by batch size:

| Data set | 16 KiB | 64 KiB | 256 KiB |
|---|---|---|---|
| Windows security events (APT3 emulation) | 6.8 | 9.8 | 12.2 |
| Windows events (APT29 emulation, day 2) | 11.0 | 25.8 | 42.9 |
| Windows System log | 7.7 | 12.9 | 19.2 |
| Windows registry | 14.4 | 29.7 | 44.1 |
| Fortigate events | 8.7 | 14.9 | 20.0 |
| IIS access log | 16.3 | 32.5 | 43.0 |
| Suricata EVE | 12.8 | 20.2 | 23.6 |
| Linux audit | 10.7 | 19.6 | 27.1 |
| Kubernetes audit | 9.3 | 13.6 | 16.2 |
| Office 365 audit | 9.6 | 18.2 | 24.8 |
| macOS Endpoint Security | 7.5 | 13.3 | 19.3 |

## What sizing.yaml takes from it

`event.kafka_wire_compression` is 4, below every row. Each data set here comes from one site or one lab, so its records repeat each other more than a busy topic's do. Cloudflare reports 3.8 on one test batch and 4.5 in production for zstd on its HTTP logs, a binary format with no repeated key names (<https://blog.cloudflare.com/squeezing-the-firehose/>).

A batch smaller than 16 KiB compresses less, and none was measured.
