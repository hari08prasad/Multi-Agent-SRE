"""Append-only hash-chained JSONL audit log and chain verifier."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from approval_service.config import DEFAULT_AUDIT_PATH
from approval_service.models import AuditEntry

GENESIS_PREV_HASH = "0" * 64


def compute_entry_hash(entry_without_hash: dict[str, Any]) -> str:
    """Compute SHA-256 over the canonical JSON representation of an audit entry body."""
    body = {
        "seq": entry_without_hash["seq"],
        "timestamp": entry_without_hash["timestamp"],
        "event_type": entry_without_hash["event_type"],
        "incident_id": entry_without_hash.get("incident_id"),
        "actor": entry_without_hash["actor"],
        "action_hash": entry_without_hash.get("action_hash"),
        "details": entry_without_hash.get("details") or {},
        "prev_hash": entry_without_hash["prev_hash"],
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditLog:
    """Thread-safe append-only JSONL audit writer with cryptographic hash chaining."""

    def __init__(self, path: Path = DEFAULT_AUDIT_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _read_tail_state(self) -> tuple[int, str]:
        """Return (last_seq, last_entry_hash) from existing file, or (0, GENESIS_PREV_HASH)."""
        if not self.path.exists():
            return 0, GENESIS_PREV_HASH

        last_line = ""
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if stripped:
                    last_line = stripped

        if not last_line:
            return 0, GENESIS_PREV_HASH

        raw = json.loads(last_line)
        return int(raw["seq"]), str(raw["entry_hash"])

    def append(
        self,
        event_type: str,
        actor: str,
        incident_id: str | None = None,
        action_hash: str | None = None,
        details: dict[str, Any] | None = None,
        timestamp: datetime | None = None,
    ) -> AuditEntry:
        """Append one tamper-evident entry linked to the previous entry's hash."""
        ts = timestamp or datetime.now(timezone.utc)
        ts_iso = ts.isoformat()

        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            last_seq, prev_hash = self._read_tail_state()
            seq = last_seq + 1
            body: dict[str, Any] = {
                "seq": seq,
                "timestamp": ts_iso,
                "event_type": event_type,
                "incident_id": incident_id,
                "actor": actor,
                "action_hash": action_hash,
                "details": details or {},
                "prev_hash": prev_hash,
            }
            entry_hash = compute_entry_hash(body)
            body["entry_hash"] = entry_hash
            validated = AuditEntry.model_validate(body)

            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(body, separators=(",", ":"), ensure_ascii=True) + "\n")
                fh.flush()
            return validated

    def read_entries(self, limit: int = 200) -> list[AuditEntry]:
        """Return up to `limit` most recent audit entries (newest last)."""
        if not self.path.exists():
            return []
        entries: list[AuditEntry] = []
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                entries.append(AuditEntry.model_validate_json(stripped))
        if limit > 0 and len(entries) > limit:
            return entries[-limit:]
        return entries


def verify_chain(audit_path: Path = DEFAULT_AUDIT_PATH) -> tuple[bool, list[str]]:
    """Verify every line, sequence number, prev_hash link, and entry_hash in audit.jsonl."""
    if not audit_path.exists():
        return True, [f"Audit file does not exist yet ({audit_path}); 0 entries verified."]

    lines = [line.strip() for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return True, ["Audit log is empty (0 entries verified)."]

    errors: list[str] = []
    expected_seq = 1
    expected_prev_hash = GENESIS_PREV_HASH

    for line_no, raw_line in enumerate(lines, start=1):
        try:
            raw = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            errors.append(f"Line {line_no}: invalid JSON ({exc})")
            break

        if not isinstance(raw, dict):
            errors.append(f"Line {line_no}: entry must be a JSON object")
            break

        try:
            AuditEntry.model_validate(raw)
        except ValidationError as exc:
            errors.append(f"Line {line_no}: schema error ({exc})")
            break

        if raw["seq"] != expected_seq:
            errors.append(
                f"Line {line_no}: sequence mismatch (expected {expected_seq}, got {raw['seq']})"
            )

        if raw["prev_hash"] != expected_prev_hash:
            errors.append(
                f"Line {line_no}: prev_hash mismatch "
                f"(expected {expected_prev_hash[:12]}..., got {str(raw['prev_hash'])[:12]}...)"
            )

        recomputed = compute_entry_hash(raw)
        if raw["entry_hash"] != recomputed:
            errors.append(
                f"Line {line_no}: entry_hash mismatch "
                f"(expected {recomputed[:12]}..., got {str(raw['entry_hash'])[:12]}...)"
            )

        expected_seq += 1
        expected_prev_hash = str(raw["entry_hash"])

    if errors:
        return False, errors
    return True, [f"OK: verified {len(lines)} audit entries; hash chain is intact."]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify the Phase 4 audit JSONL hash chain")
    parser.add_argument("command", nargs="?", default="verify", choices=["verify"])
    parser.add_argument("--path", type=Path, default=DEFAULT_AUDIT_PATH, help="Path to audit.jsonl")
    args = parser.parse_args(argv)

    if args.command == "verify":
        ok, messages = verify_chain(args.path)
        for msg in messages:
            print(msg)
        return 0 if ok else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
