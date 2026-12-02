"""Checkout microservice: coordinates inventory reservation, payment, and order storage."""

from __future__ import annotations

import os
import queue
import threading
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

import httpx
import psycopg
from fastapi import HTTPException
from pydantic import BaseModel, Field

from services.common.app_factory import create_service_app, trace_headers

INVENTORY_URL = os.getenv("INVENTORY_URL", "http://inventory:8001")
PAYMENTS_URL = os.getenv("PAYMENTS_URL", "http://payments:8002")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://shopuser:shoppass@postgres:5432/shop")
USE_FAKE_DB = os.getenv("USE_FAKE_DB", "false").lower() == "true"

# Pool and fault-injection knobs (switched via env vars / compose override).
DB_POOL_SIZE = max(1, int(os.getenv("DB_POOL_SIZE", "5")))
DB_POOL_TIMEOUT_SECONDS = float(os.getenv("DB_POOL_TIMEOUT_SECONDS", "2.5"))
FAULT_LEAK_DB_CONNECTIONS = os.getenv("FAULT_LEAK_DB_CONNECTIONS", "false").lower() == "true"

# In-memory orders fallback used only when USE_FAKE_DB=true for unit tests.
_FAKE_ORDERS: list[dict[str, Any]] = []

# Simple bounded DB pool so we can simulate pool exhaustion without extra packages.
_POOL_LOCK = threading.Lock()
_DB_POOL: queue.Queue[psycopg.Connection[Any]] | None = None
_CREATED_CONNS = 0
_LEAKED_CONNS: list[psycopg.Connection[Any]] = []


class OrderRequest(BaseModel):
    sku: str = Field(..., min_length=1)
    quantity: int = Field(default=1, ge=1, le=100)


def _get_pool() -> queue.Queue[psycopg.Connection[Any]]:
    global _DB_POOL
    with _POOL_LOCK:
        if _DB_POOL is None:
            _DB_POOL = queue.Queue(maxsize=DB_POOL_SIZE)
        return _DB_POOL


@contextmanager
def get_db_connection(leak_on_exit: bool = True) -> Iterator[psycopg.Connection[Any]]:
    global _CREATED_CONNS
    pool = _get_pool()
    conn: psycopg.Connection[Any] | None = None

    try:
        conn = pool.get_nowait()
    except queue.Empty:
        with _POOL_LOCK:
            if _CREATED_CONNS < DB_POOL_SIZE:
                _CREATED_CONNS += 1
                try:
                    conn = psycopg.connect(DATABASE_URL, connect_timeout=2)
                except Exception:
                    _CREATED_CONNS -= 1
                    raise

    if conn is None:
        try:
            conn = pool.get(timeout=DB_POOL_TIMEOUT_SECONDS)
        except queue.Empty as exc:
            logger.error(
                "Timed out waiting for database connection from pool",
                extra={"fields": {"pool_size": DB_POOL_SIZE, "timeout_seconds": DB_POOL_TIMEOUT_SECONDS}},
            )
            raise HTTPException(
                status_code=503,
                detail="Database connection pool timeout",
            ) from exc

    try:
        yield conn
    finally:
        if FAULT_LEAK_DB_CONNECTIONS and leak_on_exit:
            # Intentionally retain the connection so the tiny pool runs out under load.
            _LEAKED_CONNS.append(conn)
        elif conn.closed:
            with _POOL_LOCK:
                _CREATED_CONNS = max(0, _CREATED_CONNS - 1)
        else:
            pool.put(conn)


def check_dependencies() -> dict[str, str]:
    """Check Postgres connectivity for /health."""
    if USE_FAKE_DB:
        return {"database": "ok"}
    try:
        # Health checks should not themselves leak connections; they fail once /orders leaks them.
        with get_db_connection(leak_on_exit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return {"database": "ok"}
    except Exception as exc:
        return {"database": f"error: {exc}"}


app = create_service_app("checkout", readiness_check=check_dependencies)
logger = app.state.logger


def _call_downstream(method: str, url: str, json_body: dict[str, Any]) -> dict[str, Any]:
    """Send an HTTP request to a downstream service while propagating X-Trace-ID."""
    timeout = httpx.Timeout(5.0)
    with httpx.Client(timeout=timeout) as client:
        resp = client.request(method, url, json=json_body, headers=trace_headers())
    if resp.status_code >= 500:
        raise HTTPException(status_code=502, detail=f"Downstream error from {url}")
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


@app.post("/orders")
def create_order(payload: OrderRequest) -> dict[str, Any]:
    """Reserve stock, charge payment, and persist the confirmed order."""
    order_ref = f"ord_{uuid.uuid4().hex[:10]}"

    reservation = _call_downstream(
        "POST",
        f"{INVENTORY_URL}/reserve",
        {"sku": payload.sku, "quantity": payload.quantity},
    )
    total_cents = int(reservation["unit_price_cents"]) * payload.quantity

    payment = _call_downstream(
        "POST",
        f"{PAYMENTS_URL}/charge",
        {"order_ref": order_ref, "amount_cents": total_cents},
    )

    if USE_FAKE_DB:
        order_record = {
            "id": len(_FAKE_ORDERS) + 1,
            "order_ref": order_ref,
            "sku": payload.sku,
            "quantity": payload.quantity,
            "total_cents": total_cents,
            "status": "confirmed",
            "transaction_id": payment["transaction_id"],
        }
        _FAKE_ORDERS.append(order_record)
        logger.info("Order confirmed (fake DB)", extra={"fields": {"order_ref": order_ref}})
        return order_record

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO orders (order_ref, sku, quantity, total_cents, status, transaction_id)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    order_ref,
                    payload.sku,
                    payload.quantity,
                    total_cents,
                    "confirmed",
                    payment["transaction_id"],
                ),
            )
            order_id = cur.fetchone()[0]
        conn.commit()

    logger.info(
        "Order confirmed",
        extra={
            "fields": {
                "order_id": order_id,
                "order_ref": order_ref,
                "sku": payload.sku,
                "total_cents": total_cents,
            }
        },
    )
    return {
        "id": order_id,
        "order_ref": order_ref,
        "sku": payload.sku,
        "quantity": payload.quantity,
        "total_cents": total_cents,
        "status": "confirmed",
        "transaction_id": payment["transaction_id"],
    }


@app.get("/orders")
def list_orders() -> dict[str, list[dict[str, Any]]]:
    """Return the 20 most recent orders."""
    if USE_FAKE_DB:
        return {"orders": list(reversed(_FAKE_ORDERS[-20:]))}

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, order_ref, sku, quantity, total_cents, status, transaction_id
                FROM orders
                ORDER BY id DESC
                LIMIT 20
                """
            )
            rows = cur.fetchall()
    orders = [
        {
            "id": r[0],
            "order_ref": r[1],
            "sku": r[2],
            "quantity": r[3],
            "total_cents": r[4],
            "status": r[5],
            "transaction_id": r[6],
        }
        for r in rows
    ]
    return {"orders": orders}
