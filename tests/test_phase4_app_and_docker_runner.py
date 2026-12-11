"""Phase 4B tests: FastAPI endpoints, per-session token guard, UI HTML, and mocked DockerComposeRunner."""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentic_sre.models import (
    ActionType,
    Diagnosis,
    EvidenceItem,
    ProposedAction,
    RiskLevel,
    RootCauseCategory,
    Service,
)
from approval_service.app import create_app, run_server
from approval_service.config import ApprovalSettings
from approval_service.runner import DockerComposeRunner, FakeRunner
from approval_service.security import SafetyError
from approval_service.service import ApprovalService
from approval_service.verifier import ServicePollSnapshot, Verifier


def _diag(
    incident_id: str = "inc_api_1",
    action: ActionType | None = ActionType.ROLLBACK_DEPLOYMENT,
    target: Service | None = Service.FRONTEND,
    needs_human_review: bool = False,
) -> Diagnosis:
    proposed = None
    if action is not None and target is not None:
        proposed = ProposedAction(
            action=action,
            target_service=target,
            parameters={},
            risk_level=RiskLevel.MEDIUM,
            rationale="Frontend v2.0.0 5xx error spike.",
        )
    return Diagnosis(
        incident_id=incident_id,
        affected_service=Service.FRONTEND,
        root_cause_category=RootCauseCategory.BAD_DEPLOY,
        summary="Frontend 5xx jumped after deployment.",
        confidence=0.89,
        rule_evidence_score=0.84,
        evidence=[EvidenceItem(finding_id="f_m1", summary="5xx rate 70%")],
        proposed_action=proposed,
        needs_human_review=needs_human_review,
        diagnosed_at=datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc),
    )


class _HealthyProbe:
    def __init__(self) -> None:
        self.tick = 0

    def poll(self, service: str) -> ServicePollSnapshot:
        self.tick += 1
        reqs = float(self.tick * 25)
        return ServicePollSnapshot(
            timestamp=datetime(2026, 12, 11, 12, 5, 0, tzinfo=timezone.utc)
            + timedelta(seconds=self.tick * 5),
            service=service,
            health_ok=True,
            health_status_code=200,
            metrics_ok=True,
            requests_total=reqs,
            errors_total=0.0,
            memory_bytes=66_000_000.0,
            buckets={"0.05": reqs, "0.1": reqs, "1.0": reqs, "+Inf": reqs},
            restart_count=0,
        )


def test_fastapi_session_token_and_full_api_flow(tmp_path: Path) -> None:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  frontend:\n    image: agentic-sre/frontend:v1.0.0\n", encoding="utf-8")
    settings = ApprovalSettings(
        db_path=tmp_path / "incidents.db",
        audit_path=tmp_path / "audit.jsonl",
        kill_switch_path=tmp_path / "kill_switch.flag",
        base_compose_path=compose,
        verification_window_seconds=10,
        verification_poll_seconds=5,
    )
    verifier = Verifier(probe=_HealthyProbe(), window_seconds=10, poll_interval_seconds=5, sleep_fn=lambda _: None)
    svc = ApprovalService(
        settings=settings,
        runner=FakeRunner(base_compose_path=compose),
        verifier=verifier,
    )
    app = create_app(service=svc, session_token="test-token-123", write_token_file=True)
    client = TestClient(app)

    # Served HTML injects token and includes UI sections.
    home = client.get("/")
    assert home.status_code == 200
    assert "test-token-123" in home.text
    assert "Rule Evidence Score" in home.text
    assert "Verify Hash Chain" in home.text

    # State-changing POST without token is rejected with 403.
    no_tok = client.post("/api/incidents", json={"diagnosis": _diag().model_dump(mode="json")})
    assert no_tok.status_code == 403

    headers = {"X-Session-Token": "test-token-123"}

    # Submit incident via API.
    sub = client.post(
        "/api/incidents",
        headers=headers,
        json={"diagnosis": _diag().model_dump(mode="json")},
    )
    assert sub.status_code == 200
    inc = sub.json()
    assert inc["status"] == "pending"
    assert inc["diagnosis"]["rule_evidence_score"] == 0.84

    # Submit manual-review-only incident.
    sub_manual = client.post(
        "/api/incidents",
        headers=headers,
        json={
            "diagnosis": _diag(
                incident_id="inc_manual",
                action=None,
                target=None,
                needs_human_review=True,
            ).model_dump(mode="json")
        },
    )
    assert sub_manual.status_code == 200
    assert sub_manual.json()["action_hash"] is None

    # Disabling dry-run without confirmation is rejected (400).
    bad_dry = client.post(
        "/api/settings/dry-run",
        headers=headers,
        json={"enabled": False, "human_name": "alice", "confirm": False},
    )
    assert bad_dry.status_code == 400

    # Confirm disabling dry-run succeeds.
    ok_dry = client.post(
        "/api/settings/dry-run",
        headers=headers,
        json={"enabled": False, "human_name": "alice", "confirm": True},
    )
    assert ok_dry.status_code == 200
    assert ok_dry.json()["dry_run"] is False

    # View, approve, and execute incident.
    viewed = client.get(f"/api/incidents/{inc['id']}?viewer=alice")
    assert viewed.status_code == 200

    app_resp = client.post(
        f"/api/incidents/{inc['id']}/approve",
        headers=headers,
        json={"human_name": "alice", "expected_action_hash": inc["action_hash"]},
    )
    assert app_resp.status_code == 200
    assert app_resp.json()["status"] == "approved"

    exec_resp = client.post(
        f"/api/incidents/{inc['id']}/execute",
        headers=headers,
        json={"human_name": "alice", "async_mode": False},
    )
    assert exec_resp.status_code == 200
    assert exec_resp.json()["status"] == "recovered"

    # Audit chain verification endpoint reports valid.
    ver_resp = client.get("/api/audit/verify")
    assert ver_resp.status_code == 200
    assert ver_resp.json()["valid"] is True


def test_refuses_non_localhost_bind() -> None:
    with pytest.raises(SafetyError, match="127.0.0.1"):
        run_server(host="0.0.0.0", port=8050)


def test_docker_compose_runner_checks_project_label_and_uses_base_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  frontend:\n    image: agentic-sre/frontend:v1.0.0\n", encoding="utf-8")

    commands_seen: list[list[str]] = []

    def fake_run(args, **kwargs):  # type: ignore[no-untyped-def]
        assert kwargs.get("shell") is False
        assert kwargs.get("timeout") is not None
        commands_seen.append(list(args))
        if args[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(args, 0, stdout="cid_123\n", stderr="")
        if args[:2] == ["docker", "inspect"]:
            payload = (
                '[{"Id":"cid_123","RestartCount":0,"Config":{"Labels":'
                '{"com.docker.compose.project":"agentic-sre","com.docker.compose.service":"frontend"}}}]'
            )
            return subprocess.CompletedProcess(args, 0, stdout=payload, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="Recreated", stderr="")

    monkeypatch.setattr("approval_service.runner.subprocess.run", fake_run)
    runner = DockerComposeRunner(base_compose_path=compose)
    monkeypatch.setattr(runner, "_wait_for_health", lambda svc, timeout_seconds: (True, "HTTP 200"))

    res = runner.execute(ActionType.ROLLBACK_DEPLOYMENT, Service.FRONTEND, dry_run=False, timeout_seconds=30)
    assert res.success is True
    assert res.details["override_file_used"] is False
    compose_cmd = [c for c in commands_seen if c[:2] == ["docker", "compose"]][0]
    assert "-p" in compose_cmd and "agentic-sre" in compose_cmd
    assert str(compose) in compose_cmd
    assert "--force-recreate" in compose_cmd

    # Container from another compose project must be rejected.
    def wrong_project_run(args, **kwargs):  # type: ignore[no-untyped-def]
        if args[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(args, 0, stdout="cid_other\n", stderr="")
        if args[:2] == ["docker", "inspect"]:
            payload = (
                '[{"Id":"cid_other","RestartCount":0,"Config":{"Labels":'
                '{"com.docker.compose.project":"other-project","com.docker.compose.service":"frontend"}}}]'
            )
            return subprocess.CompletedProcess(args, 0, stdout=payload, stderr="")
        raise AssertionError("Compose command must not run for wrong project!")

    monkeypatch.setattr("approval_service.runner.subprocess.run", wrong_project_run)
    with pytest.raises(SafetyError, match="com.docker.compose.project=agentic-sre"):
        runner.execute(ActionType.RESTART_SERVICE, Service.FRONTEND, dry_run=False, timeout_seconds=30)


@pytest.mark.docker
def test_docker_compose_runner_inspects_live_agentic_sre_stack() -> None:
    runner = DockerComposeRunner()
    assert runner.service_exists(Service.FRONTEND) is True
    assert runner.service_exists(Service.PAYMENTS) is True
