"""Structured JSON logging that carries the active trace context.

Every log line written to stdout is a single JSON object containing
``trace_id`` and ``span_id`` whenever a span is active. That makes
``docker compose logs`` output greppable by trace ID even without Loki.
The same records are also exported over OTLP by the OpenTelemetry
LoggingHandler (see telemetry.py). Loki then stores trace_id and span_id as
structured metadata.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace

# Attributes every LogRecord has. Anything else was passed via ``extra=``
# and is copied into the JSON output.
_RESERVED = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}
# Keys the OTel LoggingHandler may add to the record (we print our own), and
# uvicorn's ANSI-colored duplicate of the message.
_SKIP = {"otelSpanID", "otelTraceID", "otelTraceSampled", "otelServiceName", "color_message"}


class JsonFormatter(logging.Formatter):
    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self.service_name,
            "logger": record.name,
            "message": record.getMessage(),
        }
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            payload["trace_id"] = format(ctx.trace_id, "032x")
            payload["span_id"] = format(ctx.span_id, "016x")
        for key, value in record.__dict__.items():
            if key not in _RESERVED and key not in _SKIP and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def strip_color_message(record: logging.LogRecord) -> bool:
    """Drop uvicorn's ANSI-colored copy of the message so it is not exported as a log attribute."""
    record.__dict__.pop("color_message", None)
    return True


def configure_logging(
    service_name: str, level: str = "INFO", extra_handlers: list[logging.Handler] | None = None
) -> None:
    """Replace the root handlers with a JSON stdout handler (plus any extras)."""
    stream = logging.StreamHandler()
    stream.setFormatter(JsonFormatter(service_name))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(stream)
    for handler in extra_handlers or []:
        root.addHandler(handler)
    for handler in root.handlers:
        handler.addFilter(strip_color_message)
    root.setLevel(level.upper())
    # Each request already gets a span and a duration metric, so uvicorn's
    # access log adds nothing.
    logging.getLogger("uvicorn.access").disabled = True
