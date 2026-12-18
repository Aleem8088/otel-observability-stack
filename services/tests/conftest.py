"""Test-wide OpenTelemetry setup.

Global providers can only be set once per process, so we install SDK
providers with in-memory exporters for the whole session. Module-level
tracers and meters in the app code are API proxies; they bind to these
providers the first time they are used.
"""

from __future__ import annotations

import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

_SPAN_EXPORTER = InMemorySpanExporter()
_METRIC_READER = InMemoryMetricReader()

_tp = TracerProvider()
_tp.add_span_processor(SimpleSpanProcessor(_SPAN_EXPORTER))
trace.set_tracer_provider(_tp)
metrics.set_meter_provider(MeterProvider(metric_readers=[_METRIC_READER]))


@pytest.fixture
def spans() -> InMemorySpanExporter:
    _SPAN_EXPORTER.clear()
    return _SPAN_EXPORTER


class MetricSnapshot:
    """Helper to read the cumulative value of a counter data point."""

    def __init__(self, reader: InMemoryMetricReader) -> None:
        self._reader = reader

    def counter_value(self, name: str, attributes: dict[str, str]) -> float:
        data = self._reader.get_metrics_data()
        if data is None:
            return 0
        for rm in data.resource_metrics:
            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    if metric.name != name:
                        continue
                    for point in metric.data.data_points:
                        if dict(point.attributes) == attributes:
                            return point.value
        return 0


@pytest.fixture
def metric_snapshot() -> MetricSnapshot:
    return MetricSnapshot(_METRIC_READER)
