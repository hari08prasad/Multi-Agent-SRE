"""Frontend microservice: public HTTP gateway for the demo shop."""

from __future__ import annotations

import os
import random
from typing import Any

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field

from services.common.app_factory import create_service_app, trace_headers

INVENTORY_URL = os.getenv("INVENTORY_URL", "http://inventory:8001")
CHECKOUT_URL = os.getenv("CHECKOUT_URL", "http://checkout:8003")
PURCHASE_ERROR_RATE = float(os.getenv("PURCHASE_ERROR_RATE", "0"))


class BuyRequest(BaseModel):
    sku: str = Field(..., min_length=1)
    quantity: int = Field(default=1, ge=1, le=100)


def check_upstreams() -> dict[str, str]:
    """Ping inventory and checkout /health endpoints."""
    checks: dict[str, str] = {}
    for name, base_url in (("inventory", INVENTORY_URL), ("checkout", CHECKOUT_URL)):
        try:
            with httpx.Client(timeout=2.0) as client:
                resp = client.get(f"{base_url}/health")
            checks[name] = "ok" if resp.status_code == 200 else f"status_{resp.status_code}"
        except Exception as exc:
            checks[name] = f"error: {exc}"
    return checks


app = create_service_app("frontend", readiness_check=check_upstreams)
logger = app.state.logger


def _proxy_request(
    method: str, url: str, json_body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Forward request to internal shop services with trace_id propagation."""
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.request(method, url, json=json_body, headers=trace_headers())
    except httpx.RequestError as exc:
        logger.error("Upstream connection failed", extra={"fields": {"url": url, "error": str(exc)}})
        raise HTTPException(status_code=503, detail=f"Upstream unreachable: {url}") from exc

    if resp.status_code >= 500:
        raise HTTPException(status_code=502, detail=f"Upstream error ({resp.status_code})")
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


@app.get("/")
def index() -> dict[str, Any]:
    """Landing summary endpoint for the demo shop."""
    return {
        "app": "Agentic SRE Demo Shop",
        "service": app.state.service_name,
        "version": app.state.service_version,
        "endpoints": ["/health", "/version", "/metrics", "/products", "/buy", "/orders"],
    }


@app.get("/products")
def get_products() -> dict[str, Any]:
    """Fetch product catalog from inventory service."""
    return _proxy_request("GET", f"{INVENTORY_URL}/products")


@app.post("/buy")
def buy_item(payload: BuyRequest) -> dict[str, Any]:
    """Place an order through the checkout service."""
    if PURCHASE_ERROR_RATE > 0 and random.random() < PURCHASE_ERROR_RATE:
        logger.error(
            "Failed to process purchase request",
            extra={"fields": {"sku": payload.sku, "version": app.state.service_version}},
        )
        raise HTTPException(
            status_code=500,
            detail="Internal server error",
        )

    logger.info(
        "Buy request received",
        extra={"fields": {"sku": payload.sku, "quantity": payload.quantity}},
    )
    return _proxy_request(
        "POST",
        f"{CHECKOUT_URL}/orders",
        {"sku": payload.sku, "quantity": payload.quantity},
    )


@app.get("/orders")
def get_orders() -> dict[str, Any]:
    """List recent orders from checkout service."""
    return _proxy_request("GET", f"{CHECKOUT_URL}/orders")
