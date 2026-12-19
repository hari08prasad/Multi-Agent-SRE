"""Stage C run recorder, backfill, comparison helpers, and table printer.

Lives strictly outside `agentic_sre/`, `live_monitor/`, and `approval_service/`.
Only this runner script reads `faultinjector` (`faultinjector status` and
`faultinjector.registry.get_fault` for `registry_correct_fix`) for post-hoc evaluation.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agentic_sre.llm.mock import get_playbook_action
from faultinjector.registry import FAULTS, get_fault

DEFAULT_EPISODES_PATH = REPO_ROOT / "live_monitor" / "data" / "episodes.jsonl"
DEFAULT_RAW_LOG_DIR = REPO_ROOT / "evaluation" / "results" / "raw"
DEFAULT_RESULTS_PATH = DEFAULT_RAW_LOG_DIR / "stage_c_results.json"
DEFAULT_APPROVAL_URL = "http://127.0.0.1:8050"
DEFAULT_OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
DEFAULT_TOKEN_PATH = REPO_ROOT / "approval_service" / "data" / ".session_token"
NA_PRIOR_RECORD = "n/a (recorded before this change)"

_SCENARIO_ALIASES: dict[str, str] = {
    "bad_deploy": "bad_deploy_5xx",
}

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


def resolve_registry_correct_fix(scenario: str) -> str | None:
    """Look up `correct_fix.action` from faultinjector.registry (post-hoc scoring only)."""
    canonical = _SCENARIO_ALIASES.get(scenario, scenario)
    if canonical not in FAULTS:
        return None
    return get_fault(canonical).correct_fix.action


def query_ollama_gpu_placement(
    ollama_url: str = DEFAULT_OLLAMA_URL,
    model_name: str = "qwen2.5:3b",
    *,
    client: httpx.Client | None = None,
) -> str | None:
    """Query Ollama /api/ps (HTTP equivalent of `ollama ps`) for GPU/CPU VRAM placement."""
    url = f"{ollama_url.rstrip('/')}/api/ps"
    try:
        if client is not None:
            resp = client.get(url, timeout=3.0)
        else:
            resp = httpx.get(url, timeout=3.0)
        if resp.status_code != 200:
            return None
        payload = resp.json()
    except (httpx.RequestError, ValueError, TypeError):
        return None

    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return None
    for entry in models:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or entry.get("model") or "")
        if name != model_name and not name.startswith(f"{model_name}:"):
            continue
        size = entry.get("size")
        size_vram = entry.get("size_vram")
        if isinstance(size, (int, float)) and size > 0 and isinstance(size_vram, (int, float)):
            gpu_pct = max(0, min(100, round(100.0 * float(size_vram) / float(size))))
            if gpu_pct >= 100:
                return "100% GPU"
            if gpu_pct <= 0:
                return "100% CPU"
            return f"{gpu_pct}% GPU / {100 - gpu_pct}% CPU"
    return "unloaded"


def _load_episodes(episodes_path: Path) -> list[dict[str, Any]]:
    if not episodes_path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in episodes_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            rows.append(json.loads(s))
    return rows


def _load_raw_llm_attempt(
    *,
    raw_log_dir: Path,
    case_id: str | None = None,
    approval_incident_id: str | None = None,
) -> dict[str, Any]:
    """Load the latest Ollama attempt record matching a live_monitor case or approval ID."""
    resolved_case = case_id
    if not resolved_case and approval_incident_id:
        m = re.match(r"inc_(live_\d{8}T\d{6}Z)_", approval_incident_id)
        if m:
            resolved_case = m.group(1)
    if not resolved_case:
        return {}
    raw_path = raw_log_dir / f"monitor_{resolved_case}.jsonl"
    if not raw_path.exists():
        return {}
    lines = [ln.strip() for ln in raw_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return {}
    try:
        return json.loads(lines[-1])
    except json.JSONDecodeError:
        return {}


def _compute_posthoc_fields(
    *,
    scenario: str,
    category: str | None,
    proposed_action: str | None,
    matched_ep: dict[str, Any] | None,
    raw_attempt: dict[str, Any],
    gpu_placement: str | None,
    is_backfill: bool = False,
) -> dict[str, Any]:
    pb_enum = get_playbook_action(category) if category else None
    playbook_action = pb_enum.value if pb_enum is not None else None
    registry_fix = resolve_registry_correct_fix(scenario)

    llm_matches: bool | None = None
    pb_matches: bool | None = None
    if registry_fix is not None:
        llm_matches = proposed_action == registry_fix
        pb_matches = playbook_action == registry_fix

    ep = matched_ep or {}
    load_ms = ep.get("load_duration_ms") if ep.get("load_duration_ms") is not None else raw_attempt.get("load_duration_ms")
    prompt_eval_ms = (
        ep.get("prompt_eval_duration_ms")
        if ep.get("prompt_eval_duration_ms") is not None
        else raw_attempt.get("prompt_eval_duration_ms")
    )
    eval_ms = ep.get("eval_duration_ms") if ep.get("eval_duration_ms") is not None else raw_attempt.get("eval_duration_ms")
    eval_tps = (
        ep.get("eval_tokens_per_sec")
        if ep.get("eval_tokens_per_sec") is not None
        else raw_attempt.get("eval_tokens_per_sec")
    )
    resolved_gpu = ep.get("gpu_placement") if ep.get("gpu_placement") is not None else gpu_placement

    if is_backfill:
        load_ms = NA_PRIOR_RECORD if load_ms is None else load_ms
        prompt_eval_ms = NA_PRIOR_RECORD if prompt_eval_ms is None else prompt_eval_ms
        eval_ms = NA_PRIOR_RECORD if eval_ms is None else eval_ms
        eval_tps = NA_PRIOR_RECORD if eval_tps is None else eval_tps
        resolved_gpu = NA_PRIOR_RECORD if resolved_gpu is None else resolved_gpu

    return {
        "playbook_action": playbook_action,
        "registry_correct_fix": registry_fix,
        "llm_action_matches_fix": llm_matches,
        "playbook_matches_fix": pb_matches,
        "load_duration_ms": load_ms,
        "prompt_eval_duration_ms": prompt_eval_ms,
        "eval_duration_ms": eval_ms,
        "eval_tokens_per_sec": eval_tps,
        "gpu_placement": resolved_gpu,
    }


def record_run(
    *,
    run_label: str,
    scenario: str,
    run_kind: str,
    episodes_path: Path = DEFAULT_EPISODES_PATH,
    raw_log_dir: Path = DEFAULT_RAW_LOG_DIR,
    results_path: Path = DEFAULT_RESULTS_PATH,
    approval_url: str = DEFAULT_APPROVAL_URL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    model_name: str = "qwen2.5:3b",
    injected_at: str | None = None,
    approval_incident_id: str | None = None,
    notes: str = "",
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Capture and persist one Stage C run record with timing, playbook check, and verification."""
    fi = read_faultinjector_status() if injected_at is None else {}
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
        inc_url = f"{approval_url.rstrip('/')}/api/incidents/{inc_id}"
        resp = http_client.get(inc_url, timeout=10.0) if http_client else httpx.get(inc_url, timeout=10.0)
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
    category = diag.get("root_cause_category") or (matched_ep.get("category") if matched_ep else None)
    proposed_action = (
        proposed.get("action") if proposed else (matched_ep.get("proposed_action") if matched_ep else None)
    )

    raw_attempt = _load_raw_llm_attempt(
        raw_log_dir=raw_log_dir,
        case_id=matched_ep.get("case_id") if matched_ep else None,
        approval_incident_id=inc_id,
    )
    gpu_ps = (
        matched_ep.get("gpu_placement")
        if matched_ep and matched_ep.get("gpu_placement") is not None
        else query_ollama_gpu_placement(ollama_url, model_name, client=http_client)
    )
    posthoc = _compute_posthoc_fields(
        scenario=scenario,
        category=category,
        proposed_action=proposed_action,
        matched_ep=matched_ep,
        raw_attempt=raw_attempt,
        gpu_placement=gpu_ps,
        is_backfill=False,
    )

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
        "category": category,
        "service": diag.get("affected_service") or (matched_ep.get("affected_service") if matched_ep else None),
        "proposed_action": proposed_action,
        **posthoc,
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


def backfill_existing_records(
    *,
    results_path: Path = DEFAULT_RESULTS_PATH,
    episodes_path: Path = DEFAULT_EPISODES_PATH,
    raw_log_dir: Path = DEFAULT_RAW_LOG_DIR,
) -> list[dict[str, Any]]:
    """Recompute playbook/registry/Ollama fields on stored records using local logs only."""
    if not results_path.exists():
        return []
    rows = json.loads(results_path.read_text(encoding="utf-8"))
    episodes = _load_episodes(episodes_path)
    ep_by_id = {
        e["approval_incident_id"]: e
        for e in episodes
        if e.get("event") == "incident_submitted" and e.get("approval_incident_id")
    }

    updated: list[dict[str, Any]] = []
    for row in rows:
        inc_id = row.get("approval_incident_id")
        ep = ep_by_id.get(inc_id) if inc_id else None
        raw_attempt = _load_raw_llm_attempt(
            raw_log_dir=raw_log_dir,
            case_id=ep.get("case_id") if ep else None,
            approval_incident_id=inc_id,
        )
        posthoc = _compute_posthoc_fields(
            scenario=str(row.get("scenario", "")),
            category=row.get("category"),
            proposed_action=row.get("proposed_action"),
            matched_ep=ep,
            raw_attempt=raw_attempt,
            gpu_placement=row.get("gpu_placement"),
            is_backfill=True,
        )
        merged = dict(row)
        merged.update(posthoc)
        updated.append(merged)

    results_path.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    return updated


def submit_manual_proposal(
    *,
    service: str,
    action: str,
    category: str = "resource_memory",
    approval_url: str = DEFAULT_APPROVAL_URL,
    token_path: Path = DEFAULT_TOKEN_PATH,
    token: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Submit a manual Diagnosis proposal to approval_service for UI verification comparison."""
    tok = (token or os.getenv("APPROVAL_SESSION_TOKEN") or "").strip()
    if not tok:
        if not token_path.exists():
            raise RuntimeError(f"Session token not found at {token_path}; start approval_service first.")
        tok = token_path.read_text(encoding="utf-8").strip()

    now_iso = datetime.now(timezone.utc).isoformat()
    diag = {
        "incident_id": f"manual_{service}_{action}",
        "affected_service": service,
        "root_cause_category": category,
        "summary": f"Manual comparison proposal: {action} on {service}.",
        "confidence": 0.85,
        "evidence": [{"finding_id": "manual_obs", "summary": f"Operator comparison on {service}"}],
        "proposed_action": {
            "action": action,
            "target_service": service,
            "parameters": {},
            "risk_level": "medium",
            "rationale": f"Manual comparison test for {action} on {service}.",
        },
        "needs_human_review": False,
        "diagnosed_at": now_iso,
    }
    url = f"{approval_url.rstrip('/')}/api/incidents"
    headers = {"X-Session-Token": tok}
    body = {"diagnosis": diag, "actor": "human:manual_compare"}
    resp = (
        http_client.post(url, headers=headers, json=body, timeout=10.0)
        if http_client
        else httpx.post(url, headers=headers, json=body, timeout=10.0)
    )
    resp.raise_for_status()
    return resp.json()


def print_table(results_path: Path = DEFAULT_RESULTS_PATH) -> None:
    if not results_path.exists():
        print("No Stage C results recorded yet.")
        return
    rows = json.loads(results_path.read_text(encoding="utf-8"))
    for r in rows:
        print(
            f"{r.get('run_label', ''):18s} | {r.get('scenario', ''):18s} | "
            f"ttd={r.get('time_to_detect_s')}s | diag={r.get('time_to_diagnosis_s')}s "
            f"(llm={r.get('llm_seconds')}s, load={r.get('load_duration_ms')}ms, "
            f"pe={r.get('prompt_eval_duration_ms')}ms, ev={r.get('eval_duration_ms')}ms, "
            f"tps={r.get('eval_tokens_per_sec')}, gpu={r.get('gpu_placement')}) | "
            f"{r.get('category')}/{r.get('service')} | "
            f"llm={r.get('proposed_action')} pb={r.get('playbook_action')} fix={r.get('registry_correct_fix')} "
            f"(llm_ok={r.get('llm_action_matches_fix')} pb_ok={r.get('playbook_matches_fix')}) | "
            f"conf={r.get('confidence')} rule={r.get('rule_evidence_score')} fb={r.get('fallback_used')} | "
            f"status={r.get('approval_status')} ver={r.get('verification_outcome')}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage C run recorder, backfill, and table printer")
    sub = parser.add_subparsers(dest="cmd", required=True)

    rec = sub.add_parser("record", help="Record a Stage C run from faultinjector status + episodes + approval API")
    rec.add_argument("--label", required=True, help="Unique run label (e.g. db_pool_exhaustion_run1)")
    rec.add_argument("--scenario", required=True, help="Fault/healthy/benign name")
    rec.add_argument("--kind", default="fault_run1", help="fault_run1 | fault_run2 | healthy | benign | manual_compare")
    rec.add_argument("--injected-at", default=None, help="Explicit ISO timestamp override if already reset")
    rec.add_argument("--incident-id", default=None, help="Explicit approval_incident_id override")
    rec.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL)
    rec.add_argument("--model", default="qwen2.5:3b")
    rec.add_argument("--notes", default="")

    bf = sub.add_parser("backfill", help="Recompute playbook/registry/Ollama fields on stored stage_c_results.json")
    bf.add_argument("--results-path", type=Path, default=DEFAULT_RESULTS_PATH)
    bf.add_argument("--episodes-path", type=Path, default=DEFAULT_EPISODES_PATH)
    bf.add_argument("--raw-log-dir", type=Path, default=DEFAULT_RAW_LOG_DIR)

    tbl = sub.add_parser("table", help="Print recorded Stage C runs")
    tbl.add_argument("--results-path", type=Path, default=DEFAULT_RESULTS_PATH)

    man = sub.add_parser("submit-manual", help="Submit manual proposal to Approval UI for comparison")
    man.add_argument("--service", required=True)
    man.add_argument("--action", required=True)
    man.add_argument("--category", default="resource_memory")
    man.add_argument("--approval-url", default=DEFAULT_APPROVAL_URL)

    ben = sub.add_parser("benign-event", help="Run benign scenario into evaluation/results/raw/stagec_benign")
    ben.add_argument("--scenario", choices=["benign_restart", "benign_version_bump"], required=True)
    ben.add_argument("--quiet-seconds", type=int, default=30)
    ben.add_argument("--fault-seconds", type=int, default=90)

    args = parser.parse_args(argv)

    if args.cmd == "record":
        out = record_run(
            run_label=args.label,
            scenario=args.scenario,
            run_kind=args.kind,
            injected_at=args.injected_at,
            approval_incident_id=args.incident_id,
            ollama_url=args.ollama_url,
            model_name=args.model,
            notes=args.notes,
        )
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "backfill":
        rows = backfill_existing_records(
            results_path=args.results_path,
            episodes_path=args.episodes_path,
            raw_log_dir=args.raw_log_dir,
        )
        print(f"Backfilled {len(rows)} record(s).")
        return 0
    if args.cmd == "table":
        print_table(results_path=args.results_path)
        return 0
    if args.cmd == "submit-manual":
        created = submit_manual_proposal(
            service=args.service,
            action=args.action,
            category=args.category,
            approval_url=args.approval_url,
        )
        print(f"Submitted {created['id']} ({args.action} on {args.service})")
        return 0
    if args.cmd == "benign-event":
        from scripts.capture_case import capture_case

        out_dir = DEFAULT_RAW_LOG_DIR / "stagec_benign"
        timings = DEFAULT_RAW_LOG_DIR / "stagec_benign_timings.json"
        capture_case(
            scenario=args.scenario,
            case_id=f"stagec_{args.scenario}",
            quiet_seconds=args.quiet_seconds,
            fault_seconds=args.fault_seconds,
            cases_dir=out_dir,
            timings_path=timings,
        )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
