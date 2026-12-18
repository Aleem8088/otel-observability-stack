# Runbook: ShopErrorBudgetBurnFast / ShopErrorBudgetBurnSlow

**Alerts:** `ShopErrorBudgetBurnFast` (severity `page`), `ShopErrorBudgetBurnSlow` (severity `ticket`)
**Rules:** [`prometheus/rules/shop.rules.yml`](../../prometheus/rules/shop.rules.yml)
**SLO:** 99% of HTTP requests to a service return a non-5xx response (1% error budget).

## What it means

The service is returning 5xx responses fast enough to use up its error budget early.

| Alert | Long window | Short window | Threshold | Budget gone in |
|-------|-------------|--------------|-----------|----------------|
| Fast  | 1h          | 5m           | 14.4% errors | ~2 days |
| Slow  | 6h          | 30m          | 6% errors    | ~5 days |

Both windows must be over the threshold, and the service must be getting more than 0.05 req/s. The short window lets the alert resolve soon after the problem stops.

## First five minutes

1. Open **Grafana → Shop / Service RED** and pick the service from the alert's `job` label.
   - **Errors by route and status** shows which endpoint is failing and with which code.
   - If `orders` returns 502, the cause is usually downstream. Check `payments` on the same dashboard.
2. Click an exemplar dot on the latency panel, or open **Explore → Tempo** and run:
   ```
   { resource.service.name = "<job>" && status = error }
   ```
   Error traces are always kept by tail sampling, so there will be some.
3. In the trace view, click **Logs for this span**. You get the matching Loki lines filtered by `trace_id`.
4. Check whether the failures are deliberate:
   ```
   curl -s localhost:8080/admin/faults   # orders
   curl -s localhost:8081/admin/faults   # payments
   ```
   A non-zero `error_rate` means somebody is running a chaos experiment. Spans also carry a `fault.error` event.

## Common causes in this stack

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `orders` 502, `payments` 503 | payments fault injection or payments crash | reset faults (`PUT /admin/faults` with zeros) / `docker compose restart payments` |
| `orders` 502 with `ConnectError` in logs | payments container down | `docker compose ps payments`, check its logs |
| `orders` 500 with psycopg errors | Postgres down or pool exhausted | see [db-pool-saturation](db-pool-saturation.md) |
| `payments` 500 with redis errors | Redis down | `docker compose ps redis` |

## Mitigation

- Turn off any fault injection:
  ```
  curl -X PUT localhost:8081/admin/faults -H 'content-type: application/json' -d '{"error_rate":0,"latency_ms":0,"latency_rate":0}'
  ```
- Restart the failing dependency.
- If a recent deploy caused it, roll back. In this repo that means rebuilding the previous image tag.

## Afterwards

Work out how much budget was spent (`1 - avg_over_time(job:http_server_error_ratio:rate5m[30d])`) and write it down in the incident notes.
