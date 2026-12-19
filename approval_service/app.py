"""FastAPI application for Phase 4 human-in-the-loop approval UI and API (127.0.0.1 only)."""

from __future__ import annotations

import argparse
import html
import secrets
import threading
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from agentic_sre.models import Diagnosis
from approval_service.config import (
    ACTIONABLE_SERVICES,
    ALLOWED_ACTIONS,
    ApprovalSettings,
)
from approval_service.models import ServiceBaseline
from approval_service.runner import DockerComposeRunner, get_container_restart_count
from approval_service.security import (
    ActionHashMismatchError,
    KillSwitchActiveError,
    RateLimitExceededError,
    SafetyError,
)
from approval_service.service import ApprovalService
from approval_service.verifier import HttpTelemetryProbe, Verifier

STATIC_INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8050


class SubmitIncidentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    diagnosis: Diagnosis
    baseline_metrics: dict[str, ServiceBaseline] = Field(default_factory=dict)
    actor: str = "system:live_snapshot"
    incident_id: str | None = None
    timeline: dict[str, Any] = Field(default_factory=dict)


class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    human_name: str = Field(..., min_length=1)
    expected_action_hash: str = Field(..., min_length=1)


class RejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    human_name: str = Field(..., min_length=1)
    reason: str = Field(..., min_length=1)


class ExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    human_name: str = Field(..., min_length=1)
    async_mode: bool = False


class DryRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    human_name: str = Field(..., min_length=1)
    confirm: bool = False


class KillSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    human_name: str = Field(..., min_length=1)
    reason: str = ""


def _default_live_service(settings: ApprovalSettings | None = None) -> ApprovalService:
    cfg = settings or ApprovalSettings()
    runner = DockerComposeRunner(
        base_compose_path=cfg.base_compose_path,
        project_name=cfg.compose_project_name,
        max_scale_replicas=cfg.max_scale_replicas,
    )
    probe = HttpTelemetryProbe(
        service_urls=cfg.service_urls,
        restart_count_fn=lambda svc: get_container_restart_count(
            svc, project_name=cfg.compose_project_name, cwd=cfg.base_compose_path.parent
        ),
    )
    verifier = Verifier(
        probe=probe,
        window_seconds=cfg.verification_window_seconds,
        poll_interval_seconds=cfg.verification_poll_seconds,
    )
    return ApprovalService(settings=cfg, runner=runner, verifier=verifier)


def create_app(
    service: ApprovalService | None = None,
    session_token: str | None = None,
    write_token_file: bool = True,
) -> FastAPI:
    """Create the FastAPI app bound to a single ApprovalService and per-session CSRF token."""
    svc = service or _default_live_service()
    token = session_token or secrets.token_urlsafe(32)

    if write_token_file:
        token_path = svc.settings.db_path.parent / ".session_token"
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(token, encoding="utf-8")

    app = FastAPI(title="Agentic SRE — Phase 4 Approval Service", version="0.4.0")
    app.state.service = svc
    app.state.session_token = token
    app.state.bg_errors = {}

    def require_session_token(
        request: Request,
        x_session_token: str | None = Header(default=None, alias="X-Session-Token"),
    ) -> None:
        expected = request.app.state.session_token
        if not x_session_token or not secrets.compare_digest(x_session_token, expected):
            raise HTTPException(status_code=403, detail="Missing or invalid X-Session-Token.")

    def _map_domain_error(exc: Exception) -> HTTPException:
        if isinstance(exc, KeyError):
            return HTTPException(status_code=404, detail=str(exc))
        if isinstance(exc, KillSwitchActiveError):
            return HTTPException(status_code=409, detail=str(exc))
        if isinstance(exc, RateLimitExceededError):
            return HTTPException(status_code=429, detail=str(exc))
        if isinstance(exc, ActionHashMismatchError):
            return HTTPException(status_code=409, detail=str(exc))
        if isinstance(exc, SafetyError):
            return HTTPException(status_code=400, detail=str(exc))
        return HTTPException(status_code=500, detail=str(exc))

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        raw_html = STATIC_INDEX_PATH.read_text(encoding="utf-8")
        escaped_token = html.escape(request.app.state.session_token, quote=True)
        rendered = raw_html.replace("__SESSION_TOKEN__", escaped_token)
        return HTMLResponse(content=rendered)

    @app.get("/api/status")
    def get_status(request: Request) -> dict[str, Any]:
        s: ApprovalService = request.app.state.service
        return {
            "dry_run": s.store.get_dry_run(),
            "kill_switch": s.kill_switch.status(),
            "stats": s.store.stats_summary(),
            "allowed_actions": sorted(a.value for a in ALLOWED_ACTIONS),
            "actionable_services": sorted(sv.value for sv in ACTIONABLE_SERVICES),
        }

    @app.get("/api/incidents")
    def list_incidents(request: Request) -> list[dict[str, Any]]:
        s: ApprovalService = request.app.state.service
        return [rec.model_dump(mode="json") for rec in s.list_incidents()]

    @app.get("/api/incidents/{incident_id}")
    def get_incident(
        incident_id: str,
        request: Request,
        viewer: str | None = Query(default=None),
    ) -> dict[str, Any]:
        s: ApprovalService = request.app.state.service
        try:
            rec = s.get_incident(incident_id, viewer_name=viewer)
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        data = rec.model_dump(mode="json")
        if incident_id in request.app.state.bg_errors:
            data["background_error"] = request.app.state.bg_errors[incident_id]
        return data

    @app.post("/api/incidents", dependencies=[Depends(require_session_token)])
    def submit_incident(payload: SubmitIncidentRequest, request: Request) -> dict[str, Any]:
        s: ApprovalService = request.app.state.service
        try:
            rec = s.submit_diagnosis(
                diagnosis=payload.diagnosis,
                baseline_metrics=payload.baseline_metrics,
                actor=payload.actor,
                incident_id=payload.incident_id,
                timeline=payload.timeline,
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        return rec.model_dump(mode="json")

    @app.post("/api/incidents/{incident_id}/approve", dependencies=[Depends(require_session_token)])
    def approve_incident(
        incident_id: str, payload: ApproveRequest, request: Request
    ) -> dict[str, Any]:
        s: ApprovalService = request.app.state.service
        try:
            rec = s.approve_incident(
                incident_id=incident_id,
                human_name=payload.human_name,
                expected_action_hash=payload.expected_action_hash,
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        return rec.model_dump(mode="json")

    @app.post("/api/incidents/{incident_id}/reject", dependencies=[Depends(require_session_token)])
    def reject_incident(
        incident_id: str, payload: RejectRequest, request: Request
    ) -> dict[str, Any]:
        s: ApprovalService = request.app.state.service
        try:
            rec = s.reject_incident(
                incident_id=incident_id,
                human_name=payload.human_name,
                reason=payload.reason,
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        return rec.model_dump(mode="json")

    @app.post("/api/incidents/{incident_id}/execute", dependencies=[Depends(require_session_token)])
    def execute_incident(
        incident_id: str, payload: ExecuteRequest, request: Request
    ) -> dict[str, Any]:
        s: ApprovalService = request.app.state.service
        request.app.state.bg_errors.pop(incident_id, None)

        if not payload.async_mode or s.store.get_dry_run():
            try:
                rec = s.execute_incident(incident_id=incident_id, human_name=payload.human_name)
            except Exception as exc:
                raise _map_domain_error(exc) from exc
            return rec.model_dump(mode="json")

        # Pre-flight validation before running real execution + 90s verification in background.
        if s.kill_switch.is_enabled():
            raise HTTPException(status_code=409, detail="Kill switch is ON; executions are blocked.")
        try:
            existing = s.get_incident(incident_id)
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        if existing.status.value != "approved" or existing.approval_used:
            raise HTTPException(
                status_code=400,
                detail=f"Incident '{incident_id}' is not ready for execution (status={existing.status.value}).",
            )

        def _bg_run() -> None:
            try:
                s.execute_incident(incident_id=incident_id, human_name=payload.human_name)
            except Exception as exc:  # pragma: no cover - surfaced via GET /api/incidents/{id}
                request.app.state.bg_errors[incident_id] = str(exc)

        thread = threading.Thread(target=_bg_run, daemon=True, name=f"exec-{incident_id}")
        thread.start()
        return {"started": True, "incident_id": incident_id}

    @app.post("/api/settings/dry-run", dependencies=[Depends(require_session_token)])
    def toggle_dry_run(payload: DryRunRequest, request: Request) -> dict[str, Any]:
        s: ApprovalService = request.app.state.service
        try:
            state = s.set_dry_run(
                enabled=payload.enabled,
                human_name=payload.human_name,
                confirm=payload.confirm,
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        return {"dry_run": state}

    @app.post("/api/settings/kill-switch", dependencies=[Depends(require_session_token)])
    def toggle_kill_switch(payload: KillSwitchRequest, request: Request) -> dict[str, Any]:
        s: ApprovalService = request.app.state.service
        try:
            state = s.set_kill_switch(
                enabled=payload.enabled,
                human_name=payload.human_name,
                reason=payload.reason,
            )
        except Exception as exc:
            raise _map_domain_error(exc) from exc
        return state

    @app.get("/api/audit")
    def get_audit(request: Request, limit: int = Query(default=200, ge=1, le=1000)) -> list[dict[str, Any]]:
        s: ApprovalService = request.app.state.service
        return [entry.model_dump(mode="json") for entry in s.list_audit_entries(limit=limit)]

    @app.get("/api/audit/verify")
    def verify_audit(request: Request) -> dict[str, Any]:
        s: ApprovalService = request.app.state.service
        ok, messages = s.verify_audit_chain()
        return {"valid": ok, "messages": messages}

    return app


def run_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    verification_window_seconds: int = 90,
) -> None:
    """Start uvicorn bound strictly to 127.0.0.1."""
    if host not in {"127.0.0.1", "localhost"}:
        raise SafetyError(
            f"Refusing to bind approval service to '{host}'; only 127.0.0.1/localhost is allowed."
        )
    settings = ApprovalSettings(verification_window_seconds=verification_window_seconds)
    app = create_app(service=_default_live_service(settings))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Phase 4 Approval Service (127.0.0.1 only)")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind host (127.0.0.1 only)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Port (default 8050)")
    parser.add_argument(
        "--verify-window",
        type=int,
        default=90,
        help="Post-action verification window in seconds (default 90)",
    )
    args = parser.parse_args(argv)
    run_server(host=args.host, port=args.port, verification_window_seconds=args.verify_window)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
