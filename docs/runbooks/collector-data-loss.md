# Runbook: OtelCollectorExportFailures / OtelCollectorRefusingData

**Alerts:** `OtelCollectorExportFailures`, `OtelCollectorRefusingData` (severity `ticket`)
**Rules:** [`prometheus/rules/pipeline.rules.yml`](../../prometheus/rules/pipeline.rules.yml)

## What it means

- **ExportFailures:** an exporter (`otlp/tempo`, `prometheusremotewrite`, `otlphttp/loki`) keeps failing to deliver. The sending queue absorbs short outages. Once retries pass `max_elapsed_time` (120 s), data is dropped.
- **RefusingData:** the OTLP receiver is rejecting data. In this config that almost always means `memory_limiter` is over its soft limit and pushing back. The SDKs retry, but data still gets lost if the pressure keeps up.

Either way the backends are missing data, so dashboards and alerts are working from incomplete numbers.

## First five minutes

1. Which exporter or receiver? The alert has an `exporter` or `receiver` label.
2. Collector logs usually name the error:
   ```
   docker compose logs --tail=200 otel-collector | grep -i -E "error|drop|refus"
   ```
3. Check the backend the exporter points at:
   | Exporter | Backend check |
   |----------|---------------|
   | `otlp/tempo` | `curl -s localhost:3200/ready` |
   | `prometheusremotewrite` | `curl -s localhost:9090/-/ready` |
   | `otlphttp/loki` | `curl -s localhost:3100/ready` |
4. For refusals, check memory. In Prometheus:
   `otelcol_process_memory_rss_bytes` vs the 512 MiB container limit.

## Common causes

- A backend restarted or is still starting. This clears on its own once the backend is ready.
- Loki rejecting lines that are too old or too big. The collector logs show `400` responses with the reason.
- The load test pushed more spans than `tail_sampling` can hold. `num_traces: 50000` times the average spans per trace has to fit in memory. Lower the k6 VUs or raise the memory limit.

## Mitigation

- Restart the failing backend: `docker compose restart <tempo|loki|prometheus>`.
- For memory pressure: stop the load generator. The longer-term fix is to scale the collector out behind a `loadbalancing` exporter, routed by trace ID so tail sampling still sees whole traces.
