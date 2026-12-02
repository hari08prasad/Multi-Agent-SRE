"""Steady-state traffic generator that exercises the demo shop."""

from __future__ import annotations

import os
import random
import signal
import sys
import time
import uuid

import httpx

from services.common.logging_utils import get_logger, reset_trace_id, set_trace_id

TARGET_URL = os.getenv("LOADGEN_TARGET_URL", "http://frontend:8000")
INTERVAL_SECONDS = float(os.getenv("LOADGEN_INTERVAL_SECONDS", "1.0"))
SKUS = ("laptop", "headphones", "keyboard", "mug")

logger = get_logger("loadgen", level=os.getenv("LOG_LEVEL", "INFO"))
_running = True


def _handle_shutdown(signum: int, _frame: object) -> None:
    global _running
    logger.info("Shutdown signal received", extra={"fields": {"signal": signum}})
    _running = False


def wait_for_frontend(client: httpx.Client) -> None:
    """Block until frontend /health responds 200 so startup logs stay clean."""
    while _running:
        try:
            resp = client.get(f"{TARGET_URL}/health", timeout=2.0)
            if resp.status_code == 200:
                logger.info("Frontend is healthy; starting load loop")
                return
        except httpx.RequestError:
            pass
        logger.info("Waiting for frontend to become healthy...")
        time.sleep(2.0)


def run_once(client: httpx.Client) -> None:
    """Send one browse + purchase flow with a shared trace_id."""
    trace_id = uuid.uuid4().hex[:16]
    token = set_trace_id(trace_id)
    headers = {"X-Trace-ID": trace_id}
    sku = random.choice(SKUS)
    try:
        products_resp = client.get(f"{TARGET_URL}/products", headers=headers, timeout=5.0)
        buy_resp = client.post(
            f"{TARGET_URL}/buy",
            json={"sku": sku, "quantity": 1},
            headers=headers,
            timeout=5.0,
        )
        if buy_resp.status_code >= 400 or products_resp.status_code >= 400:
            logger.error(
                "Shop request returned error",
                extra={
                    "fields": {
                        "sku": sku,
                        "products_status": products_resp.status_code,
                        "buy_status": buy_resp.status_code,
                    }
                },
            )
        else:
            logger.info(
                "Completed shop transaction",
                extra={
                    "fields": {
                        "sku": sku,
                        "products_status": products_resp.status_code,
                        "buy_status": buy_resp.status_code,
                    }
                },
            )
    except httpx.RequestError as exc:
        logger.error(
            "Loadgen request failed",
            extra={"fields": {"sku": sku, "error": str(exc)}},
        )
    finally:
        reset_trace_id(token)


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    logger.info(
        "Starting load generator",
        extra={"fields": {"target_url": TARGET_URL, "interval_seconds": INTERVAL_SECONDS}},
    )
    with httpx.Client() as client:
        wait_for_frontend(client)
        while _running:
            run_once(client)
            time.sleep(INTERVAL_SECONDS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
