"""Pydantic models for Phase 4 incidents, executions, verifications, and audit entries."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agentic_sre.models import ActionType, Diagnosis


class IncidentStatus(str, Enum):
    """Lifecycle states for an approval-tracked incident."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTING = "executing"
    EXECUTED = "executed"
    VERIFYING = "verifying"
    RECOVERED = "recovered"
    NOT_RECOVERED = "not_recovered"
    FAILED = "failed"
    EXPIRED = "expired"


class VerificationOutcome(str, Enum):
    """Post-action health verification outcomes."""

    RECOVERED = "recovered"
    NOT_RECOVERED = "not_recovered"
    INCONCLUSIVE = "inconclusive"


class ExecutionResult(BaseModel):
    """Result returned by an ActionRunner (FakeRunner or DockerComposeRunner)."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    supported: bool = True
    dry_run: bool = False
    action: ActionType
    target_service: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)
    started_at: datetime
    finished_at: datetime
    details: dict[str, Any] = Field(default_factory=dict)


class ServiceBaseline(BaseModel):
    """Earlier healthy metrics for a service used as comparison during verification."""

    model_config = ConfigDict(extra="forbid")

    error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    p95_latency_s: float = Field(default=0.05, ge=0.0)
    restart_count: int = Field(default=0, ge=0)
    memory_bytes: float = Field(default=68_000_000.0, ge=0.0)
    memory_limit_bytes: float = Field(default=256 * 1024 * 1024, gt=0.0)


class VerificationReport(BaseModel):
    """Structured outcome and numbers produced by the post-action Verifier."""

    model_config = ConfigDict(extra="forbid")

    outcome: VerificationOutcome
    service: str = Field(..., min_length=1)
    checked_services: list[str] = Field(default_factory=list)
    window_seconds: float = Field(..., ge=0.0)
    samples_collected: int = Field(..., ge=0)
    baseline: dict[str, float] = Field(default_factory=dict)
    observed: dict[str, float] = Field(default_factory=dict)
    caller_summary: dict[str, dict[str, float]] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)
    escalate_to_human: bool = False
    checked_at: datetime


class IncidentRecord(BaseModel):
    """Stored incident combining Phase 3 Diagnosis with Phase 4 approval/execution state."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    created_at: datetime
    diagnosis: Diagnosis
    status: IncidentStatus = IncidentStatus.PENDING
    action_hash: str | None = None
    approved_by: str | None = None
    approved_at: datetime | None = None
    expires_at: datetime | None = None
    approval_used: bool = False
    rejected_by: str | None = None
    rejection_reason: str | None = None
    dry_run: bool | None = None
    execution_result: ExecutionResult | None = None
    verification_result: VerificationReport | None = None
    escalated: bool = False
    baseline_metrics: dict[str, ServiceBaseline] = Field(default_factory=dict)
    timeline: dict[str, Any] = Field(default_factory=dict)


class AuditEntry(BaseModel):
    """Single hash-chained append-only audit log entry."""

    model_config = ConfigDict(extra="forbid")

    seq: int = Field(..., ge=1)
    timestamp: datetime
    event_type: str = Field(..., min_length=1)
    incident_id: str | None = None
    actor: str = Field(..., min_length=1)
    action_hash: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    prev_hash: str = Field(..., min_length=64, max_length=64)
    entry_hash: str = Field(..., min_length=64, max_length=64)
