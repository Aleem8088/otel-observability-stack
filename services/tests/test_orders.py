from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.trace import StatusCode

from shop.faults import FaultConfig, FaultInjector
from shop.orders.app import create_app
from shop.orders.store import InMemoryOrderStore, OrderStatus

ORDER = {"customer_id": "c-42", "sku": "sku-1", "quantity": 2, "unit_price_cents": 1500}


class FakePayments:
    """Stands in for the payments service via httpx.MockTransport."""

    def __init__(self, responder: Callable[[httpx.Request], httpx.Response]) -> None:
        self.responder = responder
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responder(request)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler), base_url="http://payments")


def authorized(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"status": "authorized", "payment_id": "pay_123"})


def declined(_: httpx.Request) -> httpx.Response:
    return httpx.Response(402, json={"status": "declined", "reason": "risk"})


def unavailable(_: httpx.Request) -> httpx.Response:
    return httpx.Response(503, json={"detail": "injected fault"})


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.fixture
def store() -> InMemoryOrderStore:
    return InMemoryOrderStore()


def make_client(store: InMemoryOrderStore, payments: FakePayments, faults: FaultInjector | None = None) -> TestClient:
    return TestClient(create_app(store, payments.client(), faults))


def test_paid_order_returns_201_and_is_persisted(store) -> None:
    payments = FakePayments(authorized)
    with make_client(store, payments) as client:
        resp = client.post("/orders", json=ORDER)
        assert resp.status_code == 201
        body = resp.json()
        assert body["status"] == "paid"
        assert body["total_cents"] == 3000
        assert body["payment_id"] == "pay_123"
        assert client.get(f"/orders/{body['id']}").json() == body


def test_charge_request_uses_order_id_as_idempotency_key(store) -> None:
    payments = FakePayments(authorized)
    with make_client(store, payments) as client:
        order_id = client.post("/orders", json=ORDER).json()["id"]
    (req,) = payments.requests
    assert req.headers["Idempotency-Key"] == order_id
    assert json.loads(req.content) == {"order_id": order_id, "customer_id": "c-42", "amount_cents": 3000}


def test_declined_payment_returns_402(store) -> None:
    with make_client(store, FakePayments(declined)) as client:
        resp = client.post("/orders", json=ORDER)
    assert resp.status_code == 402
    assert resp.json()["status"] == OrderStatus.DECLINED


@pytest.mark.parametrize("responder", [unavailable, unreachable])
def test_payment_failure_returns_502_and_marks_order_failed(store, spans, responder) -> None:
    with make_client(store, FakePayments(responder)) as client:
        resp = client.post("/orders", json=ORDER)
    assert resp.status_code == 502
    order = resp.json()["order"]
    assert order["status"] == OrderStatus.PAYMENT_FAILED

    checkout = next(s for s in spans.get_finished_spans() if s.name == "orders.checkout")
    assert checkout.status.status_code is StatusCode.ERROR
    assert checkout.attributes["shop.order.id"] == order["id"]
    assert any(e.name == "exception" for e in checkout.events)


def test_checkout_span_has_business_attributes(store, spans) -> None:
    with make_client(store, FakePayments(authorized)) as client:
        order_id = client.post("/orders", json=ORDER).json()["id"]
    checkout = next(s for s in spans.get_finished_spans() if s.name == "orders.checkout")
    assert checkout.attributes["shop.order.id"] == order_id
    assert checkout.attributes["shop.order.total_cents"] == 3000
    assert checkout.attributes["shop.order.status"] == "paid"


def test_orders_counter_counts_outcomes(store, metric_snapshot) -> None:
    before = metric_snapshot.counter_value("shop.orders", {"outcome": "declined"})
    with make_client(store, FakePayments(declined)) as client:
        client.post("/orders", json=ORDER)
        client.post("/orders", json=ORDER)
    assert metric_snapshot.counter_value("shop.orders", {"outcome": "declined"}) == before + 2


@pytest.mark.parametrize(
    "payload",
    [
        {**ORDER, "quantity": 0},
        {**ORDER, "quantity": 101},
        {**ORDER, "unit_price_cents": -1},
        {**ORDER, "customer_id": ""},
        {"sku": "x"},
    ],
)
def test_invalid_orders_are_rejected_before_payment(store, payload) -> None:
    payments = FakePayments(authorized)
    with make_client(store, payments) as client:
        assert client.post("/orders", json=payload).status_code == 422
    assert payments.requests == []


def test_unknown_order_returns_404(store) -> None:
    with make_client(store, FakePayments(authorized)) as client:
        assert client.get("/orders/does-not-exist").status_code == 404


def test_injected_fault_returns_503_without_calling_payments(store) -> None:
    payments = FakePayments(authorized)
    faults = FaultInjector(FaultConfig(error_rate=1.0))
    with make_client(store, payments, faults) as client:
        assert client.post("/orders", json=ORDER).status_code == 503
    assert payments.requests == []


def test_health_and_readiness(store) -> None:
    with make_client(store, FakePayments(authorized)) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/readyz").json() == {"status": "ready"}


def test_readiness_fails_when_store_is_down(store) -> None:
    async def broken_ping() -> None:
        raise ConnectionError("db down")

    store.ping = broken_ping
    with make_client(store, FakePayments(authorized)) as client:
        assert client.get("/readyz").status_code == 503
