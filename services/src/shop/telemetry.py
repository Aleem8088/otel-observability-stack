"""OpenTelemetry bootstrap shared by the sample services.

Traces, metrics and logs all go over OTLP/HTTP to the collector. The
exporters read the standard OTEL_* environment variables
(OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_METRIC_EXPORT_INTERVAL, ...), so none of
that is hard-coded here.

Library instrumentation (FastAPI, httpx, psycopg, redis) gives the spans and
the HTTP RED metrics. The services add their own business spans and metrics
on top.
"""

from __future__ import annotations

import logging
import os
import socket
from dataclasses import dataclass

from fastapi import FastAPI
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.logs import set_logger_provider
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from shop import __version__
from shop.logs import configure_logging

# Health and admin endpoints would only add noise to the RED metrics and traces.
EXCLUDED_URLS = "healthz,readyz,admin/faults"


@dataclass
class Telemetry:
    tracer_provider: TracerProvider
    meter_provider: MeterProvider
    logger_provider: LoggerProvider

    def shutdown(self) -> None:
        # Flush in reverse order of importance: logs and metrics first so the
        # last spans' log lines are not lost.
        self.logger_provider.shutdown()
        self.meter_provider.shutdown()
        self.tracer_provider.shutdown()


def build_resource(service_name: str) -> Resource:
    # Resource.create() also merges OTEL_RESOURCE_ATTRIBUTES. Attributes set
    # here take precedence.
    return Resource.create(
        {
            "service.name": service_name,
            "service.version": __version__,
            "service.instance.id": socket.gethostname(),
        }
    )


def configure(service_name: str) -> Telemetry:
    """Install global tracer/meter/logger providers and library instrumentation."""
    resource = build_resource(service_name)

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tracer_provider)

    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
    )
    metrics.set_meter_provider(meter_provider)

    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(logger_provider)

    configure_logging(
        service_name,
        level=os.environ.get("LOG_LEVEL", "INFO"),
        extra_handlers=[LoggingHandler(level=logging.NOTSET, logger_provider=logger_provider)],
    )

    HTTPXClientInstrumentor().instrument()
    PsycopgInstrumentor().instrument(enable_commenter=False)
    RedisInstrumentor().instrument()
    return Telemetry(tracer_provider, meter_provider, logger_provider)


def instrument_app(app: FastAPI) -> None:
    FastAPIInstrumentor.instrument_app(app, excluded_urls=EXCLUDED_URLS)
