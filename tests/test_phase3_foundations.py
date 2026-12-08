"""Phase 3A tests: strict schemas, safety scans, deterministic fixtures, and detector."""

from __future__ import annotations

import ast
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentic_sre.agents.detector import detect_incident
from agentic_sre.cli import main as cli_main
from agentic_sre.config import CASES_DIR, DATA_DIR, DEFAULT_SETTINGS, PACKAGE_DIR
from agentic_sre.data.make_fixtures import NUM_BUCKETS, QUIET_BUCKETS, STEP_SECONDS, generate_all_cases
from agentic_sre.models import (
    ActionType,
    Diagnosis,
    EvidenceItem,
    Finding,
    Incident,
    ProposedAction,
    RiskLevel,
    RootCauseCategory,
    Service,
    Severity,
    validate_diagnosis_against_findings,
)
from agentic_sre.tools.fake_backend import FakeBackend
from agentic_sre.tools.interfaces import (
    SUPPORTED_METRIC_NAMES,
    ChangesReader,
    LogsReader,
    MetricsReader,
    ObservabilityBackend,
    propose_action,
)
from faultinjector.registry import FAULTS, get_fault


def test_allowed_actions_enum_and_schema_validation() -> None:
    expected_actions = {
        "restart_service",
        "rollback_deployment",
        "scale_service",
        "clear_cache",
    }
    assert {a.value for a in ActionType} == expected_actions

    action = propose_action(
        action="rollback_deployment",
        target_service="frontend",
        rationale="Error rate jumped right after v2.0.0 deploy.",
        risk_level="medium",
    )
    assert action.action == ActionType.ROLLBACK_DEPLOYMENT
    assert action.target_service == Service.FRONTEND

    with pytest.raises(ValidationError):
        propose_action(
            action="delete_database",
            target_service="frontend",
            rationale="Disallowed action",
        )

    with pytest.raises(ValidationError):
        propose_action(
            action="restart_service",
            target_service="unknown_service",
            rationale="Unknown service",
        )

    with pytest.raises(ValidationError):
        ProposedAction.model_validate(
            {
                "action": "restart_service",
                "target_service": "payments",
                "parameters": {},
                "risk_level": "low",
                "rationale": "valid",
                "unexpected_extra": True,
            }
        )

    now = datetime(2026, 12, 1, 10, 5, 0, tzinfo=timezone.utc)
    with pytest.raises(ValidationError):
        Diagnosis.model_validate(
            {
                "incident_id": "inc_1",
                "affected_service": "payments",
                "root_cause_category": "bad_enum_category",
                "summary": "Bad category",
                "confidence": 0.9,
                "diagnosed_at": now,
            }
        )

    with pytest.raises(ValidationError):
        Diagnosis.model_validate(
            {
                "incident_id": "inc_1",
                "affected_service": "payments",
                "root_cause_category": RootCauseCategory.RESOURCE_MEMORY,
                "summary": "Out of range confidence",
                "confidence": 1.5,
                "diagnosed_at": now,
            }
        )

    diag = Diagnosis(
        incident_id="inc_1",
        affected_service=Service.PAYMENTS,
        root_cause_category=RootCauseCategory.RESOURCE_MEMORY,
        summary="Memory grew linearly to container limit.",
        confidence=0.85,
        evidence=[EvidenceItem(finding_id="f_1", summary="Slope 64 MiB/min")],
        proposed_action=action,
        needs_human_review=False,
        diagnosed_at=now,
    )
    assert validate_diagnosis_against_findings(diag, {"f_1"}) is diag

    with pytest.raises(ValueError, match="unknown finding_id"):
        validate_diagnosis_against_findings(diag, {"f_other"})


def test_agentic_sre_never_mentions_ground_truth_or_faultinjector() -> None:
    banned_terms = ("ground_truth", "faultinjector")
    for path in PACKAGE_DIR.rglob("*"):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if path.suffix not in {".py", ".json", ".jsonl", ".txt", ".md"}:
            continue
        text = path.read_text(encoding="utf-8").lower()
        for term in banned_terms:
            assert term not in text, f"Forbidden reference '{term}' found in {path}"


def test_agentic_sre_never_imports_scripts() -> None:
    for path in PACKAGE_DIR.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] != "scripts", f"{path} imports scripts"
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "scripts", f"{path} imports from scripts"


def test_agents_and_interfaces_are_read_only() -> None:
    targets = list((PACKAGE_DIR / "agents").glob("*.py")) + [
        PACKAGE_DIR / "tools" / "interfaces.py"
    ]
    assert targets
    banned_modules = {"docker", "subprocess"}

    for path in targets:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in banned_modules, f"{path} imports banned module {root}"
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".")[0]
                assert root not in banned_modules, f"{path} imports from banned module {root}"
            elif isinstance(node, ast.Attribute):
                if (
                    isinstance(node.value, ast.Name)
                    and node.value.id == "os"
                    and node.attr == "system"
                ):
                    raise AssertionError(f"{path} references os.system")


def test_fixture_files_have_no_cause_words() -> None:
    banned_patterns = [
        re.compile(r"leak", re.IGNORECASE),
        re.compile(r"inject", re.IGNORECASE),
        re.compile(r"\bfault\b", re.IGNORECASE),
        re.compile(r"simulat", re.IGNORECASE),
        re.compile(r"chaos", re.IGNORECASE),
        re.compile(r"exhaust", re.IGNORECASE),
    ]
    manifest = json.loads((DATA_DIR / "manifest.json").read_text(encoding="utf-8"))
    case_files = [p for p in CASES_DIR.rglob("*") if p.is_file()]
    assert len(case_files) == len(manifest) * 3

    for file_path in case_files:
        text = file_path.read_text(encoding="utf-8")
        for pattern in banned_patterns:
            match = pattern.search(text)
            assert match is None, (
                f"Banned cause word matching /{pattern.pattern}/ found in {file_path}: {match.group(0)!r}"
            )

    real_cases_dir = DATA_DIR / "cases_real"
    if real_cases_dir.is_dir():
        for file_path in real_cases_dir.rglob("*"):
            if not file_path.is_file():
                continue
            text = file_path.read_text(encoding="utf-8")
            for pattern in banned_patterns:
                match = pattern.search(text)
                assert match is None, (
                    f"Banned cause word matching /{pattern.pattern}/ found in {file_path}: {match.group(0)!r}"
                )


def test_fixtures_shape_size_and_determinism(tmp_path: Path) -> None:
    manifest = json.loads((DATA_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest) >= 24
    expected_scenarios = set(FAULTS.keys()) | {"healthy"}
    assert {entry["scenario"] for entry in manifest.values()} == expected_scenarios
    assert any(entry["split"] == "dev" for entry in manifest.values())
    assert any(entry["split"] == "held_out" for entry in manifest.values())

    for case_id in manifest:
        case_dir = CASES_DIR / case_id
        for filename in ("metrics.json", "logs.jsonl", "changes.json"):
            file_path = case_dir / filename
            assert file_path.exists()
            assert file_path.stat().st_size < 200 * 1024

    # Check telemetry structure and protocol conformance across representative cases.
    for case_id in ("case_a1", "case_a2", "case_b13", "case_b16", "case_b17"):
        backend = FakeBackend(CASES_DIR / case_id)
        assert isinstance(backend, ObservabilityBackend)
        assert isinstance(backend, MetricsReader)
        assert isinstance(backend, LogsReader)
        assert isinstance(backend, ChangesReader)

        services = backend.list_services()
        assert set(services) == set(Service)
        start, end = backend.get_time_range()
        assert (end - start) == timedelta(seconds=(NUM_BUCKETS - 1) * STEP_SECONDS)

        for svc in services:
            for metric_name in SUPPORTED_METRIC_NAMES:
                pts = backend.get_metric(svc, metric_name, start, end)
                assert len(pts) == NUM_BUCKETS

        logs = backend.get_logs(Service.FRONTEND, start, end, limit=50)
        assert len(logs) > 0

    # Regenerating into tmp_path must produce byte-identical outputs.
    regen_manifest = generate_all_cases(
        cases_dir=tmp_path / "cases",
        manifest_path=tmp_path / "manifest.json",
    )
    assert regen_manifest == manifest
    for case_id in ("case_a1", "case_a2", "case_a3", "case_b13", "case_c01"):
        for filename in ("metrics.json", "logs.jsonl", "changes.json"):
            committed = (CASES_DIR / case_id / filename).read_text(encoding="utf-8")
            regenerated = (tmp_path / "cases" / case_id / filename).read_text(encoding="utf-8")
            assert regenerated == committed


def test_detector_on_all_dev_cases() -> None:
    manifest = json.loads((DATA_DIR / "manifest.json").read_text(encoding="utf-8"))

    for case_id, meta in manifest.items():
        if meta["split"] != "dev":
            continue
        scenario = meta["scenario"]
        onset_bucket = int(meta.get("onset_bucket", QUIET_BUCKETS))
        backend = FakeBackend(CASES_DIR / case_id)
        start, end = backend.get_time_range()
        incident = detect_incident(
            backend,
            start,
            end,
            config=DEFAULT_SETTINGS.detector,
            case_id=case_id,
        )

        if scenario == "healthy":
            assert incident is None, f"Healthy case {case_id} ({meta['case_kind']}) opened an incident"
        else:
            assert isinstance(incident, Incident), f"Fault case {case_id} ({scenario}) missed"
            assert incident.case_id == case_id
            assert incident.suspect_scores, "Expected ranked suspect_scores"
            quiet_end = start + timedelta(seconds=onset_bucket * STEP_SECONDS)
            assert incident.detected_at >= quiet_end
            expected_service = Service(get_fault(scenario).affected_service)
            assert expected_service in incident.suspected_services, (
                f"{case_id} ({scenario}) suspected {incident.suspected_services}, expected {expected_service}"
            )
            assert incident.suspected_services[0] == expected_service, (
                f"{case_id} ({scenario}) top suspect was {incident.suspected_services[0]}, expected {expected_service}"
            )


def test_cli_detect_all_prints_summary_table(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main(["detect", "--all"])
    assert rc == 0
    out = capsys.readouterr().out
    for idx in range(1, 8):
        assert f"case_a{idx}" in out
    assert "yes" in out
    assert "no" in out
