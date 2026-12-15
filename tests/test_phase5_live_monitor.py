"""Phase 5 Stage C tests for live_monitor (isolation scans, stubbed HTTP lifecycle, and @pytest.mark.docker check)."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agentic_sre.config import PACKAGE_DIR
from agentic_sre.llm.ollama import OllamaLLMClient
from agentic_sre.models import Service
from agentic_sre.tools.live_backend import LiveBackend
from approval_service.app import create_app
from approval_service.config import ApprovalSettings
from approval_service.runner import FakeRunner
from approval_service.service import ApprovalService
from live_monitor.config import MonitorConfig
from live_monitor.monitor import LiveMonitor
from tests.test_phase5_observability import _build_stub_prom_and_loki_clients

REPO_ROOT = PACKAGE_DIR.parent
LIVE_MONITOR_DIR = REPO_ROOT / "live_monitor"


def test_stage_c_import_and_data_isolation_scans() -> None:
    # 1. agentic_sre must never import docker, subprocess, faultinjector, approval_service, live_monitor, or scripts.
    banned_agentic_imports = {
        "docker",
        "subprocess",
        "faultinjector",
        "approval_service",
        "live_monitor",
        "scripts",
    }
    for py_path in PACKAGE_DIR.rglob("*.py"):
        if "__pycache__" in py_path.parts:
            continue
        src = py_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned_agentic_imports, (
                        f"{py_path} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".")[0]
                assert mod not in banned_agentic_imports, f"{py_path} imports from {mod}"
        low = src.lower()
        assert "ground_truth" not in low, f"{py_path} references ground_truth"
        if py_path.name != "make_fixtures.py":
            # Check string literals (excluding module/function docstrings) for manifest file reads.
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    val = node.value.lower()
                    if "never reads manifest" in val or "without reading manifest" in val:
                        continue
                    assert "manifest.json" not in val and "manifest_real.json" not in val, (
                        f"{py_path} references manifest file literal {val!r}"
                    )

    # 2. live_monitor must never import docker, subprocess, faultinjector, scripts, or approval executor,
    #    and must never read ground_truth/ or manifests.
    banned_monitor_roots = {"docker", "subprocess", "faultinjector", "approval_service", "scripts"}
    for py_path in LIVE_MONITOR_DIR.rglob("*.py"):
        if "__pycache__" in py_path.parts:
            continue
        src = py_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in banned_monitor_roots, (
                        f"{py_path} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".")[0]
                assert mod not in banned_monitor_roots, f"{py_path} imports from {mod}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                val = node.value.lower()
                if "never reads" in val:
                    continue
                assert "ground_truth" not in val and "manifest" not in val, (
                    f"{py_path} references forbidden path {val!r}"
                )


def test_live_monitor_warmup_detect_dedup_cooldown_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  frontend:\n    image: agentic-sre/frontend:v1.0.0\n", encoding="utf-8")
    settings = ApprovalSettings(
        db_path=tmp_path / "incidents.db",
        audit_path=tmp_path / "audit.jsonl",
        kill_switch_path=tmp_path / "kill_switch.flag",
        base_compose_path=compose,
    )
    approval_svc = ApprovalService(settings=settings, runner=FakeRunner(base_compose_path=compose))
    app = create_app(service=approval_svc, session_token="mon-token", write_token_file=False)
    app_client = TestClient(app)

    # Route LiveMonitor's approval_service HTTP calls directly to the in-memory FastAPI TestClient.
    def approval_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        headers = dict(request.headers)
        if request.method == "GET":
            r = app_client.get(path, headers=headers)
            return httpx.Response(r.status_code, json=r.json())
        if request.method == "POST":
            r = app_client.post(path, headers=headers, content=request.content)
            return httpx.Response(r.status_code, json=r.json())
        return httpx.Response(405)

    http_client = httpx.Client(transport=httpx.MockTransport(approval_handler))

    # Mock Ollama qwen2.5:3b response.
    def fake_ollama_post(url: str, json: dict[str, Any], timeout: float) -> Any:
        del url, timeout
        payload = {
            "root_cause_category": "bad_deploy",
            "affected_service": "frontend",
            "proposed_action": "rollback_deployment",
            "target_service": "frontend",
            "confidence": 0.89,
            "evidence_finding_ids": ["f_metrics_frontend_error_rate", "f_logs_frontend_errors"],
            "alternatives": ["db_connection_pool on checkout"],
            "short_rationale": "Frontend 5xx jumped right after v2.0.0 deploy.",
        }

        class _Resp:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return {
                    "message": {"content": __import__("json").dumps(payload)},
                    "prompt_eval_count": 1610,
                    "eval_count": 62,
                    "eval_duration": 800_000_000,
                    "done_reason": "stop",
                }

        return _Resp()

    monkeypatch.setattr("agentic_sre.llm.ollama.httpx.post", fake_ollama_post)

    t0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
    clock = {"now": t0}
    mode = {"fault": "healthy"}

    def backend_factory(win_start: datetime, win_end: datetime) -> LiveBackend:
        p_cli, l_cli, _ = _build_stub_prom_and_loki_clients(
            win_start, win_end, fault=mode["fault"]
        )
        return LiveBackend(
            start=win_start,
            end=win_end,
            prometheus_client=p_cli,
            loki_client=l_cli,
        )

    cfg = MonitorConfig(
        poll_interval_seconds=15,
        window_minutes=6,
        min_window_seconds=60,
        warmup_seconds=90,
        warmup_healthy_polls=3,
        cooldown_seconds=60,
        approval_url="http://127.0.0.1:8050",
        llm_provider="ollama",
        llm_model="qwen2.5:3b",
        state_path=tmp_path / "monitor_state.json",
        episodes_path=tmp_path / "episodes.jsonl",
        raw_log_dir=tmp_path / "raw_llm",
    )

    monitor = LiveMonitor(
        config=cfg,
        backend_factory=backend_factory,
        llm_client=OllamaLLMClient(model="qwen2.5:3b"),
        http_client=http_client,
        token="mon-token",
        now_fn=lambda: clock["now"],
        sleep_fn=lambda s: None,
    )

    # 1. Buffering before min_window_seconds (60s).
    clock["now"] = t0 + timedelta(seconds=30)
    assert monitor.step_once()["action"] == "buffering"
    assert monitor.armed is False

    # 2. Unhealthy spike during warm-up must NOT alert and resets warm-up floor.
    mode["fault"] = "bad_deploy_5xx"
    clock["now"] = t0 + timedelta(seconds=75)
    res_unhealthy = monitor.step_once()
    assert res_unhealthy["action"] == "warmup_unhealthy"
    assert monitor.armed is False
    assert approval_svc.list_incidents() == []

    # 3. Healthy warm-up (>=90s clean and >=3 consecutive healthy polls) arms the monitor.
    mode["fault"] = "healthy"
    for offset in (150, 165, 180):
        clock["now"] = t0 + timedelta(seconds=offset)
        res = monitor.step_once()
        assert res["action"] == "healthy"
    assert monitor.armed is True

    # 4. Real fault after warm-up opens 1 incident, runs Ollama, and submits with timeline.
    mode["fault"] = "bad_deploy_5xx"
    clock["now"] = t0 + timedelta(seconds=240)
    sub = monitor.step_once()
    assert sub["action"] == "submitted"
    assert sub["category"] == "bad_deploy"
    assert sub["affected_service"] == Service.FRONTEND.value
    assert sub["proposed_action"] == "rollback_deployment"
    assert sub["fallback_used"] is False
    assert sub["prompt_tokens"] == 1610

    inc_id = sub["approval_incident_id"]
    stored = approval_svc.get_incident(inc_id)
    for k in ("detected_at", "investigation_started", "diagnosis_ready", "submitted_at"):
        assert k in stored.timeline and stored.timeline[k]

    # 5. De-duplication: reload monitor from persisted state_path (resume support) and verify no duplicate.
    resumed = LiveMonitor(
        config=cfg,
        backend_factory=backend_factory,
        llm_client=OllamaLLMClient(model="qwen2.5:3b"),
        http_client=http_client,
        token="mon-token",
        now_fn=lambda: clock["now"],
        sleep_fn=lambda s: None,
    )
    clock["now"] = t0 + timedelta(seconds=255)
    dup = resumed.step_once()
    assert dup["action"] == "waiting_active"
    assert dup["incident_id"] == inc_id
    assert len(approval_svc.list_incidents()) == 1

    # 6. Reject incident in approval_service -> next poll enters cooldown and disarms.
    approval_svc.reject_incident(inc_id, human_name="alice", reason="Testing rejection cooldown")
    clock["now"] = t0 + timedelta(seconds=270)
    cd = resumed.step_once()
    assert cd["action"] == "cooldown_started"
    assert cd["status"] == "rejected"
    assert resumed.armed is False

    clock["now"] = t0 + timedelta(seconds=285)
    assert resumed.step_once()["action"] == "cooldown"
    assert len(approval_svc.list_incidents()) == 1


@pytest.mark.docker
def test_live_observability_stack_and_monitor_single_poll() -> None:
    ct_health = httpx.get("http://127.0.0.1:9108/health", timeout=5.0)
    assert ct_health.status_code == 200
    assert ct_health.json()["status"] == "ok"

    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = end - timedelta(minutes=5)
    backend = LiveBackend(
        prometheus_url="http://127.0.0.1:9090",
        loki_url="http://127.0.0.1:3100",
        start=start,
        end=end,
    )
    assert len(backend.list_services()) == 5
    pts = backend.get_metric(Service.FRONTEND, "http_requests_total", start, end)
    assert len(pts) >= 15
