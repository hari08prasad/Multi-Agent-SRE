"""Pydantic models for fault definitions, active state, and evaluation ground truth."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

# Allowed remediation actions used to score later SRE agents.
FixAction = Literal[
    "restart_service",
    "rollback_deployment",
    "scale_service",
    "clear_cache",
]


class RootCause(BaseModel):
    """Short category and plain-English explanation of the injected root cause."""

    category: str = Field(..., min_length=1)
    explanation: str = Field(..., min_length=1)


class CorrectFix(BaseModel):
    """Expected remediation action and target service for evaluation."""

    action: FixAction
    target_service: str = Field(..., min_length=1)


class GroundTruthRecord(BaseModel):
    """Answer-key record written to ground_truth/<run_id>.json per fault injection.

    IMPORTANT: Agents in later phases must NEVER read files produced from this model.
    """

    run_id: str = Field(..., min_length=1)
    fault_name: str = Field(..., min_length=1)
    injected_at: datetime
    affected_service: str = Field(..., min_length=1)
    root_cause: RootCause
    correct_fix: CorrectFix
    expected_symptoms: list[str] = Field(..., min_length=1)
    reset_at: datetime | None = None


class FaultSpec(BaseModel):
    """Definition of a repeatable fault scenario in the injector registry."""

    name: str
    description: str
    affected_service: str
    # Container service overridden in Docker Compose (defaults to affected_service).
    override_service: str | None = None
    root_cause: RootCause
    correct_fix: CorrectFix
    expected_symptoms: list[str]
    env_overrides: dict[str, str] = Field(default_factory=dict)
    image_version: str | None = None
    mem_limit: str | None = None
    memswap_limit: str | None = None
    rebuild_service: bool = False
    expects_unhealthy: bool = False

    @property
    def target_compose_service(self) -> str:
        """Return the Docker Compose service name modified when injecting this fault."""
        return self.override_service or self.affected_service


class ActiveFaultState(BaseModel):
    """Local state tracking which fault is currently active and its ground-truth file."""

    run_id: str
    fault_name: str
    affected_service: str
    injected_at: datetime
    ground_truth_file: str
