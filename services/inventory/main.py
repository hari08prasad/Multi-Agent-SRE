"""Inventory microservice: manages product catalog and stock reservations in Postgres."""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from fastapi import HTTPException
from pydantic import BaseModel, Field

from services.common.app_factory import create_service_app

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://shopuser:shoppass@postgres:5432/shop")
USE_FAKE_DB = os.getenv("USE_FAKE_DB", "false").lower() == "true"

# Simple in-memory store used only when USE_FAKE_DB=true (e.g., fast unit tests).
_FAKE_PRODUCTS: dict[str, dict[str, Any]] = {
    "laptop": {"sku": "laptop", "name": "Dev Laptop", "price_cents": 129900, "stock": 100000},
    "headphones": {"sku": "headphones", "name": "Studio Headphones", "price_cents": 19900, "stock": 100000},
    "keyboard": {"sku": "keyboard", "name": "Mechanical Keyboard", "price_cents": 14900, "stock": 100000},
    "mug": {"sku": "mug", "name": "SRE Coffee Mug", "price_cents": 1800, "stock": 100000},
}


class ReserveRequest(BaseModel):
    sku: str = Field(..., min_length=1)
    quantity: int = Field(..., ge=1, le=100)


@contextmanager
def get_db_connection() -> Iterator[psycopg.Connection[Any]]:
    """Open a Postgres connection and close it cleanly when done."""
    conn = psycopg.connect(DATABASE_URL, connect_timeout=3)
    try:
        yield conn
    finally:
        conn.close()


def check_db_health() -> dict[str, str]:
    """Verify Postgres is reachable for /health readiness checks."""
    if USE_FAKE_DB:
        return {"database": "ok"}
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return {"database": "ok"}
    except Exception as exc:
        return {"database": f"error: {exc}"}


app = create_service_app("inventory", readiness_check=check_db_health)
logger = app.state.logger

# Fail fast on invalid DB configuration so misconfigured deploys enter a visible crash loop.
if not USE_FAKE_DB and not DATABASE_URL.startswith(("postgresql://", "postgres://")):
    logger.error(
        "Invalid DATABASE_URL configuration; service cannot start",
        extra={"fields": {"database_url": DATABASE_URL}},
    )
    sys.exit(1)


@app.get("/products")
def list_products() -> dict[str, list[dict[str, Any]]]:
    """Return all available products in the catalog."""
    if USE_FAKE_DB:
        return {"products": list(_FAKE_PRODUCTS.values())}

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT sku, name, price_cents, stock FROM products ORDER BY sku"
            )
            rows = cur.fetchall()
    products = [
        {"sku": r[0], "name": r[1], "price_cents": r[2], "stock": r[3]} for r in rows
    ]
    return {"products": products}


@app.get("/products/{sku}")
def get_product(sku: str) -> dict[str, Any]:
    """Return a single product by SKU."""
    if USE_FAKE_DB:
        product = _FAKE_PRODUCTS.get(sku)
        if not product:
            raise HTTPException(status_code=404, detail=f"Product '{sku}' not found")
        return product

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT sku, name, price_cents, stock FROM products WHERE sku = %s",
                (sku,),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Product '{sku}' not found")
    return {"sku": row[0], "name": row[1], "price_cents": row[2], "stock": row[3]}


@app.post("/reserve")
def reserve_stock(payload: ReserveRequest) -> dict[str, Any]:
    """Atomically check and decrement product stock."""
    if USE_FAKE_DB:
        product = _FAKE_PRODUCTS.get(payload.sku)
        if not product:
            raise HTTPException(status_code=404, detail=f"Product '{payload.sku}' not found")
        if product["stock"] < payload.quantity:
            raise HTTPException(status_code=409, detail="Insufficient stock")
        product["stock"] -= payload.quantity
        logger.info(
            "Reserved stock in fake DB",
            extra={"fields": {"sku": payload.sku, "quantity": payload.quantity}},
        )
        return {
            "sku": payload.sku,
            "quantity": payload.quantity,
            "unit_price_cents": product["price_cents"],
            "remaining_stock": product["stock"],
        }

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE products
                SET stock = stock - %s
                WHERE sku = %s AND stock >= %s
                RETURNING price_cents, stock
                """,
                (payload.quantity, payload.sku, payload.quantity),
            )
            row = cur.fetchone()
        conn.commit()

    if not row:
        raise HTTPException(
            status_code=409,
            detail=f"Product '{payload.sku}' missing or insufficient stock",
        )

    logger.info(
        "Reserved stock",
        extra={
            "fields": {
                "sku": payload.sku,
                "quantity": payload.quantity,
                "remaining_stock": row[1],
            }
        },
    )
    return {
        "sku": payload.sku,
        "quantity": payload.quantity,
        "unit_price_cents": row[0],
        "remaining_stock": row[1],
    }
