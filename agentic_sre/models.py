"""Strict Pydantic schemas and enums for Agentic SRE investigation."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Service(str, Enum):
    """Known microservices in the demo shop."""

    FRONTEND = "frontend"
    INVENTORY = "inventory"
    PAYMENTS = "payments"
    CHECKOUT = "checkout"
    LOADGEN = "loadgen"


class ActionType(str, Enum):
    """Allowlisted safe remediation actions (nothing else is permitted)."""

    RESTART_SERVICE = "restart_service"
    ROLLBACK_DEPLOYMENT = "rollback_deployment"
    SCALE_SERVICE = "scale_service"
    CLEAR_CACHE = "clear_cache"


class Severity(str, Enum):
    """Alert and finding severity levels."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class RiskLevel(str, Enum):
    """Operational risk level for a proposed remediation action."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class RootCauseCategory(str, Enum):
    """Generic failure taxonomy used by the coordinator and mock/LLM reasoners."""

    RESOURCE_MEMORY = "resource_memory"
    DB_CONNECTION_POOL = "db_connection_pool"
    BAD_DEPLOY = "bad_deploy"
    CONFIG_ERROR = "config_error"
    DEPENDENCY_LATENCY = "dependency_latency"
    TRAFFIC_OVERLOAD = "traffic_overload"
    UNKNOWN = "unknown"


class InvestigationMode(str, Enum):
    """Execution mode for Phase 6 baseline comparisons."""

    MULTI = "multi"
    SINGLE = "single"
    THRESHOLD = "threshold"


class MetricPoint(BaseModel):
    """Single timestamped numeric metric sample."""

    model_config = ConfigDict(extra="forbid")

    timestamp: datetime
    value: float
    labels: dict[str, str] = Field(default_factory=dict)


class LogEntry(BaseModel):
    """Structured JSON log line matching services/common/logging_utils.py."""

    model_config = ConfigDict(extra="forbid")

    timestamp: datetime
    service: Service
    level: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)
    trace_id: str = "-"
    status_code: int | None = None
    method: str | None = None
    path: str | None = None
    duration_ms: float | None = None
    exception: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _fold_top_level_extra_fields(cls, data: Any) -> Any:
        """Normalize real JsonLogFormatter top-level extra keys into `fields`."""
        if not isinstance(data, dict):
            return data
        known = {
            "timestamp",
            "service",
            "level",
            "message",
            "trace_id",
            "status_code",
            "method",
            "path",
            "duration_ms",
            "exception",
            "fields",
        }
        copied = dict(data)
        merged_fields = dict(copied.get("fields") or {})
        for key in list(copied.keys()):
            if key not in known:
                merged_fields[key] = copied.pop(key)
        if merged_fields:
            copied["fields"] = merged_fields
        return copied


class ChangeEvent(BaseModel):
    """Neutral operational change record (deploy, config, or resource limit)."""

    model_config = ConfigDict(extra="forbid")

    timestamp: datetime
    service: Service
    change_type: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)
    before: str | None = None
    after: str | None = None


class SuspectScore(BaseModel):
    """Detector anomaly score and onset timestamp for a single service."""

    model_config = ConfigDict(extra="forbid")

    service: Service
    score: float = Field(..., ge=0.0)
    onset_at: datetime
    signals: list[str] = Field(default_factory=list)


class Incident(BaseModel):
    """Incident opened by the deterministic rule-based detector."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    case_id: str | None = None
    detected_at: datetime
    trigger_signals: list[str] = Field(..., min_length=1)
    suspected_services: list[Service] = Field(..., min_length=1)
    suspect_scores: list[SuspectScore] = Field(default_factory=list)


class StepTrace(BaseModel):
    """Execution trace record emitted by each graph step for observability/evaluation."""

    model_config = ConfigDict(extra="forbid")

    step: str = Field(..., min_length=1)
    input_summary: str = Field(..., min_length=1)
    output_summary: str = Field(..., min_length=1)
    duration_ms: float = Field(..., ge=0.0)


class Finding(BaseModel):
    """Structured piece of evidence produced by a read-only specialist agent."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    source_agent: str = Field(..., min_length=1)
    service: Service
    signal: str = Field(..., min_length=1)
    severity: Severity
    detail: str = Field(..., min_length=1)
    values: dict[str, Any] = Field(default_factory=dict)


class EvidenceItem(BaseModel):
    """Reference tying a diagnosis claim back to a concrete Finding id."""

    model_config = ConfigDict(extra="forbid")

    finding_id: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)


class ProposedAction(BaseModel):
    """Validated, non-executed remediation proposal from the safe action list."""

    model_config = ConfigDict(extra="forbid")

    action: ActionType
    target_service: Service
    parameters: dict[str, Any] = Field(default_factory=dict)
    risk_level: RiskLevel
    rationale: str = Field(..., min_length=1)


class LLMDiagnosisOutput(BaseModel):
    """Compact structured JSON schema returned by the LLM coordinator (free text last)."""

    model_config = ConfigDict(extra="forbid")

    root_cause_category: RootCauseCategory
    affected_service: Service
    proposed_action: ActionType | None = Field(...)
    target_service: Service | None = Field(...)
    confidence: float = Field(..., ge=0.0, le=1.0)
    evidence_finding_ids: list[str] = Field(...)
    alternatives: list[Annotated[str, Field(max_length=80)]] = Field(..., max_length=3)
    short_rationale: str = Field(..., min_length=1, max_length=200)


class Diagnosis(BaseModel):
    """Final investigation output produced by the coordinator."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(..., min_length=1)
    affected_service: Service
    root_cause_category: RootCauseCategory
    summary: str = Field(..., min_length=1)
    confidence: float = Field(..., ge=0.0, le=1.0)
    rule_evidence_score: float | None = Field(default=None, ge=0.0, le=1.0)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    proposed_action: ProposedAction | None = None
    needs_human_review: bool = False
    alternatives: list[str] = Field(default_factory=list)
    diagnosed_at: datetime


def validate_diagnosis_against_findings(
    diagnosis: Diagnosis, valid_finding_ids: set[str]
) -> Diagnosis:
    """Verify every evidence item points to a real finding and target service is known."""
    missing = [
        item.finding_id
        for item in diagnosis.evidence
        if item.finding_id not in valid_finding_ids
    ]
    if missing:
        raise ValueError(f"Diagnosis references unknown finding_id(s): {missing}")

    if diagnosis.proposed_action is not None:
        # Enum validation guarantees a valid Service, and explicit check keeps the rule obvious.
        if diagnosis.proposed_action.target_service not in set(Service):
            raise ValueError(
                f"Unknown target_service: {diagnosis.proposed_action.target_service}"
            )

    if not diagnosis.needs_human_review and not diagnosis.evidence:
        raise ValueError("Automated diagnosis with needs_human_review=False must cite evidence")

    return diagnosis
