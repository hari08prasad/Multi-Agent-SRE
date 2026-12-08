"""Phase 2 tests: fault registry, CLI commands, ground-truth schema, and optional Docker check."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from faultinjector.cli import main as cli_main
from faultinjector.docker_runner import ALLOWED_SERVICES, DockerComposeRunner
from faultinjector.engine import FaultInjector, render_compose_override_yaml
from faultinjector.models import GroundTruthRecord
from faultinjector.registry import FAULTS, get_fault, list_faults


class FakeDockerRunner:
    """In-memory mock of DockerComposeRunner so unit tests need no Docker."""

    def __init__(self, healthy_on_reset: bool = True) -> None:
        self.project_name = "sreproject"
        self.calls: list[tuple[str, str | None]] = []
        self.healthy_on_reset = healthy_on_reset

    def build_service(
        self, service: str, override_file: Path | None = None, timeout_seconds: int = 60
    ) -> None:
        self.calls.append(("build", service))

    def up_service(
        self, service: str, override_file: Path | None = None, timeout_seconds: int = 60
    ) -> None:
        self.calls.append(("up", service))

    def reset_stack(self, timeout_seconds: int = 60) -> None:
        self.calls.append(("reset_stack", None))

    def wait_until_healthy(
        self, timeout_seconds: int = 60, poll_interval: float = 2.0
    ) -> tuple[bool, dict[str, str]]:
        self.calls.append(("wait_until_healthy", None))
        if not self.healthy_on_reset:
            return False, {"frontend": "http_503"}
        return True, {
            "inventory": "healthy",
            "payments": "healthy",
            "checkout": "healthy",
            "frontend": "healthy",
            "postgres": "running",
            "loadgen": "running",
        }


def test_fault_registry_contains_all_six_faults() -> None:
    expected = {
        "db_pool_exhaustion",
        "memory_leak",
        "crash_loop",
        "slow_dependency",
        "traffic_spike",
        "bad_deploy_5xx",
    }
    specs = list_faults()
    assert {spec.name for spec in specs} == expected
    assert len(FAULTS) == 6

    for spec in specs:
        assert spec.affected_service in ALLOWED_SERVICES
        assert spec.target_compose_service in ALLOWED_SERVICES
        assert spec.expected_symptoms
        yaml_text = render_compose_override_yaml(spec)
        assert f"  {spec.target_compose_service}:" in yaml_text

    mem_yaml = render_compose_override_yaml(get_fault("memory_leak"))
    assert "mem_limit: 160m" in mem_yaml
    assert "memswap_limit: 160m" in mem_yaml
    assert "crash-loop" not in get_fault("crash_loop").env_overrides["DATABASE_URL"]

    with pytest.raises(ValueError, match="Unknown fault"):
        get_fault("nonexistent_fault")


def test_memory_leak_is_time_based_and_traffic_independent(
    monkeypatch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("RESPONSE_CACHE_ENABLED", "true")
    monkeypatch.setenv("RESPONSE_CACHE_BLOCK_KB", "64")
    monkeypatch.setenv("RESPONSE_CACHE_INTERVAL_SECONDS", "0.1")

    import services.payments.main as payments_mod

    payments_mod = importlib.reload(payments_mod)
    payments_mod._RESPONSE_CACHE.clear()

    with TestClient(payments_mod.app) as client:
        # Wait long enough for several background ticks with zero /charge traffic.
        time.sleep(0.65)
        entries_before_requests = len(payments_mod._RESPONSE_CACHE)
        assert entries_before_requests >= 5

        # Calling /charge must not immediately allocate additional cache entries.
        resp = client.post(
            "/charge",
            json={"order_ref": "ord_test123", "amount_cents": 1800},
        )
        assert resp.status_code == 200
        assert len(payments_mod._RESPONSE_CACHE) >= entries_before_requests

    captured = capsys.readouterr().out
    assert "Response cache entry stored" in captured
    lowered = captured.lower()
    for banned in ("leak", "leaked", "exhausted", "injected", "fault", "simulated", "chaos"):
        assert banned not in lowered

    payments_mod._RESPONSE_CACHE.clear()


def test_fault_logs_and_errors_have_no_giveaway_text(
    monkeypatch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("PURCHASE_ERROR_RATE", "1.0")
    import services.frontend.main as frontend_mod

    frontend_mod = importlib.reload(frontend_mod)
    fe_client = TestClient(frontend_mod.app)
    buy_resp = fe_client.post("/buy", json={"sku": "mug", "quantity": 1})
    assert buy_resp.status_code == 500
    assert buy_resp.json()["detail"] == "Internal server error"

    monkeypatch.setenv("RESPONSE_CACHE_ENABLED", "false")
    monkeypatch.setenv("PAYMENT_GATEWAY_DELAY_MS", "50")
    import services.payments.main as payments_mod

    payments_mod = importlib.reload(payments_mod)
    pay_client = TestClient(payments_mod.app)
    charge_resp = pay_client.post(
        "/charge",
        json={"order_ref": "ord_slow123", "amount_cents": 1800},
    )
    assert charge_resp.status_code == 200

    monkeypatch.setenv("USE_FAKE_DB", "false")
    monkeypatch.setenv("DB_POOL_SIZE", "1")
    monkeypatch.setenv("DB_POOL_TIMEOUT_SECONDS", "0.05")
    monkeypatch.setenv("DB_POOL_RETAIN_CONNECTIONS", "true")
    import services.checkout.main as checkout_mod

    checkout_mod = importlib.reload(checkout_mod)
    checkout_mod._LEAKED_CONNS.clear()
    checkout_mod._CREATED_CONNS = 0
    checkout_mod._DB_POOL = None

    class _DummyConn:
        closed = False

    monkeypatch.setattr(checkout_mod.psycopg, "connect", lambda *args, **kwargs: _DummyConn())
    with checkout_mod.get_db_connection():
        pass
    with pytest.raises(Exception) as exc_info:
        with checkout_mod.get_db_connection():
            pass
    assert getattr(exc_info.value, "status_code", None) == 503
    assert getattr(exc_info.value, "detail", "") == "Database connection pool timeout"

    captured = capsys.readouterr().out
    assert "Failed to process purchase request" in captured
    assert "Upstream card processor response latency elevated" in captured
    assert "Timed out waiting for database connection from pool" in captured
    lowered = captured.lower()
    for banned in ("leak", "leaked", "exhausted", "injected", "fault", "simulated", "chaos", "bad deploy", "slow dependency"):
        assert banned not in lowered


def test_ground_truth_pydantic_schema_validation() -> None:
    valid_payload = {
        "run_id": "20261201T120000Z_memory_leak_abc123",
        "fault_name": "memory_leak",
        "injected_at": "2026-12-01T12:00:00Z",
        "affected_service": "payments",
        "root_cause": {
            "category": "memory_leak",
            "explanation": "Leaked 12 MB per request.",
        },
        "correct_fix": {
            "action": "restart_service",
            "target_service": "payments",
        },
        "expected_symptoms": ["process_memory_bytes climbs"],
        "reset_at": None,
    }
    record = GroundTruthRecord.model_validate(valid_payload)
    assert record.correct_fix.action == "restart_service"
    assert record.reset_at is None

    invalid_payload = dict(valid_payload)
    invalid_payload["correct_fix"] = {
        "action": "delete_database",
        "target_service": "postgres",
    }
    with pytest.raises(ValidationError):
        GroundTruthRecord.model_validate(invalid_payload)


def test_cli_list_inject_status_and_reset_flow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeDockerRunner()
    injector = FaultInjector(
        repo_root=tmp_path,
        ground_truth_dir=tmp_path / "ground_truth",
        state_dir=tmp_path / "state",
        runner=runner,
    )

    # 1. list
    assert cli_main(["list"], injector=injector) == 0
    list_out = capsys.readouterr().out
    for name in FAULTS:
        assert name in list_out

    # 2. status before any fault
    assert cli_main(["status"], injector=injector) == 0
    assert "No active fault" in capsys.readouterr().out

    # 3. inject bad_deploy_5xx
    assert cli_main(["inject", "bad_deploy_5xx"], injector=injector) == 0
    inject_out = capsys.readouterr().out
    assert "Injected fault: bad_deploy_5xx" in inject_out
    assert ("build", "frontend") in runner.calls
    assert ("up", "frontend") in runner.calls

    gt_files = list((tmp_path / "ground_truth").glob("*.json"))
    assert len(gt_files) == 1
    gt_before = GroundTruthRecord.model_validate_json(gt_files[0].read_text(encoding="utf-8"))
    assert gt_before.fault_name == "bad_deploy_5xx"
    assert gt_before.affected_service == "frontend"
    assert gt_before.correct_fix.action == "rollback_deployment"
    assert gt_before.reset_at is None

    # 4. double inject should be blocked cleanly
    assert cli_main(["inject", "memory_leak"], injector=injector) == 1
    assert "already active" in capsys.readouterr().err

    # 5. status while active
    assert cli_main(["status"], injector=injector) == 0
    status_out = capsys.readouterr().out
    assert "Active fault:   bad_deploy_5xx" in status_out
    assert "Active for:" in status_out

    # 6. reset restores baseline and fills reset_at
    assert cli_main(["reset"], injector=injector) == 0
    reset_out = capsys.readouterr().out
    assert "Baseline restored" in reset_out
    assert ("reset_stack", None) in runner.calls
    assert not injector.override_file.exists()
    assert not injector.active_state_file.exists()

    gt_after = GroundTruthRecord.model_validate(
        json.loads(gt_files[0].read_text(encoding="utf-8"))
    )
    assert gt_after.reset_at is not None
    assert gt_after.reset_at >= gt_after.injected_at


def test_cli_unknown_fault_and_reset_timeout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeDockerRunner(healthy_on_reset=False)
    injector = FaultInjector(
        repo_root=tmp_path,
        ground_truth_dir=tmp_path / "ground_truth",
        state_dir=tmp_path / "state",
        runner=runner,
    )

    assert cli_main(["inject", "bogus_fault"], injector=injector) == 1
    assert "Unknown fault" in capsys.readouterr().err

    assert cli_main(["reset", "--timeout", "5"], injector=injector) == 1
    assert "Timed out" in capsys.readouterr().err


def test_docker_runner_rejects_unlisted_service(tmp_path: Path) -> None:
    runner = DockerComposeRunner(repo_root=tmp_path, project_name="sreproject")
    with pytest.raises(ValueError, match="not an allowed shop service"):
        runner.up_service("arbitrary_container")


@pytest.mark.docker
def test_docker_inject_bad_deploy_and_reset(tmp_path: Path) -> None:
    """Optional end-to-end Docker test; skip with: pytest -m 'not docker'."""
    repo_root = Path(__file__).resolve().parent.parent
    injector = FaultInjector(
        repo_root=repo_root,
        ground_truth_dir=tmp_path / "ground_truth",
        state_dir=tmp_path / "state",
    )

    try:
        record, gt_path = injector.inject("bad_deploy_5xx")
        assert gt_path.exists()
        assert record.fault_name == "bad_deploy_5xx"

        # Wait briefly for recreated frontend v2.0.0 to come up and emit 500s.
        deadline = time.monotonic() + 30
        saw_v2 = False
        saw_500 = False
        while time.monotonic() < deadline:
            try:
                ver = httpx.get("http://localhost:8000/version", timeout=2.0)
                if ver.status_code == 200 and ver.json().get("version") == "v2.0.0":
                    saw_v2 = True
                    for _ in range(5):
                        buy = httpx.post(
                            "http://localhost:8000/buy",
                            json={"sku": "mug", "quantity": 1},
                            timeout=3.0,
                        )
                        if buy.status_code == 500:
                            saw_500 = True
                            break
                    if saw_500:
                        break
            except httpx.RequestError:
                pass
            time.sleep(1.0)

        assert saw_v2, "Expected frontend /version to report v2.0.0"
        assert saw_500, "Expected at least one 500 error from bad_deploy_5xx"
    finally:
        reset_result = injector.reset(timeout_seconds=60)
        assert reset_result["status"] == "healthy"
        ver_after = httpx.get("http://localhost:8000/version", timeout=2.0)
        assert ver_after.status_code == 200
        assert ver_after.json()["version"] == "v1.0.0"
