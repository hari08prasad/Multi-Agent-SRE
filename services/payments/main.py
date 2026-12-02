"""Payments microservice: authorizes simulated card charges."""

from __future__ import annotations

import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from services.common.app_factory import create_service_app

# Fault-injection knobs (disabled by default at v1 baseline).
ARTIFICIAL_DELAY_MS = float(os.getenv("ARTIFICIAL_DELAY_MS", "0"))
FAULT_MEMORY_LEAK = os.getenv("FAULT_MEMORY_LEAK", "false").lower() == "true"
MEMORY_LEAK_CHUNK_KB = max(64, int(os.getenv("MEMORY_LEAK_CHUNK_KB", "1024")))
MEMORY_LEAK_INTERVAL_SECONDS = max(0.1, float(os.getenv("MEMORY_LEAK_INTERVAL_SECONDS", "0.8")))
_RESPONSE_CACHE: list[bytearray] = []


def _retain_cache_entry(chunk_kb: int) -> int:
    """Allocate and dirty every page of a buffer so Linux counts it in container RSS."""
    size_bytes = chunk_kb * 1024
    # Repeating a non-zero byte fills every 4 KB page at C speed without lazy zero-page sharing.
    block = bytearray(b"\x01") * size_bytes
    block[0] = (len(_RESPONSE_CACHE) + 1) & 0xFF
    _RESPONSE_CACHE.append(block)
    return len(_RESPONSE_CACHE)


def _cache_growth_loop(stop_event: threading.Event) -> None:
    """Background timer that grows the in-memory response cache independently of traffic."""
    tick = 0
    while not stop_event.wait(MEMORY_LEAK_INTERVAL_SECONDS):
        entry_count = _retain_cache_entry(MEMORY_LEAK_CHUNK_KB)
        tick += 1
        if tick % 5 == 0:
            logger.info(
                "Response cache entry stored",
                extra={"fields": {"cache_entries": entry_count}},
            )


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Start background workers when enabled and stop them cleanly on shutdown."""
    stop_event = threading.Event()
    worker: threading.Thread | None = None
    if FAULT_MEMORY_LEAK:
        worker = threading.Thread(
            target=_cache_growth_loop,
            args=(stop_event,),
            daemon=True,
            name="payments-cache-worker",
        )
        worker.start()
    try:
        yield
    finally:
        stop_event.set()
        if worker is not None:
            worker.join(timeout=1.0)


app = create_service_app("payments", lifespan=lifespan)
logger = app.state.logger


class ChargeRequest(BaseModel):
    order_ref: str = Field(..., min_length=1)
    amount_cents: int = Field(..., gt=0)


@app.post("/charge")
def authorize_charge(payload: ChargeRequest) -> dict[str, Any]:
    """Simulate authorizing a payment for a checkout order."""
    if payload.amount_cents <= 0:
        raise HTTPException(status_code=400, detail="amount_cents must be positive")

    if ARTIFICIAL_DELAY_MS > 0:
        time.sleep(ARTIFICIAL_DELAY_MS / 1000.0)
        logger.warning(
            "Upstream card processor response latency elevated",
            extra={"fields": {"order_ref": payload.order_ref}},
        )

    transaction_id = f"tx_{uuid.uuid4().hex[:12]}"
    logger.info(
        "Payment authorized",
        extra={
            "fields": {
                "order_ref": payload.order_ref,
                "amount_cents": payload.amount_cents,
                "transaction_id": transaction_id,
            }
        },
    )
    return {
        "status": "authorized",
        "order_ref": payload.order_ref,
        "amount_cents": payload.amount_cents,
        "transaction_id": transaction_id,
    }
