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
from live_monitor.monitor import LiveMonitor, query_ollama_gpu_placement
from scripts import stage_c_runner
from tests.test_phase5_observability import _build_stub_prom_and_loki_clients

REPO_ROOT = PACKAGE_DIR.parent
LIVE_MONITOR_DIR = REPO_ROOT / "live_monitor"
APPROVAL_SERVICE_DIR = REPO_ROOT / "approval_service"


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

    # 3. Neither agentic_sre, live_monitor, nor approval_service may ever read
    #    registry_correct_fix or ground_truth or import faultinjector.
    for root_dir in (PACKAGE_DIR, LIVE_MONITOR_DIR, APPROVAL_SERVICE_DIR):
        for py_path in root_dir.rglob("*.py"):
            if "__pycache__" in py_path.parts:
                continue
            src = py_path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert alias.name.split(".")[0] != "faultinjector", f"{py_path} imports faultinjector"
                elif isinstance(node, ast.ImportFrom):
                    assert (node.module or "").split(".")[0] != "faultinjector", (
                        f"{py_path} imports from faultinjector"
                    )
                elif isinstance(node, ast.Name):
                    assert node.id not in {"registry_correct_fix", "ground_truth"}, (
                        f"{py_path} references identifier {node.id}"
                    )
                elif isinstance(node, ast.Attribute):
                    assert node.attr not in {"registry_correct_fix", "ground_truth"}, (
                        f"{py_path} accesses attribute {node.attr}"
                    )
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    val = node.value.lower()
                    if "never reads" in val or "never read" in val:
                        continue
                    assert "registry_correct_fix" not in val, f"{py_path} contains string 'registry_correct_fix'"
                    assert "ground_truth" not in val, f"{py_path} contains string 'ground_truth'"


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

    # Route LiveMonitor's approval_service and Ollama /api/ps HTTP calls through stubs.
    def approval_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        headers = dict(request.headers)
        if request.method == "GET" and path == "/api/ps":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "qwen2.5:3b",
                            "model": "qwen2.5:3b",
                            "size": 2_000_000_000,
                            "size_vram": 2_000_000_000,
                        }
                    ]
                },
            )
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
                    "load_duration": 120_000_000,
                    "prompt_eval_duration": 500_000_000,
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
    assert sub["load_duration_ms"] == 120.0
    assert sub["prompt_eval_duration_ms"] == 500.0
    assert sub["eval_duration_ms"] == 800.0
    assert sub["eval_tokens_per_sec"] == 77.5
    assert sub["gpu_placement"] == "100% GPU"

    inc_id = sub["approval_incident_id"]
    stored = approval_svc.get_incident(inc_id)
    for k in (
        "detected_at",
        "investigation_started",
        "diagnosis_ready",
        "submitted_at",
        "load_duration_ms",
        "prompt_eval_duration_ms",
        "eval_duration_ms",
        "eval_tokens_per_sec",
        "gpu_placement",
    ):
        assert stored.timeline.get(k) is not None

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


def test_stage_c_runner_new_fields_backfill_table_and_manual_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Stubbed /api/ps GPU placement formats (100% GPU, split GPU/CPU, unloaded).
    def ps_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "qwen2.5:3b",
                            "size": 2_000_000_000,
                            "size_vram": 1_640_000_000,
                        }
                    ]
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(ps_handler)) as ps_cli:
        assert stage_c_runner.query_ollama_gpu_placement("http://127.0.0.1:11434", "qwen2.5:3b", client=ps_cli) == "82% GPU / 18% CPU"
        assert stage_c_runner.query_ollama_gpu_placement("http://127.0.0.1:11434", "other:7b", client=ps_cli) == "unloaded"
        assert query_ollama_gpu_placement(ps_cli, "http://127.0.0.1:11434", "qwen2.5:3b") == "82% GPU / 18% CPU"

    # 2. Stubbed record_run: faultinjector status + episodes.jsonl + raw log + approval GET + /api/ps.
    episodes_path = tmp_path / "episodes.jsonl"
    raw_log_dir = tmp_path / "raw"
    raw_log_dir.mkdir()
    results_path = tmp_path / "stage_c_results.json"

    inc_id = "inc_live_20261215T060000Z_abc123"
    episodes_path.write_text(
        json.dumps(
            {
                "event": "incident_submitted",
                "case_id": "live_20261215T060000Z",
                "approval_incident_id": inc_id,
                "detected_at": "2026-12-15T06:00:00+00:00",
                "investigation_started": "2026-12-15T06:00:00+00:00",
                "diagnosis_ready": "2026-12-15T06:00:09+00:00",
                "submitted_at": "2026-12-15T06:00:09.100000+00:00",
                "time_to_diagnosis_s": 9.0,
                "llm_seconds": 8.9,
                "time_to_submission_s": 9.1,
                "prompt_tokens": 1605,
                "fallback_used": False,
                "category": "bad_deploy",
                "affected_service": "frontend",
                "proposed_action": "restart_service",
                "confidence": 0.8,
                "rule_evidence_score": 0.863,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (raw_log_dir / "monitor_live_20261215T060000Z.jsonl").write_text(
        json.dumps(
            {
                "load_duration_ms": 4200.0,
                "prompt_eval_duration_ms": 650.0,
                "eval_duration_ms": 2000.0,
                "eval_tokens_per_sec": 60.5,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        stage_c_runner,
        "read_faultinjector_status",
        lambda: {"fault_name": "bad_deploy_5xx", "injected_at": "2026-12-15T05:59:35+00:00", "raw": ""},
    )

    def stub_http(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/incidents/{inc_id}":
            return httpx.Response(
                200,
                json={
                    "id": inc_id,
                    "status": "not_recovered",
                    "diagnosis": {
                        "root_cause_category": "bad_deploy",
                        "affected_service": "frontend",
                        "proposed_action": {"action": "restart_service", "target_service": "frontend"},
                        "confidence": 0.8,
                        "rule_evidence_score": 0.863,
                    },
                    "verification_result": {"outcome": "not_recovered", "reasons": ["5xx 31%"]},
                },
            )
        if request.url.path == "/api/ps":
            return httpx.Response(
                200,
                json={"models": [{"name": "qwen2.5:3b", "size": 1000, "size_vram": 1000}]},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(stub_http)) as cli:
        rec = stage_c_runner.record_run(
            run_label="bad_deploy_run1",
            scenario="bad_deploy_5xx",
            run_kind="fault_run1",
            episodes_path=episodes_path,
            raw_log_dir=raw_log_dir,
            results_path=results_path,
            http_client=cli,
        )

    assert rec["playbook_action"] == "rollback_deployment"
    assert rec["registry_correct_fix"] == "rollback_deployment"
    assert rec["llm_action_matches_fix"] is False
    assert rec["playbook_matches_fix"] is True
    assert rec["load_duration_ms"] == 4200.0
    assert rec["prompt_eval_duration_ms"] == 650.0
    assert rec["eval_duration_ms"] == 2000.0
    assert rec["eval_tokens_per_sec"] == 60.5
    assert rec["gpu_placement"] == "100% GPU"

    # 3. Backfill a legacy record lacking gpu_placement and verify "n/a (recorded before this change)".
    legacy_path = tmp_path / "legacy.json"
    legacy_path.write_text(
        json.dumps(
            [
                {
                    "run_label": "legacy_run1",
                    "scenario": "bad_deploy",
                    "category": "bad_deploy",
                    "proposed_action": "restart_service",
                    "approval_incident_id": inc_id,
                    "time_to_detect_s": 30.0,
                    "time_to_diagnosis_s": 10.0,
                    "llm_seconds": 9.8,
                    "confidence": 0.8,
                    "rule_evidence_score": 0.86,
                    "fallback_used": False,
                    "approval_status": "not_recovered",
                    "verification_outcome": "not_recovered",
                }
            ]
        ),
        encoding="utf-8",
    )
    backfilled = stage_c_runner.backfill_existing_records(
        results_path=legacy_path,
        episodes_path=episodes_path,
        raw_log_dir=raw_log_dir,
    )
    assert backfilled[0]["playbook_action"] == "rollback_deployment"
    assert backfilled[0]["registry_correct_fix"] == "rollback_deployment"
    assert backfilled[0]["llm_action_matches_fix"] is False
    assert backfilled[0]["playbook_matches_fix"] is True
    assert backfilled[0]["load_duration_ms"] == 4200.0
    assert backfilled[0]["gpu_placement"] == stage_c_runner.NA_PRIOR_RECORD

    stage_c_runner.print_table(results_path=legacy_path)
    tbl_out = capsys.readouterr().out
    assert "legacy_run1" in tbl_out
    assert "pb=rollback_deployment" in tbl_out
    assert "fix=rollback_deployment" in tbl_out
    assert "tps=60.5" in tbl_out
    assert "n/a (recorded before this change)" in tbl_out

    # 4. submit_manual_proposal helper posts valid Diagnosis JSON with X-Session-Token.
    seen_posts: list[dict[str, Any]] = []

    def submit_handler(request: httpx.Request) -> httpx.Response:
        seen_posts.append({"headers": dict(request.headers), "body": json.loads(request.content.decode())})
        return httpx.Response(200, json={"id": "manual_1"})

    with httpx.Client(transport=httpx.MockTransport(submit_handler)) as s_cli:
        created = stage_c_runner.submit_manual_proposal(
            service="payments",
            action="rollback_deployment",
            token="tok-123",
            http_client=s_cli,
        )
    assert created["id"] == "manual_1"
    assert seen_posts[0]["headers"]["x-session-token"] == "tok-123"
    assert seen_posts[0]["body"]["diagnosis"]["proposed_action"]["action"] == "rollback_deployment"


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
