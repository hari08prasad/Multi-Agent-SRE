"""Phase 4 config, allowlists, and runtime settings for the approval service."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from agentic_sre.models import ActionType, Service

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
DATA_DIR = PACKAGE_DIR / "data"

DEFAULT_DB_PATH = DATA_DIR / "incidents.db"
DEFAULT_AUDIT_PATH = DATA_DIR / "audit.jsonl"
DEFAULT_KILL_SWITCH_PATH = DATA_DIR / "kill_switch.flag"
DEFAULT_BASE_COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"

COMPOSE_PROJECT_NAME = "agentic-sre"

# Only these 4 allowlisted actions from agentic_sre.models.ActionType may ever run.
ALLOWED_ACTIONS: frozenset[ActionType] = frozenset(
    {
        ActionType.RESTART_SERVICE,
        ActionType.ROLLBACK_DEPLOYMENT,
        ActionType.SCALE_SERVICE,
        ActionType.CLEAR_CACHE,
    }
)

# Only the 4 shop application microservices are actionable; loadgen and postgres are excluded.
ACTIONABLE_SERVICES: frozenset[Service] = frozenset(
    {
        Service.FRONTEND,
        Service.CHECKOUT,
        Service.INVENTORY,
        Service.PAYMENTS,
    }
)

DEFAULT_SERVICE_PORTS: dict[str, int] = {
    "frontend": 8000,
    "inventory": 8001,
    "payments": 8002,
    "checkout": 8003,
}

# Upstream callers that depend on each service (polled together during verification).
SERVICE_CALLERS: dict[str, tuple[str, ...]] = {
    "payments": ("checkout", "frontend"),
    "inventory": ("checkout", "frontend"),
    "checkout": ("frontend",),
    "frontend": (),
}

DEFAULT_APPROVAL_TTL_SECONDS = 600  # 10 minutes
MAX_EXECUTIONS_PER_SERVICE_PER_HOUR = 3
MAX_CONCURRENT_EXECUTIONS = 1
MAX_SCALE_REPLICAS = 3

DEFAULT_VERIFICATION_WINDOW_SECONDS = 90
DEFAULT_VERIFICATION_POLL_SECONDS = 5


@dataclass(frozen=True)
class ApprovalSettings:
    """Configurable paths and safety limits for ApprovalService."""

    db_path: Path = DEFAULT_DB_PATH
    audit_path: Path = DEFAULT_AUDIT_PATH
    kill_switch_path: Path = DEFAULT_KILL_SWITCH_PATH
    base_compose_path: Path = DEFAULT_BASE_COMPOSE_PATH
    compose_project_name: str = COMPOSE_PROJECT_NAME
    approval_ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS
    max_executions_per_service_per_hour: int = MAX_EXECUTIONS_PER_SERVICE_PER_HOUR
    max_scale_replicas: int = MAX_SCALE_REPLICAS
    verification_window_seconds: int = DEFAULT_VERIFICATION_WINDOW_SECONDS
    verification_poll_seconds: int = DEFAULT_VERIFICATION_POLL_SECONDS
    action_timeout_seconds: int = 90
    service_urls: dict[str, dict[str, str]] = field(
        default_factory=lambda: {
            svc: {
                "health": f"http://127.0.0.1:{port}/health",
                "metrics": f"http://127.0.0.1:{port}/metrics",
            }
            for svc, port in DEFAULT_SERVICE_PORTS.items()
        }
    )
