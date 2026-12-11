"""Safety guards: allowlists, action hash binding, human actor formatting, and kill switch."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentic_sre.models import ActionType, ProposedAction, Service
from approval_service.config import (
    ACTIONABLE_SERVICES,
    ALLOWED_ACTIONS,
    MAX_SCALE_REPLICAS,
)


class SafetyError(ValueError):
    """Raised when an input or state violates a Phase 4 safety invariant."""


class ActionHashMismatchError(SafetyError):
    """Raised when the approved action hash does not match the action to execute."""


class KillSwitchActiveError(SafetyError):
    """Raised when an execution is attempted while the kill switch is active."""


class RateLimitExceededError(SafetyError):
    """Raised when per-service hourly or concurrency execution limits are reached."""


def compute_action_hash(
    incident_id: str,
    action: ActionType | str,
    target_service: Service | str,
    parameters: dict[str, Any] | None = None,
) -> str:
    """Compute a deterministic SHA-256 hash binding an approval to the exact action shown.

    Any change to incident_id, action, target_service, or parameters produces a
    completely different hash and causes execution to refuse.
    """
    action_val = action.value if isinstance(action, ActionType) else str(action)
    service_val = target_service.value if isinstance(target_service, Service) else str(target_service)
    payload = {
        "incident_id": str(incident_id),
        "action": action_val,
        "target_service": service_val,
        "parameters": parameters or {},
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_action_and_service(
    action: ActionType | str,
    target_service: Service | str,
    parameters: dict[str, Any] | None = None,
    max_scale_replicas: int = MAX_SCALE_REPLICAS,
) -> tuple[ActionType, Service, dict[str, Any]]:
    """Verify action is in ALLOWED_ACTIONS, service is actionable, and params are safe."""
    try:
        action_enum = action if isinstance(action, ActionType) else ActionType(str(action))
    except ValueError as exc:
        raise SafetyError(f"Disallowed action '{action}'.") from exc

    if action_enum not in ALLOWED_ACTIONS:
        raise SafetyError(f"Disallowed action '{action_enum.value}'.")

    try:
        service_enum = (
            target_service if isinstance(target_service, Service) else Service(str(target_service))
        )
    except ValueError as exc:
        raise SafetyError(f"Unknown target service '{target_service}'.") from exc

    if service_enum not in ACTIONABLE_SERVICES:
        raise SafetyError(
            f"Service '{service_enum.value}' is not actionable "
            f"(allowed: {sorted(s.value for s in ACTIONABLE_SERVICES)})."
        )

    clean_params = dict(parameters or {})
    if action_enum == ActionType.SCALE_SERVICE:
        raw_replicas = clean_params.get("replicas", 2)
        if isinstance(raw_replicas, bool) or not isinstance(raw_replicas, int):
            raise SafetyError("scale_service 'replicas' parameter must be an integer.")
        if raw_replicas < 1 or raw_replicas > max_scale_replicas:
            raise SafetyError(
                f"scale_service 'replicas' ({raw_replicas}) exceeds allowed range 1..{max_scale_replicas}."
            )
        clean_params["replicas"] = raw_replicas

    return action_enum, service_enum, clean_params


def validate_proposed_action(
    proposed: ProposedAction | None,
    max_scale_replicas: int = MAX_SCALE_REPLICAS,
) -> ProposedAction:
    """Validate a ProposedAction against the Phase 4 allowlists and parameter bounds."""
    if proposed is None:
        raise SafetyError("Diagnosis has no proposed_action; human review is required.")
    validate_action_and_service(
        action=proposed.action,
        target_service=proposed.target_service,
        parameters=proposed.parameters,
        max_scale_replicas=max_scale_replicas,
    )
    return proposed


def format_human_actor(name: str) -> str:
    """Normalize a human operator name into the required 'human:<name>' audit format."""
    cleaned = name.strip()
    if not cleaned:
        raise SafetyError("Human operator name cannot be empty.")
    if cleaned.startswith("human:"):
        cleaned = cleaned[len("human:") :].strip()
    if not cleaned:
        raise SafetyError("Human operator name cannot be empty.")
    return f"human:{cleaned}"


class KillSwitch:
    """File-backed emergency stop flag. When present/enabled, no action may execute."""

    def __init__(self, flag_path: Path) -> None:
        self.flag_path = flag_path

    def is_enabled(self) -> bool:
        """Return True if the kill switch file exists and is not explicitly disabled."""
        if not self.flag_path.exists():
            return False
        try:
            data = json.loads(self.flag_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "enabled" in data:
                return bool(data["enabled"])
        except (OSError, json.JSONDecodeError):
            # Fail closed: a corrupted or plain flag file keeps the kill switch ON.
            return True
        return True

    def status(self) -> dict[str, Any]:
        """Return kill switch state and metadata."""
        if not self.flag_path.exists():
            return {"enabled": False, "updated_by": None, "updated_at": None, "reason": None}
        try:
            data = json.loads(self.flag_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "enabled": bool(data.get("enabled", True)),
                    "updated_by": data.get("updated_by"),
                    "updated_at": data.get("updated_at"),
                    "reason": data.get("reason"),
                }
        except (OSError, json.JSONDecodeError):
            pass
        return {"enabled": True, "updated_by": None, "updated_at": None, "reason": "flag_file_present"}

    def set_enabled(self, enabled: bool, actor: str, reason: str = "") -> dict[str, Any]:
        """Enable or disable the kill switch and return the new state."""
        self.flag_path.parent.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.now(timezone.utc).isoformat()
        if enabled:
            payload = {
                "enabled": True,
                "updated_by": actor,
                "updated_at": now_iso,
                "reason": reason.strip() or "Enabled by operator",
            }
            self.flag_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            return payload

        if self.flag_path.exists():
            self.flag_path.unlink()
        return {
            "enabled": False,
            "updated_by": actor,
            "updated_at": now_iso,
            "reason": reason.strip() or "Cleared by operator",
        }
