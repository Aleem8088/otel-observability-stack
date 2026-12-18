"""Generate the Grafana dashboards in grafana/dashboards/ from code.

Hand-editing dashboard JSON does not hold up: panel IDs collide, datasource
references drift, and reviews turn into 2,000-line diffs. These dashboards
are built from a few small helpers. The generated JSON is committed so
Grafana can provision it straight from disk, and tests/test_dashboards.py
fails if the committed files and this script disagree.

    python scripts/build_dashboards.py          # regenerate
    python scripts/build_dashboards.py --check  # exit 1 if out of date
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent.parent / "grafana" / "dashboards"

PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}
TEMPO = {"type": "tempo", "uid": "tempo"}

HTTP_COUNT = "http_server_request_duration_seconds_count"
HTTP_BUCKET = "http_server_request_duration_seconds_bucket"
CLIENT_BUCKET = "http_client_request_duration_seconds_bucket"
CLIENT_COUNT = "http_client_request_duration_seconds_count"
RI = "$__rate_interval"


class Layout:
    """Places panels on Grafana's 24-column grid, left to right, top to bottom."""

    def __init__(self) -> None:
        self.x = 0
        self.y = 0
        self.row_h = 0
        self.next_id = 1

    def place(self, panel: dict, w: int, h: int) -> dict:
        if self.x + w > 24:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        panel["id"] = self.next_id
        panel["gridPos"] = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.next_id += 1
        self.x += w
        self.row_h = max(self.row_h, h)
        return panel

    def row(self, title: str) -> dict:
        if self.x:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        panel = {"type": "row", "title": title, "collapsed": False, "panels": []}
        placed = self.place(panel, 24, 1)
        self.x, self.y, self.row_h = 0, self.y + 1, 0
        return placed


def prom_target(expr: str, legend: str = "", ref: str = "A", exemplar: bool = False) -> dict:
    return {
        "datasource": PROM,
        "refId": ref,
        "expr": expr,
        "legendFormat": legend or "__auto",
        "range": True,
        "exemplar": exemplar,
    }


def timeseries(title: str, targets: list[dict], unit: str, description: str = "", **custom) -> dict:
    return {
        "type": "timeseries",
        "title": title,
        "description": description,
        "datasource": PROM,
        "targets": targets,
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "min": 0,
                "custom": {"drawStyle": "line", "lineWidth": 1, "fillOpacity": 10, "showPoints": "never", **custom},
            },
            "overrides": [],
        },
        "options": {
            "legend": {"displayMode": "table", "placement": "bottom", "calcs": ["lastNotNull", "max"]},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }


def stat(title: str, expr: str, unit: str, thresholds: list[tuple[float | None, str]], description: str = "") -> dict:
    return {
        "type": "stat",
        "title": title,
        "description": description,
        "datasource": PROM,
        "targets": [prom_target(expr, ref="A") | {"instant": True, "range": False}],
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "thresholds": {
                    "mode": "absolute",
                    "steps": [{"value": value, "color": color} for value, color in thresholds],
                },
            },
            "overrides": [],
        },
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "colorMode": "background",
            "graphMode": "area",
            "textMode": "value",
        },
    }


def logs(title: str, expr: str) -> dict:
    return {
        "type": "logs",
        "title": title,
        "datasource": LOKI,
        "targets": [{"datasource": LOKI, "refId": "A", "expr": expr, "queryType": "range"}],
        "options": {
            "showTime": True,
            "wrapLogMessage": True,
            "sortOrder": "Descending",
            "enableLogDetails": True,
            "prettifyLogMessage": False,
            "dedupStrategy": "none",
        },
    }


def traces_table(title: str, traceql: str) -> dict:
    return {
        "type": "table",
        "title": title,
        "datasource": TEMPO,
        "targets": [{"datasource": TEMPO, "refId": "A", "queryType": "traceql", "query": traceql, "limit": 20}],
        "options": {"showHeader": True},
    }


def dashboard(uid: str, title: str, description: str, panels: list[dict], variables: list[dict]) -> dict:
    return {
        "uid": uid,
        "title": title,
        "description": description,
        "tags": ["shop", "otel", "generated"],
        "timezone": "browser",
        "editable": False,
        "graphTooltip": 1,
        "refresh": "10s",
        "time": {"from": "now-30m", "to": "now"},
        "schemaVersion": 39,
        "version": 1,
        "links": [
            {"type": "dashboards", "tags": ["shop"], "asDropdown": False, "title": "Shop dashboards"},
        ],
        "templating": {"list": variables},
        "annotations": {"list": []},
        "panels": panels,
    }


def overview() -> dict:
    lay = Layout()
    error_ratio_by_job = (
        f'sum by (job) (rate({HTTP_COUNT}{{http_response_status_code=~"5.."}}[{RI}]))'
        f" / sum by (job) (rate({HTTP_COUNT}[{RI}]))"
    )
    panels = [
        lay.row("Golden signals, all services"),
        lay.place(
            stat(
                "Requests / s",
                f"sum(rate({HTTP_COUNT}[{RI}]))",
                "reqps",
                [(None, "blue")],
            ),
            6,
            4,
        ),
        lay.place(
            stat(
                "Error ratio (5xx)",
                f'(sum(rate({HTTP_COUNT}{{http_response_status_code=~"5.."}}[{RI}])) or vector(0))'
                f" / sum(rate({HTTP_COUNT}[{RI}]))",
                "percentunit",
                [(None, "green"), (0.01, "orange"), (0.05, "red")],
                "SLO is 99% non-5xx; orange means the 1% budget is being spent faster than allowed.",
            ),
            6,
            4,
        ),
        lay.place(
            stat(
                "p95 latency",
                f"histogram_quantile(0.95, sum by (le) (rate({HTTP_BUCKET}[{RI}])))",
                "s",
                [(None, "green"), (0.25, "orange"), (0.5, "red")],
                "Latency SLO is p95 < 500 ms.",
            ),
            6,
            4,
        ),
        lay.place(
            stat(
                "Firing alerts",
                'count(ALERTS{alertstate="firing"}) or vector(0)',
                "none",
                [(None, "green"), (1, "red")],
                "Alerts evaluated by Prometheus from prometheus/rules/.",
            ),
            6,
            4,
        ),
        lay.place(
            timeseries(
                "Request rate by service",
                [prom_target(f"sum by (job) (rate({HTTP_COUNT}[{RI}]))", "{{job}}")],
                "reqps",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "Error ratio by service",
                [prom_target(error_ratio_by_job, "{{job}}")],
                "percentunit",
                "5xx responses / all responses.",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "p95 latency by service (with exemplars)",
                [
                    prom_target(
                        f"histogram_quantile(0.95, sum by (job, le) (rate({HTTP_BUCKET}[{RI}])))",
                        "{{job}}",
                        exemplar=True,
                    )
                ],
                "s",
                "Dots are exemplars: individual requests with a trace_id. Click one to open the trace in Tempo. "
                "Traces of fast, successful requests may have been dropped by tail sampling.",
            ),
            8,
            8,
        ),
        lay.row("Business and dependencies"),
        lay.place(
            timeseries(
                "Orders by outcome",
                [prom_target(f"sum by (outcome) (rate(shop_orders_total[{RI}]))", "{{outcome}}")],
                "ops",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "Payments by result",
                [prom_target(f"sum by (result) (rate(shop_payments_total[{RI}]))", "{{result}}")],
                "ops",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "orders -> payments p95 (client side)",
                [
                    prom_target(
                        f'histogram_quantile(0.95, sum by (le) (rate({CLIENT_BUCKET}{{job="orders"}}[{RI}])))',
                        "p95",
                        exemplar=True,
                    )
                ],
                "s",
                "Measured by the httpx instrumentation in orders, so it includes network and queueing time.",
            ),
            8,
            8,
        ),
        lay.row("Telemetry pipeline"),
        lay.place(
            timeseries(
                "Collector accepted items / s",
                [
                    prom_target(f"sum(rate(otelcol_receiver_accepted_spans_total[{RI}]))", "spans", "A"),
                    prom_target(
                        f"sum(rate(otelcol_receiver_accepted_metric_points_total[{RI}]))", "metric points", "B"
                    ),
                    prom_target(f"sum(rate(otelcol_receiver_accepted_log_records_total[{RI}]))", "log records", "C"),
                ],
                "short",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "Spans kept vs. received (tail sampling)",
                [
                    prom_target(f"sum(rate(otelcol_receiver_accepted_spans_total[{RI}]))", "received", "A"),
                    prom_target(
                        f'sum(rate(otelcol_exporter_sent_spans_total{{exporter="otlp/tempo"}}[{RI}]))',
                        "sent to Tempo",
                        "B",
                    ),
                ],
                "short",
                "The gap is what tail sampling dropped: fast, successful traces outside the 10% baseline.",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "Export failures / refusals",
                [
                    prom_target(
                        f'sum by (exporter) (rate({{__name__=~"otelcol_exporter_send_failed_.*_total"}}[{RI}]))',
                        "failed: {{exporter}}",
                        "A",
                    ),
                    prom_target(
                        f'sum by (receiver) (rate({{__name__=~"otelcol_receiver_refused_.*_total"}}[{RI}]))',
                        "refused: {{receiver}}",
                        "B",
                    ),
                ],
                "short",
            ),
            8,
            8,
        ),
        lay.row("Recent warnings and errors"),
        lay.place(
            logs(
                "Warnings and errors (click a line, then trace_id, to open the trace)",
                '{service_name=~"orders|payments"} | severity_text=~"WARN.*|ERROR|CRITICAL"',
            ),
            24,
            10,
        ),
    ]
    return dashboard(
        "shop-overview",
        "Shop / Overview",
        "All services at a glance: RED metrics with exemplars, business outcomes, "
        "and the health of the telemetry pipeline.",
        panels,
        [],
    )


def service_red() -> dict:
    lay = Layout()
    sel = 'job="$service"'
    service_var = {
        "name": "service",
        "label": "Service",
        "type": "query",
        "datasource": PROM,
        "query": {"query": f"label_values({HTTP_COUNT}, job)", "refId": "service"},
        "definition": f"label_values({HTTP_COUNT}, job)",
        "refresh": 2,
        "sort": 1,
        "current": {"text": "orders", "value": "orders"},
        "includeAll": False,
        "multi": False,
    }
    panels = [
        lay.row("Rate / Errors / Duration"),
        lay.place(
            timeseries(
                "Request rate by route",
                [
                    prom_target(
                        f"sum by (http_request_method, http_route) (rate({HTTP_COUNT}{{{sel}}}[{RI}]))",
                        "{{http_request_method}} {{http_route}}",
                    )
                ],
                "reqps",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "Errors by route and status",
                [
                    prom_target(
                        "sum by (http_route, http_response_status_code) "
                        f'(rate({HTTP_COUNT}{{{sel}, http_response_status_code=~"5.."}}[{RI}]))',
                        "{{http_route}} {{http_response_status_code}}",
                    )
                ],
                "reqps",
                "Only 5xx. 402 (payment declined) and 404 are business outcomes, not server errors.",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "Latency p50 / p95 / p99 (with exemplars)",
                [
                    prom_target(
                        f"histogram_quantile({q}, sum by (le) (rate({HTTP_BUCKET}{{{sel}}}[{RI}])))",
                        f"p{int(q * 100)}",
                        ref,
                        exemplar=(ref == "B"),
                    )
                    for q, ref in ((0.5, "A"), (0.95, "B"), (0.99, "C"))
                ],
                "s",
                "Click an exemplar dot to open that request's trace.",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "Error ratio vs. SLO",
                [
                    prom_target(f"job:http_server_error_ratio:rate5m{{{sel}}}", "5m error ratio", "A"),
                    prom_target(f"job:http_server_error_ratio:rate1h{{{sel}}}", "1h error ratio", "B"),
                    prom_target("vector(0.144)", "fast-burn threshold (14.4x)", "C"),
                ],
                "percentunit",
                "Recording rules from prometheus/rules/shop.rules.yml. "
                "The fast-burn alert needs both lines above the threshold.",
            ),
            12,
            8,
        ),
        lay.place(
            timeseries(
                "In-flight requests",
                [prom_target(f"sum(http_server_active_requests{{{sel}}})", "active")],
                "short",
            ),
            12,
            8,
        ),
        lay.row("Dependencies and saturation"),
        lay.place(
            timeseries(
                "Outbound HTTP p95 by peer",
                [
                    prom_target(
                        f"histogram_quantile(0.95, sum by (le, server_address) (rate({CLIENT_BUCKET}{{{sel}}}[{RI}])))",
                        "{{server_address}}",
                        exemplar=True,
                    )
                ],
                "s",
                "Empty for services that make no outbound HTTP calls.",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "Outbound HTTP by status",
                [
                    prom_target(
                        f"sum by (server_address, http_response_status_code) (rate({CLIENT_COUNT}{{{sel}}}[{RI}]))",
                        "{{server_address}} {{http_response_status_code}}",
                    )
                ],
                "reqps",
            ),
            8,
            8,
        ),
        lay.place(
            timeseries(
                "DB connection pool",
                [
                    prom_target(f"sum by (state) (shop_db_pool_connections{{{sel}}})", "{{state}}", "A"),
                    prom_target(f"max(shop_db_pool_max{{{sel}}})", "max", "B"),
                    prom_target(f"sum(shop_db_pool_waiting{{{sel}}})", "waiting", "C"),
                ],
                "short",
                "orders only. Alert ShopDbPoolSaturated fires above 80% in_use/max for 5m.",
            ),
            8,
            8,
        ),
        lay.row("Business"),
        lay.place(
            timeseries(
                "Orders by outcome",
                [prom_target(f"sum by (outcome) (rate(shop_orders_total{{{sel}}}[{RI}]))", "{{outcome}}")],
                "ops",
            ),
            12,
            7,
        ),
        lay.place(
            timeseries(
                "Payments by result",
                [prom_target(f"sum by (result) (rate(shop_payments_total{{{sel}}}[{RI}]))", "{{result}}")],
                "ops",
            ),
            12,
            7,
        ),
        lay.row("Traces and logs"),
        lay.place(
            traces_table(
                "Recent error traces",
                '{ resource.service.name = "$service" && status = error }',
            ),
            12,
            10,
        ),
        lay.place(
            traces_table(
                "Recent slow traces (> 500 ms)",
                '{ resource.service.name = "$service" && kind = server && duration > 500ms }',
            ),
            12,
            10,
        ),
        lay.place(logs("Logs", '{service_name="$service"}'), 24, 10),
    ]
    return dashboard(
        "shop-service-red",
        "Shop / Service RED",
        "Rate, errors and duration for one service, plus its dependencies, saturation, traces and logs.",
        panels,
        [service_var],
    )


DASHBOARDS = {"shop-overview.json": overview, "shop-service-red.json": service_red}


def render() -> dict[str, str]:
    return {name: json.dumps(build(), indent=2, sort_keys=True) + "\n" for name, build in DASHBOARDS.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if committed dashboards are out of date")
    args = parser.parse_args()
    stale = []
    for name, content in render().items():
        path = OUT_DIR / name
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                stale.append(name)
        else:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
            print(f"wrote {path.relative_to(OUT_DIR.parent.parent)}")
    if stale:
        print(f"out of date: {', '.join(stale)}; run: python scripts/build_dashboards.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
