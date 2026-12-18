# Runbook: ShopDbPoolSaturated

**Alert:** `ShopDbPoolSaturated` (severity `ticket`)
**Rules:** [`prometheus/rules/shop.rules.yml`](../../prometheus/rules/shop.rules.yml)
**Metrics:** `shop_db_pool_connections{state="in_use"|"idle"}`, `shop_db_pool_max`, `shop_db_pool_waiting`. They come from observable gauges in `services/src/shop/orders/app.py`, which read `psycopg_pool` stats.

## What it means

On average, more than 80% of the orders service's Postgres connection pool (default `max_size=10`) has been in use for 5 minutes. Once it reaches 100%, new requests wait for a connection (up to 5 s) and then fail with a pool timeout. That shows up as 500s and latency.

This is a saturation signal: it fires before users see errors.

## First five minutes

1. **Grafana → Shop / Service RED**, service `orders`. Look at the **DB pool** panel:
   - `in_use` near `max` and `waiting > 0` means the pool really is exhausted.
   - `in_use` high but `waiting = 0` means it is close, but not hurting yet.
2. Compare with request rate on the same dashboard. Did traffic go up (load test running?), or did each request start holding a connection longer (slow queries)?
3. Open a slow trace from an exemplar and check how long the `INSERT`/`UPDATE` spans take.

## Mitigation

- If it is load: stop the load generator (`docker compose --profile load stop k6`). In a real system you would scale out or raise the pool size, staying within Postgres `max_connections` across all replicas.
- If it is slow queries: check Postgres with `docker compose exec postgres psql -U shop -c "select pid, state, wait_event, query from pg_stat_activity"`.
- If connections leak (held but idle in transaction), restart orders and file a bug.

## Notes

The pool size is fixed in `PostgresOrderStore` (`min_size=2`, `max_size=10`). That is enough for the k6 profile in `loadgen/` on a laptop.
