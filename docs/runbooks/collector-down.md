# Runbook: OtelCollectorDown

**Alert:** `OtelCollectorDown` (severity `page`)
**Rules:** [`prometheus/rules/pipeline.rules.yml`](../../prometheus/rules/pipeline.rules.yml)

## What it means

Prometheus cannot scrape the collector's own metrics endpoint (`otel-collector:8888`), or the scrape target is missing completely. Every application signal in this stack goes through the collector. So if it is down, application metrics stop, new traces and logs stop, and **every other alert goes quiet**. That is why this one pages.

## First five minutes

1. Is the container running?
   ```
   docker compose ps otel-collector
   docker compose logs --tail=100 otel-collector
   ```
2. Ask the health check extension directly:
   ```
   curl -s localhost:13133/
   ```
3. Common causes:
   - **Config error after an edit.** The collector exits on startup. Validate the config:
     ```
     make validate-collector
     ```
   - **OOM kill.** `docker inspect otel-collector --format '{{.State.OOMKilled}}'`. The container limit is 512 MiB. `memory_limiter` should refuse data before that happens. If it still got killed, a single huge batch got past the limiter. Lower `send_batch_max_size` or raise the limit.
   - **Port conflict** on the host for 4317/4318 (only matters if you exposed them).

## Mitigation

- `docker compose up -d otel-collector` after fixing the config.
- The SDKs in the services buffer and retry for a while. A short outage loses some telemetry, but it does not take the services down. Check that with the request rate on the RED dashboard once data is flowing again.

## Afterwards

Look at the gap in metrics. Rate panels will show a hole. Counters are cumulative in the SDK, so `rate()` recovers right away once data arrives again.
