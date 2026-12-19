from __future__ import annotations

import json
import logging

from opentelemetry import trace

from shop.logs import JsonFormatter


def _record(msg: str = "hello", **extra) -> logging.LogRecord:
    record = logging.makeLogRecord({"name": "shop.test", "levelname": "INFO", "levelno": 20, "msg": msg})
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_log_line_is_json_without_trace_context_outside_a_span() -> None:
    line = json.loads(JsonFormatter("orders").format(_record()))
    assert line["message"] == "hello"
    assert line["service"] == "orders"
    assert line["level"] == "INFO"
    assert "trace_id" not in line
    assert "span_id" not in line


def test_log_line_carries_active_trace_and_span_ids() -> None:
    with trace.get_tracer("test").start_as_current_span("op") as span:
        ctx = span.get_span_context()
        line = json.loads(JsonFormatter("orders").format(_record()))
    assert line["trace_id"] == format(ctx.trace_id, "032x")
    assert line["span_id"] == format(ctx.span_id, "016x")
    assert len(line["trace_id"]) == 32


def test_extra_fields_are_included_and_otel_internal_fields_are_not() -> None:
    record = _record(order_id="o-1", total_cents=1999, otelTraceID="ignored")
    line = json.loads(JsonFormatter("orders").format(record))
    assert line["order_id"] == "o-1"
    assert line["total_cents"] == 1999
    assert "otelTraceID" not in line


def test_exception_is_rendered() -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        import sys

        record = _record(exc_info=sys.exc_info())
    line = json.loads(JsonFormatter("orders").format(record))
    assert "RuntimeError: boom" in line["exception"]


def test_uvicorn_color_message_is_stripped() -> None:
    from shop.logs import strip_color_message

    record = _record(color_message="\x1b[36mhello\x1b[0m")
    assert strip_color_message(record) is True
    assert "color_message" not in json.loads(JsonFormatter("orders").format(record))
