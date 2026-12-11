"""Phase 4 human-in-the-loop approval service, safe executor, verifier, and audit log."""

from approval_service.audit import AuditLog, verify_chain
from approval_service.config import (
    ACTIONABLE_SERVICES,
    ALLOWED_ACTIONS,
    ApprovalSettings,
)
from approval_service.models import (
    AuditEntry,
    ExecutionResult,
    IncidentRecord,
    IncidentStatus,
    ServiceBaseline,
    VerificationOutcome,
    VerificationReport,
)
from approval_service.runner import (
    ActionRunner,
    DockerComposeRunner,
    FakeRunner,
    get_container_restart_count,
)
from approval_service.security import (
    ActionHashMismatchError,
    KillSwitch,
    KillSwitchActiveError,
    RateLimitExceededError,
    SafetyError,
    compute_action_hash,
)
from approval_service.service import ApprovalService
from approval_service.verifier import HttpTelemetryProbe, ServicePollSnapshot, Verifier

__all__ = [
    "ACTIONABLE_SERVICES",
    "ALLOWED_ACTIONS",
    "ActionHashMismatchError",
    "ActionRunner",
    "DockerComposeRunner",
    "ApprovalService",
    "ApprovalSettings",
    "AuditEntry",
    "AuditLog",
    "ExecutionResult",
    "FakeRunner",
    "HttpTelemetryProbe",
    "IncidentRecord",
    "IncidentStatus",
    "KillSwitch",
    "KillSwitchActiveError",
    "RateLimitExceededError",
    "SafetyError",
    "ServiceBaseline",
    "ServicePollSnapshot",
    "VerificationOutcome",
    "VerificationReport",
    "Verifier",
    "compute_action_hash",
    "verify_chain",
]
