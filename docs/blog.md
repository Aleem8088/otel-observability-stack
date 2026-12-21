# From a 3 a.m. alert to the log line in three clicks: building an OpenTelemetry stack end to end

Two small services, one OpenTelemetry Collector, and Grafana wired so that a latency spike, its trace and its log lines are one click apart from each other.

![How otel-observability-stack works](img/how-it-works.svg)

*The diagram is an animated SVG. If your viewer shows it static, there is a GIF version at [`img/how-it-works.gif`](img/how-it-works.gif).*

I built this repo from scratch. The `orders` and `payments` services, the traffic and every number they produce are sample code and sample data I wrote for the demo. Nothing here comes from a real production system.

## In one minute

- Two Python (FastAPI) services, `orders` and `payments`, send traces, metrics and logs over OTLP/HTTP to a single OpenTelemetry Collector.
- The Collector runs `memory_limiter` → `resource` → `tail_sampling` → `batch`. Tail sampling keeps every error trace, every trace over 500 ms, and 10% of the rest.
- Metrics go to Prometheus over remote write, with exemplars. Traces go to Tempo, and logs go to Loki over Loki's native OTLP endpoint.
- Grafana is provisioned as code with cross-linked datasources, so you go from an exemplar dot to the trace, and from the trace to "Logs for this span".
- Alerts are burn-rate and p95 latency rules with promtool unit tests, and each one links to a runbook. The pipeline also alerts on itself.
- CI starts the whole stack with `docker compose`, sends traffic, and checks through each backend's API that the data arrived and is linked by the same `trace_id`.

## The problem

Most observability setups work fine one signal at a time: metrics in one tab, logs in another, traces in a third. The trouble starts during an incident.

Here is the scenario I designed this repo around. It is 3 a.m. and a page says checkout p95 latency is above 500 ms. You see the spike on the dashboard. Now you need one slow request, what happened inside it, and what the code logged meanwhile. Without correlation, you copy a timestamp, guess a time window in the log search, and hope the request ID was logged. That takes minutes when minutes matter most.

The fix is not a new tool. It is making the three signals share one key, the `trace_id`, and making sure every hop keeps it: the SDK, the Collector, each backend and the Grafana datasource config. Each hop can quietly break. So I wanted a stack where:

1. a request's `trace_id` ends up on its metrics (as an exemplar), its spans and its log lines;
2. the sampling decision does not throw away the traces I would actually click on;
3. a test proves all of that on every push, instead of me checking by hand once.

## How it works, step by step

The numbers below match the badges in the diagram. The diagram follows one order that hits the latency fault in `payments`. That is the same "800 ms on half the requests" fault the README uses to trigger the p95 alert.

### 1. Place order

The k6 load generator (`loadgen/load.js`, compose profile `load`) ramps up to 10 virtual users by default and sends `POST /orders` to `orders`. About 5% of orders are "big" (50 × 2500 cents), over the payment limit, so the traffic mixes paid and declined orders. k6 treats 402 (declined) as an expected status.

The FastAPI instrumentation starts a server span and records `http.server.request.duration`, the histogram the RED metrics come from.

### 2. Store order

`orders` opens an `orders.checkout` span with business attributes (`shop.order.id`, `shop.order.total_cents`, `shop.customer.id`) and inserts the order into Postgres through a `psycopg_pool` connection pool (2 to 10 connections). The psycopg instrumentation adds a child span for the query. The pool size and usage are exported as observable gauges (`shop.db.pool.connections`, `shop.db.pool.max`, `shop.db.pool.waiting`), which drive the `ShopDbPoolSaturated` alert.

### 3. Charge

`orders` calls `payments` over plain HTTP with httpx. The httpx instrumentation injects a W3C `traceparent` header, so the `payments` spans join the same trace. The order ID is sent as the `Idempotency-Key` header.

In the diagram's example, `payments` has its fault knob set to add 800 ms to half its requests. The fault injector records a `fault.latency` event on the current span, so the trace shows clearly that the slowness was deliberate.

### 4. Idempotency

`payments` looks the key up in Redis. If the key is new, it runs `payments.risk_check` (a deterministic hash-based score) and `payments.authorize` (a simulated 10 to 40 ms processor call). It then stores the result with `SET NX` and a 24-hour TTL. If two requests with the same key race, the loser returns the winner's stored answer, so both callers get the same result.

### 5. Export OTLP

Both services use the same telemetry bootstrap (`services/src/shop/telemetry.py`). It installs a tracer, meter and logger provider, each with an OTLP/HTTP exporter. Everything is configured through the standard `OTEL_*` environment variables from `docker-compose.yml`: `OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318`, a 10 s metric export interval, and 1 s batch delays for spans and logs.

Logs take two routes. Each record is printed to stdout as one JSON object with `trace_id` and `span_id`, and the same record is also exported over OTLP by the OpenTelemetry `LoggingHandler`.

### 6. Sample + batch

The Collector (`otel/opentelemetry-collector-contrib:0.167.0`) runs every signal through the same short pipeline:

- `memory_limiter` comes first, so it can refuse data before anything else allocates memory for it. It is set to 80% of the container's 512 MiB limit.
- `resource` adds `deployment.environment.name` and a `collector.pipeline` attribute.
- `tail_sampling` handles traces only. It waits 10 s after a trace's first span, then keeps the trace if any policy matches: status `ERROR`, latency over 500 ms, or a 10% probabilistic baseline.
- `batch` comes last: 1024 items or 2 s.

The trace in the diagram is slow, so the latency policy keeps it. A fast, successful trace that misses the 10% sample is dropped. Its metrics are not lost, though, because the SDK recorded them before any sampling happened. More on that below.

### 7. Fan out

Three exporters, one per signal:

- **Metrics → Prometheus** through `prometheusremotewrite`. Prometheus runs with `--web.enable-remote-write-receiver` and `--enable-feature=exemplar-storage`, so the `trace_id` exemplars on the latency histogram survive.
- **Traces → Tempo** over OTLP gRPC. Tempo's metrics generator only builds the service graph.
- **Logs → Loki** over Loki 3's native OTLP endpoint. `service.name` becomes the `service_name` stream label, and `trace_id`/`span_id` become structured metadata.

Prometheus also evaluates the alert rules. With the latency fault on, `ShopHighLatencyP95` goes from inactive to pending to firing after its `for: 10m`. In the diagram that is the OK / PENDING / FIRING chip.

### 8. Correlate

Grafana's datasources are provisioned with fixed UIDs and cross-links:

- On the *Shop / Overview* latency panel, an exemplar dot carries a `trace_id`. "View trace" opens it in Tempo.
- From a span, "Logs for this span" runs `{service_name="<svc>"} | trace_id="<id>"` in Loki.
- From a log line, the `trace_id` structured-metadata field links back to Tempo.
- From a span, `tracesToMetrics` jumps to that service's RED queries in Prometheus.

That is the three-click path from the scenario: alert → exemplar → trace → logs.

## Under the hood

### Tail sampling, and why RED metrics do not come from spans

The sampler config is short:

```yaml
# collector/otelcol.yaml
  tail_sampling:
    # Wait this long after a trace's first span before deciding. It has to
    # cover the slowest request we still want to see as one complete trace.
    decision_wait: 10s
    num_traces: 50000
    expected_new_traces_per_sec: 50
    policies:
      # A trace is kept if any one of these policies matches.
      - name: keep-errors
        type: status_code
        status_code:
          status_codes: [ERROR]
      - name: keep-slow
        type: latency
        latency:
          threshold_ms: 500
      - name: baseline
        type: probabilistic
        probabilistic:
          sampling_percentage: 10
```

Head sampling at 10% throws away 90% of the errors along with everything else. Tail sampling waits until it has seen the whole trace, so it can keep the interesting ones. The price is memory in the Collector (up to `num_traces: 50000` held while waiting) and a hard constraint: every span of a trace has to reach the same Collector. That is why this stack has exactly one.

Tail sampling has a second consequence that shaped the design. The spans that reach Tempo are now mostly errors and slow requests. If I built RED metrics from those spans, with the `spanmetrics` connector or Tempo's metrics generator, the service would look much worse than it is. So the RED numbers come from the SDK's `http.server.request.duration` histogram, which is recorded before any sampling. The rules file says so at the top:

```yaml
# prometheus/rules/shop.rules.yml
# The HTTP metrics come from the OpenTelemetry FastAPI instrumentation
# (http.server.request.duration, in seconds). The SDK records them before
# any sampling happens, so they count all traffic, not just the traces that
# tail sampling kept.
```

There is a trade-off I chose to leave visible rather than hide. Exemplars are attached in the SDK, before the Collector decides what to keep. An exemplar on a fast, successful request has about a 90% chance of pointing at a trace Tempo never received. Exemplars on slow or failing requests always resolve, and those are the ones you click during an incident.

One side effect: the HTTP semantic conventions mark a *client* span as an error on any 4xx, so a declined payment (402) keeps its trace even though nothing broke. I kept that, because declines are worth a look. RED metrics and alerts only count 5xx.

### Logs over OTLP, with `trace_id` as structured metadata

I could have tailed container log files with the Collector's `filelog` receiver. That needs root in the Collector to read `/var/lib/docker/containers`, and it behaves differently on Docker Desktop and Linux. Instead the services export the same records they print, over OTLP, and Loki stores the trace context as structured metadata without any regex parsing.

The stdout side is a small JSON formatter that reads the active span:

```python
# services/src/shop/logs.py
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            payload["trace_id"] = format(ctx.trace_id, "032x")
            payload["span_id"] = format(ctx.span_id, "016x")
```

`trace_id` is deliberately **not** a Loki label. As a label, every request would create its own stream, and Loki's index would blow up. Queries select a stream first and then filter, which is exactly what the Tempo datasource's trace-to-logs query does:

```yaml
# grafana/provisioning/datasources/datasources.yaml
      tracesToLogsV2:
        datasourceUid: loki
        spanStartTimeShift: "-2m"
        spanEndTimeShift: "2m"
        filterByTraceID: false
        filterBySpanID: false
        customQuery: true
        query: '{service_name="$${__span.tags["service.name"]}"} | trace_id="$${__trace.traceId}"'
```

The `$$` is there because Grafana provisioning treats a single `$` as an environment variable. The trade-off of OTLP logs: if a process crashes hard, its last lines may never be exported. In Kubernetes I would switch to the `filelog` receiver for exactly that reason.

### Burn-rate alerts with a traffic guard

A fixed "error rate > 5%" threshold either pages on short blips or misses slow leaks. The availability alerts use the multi-window, multi-burn-rate approach from the Google SRE workbook:

```yaml
# prometheus/rules/shop.rules.yml
      - alert: ShopErrorBudgetBurnFast
        expr: |
          job:http_server_error_ratio:rate1h > (14.4 * 0.01)
          and job:http_server_error_ratio:rate5m > (14.4 * 0.01)
          and job:http_server_requests:rate5m > 0.05
        for: 2m
```

The long window shows the burn is real. The short window makes the alert resolve soon after the burn stops. The last line is my addition: a minimum request rate, so one failed request in a quiet minute does not wake anyone up. The slow-burn alert does the same at 6× over 6h/30m and opens a ticket instead of paging.

### The pipeline alerts on itself

If the Collector dies, every application alert goes quiet, and quiet looks exactly like healthy. So the pipeline has its own rules, scraped from the Collector's `:8888` metrics endpoint:

```yaml
# prometheus/rules/pipeline.rules.yml
      - alert: OtelCollectorDown
        expr: up{job="otel-collector"} == 0 or absent(up{job="otel-collector"})
```

The `absent()` half catches the case where someone deletes the scrape job, which would otherwise make `up == 0` never match. `OtelCollectorExportFailures` and `OtelCollectorRefusingData` catch partial data loss, for example `memory_limiter` applying back-pressure.

## How I tested it

I ran the local checks again while writing this post.

| Layer | What | Where it runs | Count |
|-------|------|---------------|-------|
| Service unit tests | pytest against the FastAPI apps. Postgres is swapped for an in-memory store, `payments` for an `httpx.MockTransport`, and Redis for `fakeredis`. In-memory OTel exporters check the custom spans, span status and metric counts. | CI (`lint + unit tests`) and `make test` | 52 tests (faults 20, orders 16, payments 11, logs 5) |
| Config tests | Every alert has a severity, a summary and a runbook that exists. Dashboards only use provisioned datasource UIDs. Generated dashboards match the generator. Images are pinned, ports bind to 127.0.0.1, and the Collector keeps errors and slow traces. | CI and `make test` | 19 tests |
| Alert rules | `promtool test rules`, with cases for firing, not firing, and pending vs. firing timing | CI (`promtool + config validation`) and `make test-rules` | 13 test groups, 17 evaluation points, both files pass |
| Collector and backends | `otelcol-contrib validate`, `loki -verify-config`, `tempo -config.verify`, `docker compose config` | CI | - |
| Lint | ruff lint and format check, plus `build_dashboards.py --check` | CI | - |
| End to end | `scripts/smoke_test.py` against the running stack, then a 20 s k6 run with 3 VUs | CI (`end-to-end smoke test`) and `make e2e` | - |

`python -m pytest` gives `71 passed` locally. The promtool tests run through `docker compose run`, using the same pinned Prometheus image the stack runs, so a check cannot pass on one version while another version runs.

The smoke test is the piece I care about most. It turns `payments` errors to 100%, sends 5 orders that must come back as 502, sets the fault back to 0, and sends 30 healthy orders. Then it checks, through each backend's HTTP API:

1. Prometheus has the RED, custom and pool metrics for both services, exemplars on the latency histogram, the series every generated dashboard panel queries, and the alert rules loaded.
2. Tempo has an `orders` error trace from this run that also contains `payments` spans. It uses a structural TraceQL query: `{ resource.service.name = "orders" && status = error } && { resource.service.name = "payments" }`.
3. Loki has log lines with that exact `trace_id`.
4. Grafana's three provisioned datasources pass their health checks, and both dashboards exist.

It uses only the Python standard library, so it runs on a bare CI runner.

## What broke along the way

These all come from the commit history and the CI runs.

- **Slow hosts broke startup.** On a heavily loaded Docker Desktop VM, Postgres init and the in-container Python healthcheck took longer than the old limits, and `orders` took more than 10 s to answer. The healthchecks now have start periods and a 10 s timeout, and the smoke test's HTTP timeout is configurable. The same commit switched the Tempo check to the structural TraceQL query, so it picks an error trace from this run that spans both services. It also strips uvicorn's ANSI-colored `color_message` duplicate from the logs and the OTLP attributes.
- **Empty panels were passing.** A dashboard panel that queries a metric that does not exist just shows "No data", and nothing fails. So I made the smoke test check every series the generated dashboards depend on.
- **That check found a real bug straight away.** The next CI run failed with `timed out after 180s waiting for: dashboard series otelcol_receiver_accepted_spans_total exists`. Collector 0.167 exposes its own counters *without* the `_total` suffix (`otelcol_receiver_accepted_spans`, `otelcol_exporter_sent_spans`, ...). The dashboards were querying names that did not exist. I fixed the dashboards, the runbook and the promtool tests to use the real names. The pipeline alerts now match both forms with a regex like `otelcol_exporter_send_failed_(spans|metric_points|log_records)(_total)?`, so an upgrade that brings the suffix back does not silently disable them.

Unit tests would never have caught that last one, because every name was consistent with every other name. It was just wrong about the outside world.

## Limitations and what I'd do next

These match the README's list:

- **Single Collector.** Tail sampling needs every span of a trace on the same Collector. Scaling out needs a first tier running the `loadbalancing` exporter, routed by trace ID. I wrote that into the runbook but did not build it.
- **No Alertmanager.** Prometheus evaluates the rules and you can see the alerts in Prometheus and Grafana, but nothing sends notifications.
- **Filesystem storage** for Loki, Tempo and Prometheus, with 72h/3d retention. Fine for a laptop or CI, not for anything long-lived.
- **No auth or TLS** inside the compose network. Everything is published on 127.0.0.1 only.
- **No Kubernetes manifests.** I didn't want to ship Helm values I hadn't tested.
- **Demo-sized, Python-only services.** Risk scoring is a hash, and the schema is created at startup, not by migrations.
- **No performance numbers.** The k6 thresholds (p95 < 500 ms, < 1% failures with no faults) are pass/fail checks, not benchmarks.

If I picked one next step, it would be the two-tier Collector with the `loadbalancing` exporter, because that is the first thing that breaks when this design meets real traffic.

## Try it yourself

You need Docker with Compose v2, with about 4 GB of memory for Docker.

```bash
git clone https://github.com/Aleem8088/otel-observability-stack.git
cd otel-observability-stack
docker compose up -d --build --wait
docker compose --profile load up k6               # 10 VUs for 10 minutes
```

In another terminal, make `payments` slow on purpose:

```bash
curl -X PUT localhost:8081/admin/faults -H 'content-type: application/json' \
  -d '{"error_rate":0,"latency_ms":800,"latency_rate":0.5}'
```

Open Grafana at http://localhost:3000, go to **Shop / Overview**, click an exemplar dot on the latency panel, then "Logs for this span". Clean up with `docker compose --profile load down -v`.

## Glossary

- **OpenTelemetry (OTel):** a vendor-neutral standard and set of SDKs for producing traces, metrics and logs.
- **OTLP:** the OpenTelemetry Protocol, the wire format the SDKs and the Collector use to send telemetry (over gRPC on 4317 or HTTP on 4318).
- **Collector:** a standalone process that receives telemetry, processes it (limit, enrich, sample, batch) and exports it to backends.
- **Span / trace:** a span is one timed operation, like an HTTP call or a DB query. A trace is the tree of spans for one request, joined by a shared `trace_id`.
- **W3C `traceparent`:** the HTTP header that carries the trace ID and parent span ID from one service to the next.
- **Tail sampling:** deciding whether to keep a trace *after* seeing all of it, so you can keep errors and slow requests. Head sampling decides at the start, before anything is known.
- **Exemplar:** a sample data point attached to a metric (here, a latency histogram bucket) that carries the `trace_id` of one request that produced it.
- **Structured metadata (Loki):** per-line key/value data stored next to a log line without being an indexed label, so high-cardinality values like `trace_id` do not create new streams.
- **Error budget / burn rate:** with a 99% availability SLO, the budget is the 1% of requests allowed to fail. Burn rate is how fast you are spending it. 14.4× means a 30-day budget would be gone in about 2 days.
- **RED metrics:** Rate, Errors and Duration, the three basic health numbers for a request-serving service.
