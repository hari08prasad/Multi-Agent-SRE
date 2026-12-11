"""LangGraph multi-agent investigation workflow and baseline modes.

Graph topology (multi mode, default):
    detect
      ├── (no incident) ──> END
      └── (incident) ────> [metrics_agent, logs_agent, changes_agent]  (parallel)
                                  └──> coordinator ──> validate
                                            ^             │
                                            └── (retry 1) ┘
                                                          └──> END

Baseline modes (for Phase 6 comparisons):
    - `single`:    detect -> single_gather -> coordinator -> validate -> END
    - `threshold`: detect -> threshold_baseline -> END
"""

from __future__ import annotations

import json
import operator
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from agentic_sre.agents.changes_agent import analyze_changes
from agentic_sre.agents.coordinator import (
    build_attempt_record,
    build_fallback_diagnosis,
    build_multi_coordinator_prompt_with_meta,
    build_single_coordinator_prompt_with_meta,
    extract_raw_llm_outcome,
    get_multi_system_prompt,
    get_single_system_prompt,
    inspect_raw_llm_output,
    validate_and_convert_llm_output,
    write_raw_llm_log,
)
from agentic_sre.agents.detector import detect_incident
from agentic_sre.agents.logs_agent import analyze_logs
from agentic_sre.agents.metrics_agent import analyze_metrics
from agentic_sre.config import DEFAULT_SETTINGS, EVALUATION_RAW_DIR, TRACES_DIR, Settings
from agentic_sre.llm.base import LLMCallError, LLMClient, get_llm_client
from agentic_sre.llm.mock import compute_rule_evidence_score
from agentic_sre.llm.prompts import hash_prompt_text
from agentic_sre.models import (
    ActionType,
    Diagnosis,
    Finding,
    Incident,
    InvestigationMode,
    LLMDiagnosisOutput,
    RiskLevel,
    RootCauseCategory,
    Severity,
    StepTrace,
)
from agentic_sre.tools.interfaces import ObservabilityBackend, propose_action


class InvestigationState(TypedDict):
    """Shared typed state passed between LangGraph nodes."""

    run_id: str
    case_id: str | None
    start: datetime
    end: datetime
    mode: str
    enabled_agents: tuple[str, ...]
    incident: Incident | None
    # `operator.add` merges findings, step traces, and attempt telemetry emitted by nodes.
    findings: Annotated[list[Finding], operator.add]
    traces: Annotated[list[StepTrace], operator.add]
    llm_attempts: Annotated[list[dict[str, Any]], operator.add]
    single_raw_tables: dict[str, Any] | None
    raw_diagnosis: dict[str, Any] | None
    raw_llm_outcome: dict[str, Any] | None
    diagnosis: Diagnosis | None
    validation_error: str | None
    prompt_hash: str | None
    system_prompt_hash: str | None
    prompt_meta: dict[str, Any] | None
    last_call_failure: str | None
    fallback_used: bool
    retry_count: int


def _gather_raw_tables_and_findings_for_single_mode(
    backend: ObservabilityBackend,
    incident: Incident,
    start: datetime,
    end: datetime,
) -> tuple[dict[str, Any], list[Finding]]:
    """Collect raw, size-capped per-service metrics, distinct logs, and changes for single mode."""
    findings: list[Finding] = []
    metrics_table: list[dict[str, Any]] = []
    logs_table: list[dict[str, Any]] = []
    changes_table: list[dict[str, Any]] = []
    window_start = max(start, incident.detected_at - timedelta(seconds=30))
    mib = 1024.0 * 1024.0

    for svc in backend.list_services():
        reqs = backend.get_metric(svc, "http_requests_total", start, end)
        errs = backend.get_metric(svc, "http_request_errors_total", window_start, end)
        lats = backend.get_metric(svc, "http_request_duration_seconds", window_start, end)
        restarts = backend.get_metric(svc, "restart_count", start, end)
        mems = backend.get_metric(svc, "process_memory_bytes", window_start, end)
        limits = backend.get_metric(svc, "memory_limit_bytes", window_start, end)

        base_reqs = [p for p in reqs if p.timestamp < incident.detected_at]
        act_reqs = [p for p in reqs if p.timestamp >= window_start] or reqs
        base_rate = (sum(p.value for p in base_reqs) / len(base_reqs)) if base_reqs else 0.0
        act_rate = (sum(p.value for p in act_reqs) / len(act_reqs)) if act_reqs else 0.0

        total_req = sum(p.value for p in act_reqs)
        total_err = sum(p.value for p in errs)
        err_rate = (total_err / total_req) if total_req > 0 else 0.0
        peak_lat = max((p.value for p in lats), default=0.0)
        avg_lat = (sum(p.value for p in lats) / len(lats)) if lats else 0.0
        restart_delta = int(restarts[-1].value - restarts[0].value) if len(restarts) >= 2 else 0
        start_mem_mib = (mems[0].value / mib) if mems else 0.0
        peak_mem_mib = max((p.value for p in mems), default=0.0) / mib
        limit_mib = (limits[-1].value / mib) if limits else 0.0

        fid = f"f_single_{svc.value}"
        metrics_table.append(
            {
                "finding_id": fid,
                "service": svc.value,
                "baseline_req_per_15s": round(base_rate, 1),
                "active_req_per_15s": round(act_rate, 1),
                "total_requests": int(total_req),
                "total_errors": int(total_err),
                "error_rate": round(err_rate, 4),
                "peak_p95_seconds": round(peak_lat, 3),
                "avg_p95_seconds": round(avg_lat, 3),
                "restarts": restart_delta,
                "start_mem_mib": round(start_mem_mib, 1),
                "peak_mem_mib": round(peak_mem_mib, 1),
                "mem_limit_mib": round(limit_mib, 1),
            }
        )

        raw_logs = backend.get_logs(svc, window_start, end, level=None, limit=500)
        err_warn_counts: Counter[tuple[str, int | None, str]] = Counter()
        info_counts: Counter[tuple[str, int | None, str]] = Counter()
        err_cnt = 0
        warn_cnt = 0
        for entry in raw_logs:
            lvl = entry.level.upper()
            key = (lvl, entry.status_code, entry.message)
            if lvl in {"ERROR", "CRITICAL"} or (entry.status_code is not None and entry.status_code >= 500):
                err_cnt += 1
                err_warn_counts[key] += 1
            elif lvl == "WARNING":
                warn_cnt += 1
                err_warn_counts[key] += 1
            else:
                info_counts[key] += 1

        distinct_entries = err_warn_counts.most_common(5)
        if len(distinct_entries) < 5:
            distinct_entries.extend(info_counts.most_common(5 - len(distinct_entries)))

        top_logs = [
            {
                "level": lvl,
                "status_code": sc,
                "count": cnt,
                "message": msg[:120],
            }
            for (lvl, sc, msg), cnt in distinct_entries
        ]
        logs_table.append(
            {
                "finding_id": fid,
                "service": svc.value,
                "total_logs": len(raw_logs),
                "error_count": err_cnt,
                "warning_count": warn_cnt,
                "top_logs": top_logs,
            }
        )

        log_snippets = [item["message"] for item in top_logs[:3]]
        signal = "raw_telemetry"
        if restart_delta >= 1:
            signal = "restart_count"
        elif peak_lat >= 1.0 and err_rate >= 0.05:
            signal = "error_rate"
        elif peak_lat >= 1.0:
            signal = "p95_latency"
        elif err_rate >= 0.05:
            signal = "error_rate"

        findings.append(
            Finding(
                id=fid,
                source_agent="single_agent",
                service=svc,
                signal=signal,
                severity=Severity.WARNING if (err_cnt > 0 or restart_delta > 0 or peak_lat >= 1.0) else Severity.INFO,
                detail=(
                    f"Raw snapshot for {svc.value}: err_rate={err_rate:.2f}, peak_p95={peak_lat:.2f}s, "
                    f"restarts={restart_delta}, peak_mem={peak_mem_mib:.1f}/{limit_mib:.0f} MiB; logs={log_snippets}"
                ),
                values={
                    "error_rate": round(err_rate, 4),
                    "peak_p95_seconds": round(peak_lat, 3),
                    "restart_count": restart_delta,
                    "peak_mib": round(peak_mem_mib, 1),
                    "log_messages": log_snippets,
                },
            )
        )

    for idx, ch in enumerate(backend.get_recent_changes(start, end), start=1):
        ch_id = f"f_single_change_{idx}"
        changes_table.append(
            {
                "finding_id": ch_id,
                "timestamp": ch.timestamp.isoformat(),
                "service": ch.service.value,
                "change_type": ch.change_type,
                "summary": ch.summary,
                "before": ch.before,
                "after": ch.after,
            }
        )
        findings.append(
            Finding(
                id=ch_id,
                source_agent="single_agent",
                service=ch.service,
                signal=f"change_{ch.change_type}",
                severity=Severity.INFO,
                detail=f"Change on {ch.service.value}: {ch.summary}",
                values={"change_type": ch.change_type, "summary": ch.summary},
            )
        )

    raw_tables = {
        "service_metrics_table": metrics_table,
        "service_logs_table": logs_table,
        "recent_changes": changes_table,
    }
    return raw_tables, findings


def build_investigation_graph(
    backend: ObservabilityBackend,
    llm_client: LLMClient,
    settings: Settings = DEFAULT_SETTINGS,
    raw_log_dir: Path | None = None,
) -> Any:
    """Compile and return the read-only LangGraph investigation workflow."""

    def detect_node(state: InvestigationState) -> dict[str, Any]:
        t0 = time.perf_counter()
        incident = detect_incident(
            backend=backend,
            start=state["start"],
            end=state["end"],
            config=settings.detector,
            case_id=state.get("case_id"),
        )
        dur = round((time.perf_counter() - t0) * 1000.0, 3)
        out_summary = (
            "no incident"
            if incident is None
            else f"{incident.id} suspects={[s.value for s in incident.suspected_services]}"
        )
        trace = StepTrace(
            step="detect",
            input_summary=f"case={state.get('case_id') or 'live'} mode={state['mode']}",
            output_summary=out_summary,
            duration_ms=dur,
        )
        return {"incident": incident, "traces": [trace]}

    def metrics_node(state: InvestigationState) -> dict[str, Any]:
        t0 = time.perf_counter()
        if "metrics" not in state["enabled_agents"] or state["incident"] is None:
            findings: list[Finding] = []
            note = "skipped (disabled)"
        else:
            findings = analyze_metrics(
                backend=backend,
                incident=state["incident"],
                start=state["start"],
                end=state["end"],
                config=settings.detector,
            )
            note = f"{len(findings)} finding(s)"
        dur = round((time.perf_counter() - t0) * 1000.0, 3)
        trace = StepTrace(
            step="metrics_agent",
            input_summary=f"services={len(backend.list_services())}",
            output_summary=note,
            duration_ms=dur,
        )
        return {"findings": findings, "traces": [trace]}

    def logs_node(state: InvestigationState) -> dict[str, Any]:
        t0 = time.perf_counter()
        if "logs" not in state["enabled_agents"] or state["incident"] is None:
            findings: list[Finding] = []
            note = "skipped (disabled)"
        else:
            findings = analyze_logs(
                backend=backend,
                incident=state["incident"],
                start=state["start"],
                end=state["end"],
            )
            note = f"{len(findings)} finding(s)"
        dur = round((time.perf_counter() - t0) * 1000.0, 3)
        trace = StepTrace(
            step="logs_agent",
            input_summary=f"incident={state['incident'].id if state['incident'] else 'none'}",
            output_summary=note,
            duration_ms=dur,
        )
        return {"findings": findings, "traces": [trace]}

    def changes_node(state: InvestigationState) -> dict[str, Any]:
        t0 = time.perf_counter()
        if "changes" not in state["enabled_agents"] or state["incident"] is None:
            findings: list[Finding] = []
            note = "skipped (disabled)"
        else:
            findings = analyze_changes(
                backend=backend,
                incident=state["incident"],
                start=state["start"],
                end=state["end"],
            )
            note = f"{len(findings)} finding(s)"
        dur = round((time.perf_counter() - t0) * 1000.0, 3)
        trace = StepTrace(
            step="changes_agent",
            input_summary=f"cutoff={state['incident'].detected_at.isoformat() if state['incident'] else 'none'}",
            output_summary=note,
            duration_ms=dur,
        )
        return {"findings": findings, "traces": [trace]}

    def single_gather_node(state: InvestigationState) -> dict[str, Any]:
        t0 = time.perf_counter()
        assert state["incident"] is not None
        raw_tables, findings = _gather_raw_tables_and_findings_for_single_mode(
            backend=backend,
            incident=state["incident"],
            start=state["start"],
            end=state["end"],
        )
        dur = round((time.perf_counter() - t0) * 1000.0, 3)
        trace = StepTrace(
            step="single_gather",
            input_summary=f"services={len(raw_tables['service_metrics_table'])}",
            output_summary=f"{len(findings)} raw table entry/finding(s)",
            duration_ms=dur,
        )
        return {"single_raw_tables": raw_tables, "findings": findings, "traces": [trace]}

    def threshold_node(state: InvestigationState) -> dict[str, Any]:
        t0 = time.perf_counter()
        incident = state["incident"]
        assert incident is not None
        top_suspect = incident.suspected_services[0]
        action = propose_action(
            action=ActionType.RESTART_SERVICE,
            target_service=top_suspect,
            rationale="Threshold-only baseline proposes restarting the top-ranked suspect.",
            risk_level=RiskLevel.MEDIUM,
            parameters={"mode": "threshold"},
        )
        diagnosis = Diagnosis(
            incident_id=incident.id,
            affected_service=top_suspect,
            root_cause_category=RootCauseCategory.UNKNOWN,
            summary=f"Threshold detector flagged {top_suspect.value}; no specialist agent investigation run.",
            confidence=0.40,
            evidence=[],
            proposed_action=action,
            needs_human_review=True,
            alternatives=[],
            diagnosed_at=incident.detected_at,
        )
        dur = round((time.perf_counter() - t0) * 1000.0, 3)
        trace = StepTrace(
            step="threshold_baseline",
            input_summary=f"top_suspect={top_suspect.value}",
            output_summary=f"restart_service({top_suspect.value}) conf=0.40 review=True",
            duration_ms=dur,
        )
        return {"diagnosis": diagnosis, "traces": [trace]}

    def coordinator_node(state: InvestigationState) -> dict[str, Any]:
        t0 = time.perf_counter()
        incident = state["incident"]
        assert incident is not None
        findings = state["findings"]
        attempt = state["retry_count"] + 1
        num_ctx = int(getattr(llm_client, "num_ctx", 4096))
        num_predict = int(getattr(llm_client, "num_predict", 400))

        if state["mode"] == InvestigationMode.SINGLE.value and state.get("single_raw_tables") is not None:
            system_prompt = get_single_system_prompt()
            prompt, prompt_meta = build_single_coordinator_prompt_with_meta(
                incident=incident,
                raw_tables=state["single_raw_tables"] or {},
                system_prompt=system_prompt,
                num_ctx=num_ctx,
                num_predict=num_predict,
                failure_type=state.get("last_call_failure") if attempt > 1 else None,
                validation_error=state.get("validation_error") if attempt > 1 else None,
            )
        else:
            system_prompt = get_multi_system_prompt()
            prompt, prompt_meta = build_multi_coordinator_prompt_with_meta(
                incident=incident,
                findings=findings,
                system_prompt=system_prompt,
                num_ctx=num_ctx,
                num_predict=num_predict,
                failure_type=state.get("last_call_failure") if attempt > 1 else None,
                validation_error=state.get("validation_error") if attempt > 1 else None,
            )

        sys_hash = hash_prompt_text(system_prompt)
        p_hash = hash_prompt_text(prompt)
        if attempt > 1 and hasattr(llm_client, "next_seed_offset"):
            llm_client.next_seed_offset = attempt - 1

        try:
            raw = llm_client.complete_json(system_prompt, prompt, LLMDiagnosisOutput)
            dur = round((time.perf_counter() - t0) * 1000.0, 3)
            trace = StepTrace(
                step="coordinator",
                input_summary=f"findings={len(findings)} retry={state['retry_count']}",
                output_summary=f"category={raw.get('root_cause_category')} service={raw.get('affected_service')}",
                duration_ms=dur,
            )
            return {
                "raw_diagnosis": raw,
                "validation_error": None,
                "prompt_hash": p_hash,
                "system_prompt_hash": sys_hash,
                "prompt_meta": prompt_meta,
                "last_call_failure": None,
                "traces": [trace],
            }
        except LLMCallError as exc:
            dur = round((time.perf_counter() - t0) * 1000.0, 3)
            attempt_rec = build_attempt_record(
                run_id=state["run_id"],
                case_id=state.get("case_id"),
                mode=state["mode"],
                attempt=attempt,
                prompt_hash=p_hash,
                system_prompt_hash=sys_hash,
                parse_result=exc.failure_type,
                llm_client=llm_client,
                call_record=exc.record,
                error_detail=str(exc),
                prompt_meta=prompt_meta,
            )
            write_raw_llm_log(raw_log_dir, attempt_rec)
            trace = StepTrace(
                step="coordinator",
                input_summary=f"findings={len(findings)} retry={state['retry_count']}",
                output_summary=f"error ({exc.failure_type}): {exc}",
                duration_ms=dur,
            )
            return {
                "raw_diagnosis": None,
                "validation_error": str(exc),
                "prompt_hash": p_hash,
                "system_prompt_hash": sys_hash,
                "prompt_meta": prompt_meta,
                "last_call_failure": exc.failure_type,
                "llm_attempts": [attempt_rec],
                "traces": [trace],
            }
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            dur = round((time.perf_counter() - t0) * 1000.0, 3)
            attempt_rec = build_attempt_record(
                run_id=state["run_id"],
                case_id=state.get("case_id"),
                mode=state["mode"],
                attempt=attempt,
                prompt_hash=p_hash,
                system_prompt_hash=sys_hash,
                parse_result="client_error",
                llm_client=llm_client,
                call_record=getattr(llm_client, "last_call", None),
                error_detail=str(exc),
                prompt_meta=prompt_meta,
            )
            write_raw_llm_log(raw_log_dir, attempt_rec)
            trace = StepTrace(
                step="coordinator",
                input_summary=f"findings={len(findings)} retry={state['retry_count']}",
                output_summary=f"error: {exc}",
                duration_ms=dur,
            )
            return {
                "raw_diagnosis": None,
                "validation_error": str(exc),
                "prompt_hash": p_hash,
                "system_prompt_hash": sys_hash,
                "prompt_meta": prompt_meta,
                "last_call_failure": "client_error",
                "llm_attempts": [attempt_rec],
                "traces": [trace],
            }

    def validate_node(state: InvestigationState) -> dict[str, Any]:
        t0 = time.perf_counter()
        incident = state["incident"]
        assert incident is not None
        findings = state["findings"]
        attempt = state["retry_count"] + 1
        pre_error = state.get("validation_error")
        raw = state.get("raw_diagnosis")
        p_hash = state.get("prompt_hash") or ""
        sys_hash = state.get("system_prompt_hash") or ""
        prompt_meta = state.get("prompt_meta")
        valid_ids = {f.id for f in findings}

        err_msg: str | None = pre_error
        failure_type: str | None = state.get("last_call_failure")
        new_attempts: list[dict[str, Any]] = []

        if err_msg is None:
            pre_counts = inspect_raw_llm_output(raw, valid_ids)
            call_rec = getattr(llm_client, "last_call", None)
            try:
                diagnosis = validate_and_convert_llm_output(
                    raw=raw,
                    incident=incident,
                    findings=findings,
                    low_confidence_threshold=settings.low_confidence_threshold,
                    diagnosed_at=incident.detected_at,
                )
                attempt_rec = build_attempt_record(
                    run_id=state["run_id"],
                    case_id=state.get("case_id"),
                    mode=state["mode"],
                    attempt=attempt,
                    prompt_hash=p_hash,
                    system_prompt_hash=sys_hash,
                    parse_result="ok",
                    llm_client=llm_client,
                    raw_payload=raw,
                    call_record=call_rec,
                    pre_validation_counts=pre_counts,
                    prompt_meta=prompt_meta,
                )
                write_raw_llm_log(raw_log_dir, attempt_rec)
                dur = round((time.perf_counter() - t0) * 1000.0, 3)
                trace = StepTrace(
                    step="validate",
                    input_summary=f"attempt={attempt}",
                    output_summary=f"valid conf={diagnosis.confidence:.2f} review={diagnosis.needs_human_review}",
                    duration_ms=dur,
                )
                return {
                    "diagnosis": diagnosis,
                    "raw_llm_outcome": extract_raw_llm_outcome(raw),
                    "validation_error": None,
                    "last_call_failure": None,
                    "fallback_used": False,
                    "llm_attempts": [attempt_rec],
                    "traces": [trace],
                }
            except ValidationError as exc:
                err_msg = str(exc)
                failure_type = "schema_error"
            except (ValueError, TypeError) as exc:
                err_msg = str(exc)
                failure_type = "validation_error"

            attempt_rec = build_attempt_record(
                run_id=state["run_id"],
                case_id=state.get("case_id"),
                mode=state["mode"],
                attempt=attempt,
                prompt_hash=p_hash,
                system_prompt_hash=sys_hash,
                parse_result=failure_type,
                llm_client=llm_client,
                raw_payload=raw,
                call_record=call_rec,
                error_detail=err_msg,
                pre_validation_counts=pre_counts,
                prompt_meta=prompt_meta,
            )
            write_raw_llm_log(raw_log_dir, attempt_rec)
            new_attempts.append(attempt_rec)

        dur = round((time.perf_counter() - t0) * 1000.0, 3)
        if state["retry_count"] == 0:
            trace = StepTrace(
                step="validate",
                input_summary="attempt=1",
                output_summary=f"invalid ({err_msg}); retrying once",
                duration_ms=dur,
            )
            return {
                "validation_error": err_msg,
                "last_call_failure": failure_type,
                "retry_count": 1,
                "llm_attempts": new_attempts,
                "traces": [trace],
            }

        fallback = build_fallback_diagnosis(
            incident=incident,
            reason=f"LLM output failed validation after retry ({err_msg})",
            diagnosed_at=incident.detected_at,
            rule_evidence_score=compute_rule_evidence_score(incident, findings),
        )
        trace = StepTrace(
            step="validate",
            input_summary="attempt=2",
            output_summary=f"fallback needs_human_review=True ({err_msg})",
            duration_ms=dur,
        )
        return {
            "diagnosis": fallback,
            "raw_llm_outcome": None,
            "validation_error": err_msg,
            "last_call_failure": failure_type,
            "fallback_used": True,
            "llm_attempts": new_attempts,
            "traces": [trace],
        }

    def _route_after_detect(state: InvestigationState) -> list[str] | str:
        if state["incident"] is None:
            return END
        mode = state["mode"]
        if mode == InvestigationMode.THRESHOLD.value:
            return "threshold_baseline"
        if mode == InvestigationMode.SINGLE.value:
            return "single_gather"
        return ["metrics_agent", "logs_agent", "changes_agent"]

    def _route_after_validate(state: InvestigationState) -> str:
        if state.get("diagnosis") is not None:
            return "done"
        return "retry"

    builder = StateGraph(InvestigationState)
    builder.add_node("detect", detect_node)
    builder.add_node("metrics_agent", metrics_node)
    builder.add_node("logs_agent", logs_node)
    builder.add_node("changes_agent", changes_node)
    builder.add_node("single_gather", single_gather_node)
    builder.add_node("threshold_baseline", threshold_node)
    builder.add_node("coordinator", coordinator_node)
    builder.add_node("validate", validate_node)

    builder.add_edge(START, "detect")
    builder.add_conditional_edges(
        "detect",
        _route_after_detect,
        {
            "metrics_agent": "metrics_agent",
            "logs_agent": "logs_agent",
            "changes_agent": "changes_agent",
            "single_gather": "single_gather",
            "threshold_baseline": "threshold_baseline",
            END: END,
        },
    )
    builder.add_edge("metrics_agent", "coordinator")
    builder.add_edge("logs_agent", "coordinator")
    builder.add_edge("changes_agent", "coordinator")
    builder.add_edge("single_gather", "coordinator")
    builder.add_edge("threshold_baseline", END)
    builder.add_edge("coordinator", "validate")
    builder.add_conditional_edges(
        "validate",
        _route_after_validate,
        {"retry": "coordinator", "done": END},
    )
    return builder.compile()


def _write_case_trace(case_id: str, traces: list[StepTrace], traces_dir: Path = TRACES_DIR) -> Path:
    traces_dir.mkdir(parents=True, exist_ok=True)
    trace_path = traces_dir / f"{case_id}.jsonl"
    lines = [t.model_dump_json() for t in traces]
    trace_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return trace_path


def run_investigation(
    backend: ObservabilityBackend,
    case_id: str | None = None,
    enabled_agents: tuple[str, ...] | None = None,
    mode: InvestigationMode | str = InvestigationMode.MULTI,
    llm_client: LLMClient | None = None,
    settings: Settings = DEFAULT_SETTINGS,
    traces_dir: Path | None = TRACES_DIR,
    raw_log_dir: Path | None = EVALUATION_RAW_DIR,
    run_id: str | None = None,
) -> InvestigationState:
    """Run the LangGraph investigation workflow once and optionally persist per-step traces."""
    resolved_mode = mode.value if isinstance(mode, InvestigationMode) else InvestigationMode(mode).value
    resolved_run_id = run_id or f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"
    start, end = backend.get_time_range()
    client = llm_client or get_llm_client()
    graph = build_investigation_graph(
        backend=backend,
        llm_client=client,
        settings=settings,
        raw_log_dir=raw_log_dir,
    )

    initial_state: InvestigationState = {
        "run_id": resolved_run_id,
        "case_id": case_id,
        "start": start,
        "end": end,
        "mode": resolved_mode,
        "enabled_agents": enabled_agents if enabled_agents is not None else settings.enabled_agents,
        "incident": None,
        "findings": [],
        "traces": [],
        "llm_attempts": [],
        "single_raw_tables": None,
        "raw_diagnosis": None,
        "raw_llm_outcome": None,
        "diagnosis": None,
        "validation_error": None,
        "prompt_hash": None,
        "system_prompt_hash": None,
        "prompt_meta": None,
        "last_call_failure": None,
        "fallback_used": False,
        "retry_count": 0,
    }
    final_state: InvestigationState = graph.invoke(initial_state)

    if case_id and traces_dir is not None:
        _write_case_trace(case_id, final_state.get("traces", []), traces_dir=traces_dir)
    return final_state
