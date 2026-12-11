"""Deterministic rule-based mock LLM for offline, reproducible investigations."""

from __future__ import annotations

import json
import time
from typing import Any

from pydantic import BaseModel

from agentic_sre.llm.base import LLMCallRecord
from agentic_sre.models import (
    ActionType,
    LLMDiagnosisOutput,
    RiskLevel,
    RootCauseCategory,
    Service,
)

# Deterministic playbook mapping each generic root cause to a safe action and risk level.
ACTION_PLAYBOOK: dict[RootCauseCategory, tuple[ActionType, RiskLevel, str]] = {
    RootCauseCategory.RESOURCE_MEMORY: (
        ActionType.RESTART_SERVICE,
        RiskLevel.LOW,
        "Restart the service to reclaim retained memory and restore normal headroom.",
    ),
    RootCauseCategory.DB_CONNECTION_POOL: (
        ActionType.ROLLBACK_DEPLOYMENT,
        RiskLevel.MEDIUM,
        "Roll back the recent deployment that reduced database pool capacity or failed to release connections.",
    ),
    RootCauseCategory.CONFIG_ERROR: (
        ActionType.ROLLBACK_DEPLOYMENT,
        RiskLevel.MEDIUM,
        "Roll back or restore the service configuration to a known-good environment state.",
    ),
    RootCauseCategory.DEPENDENCY_LATENCY: (
        ActionType.ROLLBACK_DEPLOYMENT,
        RiskLevel.MEDIUM,
        "Roll back the slow dependency change to restore normal response times.",
    ),
    RootCauseCategory.TRAFFIC_OVERLOAD: (
        ActionType.SCALE_SERVICE,
        RiskLevel.LOW,
        "Scale out the ingress service replicas to absorb the incoming request surge.",
    ),
    RootCauseCategory.BAD_DEPLOY: (
        ActionType.ROLLBACK_DEPLOYMENT,
        RiskLevel.MEDIUM,
        "Roll back the newly deployed service version to eliminate elevated 5xx errors.",
    ),
}

_LEAF_DEPENDENCY_SERVICES = {Service.PAYMENTS.value, Service.INVENTORY.value}


def _count_runtime_sources(
    findings: list[dict[str, Any]],
    target_service: str,
    include_loadgen: bool = False,
) -> int:
    """Count distinct runtime agent families (metrics, logs) supporting a service."""
    allowed_services = {target_service}
    if include_loadgen:
        allowed_services.add(Service.LOADGEN.value)
    sources = {
        str(f.get("source_agent", ""))
        for f in findings
        if f.get("service") in allowed_services
        and f.get("source_agent") in {"metrics_agent", "logs_agent", "single_agent"}
    }
    return len(sources)


def _compute_change_fit(
    category: str,
    target_service: str,
    findings: list[dict[str, Any]],
) -> float:
    """Return confidence adjustment from whether recent changes match or distract."""
    change_findings = [
        f for f in findings if f.get("source_agent") == "changes_agent"
    ]
    if not change_findings:
        return 0.0

    expected_types: dict[str, set[str]] = {
        RootCauseCategory.BAD_DEPLOY.value: {"version", "config"},
        RootCauseCategory.RESOURCE_MEMORY.value: {"resource_limit", "config"},
        RootCauseCategory.DB_CONNECTION_POOL.value: {"version", "config"},
        RootCauseCategory.CONFIG_ERROR.value: {"config"},
        RootCauseCategory.DEPENDENCY_LATENCY.value: {"config"},
        RootCauseCategory.TRAFFIC_OVERLOAD.value: {"config"},
    }
    fitting_services = {target_service}
    if category == RootCauseCategory.TRAFFIC_OVERLOAD.value:
        fitting_services.add(Service.LOADGEN.value)

    has_fitting_change = False
    unrelated_count = 0
    wanted = expected_types.get(category, set())
    for f in change_findings:
        svc = str(f.get("service", ""))
        ctype = str(f.get("values", {}).get("change_type", ""))
        if svc in fitting_services and ctype in wanted:
            has_fitting_change = True
        elif svc not in fitting_services:
            unrelated_count += 1

    fit = 0.10 if has_fitting_change else 0.0
    if unrelated_count > 0:
        fit -= min(0.12, 0.08 * unrelated_count)
    return round(fit, 3)


def _signal_onset(finding: dict[str, Any] | None) -> str | None:
    if not finding:
        return None
    val = finding.get("values", {}).get("onset_at")
    return str(val) if val else None


def score_hypotheses(
    incident: dict[str, Any],
    findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Score (RootCauseCategory, service) pairs deterministically from observable findings."""
    by_service: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        svc = str(finding.get("service", ""))
        by_service.setdefault(svc, []).append(finding)

    # Identify earliest onset timestamp across all metric findings for overlap tie-breaking.
    all_onsets = [
        str(f.get("values", {}).get("onset_at"))
        for f in findings
        if f.get("values", {}).get("onset_at")
    ]
    earliest_global_onset = min(all_onsets) if all_onsets else None

    downstream_unhealthy = any(
        (
            f.get("service") in {"inventory", "checkout", "payments"}
            and f.get("signal") in {"restart_count", "zero_traffic"}
        )
        or (
            f.get("service") == "checkout"
            and "database connection" in str(f.get("detail", "")).lower()
        )
        for f in findings
    )
    checkout_has_errors = any(
        f.get("service") == "checkout" and f.get("signal") in {"error_rate", "p95_latency"}
        for f in findings
    )

    candidates: list[dict[str, Any]] = []
    services_to_score = sorted(by_service.keys()) or [
        str(s) for s in incident.get("suspected_services", [])
    ]

    def _add_candidate(
        category: RootCauseCategory,
        svc: str,
        raw_score: float,
        supporting_ids: list[str],
        onset_at: str | None = None,
        include_loadgen: bool = False,
    ) -> None:
        if raw_score <= 0:
            return
        # Small bonus if this hypothesis's primary signal started at the earliest onset.
        if onset_at and earliest_global_onset and onset_at <= earliest_global_onset:
            raw_score += 0.08
        runtime_sources = _count_runtime_sources(
            findings, svc, include_loadgen=include_loadgen
        )
        change_fit = _compute_change_fit(category.value, svc, findings)
        candidates.append(
            {
                "category": category.value,
                "service": svc,
                "score": round(min(1.0, raw_score), 3),
                "raw_score": round(raw_score, 3),
                "independent_sources": runtime_sources,
                "change_fit": change_fit,
                "onset_at": onset_at,
                "finding_ids": supporting_ids,
            }
        )

    for svc in services_to_score:
        svc_findings = by_service.get(svc, [])
        signals = {str(f.get("signal", "")): f for f in svc_findings}
        runtime_findings = [
            f for f in svc_findings if f.get("source_agent") != "changes_agent"
        ]
        change_findings = [
            f for f in svc_findings if f.get("source_agent") == "changes_agent"
        ]
        runtime_text = " ".join(
            f"{f.get('detail', '')} {json.dumps(f.get('values', {}))}" for f in runtime_findings
        ).lower()
        change_text = " ".join(
            f"{f.get('detail', '')} {json.dumps(f.get('values', {}))}" for f in change_findings
        ).lower()
        supporting_ids = [str(f["id"]) for f in svc_findings if f.get("id")]

        # Without runtime metrics/logs on a service, changes alone must remain low-confidence context.
        has_runtime = bool(runtime_findings)

        # 1. Resource / memory growth pattern
        mem_score = 0.0
        if "memory_trend" in signals:
            mem_score += 0.50
        if "restart_count" in signals:
            mem_score += 0.30
        if "cache" in runtime_text:
            mem_score += 0.10
        if has_runtime and ("memory limit" in change_text or "resource_limit" in change_text):
            mem_score += 0.10
        _add_candidate(
            RootCauseCategory.RESOURCE_MEMORY,
            svc,
            mem_score,
            supporting_ids,
            onset_at=_signal_onset(signals.get("memory_trend")),
        )

        # 2. DB connection pool contention pattern
        db_score = 0.0
        if "p95_latency" in signals and "error_rate" in signals:
            db_score += 0.35
            err_rate = float(signals["error_rate"].get("values", {}).get("error_rate", 0.0))
            if err_rate >= 0.5:
                db_score += 0.10
        if any(tok in runtime_text for tok in ("database connection", "pooltimeout")):
            db_score += 0.40
        if has_runtime and ("version" in change_text or "db_pool_size" in change_text):
            db_score += 0.08
        if svc == Service.FRONTEND.value and checkout_has_errors:
            db_score -= 0.25
        _add_candidate(
            RootCauseCategory.DB_CONNECTION_POOL,
            svc,
            db_score,
            supporting_ids,
            onset_at=_signal_onset(signals.get("error_rate")),
        )

        # 3. Config / startup error pattern
        cfg_score = 0.0
        if "restart_count" in signals and "memory_trend" not in signals:
            restarts = int(signals["restart_count"].get("values", {}).get("restart_count", 0))
            cfg_score += 0.40 if restarts >= 2 or "zero_traffic" in signals else 0.20
        if any(tok in runtime_text for tok in ("invalid database_url", "cannot start", "valueerror")):
            cfg_score += 0.40
        if has_runtime and "database_url" in change_text and "config" in change_text:
            cfg_score += 0.10
        _add_candidate(
            RootCauseCategory.CONFIG_ERROR,
            svc,
            cfg_score,
            supporting_ids,
            onset_at=_signal_onset(signals.get("restart_count")),
        )

        # 4. Dependency latency pattern (high latency without high 5xx errors)
        lat_score = 0.0
        if "p95_latency" in signals and "error_rate" not in signals:
            lat_score += 0.35
            if svc in _LEAF_DEPENDENCY_SERVICES:
                lat_score += 0.15
        if any(tok in runtime_text for tok in ("latency elevated", "card processor")):
            lat_score += 0.40
        if has_runtime and "delay_ms" in change_text:
            lat_score += 0.10
        _add_candidate(
            RootCauseCategory.DEPENDENCY_LATENCY,
            svc,
            lat_score,
            supporting_ids,
            onset_at=_signal_onset(signals.get("p95_latency")),
        )

        # 5. Traffic overload pattern
        traffic_score = 0.0
        if "request_rate_jump" in signals:
            traffic_score += 0.48
            if "error_rate" not in signals and "p95_latency" not in signals:
                traffic_score += 0.15
            if svc == Service.FRONTEND.value:
                traffic_score += 0.25
        if has_runtime and "loadgen_interval_seconds" in change_text:
            traffic_score += 0.05
        _add_candidate(
            RootCauseCategory.TRAFFIC_OVERLOAD,
            svc,
            traffic_score,
            supporting_ids,
            onset_at=_signal_onset(signals.get("request_rate_jump")),
            include_loadgen=True,
        )

        # 6. Bad deployment 5xx regression pattern
        deploy_score = 0.0
        if "error_rate" in signals and "p95_latency" not in signals and "restart_count" not in signals:
            deploy_score += 0.40
        if any(tok in runtime_text for tok in ("failed to process purchase", "keyerror")) and (
            "upstream connection failed" not in runtime_text
        ):
            deploy_score += 0.30
        if has_runtime and '"version"' in change_text and "error_rate" in signals:
            deploy_score += 0.15
        if svc == Service.FRONTEND.value and downstream_unhealthy:
            deploy_score -= 0.30
        _add_candidate(
            RootCauseCategory.BAD_DEPLOY,
            svc,
            deploy_score,
            supporting_ids,
            onset_at=_signal_onset(signals.get("error_rate")),
        )

    candidates.sort(key=lambda item: (item["raw_score"], item["independent_sources"]), reverse=True)
    return candidates


def compute_confidence(best: dict[str, Any], ranked: list[dict[str, Any]]) -> float:
    """Derive non-saturated confidence from signal strength, margin, agreement, and change fit."""
    best_raw = float(best.get("raw_score", best["score"]))
    second_raw = 0.0
    for item in ranked[1:]:
        if item["category"] != best["category"] or item["service"] != best["service"]:
            second_raw = float(item.get("raw_score", item["score"]))
            break

    margin = max(0.0, best_raw - second_raw)
    runtime_sources = int(best.get("independent_sources", 1))
    change_fit = float(best.get("change_fit", 0.0))

    strength_term = min(1.0, best_raw / 1.15)
    margin_term = min(1.0, margin / 0.70)
    agreement_term = min(1.0, runtime_sources / 2.0)

    conf = (
        0.40 * strength_term
        + 0.24 * margin_term
        + 0.20 * agreement_term
        + change_fit
    )
    return round(max(0.05, min(0.95, conf)), 3)


def get_playbook_action(category: RootCauseCategory | str) -> ActionType | None:
    """Return the code-level playbook action for a root cause category, if defined."""
    try:
        cat = category if isinstance(category, RootCauseCategory) else RootCauseCategory(str(category))
    except ValueError:
        return None
    entry = ACTION_PLAYBOOK.get(cat)
    return entry[0] if entry is not None else None


def compute_rule_evidence_score(
    incident: dict[str, Any] | BaseModel,
    findings: list[dict[str, Any] | BaseModel],
) -> float:
    """Compute the rule-based calibrated evidence score as an independent cross-check."""
    inc_dict = incident.model_dump(mode="json") if isinstance(incident, BaseModel) else incident
    finding_dicts = [
        f.model_dump(mode="json") if isinstance(f, BaseModel) else f for f in findings
    ]
    ranked = score_hypotheses(inc_dict, finding_dicts)
    if not ranked:
        return 0.2
    return compute_confidence(ranked[0], ranked)


def _normalize_compact_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map compact prompt finding keys (`source`, `text`) back to full Finding keys."""
    normalized: list[dict[str, Any]] = []
    for f in findings:
        item = dict(f)
        if "source_agent" not in item and "source" in item:
            item["source_agent"] = item["source"]
        if "detail" not in item and "text" in item:
            item["detail"] = item["text"]
        normalized.append(item)
    return normalized


def _findings_from_single_tables(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Reconstruct minimal finding dicts inside MockLLMClient for single-mode baseline tests."""
    reconstructed: list[dict[str, Any]] = []
    logs_by_svc = {
        str(row.get("service", "")): row for row in payload.get("service_logs_table", [])
    }
    for row in payload.get("service_metrics_table", []):
        svc = str(row.get("service", ""))
        fid = str(row.get("finding_id", f"f_single_{svc}"))
        err_rate = float(row.get("error_rate", 0.0))
        peak_lat = float(row.get("peak_p95_seconds", 0.0))
        restarts = int(row.get("restarts", 0))
        log_row = logs_by_svc.get(svc, {})
        log_lines = [str(item.get("message", "")) for item in log_row.get("top_logs", [])]
        detail = (
            f"Raw snapshot for {svc}: err_rate={err_rate:.2f}, peak_p95={peak_lat:.2f}s, "
            f"restarts={restarts}; logs={log_lines}"
        )
        if restarts >= 1:
            reconstructed.append(
                {
                    "id": fid,
                    "source_agent": "single_agent",
                    "service": svc,
                    "signal": "restart_count",
                    "detail": detail,
                    "values": {"restart_count": restarts},
                }
            )
        if peak_lat >= 1.0:
            reconstructed.append(
                {
                    "id": fid,
                    "source_agent": "single_agent",
                    "service": svc,
                    "signal": "p95_latency",
                    "detail": detail,
                    "values": {"peak_p95_seconds": peak_lat},
                }
            )
        if err_rate >= 0.05:
            reconstructed.append(
                {
                    "id": fid,
                    "source_agent": "single_agent",
                    "service": svc,
                    "signal": "error_rate",
                    "detail": detail,
                    "values": {"error_rate": err_rate},
                }
            )
        if restarts == 0 and peak_lat < 1.0 and err_rate < 0.05:
            reconstructed.append(
                {
                    "id": fid,
                    "source_agent": "single_agent",
                    "service": svc,
                    "signal": "raw_telemetry",
                    "detail": detail,
                    "values": {"error_rate": err_rate, "peak_p95_seconds": peak_lat},
                }
            )
    for ch in payload.get("recent_changes", []):
        svc = str(ch.get("service", ""))
        ctype = str(ch.get("change_type", ""))
        reconstructed.append(
            {
                "id": str(ch.get("finding_id", "")),
                "source_agent": "changes_agent",
                "service": svc,
                "signal": f"change_{ctype}",
                "detail": f"Change on {svc}: {ch.get('summary', '')}",
                "values": {"change_type": ctype, "summary": ch.get("summary", "")},
            }
        )
    return reconstructed


class MockLLMClient:
    """Deterministic pattern-scoring reasoner that emits strict Diagnosis or LLMDiagnosisOutput JSON."""

    def __init__(self) -> None:
        self.model = "mock-sre-v1"
        self.last_call: LLMCallRecord | None = None

    def complete_json(
        self,
        system: str,
        prompt: str,
        schema: type[BaseModel],
    ) -> dict[str, Any]:
        """Parse findings from `prompt`, score failure patterns, and return structured JSON."""
        del system  # Unused in deterministic mode.
        t0 = time.perf_counter()
        payload = json.loads(prompt)
        incident: dict[str, Any] = payload["incident"]
        if "service_metrics_table" in payload and "findings" not in payload:
            findings = _findings_from_single_tables(payload)
        else:
            raw_findings: list[dict[str, Any]] = payload.get("findings", [])
            findings = _normalize_compact_findings(raw_findings)
        low_conf_threshold = float(payload.get("low_confidence_threshold", 0.6))
        diagnosed_at = payload.get("diagnosed_at") or incident["detected_at"]

        ranked = payload.get("ranked_hypotheses") or score_hypotheses(incident, findings)

        if not ranked:
            suspected = incident.get("suspected_services", [Service.FRONTEND.value])
            if schema is LLMDiagnosisOutput:
                out = {
                    "root_cause_category": RootCauseCategory.UNKNOWN.value,
                    "affected_service": suspected[0],
                    "proposed_action": None,
                    "target_service": None,
                    "confidence": 0.2,
                    "evidence_finding_ids": [],
                    "short_rationale": "Insufficient runtime evidence to determine root cause automatically.",
                    "alternatives": [],
                }
            else:
                out = {
                    "incident_id": incident["id"],
                    "affected_service": suspected[0],
                    "root_cause_category": RootCauseCategory.UNKNOWN.value,
                    "summary": "Insufficient runtime evidence to determine root cause automatically.",
                    "confidence": 0.2,
                    "evidence": [],
                    "proposed_action": None,
                    "needs_human_review": True,
                    "alternatives": [],
                    "diagnosed_at": diagnosed_at,
                }
            self.last_call = LLMCallRecord(
                provider="mock",
                model=self.model,
                raw_text=json.dumps(out),
                parse_result="ok",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
            return out

        best = ranked[0]
        category = RootCauseCategory(best["category"])
        target_service = best["service"]
        confidence = compute_confidence(best, ranked)
        needs_review = confidence < low_conf_threshold

        # Gather up to 4 real finding references, prioritizing runtime signals over change context.
        finding_by_id = {str(f["id"]): f for f in findings if f.get("id")}
        selected_ids = [fid for fid in best.get("finding_ids", []) if fid in finding_by_id]
        if not selected_ids:
            selected_ids = list(finding_by_id.keys())
        priority = {"metrics_agent": 0, "logs_agent": 1, "changes_agent": 2, "single_agent": 0}
        selected_ids.sort(
            key=lambda fid: (
                priority.get(str(finding_by_id[fid].get("source_agent", "")), 3),
                fid,
            )
        )
        chosen_ids = selected_ids[:4]
        evidence = [
            {"finding_id": fid, "summary": finding_by_id[fid]["detail"]}
            for fid in chosen_ids
        ]

        alternatives = [
            f"{item['category']} on {item['service']} (score={item['score']:.2f})"
            for item in ranked[1:3]
        ]

        summary = (
            f"Observed {category.value.replace('_', ' ')} symptoms on {target_service} "
            f"(confidence {confidence:.2f}, {len(evidence)} supporting finding(s))."
        )

        if schema is LLMDiagnosisOutput:
            action_value: str | None = None
            action_target: str | None = None
            if not needs_review and category in ACTION_PLAYBOOK:
                action_type, _risk_level, _rationale = ACTION_PLAYBOOK[category]
                action_value = action_type.value
                action_target = target_service
            out = {
                "root_cause_category": category.value,
                "affected_service": target_service,
                "proposed_action": action_value,
                "target_service": action_target,
                "confidence": confidence,
                "evidence_finding_ids": chosen_ids,
                "short_rationale": summary,
                "alternatives": alternatives,
            }
        else:
            proposed_action: dict[str, Any] | None = None
            if not needs_review and category in ACTION_PLAYBOOK:
                action_type, risk_level, rationale = ACTION_PLAYBOOK[category]
                proposed_action = {
                    "action": action_type.value,
                    "target_service": target_service,
                    "parameters": {"reason_category": category.value},
                    "risk_level": risk_level.value,
                    "rationale": rationale,
                }
            out = {
                "incident_id": incident["id"],
                "affected_service": target_service,
                "root_cause_category": category.value,
                "summary": summary,
                "confidence": confidence,
                "evidence": evidence,
                "proposed_action": proposed_action,
                "needs_human_review": needs_review,
                "alternatives": alternatives,
                "diagnosed_at": diagnosed_at,
            }

        self.last_call = LLMCallRecord(
            provider="mock",
            model=self.model,
            raw_text=json.dumps(out),
            parse_result="ok",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
        return out
