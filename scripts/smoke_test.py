"""End-to-end smoke test for the running stack.

Assumes `docker compose up -d --build --wait` has already run. The script:

1. waits until every component reports ready
2. sends traffic through orders -> payments, with payments failing on purpose
   for a few requests (via its fault-injection knob) so the error traces get
   kept by tail sampling
3. checks, through each backend's HTTP API:
   - Prometheus has the HTTP RED metrics and custom metrics for both services,
     and the alert rules are loaded
   - Tempo has an error trace for orders, and that trace also contains
     payments spans (so context propagation works)
   - Loki has log lines carrying that same trace_id (so logs and traces correlate)
   - Grafana has the provisioned datasources and dashboards

Only the standard library is used, so it runs on a bare CI runner.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

ORDERS = os.environ.get("ORDERS_URL", "http://127.0.0.1:8080")
PAYMENTS = os.environ.get("PAYMENTS_URL", "http://127.0.0.1:8081")
PROMETHEUS = os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090")
TEMPO = os.environ.get("TEMPO_URL", "http://127.0.0.1:3200")
LOKI = os.environ.get("LOKI_URL", "http://127.0.0.1:3100")
GRAFANA = os.environ.get("GRAFANA_URL", "http://127.0.0.1:3000")
COLLECTOR_HEALTH = os.environ.get("COLLECTOR_HEALTH_URL", "http://127.0.0.1:13133/")
GRAFANA_AUTH = os.environ.get("GRAFANA_AUTH", "admin:admin")
TIMEOUT_S = float(os.environ.get("SMOKE_TIMEOUT_S", "180"))
HTTP_TIMEOUT_S = float(os.environ.get("SMOKE_HTTP_TIMEOUT_S", "30"))


class SmokeFailure(Exception):
    pass


def http(method: str, url: str, body: Any = None, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    try:
        return status, json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return status, raw.decode(errors="replace")


def get(url: str, **params: str) -> tuple[int, Any]:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    return http("GET", url)


def eventually[T](what: str, check: Callable[[], T | None], timeout: float = TIMEOUT_S, interval: float = 3) -> T:
    """Poll `check` until it returns something truthy, or fail after `timeout`."""
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                print(f"  ok   {what}")
                return result
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            last_error = exc
        time.sleep(interval)
    raise SmokeFailure(f"timed out after {timeout:.0f}s waiting for: {what} (last error: {last_error})")


def step(title: str) -> None:
    print(f"\n== {title}")


def wait_for_stack() -> None:
    step("waiting for components")
    checks = {
        "orders ready": f"{ORDERS}/readyz",
        "payments ready": f"{PAYMENTS}/readyz",
        "collector healthy": COLLECTOR_HEALTH,
        "prometheus ready": f"{PROMETHEUS}/-/ready",
        "loki ready": f"{LOKI}/ready",
        "tempo ready": f"{TEMPO}/ready",
        "grafana healthy": f"{GRAFANA}/api/health",
    }
    for name, url in checks.items():
        eventually(name, lambda url=url: get(url)[0] == 200)


def set_payment_faults(error_rate: float) -> None:
    status, body = http(
        "PUT", f"{PAYMENTS}/admin/faults", {"error_rate": error_rate, "latency_ms": 0, "latency_rate": 0}
    )
    if status != 200:
        raise SmokeFailure(f"could not set payments faults: HTTP {status} {body}")


def generate_traffic() -> list[str]:
    step("generating traffic")
    order = {"customer_id": "smoke", "sku": "sku-smoke", "quantity": 1, "unit_price_cents": 1234}

    set_payment_faults(1.0)
    failed_ids = []
    try:
        for _ in range(5):
            status, body = http("POST", f"{ORDERS}/orders", order)
            if status != 502:
                raise SmokeFailure(f"expected 502 while payments is failing, got {status}: {body}")
            failed_ids.append(body["order"]["id"])
    finally:
        set_payment_faults(0.0)
    print(f"  ok   5 orders failed on purpose (payments fault injection): {failed_ids[0]}, ...")

    outcomes: dict[int, int] = {}
    for i in range(30):
        status, body = http("POST", f"{ORDERS}/orders", {**order, "customer_id": f"smoke-{i}"})
        outcomes[status] = outcomes.get(status, 0) + 1
        if status == 201:
            st, _ = get(f"{ORDERS}/orders/{body['id']}")
            if st != 200:
                raise SmokeFailure(f"created order {body['id']} not readable: HTTP {st}")
    if not set(outcomes) <= {201, 402} or outcomes.get(201, 0) == 0:
        raise SmokeFailure(f"unexpected outcomes for healthy traffic: {outcomes}")
    print(f"  ok   30 healthy orders: {outcomes}")
    return failed_ids


def prom_query(expr: str) -> list[dict]:
    status, body = get(f"{PROMETHEUS}/api/v1/query", query=expr)
    if status != 200 or body.get("status") != "success":
        raise SmokeFailure(f"Prometheus query failed ({status}): {expr}: {body}")
    return body["data"]["result"]


def check_prometheus() -> None:
    step("Prometheus: metrics and rules")
    for job in ("orders", "payments"):
        eventually(
            f"http_server_request_duration_seconds_count{{job={job!r}}} exists",
            lambda job=job: prom_query(f'sum(http_server_request_duration_seconds_count{{job="{job}"}}) > 0'),
        )
    eventually(
        "5xx responses from orders were counted",
        lambda: prom_query('http_server_request_duration_seconds_count{job="orders", http_response_status_code="502"}'),
    )
    eventually("custom counter shop_orders_total exists", lambda: prom_query("shop_orders_total"))
    eventually("custom counter shop_payments_total exists", lambda: prom_query("shop_payments_total"))
    eventually("DB pool gauge shop_db_pool_max exists", lambda: prom_query("shop_db_pool_max"))
    eventually("collector self-metrics are scraped", lambda: prom_query('up{job="otel-collector"} == 1'))

    # Series the generated dashboards query, so a renamed metric shows up here
    # rather than as an empty panel.
    for series in (
        'http_client_request_duration_seconds_bucket{job="orders"}',
        'http_server_active_requests{job="orders"}',
        'shop_db_pool_connections{job="orders", state="in_use"}',
        "otelcol_receiver_accepted_spans_total",
        "otelcol_receiver_accepted_metric_points_total",
        "otelcol_receiver_accepted_log_records_total",
        'otelcol_exporter_sent_spans_total{exporter="otlp/tempo"}',
    ):
        eventually(f"dashboard series {series} exists", lambda series=series: prom_query(series))

    def exemplars() -> list[dict]:
        now = time.time()
        status, body = get(
            f"{PROMETHEUS}/api/v1/query_exemplars",
            query='http_server_request_duration_seconds_bucket{job="orders"}',
            start=str(now - 900),
            end=str(now),
        )
        return body["data"] if status == 200 else []

    eventually("latency histogram carries exemplars with trace IDs", exemplars)

    _, body = get(f"{PROMETHEUS}/api/v1/rules")
    rules = {r["name"] for g in body["data"]["groups"] for r in g["rules"]}
    expected = {"ShopErrorBudgetBurnFast", "ShopHighLatencyP95", "ShopDbPoolSaturated", "OtelCollectorDown"}
    if not expected <= rules:
        raise SmokeFailure(f"alert rules missing from Prometheus: {expected - rules}")
    print(f"  ok   {len(rules)} rules loaded, including {sorted(expected)}")


def trace_services(trace_id: str) -> set[str]:
    status, body = get(f"{TEMPO}/api/v2/traces/{trace_id}")
    if status != 200:
        return set()
    trace = body.get("trace", body)
    return {
        attr["value"]["stringValue"]
        for rs in trace.get("resourceSpans", [])
        for attr in rs.get("resource", {}).get("attributes", [])
        if attr["key"] == "service.name"
    }


def check_tempo(since: float) -> str:
    step("Tempo: error trace exists and spans both services")
    # Structural TraceQL: an orders span with error status AND, in the same
    # trace, a payments span. Limited to traces from this run's traffic.
    query = '{ resource.service.name = "orders" && status = error } && { resource.service.name = "payments" }'

    def find_error_trace() -> tuple[str, set[str]] | None:
        status, body = get(
            f"{TEMPO}/api/search",
            q=query,
            start=str(int(since) - 5),
            end=str(int(time.time()) + 60),
            limit="20",
        )
        if status != 200:
            return None
        for found in body.get("traces") or []:
            # Tempo strips leading zeros from trace IDs in search results; pad them back.
            trace_id = found["traceID"].rjust(32, "0")
            # Double-check through the trace-by-ID API, which is what Grafana uses.
            names = trace_services(trace_id)
            if {"orders", "payments"} <= names:
                return trace_id, names
        return None

    trace_id, names = eventually("Tempo has an orders error trace that also contains payments spans", find_error_trace)
    print(f"  ok   trace {trace_id}, services: {sorted(names)}")
    return trace_id


def loki_lines(query: str) -> list[str] | None:
    now_ns = time.time_ns()
    status, body = get(
        f"{LOKI}/loki/api/v1/query_range",
        query=query,
        start=str(now_ns - 900 * 10**9),
        end=str(now_ns),
        limit="50",
    )
    if status != 200:
        return None
    return [value[1] for stream in body["data"]["result"] for value in stream["values"]]


def check_loki(trace_id: str) -> None:
    step("Loki: logs carry the same trace_id")
    found = eventually(
        f"Loki has log lines for trace {trace_id}",
        lambda: loki_lines(f'{{service_name=~"orders|payments"}} | trace_id="{trace_id}"'),
    )
    print(f"  ok   {len(found)} line(s), e.g. {found[0]!r}")
    # The overview dashboard's log panel filters on this structured metadata.
    eventually(
        "error logs are filterable by severity_text",
        lambda: loki_lines('{service_name="orders"} | severity_text="ERROR"'),
    )


def check_grafana() -> None:
    step("Grafana: provisioned datasources and dashboards")
    auth = "Basic " + base64.b64encode(GRAFANA_AUTH.encode()).decode()
    status, body = http("GET", f"{GRAFANA}/api/datasources", headers={"Authorization": auth})
    if status != 200:
        raise SmokeFailure(f"Grafana datasources API returned {status}: {body}")
    uids = {d["uid"] for d in body}
    if not {"prometheus", "tempo", "loki"} <= uids:
        raise SmokeFailure(f"missing datasources, found {uids}")
    print(f"  ok   datasources: {sorted(uids)}")
    for uid in ("prometheus", "tempo", "loki"):
        status, body = http("GET", f"{GRAFANA}/api/datasources/uid/{uid}/health", headers={"Authorization": auth})
        if status != 200 or body.get("status") != "OK":
            raise SmokeFailure(f"datasource {uid} health check failed ({status}): {body}")
        print(f"  ok   datasource {uid} health: {body.get('message')}")
    for uid in ("shop-overview", "shop-service-red"):
        status, body = http("GET", f"{GRAFANA}/api/dashboards/uid/{uid}", headers={"Authorization": auth})
        if status != 200:
            raise SmokeFailure(f"dashboard {uid} not provisioned (HTTP {status})")
        print(f"  ok   dashboard {uid}: {body['dashboard']['title']!r}")


def main() -> int:
    started = time.monotonic()
    try:
        wait_for_stack()
        since = time.time()
        generate_traffic()
        check_prometheus()
        trace_id = check_tempo(since)
        check_loki(trace_id)
        check_grafana()
    except (SmokeFailure, OSError) as exc:
        print(f"\nSMOKE TEST FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"\nSMOKE TEST PASSED in {time.monotonic() - started:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
