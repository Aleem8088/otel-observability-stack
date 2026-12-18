# Runbook: ShopHighLatencyP95

**Alert:** `ShopHighLatencyP95` (severity `page`)
**Rules:** [`prometheus/rules/shop.rules.yml`](../../prometheus/rules/shop.rules.yml)
**SLO:** p95 request duration under 500 ms.

## What it means

For 10 minutes, the 95th percentile of `http.server.request.duration` for the service has been above 500 ms, with real traffic flowing (more than 0.05 req/s).

## First five minutes

1. **Grafana → Shop / Service RED**, select the service.
   - **Latency p50/p95/p99 by route** shows whether one route is slow or all of them are.
   - **Outbound call latency** shows whether the time goes to a dependency (payments over httpx).
2. Click a high exemplar dot on the latency panel. It opens the trace for one slow request. Every trace over 500 ms is kept by the `keep-slow` tail sampling policy.
3. In the trace waterfall, look for:
   - a long `POST` client span to payments: downstream is slow, so go look at payments
   - long `INSERT`/`UPDATE` spans: Postgres is slow or the pool is queueing (see [db-pool-saturation](db-pool-saturation.md))
   - a `fault.latency` span event: someone turned on latency injection
4. Check the fault knob:
   ```
   curl -s localhost:8080/admin/faults
   curl -s localhost:8081/admin/faults
   ```

## Mitigation

- Reset latency injection: `PUT /admin/faults` with `{"error_rate":0,"latency_ms":0,"latency_rate":0}`.
- If payments is slow, keep in mind that orders' httpx timeout is 2 s (`PAYMENTS_TIMEOUT_S`). Past that, latency turns into 502s and the error budget alert fires as well.
- If Postgres is slow, check `docker stats` for the postgres container. It is capped at 0.5 CPU in `docker-compose.yml`.

## Notes

The p95 is worked out from histogram buckets, so it is interpolated. The default buckets for `http.server.request.duration` include 0.5 s and 0.75 s. Between those two the estimate is coarse, and exact values are not meaningful.
