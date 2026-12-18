"""orders: accepts an order, stores it in Postgres, and charges it through payments.

POST /orders        create and pay for an order
GET  /orders/{id}   fetch an order
GET  /healthz       liveness (process is up)
GET  /readyz        readiness (Postgres reachable)
GET|PUT /admin/faults  fault injection knob (when FAULT_ADMIN_ENABLED=true)
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from opentelemetry import metrics, trace
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, Field

from shop.faults import FaultConfig, FaultInjector, InjectedFault, admin_enabled_from_env, admin_router
from shop.orders.store import Order, OrderStatus, OrderStore, PostgresOrderStore

log = logging.getLogger("shop.orders")
tracer = trace.get_tracer("shop.orders")
meter = metrics.get_meter("shop.orders")

orders_counter = meter.create_counter(
    "shop.orders",
    unit="{order}",
    description="Orders processed, by final outcome.",
)
order_value = meter.create_histogram(
    "shop.order.value",
    unit="{cent}",
    description="Order totals in cents.",
    explicit_bucket_boundaries_advisory=[500, 1_000, 2_500, 5_000, 10_000, 25_000, 50_000, 100_000],
)


@dataclass(frozen=True)
class Settings:
    database_url: str
    payments_url: str
    payments_timeout_s: float = 2.0

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            database_url=os.environ["DATABASE_URL"],
            payments_url=os.environ.get("PAYMENTS_URL", "http://payments:8080"),
            payments_timeout_s=float(os.environ.get("PAYMENTS_TIMEOUT_S", "2.0")),
        )


class OrderRequest(BaseModel):
    customer_id: str = Field(min_length=1, max_length=64)
    sku: str = Field(min_length=1, max_length=64)
    quantity: int = Field(gt=0, le=100)
    unit_price_cents: int = Field(ge=0, le=1_000_000)


class OrderResponse(BaseModel):
    id: str
    customer_id: str
    sku: str
    quantity: int
    unit_price_cents: int
    total_cents: int
    status: OrderStatus
    payment_id: str | None

    @classmethod
    def of(cls, order: Order) -> OrderResponse:
        return cls(
            id=order.id,
            customer_id=order.customer_id,
            sku=order.sku,
            quantity=order.quantity,
            unit_price_cents=order.unit_price_cents,
            total_cents=order.total_cents,
            status=order.status,
            payment_id=order.payment_id,
        )


class PaymentError(Exception):
    """payments could not give an answer: timeout, connection error, or 5xx."""


async def charge(client: httpx.AsyncClient, order: Order) -> tuple[OrderStatus, str | None]:
    """Ask payments to authorize the order total.

    Returns (PAID, payment_id) or (DECLINED, None). Raises PaymentError when
    payments cannot give an answer.
    """
    try:
        resp = await client.post(
            "/payments",
            json={"order_id": order.id, "customer_id": order.customer_id, "amount_cents": order.total_cents},
            headers={"Idempotency-Key": order.id},
        )
    except httpx.HTTPError as exc:
        raise PaymentError(f"payments unreachable: {type(exc).__name__}") from exc
    if resp.status_code == 200:
        return OrderStatus.PAID, resp.json()["payment_id"]
    if resp.status_code == 402:
        return OrderStatus.DECLINED, None
    raise PaymentError(f"payments returned HTTP {resp.status_code}")


def create_app(
    store: OrderStore,
    payments: httpx.AsyncClient,
    faults: FaultInjector | None = None,
    *,
    admin_enabled: bool = False,
) -> FastAPI:
    faults = faults or FaultInjector()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await store.open()
        try:
            yield
        finally:
            await payments.aclose()
            await store.close()

    app = FastAPI(title="orders", lifespan=lifespan)
    app.include_router(admin_router(faults, enabled=admin_enabled))

    def observe_pool(_: CallbackOptions) -> list[Observation]:
        stats = store.pool_stats()
        if stats is None:
            return []
        return [
            Observation(stats.in_use, {"state": "in_use"}),
            Observation(stats.idle, {"state": "idle"}),
        ]

    def observe_pool_max(_: CallbackOptions) -> list[Observation]:
        stats = store.pool_stats()
        return [] if stats is None else [Observation(stats.max_size)]

    def observe_pool_waiting(_: CallbackOptions) -> list[Observation]:
        stats = store.pool_stats()
        return [] if stats is None else [Observation(stats.waiting)]

    meter.create_observable_gauge(
        "shop.db.pool.connections", [observe_pool], unit="{connection}", description="DB pool connections by state."
    )
    meter.create_observable_gauge(
        "shop.db.pool.max", [observe_pool_max], unit="{connection}", description="Configured DB pool size limit."
    )
    meter.create_observable_gauge(
        "shop.db.pool.waiting",
        [observe_pool_waiting],
        unit="{request}",
        description="Requests waiting for a connection.",
    )

    @app.exception_handler(InjectedFault)
    async def injected_fault_handler(_, exc: InjectedFault) -> JSONResponse:
        log.error("request failed by fault injection")
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        try:
            await store.ping()
        except Exception as exc:  # readiness must never raise
            log.warning("readiness check failed", extra={"error": repr(exc)})
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return JSONResponse(content={"status": "ready"})

    @app.post("/orders", status_code=201, response_model=OrderResponse)
    async def create_order(req: OrderRequest) -> JSONResponse:
        await faults.maybe_inject()
        order = Order.new(req.customer_id, req.sku, req.quantity, req.unit_price_cents)

        with tracer.start_as_current_span("orders.checkout") as span:
            span.set_attribute("shop.order.id", order.id)
            span.set_attribute("shop.order.total_cents", order.total_cents)
            span.set_attribute("shop.customer.id", order.customer_id)
            await store.insert(order)
            try:
                status, payment_id = await charge(payments, order)
            except PaymentError as exc:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
                order = await store.set_status(order.id, OrderStatus.PAYMENT_FAILED)
                orders_counter.add(1, {"outcome": order.status.value})
                log.error("payment failed", extra={"order_id": order.id, "error": str(exc)})
                return JSONResponse(
                    status_code=502,
                    content={"detail": "payment service unavailable", "order": OrderResponse.of(order).model_dump()},
                )
            order = await store.set_status(order.id, status, payment_id)
            span.set_attribute("shop.order.status", order.status.value)

        orders_counter.add(1, {"outcome": order.status.value})
        order_value.record(order.total_cents, {"outcome": order.status.value})
        body = OrderResponse.of(order).model_dump()
        if order.status is OrderStatus.DECLINED:
            log.warning("order declined", extra={"order_id": order.id, "total_cents": order.total_cents})
            return JSONResponse(status_code=402, content=body)
        log.info("order paid", extra={"order_id": order.id, "total_cents": order.total_cents})
        return JSONResponse(status_code=201, content=body)

    @app.get("/orders/{order_id}", response_model=OrderResponse)
    async def get_order(order_id: str) -> OrderResponse:
        await faults.maybe_inject()
        order = await store.get(order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="order not found")
        return OrderResponse.of(order)

    return app


def build_from_env() -> FastAPI:
    settings = Settings.from_env()
    store = PostgresOrderStore(settings.database_url)
    payments = httpx.AsyncClient(base_url=settings.payments_url, timeout=settings.payments_timeout_s)
    return create_app(
        store,
        payments,
        FaultInjector(FaultConfig.from_env()),
        admin_enabled=admin_enabled_from_env(),
    )
