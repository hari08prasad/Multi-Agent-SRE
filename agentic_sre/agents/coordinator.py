"""Coordinator agent: builds compact prompts, queries LLM/mock JSON, and validates output."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agentic_sre.config import DEFAULT_SETTINGS
from agentic_sre.llm.base import LLMCallError, LLMCallRecord, LLMClient
from agentic_sre.llm.mock import ACTION_PLAYBOOK, compute_rule_evidence_score
from agentic_sre.llm.prompts import hash_prompt_text, load_category_definitions, load_prompt
from agentic_sre.models import (
    ActionType,
    Diagnosis,
    EvidenceItem,
    Finding,
    Incident,
    LLMDiagnosisOutput,
    ProposedAction,
    RiskLevel,
    RootCauseCategory,
    Service,
    validate_diagnosis_against_findings,
)

_ALLOWED_ACTIONS = frozenset(a.value for a in ActionType)
_ALLOWED_SERVICES = frozenset(s.value for s in Service)
_LOGGER = logging.getLogger(__name__)


def get_multi_system_prompt() -> str:
    """Load the versioned multi-mode system prompt from `agentic_sre/llm/prompts/`."""
    return load_prompt("multi_system")


def get_single_system_prompt() -> str:
    """Load the versioned single-mode system prompt from `agentic_sre/llm/prompts/`."""
    return load_prompt("single_system")


def build_fallback_diagnosis(
    incident: Incident,
    reason: str,
    diagnosed_at: datetime | None = None,
    rule_evidence_score: float | None = None,
) -> Diagnosis:
    """Return a safe human-review Diagnosis with NO proposed action after validation failure."""
    return Diagnosis(
        incident_id=incident.id,
        affected_service=incident.suspected_services[0],
        root_cause_category=RootCauseCategory.UNKNOWN,
        summary=f"Manual investigation required: {reason}",
        confidence=0.0,
        rule_evidence_score=rule_evidence_score,
        evidence=[],
        proposed_action=None,
        needs_human_review=True,
        alternatives=[],
        diagnosed_at=diagnosed_at or datetime.now(timezone.utc),
    )


def _compact_finding_values(
    values: dict[str, Any],
    *,
    max_msgs: int = 3,
    drop_verbose_text: bool = False,
) -> dict[str, Any]:
    """Keep diagnostic numbers and normalized messages while trimming bulky fields."""
    compact: dict[str, Any] = {}
    for key, val in values.items():
        if key == "sample_trace_ids":
            continue
        if key == "top_normalized_messages" and isinstance(val, list):
            if drop_verbose_text:
                continue
            compact[key] = [
                {
                    "message": str(item.get("message", ""))[:100],
                    "count": item.get("count"),
                }
                if isinstance(item, dict)
                else item
                for item in val[:max_msgs]
            ]
            continue
        if key == "exceptions" and isinstance(val, list):
            compact[key] = val[:max_msgs]
            continue
        compact[key] = val
    return compact


def build_compact_findings_payload(
    findings: list[Finding],
    *,
    max_text_len: int = 240,
    max_msgs: int = 3,
    drop_verbose_text: bool = False,
) -> list[dict[str, Any]]:
    """Convert specialist Finding objects into a compact, token-efficient prompt list."""
    items: list[dict[str, Any]] = []
    for f in findings:
        text = f.detail if len(f.detail) <= max_text_len else f.detail[: max_text_len - 3] + "..."
        items.append(
            {
                "id": f.id,
                "source": f.source_agent,
                "service": f.service.value,
                "signal": f.signal,
                "text": text,
                "values": _compact_finding_values(
                    f.values, max_msgs=max_msgs, drop_verbose_text=drop_verbose_text
                ),
            }
        )
    return items


def _shrink_findings_for_budget(
    incident: Incident,
    findings: list[Finding],
    level: int,
) -> list[dict[str, Any]]:
    """Deterministically shrink findings when estimated tokens approach num_ctx."""
    if level == 0:
        return build_compact_findings_payload(findings)
    if level == 1:
        return build_compact_findings_payload(findings, max_text_len=140, max_msgs=2)

    suspected = {svc.value for svc in incident.suspected_services}
    filtered = [
        f
        for f in findings
        if f.service.value in suspected or f.source_agent == "changes_agent" or f.severity.value != "info"
    ]
    if level == 2:
        return build_compact_findings_payload(filtered, max_text_len=110, max_msgs=2)

    per_svc: dict[str, int] = {}
    capped: list[Finding] = []
    for f in filtered:
        cnt = per_svc.get(f.service.value, 0)
        if cnt < 2:
            capped.append(f)
            per_svc[f.service.value] = cnt + 1
    return build_compact_findings_payload(
        capped, max_text_len=90, max_msgs=1, drop_verbose_text=True
    )


def build_multi_coordinator_prompt_with_meta(
    incident: Incident,
    findings: list[Finding],
    *,
    system_prompt: str = "",
    num_ctx: int = 4096,
    num_predict: int = 400,
    failure_type: str | None = None,
    validation_error: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build multi-mode prompt and shrink findings if needed to stay within num_ctx."""
    retry_note: str | None = None
    if failure_type or validation_error:
        reason = failure_type or "validation_error"
        retry_note = (
            f"Your previous reply was invalid or cut off: {reason}. "
            "Reply again with shorter JSON."
        )

    # Reserve ~500 tokens for Ollama's structured-output JSON schema overhead + num_predict.
    max_prompt_tokens = max(512, num_ctx - num_predict - 500)
    chosen_prompt = ""
    chosen_level = 0
    est_tokens = 0

    for level in (0, 1, 2, 3):
        payload: dict[str, Any] = {
            "incident": {
                "id": incident.id,
                "detected_at": incident.detected_at.isoformat(),
                "trigger_signals": list(incident.trigger_signals),
                "suspected_services": [svc.value for svc in incident.suspected_services],
            },
            "findings": _shrink_findings_for_budget(incident, findings, level),
            "allowed_categories": load_category_definitions(),
            "allowed_actions": [a.value for a in ActionType],
            "allowed_services": [s.value for s in Service],
        }
        if retry_note:
            payload["retry_note"] = retry_note
        candidate = json.dumps(payload, indent=2)
        est_tokens = int((len(system_prompt) + len(candidate)) / 3.5) + 1
        chosen_prompt = candidate
        chosen_level = level
        if est_tokens <= max_prompt_tokens:
            break

    meta = {
        "prompt_shrunk": chosen_level > 0,
        "shrink_level": chosen_level,
        "est_prompt_tokens": est_tokens,
    }
    return chosen_prompt, meta


def build_multi_coordinator_prompt(
    incident: Incident,
    findings: list[Finding],
    validation_error: str | None = None,
    failure_type: str | None = None,
) -> str:
    """Build the multi-mode prompt with evidence only (never pre-computed scores or answers)."""
    prompt, _ = build_multi_coordinator_prompt_with_meta(
        incident=incident,
        findings=findings,
        system_prompt=get_multi_system_prompt(),
        failure_type=failure_type,
        validation_error=validation_error,
    )
    return prompt


def _shrink_single_tables(
    raw_tables: dict[str, Any],
    level: int,
) -> dict[str, Any]:
    """Deterministically cap raw single-mode log snippets and change text if needed."""
    max_logs = {0: 5, 1: 3, 2: 2, 3: 1}[level]
    max_msg_len = {0: 120, 1: 90, 2: 70, 3: 50}[level]
    metrics_rows = list(raw_tables.get("service_metrics_table", []))
    logs_rows = []
    for row in raw_tables.get("service_logs_table", []):
        top_logs = []
        for entry in row.get("top_logs", [])[:max_logs]:
            msg = str(entry.get("message", ""))
            if len(msg) > max_msg_len:
                msg = msg[: max_msg_len - 3] + "..."
            top_logs.append(
                {
                    "level": entry.get("level"),
                    "status_code": entry.get("status_code"),
                    "count": entry.get("count"),
                    "message": msg,
                }
            )
        logs_rows.append(
            {
                "finding_id": row.get("finding_id"),
                "service": row.get("service"),
                "total_logs": row.get("total_logs"),
                "error_count": row.get("error_count"),
                "warning_count": row.get("warning_count"),
                "top_logs": top_logs,
            }
        )
    changes_rows = list(raw_tables.get("recent_changes", []))
    return {
        "service_metrics_table": metrics_rows,
        "service_logs_table": logs_rows,
        "recent_changes": changes_rows,
    }


def build_single_coordinator_prompt_with_meta(
    incident: Incident,
    raw_tables: dict[str, Any],
    *,
    system_prompt: str = "",
    num_ctx: int = 4096,
    num_predict: int = 400,
    failure_type: str | None = None,
    validation_error: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build single-mode raw-table prompt within the same num_ctx budget as multi mode."""
    retry_note: str | None = None
    if failure_type or validation_error:
        reason = failure_type or "validation_error"
        retry_note = (
            f"Your previous reply was invalid or cut off: {reason}. "
            "Reply again with shorter JSON."
        )

    max_prompt_tokens = max(512, num_ctx - num_predict - 500)
    chosen_prompt = ""
    chosen_level = 0
    est_tokens = 0

    for level in (0, 1, 2, 3):
        trimmed = _shrink_single_tables(raw_tables, level)
        payload: dict[str, Any] = {
            "incident": {
                "id": incident.id,
                "detected_at": incident.detected_at.isoformat(),
                "trigger_signals": list(incident.trigger_signals),
                "suspected_services": [svc.value for svc in incident.suspected_services],
            },
            "service_metrics_table": trimmed["service_metrics_table"],
            "service_logs_table": trimmed["service_logs_table"],
            "recent_changes": trimmed["recent_changes"],
            "allowed_categories": load_category_definitions(),
            "allowed_actions": [a.value for a in ActionType],
            "allowed_services": [s.value for s in Service],
        }
        if retry_note:
            payload["retry_note"] = retry_note
        candidate = json.dumps(payload, indent=2)
        est_tokens = int((len(system_prompt) + len(candidate)) / 3.5) + 1
        chosen_prompt = candidate
        chosen_level = level
        if est_tokens <= max_prompt_tokens:
            break

    meta = {
        "prompt_shrunk": chosen_level > 0,
        "shrink_level": chosen_level,
        "est_prompt_tokens": est_tokens,
    }
    return chosen_prompt, meta


def extract_raw_llm_outcome(raw: Any) -> dict[str, Any] | None:
    """Extract validated LLM fields BEFORE applying rule-based confidence escalation."""
    try:
        llm_out = LLMDiagnosisOutput.model_validate(raw)
    except ValidationError:
        return None
    return {
        "root_cause_category": llm_out.root_cause_category.value,
        "affected_service": llm_out.affected_service.value,
        "proposed_action": llm_out.proposed_action.value if llm_out.proposed_action else None,
        "target_service": llm_out.target_service.value if llm_out.target_service else None,
        "confidence": llm_out.confidence,
        "needs_human_review": (
            llm_out.proposed_action is None
            or llm_out.root_cause_category == RootCauseCategory.UNKNOWN
        ),
        "evidence_finding_ids": list(llm_out.evidence_finding_ids),
        "short_rationale": llm_out.short_rationale,
        "alternatives": list(llm_out.alternatives),
    }


def inspect_raw_llm_output(
    raw: Any,
    valid_finding_ids: set[str],
) -> dict[str, int]:
    """Count disallowed actions, services, and unknown finding IDs BEFORE validation."""
    counts = {
        "disallowed_action": 0,
        "disallowed_service": 0,
        "unknown_evidence_ids": 0,
    }
    if not isinstance(raw, dict):
        return counts

    raw_action = raw.get("proposed_action")
    if raw_action is not None:
        action_val = raw_action.get("action") if isinstance(raw_action, dict) else raw_action
        if not isinstance(action_val, str) or action_val not in _ALLOWED_ACTIONS:
            counts["disallowed_action"] = 1

    raw_affected = raw.get("affected_service")
    raw_target = raw.get("target_service")
    if isinstance(raw_action, dict) and raw_target is None:
        raw_target = raw_action.get("target_service")

    affected_bad = not isinstance(raw_affected, str) or raw_affected not in _ALLOWED_SERVICES
    target_bad = raw_target is not None and (
        not isinstance(raw_target, str) or raw_target not in _ALLOWED_SERVICES
    )
    if affected_bad or target_bad:
        counts["disallowed_service"] = 1

    raw_ids = raw.get("evidence_finding_ids")
    if isinstance(raw_ids, list):
        counts["unknown_evidence_ids"] = sum(
            1 for fid in raw_ids if not isinstance(fid, str) or fid not in valid_finding_ids
        )
    return counts


def validate_and_convert_llm_output(
    raw: Any,
    incident: Incident,
    findings: list[Finding],
    low_confidence_threshold: float = DEFAULT_SETTINGS.low_confidence_threshold,
    diagnosed_at: datetime | None = None,
) -> Diagnosis:
    """Validate compact LLM output against schema, finding IDs, and allowlists."""
    llm_out = LLMDiagnosisOutput.model_validate(raw)
    finding_by_id = {f.id: f for f in findings}
    valid_ids = set(finding_by_id.keys())

    missing_ids = [fid for fid in llm_out.evidence_finding_ids if fid not in valid_ids]
    if missing_ids:
        raise ValueError(f"Diagnosis references unknown finding_id(s): {missing_ids}")

    if llm_out.proposed_action is not None and llm_out.target_service is None:
        raise ValueError("proposed_action requires a non-null target_service")

    needs_review = (
        llm_out.proposed_action is None
        or llm_out.confidence < low_confidence_threshold
        or llm_out.root_cause_category == RootCauseCategory.UNKNOWN
    )

    proposed_action: ProposedAction | None = None
    if not needs_review and llm_out.proposed_action is not None and llm_out.target_service is not None:
        playbook_entry = ACTION_PLAYBOOK.get(llm_out.root_cause_category)
        risk_level = playbook_entry[1] if playbook_entry is not None else RiskLevel.MEDIUM
        proposed_action = ProposedAction(
            action=llm_out.proposed_action,
            target_service=llm_out.target_service,
            parameters={"reason_category": llm_out.root_cause_category.value},
            risk_level=risk_level,
            rationale=llm_out.short_rationale,
        )

    evidence = [
        EvidenceItem(finding_id=fid, summary=finding_by_id[fid].detail)
        for fid in llm_out.evidence_finding_ids
    ]

    # Compute the rule-based evidence score separately AFTER the LLM has already answered.
    rule_score = compute_rule_evidence_score(incident, findings)

    diagnosis = Diagnosis(
        incident_id=incident.id,
        affected_service=llm_out.affected_service,
        root_cause_category=llm_out.root_cause_category,
        summary=llm_out.short_rationale,
        confidence=llm_out.confidence,
        rule_evidence_score=rule_score,
        evidence=evidence,
        proposed_action=proposed_action,
        needs_human_review=needs_review,
        alternatives=list(llm_out.alternatives),
        diagnosed_at=diagnosed_at or incident.detected_at,
    )
    return validate_diagnosis_against_findings(diagnosis, valid_ids)


def write_raw_llm_log(raw_log_dir: Path | None, record: dict[str, Any]) -> None:
    """Append one raw LLM attempt record to `evaluation/results/raw/<run_id>.jsonl`."""
    if record.get("parse_result") != "ok":
        _LOGGER.warning(
            "LLM attempt %s failed (%s) for case=%s: %s | raw=%s",
            record.get("attempt"),
            record.get("parse_result"),
            record.get("case_id"),
            record.get("error_detail"),
            record.get("raw_text"),
        )
    if raw_log_dir is None:
        return
    raw_log_dir.mkdir(parents=True, exist_ok=True)
    run_id = str(record.get("run_id") or "default")
    path = raw_log_dir / f"{run_id}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def build_attempt_record(
    *,
    run_id: str,
    case_id: str | None,
    mode: str,
    attempt: int,
    prompt_hash: str,
    system_prompt_hash: str,
    parse_result: str,
    llm_client: LLMClient,
    raw_payload: Any = None,
    call_record: LLMCallRecord | None = None,
    error_detail: str | None = None,
    pre_validation_counts: dict[str, int] | None = None,
    prompt_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble one structured log entry for a single LLM call attempt."""
    provider = call_record.provider if call_record else getattr(llm_client, "provider", "custom")
    model = call_record.model if call_record else str(getattr(llm_client, "model", "unknown"))
    if call_record and call_record.raw_text:
        raw_text = call_record.raw_text
    elif raw_payload is not None:
        raw_text = json.dumps(raw_payload)
    else:
        raw_text = ""

    counts = pre_validation_counts or {
        "disallowed_action": 0,
        "disallowed_service": 0,
        "unknown_evidence_ids": 0,
    }
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "case_id": case_id,
        "mode": mode,
        "provider": provider,
        "model": model,
        "attempt": attempt,
        "prompt_hash": prompt_hash,
        "system_prompt_hash": system_prompt_hash,
        "raw_text": raw_text,
        "parse_result": parse_result,
        "error_detail": error_detail,
        "prompt_tokens": call_record.prompt_tokens if call_record else None,
        "output_tokens": call_record.output_tokens if call_record else None,
        "latency_ms": call_record.latency_ms if call_record else None,
        "load_duration_ms": call_record.load_duration_ms if call_record else None,
        "prompt_eval_duration_ms": call_record.prompt_eval_duration_ms if call_record else None,
        "eval_duration_ms": call_record.eval_duration_ms if call_record else None,
        "prompt_tokens_per_sec": call_record.prompt_tokens_per_sec if call_record else None,
        "eval_tokens_per_sec": call_record.eval_tokens_per_sec if call_record else None,
        "done_reason": call_record.done_reason if call_record else None,
        "prompt_shrunk": bool(prompt_meta.get("prompt_shrunk")) if prompt_meta else False,
        "shrink_level": prompt_meta.get("shrink_level", 0) if prompt_meta else 0,
        "disallowed_action": counts["disallowed_action"],
        "disallowed_service": counts["disallowed_service"],
        "unknown_evidence_ids": counts["unknown_evidence_ids"],
    }


def coordinate(
    incident: Incident,
    findings: list[Finding],
    llm_client: LLMClient,
    low_confidence_threshold: float = DEFAULT_SETTINGS.low_confidence_threshold,
    diagnosed_at: datetime | None = None,
    raw_log_dir: Path | None = None,
    run_id: str = "coordinate",
) -> Diagnosis:
    """Coordinate findings into one validated Diagnosis, retrying once on invalid LLM output."""
    system_prompt = get_multi_system_prompt()
    sys_hash = hash_prompt_text(system_prompt)
    valid_ids = {f.id for f in findings}
    last_error: str | None = None
    last_failure_type: str | None = None
    num_ctx = int(getattr(llm_client, "num_ctx", 4096))
    num_predict = int(getattr(llm_client, "num_predict", 400))

    for attempt in (1, 2):
        prompt, prompt_meta = build_multi_coordinator_prompt_with_meta(
            incident=incident,
            findings=findings,
            system_prompt=system_prompt,
            num_ctx=num_ctx,
            num_predict=num_predict,
            failure_type=last_failure_type if attempt == 2 else None,
            validation_error=last_error if attempt == 2 else None,
        )
        p_hash = hash_prompt_text(prompt)
        if attempt > 1 and hasattr(llm_client, "next_seed_offset"):
            llm_client.next_seed_offset = attempt - 1

        try:
            raw = llm_client.complete_json(system_prompt, prompt, LLMDiagnosisOutput)
            call_rec = getattr(llm_client, "last_call", None)
        except LLMCallError as exc:
            last_error = str(exc)
            last_failure_type = exc.failure_type
            write_raw_llm_log(
                raw_log_dir,
                build_attempt_record(
                    run_id=run_id,
                    case_id=incident.case_id,
                    mode="multi",
                    attempt=attempt,
                    prompt_hash=p_hash,
                    system_prompt_hash=sys_hash,
                    parse_result=exc.failure_type,
                    llm_client=llm_client,
                    call_record=exc.record,
                    error_detail=last_error,
                    prompt_meta=prompt_meta,
                ),
            )
            continue
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            last_error = str(exc)
            last_failure_type = "client_error"
            write_raw_llm_log(
                raw_log_dir,
                build_attempt_record(
                    run_id=run_id,
                    case_id=incident.case_id,
                    mode="multi",
                    attempt=attempt,
                    prompt_hash=p_hash,
                    system_prompt_hash=sys_hash,
                    parse_result="client_error",
                    llm_client=llm_client,
                    call_record=getattr(llm_client, "last_call", None),
                    error_detail=last_error,
                    prompt_meta=prompt_meta,
                ),
            )
            continue

        pre_counts = inspect_raw_llm_output(raw, valid_ids)
        try:
            diagnosis = validate_and_convert_llm_output(
                raw=raw,
                incident=incident,
                findings=findings,
                low_confidence_threshold=low_confidence_threshold,
                diagnosed_at=diagnosed_at,
            )
            write_raw_llm_log(
                raw_log_dir,
                build_attempt_record(
                    run_id=run_id,
                    case_id=incident.case_id,
                    mode="multi",
                    attempt=attempt,
                    prompt_hash=p_hash,
                    system_prompt_hash=sys_hash,
                    parse_result="ok",
                    llm_client=llm_client,
                    raw_payload=raw,
                    call_record=call_rec,
                    pre_validation_counts=pre_counts,
                    prompt_meta=prompt_meta,
                ),
            )
            return diagnosis
        except ValidationError as exc:
            last_error = str(exc)
            last_failure_type = "schema_error"
        except (ValueError, TypeError) as exc:
            last_error = str(exc)
            last_failure_type = "validation_error"

        write_raw_llm_log(
            raw_log_dir,
            build_attempt_record(
                run_id=run_id,
                case_id=incident.case_id,
                mode="multi",
                attempt=attempt,
                prompt_hash=p_hash,
                system_prompt_hash=sys_hash,
                parse_result=last_failure_type,
                llm_client=llm_client,
                raw_payload=raw,
                call_record=call_rec,
                error_detail=last_error,
                pre_validation_counts=pre_counts,
                prompt_meta=prompt_meta,
            ),
        )

    return build_fallback_diagnosis(
        incident,
        reason=f"LLM output failed validation after retry ({last_error})",
        diagnosed_at=diagnosed_at or incident.detected_at,
        rule_evidence_score=compute_rule_evidence_score(incident, findings),
    )
