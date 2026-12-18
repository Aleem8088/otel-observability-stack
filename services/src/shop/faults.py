"""Fault injection: the knob for breaking a service on purpose.

Each service creates one FaultInjector from environment variables. A
running service can also be changed through ``PUT /admin/faults``, so you
can watch the alerts and dashboards react without restarting anything.

Environment variables (all optional):

    FAULT_ERROR_RATE     probability 0..1 that a request fails with a 503
    FAULT_LATENCY_MS     extra latency added to a delayed request
    FAULT_LATENCY_RATE   probability 0..1 that a request gets the extra latency
    FAULT_ADMIN_ENABLED  "true" to expose the /admin/faults endpoints
"""

from __future__ import annotations

import asyncio
import os
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass

from fastapi import APIRouter, HTTPException
from opentelemetry import trace
from pydantic import BaseModel, Field

MAX_LATENCY_MS = 30_000


class InjectedFault(Exception):
    """Raised when the injector decides this request should fail."""


@dataclass(frozen=True)
class FaultConfig:
    error_rate: float = 0.0
    latency_ms: int = 0
    latency_rate: float = 0.0

    def __post_init__(self) -> None:
        for name in ("error_rate", "latency_rate"):
            value = getattr(self, name)
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be between 0 and 1, got {value}")
        if not 0 <= self.latency_ms <= MAX_LATENCY_MS:
            raise ValueError(f"latency_ms must be between 0 and {MAX_LATENCY_MS}, got {self.latency_ms}")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> FaultConfig:
        env = os.environ if env is None else env
        return cls(
            error_rate=float(env.get("FAULT_ERROR_RATE", "0")),
            latency_ms=int(env.get("FAULT_LATENCY_MS", "0")),
            latency_rate=float(env.get("FAULT_LATENCY_RATE", "0")),
        )


class FaultInjector:
    def __init__(
        self,
        config: FaultConfig | None = None,
        *,
        rng: Callable[[], float] = random.random,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.config = config or FaultConfig()
        self._rng = rng
        self._sleep = sleep

    async def maybe_inject(self) -> None:
        """Add latency and/or raise InjectedFault according to the config.

        Every injected fault is recorded as an event on the current span, so a
        trace shows clearly when a failure was deliberate.
        """
        cfg = self.config
        span = trace.get_current_span()
        if cfg.latency_ms and self._rng() < cfg.latency_rate:
            span.add_event("fault.latency", {"fault.latency_ms": cfg.latency_ms})
            await self._sleep(cfg.latency_ms / 1000)
        if cfg.error_rate and self._rng() < cfg.error_rate:
            span.add_event("fault.error", {"fault.error_rate": cfg.error_rate})
            raise InjectedFault("injected fault")


class FaultUpdate(BaseModel):
    error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    latency_ms: int = Field(default=0, ge=0, le=MAX_LATENCY_MS)
    latency_rate: float = Field(default=0.0, ge=0.0, le=1.0)


def admin_router(injector: FaultInjector, *, enabled: bool) -> APIRouter:
    """Routes for reading and changing the fault config at runtime.

    If ``enabled`` is false the routes still exist but return 404, so a
    misconfigured deployment cannot be broken from outside.
    """
    router = APIRouter(prefix="/admin")

    def _guard() -> None:
        if not enabled:
            raise HTTPException(status_code=404, detail="Not Found")

    @router.get("/faults")
    async def get_faults() -> dict[str, float | int]:
        _guard()
        return asdict(injector.config)

    @router.put("/faults")
    async def put_faults(update: FaultUpdate) -> dict[str, float | int]:
        _guard()
        injector.config = FaultConfig(**update.model_dump())
        return asdict(injector.config)

    return router


def admin_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return env.get("FAULT_ADMIN_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
