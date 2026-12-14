"""Stage B live parity check: compares FakeBackend (capture_case) vs LiveBackend.

For each scenario (healthy + 6 faults), records a live window through
`scripts/capture_case.py` and queries the exact same [start, end] window through
`LiveBackend` (Prometheus + Loki), runs `detect_incident` and `run_investigation`
(mock LLM) on both, and prints a detailed parity comparison table.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agentic_sre.agents.detector import detect_incident
from agentic_sre.config import DEFAULT_SETTINGS
from agentic_sre.graph import run_investigation
from agentic_sre.llm.mock import MockLLMClient
from agentic_sre.tools.fake_backend import FakeBackend
from agentic_sre.tools.live_backend import LiveBackend
from scripts.capture_case import capture_case

DEFAULT_SCENARIOS: tuple[str, ...] = (
    "healthy",
    "bad_deploy_5xx",
    "db_pool_exhaustion",
    "memory_leak",
    "slow_dependency",
    "crash_loop",
    "traffic_spike",
)

DEFAULT_OUT_DIR = REPO_ROOT / "evaluation" / "results" / "raw" / "parity_cases"
DEFAULT_TIMINGS_PATH = REPO_ROOT / "evaluation" / "results" / "raw" / "parity_timings.json"
DEFAULT_REPORT_PATH = REPO_ROOT / "evaluation" / "results" / "raw" / "parity_report.json"


def _summarize_result(label: str, res: dict[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    inc = res.get("incident")
    diag = res.get("diagnosis")
    findings = res.get("findings", [])
    return {
        "backend": label,
        "window": [start.isoformat(), end.isoformat()],
        "incident_opened": inc is not None,
        "detected_at": inc.detected_at.isoformat() if inc else None,
        "trigger_signals": list(inc.trigger_signals) if inc else [],
        "suspected_services": [s.value for s in inc.suspected_services] if inc else [],
        "suspect_scores": [
            {
                "service": s.service.value,
                "score": s.score,
                "onset_at": s.onset_at.isoformat(),
                "signals": list(s.signals),
            }
            for s in (inc.suspect_scores if inc else [])
        ],
        "findings": [
            {
                "id": f.id,
                "source_agent": f.source_agent,
                "service": f.service.value,
                "signal": f.signal,
                "severity": f.severity.value,
                "detail": f.detail,
            }
            for f in findings
        ],
        "diagnosis": (
            {
                "root_cause_category": diag.root_cause_category.value,
                "affected_service": diag.affected_service.value,
                "proposed_action": diag.proposed_action.action.value if diag.proposed_action else None,
                "target_service": diag.proposed_action.target_service.value if diag.proposed_action else None,
                "confidence": diag.confidence,
                "rule_evidence_score": diag.rule_evidence_score,
                "needs_human_review": diag.needs_human_review,
            }
            if diag
            else None
        ),
    }


def _compare_pair(
    scenario: str,
    fake_sum: dict[str, Any],
    live_sum: dict[str, Any],
    fake_changes: list[dict[str, Any]],
    live_changes: list[dict[str, Any]],
) -> dict[str, Any]:
    mismatches: list[str] = []
    if fake_sum["incident_opened"] != live_sum["incident_opened"]:
        mismatches.append(
            f"incident_opened: fake={fake_sum['incident_opened']} vs live={live_sum['incident_opened']}"
        )

    detected_delta_s: float | None = None
    if fake_sum["detected_at"] and live_sum["detected_at"]:
        dt_f = datetime.fromisoformat(fake_sum["detected_at"])
        dt_l = datetime.fromisoformat(live_sum["detected_at"])
        detected_delta_s = round((dt_l - dt_f).total_seconds(), 2)
        if abs(detected_delta_s) > 15.0:
            mismatches.append(f"detected_at delta={detected_delta_s}s (>15s / 1 bucket)")

    if fake_sum["suspected_services"] != live_sum["suspected_services"]:
        mismatches.append(
            f"suspected_services: fake={fake_sum['suspected_services']} vs live={live_sum['suspected_services']}"
        )
    if set(fake_sum["trigger_signals"]) != set(live_sum["trigger_signals"]):
        mismatches.append(
            f"trigger_signals: fake={fake_sum['trigger_signals']} vs live={live_sum['trigger_signals']}"
        )

    f_diag = fake_sum["diagnosis"] or {}
    l_diag = live_sum["diagnosis"] or {}
    for key in ("root_cause_category", "affected_service", "proposed_action"):
        if f_diag.get(key) != l_diag.get(key):
            mismatches.append(f"diagnosis.{key}: fake={f_diag.get(key)} vs live={l_diag.get(key)}")

    f_fids = sorted(f["id"] for f in fake_sum["findings"])
    l_fids = sorted(f["id"] for f in live_sum["findings"])
    if f_fids != l_fids:
        mismatches.append(f"finding_ids: fake_only={sorted(set(f_fids)-set(l_fids))} live_only={sorted(set(l_fids)-set(f_fids))}")

    return {
        "scenario": scenario,
        "detected_delta_seconds": detected_delta_s,
        "mismatches": mismatches,
        "fake": fake_sum,
        "live": live_sum,
        "fake_changes": fake_changes,
        "live_changes": live_changes,
    }


def run_parity_suite(
    scenarios: list[str],
    *,
    quiet_seconds: int = 75,
    fault_seconds: int = 120,
    memory_fault_seconds: int = 180,
    cooldown_seconds: int = 65,
    prometheus_url: str = "http://127.0.0.1:9090",
    loki_url: str = "http://127.0.0.1:3100",
    out_dir: Path = DEFAULT_OUT_DIR,
    timings_path: Path = DEFAULT_TIMINGS_PATH,
    report_path: Path = DEFAULT_REPORT_PATH,
    append: bool = False,
    start_index: int = 1,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if append and report_path.exists():
        existing = json.loads(report_path.read_text(encoding="utf-8"))
        by_scen = {item["scenario"]: item for item in existing}
        for s in scenarios:
            by_scen.pop(s, None)
        results = list(by_scen.values())
    mock_llm = MockLLMClient()

    for idx, scenario in enumerate(scenarios):
        case_id = f"parity_{start_index + idx:02d}_{scenario}"
        dur_fault = memory_fault_seconds if scenario == "memory_leak" else fault_seconds
        print(f"\n=== [{idx + 1}/{len(scenarios)}] Running parity scenario: {scenario} ===", flush=True)
        capture_case(
            scenario=scenario,
            case_id=case_id,
            split="parity",
            run_number=1,
            quiet_seconds=quiet_seconds,
            fault_seconds=dur_fault,
            cases_dir=out_dir,
            timings_path=timings_path,
        )

        # Allow Prometheus/Promtail/change_tracker a short moment to flush tail samples.
        time.sleep(5.0)

        case_dir = out_dir / case_id
        fake_backend = FakeBackend(case_dir)
        start, end = fake_backend.get_time_range()
        live_backend = LiveBackend(
            prometheus_url=prometheus_url,
            loki_url=loki_url,
            start=start,
            end=end,
        )

        fake_res = run_investigation(
            backend=fake_backend,
            case_id=f"{case_id}_fake",
            llm_client=mock_llm,
            traces_dir=None,
            raw_log_dir=None,
        )
        live_res = run_investigation(
            backend=live_backend,
            case_id=f"{case_id}_live",
            llm_client=mock_llm,
            traces_dir=None,
            raw_log_dir=None,
        )

        fake_sum = _summarize_result("fake", fake_res, start, end)
        live_sum = _summarize_result("live", live_res, start, end)
        fake_changes = [ev.model_dump(mode="json") for ev in fake_backend.get_recent_changes(start, end)]
        live_changes = [ev.model_dump(mode="json") for ev in live_backend.get_recent_changes(start, end)]

        comp = _compare_pair(scenario, fake_sum, live_sum, fake_changes, live_changes)
        results.append(comp)
        print(
            f"[PARITY {scenario}] fake_inc={fake_sum['incident_opened']} live_inc={live_sum['incident_opened']} "
            f"delta={comp['detected_delta_seconds']}s mismatches={len(comp['mismatches'])}",
            flush=True,
        )
        for m in comp["mismatches"]:
            print(f"  - MISMATCH: {m}", flush=True)

        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

        if scenario != "healthy" and (idx + 1 < len(scenarios) or append) and cooldown_seconds > 0:
            print(
                f"Waiting {cooldown_seconds}s post-reset cooldown so Prometheus [1m] windows drain...",
                flush=True,
            )
            time.sleep(cooldown_seconds)

    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Stage B FakeBackend vs LiveBackend parity test")
    parser.add_argument("--scenarios", nargs="+", default=list(DEFAULT_SCENARIOS))
    parser.add_argument("--quiet-seconds", type=int, default=75)
    parser.add_argument("--fault-seconds", type=int, default=120)
    parser.add_argument("--memory-fault-seconds", type=int, default=180)
    parser.add_argument("--cooldown-seconds", type=int, default=65)
    parser.add_argument("--prometheus-url", default="http://127.0.0.1:9090")
    parser.add_argument("--loki-url", default="http://127.0.0.1:3100")
    parser.add_argument("--append", action="store_true")
    parser.add_argument("--start-index", type=int, default=1)
    args = parser.parse_args(argv)

    run_parity_suite(
        args.scenarios,
        quiet_seconds=args.quiet_seconds,
        fault_seconds=args.fault_seconds,
        memory_fault_seconds=args.memory_fault_seconds,
        cooldown_seconds=args.cooldown_seconds,
        prometheus_url=args.prometheus_url,
        loki_url=args.loki_url,
        append=args.append,
        start_index=args.start_index,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
