from __future__ import annotations

import pytest
from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient

from shop.faults import FaultConfig, FaultInjector
from shop.payments.app import RISK_THRESHOLD, create_app, risk_score

PAYMENT = {"order_id": "o-1", "customer_id": "c-1", "amount_cents": 2500}


async def no_delay() -> None:
    return None


def low_risk_customer(amount_cents: int) -> str:
    """Find a customer id whose deterministic risk score passes."""
    for i in range(1000):
        if risk_score(f"c-{i}", amount_cents) < RISK_THRESHOLD:
            return f"c-{i}"
    raise AssertionError("no low-risk customer found")


def high_risk_customer(amount_cents: int) -> str:
    for i in range(10_000):
        if risk_score(f"c-{i}", amount_cents) >= RISK_THRESHOLD:
            return f"c-{i}"
    raise AssertionError("no high-risk customer found")


@pytest.fixture
def client():
    app = create_app(FakeAsyncRedis(), max_amount_cents=10_000, processor_delay=no_delay)
    with TestClient(app) as c:
        yield c


def pay(client: TestClient, payload: dict, key: str = "k-1"):
    return client.post("/payments", json=payload, headers={"Idempotency-Key": key})


def test_low_risk_payment_is_authorized(client) -> None:
    resp = pay(client, {**PAYMENT, "customer_id": low_risk_customer(2500)})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "authorized"
    assert body["payment_id"].startswith("pay_")


def test_amount_over_limit_is_declined(client) -> None:
    resp = pay(client, {**PAYMENT, "amount_cents": 10_001})
    assert resp.status_code == 402
    assert resp.json() == {"status": "declined", "reason": "amount_over_limit"}


def test_high_risk_payment_is_declined(client) -> None:
    resp = pay(client, {**PAYMENT, "customer_id": high_risk_customer(2500)})
    assert resp.status_code == 402
    assert resp.json()["reason"] == "risk"


def test_same_idempotency_key_returns_the_same_result(client, metric_snapshot) -> None:
    payload = {**PAYMENT, "customer_id": low_risk_customer(2500)}
    before = metric_snapshot.counter_value("shop.payments", {"result": "duplicate"})
    first = pay(client, payload, key="order-7")
    second = pay(client, payload, key="order-7")
    assert first.json() == second.json()
    assert metric_snapshot.counter_value("shop.payments", {"result": "duplicate"}) == before + 1


def test_different_keys_get_different_payments(client) -> None:
    payload = {**PAYMENT, "customer_id": low_risk_customer(2500)}
    assert pay(client, payload, key="a").json()["payment_id"] != pay(client, payload, key="b").json()["payment_id"]


def test_missing_idempotency_key_is_rejected(client) -> None:
    assert client.post("/payments", json=PAYMENT).status_code == 422


def test_custom_spans_are_recorded(client, spans) -> None:
    pay(client, {**PAYMENT, "amount_cents": 10_001})
    by_name = {s.name: s for s in spans.get_finished_spans()}
    assert by_name["payments.risk_check"].attributes["shop.payment.over_limit"] is True
    assert by_name["payments.authorize"].attributes["shop.payment.result"] == "declined"


def test_risk_score_is_deterministic_and_bounded() -> None:
    scores = [risk_score(f"c-{i}", 100) for i in range(500)]
    assert scores == [risk_score(f"c-{i}", 100) for i in range(500)]
    assert all(0.0 <= s < 1.0 for s in scores)
    # Roughly 3% of customers should land above the threshold.
    declined = sum(s >= RISK_THRESHOLD for s in scores) / len(scores)
    assert 0.0 < declined < 0.1


def test_injected_fault_returns_503() -> None:
    faults = FaultInjector(FaultConfig(error_rate=1.0))
    app = create_app(FakeAsyncRedis(), faults, processor_delay=no_delay)
    with TestClient(app) as c:
        assert pay(c, PAYMENT).status_code == 503


def test_readiness_reflects_redis(client) -> None:
    assert client.get("/readyz").json() == {"status": "ready"}


def test_readiness_fails_when_redis_is_down() -> None:
    app = create_app(FakeAsyncRedis(connected=False), processor_delay=no_delay)
    with TestClient(app) as c:
        assert c.get("/readyz").status_code == 503
        assert c.get("/healthz").status_code == 200
