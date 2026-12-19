"""SQLite persistence for incidents, single-use approvals, rate limits, and dry-run state."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentic_sre.models import Diagnosis
from approval_service.config import (
    DEFAULT_DB_PATH,
    MAX_CONCURRENT_EXECUTIONS,
    MAX_EXECUTIONS_PER_SERVICE_PER_HOUR,
)
from approval_service.models import (
    ExecutionResult,
    IncidentRecord,
    IncidentStatus,
    ServiceBaseline,
    VerificationReport,
)
from approval_service.security import RateLimitExceededError, SafetyError


class IncidentStore:
    """Small SQLite-backed store for Phase 4 incidents and safety rate-limit state."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    diagnosis_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    action_hash TEXT,
                    approved_by TEXT,
                    approved_at TEXT,
                    expires_at TEXT,
                    approval_used INTEGER NOT NULL DEFAULT 0,
                    rejected_by TEXT,
                    rejection_reason TEXT,
                    dry_run INTEGER,
                    execution_result_json TEXT,
                    verification_result_json TEXT,
                    escalated INTEGER NOT NULL DEFAULT 0,
                    baseline_metrics_json TEXT NOT NULL DEFAULT '{}',
                    timeline_json TEXT NOT NULL DEFAULT '{}'
                );
                """
            )
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(incidents);").fetchall()
            }
            if "timeline_json" not in cols:
                conn.execute(
                    "ALTER TABLE incidents ADD COLUMN timeline_json TEXT NOT NULL DEFAULT '{}';"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS execution_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id TEXT NOT NULL,
                    service TEXT NOT NULL,
                    action TEXT NOT NULL,
                    executed_at TEXT NOT NULL,
                    dry_run INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # Default safety setting: dry_run is ON until explicitly disabled with confirmation.
            conn.execute(
                "INSERT OR IGNORE INTO app_state (key, value) VALUES ('dry_run', 'true');"
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> IncidentRecord:
        diagnosis = Diagnosis.model_validate_json(row["diagnosis_json"])
        exec_res = (
            ExecutionResult.model_validate_json(row["execution_result_json"])
            if row["execution_result_json"]
            else None
        )
        ver_res = (
            VerificationReport.model_validate_json(row["verification_result_json"])
            if row["verification_result_json"]
            else None
        )
        raw_baselines = json.loads(row["baseline_metrics_json"] or "{}")
        baselines = {
            svc: ServiceBaseline.model_validate(vals) for svc, vals in raw_baselines.items()
        }
        raw_timeline = json.loads(row["timeline_json"] or "{}") if "timeline_json" in row.keys() else {}
        return IncidentRecord(
            id=row["id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            diagnosis=diagnosis,
            status=IncidentStatus(row["status"]),
            action_hash=row["action_hash"],
            approved_by=row["approved_by"],
            approved_at=datetime.fromisoformat(row["approved_at"]) if row["approved_at"] else None,
            expires_at=datetime.fromisoformat(row["expires_at"]) if row["expires_at"] else None,
            approval_used=bool(row["approval_used"]),
            rejected_by=row["rejected_by"],
            rejection_reason=row["rejection_reason"],
            dry_run=(None if row["dry_run"] is None else bool(row["dry_run"])),
            execution_result=exec_res,
            verification_result=ver_res,
            escalated=bool(row["escalated"]),
            baseline_metrics=baselines,
            timeline=raw_timeline,
        )

    def create_incident(self, record: IncidentRecord) -> IncidentRecord:
        baselines_json = json.dumps(
            {k: v.model_dump(mode="json") for k, v in record.baseline_metrics.items()}
        )
        timeline_json = json.dumps(record.timeline or {})
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO incidents (
                    id, created_at, diagnosis_json, status, action_hash,
                    approved_by, approved_at, expires_at, approval_used,
                    rejected_by, rejection_reason, dry_run,
                    execution_result_json, verification_result_json,
                    escalated, baseline_metrics_json, timeline_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.id,
                    record.created_at.isoformat(),
                    record.diagnosis.model_dump_json(),
                    record.status.value,
                    record.action_hash,
                    record.approved_by,
                    record.approved_at.isoformat() if record.approved_at else None,
                    record.expires_at.isoformat() if record.expires_at else None,
                    int(record.approval_used),
                    record.rejected_by,
                    record.rejection_reason,
                    None if record.dry_run is None else int(record.dry_run),
                    record.execution_result.model_dump_json() if record.execution_result else None,
                    record.verification_result.model_dump_json()
                    if record.verification_result
                    else None,
                    int(record.escalated),
                    baselines_json,
                    timeline_json,
                ),
            )
        return record

    def _expire_stale_approvals(self, conn: sqlite3.Connection, now: datetime) -> None:
        rows = conn.execute(
            "SELECT id, expires_at FROM incidents WHERE status = ? AND expires_at IS NOT NULL;",
            (IncidentStatus.APPROVED.value,),
        ).fetchall()
        for row in rows:
            exp = datetime.fromisoformat(row["expires_at"])
            if now > exp:
                conn.execute(
                    "UPDATE incidents SET status = ? WHERE id = ? AND status = ?;",
                    (IncidentStatus.EXPIRED.value, row["id"], IncidentStatus.APPROVED.value),
                )

    def get_incident(
        self, incident_id: str, now: datetime | None = None
    ) -> IncidentRecord | None:
        check_now = now or datetime.now(timezone.utc)
        with self._connect() as conn:
            self._expire_stale_approvals(conn, check_now)
            row = conn.execute(
                "SELECT * FROM incidents WHERE id = ?;", (incident_id,)
            ).fetchone()
        return self._row_to_record(row) if row else None

    def list_incidents(self, now: datetime | None = None) -> list[IncidentRecord]:
        check_now = now or datetime.now(timezone.utc)
        with self._connect() as conn:
            self._expire_stale_approvals(conn, check_now)
            rows = conn.execute(
                "SELECT * FROM incidents ORDER BY created_at DESC;"
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def update_incident(self, record: IncidentRecord) -> IncidentRecord:
        baselines_json = json.dumps(
            {k: v.model_dump(mode="json") for k, v in record.baseline_metrics.items()}
        )
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE incidents SET
                    status = ?,
                    action_hash = ?,
                    approved_by = ?,
                    approved_at = ?,
                    expires_at = ?,
                    approval_used = ?,
                    rejected_by = ?,
                    rejection_reason = ?,
                    dry_run = ?,
                    execution_result_json = ?,
                    verification_result_json = ?,
                    escalated = ?,
                    baseline_metrics_json = ?
                WHERE id = ?;
                """,
                (
                    record.status.value,
                    record.action_hash,
                    record.approved_by,
                    record.approved_at.isoformat() if record.approved_at else None,
                    record.expires_at.isoformat() if record.expires_at else None,
                    int(record.approval_used),
                    record.rejected_by,
                    record.rejection_reason,
                    None if record.dry_run is None else int(record.dry_run),
                    record.execution_result.model_dump_json() if record.execution_result else None,
                    record.verification_result.model_dump_json()
                    if record.verification_result
                    else None,
                    int(record.escalated),
                    baselines_json,
                    record.id,
                ),
            )
        return record

    def try_acquire_execution_slot(
        self,
        incident_id: str,
        service: str,
        now: datetime,
        max_per_hour: int = MAX_EXECUTIONS_PER_SERVICE_PER_HOUR,
        max_concurrent: int = MAX_CONCURRENT_EXECUTIONS,
    ) -> IncidentRecord:
        """Atomically consume a single-use approval and enforce concurrency + hourly rate limits."""
        cutoff = now - timedelta(hours=1)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._expire_stale_approvals(conn, now)
                row = conn.execute(
                    "SELECT * FROM incidents WHERE id = ?;", (incident_id,)
                ).fetchone()
                if row is None:
                    raise SafetyError(f"Unknown incident '{incident_id}'.")

                record = self._row_to_record(row)
                if record.status == IncidentStatus.EXPIRED:
                    raise SafetyError(f"Approval for '{incident_id}' has expired.")
                if record.approval_used:
                    raise SafetyError(f"Approval for '{incident_id}' has already been used.")
                if record.status != IncidentStatus.APPROVED:
                    raise SafetyError(
                        f"Incident '{incident_id}' is in status '{record.status.value}', not 'approved'."
                    )

                active_rows = conn.execute(
                    "SELECT id FROM incidents WHERE status = ?;",
                    (IncidentStatus.EXECUTING.value,),
                ).fetchall()
                if len(active_rows) >= max_concurrent:
                    raise RateLimitExceededError(
                        "Another execution is already in progress (max 1 concurrent execution)."
                    )

                hist_rows = conn.execute(
                    "SELECT executed_at FROM execution_history WHERE service = ? AND dry_run = 0;",
                    (service,),
                ).fetchall()
                recent_count = sum(
                    1
                    for hr in hist_rows
                    if datetime.fromisoformat(hr["executed_at"]) >= cutoff
                )
                if recent_count >= max_per_hour:
                    raise RateLimitExceededError(
                        f"Rate limit exceeded for '{service}': {recent_count}/{max_per_hour} "
                        "executions in the past hour."
                    )

                conn.execute(
                    """
                    UPDATE incidents
                    SET approval_used = 1, status = ?, dry_run = 0
                    WHERE id = ? AND status = ? AND approval_used = 0;
                    """,
                    (
                        IncidentStatus.EXECUTING.value,
                        incident_id,
                        IncidentStatus.APPROVED.value,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        updated = self.get_incident(incident_id, now=now)
        assert updated is not None
        return updated

    def consume_dry_run_approval(self, incident_id: str, now: datetime) -> IncidentRecord:
        """Atomically consume a single-use approval for a dry-run (no container mutation)."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._expire_stale_approvals(conn, now)
                row = conn.execute(
                    "SELECT * FROM incidents WHERE id = ?;", (incident_id,)
                ).fetchone()
                if row is None:
                    raise SafetyError(f"Unknown incident '{incident_id}'.")

                record = self._row_to_record(row)
                if record.status == IncidentStatus.EXPIRED:
                    raise SafetyError(f"Approval for '{incident_id}' has expired.")
                if record.approval_used:
                    raise SafetyError(f"Approval for '{incident_id}' has already been used.")
                if record.status != IncidentStatus.APPROVED:
                    raise SafetyError(
                        f"Incident '{incident_id}' is in status '{record.status.value}', not 'approved'."
                    )

                conn.execute(
                    """
                    UPDATE incidents
                    SET approval_used = 1, dry_run = 1
                    WHERE id = ? AND status = ? AND approval_used = 0;
                    """,
                    (incident_id, IncidentStatus.APPROVED.value),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        updated = self.get_incident(incident_id, now=now)
        assert updated is not None
        return updated

    def record_execution_history(
        self,
        incident_id: str,
        service: str,
        action: str,
        executed_at: datetime,
        dry_run: bool = False,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO execution_history (incident_id, service, action, executed_at, dry_run)
                VALUES (?, ?, ?, ?, ?);
                """,
                (incident_id, service, action, executed_at.isoformat(), int(dry_run)),
            )

    def recent_executions_for_service(
        self, service: str, now: datetime | None = None
    ) -> int:
        check_now = now or datetime.now(timezone.utc)
        cutoff = check_now - timedelta(hours=1)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT executed_at FROM execution_history WHERE service = ? AND dry_run = 0;",
                (service,),
            ).fetchall()
        return sum(1 for r in rows if datetime.fromisoformat(r["executed_at"]) >= cutoff)

    def get_dry_run(self) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_state WHERE key = 'dry_run';"
            ).fetchone()
        if row is None:
            return True
        return str(row["value"]).lower() != "false"

    def set_dry_run(self, enabled: bool) -> bool:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_state (key, value) VALUES ('dry_run', ?);",
                ("true" if enabled else "false",),
            )
        return enabled

    def stats_summary(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM incidents;").fetchone()[0]
            executing = conn.execute(
                "SELECT COUNT(*) FROM incidents WHERE status = ?;",
                (IncidentStatus.EXECUTING.value,),
            ).fetchone()[0]
        return {"total_incidents": total, "executing": executing, "dry_run": self.get_dry_run()}
