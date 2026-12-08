"""Deterministic fixture generator for Phase 3 file-based incident cases.

Generates opaque cases across two evaluation splits:
- DEV set: seeds 1-3 per fault (varying onset, load, noise) + 1 healthy baseline +
  3 decoy cases + 1 noisy-healthy case + 1 overlapping-problems case (24 cases).
- HELD-OUT set: seeds 11-15 per fault + 3 noisy healthy baselines (33 cases).

Uses fixed random seeds and emits realistic top-level JSON logs matching
`services/common/logging_utils.py`, with zero root-cause giveaway words.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentic_sre.config import CASES_DIR, DATA_DIR
from agentic_sre.models import Service

BASE_SEED = 20261201
STEP_SECONDS = 15
NUM_BUCKETS = 40  # 40 * 15s = 600s = 10 minutes
QUIET_BUCKETS = 12  # Default quiet period (3 minutes)
MIB = 1024 * 1024
DEFAULT_MEM_LIMIT = 256 * MIB
LOADGEN_MEM_LIMIT = 128 * MIB

FAULT_NAMES: tuple[str, ...] = (
    "bad_deploy_5xx",
    "memory_leak",
    "db_pool_exhaustion",
    "slow_dependency",
    "crash_loop",
    "traffic_spike",
)


@dataclass(frozen=True)
class CaseRecipe:
    """Internal recipe describing how to synthesize one deterministic case."""

    case_id: str
    scenario: str
    split: str  # "dev" | "held_out"
    seed: int
    case_kind: str  # "standard" | "healthy" | "decoy" | "noisy_healthy" | "overlapping"
    description: str
    onset_bucket: int = QUIET_BUCKETS
    load_multiplier: float = 1.0
    noise_level: float = 1.0
    decoy_variant: str | None = None
    secondary_scenario: str | None = None
    secondary_onset_bucket: int | None = None


def _build_recipes() -> list[CaseRecipe]:
    recipes: list[CaseRecipe] = []

    # 1. Original 7 baseline/dev cases (seed=1) kept at case_a1..case_a7.
    a_specs = [
        ("case_a1", "bad_deploy_5xx", "Frontend v2.0.0 returning elevated HTTP 500s on /buy."),
        ("case_a2", "healthy", "Healthy baseline traffic with normal latency and zero restarts."),
        ("case_a3", "memory_leak", "Payments memory climbs to 160 MiB limit and OOM-restarts."),
        ("case_a4", "db_pool_exhaustion", "Checkout v2.0.0 DB_POOL_SIZE=1 times out under load."),
        ("case_a5", "slow_dependency", "Payments /charge latency elevated to ~2.5s."),
        ("case_a6", "crash_loop", "Inventory misconfigured DATABASE_URL fails startup repeatedly."),
        ("case_a7", "traffic_spike", "Loadgen interval 0.02s creates a multi-service traffic surge."),
    ]
    for cid, scenario, desc in a_specs:
        recipes.append(
            CaseRecipe(
                case_id=cid,
                scenario=scenario,
                split="dev",
                seed=1,
                case_kind="healthy" if scenario == "healthy" else "standard",
                description=desc,
            )
        )

    # 2. Additional DEV cases: seeds 2 & 3 per fault with varying start, load, and noise.
    dev_idx = 1
    for seed in (2, 3):
        for fault in FAULT_NAMES:
            cid = f"case_b{dev_idx:02d}"
            dev_idx += 1
            onset = 10 if seed == 2 else 15
            load_mult = 0.8 if seed == 2 else 1.35
            noise = 1.2 if seed == 2 else 1.4
            recipes.append(
                CaseRecipe(
                    case_id=cid,
                    scenario=fault,
                    split="dev",
                    seed=seed,
                    case_kind="standard",
                    description=f"DEV {fault} (seed={seed}, onset_bucket={onset}, load={load_mult}x).",
                    onset_bucket=onset,
                    load_multiplier=load_mult,
                    noise_level=noise,
                )
            )

    # 3. Three decoy cases in DEV: unrelated recent changes before a different real fault.
    recipes.extend(
        [
            CaseRecipe(
                case_id=f"case_b{dev_idx:02d}",
                scenario="memory_leak",
                split="dev",
                seed=4,
                case_kind="decoy",
                description="Decoy: frontend config/version bump precedes payments memory growth (no payments change logged).",
                onset_bucket=13,
                load_multiplier=1.1,
                noise_level=1.1,
                decoy_variant="frontend_before_payments_mem",
            ),
            CaseRecipe(
                case_id=f"case_b{dev_idx + 1:02d}",
                scenario="db_pool_exhaustion",
                split="dev",
                seed=5,
                case_kind="decoy",
                description="Decoy: inventory resource limit change precedes checkout DB pool timeouts.",
                onset_bucket=14,
                load_multiplier=1.15,
                noise_level=1.2,
                decoy_variant="inventory_before_checkout_db",
            ),
            CaseRecipe(
                case_id=f"case_b{dev_idx + 2:02d}",
                scenario="bad_deploy_5xx",
                split="dev",
                seed=6,
                case_kind="decoy",
                description="Decoy: payments config tweak precedes frontend 500s (no frontend change logged).",
                onset_bucket=12,
                load_multiplier=1.0,
                noise_level=1.1,
                decoy_variant="payments_before_frontend_5xx",
            ),
        ]
    )
    dev_idx += 3

    # 4. Noisy-healthy case in DEV (short harmless blip, must NOT open an incident).
    recipes.append(
        CaseRecipe(
            case_id=f"case_b{dev_idx:02d}",
            scenario="healthy",
            split="dev",
            seed=7,
            case_kind="noisy_healthy",
            description="Noisy healthy baseline with single-bucket latency blip and minor GC jitter.",
            load_multiplier=1.15,
            noise_level=1.8,
        )
    )
    dev_idx += 1

    # 5. Overlapping-problems case in DEV: slow_dependency starts first, traffic_spike overlaps later.
    recipes.append(
        CaseRecipe(
            case_id=f"case_b{dev_idx:02d}",
            scenario="slow_dependency",
            split="dev",
            seed=8,
            case_kind="overlapping",
            description="Overlapping: payments slow_dependency starts at bucket 10, followed by traffic_spike at bucket 20.",
            onset_bucket=10,
            load_multiplier=1.0,
            noise_level=1.1,
            secondary_scenario="traffic_spike",
            secondary_onset_bucket=20,
        )
    )

    # 6. HELD-OUT set: seeds 11-15 per fault + 3 noisy healthy baselines (never tuned on).
    held_idx = 1
    for seed in range(11, 16):
        rng_meta = random.Random(BASE_SEED + seed * 997)
        for fault in FAULT_NAMES:
            cid = f"case_c{held_idx:02d}"
            held_idx += 1
            onset = rng_meta.randint(9, 17)
            load_mult = round(rng_meta.uniform(0.75, 1.5), 2)
            noise = round(rng_meta.uniform(0.7, 1.6), 2)
            recipes.append(
                CaseRecipe(
                    case_id=cid,
                    scenario=fault,
                    split="held_out",
                    seed=seed,
                    case_kind="standard",
                    description=f"HELD-OUT {fault} (seed={seed}).",
                    onset_bucket=onset,
                    load_multiplier=load_mult,
                    noise_level=noise,
                )
            )

    for h_offset, seed in enumerate((11, 12, 13)):
        cid = f"case_c{held_idx:02d}"
        held_idx += 1
        recipes.append(
            CaseRecipe(
                case_id=cid,
                scenario="healthy",
                split="held_out",
                seed=seed,
                case_kind="noisy_healthy" if h_offset == 2 else "healthy",
                description=f"HELD-OUT healthy baseline (seed={seed}).",
                load_multiplier=1.0 + 0.15 * h_offset,
                noise_level=0.8 + 0.45 * h_offset,
            )
        )

    return recipes


_TRACEBACK_BUY_KEYERROR = (
    "Traceback (most recent call last):\n"
    '  File "/app/services/frontend/main.py", line 84, in buy_item\n'
    '    token = payload_context["checkout_token"]\n'
    "KeyError: 'checkout_token'"
)

_TRACEBACK_DB_POOL_TIMEOUT = (
    "Traceback (most recent call last):\n"
    '  File "/app/services/checkout/main.py", line 159, in create_order\n'
    "    with get_db_connection() as conn:\n"
    '  File "/app/services/checkout/main.py", line 72, in get_db_connection\n'
    "    conn = pool.get(timeout=DB_POOL_TIMEOUT_SECONDS)\n"
    "psycopg.errors.PoolTimeout: connection pool timeout after 2.50s"
)

_TRACEBACK_INVENTORY_STARTUP = (
    "Traceback (most recent call last):\n"
    '  File "/app/services/inventory/main.py", line 61, in <module>\n'
    '    validate_database_url(DATABASE_URL)\n'
    "ValueError: Unsupported database scheme 'tcp' in DATABASE_URL"
)


def _new_metric_dict() -> dict[str, dict[str, list[dict[str, Any]]]]:
    metric_names = (
        "http_requests_total",
        "http_request_errors_total",
        "http_request_duration_seconds",
        "process_memory_bytes",
        "restart_count",
        "memory_limit_bytes",
    )
    return {svc.value: {name: [] for name in metric_names} for svc in Service}


def _append_point(
    services_metrics: dict[str, dict[str, list[dict[str, Any]]]],
    service: Service,
    metric_name: str,
    ts: datetime,
    value: float,
) -> None:
    services_metrics[service.value][metric_name].append(
        {"timestamp": ts.isoformat(), "value": round(value, 4), "labels": {"service": service.value}}
    )


def _log_entry(
    ts: datetime,
    service: Service,
    level: str,
    message: str,
    trace_id: str,
    *,
    status_code: int | None = None,
    method: str | None = None,
    path: str | None = None,
    duration_ms: float | None = None,
    exception: str | None = None,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "timestamp": ts.isoformat(),
        "service": service.value,
        "level": level,
        "message": message,
        "trace_id": trace_id,
    }
    if status_code is not None:
        payload["status_code"] = status_code
    if method is not None:
        payload["method"] = method
    if path is not None:
        payload["path"] = path
    if duration_ms is not None:
        payload["duration_ms"] = round(duration_ms, 2)
    if exception is not None:
        payload["exception"] = exception
    if fields:
        # Match services/common/logging_utils.py JsonLogFormatter by flattening extra fields.
        payload.update(fields)
    return payload


def _make_trace_id(rng: random.Random) -> str:
    return f"{rng.getrandbits(64):016x}"


def _build_changes_for_recipe(
    recipe: CaseRecipe,
    incident_start_ts: datetime,
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    scenario = recipe.scenario

    if recipe.decoy_variant == "frontend_before_payments_mem":
        changes.append(
            {
                "timestamp": (incident_start_ts - timedelta(seconds=90)).isoformat(),
                "service": "frontend",
                "change_type": "version",
                "summary": "frontend version v1.0.0 -> v1.0.1",
                "before": "v1.0.0",
                "after": "v1.0.1",
            }
        )
        return changes

    if recipe.decoy_variant == "inventory_before_checkout_db":
        changes.append(
            {
                "timestamp": (incident_start_ts - timedelta(seconds=60)).isoformat(),
                "service": "inventory",
                "change_type": "resource_limit",
                "summary": "inventory memory limit 256m -> 384m",
                "before": "256m",
                "after": "384m",
            }
        )
        changes.append(
            {
                "timestamp": incident_start_ts.isoformat(),
                "service": "checkout",
                "change_type": "config",
                "summary": "checkout env var DB_POOL_SIZE changed 5 -> 1",
                "before": "5",
                "after": "1",
            }
        )
        return changes

    if recipe.decoy_variant == "payments_before_frontend_5xx":
        changes.append(
            {
                "timestamp": (incident_start_ts - timedelta(seconds=30)).isoformat(),
                "service": "payments",
                "change_type": "config",
                "summary": "payments env var PAYMENT_RETRY_MAX changed 2 -> 3",
                "before": "2",
                "after": "3",
            }
        )
        return changes

    if scenario == "bad_deploy_5xx":
        changes.append(
            {
                "timestamp": incident_start_ts.isoformat(),
                "service": "frontend",
                "change_type": "version",
                "summary": "frontend version v1.0.0 -> v2.0.0",
                "before": "v1.0.0",
                "after": "v2.0.0",
            }
        )
    elif scenario == "memory_leak":
        changes.append(
            {
                "timestamp": incident_start_ts.isoformat(),
                "service": "payments",
                "change_type": "resource_limit",
                "summary": "payments memory limit 256m -> 160m",
                "before": "256m",
                "after": "160m",
            }
        )
        changes.append(
            {
                "timestamp": (incident_start_ts + timedelta(seconds=2)).isoformat(),
                "service": "payments",
                "change_type": "config",
                "summary": "payments env var CACHE_WORKER_ENABLED changed false -> true",
                "before": "false",
                "after": "true",
            }
        )
    elif scenario == "db_pool_exhaustion":
        changes.append(
            {
                "timestamp": incident_start_ts.isoformat(),
                "service": "checkout",
                "change_type": "version",
                "summary": "checkout version v1.0.0 -> v2.0.0",
                "before": "v1.0.0",
                "after": "v2.0.0",
            }
        )
        changes.append(
            {
                "timestamp": (incident_start_ts + timedelta(seconds=1)).isoformat(),
                "service": "checkout",
                "change_type": "config",
                "summary": "checkout env var DB_POOL_SIZE changed 5 -> 1",
                "before": "5",
                "after": "1",
            }
        )
    elif scenario == "slow_dependency":
        changes.append(
            {
                "timestamp": incident_start_ts.isoformat(),
                "service": "payments",
                "change_type": "config",
                "summary": "payments env var PAYMENT_GATEWAY_DELAY_MS changed 0 -> 2500",
                "before": "0",
                "after": "2500",
            }
        )
    elif scenario == "crash_loop":
        changes.append(
            {
                "timestamp": incident_start_ts.isoformat(),
                "service": "inventory",
                "change_type": "config",
                "summary": "inventory env var DATABASE_URL changed postgresql://shopuser:shoppass@postgres:5432/shop -> tcp://postgres:5432/shop",
                "before": "postgresql://shopuser:shoppass@postgres:5432/shop",
                "after": "tcp://postgres:5432/shop",
            }
        )
    elif scenario == "traffic_spike":
        changes.append(
            {
                "timestamp": incident_start_ts.isoformat(),
                "service": "loadgen",
                "change_type": "config",
                "summary": "loadgen env var LOADGEN_INTERVAL_SECONDS changed 1.0 -> 0.02",
                "before": "1.0",
                "after": "0.02",
            }
        )

    if recipe.secondary_scenario == "traffic_spike" and recipe.secondary_onset_bucket is not None:
        sec_ts = incident_start_ts + timedelta(
            seconds=(recipe.secondary_onset_bucket - recipe.onset_bucket) * STEP_SECONDS
        )
        changes.append(
            {
                "timestamp": sec_ts.isoformat(),
                "service": "loadgen",
                "change_type": "config",
                "summary": "loadgen env var LOADGEN_INTERVAL_SECONDS changed 1.0 -> 0.02",
                "before": "1.0",
                "after": "0.02",
            }
        )

    return changes


def _build_case_data(
    recipe: CaseRecipe,
    case_index: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(BASE_SEED + recipe.seed * 1009 + case_index * 37)
    start_ts = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc) + timedelta(hours=case_index)
    services_metrics = _new_metric_dict()
    logs: list[dict[str, Any]] = []

    incident_start_ts = start_ts + timedelta(seconds=recipe.onset_bucket * STEP_SECONDS)
    changes = _build_changes_for_recipe(recipe, incident_start_ts)
    skus = ("laptop", "headphones", "keyboard", "mug")

    restarts = {svc: 0 for svc in Service}
    payments_mem_mib = 65.0
    noise = recipe.noise_level

    for idx in range(NUM_BUCKETS):
        ts = start_ts + timedelta(seconds=idx * STEP_SECONDS)
        active = recipe.scenario != "healthy" and idx >= recipe.onset_bucket
        secondary_active = (
            recipe.secondary_scenario == "traffic_spike"
            and recipe.secondary_onset_bucket is not None
            and idx >= recipe.secondary_onset_bucket
        )

        base_buys = max(8, round(15 * recipe.load_multiplier) + rng.randint(-2, 2))
        base_products = max(8, round(15 * recipe.load_multiplier) + rng.randint(-2, 2))

        req_counts = {
            Service.FRONTEND: float(base_buys + base_products),
            Service.INVENTORY: float(base_buys + base_products),
            Service.CHECKOUT: float(base_buys),
            Service.PAYMENTS: float(base_buys),
            Service.LOADGEN: 0.0,
        }
        err_counts = {svc: 0.0 for svc in Service}
        p95_lat = {
            Service.FRONTEND: 0.075 + rng.uniform(0.0, 0.04 * noise),
            Service.INVENTORY: 0.025 + rng.uniform(0.0, 0.02 * noise),
            Service.CHECKOUT: 0.055 + rng.uniform(0.0, 0.03 * noise),
            Service.PAYMENTS: 0.030 + rng.uniform(0.0, 0.02 * noise),
            Service.LOADGEN: 0.0,
        }
        mem_bytes = {
            Service.FRONTEND: (68.0 + rng.uniform(-0.8 * noise, 0.8 * noise)) * MIB,
            Service.INVENTORY: (62.0 + rng.uniform(-0.6 * noise, 0.6 * noise)) * MIB,
            Service.CHECKOUT: (70.0 + rng.uniform(-0.8 * noise, 0.8 * noise)) * MIB,
            Service.PAYMENTS: (65.0 + rng.uniform(-0.6 * noise, 0.6 * noise)) * MIB,
            Service.LOADGEN: (40.0 + rng.uniform(-0.4 * noise, 0.4 * noise)) * MIB,
        }
        mem_limits = {
            Service.FRONTEND: float(DEFAULT_MEM_LIMIT),
            Service.INVENTORY: float(DEFAULT_MEM_LIMIT),
            Service.CHECKOUT: float(DEFAULT_MEM_LIMIT),
            Service.PAYMENTS: float(DEFAULT_MEM_LIMIT),
            Service.LOADGEN: float(LOADGEN_MEM_LIMIT),
        }

        if recipe.scenario == "healthy" and idx == 22:
            p95_lat[Service.FRONTEND] = 0.29

        # Noisy-healthy: single-bucket latency blip + isolated 500 + mild GC wobble (never sustained).
        if recipe.case_kind == "noisy_healthy":
            if idx == 18:
                p95_lat[Service.FRONTEND] = 1.25  # 1 bucket only (detector requires 2 consecutive)
            if idx == 27:
                err_counts[Service.FRONTEND] = 2.0  # ~2% over 3-bucket window (below 5% threshold)
            if 10 <= idx <= 14:
                mem_bytes[Service.PAYMENTS] = (65.0 + (idx - 10) * 1.4) * MIB

        if active:
            if recipe.scenario == "bad_deploy_5xx":
                failed_buys = round(base_buys * 0.72)
                succeeded_buys = max(1, base_buys - failed_buys)
                err_counts[Service.FRONTEND] = float(failed_buys)
                req_counts[Service.CHECKOUT] = float(succeeded_buys)
                req_counts[Service.PAYMENTS] = float(succeeded_buys)
                req_counts[Service.INVENTORY] = float(base_products + succeeded_buys)

            elif recipe.scenario == "memory_leak":
                mem_limits[Service.PAYMENTS] = float(160 * MIB)
                payments_mem_mib += 16.0 + rng.uniform(-0.4, 0.6)
                if payments_mem_mib >= 159.0:
                    restarts[Service.PAYMENTS] += 1
                    payments_mem_mib = 65.0
                    err_counts[Service.CHECKOUT] = float(max(2, round(base_buys * 0.3)))
                    err_counts[Service.FRONTEND] = float(max(2, round(base_buys * 0.3)))
                    p95_lat[Service.CHECKOUT] = 0.45
                    p95_lat[Service.FRONTEND] = 0.50
                mem_bytes[Service.PAYMENTS] = payments_mem_mib * MIB

            elif recipe.scenario == "db_pool_exhaustion":
                failed_orders = max(6, round(base_buys * 0.85))
                err_counts[Service.CHECKOUT] = float(failed_orders)
                err_counts[Service.FRONTEND] = float(failed_orders)
                p95_lat[Service.CHECKOUT] = 2.55 + rng.uniform(0.02, 0.18)
                p95_lat[Service.FRONTEND] = 2.62 + rng.uniform(0.02, 0.18)

            elif recipe.scenario == "slow_dependency":
                p95_lat[Service.PAYMENTS] = 2.52 + rng.uniform(0.01, 0.08)
                p95_lat[Service.CHECKOUT] = 2.58 + rng.uniform(0.02, 0.09)
                p95_lat[Service.FRONTEND] = 2.63 + rng.uniform(0.02, 0.10)

            elif recipe.scenario == "crash_loop":
                restarts[Service.INVENTORY] += 1 if (idx - recipe.onset_bucket) % 2 == 0 else 0
                req_counts[Service.INVENTORY] = 0.0
                req_counts[Service.PAYMENTS] = 0.0
                req_counts[Service.CHECKOUT] = float(base_buys)
                err_counts[Service.CHECKOUT] = float(base_buys)
                err_counts[Service.FRONTEND] = float(base_buys + base_products)
                p95_lat[Service.FRONTEND] = 0.18
                p95_lat[Service.CHECKOUT] = 0.12

            elif recipe.scenario == "traffic_spike":
                mult = 28.0 + rng.uniform(-2.0, 3.0)
                req_counts[Service.FRONTEND] = round((base_buys + base_products) * mult)
                req_counts[Service.INVENTORY] = round((base_buys + base_products) * mult)
                req_counts[Service.CHECKOUT] = round(base_buys * mult)
                req_counts[Service.PAYMENTS] = round(base_buys * mult)
                p95_lat[Service.FRONTEND] = 0.34 + rng.uniform(0.0, 0.12)
                p95_lat[Service.CHECKOUT] = 0.29 + rng.uniform(0.0, 0.10)
                p95_lat[Service.INVENTORY] = 0.14 + rng.uniform(0.0, 0.05)
                p95_lat[Service.PAYMENTS] = 0.12 + rng.uniform(0.0, 0.05)
                err_counts[Service.FRONTEND] = float(rng.randint(1, 5))

        if secondary_active:
            mult = 22.0 + rng.uniform(-2.0, 2.0)
            req_counts[Service.FRONTEND] = round((base_buys + base_products) * mult)
            req_counts[Service.INVENTORY] = round((base_buys + base_products) * mult)
            req_counts[Service.CHECKOUT] = round(base_buys * mult)
            req_counts[Service.PAYMENTS] = round(base_buys * mult)

        for svc in Service:
            _append_point(services_metrics, svc, "http_requests_total", ts, req_counts[svc])
            _append_point(services_metrics, svc, "http_request_errors_total", ts, err_counts[svc])
            _append_point(services_metrics, svc, "http_request_duration_seconds", ts, p95_lat[svc])
            _append_point(services_metrics, svc, "process_memory_bytes", ts, mem_bytes[svc])
            _append_point(services_metrics, svc, "restart_count", ts, float(restarts[svc]))
            _append_point(services_metrics, svc, "memory_limit_bytes", ts, mem_limits[svc])

        trace_ok = _make_trace_id(rng)
        sku = rng.choice(skus)
        logs.append(
            _log_entry(
                ts + timedelta(seconds=1),
                Service.LOADGEN,
                "INFO",
                "Completed shop transaction",
                trace_ok,
                fields={"sku": sku, "products_status": 200, "buy_status": 200},
            )
        )
        if not (active and recipe.scenario == "crash_loop"):
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=2),
                    Service.FRONTEND,
                    "INFO",
                    "Buy request received",
                    trace_ok,
                    fields={"sku": sku, "quantity": 1},
                )
            )
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=2, milliseconds=40),
                    Service.INVENTORY,
                    "INFO",
                    "Reserved stock",
                    trace_ok,
                    fields={"sku": sku, "quantity": 1, "remaining_stock": 99500 - idx},
                )
            )

        if active and recipe.scenario == "bad_deploy_5xx":
            for err_i in range(3):
                tid = _make_trace_id(rng)
                err_ts = ts + timedelta(seconds=3 + err_i * 3)
                exc = _TRACEBACK_BUY_KEYERROR if err_i == 0 else None
                logs.append(
                    _log_entry(
                        err_ts,
                        Service.FRONTEND,
                        "ERROR",
                        "Failed to process purchase request",
                        tid,
                        status_code=500,
                        method="POST",
                        path="/buy",
                        duration_ms=12.4 + rng.uniform(0.0, 5.0),
                        exception=exc,
                        fields={"sku": rng.choice(skus), "version": "v2.0.0"},
                    )
                )
                logs.append(
                    _log_entry(
                        err_ts + timedelta(milliseconds=5),
                        Service.FRONTEND,
                        "ERROR",
                        "POST /buy -> 500",
                        tid,
                        status_code=500,
                        method="POST",
                        path="/buy",
                        duration_ms=14.0,
                    )
                )

        elif active and recipe.scenario == "memory_leak":
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=4),
                    Service.PAYMENTS,
                    "INFO",
                    "Response cache entry stored",
                    _make_trace_id(rng),
                    fields={"cache_entries": (idx - recipe.onset_bucket + 1) * 18},
                )
            )
            if err_counts[Service.CHECKOUT] > 0:
                tid = _make_trace_id(rng)
                logs.append(
                    _log_entry(
                        ts + timedelta(seconds=6),
                        Service.CHECKOUT,
                        "ERROR",
                        "POST /orders -> 502",
                        tid,
                        status_code=502,
                        method="POST",
                        path="/orders",
                        duration_ms=215.0,
                    )
                )
                logs.append(
                    _log_entry(
                        ts + timedelta(seconds=6, milliseconds=10),
                        Service.FRONTEND,
                        "ERROR",
                        "Upstream connection failed",
                        tid,
                        status_code=503,
                        method="POST",
                        path="/buy",
                        duration_ms=220.0,
                        fields={"url": "http://checkout:8003/orders"},
                    )
                )

        elif active and recipe.scenario == "db_pool_exhaustion":
            for err_i in range(2):
                tid = _make_trace_id(rng)
                err_ts = ts + timedelta(seconds=4 + err_i * 5)
                exc = _TRACEBACK_DB_POOL_TIMEOUT if err_i == 0 else None
                logs.append(
                    _log_entry(
                        err_ts,
                        Service.CHECKOUT,
                        "ERROR",
                        "Timed out waiting for database connection from pool",
                        tid,
                        status_code=503,
                        method="POST",
                        path="/orders",
                        duration_ms=2510.0 + rng.uniform(5.0, 90.0),
                        exception=exc,
                        fields={"pool_size": 1, "timeout_seconds": 2.5},
                    )
                )
                logs.append(
                    _log_entry(
                        err_ts + timedelta(milliseconds=10),
                        Service.FRONTEND,
                        "ERROR",
                        "POST /buy -> 502",
                        tid,
                        status_code=502,
                        method="POST",
                        path="/buy",
                        duration_ms=2540.0 + rng.uniform(5.0, 90.0),
                    )
                )

        elif active and recipe.scenario == "slow_dependency":
            tid = _make_trace_id(rng)
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=5),
                    Service.PAYMENTS,
                    "WARNING",
                    "Upstream card processor response latency elevated",
                    tid,
                    status_code=200,
                    method="POST",
                    path="/charge",
                    duration_ms=2515.0 + rng.uniform(0.0, 50.0),
                    fields={"order_ref": f"ord_{tid[:10]}"},
                )
            )
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=5, milliseconds=30),
                    Service.CHECKOUT,
                    "INFO",
                    "POST /orders -> 200",
                    tid,
                    status_code=200,
                    method="POST",
                    path="/orders",
                    duration_ms=2560.0 + rng.uniform(0.0, 60.0),
                )
            )

        elif active and recipe.scenario == "crash_loop":
            tid = _make_trace_id(rng)
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=3),
                    Service.INVENTORY,
                    "ERROR",
                    "Invalid DATABASE_URL configuration; service cannot start",
                    "-",
                    exception=_TRACEBACK_INVENTORY_STARTUP if idx % 3 == 0 else None,
                    fields={"database_url": "tcp://postgres:5432/shop"},
                )
            )
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=4),
                    Service.FRONTEND,
                    "ERROR",
                    "Upstream connection failed",
                    tid,
                    status_code=503,
                    method="GET",
                    path="/products",
                    duration_ms=14.2,
                    fields={"url": "http://inventory:8001/products"},
                )
            )
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=5),
                    Service.CHECKOUT,
                    "ERROR",
                    "POST /orders -> 502",
                    tid,
                    status_code=502,
                    method="POST",
                    path="/orders",
                    duration_ms=18.5,
                )
            )

        elif active and recipe.scenario == "traffic_spike":
            for burst_i in range(3):
                tid = _make_trace_id(rng)
                burst_ts = ts + timedelta(seconds=2 + burst_i * 4)
                logs.append(
                    _log_entry(
                        burst_ts,
                        Service.LOADGEN,
                        "INFO",
                        "Completed shop transaction",
                        tid,
                        fields={"sku": rng.choice(skus), "products_status": 200, "buy_status": 200},
                    )
                )
                logs.append(
                    _log_entry(
                        burst_ts + timedelta(milliseconds=30),
                        Service.FRONTEND,
                        "INFO",
                        "POST /buy -> 200",
                        tid,
                        status_code=200,
                        method="POST",
                        path="/buy",
                        duration_ms=290.0 + rng.uniform(0.0, 90.0),
                    )
                )
        else:
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=2, milliseconds=70),
                    Service.PAYMENTS,
                    "INFO",
                    "Payment authorized",
                    trace_ok,
                    status_code=200,
                    method="POST",
                    path="/charge",
                    duration_ms=26.0 + rng.uniform(0.0, 12.0),
                )
            )
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=2, milliseconds=95),
                    Service.CHECKOUT,
                    "INFO",
                    "Order confirmed",
                    trace_ok,
                    status_code=200,
                    method="POST",
                    path="/orders",
                    duration_ms=58.0 + rng.uniform(0.0, 20.0),
                )
            )

        if secondary_active:
            tid = _make_trace_id(rng)
            logs.append(
                _log_entry(
                    ts + timedelta(seconds=7),
                    Service.LOADGEN,
                    "INFO",
                    "Completed shop transaction",
                    tid,
                    fields={"sku": rng.choice(skus), "products_status": 200, "buy_status": 200},
                )
            )

    metrics_payload = {
        "case_id": recipe.case_id,
        "resolution_seconds": STEP_SECONDS,
        "services": services_metrics,
    }
    return metrics_payload, logs, changes


def generate_all_cases(
    cases_dir: Path = CASES_DIR,
    manifest_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Write all deterministic DEV and HELD-OUT sample cases plus manifest.json."""
    resolved_manifest = manifest_path or (DATA_DIR / "manifest.json")
    cases_dir.mkdir(parents=True, exist_ok=True)
    recipes = _build_recipes()

    # Clean stale case folders if generator is re-run.
    expected_ids = {r.case_id for r in recipes}
    for existing in list(cases_dir.iterdir()):
        if existing.is_dir() and existing.name not in expected_ids:
            for child in existing.iterdir():
                child.unlink()
            existing.rmdir()

    manifest: dict[str, dict[str, Any]] = {}
    for idx, recipe in enumerate(recipes):
        case_dir = cases_dir / recipe.case_id
        case_dir.mkdir(parents=True, exist_ok=True)

        metrics_payload, logs, changes = _build_case_data(recipe, case_index=idx)

        (case_dir / "metrics.json").write_text(
            json.dumps(metrics_payload, separators=(",", ":")),
            encoding="utf-8",
        )
        (case_dir / "logs.jsonl").write_text(
            "\n".join(json.dumps(entry) for entry in logs) + "\n",
            encoding="utf-8",
        )
        (case_dir / "changes.json").write_text(
            json.dumps({"case_id": recipe.case_id, "changes": changes}, indent=2) + "\n",
            encoding="utf-8",
        )
        manifest[recipe.case_id] = {
            "scenario": recipe.scenario,
            "split": recipe.split,
            "seed": recipe.seed,
            "case_kind": recipe.case_kind,
            "onset_bucket": recipe.onset_bucket,
            "description": recipe.description,
        }

    resolved_manifest.write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


if __name__ == "__main__":
    generate_all_cases()
