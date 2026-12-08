"""Coordinator agent: merges findings, queries LLM/mock JSON, and strictly validates output."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from agentic_sre.config import DEFAULT_SETTINGS
from agentic_sre.llm.base import LLMClient
from agentic_sre.llm.mock import ACTION_PLAYBOOK, score_hypotheses
from agentic_sre.models import (
    Diagnosis,
    Finding,
    Incident,
    RootCauseCategory,
    validate_diagnosis_against_findings,
)

_SYSTEM_PROMPT = (
    "You are a read-only SRE incident coordinator. Analyze the incident and findings, "
    "rank root-cause hypotheses from the taxonomy, choose at most one safe action from "
    "the allowlisted playbook, cite ONLY finding_id values present in the findings list, "
    "and respond with valid JSON matching the Diagnosis schema."
)


def build_fallback_diagnosis(
    incident: Incident,
    reason: str,
    diagnosed_at: datetime | None = None,
) -> Diagnosis:
    """Return a safe human-review Diagnosis with NO proposed action after validation failure."""
    return Diagnosis(
        incident_id=incident.id,
        affected_service=incident.suspected_services[0],
        root_cause_category=RootCauseCategory.UNKNOWN,
        summary=f"Manual investigation required: {reason}",
        confidence=0.0,
        evidence=[],
        proposed_action=None,
        needs_human_review=True,
        alternatives=[],
        diagnosed_at=diagnosed_at or datetime.now(timezone.utc),
    )


def _build_coordinator_prompt(
    incident: Incident,
    findings: list[Finding],
    ranked_hypotheses: list[dict[str, Any]],
    low_confidence_threshold: float,
    diagnosed_at: datetime,
    validation_error: str | None = None,
) -> str:
    playbook_guidance = {
        cat.value: {"action": action.value, "risk_level": risk.value, "rationale": rationale}
        for cat, (action, risk, rationale) in ACTION_PLAYBOOK.items()
    }
    payload: dict[str, Any] = {
        "incident": incident.model_dump(mode="json"),
        "findings": [f.model_dump(mode="json") for f in findings],
        "ranked_hypotheses": ranked_hypotheses,
        "playbook_guidance": playbook_guidance,
        "low_confidence_threshold": low_confidence_threshold,
        "diagnosed_at": diagnosed_at.isoformat(),
    }
    if validation_error:
        payload["previous_validation_error"] = validation_error
    return json.dumps(payload, indent=2)


def prepare_coordinator_context(
    incident: Incident,
    findings: list[Finding],
    low_confidence_threshold: float = DEFAULT_SETTINGS.low_confidence_threshold,
    diagnosed_at: datetime | None = None,
) -> tuple[list[dict[str, Any]], datetime]:
    """Merge findings and rank hypotheses deterministically before calling the LLM."""
    incident_dict = incident.model_dump(mode="json")
    finding_dicts = [f.model_dump(mode="json") for f in findings]
    ranked = score_hypotheses(incident_dict, finding_dicts)
    ts = diagnosed_at or incident.detected_at
    return ranked, ts


def request_and_validate_diagnosis(
    incident: Incident,
    findings: list[Finding],
    llm_client: LLMClient,
    low_confidence_threshold: float = DEFAULT_SETTINGS.low_confidence_threshold,
    diagnosed_at: datetime | None = None,
    validation_error: str | None = None,
) -> tuple[Diagnosis | None, str | None]:
    """Run one LLM JSON completion and validate schema, evidence IDs, and target service."""
    ranked, ts = prepare_coordinator_context(
        incident,
        findings,
        low_confidence_threshold=low_confidence_threshold,
        diagnosed_at=diagnosed_at,
    )
    prompt = _build_coordinator_prompt(
        incident=incident,
        findings=findings,
        ranked_hypotheses=ranked,
        low_confidence_threshold=low_confidence_threshold,
        diagnosed_at=ts,
        validation_error=validation_error,
    )

    try:
        raw_json = llm_client.complete_json(_SYSTEM_PROMPT, prompt, Diagnosis)
        diagnosis = Diagnosis.model_validate(raw_json)
        valid_ids = {f.id for f in findings}
        validate_diagnosis_against_findings(diagnosis, valid_ids)
    except (ValidationError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return None, str(exc)

    # Enforce low-confidence human review gate regardless of what the LLM emitted.
    if diagnosis.confidence < low_confidence_threshold:
        diagnosis = diagnosis.model_copy(
            update={"needs_human_review": True, "proposed_action": None}
        )
    return diagnosis, None


def coordinate(
    incident: Incident,
    findings: list[Finding],
    llm_client: LLMClient,
    low_confidence_threshold: float = DEFAULT_SETTINGS.low_confidence_threshold,
    diagnosed_at: datetime | None = None,
) -> Diagnosis:
    """Coordinate findings into one validated Diagnosis, retrying once on invalid LLM output."""
    last_error: str | None = None
    for attempt in range(2):
        diagnosis, err = request_and_validate_diagnosis(
            incident=incident,
            findings=findings,
            llm_client=llm_client,
            low_confidence_threshold=low_confidence_threshold,
            diagnosed_at=diagnosed_at,
            validation_error=last_error if attempt == 1 else None,
        )
        if diagnosis is not None:
            return diagnosis
        last_error = err

    return build_fallback_diagnosis(
        incident,
        reason=f"LLM output failed validation after retry ({last_error})",
        diagnosed_at=diagnosed_at or incident.detected_at,
    )
