from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shop.faults import (
    FaultConfig,
    FaultInjector,
    InjectedFault,
    admin_enabled_from_env,
    admin_router,
)


class FixedRng:
    """Returns the given values in order, for predictable fault decisions."""

    def __init__(self, *values: float) -> None:
        self._values = list(values)

    def __call__(self) -> float:
        return self._values.pop(0)


class RecordingSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def test_config_from_env_defaults_to_no_faults() -> None:
    assert FaultConfig.from_env({}) == FaultConfig(0.0, 0, 0.0)


def test_config_from_env_parses_values() -> None:
    env = {"FAULT_ERROR_RATE": "0.25", "FAULT_LATENCY_MS": "300", "FAULT_LATENCY_RATE": "0.5"}
    assert FaultConfig.from_env(env) == FaultConfig(error_rate=0.25, latency_ms=300, latency_rate=0.5)


@pytest.mark.parametrize(
    "kwargs",
    [{"error_rate": 1.5}, {"error_rate": -0.1}, {"latency_rate": 2}, {"latency_ms": -1}, {"latency_ms": 10**6}],
)
def test_config_rejects_out_of_range_values(kwargs: dict) -> None:
    with pytest.raises(ValueError, match="must be between"):
        FaultConfig(**kwargs)


def test_no_faults_means_no_sleep_and_no_error() -> None:
    sleep = RecordingSleep()
    injector = FaultInjector(FaultConfig(), rng=FixedRng(), sleep=sleep)
    asyncio.run(injector.maybe_inject())
    assert sleep.calls == []


def test_error_injected_when_rng_below_rate() -> None:
    injector = FaultInjector(FaultConfig(error_rate=0.5), rng=FixedRng(0.49))
    with pytest.raises(InjectedFault):
        asyncio.run(injector.maybe_inject())


def test_no_error_when_rng_at_or_above_rate() -> None:
    injector = FaultInjector(FaultConfig(error_rate=0.5), rng=FixedRng(0.5))
    asyncio.run(injector.maybe_inject())


def test_latency_injected_before_error_decision() -> None:
    sleep = RecordingSleep()
    cfg = FaultConfig(error_rate=1.0, latency_ms=250, latency_rate=1.0)
    injector = FaultInjector(cfg, rng=FixedRng(0.0, 0.0), sleep=sleep)
    with pytest.raises(InjectedFault):
        asyncio.run(injector.maybe_inject())
    assert sleep.calls == [0.25]


def test_injected_fault_is_recorded_on_the_current_span(spans) -> None:
    from opentelemetry import trace

    injector = FaultInjector(FaultConfig(error_rate=1.0), rng=FixedRng(0.0))

    async def run() -> None:
        with trace.get_tracer("test").start_as_current_span("request"), pytest.raises(InjectedFault):
            await injector.maybe_inject()

    asyncio.run(run())
    (span,) = spans.get_finished_spans()
    assert [e.name for e in span.events] == ["fault.error"]


def _admin_app(enabled: bool) -> tuple[FastAPI, FaultInjector]:
    injector = FaultInjector()
    app = FastAPI()
    app.include_router(admin_router(injector, enabled=enabled))
    return app, injector


def test_admin_endpoint_updates_config() -> None:
    app, injector = _admin_app(enabled=True)
    client = TestClient(app)
    resp = client.put("/admin/faults", json={"error_rate": 0.3, "latency_ms": 100, "latency_rate": 0.1})
    assert resp.status_code == 200
    assert injector.config == FaultConfig(error_rate=0.3, latency_ms=100, latency_rate=0.1)
    assert client.get("/admin/faults").json() == {"error_rate": 0.3, "latency_ms": 100, "latency_rate": 0.1}


def test_admin_endpoint_validates_input() -> None:
    app, injector = _admin_app(enabled=True)
    resp = TestClient(app).put("/admin/faults", json={"error_rate": 3})
    assert resp.status_code == 422
    assert injector.config == FaultConfig()


def test_admin_endpoint_hidden_when_disabled() -> None:
    app, injector = _admin_app(enabled=False)
    client = TestClient(app)
    assert client.get("/admin/faults").status_code == 404
    assert client.put("/admin/faults", json={"error_rate": 1}).status_code == 404
    assert injector.config == FaultConfig()


@pytest.mark.parametrize(
    ("value", "expected"), [("true", True), ("1", True), ("YES", True), ("false", False), ("", False)]
)
def test_admin_enabled_from_env(value: str, expected: bool) -> None:
    assert admin_enabled_from_env({"FAULT_ADMIN_ENABLED": value}) is expected
