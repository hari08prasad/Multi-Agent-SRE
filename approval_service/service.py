"""Core ApprovalService orchestrating validation, approvals, dry-run, execution, verification, and audit."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from agentic_sre.models import Diagnosis
from approval_service.audit import AuditLog, verify_chain
from approval_service.config import ApprovalSettings
from approval_service.models import (
    AuditEntry,
    IncidentRecord,
    IncidentStatus,
    ServiceBaseline,
    VerificationOutcome,
)
from approval_service.runner import ActionRunner, FakeRunner
from approval_service.security import (
    ActionHashMismatchError,
    KillSwitch,
    KillSwitchActiveError,
    SafetyError,
    compute_action_hash,
    format_human_actor,
    validate_proposed_action,
)
from approval_service.store import IncidentStore
from approval_service.verifier import Verifier


class ApprovalService:
    """High-level coordinator for human-approved, single-use, audited remediation."""

    def __init__(
        self,
        settings: ApprovalSettings | None = None,
        runner: ActionRunner | None = None,
        verifier: Verifier | None = None,
    ) -> None:
        self.settings = settings or ApprovalSettings()
        self.store = IncidentStore(self.settings.db_path)
        self.audit = AuditLog(self.settings.audit_path)
        self.kill_switch = KillSwitch(self.settings.kill_switch_path)
        self.runner: ActionRunner = runner or FakeRunner(
            base_compose_path=self.settings.base_compose_path,
            project_name=self.settings.compose_project_name,
            max_scale_replicas=self.settings.max_scale_replicas,
        )
        self.verifier = verifier or Verifier(
            window_seconds=self.settings.verification_window_seconds,
            poll_interval_seconds=self.settings.verification_poll_seconds,
        )

    def submit_diagnosis(
        self,
        diagnosis: Diagnosis | dict[str, Any],
        baseline_metrics: dict[str, ServiceBaseline | dict[str, Any]] | None = None,
        actor: str = "system:detector",
        incident_id: str | None = None,
        now: datetime | None = None,
        timeline: dict[str, Any] | None = None,
    ) -> IncidentRecord:
        """Validate a Phase 3 Diagnosis, compute its action hash, store it, and audit the proposal."""
        validated_diag = (
            diagnosis if isinstance(diagnosis, Diagnosis) else Diagnosis.model_validate(diagnosis)
        )
        action_hash: str | None = None
        record_id = incident_id or f"{validated_diag.incident_id}_{uuid.uuid4().hex[:8]}"

        if validated_diag.proposed_action is not None:
            proposed = validate_proposed_action(
                validated_diag.proposed_action,
                max_scale_replicas=self.settings.max_scale_replicas,
            )
            action_hash = compute_action_hash(
                incident_id=record_id,
                action=proposed.action,
                target_service=proposed.target_service,
                parameters=proposed.parameters,
            )

        parsed_baselines: dict[str, ServiceBaseline] = {}
        for svc, val in (baseline_metrics or {}).items():
            parsed_baselines[svc] = (
                val if isinstance(val, ServiceBaseline) else ServiceBaseline.model_validate(val)
            )

        created_at = now or datetime.now(timezone.utc)
        record = IncidentRecord(
            id=record_id,
            created_at=created_at,
            diagnosis=validated_diag,
            status=IncidentStatus.PENDING,
            action_hash=action_hash,
            baseline_metrics=parsed_baselines,
            timeline=dict(timeline or {}),
        )
        self.store.create_incident(record)
        self.audit.append(
            event_type="proposal",
            actor=actor,
            incident_id=record.id,
            action_hash=action_hash,
            details={
                "affected_service": validated_diag.affected_service.value,
                "root_cause_category": validated_diag.root_cause_category.value,
                "confidence": validated_diag.confidence,
                "rule_evidence_score": validated_diag.rule_evidence_score,
                "needs_human_review": validated_diag.needs_human_review,
                "timeline": dict(timeline or {}),
                "proposed_action": (
                    validated_diag.proposed_action.model_dump(mode="json")
                    if validated_diag.proposed_action
                    else None
                ),
            },
            timestamp=created_at,
        )
        return record

    def list_incidents(self, now: datetime | None = None) -> list[IncidentRecord]:
        return self.store.list_incidents(now=now)

    def get_incident(
        self,
        incident_id: str,
        viewer_name: str | None = None,
        now: datetime | None = None,
    ) -> IncidentRecord:
        record = self.store.get_incident(incident_id, now=now)
        if record is None:
            raise KeyError(f"Incident '{incident_id}' not found.")
        if viewer_name:
            actor = format_human_actor(viewer_name)
            self.audit.append(
                event_type="view",
                actor=actor,
                incident_id=record.id,
                action_hash=record.action_hash,
                details={"status": record.status.value},
                timestamp=now,
            )
        return record

    def approve_incident(
        self,
        incident_id: str,
        human_name: str,
        expected_action_hash: str,
        now: datetime | None = None,
    ) -> IncidentRecord:
        """Bind human approval to the exact action hash shown, with single-use TTL."""
        check_now = now or datetime.now(timezone.utc)
        actor = format_human_actor(human_name)
        record = self.store.get_incident(incident_id, now=check_now)
        if record is None:
            raise KeyError(f"Incident '{incident_id}' not found.")
        if record.status != IncidentStatus.PENDING:
            raise SafetyError(
                f"Cannot approve incident '{incident_id}' in status '{record.status.value}'."
            )

        proposed = validate_proposed_action(
            record.diagnosis.proposed_action,
            max_scale_replicas=self.settings.max_scale_replicas,
        )
        recomputed_hash = compute_action_hash(
            incident_id=record.id,
            action=proposed.action,
            target_service=proposed.target_service,
            parameters=proposed.parameters,
        )
        if expected_action_hash != recomputed_hash or record.action_hash != recomputed_hash:
            raise ActionHashMismatchError(
                "Action hash mismatch: the displayed action does not match the stored proposal."
            )

        record.status = IncidentStatus.APPROVED
        record.approved_by = actor
        record.approved_at = check_now
        record.expires_at = check_now + timedelta(seconds=self.settings.approval_ttl_seconds)
        record.approval_used = False
        self.store.update_incident(record)

        self.audit.append(
            event_type="approval",
            actor=actor,
            incident_id=record.id,
            action_hash=recomputed_hash,
            details={
                "action": proposed.action.value,
                "target_service": proposed.target_service.value,
                "parameters": proposed.parameters,
                "expires_at": record.expires_at.isoformat(),
            },
            timestamp=check_now,
        )
        return record

    def reject_incident(
        self,
        incident_id: str,
        human_name: str,
        reason: str,
        now: datetime | None = None,
    ) -> IncidentRecord:
        """Reject a proposed action (or close a review-only incident) with a mandatory reason."""
        check_now = now or datetime.now(timezone.utc)
        actor = format_human_actor(human_name)
        clean_reason = reason.strip()
        if not clean_reason:
            raise SafetyError("Rejection requires a non-empty reason.")

        record = self.store.get_incident(incident_id, now=check_now)
        if record is None:
            raise KeyError(f"Incident '{incident_id}' not found.")
        if record.status not in {IncidentStatus.PENDING, IncidentStatus.APPROVED}:
            raise SafetyError(
                f"Cannot reject incident '{incident_id}' in status '{record.status.value}'."
            )

        record.status = IncidentStatus.REJECTED
        record.rejected_by = actor
        record.rejection_reason = clean_reason
        self.store.update_incident(record)

        self.audit.append(
            event_type="rejection",
            actor=actor,
            incident_id=record.id,
            action_hash=record.action_hash,
            details={"reason": clean_reason},
            timestamp=check_now,
        )
        return record

    def execute_incident(
        self,
        incident_id: str,
        human_name: str,
        now: datetime | None = None,
    ) -> IncidentRecord:
        """Execute an approved, unexpired, single-use action if all safety guards pass."""
        check_now = now or datetime.now(timezone.utc)
        actor = format_human_actor(human_name)

        if self.kill_switch.is_enabled():
            raise KillSwitchActiveError("Kill switch is ON; all executions are blocked.")

        record = self.store.get_incident(incident_id, now=check_now)
        if record is None:
            raise KeyError(f"Incident '{incident_id}' not found.")

        proposed = validate_proposed_action(
            record.diagnosis.proposed_action,
            max_scale_replicas=self.settings.max_scale_replicas,
        )
        recomputed_hash = compute_action_hash(
            incident_id=record.id,
            action=proposed.action,
            target_service=proposed.target_service,
            parameters=proposed.parameters,
        )
        if record.action_hash != recomputed_hash:
            raise ActionHashMismatchError(
                "Stored action_hash mismatch; refusing to execute modified proposal."
            )

        dry_run = self.store.get_dry_run()
        if dry_run:
            # Dry-run still requires explicit human approval, single-use, and non-expiry.
            consumed = self.store.consume_dry_run_approval(incident_id=record.id, now=check_now)
            exec_res = self.runner.execute(
                action=proposed.action,
                target_service=proposed.target_service,
                parameters=proposed.parameters,
                dry_run=True,
                timeout_seconds=self.settings.action_timeout_seconds,
            )
            consumed.status = IncidentStatus.EXECUTED
            consumed.dry_run = True
            consumed.execution_result = exec_res
            self.store.update_incident(consumed)
            self.audit.append(
                event_type="dry_run",
                actor=actor,
                incident_id=consumed.id,
                action_hash=recomputed_hash,
                details=exec_res.model_dump(mode="json"),
                timestamp=check_now,
            )
            return consumed

        # Real execution path: atomically check concurrency/rate limit and consume single-use approval.
        acquired = self.store.try_acquire_execution_slot(
            incident_id=record.id,
            service=proposed.target_service.value,
            now=check_now,
            max_per_hour=self.settings.max_executions_per_service_per_hour,
        )

        self.audit.append(
            event_type="execution_start",
            actor=actor,
            incident_id=acquired.id,
            action_hash=recomputed_hash,
            details={
                "action": proposed.action.value,
                "target_service": proposed.target_service.value,
                "parameters": proposed.parameters,
            },
            timestamp=check_now,
        )

        try:
            exec_res = self.runner.execute(
                action=proposed.action,
                target_service=proposed.target_service,
                parameters=proposed.parameters,
                dry_run=False,
                timeout_seconds=self.settings.action_timeout_seconds,
            )
        except Exception as exc:
            acquired.status = IncidentStatus.FAILED
            acquired.escalated = True
            self.store.update_incident(acquired)
            self.audit.append(
                event_type="execution_result",
                actor=actor,
                incident_id=acquired.id,
                action_hash=recomputed_hash,
                details={"success": False, "error": str(exc)},
            )
            raise

        self.store.record_execution_history(
            incident_id=acquired.id,
            service=proposed.target_service.value,
            action=proposed.action.value,
            executed_at=exec_res.finished_at,
            dry_run=False,
        )
        acquired.execution_result = exec_res
        self.audit.append(
            event_type="execution_result",
            actor=actor,
            incident_id=acquired.id,
            action_hash=recomputed_hash,
            details=exec_res.model_dump(mode="json"),
            timestamp=exec_res.finished_at,
        )

        if not exec_res.success or not exec_res.supported:
            acquired.status = IncidentStatus.FAILED
            acquired.escalated = True
            self.store.update_incident(acquired)
            self.audit.append(
                event_type="escalation",
                actor="system:executor",
                incident_id=acquired.id,
                action_hash=recomputed_hash,
                details={"reason": exec_res.message},
            )
            return acquired

        # Transition to verifying, then run post-action HTTP/metrics Verifier.
        acquired.status = IncidentStatus.VERIFYING
        self.store.update_incident(acquired)

        report = self.verifier.verify(
            target_service=proposed.target_service.value,
            baselines=acquired.baseline_metrics,
        )
        acquired.verification_result = report
        if report.outcome == VerificationOutcome.RECOVERED:
            acquired.status = IncidentStatus.RECOVERED
            acquired.escalated = False
        elif report.outcome == VerificationOutcome.NOT_RECOVERED:
            acquired.status = IncidentStatus.NOT_RECOVERED
            acquired.escalated = True
        else:
            acquired.status = IncidentStatus.EXECUTED
            acquired.escalated = True

        self.store.update_incident(acquired)
        self.audit.append(
            event_type="verification_result",
            actor="system:verifier",
            incident_id=acquired.id,
            action_hash=recomputed_hash,
            details=report.model_dump(mode="json"),
            timestamp=report.checked_at,
        )
        if acquired.escalated:
            self.audit.append(
                event_type="escalation",
                actor="system:verifier",
                incident_id=acquired.id,
                action_hash=recomputed_hash,
                details={
                    "outcome": report.outcome.value,
                    "reasons": report.reasons,
                    "auto_retry": False,
                },
            )
        return acquired

    def set_dry_run(
        self,
        enabled: bool,
        human_name: str,
        confirm: bool = False,
        now: datetime | None = None,
    ) -> bool:
        """Toggle dry-run mode; turning it OFF requires explicit confirmation."""
        actor = format_human_actor(human_name)
        if not enabled and not confirm:
            raise SafetyError("Disabling dry-run mode requires explicit confirmation (confirm=True).")
        self.store.set_dry_run(enabled)
        self.audit.append(
            event_type="dry_run_mode_change",
            actor=actor,
            details={"dry_run": enabled, "confirmed": confirm},
            timestamp=now,
        )
        return enabled

    def set_kill_switch(
        self,
        enabled: bool,
        human_name: str,
        reason: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Toggle the emergency kill switch and log the change in audit.jsonl."""
        actor = format_human_actor(human_name)
        state = self.kill_switch.set_enabled(enabled=enabled, actor=actor, reason=reason)
        self.audit.append(
            event_type="kill_switch_change",
            actor=actor,
            details=state,
            timestamp=now,
        )
        return state

    def verify_audit_chain(self) -> tuple[bool, list[str]]:
        return verify_chain(self.settings.audit_path)

    def list_audit_entries(self, limit: int = 200) -> list[AuditEntry]:
        return self.audit.read_entries(limit=limit)
