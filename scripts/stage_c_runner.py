"""Stage C run recorder & timing table helper (outside agentic_sre and live_monitor).

Reads `injected_at` from `python -m faultinjector status` (never ground_truth/),
pairs it with `live_monitor/data/episodes.jsonl` and `GET /api/incidents` from
approval_service, computes Stage C timing metrics, and saves incrementally to
`evaluation/results/raw/stage_c_results.json` for resume support.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EPISODES_PATH = REPO_ROOT / "live_monitor" / "data" / "episodes.jsonl"
DEFAULT_RESULTS_PATH = REPO_ROOT / "evaluation" / "results" / "raw" / "stage_c_results.json"
DEFAULT_APPROVAL_URL = "http://127.0.0.1:8050"

_INJECTED_AT_RE = re.compile(r"Injected at:\s*(\S+)")
_FAULT_NAME_RE = re.compile(r"Active fault:\s*(\S+)")


def read_faultinjector_status() -> dict[str, str | None]:
    """Run `python -m faultinjector status` and parse fault_name + injected_at."""
    proc = subprocess.run(
        [sys.executable, "-m", "faultinjector", "status"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        shell=False,
        check=False,
    )
    out = proc.stdout or ""
    fault_m = _FAULT_NAME_RE.search(out)
    inj_m = _INJECTED_AT_RE.search(out)
    return {
        "fault_name": fault_m.group(1) if fault_m else None,
        "injected_at": inj_m.group(1) if inj_m else None,
        "raw": out.strip(),
    }


def _load_episodes(episodes_path: Path) -> list[dict[str, Any]]:
    if not episodes_path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in episodes_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            rows.append(json.loads(s))
    return rows


def record_run(
    *,
    run_label: str,
    scenario: str,
    run_kind: str,
    episodes_path: Path = DEFAULT_EPISODES_PATH,
    results_path: Path = DEFAULT_RESULTS_PATH,
    approval_url: str = DEFAULT_APPROVAL_URL,
    injected_at: str | None = None,
    approval_incident_id: str | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Capture and persist one Stage C run record with timing and verification outcome."""
    fi = read_faultinjector_status()
    resolved_injected_at = injected_at or fi.get("injected_at")

    episodes = _load_episodes(episodes_path)
    submitted_eps = [e for e in episodes if e.get("event") == "incident_submitted"]
    closed_by_id = {
        e["approval_incident_id"]: e
        for e in episodes
        if e.get("event") == "episode_closed" and e.get("approval_incident_id")
    }

    matched_ep: dict[str, Any] | None = None
    if approval_incident_id:
        matched_ep = next(
            (e for e in reversed(submitted_eps) if e.get("approval_incident_id") == approval_incident_id),
            None,
        )
    elif submitted_eps:
        matched_ep = submitted_eps[-1]

    inc_id = approval_incident_id or (matched_ep.get("approval_incident_id") if matched_ep else None)
    approval_inc: dict[str, Any] = {}
    if inc_id:
        resp = httpx.get(f"{approval_url.rstrip('/')}/api/incidents/{inc_id}", timeout=10.0)
        if resp.status_code == 200:
            approval_inc = resp.json()

    detected_at = matched_ep.get("detected_at") if matched_ep else None
    ttd_s: float | None = None
    if resolved_injected_at and detected_at:
        dt_inj = datetime.fromisoformat(resolved_injected_at.replace("Z", "+00:00"))
        dt_det = datetime.fromisoformat(detected_at.replace("Z", "+00:00"))
        ttd_s = round((dt_det - dt_inj).total_seconds(), 2)

    ver = approval_inc.get("verification_result") or {}
    closed = closed_by_id.get(inc_id or "", {})
    diag = approval_inc.get("diagnosis") or {}
    proposed = diag.get("proposed_action") or {}

    record = {
        "run_label": run_label,
        "scenario": scenario,
        "run_kind": run_kind,
        "injected_at": resolved_injected_at,
        "detected_at": detected_at,
        "investigation_started": matched_ep.get("investigation_started") if matched_ep else None,
        "diagnosis_ready": matched_ep.get("diagnosis_ready") if matched_ep else None,
        "submitted_at": matched_ep.get("submitted_at") if matched_ep else None,
        "time_to_detect_s": ttd_s,
        "time_to_diagnosis_s": matched_ep.get("time_to_diagnosis_s") if matched_ep else None,
        "llm_seconds": matched_ep.get("llm_seconds") if matched_ep else None,
        "time_to_submission_s": matched_ep.get("time_to_submission_s") if matched_ep else None,
        "category": diag.get("root_cause_category") or (matched_ep.get("category") if matched_ep else None),
        "service": diag.get("affected_service") or (matched_ep.get("affected_service") if matched_ep else None),
        "proposed_action": proposed.get("action") if proposed else (matched_ep.get("proposed_action") if matched_ep else None),
        "confidence": diag.get("confidence", matched_ep.get("confidence") if matched_ep else None),
        "rule_evidence_score": diag.get(
            "rule_evidence_score", matched_ep.get("rule_evidence_score") if matched_ep else None
        ),
        "fallback_used": matched_ep.get("fallback_used") if matched_ep else None,
        "approval_incident_id": inc_id,
        "approval_status": approval_inc.get("status") or closed.get("status"),
        "verification_outcome": ver.get("outcome") or closed.get("verification_outcome"),
        "verification_reasons": ver.get("reasons") or closed.get("verification_reasons") or [],
        "rejection_reason": approval_inc.get("rejection_reason") or closed.get("rejection_reason"),
        "prompt_tokens": matched_ep.get("prompt_tokens") if matched_ep else None,
        "notes": notes,
    }

    existing: list[dict[str, Any]] = []
    if results_path.exists():
        existing = json.loads(results_path.read_text(encoding="utf-8"))
    existing = [r for r in existing if r.get("run_label") != run_label]
    existing.append(record)
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return record


def print_table(results_path: Path = DEFAULT_RESULTS_PATH) -> None:
    if not results_path.exists():
        print("No Stage C results recorded yet.")
        return
    rows = json.loads(results_path.read_text(encoding="utf-8"))
    for r in rows:
        print(
            f"{r['run_label']:22s} | {r['scenario']:18s} | ttd={r['time_to_detect_s']}s | "
            f"diag={r['time_to_diagnosis_s']}s (llm={r['llm_seconds']}s) | "
            f"{r['category']}/{r['service']} -> {r['proposed_action']} | "
            f"conf={r['confidence']} rule={r['rule_evidence_score']} fb={r['fallback_used']} | "
            f"status={r['approval_status']} ver={r['verification_outcome']}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage C run recorder and table printer")
    sub = parser.add_subparsers(dest="cmd", required=True)

    rec = sub.add_parser("record", help="Record a Stage C run from faultinjector status + episodes + approval API")
    rec.add_argument("--label", required=True, help="Unique run label (e.g. bad_deploy_5xx_run1)")
    rec.add_argument("--scenario", required=True, help="Fault/healthy/benign name")
    rec.add_argument("--kind", default="fault_run1", help="fault_run1 | fault_run2 | healthy | benign | manual_compare")
    rec.add_argument("--injected-at", default=None, help="Explicit ISO timestamp override if already reset")
    rec.add_argument("--incident-id", default=None, help="Explicit approval_incident_id override")
    rec.add_argument("--notes", default="")

    sub.add_parser("table", help="Print recorded Stage C runs")
    args = parser.parse_args(argv)

    if args.cmd == "record":
        out = record_run(
            run_label=args.label,
            scenario=args.scenario,
            run_kind=args.kind,
            injected_at=args.injected_at,
            approval_incident_id=args.incident_id,
            notes=args.notes,
        )
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "table":
        print_table()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
