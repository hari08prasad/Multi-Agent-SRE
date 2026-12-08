"""Registry of the 6 repeatable shop faults."""

from __future__ import annotations

from faultinjector.models import CorrectFix, FaultSpec, RootCause

FAULTS: dict[str, FaultSpec] = {
    "db_pool_exhaustion": FaultSpec(
        name="db_pool_exhaustion",
        description="Deploy checkout v2.0.0 with a tiny leaked DB pool so requests time out under load.",
        affected_service="checkout",
        root_cause=RootCause(
            category="db_pool_exhaustion",
            explanation=(
                "Checkout v2.0.0 uses a tiny DB connection pool (size=1) and leaks "
                "connections on each order request, exhausting the pool under load."
            ),
        ),
        correct_fix=CorrectFix(action="rollback_deployment", target_service="checkout"),
        expected_symptoms=[
            "HTTP 503/502 errors on checkout /orders and frontend /buy",
            "Increased request duration (~2.5s) in http_request_duration_seconds",
            "checkout JSON logs contain 'Timed out waiting for database connection from pool'",
            "checkout /health reports degraded (503) once connections are held",
        ],
        env_overrides={
            "SERVICE_VERSION": "v2.0.0",
            "DB_POOL_SIZE": "1",
            "DB_POOL_TIMEOUT_SECONDS": "2.5",
            "DB_POOL_RETAIN_CONNECTIONS": "true",
        },
        image_version="v2.0.0",
        rebuild_service=True,
    ),
    "memory_leak": FaultSpec(
        name="memory_leak",
        description="Payments grows resident memory on a background timer until OOM-killed (160m limit) and restarted.",
        affected_service="payments",
        root_cause=RootCause(
            category="memory_leak",
            explanation=(
                "Payments continuously retains memory (~1 MiB per 0.8s) in an unbounded "
                "background response cache until hitting its 160m mem_limit (~90s), "
                "getting OOM-killed (exit 137) and restarting."
            ),
        ),
        correct_fix=CorrectFix(action="restart_service", target_service="payments"),
        expected_symptoms=[
            "process_memory_bytes for payments and docker stats climb steadily from ~65 MiB to 160 MiB over ~90s",
            "shop-payments is OOM-killed (OOMKilled=true, exit 137) roughly every 90s (~3 restarts in 5 minutes)",
            "Transient 502/503 errors on checkout and frontend during restarts",
        ],
        env_overrides={
            "RESPONSE_CACHE_ENABLED": "true",
            "RESPONSE_CACHE_BLOCK_KB": "1024",
            "RESPONSE_CACHE_INTERVAL_SECONDS": "0.8",
        },
        mem_limit="160m",
        memswap_limit="160m",
        rebuild_service=True,
    ),
    "crash_loop": FaultSpec(
        name="crash_loop",
        description="Misconfigured DATABASE_URL makes inventory fail startup and crash-loop.",
        affected_service="inventory",
        root_cause=RootCause(
            category="bad_config",
            explanation=(
                "Inventory was configured with an invalid DATABASE_URL env var, "
                "causing startup validation to exit(1) repeatedly."
            ),
        ),
        correct_fix=CorrectFix(action="rollback_deployment", target_service="inventory"),
        expected_symptoms=[
            "shop-inventory stays Restarting/unhealthy with rising RestartCount",
            "inventory logs show 'Invalid DATABASE_URL configuration; service cannot start'",
            "frontend /products and /buy fail with HTTP 502/503",
        ],
        env_overrides={
            "DATABASE_URL": "tcp://postgres:5432/shop",
        },
        rebuild_service=True,
        expects_unhealthy=True,
    ),
    "slow_dependency": FaultSpec(
        name="slow_dependency",
        description="Add 2500ms latency to payments /charge to slow down checkout and frontend.",
        affected_service="payments",
        root_cause=RootCause(
            category="slow_dependency",
            explanation=(
                "Payments /charge has 2500ms artificial delay enabled, inflating "
                "end-to-end purchase latency across checkout and frontend."
            ),
        ),
        correct_fix=CorrectFix(action="rollback_deployment", target_service="payments"),
        expected_symptoms=[
            "http_request_duration_seconds spikes above 2.5s on payments, checkout, and frontend",
            "payments logs contain 'Upstream card processor response latency elevated'",
            "Purchase requests complete slowly while /health remains 200 ok",
        ],
        env_overrides={
            "PAYMENT_GATEWAY_DELAY_MS": "2500",
        },
        rebuild_service=True,
    ),
    "traffic_spike": FaultSpec(
        name="traffic_spike",
        description="Sharply increase loadgen request rate (interval 1.0s -> 0.02s).",
        affected_service="frontend",
        override_service="loadgen",
        root_cause=RootCause(
            category="traffic_spike",
            explanation=(
                "Load generator interval dropped from 1.0s to 0.02s, creating a sharp "
                "request surge against frontend and downstream services."
            ),
        ),
        correct_fix=CorrectFix(action="scale_service", target_service="frontend"),
        expected_symptoms=[
            "http_requests_total rate surges across frontend, inventory, checkout, and payments",
            "loadgen emits rapid transaction logs (~25-50x normal rate)",
            "Elevated CPU usage and higher request volume on frontend",
        ],
        env_overrides={
            "LOADGEN_INTERVAL_SECONDS": "0.02",
        },
        rebuild_service=False,
    ),
    "bad_deploy_5xx": FaultSpec(
        name="bad_deploy_5xx",
        description="Deploy frontend v2.0.0 returning elevated HTTP 500 errors on /buy.",
        affected_service="frontend",
        root_cause=RootCause(
            category="bad_deploy",
            explanation=(
                "Frontend v2.0.0 introduced a regression causing 70% of POST /buy "
                "requests to fail with HTTP 500."
            ),
        ),
        correct_fix=CorrectFix(action="rollback_deployment", target_service="frontend"),
        expected_symptoms=[
            "frontend /version returns v2.0.0 and service_info has version='v2.0.0'",
            "http_request_errors_total{service='frontend',status='500'} rises rapidly",
            "frontend logs show 'Failed to process purchase request' and HTTP 500 errors on /buy",
        ],
        env_overrides={
            "SERVICE_VERSION": "v2.0.0",
            "PURCHASE_ERROR_RATE": "0.7",
        },
        image_version="v2.0.0",
        rebuild_service=True,
    ),
}


def list_faults() -> list[FaultSpec]:
    """Return all registered fault specs in deterministic order."""
    return list(FAULTS.values())


def get_fault(fault_name: str) -> FaultSpec:
    """Look up a fault by name or raise a helpful ValueError."""
    if fault_name not in FAULTS:
        valid = ", ".join(FAULTS.keys())
        raise ValueError(f"Unknown fault '{fault_name}'. Available faults: {valid}")
    return FAULTS[fault_name]
