"""Phase 4A tests: FakeRunner end-to-end remediation and Verifier outcomes on recorded metrics."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_sre.models import (
    ActionType,
    Diagnosis,
    EvidenceItem,
    ProposedAction,
    RiskLevel,
    RootCauseCategory,
    Service,
)
from approval_service.audit import verify_chain
from approval_service.config import ApprovalSettings
from approval_service.models import (
    IncidentStatus,
    ServiceBaseline,
    VerificationOutcome,
)
from approval_service.runner import FakeRunner
from approval_service.security import SafetyError
from approval_service.service import ApprovalService
from approval_service.verifier import ServicePollSnapshot, Verifier


def _diag(
    *,
    incident_id: str = "inc_e2e",
    affected_service: Service = Service.PAYMENTS,
    category: RootCauseCategory = RootCauseCategory.RESOURCE_MEMORY,
    action: ActionType | None = ActionType.RESTART_SERVICE,
    target_service: Service | None = Service.PAYMENTS,
    parameters: dict | None = None,
    needs_human_review: bool = False,
) -> Diagnosis:
    proposed = None
    if action is not None and target_service is not None:
        proposed = ProposedAction(
            action=action,
            target_service=target_service,
            parameters=parameters or {},
            risk_level=RiskLevel.LOW,
            rationale="Restart or roll back affected service.",
        )
    return Diagnosis(
        incident_id=incident_id,
        affected_service=affected_service,
        root_cause_category=category,
        summary="Diagnosis summary.",
        confidence=0.84,
        rule_evidence_score=0.81,
        evidence=[EvidenceItem(finding_id="f_1", summary="Observed anomaly")],
        proposed_action=proposed,
        needs_human_review=needs_human_review,
        diagnosed_at=datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc),
    )


class _SequenceProbe:
    """Replays pre-recorded per-service ServicePollSnapshot sequences."""

    def __init__(self, sequences: dict[str, list[ServicePollSnapshot]]) -> None:
        self.sequences = sequences
        self.indices: dict[str, int] = {svc: 0 for svc in sequences}

    def poll(self, service: str) -> ServicePollSnapshot:
        seq = self.sequences[service]
        idx = min(self.indices[service], len(seq) - 1)
        self.indices[service] += 1
        return seq[idx]


def _snap(
    t_offset_s: int,
    service: str,
    *,
    health_ok: bool = True,
    metrics_ok: bool = True,
    reqs: float = 0.0,
    errs: float = 0.0,
    mem_mib: float = 65.0,
    p95_bucket: str = "0.05",
    restarts: int = 0,
) -> ServicePollSnapshot:
    ts = datetime(2026, 12, 11, 12, 10, 0, tzinfo=timezone.utc) + timedelta(seconds=t_offset_s)
    buckets = {"0.05": 0.0, "0.1": 0.0, "1.0": 0.0, "2.5": 0.0, "5.0": 0.0, "+Inf": reqs}
    for k in ("0.05", "0.1", "1.0", "2.5", "5.0"):
        if float(k) >= float(p95_bucket):
            buckets[k] = reqs
    return ServicePollSnapshot(
        timestamp=ts,
        service=service,
        health_ok=health_ok,
        health_status_code=200 if health_ok else 503,
        metrics_ok=metrics_ok,
        requests_total=reqs,
        errors_total=errs,
        memory_bytes=mem_mib * 1024.0 * 1024.0,
        buckets=buckets,
        restart_count=restarts,
    )


def _settings(tmp_path: Path) -> ApprovalSettings:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  frontend:\n    image: agentic-sre/frontend:v1.0.0\n", encoding="utf-8")
    return ApprovalSettings(
        db_path=tmp_path / "incidents.db",
        audit_path=tmp_path / "audit.jsonl",
        kill_switch_path=tmp_path / "kill_switch.flag",
        base_compose_path=compose,
        verification_window_seconds=20,
        verification_poll_seconds=5,
    )


def test_fake_runner_end_to_end_recovered_and_audit_chain(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    probe = _SequenceProbe(
        {
            "frontend": [
                _snap(0, "frontend", reqs=100, errs=0, mem_mib=64),
                _snap(5, "frontend", reqs=120, errs=0, mem_mib=64),
                _snap(10, "frontend", reqs=140, errs=0, mem_mib=64),
                _snap(15, "frontend", reqs=160, errs=0, mem_mib=64),
                _snap(20, "frontend", reqs=180, errs=0, mem_mib=64),
            ]
        }
    )
    runner = FakeRunner(base_compose_path=settings.base_compose_path)
    verifier = Verifier(probe=probe, window_seconds=20, poll_interval_seconds=5, sleep_fn=lambda _: None)
    svc = ApprovalService(settings=settings, runner=runner, verifier=verifier)

    svc.set_dry_run(False, human_name="alice", confirm=True)
    diag = _diag(
        incident_id="inc_rollback",
        affected_service=Service.FRONTEND,
        category=RootCauseCategory.BAD_DEPLOY,
        action=ActionType.ROLLBACK_DEPLOYMENT,
        target_service=Service.FRONTEND,
    )
    rec = svc.submit_diagnosis(
        diag,
        baseline_metrics={"frontend": ServiceBaseline(error_rate=0.0, p95_latency_s=0.05)},
    )
    viewed = svc.get_incident(rec.id, viewer_name="alice")
    assert viewed.action_hash is not None
    svc.approve_incident(rec.id, human_name="alice", expected_action_hash=viewed.action_hash)
    done = svc.execute_incident(rec.id, human_name="alice")

    assert done.status == IncidentStatus.RECOVERED
    assert done.escalated is False
    assert done.execution_result is not None
    assert done.execution_result.details["override_file_used"] is False
    assert done.verification_result is not None
    assert done.verification_result.outcome == VerificationOutcome.RECOVERED
    ok, _ = verify_chain(settings.audit_path)
    assert ok is True


def test_fake_runner_clear_cache_unsupported_and_preconditions(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runner = FakeRunner(base_compose_path=settings.base_compose_path)
    svc = ApprovalService(settings=settings, runner=runner)
    svc.set_dry_run(False, human_name="alice", confirm=True)

    rec = svc.submit_diagnosis(
        _diag(
            incident_id="inc_cache",
            action=ActionType.CLEAR_CACHE,
            target_service=Service.PAYMENTS,
        )
    )
    assert rec.action_hash is not None
    svc.approve_incident(rec.id, human_name="alice", expected_action_hash=rec.action_hash)
    done = svc.execute_incident(rec.id, human_name="alice")
    assert done.status == IncidentStatus.FAILED
    assert done.escalated is True
    assert done.execution_result is not None
    assert done.execution_result.supported is False
    assert "not supported" in done.execution_result.message.lower()

    # Rollback precondition fails when base docker-compose.yml is missing.
    settings.base_compose_path.unlink()
    rec_rb = svc.submit_diagnosis(
        _diag(
            incident_id="inc_no_compose",
            affected_service=Service.FRONTEND,
            action=ActionType.ROLLBACK_DEPLOYMENT,
            target_service=Service.FRONTEND,
        )
    )
    assert rec_rb.action_hash is not None
    svc.approve_incident(rec_rb.id, human_name="alice", expected_action_hash=rec_rb.action_hash)
    with pytest.raises(SafetyError, match="base compose file not found"):
        svc.execute_incident(rec_rb.id, human_name="alice")

    # Needs-human-review diagnosis without action cannot be approved.
    no_act = svc.submit_diagnosis(
        _diag(
            incident_id="inc_manual",
            action=None,
            target_service=None,
            needs_human_review=True,
        )
    )
    assert no_act.action_hash is None
    with pytest.raises(SafetyError, match="human review"):
        svc.approve_incident(no_act.id, human_name="alice", expected_action_hash="")


def test_verifier_detects_not_recovered_on_reclimbing_memory_leak(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    # Restart cleared payments memory briefly (65 MiB), then it climbs rapidly again (~60 MiB/min).
    probe = _SequenceProbe(
        {
            "payments": [
                _snap(0, "payments", reqs=100, mem_mib=65.0),
                _snap(15, "payments", reqs=120, mem_mib=80.0),
                _snap(30, "payments", reqs=140, mem_mib=95.0),
                _snap(45, "payments", reqs=160, mem_mib=110.0),
                _snap(60, "payments", reqs=180, mem_mib=125.0),
            ],
            "checkout": [
                _snap(t, "checkout", reqs=100 + idx * 20, mem_mib=70.0)
                for idx, t in enumerate((0, 15, 30, 45, 60))
            ],
            "frontend": [
                _snap(t, "frontend", reqs=100 + idx * 20, mem_mib=70.0)
                for idx, t in enumerate((0, 15, 30, 45, 60))
            ],
        }
    )
    runner = FakeRunner(base_compose_path=settings.base_compose_path)
    verifier = Verifier(probe=probe, window_seconds=20, poll_interval_seconds=5, sleep_fn=lambda _: None)
    svc = ApprovalService(settings=settings, runner=runner, verifier=verifier)
    svc.set_dry_run(False, human_name="alice", confirm=True)

    rec = svc.submit_diagnosis(_diag(incident_id="inc_leak_restart"))
    assert rec.action_hash is not None
    svc.approve_incident(rec.id, human_name="alice", expected_action_hash=rec.action_hash)
    done = svc.execute_incident(rec.id, human_name="alice")

    assert done.status == IncidentStatus.NOT_RECOVERED
    assert done.escalated is True
    assert done.verification_result is not None
    assert done.verification_result.outcome == VerificationOutcome.NOT_RECOVERED
    assert any("climbing" in r for r in done.verification_result.reasons)
    # Must NOT auto-retry another action.
    assert len(runner.executed_calls) == 1


def test_verifier_not_recovered_and_inconclusive_cases() -> None:
    verifier = Verifier(window_seconds=20, poll_interval_seconds=5, sleep_fn=lambda _: None)

    # 1. Persistent high error rate on caller checkout -> not_recovered.
    report_err = verifier.evaluate_series(
        target_service="payments",
        series={
            "payments": [
                _snap(0, "payments", reqs=100, errs=0),
                _snap(5, "payments", reqs=120, errs=0),
                _snap(10, "payments", reqs=140, errs=0),
                _snap(15, "payments", reqs=160, errs=0),
            ],
            "checkout": [
                _snap(0, "checkout", reqs=100, errs=10),
                _snap(5, "checkout", reqs=120, errs=20),
                _snap(10, "checkout", reqs=140, errs=30),
                _snap(15, "checkout", reqs=160, errs=40),
            ],
            "frontend": [
                _snap(0, "frontend", reqs=100, errs=0),
                _snap(5, "frontend", reqs=120, errs=0),
                _snap(10, "frontend", reqs=140, errs=0),
                _snap(15, "frontend", reqs=160, errs=0),
            ],
        },
    )
    assert report_err.outcome == VerificationOutcome.NOT_RECOVERED
    assert report_err.escalate_to_human is True
    assert any("Caller checkout error rate" in r for r in report_err.reasons)

    # 2. High p95 latency on target -> not_recovered.
    report_lat = verifier.evaluate_series(
        target_service="frontend",
        series={
            "frontend": [
                _snap(0, "frontend", reqs=100, p95_bucket="2.5"),
                _snap(5, "frontend", reqs=120, p95_bucket="2.5"),
                _snap(10, "frontend", reqs=140, p95_bucket="2.5"),
                _snap(15, "frontend", reqs=160, p95_bucket="2.5"),
            ]
        },
    )
    assert report_lat.outcome == VerificationOutcome.NOT_RECOVERED
    assert any("p95 latency" in r for r in report_lat.reasons)

    # 3. Container restarted during verification -> not_recovered.
    report_rst = verifier.evaluate_series(
        target_service="frontend",
        series={
            "frontend": [
                _snap(0, "frontend", reqs=100, restarts=1),
                _snap(5, "frontend", reqs=120, restarts=1),
                _snap(10, "frontend", reqs=140, restarts=2),
                _snap(15, "frontend", reqs=160, restarts=2),
            ]
        },
    )
    assert report_rst.outcome == VerificationOutcome.NOT_RECOVERED
    assert any("restarted 1 time" in r for r in report_rst.reasons)

    # 4. Zero traffic while /health is 200 -> inconclusive.
    report_inc = verifier.evaluate_series(
        target_service="frontend",
        series={
            "frontend": [
                _snap(0, "frontend", reqs=100),
                _snap(5, "frontend", reqs=100),
                _snap(10, "frontend", reqs=100),
            ]
        },
    )
    assert report_inc.outcome == VerificationOutcome.INCONCLUSIVE
    assert report_inc.escalate_to_human is True
