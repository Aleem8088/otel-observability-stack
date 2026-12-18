"""payments: authorizes a charge and keeps idempotency keys in Redis.

POST /payments      authorize a charge (Idempotency-Key header required)
GET  /healthz       liveness
GET  /readyz        readiness (Redis reachable)
GET|PUT /admin/faults  fault injection knob (when FAULT_ADMIN_ENABLED=true)

This is not a real payment processor. "Authorization" is a deterministic
risk score plus an amount limit, so that load tests produce a steady mix of
approvals and declines.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from opentelemetry import metrics, trace
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from shop.faults import FaultConfig, FaultInjector, InjectedFault, admin_enabled_from_env, admin_router

log = logging.getLogger("shop.payments")
tracer = trace.get_tracer("shop.payments")
meter = metrics.get_meter("shop.payments")

payments_counter = meter.create_counter(
    "shop.payments",
    unit="{payment}",
    description="Payment authorization attempts, by result.",
)

IDEMPOTENCY_TTL_S = 24 * 3600
DEFAULT_MAX_AMOUNT_CENTS = 50_000
RISK_THRESHOLD = 0.97


class PaymentRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    customer_id: str = Field(min_length=1, max_length=64)
    amount_cents: int = Field(ge=0)


def risk_score(customer_id: str, amount_cents: int) -> float:
    """Deterministic pseudo-risk score in [0, 1).

    It is computed from a hash, so the same customer and amount always get the
    same score. That keeps the unit tests stable and the decline rate under
    load predictable (about 3% from risk, plus anything over the limit).
    """
    digest = hashlib.sha256(f"{customer_id}:{amount_cents}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


async def simulated_processor_delay() -> None:
    """Stand-in for the network call to a card processor (10-40 ms)."""
    await asyncio.sleep(random.uniform(0.010, 0.040))  # noqa: S311 - jitter, not crypto


def create_app(
    redis: Redis,
    faults: FaultInjector | None = None,
    *,
    max_amount_cents: int = DEFAULT_MAX_AMOUNT_CENTS,
    admin_enabled: bool = False,
    processor_delay: Callable[[], Awaitable[None]] = simulated_processor_delay,
) -> FastAPI:
    faults = faults or FaultInjector()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await redis.aclose()

    app = FastAPI(title="payments", lifespan=lifespan)
    app.include_router(admin_router(faults, enabled=admin_enabled))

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
            await redis.ping()
        except Exception as exc:  # readiness must never raise
            log.warning("readiness check failed", extra={"error": repr(exc)})
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return JSONResponse(content={"status": "ready"})

    @app.post("/payments")
    async def authorize(
        req: PaymentRequest,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
    ) -> JSONResponse:
        await faults.maybe_inject()
        key = f"payments:idempotency:{idempotency_key}"

        cached = await redis.get(key)
        if cached is not None:
            payments_counter.add(1, {"result": "duplicate"})
            result = json.loads(cached)
            log.info("duplicate payment request", extra={"order_id": req.order_id})
            return JSONResponse(status_code=result["http_status"], content=result["body"])

        with tracer.start_as_current_span("payments.risk_check") as span:
            score = risk_score(req.customer_id, req.amount_cents)
            over_limit = req.amount_cents > max_amount_cents
            span.set_attribute("shop.payment.risk_score", round(score, 4))
            span.set_attribute("shop.payment.over_limit", over_limit)

        with tracer.start_as_current_span("payments.authorize") as span:
            await processor_delay()
            if over_limit or score >= RISK_THRESHOLD:
                reason = "amount_over_limit" if over_limit else "risk"
                http_status, body = 402, {"status": "declined", "reason": reason}
                result_label = "declined"
            else:
                http_status, body = 200, {"status": "authorized", "payment_id": f"pay_{uuid.uuid4().hex[:16]}"}
                result_label = "authorized"
            span.set_attribute("shop.payment.result", result_label)

        stored = await redis.set(
            key, json.dumps({"http_status": http_status, "body": body}), nx=True, ex=IDEMPOTENCY_TTL_S
        )
        if not stored:
            # Another request with the same key finished first. Return its answer
            # so both callers see the same result.
            winner = json.loads(await redis.get(key))
            payments_counter.add(1, {"result": "duplicate"})
            return JSONResponse(status_code=winner["http_status"], content=winner["body"])

        payments_counter.add(1, {"result": result_label})
        log_fn = log.info if result_label == "authorized" else log.warning
        log_fn(f"payment {result_label}", extra={"order_id": req.order_id, "amount_cents": req.amount_cents})
        return JSONResponse(status_code=http_status, content=body)

    return app


def build_from_env() -> FastAPI:
    redis = Redis.from_url(os.environ.get("REDIS_URL", "redis://redis:6379/0"), socket_timeout=2.0)
    return create_app(
        redis,
        FaultInjector(FaultConfig.from_env()),
        max_amount_cents=int(os.environ.get("PAYMENTS_MAX_AMOUNT_CENTS", DEFAULT_MAX_AMOUNT_CENTS)),
        admin_enabled=admin_enabled_from_env(),
    )
