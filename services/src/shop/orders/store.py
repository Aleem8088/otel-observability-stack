"""Order persistence: Postgres in the stack, in-memory in unit tests."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool


class OrderStatus(StrEnum):
    PENDING = "pending"
    PAID = "paid"
    DECLINED = "declined"
    PAYMENT_FAILED = "payment_failed"


@dataclass(frozen=True)
class Order:
    id: str
    customer_id: str
    sku: str
    quantity: int
    unit_price_cents: int
    status: OrderStatus
    created_at: datetime
    payment_id: str | None = None

    @property
    def total_cents(self) -> int:
        return self.quantity * self.unit_price_cents

    @classmethod
    def new(cls, customer_id: str, sku: str, quantity: int, unit_price_cents: int) -> Order:
        return cls(
            id=str(uuid.uuid4()),
            customer_id=customer_id,
            sku=sku,
            quantity=quantity,
            unit_price_cents=unit_price_cents,
            status=OrderStatus.PENDING,
            created_at=datetime.now(UTC),
        )


@dataclass(frozen=True)
class PoolStats:
    in_use: int
    idle: int
    max_size: int
    waiting: int


class OrderStore(Protocol):
    async def open(self) -> None: ...
    async def close(self) -> None: ...
    async def ping(self) -> None: ...
    async def insert(self, order: Order) -> None: ...
    async def set_status(self, order_id: str, status: OrderStatus, payment_id: str | None = None) -> Order: ...
    async def get(self, order_id: str) -> Order | None: ...
    def pool_stats(self) -> PoolStats | None: ...


class InMemoryOrderStore:
    def __init__(self) -> None:
        self._orders: dict[str, Order] = {}

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def ping(self) -> None:
        return None

    async def insert(self, order: Order) -> None:
        self._orders[order.id] = order

    async def set_status(self, order_id: str, status: OrderStatus, payment_id: str | None = None) -> Order:
        order = replace(self._orders[order_id], status=status, payment_id=payment_id)
        self._orders[order_id] = order
        return order

    async def get(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    def pool_stats(self) -> PoolStats | None:
        return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id               uuid PRIMARY KEY,
    customer_id      text        NOT NULL,
    sku              text        NOT NULL,
    quantity         integer     NOT NULL CHECK (quantity > 0),
    unit_price_cents integer     NOT NULL CHECK (unit_price_cents >= 0),
    status           text        NOT NULL,
    payment_id       text,
    created_at       timestamptz NOT NULL
)
"""


class PostgresOrderStore:
    def __init__(self, dsn: str, *, min_size: int = 2, max_size: int = 10, timeout_s: float = 5.0) -> None:
        self._pool = AsyncConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout_s,
            open=False,
            kwargs={"row_factory": dict_row},
        )

    async def open(self) -> None:
        await self._pool.open(wait=True)
        async with self._pool.connection() as conn:
            await conn.execute(SCHEMA)

    async def close(self) -> None:
        await self._pool.close()

    async def ping(self) -> None:
        async with self._pool.connection() as conn:
            await conn.execute("SELECT 1")

    async def insert(self, order: Order) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO orders (id, customer_id, sku, quantity, unit_price_cents, status, created_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    order.id,
                    order.customer_id,
                    order.sku,
                    order.quantity,
                    order.unit_price_cents,
                    order.status.value,
                    order.created_at,
                ),
            )

    async def set_status(self, order_id: str, status: OrderStatus, payment_id: str | None = None) -> Order:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE orders SET status = %s, payment_id = %s WHERE id = %s RETURNING *",
                (status.value, payment_id, order_id),
            )
            row = await cur.fetchone()
        if row is None:
            raise KeyError(order_id)
        return _row_to_order(row)

    async def get(self, order_id: str) -> Order | None:
        try:
            uuid.UUID(order_id)
        except ValueError:
            return None
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM orders WHERE id = %s", (order_id,))
            row = await cur.fetchone()
        return _row_to_order(row) if row else None

    def pool_stats(self) -> PoolStats | None:
        stats = self._pool.get_stats()
        size = stats.get("pool_size", 0)
        available = stats.get("pool_available", 0)
        return PoolStats(
            in_use=size - available,
            idle=available,
            max_size=stats.get("pool_max", self._pool.max_size),
            waiting=stats.get("requests_waiting", 0),
        )


def _row_to_order(row: dict) -> Order:
    return Order(
        id=str(row["id"]),
        customer_id=row["customer_id"],
        sku=row["sku"],
        quantity=row["quantity"],
        unit_price_cents=row["unit_price_cents"],
        status=OrderStatus(row["status"]),
        created_at=row["created_at"],
        payment_id=row["payment_id"],
    )
