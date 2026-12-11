"""Phase 4A tests: schemas, safety guards, approvals, audit hash chain, and package isolation."""

from __future__ import annotations

import ast
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentic_sre.models import (
    ActionType,
    Diagnosis,
    EvidenceItem,
    ProposedAction,
    RiskLevel,
    RootCauseCategory,
    Service,
)
from approval_service.audit import AuditLog, main as audit_cli_main, verify_chain
from approval_service.config import ApprovalSettings
from approval_service.models import IncidentRecord, IncidentStatus
from approval_service.runner import FakeRunner
from approval_service.security import (
    ActionHashMismatchError,
    KillSwitchActiveError,
    RateLimitExceededError,
    SafetyError,
    compute_action_hash,
)
from approval_service.service import ApprovalService
from approval_service.verifier import ServicePollSnapshot, Verifier

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_diagnosis(
    *,
    incident_id: str = "inc_100",
    affected_service: Service = Service.FRONTEND,
    category: RootCauseCategory = RootCauseCategory.BAD_DEPLOY,
    action: ActionType | None = ActionType.ROLLBACK_DEPLOYMENT,
    target_service: Service | None = Service.FRONTEND,
    parameters: dict | None = None,
    needs_human_review: bool = False,
) -> Diagnosis:
    proposed = None
    if action is not None and target_service is not None:
        proposed = ProposedAction(
            action=action,
            target_service=target_service,
            parameters=parameters or {},
            risk_level=RiskLevel.MEDIUM,
            rationale="Error rate spiked after v2.0.0 deploy.",
        )
    return Diagnosis(
        incident_id=incident_id,
        affected_service=affected_service,
        root_cause_category=category,
        summary="Frontend 5xx errors jumped after deployment.",
        confidence=0.88,
        rule_evidence_score=0.85,
        evidence=[EvidenceItem(finding_id="f_m1", summary="5xx rate 70%")],
        proposed_action=proposed,
        needs_human_review=needs_human_review,
        alternatives=["restart_service"],
        diagnosed_at=datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc),
    )


class _HealthyFakeProbe:
    """Deterministic probe returning healthy /metrics snapshots with steady traffic."""

    def __init__(self) -> None:
        self._tick = 0

    def poll(self, service: str) -> ServicePollSnapshot:
        self._tick += 1
        base_t = datetime(2026, 12, 11, 12, 5, 0, tzinfo=timezone.utc) + timedelta(
            seconds=self._tick * 5
        )
        req = float(self._tick * 20)
        return ServicePollSnapshot(
            timestamp=base_t,
            service=service,
            health_ok=True,
            health_status_code=200,
            metrics_ok=True,
            requests_total=req,
            errors_total=0.0,
            memory_bytes=68_000_000.0,
            buckets={"0.05": req, "0.1": req, "1.0": req, "+Inf": req},
            restart_count=0,
        )


def _make_settings(tmp_path: Path) -> ApprovalSettings:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  frontend:\n    image: agentic-sre/frontend:v1.0.0\n", encoding="utf-8")
    return ApprovalSettings(
        db_path=tmp_path / "incidents.db",
        audit_path=tmp_path / "audit.jsonl",
        kill_switch_path=tmp_path / "kill_switch.flag",
        base_compose_path=compose,
        approval_ttl_seconds=600,
        verification_window_seconds=10,
        verification_poll_seconds=5,
    )


def test_schema_validation_for_phase4_models() -> None:
    diag = _make_diagnosis()
    rec = IncidentRecord(
        id="inc_100_abcd",
        created_at=datetime.now(timezone.utc),
        diagnosis=diag,
        status=IncidentStatus.PENDING,
    )
    assert rec.status == IncidentStatus.PENDING

    with pytest.raises(ValidationError):
        IncidentRecord.model_validate(
            {
                "id": "inc_bad",
                "created_at": datetime.now(timezone.utc),
                "diagnosis": diag.model_dump(),
                "status": "unknown_status",
            }
        )

    with pytest.raises(ValidationError):
        IncidentRecord.model_validate(
            {
                "id": "inc_extra",
                "created_at": datetime.now(timezone.utc),
                "diagnosis": diag.model_dump(),
                "unexpected": 123,
            }
        )


def test_disallowed_action_and_non_actionable_service_rejected(tmp_path: Path) -> None:
    svc = ApprovalService(settings=_make_settings(tmp_path))

    # Disallowed action rejected at Diagnosis schema layer AND in security validator.
    with pytest.raises(ValidationError):
        _make_diagnosis(action="delete_database")  # type: ignore[arg-type]

    # Non-actionable service 'loadgen' is in agentic_sre.models.Service, but rejected by Phase 4!
    loadgen_diag = _make_diagnosis(
        affected_service=Service.LOADGEN,
        target_service=Service.LOADGEN,
        action=ActionType.RESTART_SERVICE,
    )
    with pytest.raises(SafetyError, match="not actionable"):
        svc.submit_diagnosis(loadgen_diag)

    # Unknown / postgres service rejected by Diagnosis schema and security guard.
    with pytest.raises(ValidationError):
        _make_diagnosis(target_service="postgres")  # type: ignore[arg-type]

    # Scale replicas above max rejected.
    bad_scale = _make_diagnosis(
        action=ActionType.SCALE_SERVICE,
        target_service=Service.FRONTEND,
        parameters={"replicas": 10},
    )
    with pytest.raises(SafetyError, match="exceeds allowed range"):
        svc.submit_diagnosis(bad_scale)


def test_approval_hash_binding_single_use_and_expiry(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    verifier = Verifier(probe=_HealthyFakeProbe(), window_seconds=10, poll_interval_seconds=5, sleep_fn=lambda _: None)
    svc = ApprovalService(settings=settings, runner=FakeRunner(base_compose_path=settings.base_compose_path), verifier=verifier)
    svc.set_dry_run(False, human_name="alice", confirm=True)

    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    rec = svc.submit_diagnosis(_make_diagnosis(), now=t0)
    assert rec.action_hash is not None

    # Hash mismatch during approval is refused.
    with pytest.raises(ActionHashMismatchError):
        svc.approve_incident(rec.id, human_name="alice", expected_action_hash="0" * 64, now=t0)

    # Valid approval succeeds.
    approved = svc.approve_incident(rec.id, human_name="alice", expected_action_hash=rec.action_hash, now=t0)
    assert approved.status == IncidentStatus.APPROVED
    assert approved.approved_by == "human:alice"

    # Execute consumes approval (single use).
    done = svc.execute_incident(rec.id, human_name="alice", now=t0 + timedelta(seconds=10))
    assert done.status == IncidentStatus.RECOVERED
    assert done.approval_used is True

    # Second execution attempt fails (single-use enforced).
    with pytest.raises(SafetyError, match="already been used|not 'approved'"):
        svc.execute_incident(rec.id, human_name="alice", now=t0 + timedelta(seconds=20))

    # Expiry test: approve inc_2, then advance past 10 minutes.
    rec2 = svc.submit_diagnosis(_make_diagnosis(incident_id="inc_200"), now=t0)
    assert rec2.action_hash is not None
    svc.approve_incident(rec2.id, human_name="alice", expected_action_hash=rec2.action_hash, now=t0)
    with pytest.raises(SafetyError, match="expired"):
        svc.execute_incident(rec2.id, human_name="alice", now=t0 + timedelta(minutes=11))
    expired = svc.get_incident(rec2.id, now=t0 + timedelta(minutes=11))
    assert expired.status == IncidentStatus.EXPIRED

    # Tampered DB proposal parameters must fail hash recomputation on execute.
    rec3 = svc.submit_diagnosis(_make_diagnosis(incident_id="inc_300"), now=t0)
    assert rec3.action_hash is not None
    svc.approve_incident(rec3.id, human_name="alice", expected_action_hash=rec3.action_hash, now=t0)
    with sqlite3.connect(str(settings.db_path)) as conn:
        row = conn.execute("SELECT diagnosis_json FROM incidents WHERE id = ?;", (rec3.id,)).fetchone()
        tampered = json.loads(row[0])
        tampered["proposed_action"]["target_service"] = "payments"
        conn.execute("UPDATE incidents SET diagnosis_json = ? WHERE id = ?;", (json.dumps(tampered), rec3.id))
    with pytest.raises(ActionHashMismatchError):
        svc.execute_incident(rec3.id, human_name="alice", now=t0 + timedelta(seconds=5))


def test_rejection_requires_reason_and_blocks_execution(tmp_path: Path) -> None:
    svc = ApprovalService(settings=_make_settings(tmp_path))
    rec = svc.submit_diagnosis(_make_diagnosis())

    with pytest.raises(SafetyError, match="reason"):
        svc.reject_incident(rec.id, human_name="bob", reason="   ")

    rejected = svc.reject_incident(rec.id, human_name="bob", reason="False alarm during deploy")
    assert rejected.status == IncidentStatus.REJECTED
    assert rejected.rejected_by == "human:bob"
    assert rejected.rejection_reason == "False alarm during deploy"

    with pytest.raises(SafetyError):
        svc.execute_incident(rec.id, human_name="bob")


def test_dry_run_default_and_confirmation_and_kill_switch(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    runner = FakeRunner(base_compose_path=settings.base_compose_path)
    svc = ApprovalService(settings=settings, runner=runner)

    # Dry-run defaults to ON.
    assert svc.store.get_dry_run() is True

    # Turning dry-run OFF without confirmation is rejected.
    with pytest.raises(SafetyError, match="confirmation"):
        svc.set_dry_run(False, human_name="alice", confirm=False)
    assert svc.store.get_dry_run() is True

    # Execute in dry-run mode: does not mutate real containers, logs dry_run event.
    rec = svc.submit_diagnosis(_make_diagnosis())
    assert rec.action_hash is not None
    svc.approve_incident(rec.id, human_name="alice", expected_action_hash=rec.action_hash)
    dry_done = svc.execute_incident(rec.id, human_name="alice")
    assert dry_done.status == IncidentStatus.EXECUTED
    assert dry_done.dry_run is True
    assert dry_done.execution_result is not None
    assert dry_done.execution_result.dry_run is True
    assert runner.executed_calls[-1]["dry_run"] is True

    # Kill switch blocks execution even when dry-run is OFF.
    svc.set_dry_run(False, human_name="alice", confirm=True)
    svc.set_kill_switch(True, human_name="alice", reason="Maintenance window")
    rec2 = svc.submit_diagnosis(_make_diagnosis(incident_id="inc_ks"))
    assert rec2.action_hash is not None
    svc.approve_incident(rec2.id, human_name="alice", expected_action_hash=rec2.action_hash)
    with pytest.raises(KillSwitchActiveError):
        svc.execute_incident(rec2.id, human_name="alice")


def test_rate_limits_hourly_and_single_concurrency(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    verifier = Verifier(probe=_HealthyFakeProbe(), window_seconds=10, poll_interval_seconds=5, sleep_fn=lambda _: None)
    svc = ApprovalService(
        settings=settings,
        runner=FakeRunner(base_compose_path=settings.base_compose_path),
        verifier=verifier,
    )
    svc.set_dry_run(False, human_name="alice", confirm=True)
    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)

    # 3 executions on frontend succeed; 4th within 1 hour is blocked.
    for i in range(3):
        rec = svc.submit_diagnosis(_make_diagnosis(incident_id=f"inc_rl_{i}"), now=t0)
        assert rec.action_hash is not None
        svc.approve_incident(rec.id, human_name="alice", expected_action_hash=rec.action_hash, now=t0)
        done = svc.execute_incident(rec.id, human_name="alice", now=t0 + timedelta(seconds=i + 1))
        assert done.status == IncidentStatus.RECOVERED

    rec4 = svc.submit_diagnosis(_make_diagnosis(incident_id="inc_rl_3"), now=t0)
    assert rec4.action_hash is not None
    svc.approve_incident(rec4.id, human_name="alice", expected_action_hash=rec4.action_hash, now=t0)
    with pytest.raises(RateLimitExceededError, match="Rate limit exceeded"):
        svc.execute_incident(rec4.id, human_name="alice", now=t0 + timedelta(minutes=10))

    # Another service (payments) is still allowed, unless another incident is currently executing.
    rec_pay = svc.submit_diagnosis(
        _make_diagnosis(
            incident_id="inc_pay",
            affected_service=Service.PAYMENTS,
            action=ActionType.RESTART_SERVICE,
            target_service=Service.PAYMENTS,
        ),
        now=t0,
    )
    assert rec_pay.action_hash is not None
    svc.approve_incident(rec_pay.id, human_name="alice", expected_action_hash=rec_pay.action_hash, now=t0)

    # Simulate an in-flight execution in SQLite to test concurrency limit=1.
    with sqlite3.connect(str(settings.db_path)) as conn:
        conn.execute("UPDATE incidents SET status = 'executing' WHERE id LIKE 'inc_rl_0%';")
    with pytest.raises(RateLimitExceededError, match="already in progress"):
        svc.execute_incident(rec_pay.id, human_name="alice", now=t0 + timedelta(seconds=30))


def test_audit_hash_chain_verification_and_tamper_detection(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    log = AuditLog(audit_path)
    h = compute_action_hash("inc_1", "restart_service", "payments", {})
    log.append("proposal", actor="system:detector", incident_id="inc_1", action_hash=h)
    log.append("view", actor="human:alice", incident_id="inc_1", action_hash=h)
    log.append("approval", actor="human:alice", incident_id="inc_1", action_hash=h)

    ok, msgs = verify_chain(audit_path)
    assert ok is True, msgs
    assert audit_cli_main(["verify", "--path", str(audit_path)]) == 0

    original_lines = audit_path.read_text(encoding="utf-8").splitlines()

    # 1. Tamper with a field on line 2.
    tampered_lines = list(original_lines)
    entry2 = json.loads(tampered_lines[1])
    entry2["actor"] = "human:mallory"
    tampered_lines[1] = json.dumps(entry2)
    tampered_file = tmp_path / "tampered_field.jsonl"
    tampered_file.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")
    ok_field, errs_field = verify_chain(tampered_file)
    assert ok_field is False
    assert any("entry_hash mismatch" in e for e in errs_field)
    assert audit_cli_main(["verify", "--path", str(tampered_file)]) == 1

    # 2. Delete middle line -> breaks sequence & prev_hash chain.
    deleted_file = tmp_path / "deleted_line.jsonl"
    deleted_file.write_text(original_lines[0] + "\n" + original_lines[2] + "\n", encoding="utf-8")
    ok_del, errs_del = verify_chain(deleted_file)
    assert ok_del is False
    assert any("sequence mismatch" in e or "prev_hash mismatch" in e for e in errs_del)


def test_isolation_boundaries_no_cross_imports_or_ground_truth() -> None:
    agentic_dir = REPO_ROOT / "agentic_sre"
    approval_dir = REPO_ROOT / "approval_service"

    for py_file in agentic_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("approval_service"), (
                        f"{py_file} imports forbidden module {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("approval_service"), (
                    f"{py_file} imports from forbidden module {node.module}"
                )

    for py_file in approval_dir.rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "ground_truth" not in text, f"{py_file} must never reference ground_truth"
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("faultinjector"), (
                        f"{py_file} imports forbidden module {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("faultinjector"), (
                    f"{py_file} imports from forbidden module {node.module}"
                )
