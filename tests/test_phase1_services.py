"""Phase 1 tests: shop services, health/version/metrics endpoints, JSON logs, and trace IDs."""

from __future__ import annotations

import importlib
import io
import json
import logging
import os
from types import SimpleNamespace
from typing import Any

import httpx
from fastapi.testclient import TestClient


def _load_services(monkeypatch: Any) -> dict[str, Any]:
    """Import all four shop services with USE_FAKE_DB=true and deterministic version."""
    monkeypatch.setenv("USE_FAKE_DB", "true")
    monkeypatch.setenv("SERVICE_VERSION", "v1.0.0-test")

    import services.checkout.main as checkout_mod
    import services.frontend.main as frontend_mod
    import services.inventory.main as inventory_mod
    import services.payments.main as payments_mod

    return {
        "inventory": importlib.reload(inventory_mod),
        "payments": importlib.reload(payments_mod),
        "checkout": importlib.reload(checkout_mod),
        "frontend": importlib.reload(frontend_mod),
    }


def test_all_services_expose_health_version_and_metrics(monkeypatch: Any) -> None:
    mods = _load_services(monkeypatch)
    inv_client = TestClient(mods["inventory"].app)
    pay_client = TestClient(mods["payments"].app)
    chk_client = TestClient(mods["checkout"].app)
    fe_client = TestClient(mods["frontend"].app)

    # Stub httpx used by frontend's check_upstreams() without breaking TestClient.get().
    class _FakeResp:
        status_code = 200

    class _FakeHttpxClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "_FakeHttpxClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str, **kwargs: Any) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr(
        mods["frontend"],
        "httpx",
        SimpleNamespace(Client=_FakeHttpxClient, RequestError=httpx.RequestError),
    )

    for name, client in (
        ("inventory", inv_client),
        ("payments", pay_client),
        ("checkout", chk_client),
        ("frontend", fe_client),
    ):
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["service"] == name
        assert health.json()["version"] == "v1.0.0-test"

    for name, client in (
        ("inventory", inv_client),
        ("payments", pay_client),
        ("checkout", chk_client),
        ("frontend", fe_client),
    ):
        ver = client.get("/version")
        assert ver.status_code == 200
        assert ver.json() == {"service": name, "version": "v1.0.0-test"}

        # Hit a route first so request counters & latency histogram have observations.
        client.get("/version")
        metrics_resp = client.get("/metrics")
        assert metrics_resp.status_code == 200
        body = metrics_resp.text
        assert "http_requests_total" in body
        assert "http_request_duration_seconds_bucket" in body
        assert 'le="1.5"' in body
        assert 'le="3.0"' in body
        assert 'le="7.5"' in body
        assert "process_memory_bytes" in body
        assert f'service_info{{service="{name}",version="v1.0.0-test"}} 1.0' in body


def test_structured_json_logs_contain_required_fields() -> None:
    from services.common.logging_utils import JsonLogFormatter, reset_trace_id, set_trace_id

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonLogFormatter("payments"))

    logger = logging.getLogger("test.json.payments")
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    token = set_trace_id("trace-abc-123")
    try:
        logger.info("Payment authorized", extra={"fields": {"amount_cents": 1800}})
    finally:
        reset_trace_id(token)

    parsed = json.loads(stream.getvalue().strip())
    assert parsed["service"] == "payments"
    assert parsed["level"] == "INFO"
    assert parsed["message"] == "Payment authorized"
    assert parsed["trace_id"] == "trace-abc-123"
    assert parsed["amount_cents"] == 1800
    assert "timestamp" in parsed


def test_end_to_end_shop_purchase_propagates_trace_id(monkeypatch: Any) -> None:
    mods = _load_services(monkeypatch)
    inv_client = TestClient(mods["inventory"].app)
    pay_client = TestClient(mods["payments"].app)
    chk_client = TestClient(mods["checkout"].app)
    fe_client = TestClient(mods["frontend"].app)

    seen_traces: list[tuple[str, str]] = []

    def fake_checkout_downstream(method: str, url: str, json_body: dict[str, Any]) -> dict[str, Any]:
        headers = mods["checkout"].trace_headers()
        seen_traces.append((url, headers["X-Trace-ID"]))
        if url.endswith("/reserve"):
            resp = inv_client.request(method, "/reserve", json=json_body, headers=headers)
        elif url.endswith("/charge"):
            resp = pay_client.request(method, "/charge", json=json_body, headers=headers)
        else:
            raise AssertionError(f"Unexpected downstream URL: {url}")
        assert resp.status_code == 200
        return resp.json()

    def fake_frontend_proxy(
        method: str, url: str, json_body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        headers = mods["frontend"].trace_headers()
        seen_traces.append((url, headers["X-Trace-ID"]))
        if url.endswith("/products"):
            resp = inv_client.get("/products", headers=headers)
        elif url.endswith("/orders"):
            resp = chk_client.request(method, "/orders", json=json_body, headers=headers)
        else:
            raise AssertionError(f"Unexpected proxy URL: {url}")
        assert resp.status_code == 200
        return resp.json()

    monkeypatch.setattr(mods["checkout"], "_call_downstream", fake_checkout_downstream)
    monkeypatch.setattr(mods["frontend"], "_proxy_request", fake_frontend_proxy)

    products = fe_client.get("/products", headers={"X-Trace-ID": "trace-e2e-001"})
    assert products.status_code == 200
    assert len(products.json()["products"]) == 4

    buy = fe_client.post(
        "/buy",
        json={"sku": "mug", "quantity": 2},
        headers={"X-Trace-ID": "trace-e2e-002"},
    )
    assert buy.status_code == 200
    assert buy.headers["X-Trace-ID"] == "trace-e2e-002"
    order = buy.json()
    assert order["sku"] == "mug"
    assert order["quantity"] == 2
    assert order["total_cents"] == 3600
    assert order["status"] == "confirmed"
    assert order["transaction_id"].startswith("tx_")

    # Verify the same trace_id reached checkout, inventory, and payments.
    buy_traces = [trace for url, trace in seen_traces if not url.endswith("/products")]
    assert len(buy_traces) == 3
    assert all(trace == "trace-e2e-002" for trace in buy_traces)

    orders = fe_client.get("/orders")
    assert orders.status_code == 200
    assert orders.json()["orders"][0]["order_ref"] == order["order_ref"]


def test_5xx_errors_increment_error_metric(monkeypatch: Any) -> None:
    mods = _load_services(monkeypatch)
    fe_app = mods["frontend"].app

    @fe_app.get("/boom")
    def boom() -> None:
        raise RuntimeError("simulated crash")

    client = TestClient(fe_app, raise_server_exceptions=False)
    resp = client.get("/boom")
    assert resp.status_code == 500

    metrics_text = client.get("/metrics").text
    assert 'http_request_errors_total{method="GET",path="/boom",service="frontend",status="500"} 1.0' in metrics_text


def test_loadgen_run_once_executes_against_frontend(monkeypatch: Any) -> None:
    mods = _load_services(monkeypatch)
    inv_client = TestClient(mods["inventory"].app)
    pay_client = TestClient(mods["payments"].app)
    chk_client = TestClient(mods["checkout"].app)
    fe_app = mods["frontend"].app

    monkeypatch.setattr(
        mods["checkout"],
        "_call_downstream",
        lambda method, url, json_body: (
            inv_client.request(method, "/reserve", json=json_body).json()
            if url.endswith("/reserve")
            else pay_client.request(method, "/charge", json=json_body).json()
        ),
    )
    monkeypatch.setattr(
        mods["frontend"],
        "_proxy_request",
        lambda method, url, json_body=None: (
            inv_client.get("/products").json()
            if url.endswith("/products")
            else chk_client.request(method, "/orders", json=json_body).json()
        ),
    )

    import services.loadgen.main as loadgen_mod

    monkeypatch.setattr(loadgen_mod, "TARGET_URL", "http://testserver")
    with TestClient(fe_app) as client:
        loadgen_mod.run_once(client)

    orders = chk_client.get("/orders").json()["orders"]
    assert len(orders) >= 1
