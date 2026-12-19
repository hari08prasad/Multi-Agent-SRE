"""CLI entrypoint for Agentic SRE (list, detect, and investigate commands)."""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from agentic_sre.agents.detector import detect_incident
from agentic_sre.config import DEFAULT_LIVE_WINDOW_MINUTES, DEFAULT_SETTINGS, get_backend_mode
from agentic_sre.graph import run_investigation
from agentic_sre.llm.base import get_llm_client
from agentic_sre.models import InvestigationMode
from agentic_sre.tools.live_backend import create_backend

_VALID_AGENTS = frozenset({"metrics", "logs", "changes"})


def _discover_case_ids(cases_dir: Path) -> list[str]:
    """List opaque case directory names without reading manifest.json."""
    if not cases_dir.is_dir():
        return []
    return sorted(p.name for p in cases_dir.iterdir() if p.is_dir())


def _parse_agents_arg(raw_agents: str | None) -> tuple[str, ...]:
    """Parse `--agents metrics,logs,changes` into a validated tuple of agent names."""
    if raw_agents is None:
        return DEFAULT_SETTINGS.enabled_agents
    stripped = raw_agents.strip()
    if not stripped or stripped.lower() == "none":
        return ()
    chosen: list[str] = []
    for part in stripped.split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name not in _VALID_AGENTS:
            valid = ", ".join(sorted(_VALID_AGENTS))
            raise ValueError(f"Unknown agent '{name}'. Choose from: {valid}")
        if name not in chosen:
            chosen.append(name)
    return tuple(chosen)


def _print_table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    widths = [
        max(len(headers[col]), max((len(r[col]) for r in rows), default=0))
        for col in range(len(headers))
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print(fmt.format(*("-" * w for w in widths)))
    for row in rows:
        print(fmt.format(*row))


def _run_list(args: argparse.Namespace) -> int:
    cases_dir = Path(args.cases_dir)
    case_ids = _discover_case_ids(cases_dir)
    if not case_ids:
        print(f"No cases found in {cases_dir}", file=sys.stderr)
        return 1
    for cid in case_ids:
        print(cid)
    return 0


def _parse_optional_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _run_detect(args: argparse.Namespace) -> int:
    try:
        backend_mode = get_backend_mode(args.backend)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if backend_mode == "live":
        backend = create_backend(
            "live",
            prometheus_url=args.prometheus_url,
            loki_url=args.loki_url,
            start=_parse_optional_iso(args.start),
            end=_parse_optional_iso(args.end),
            window_minutes=args.window_minutes,
        )
        start, end = backend.get_time_range()
        incident = detect_incident(backend, start, end, config=DEFAULT_SETTINGS.detector, case_id="live")
        if incident is None:
            rows = [("live", "no", "-", "-", "-", "-")]
        else:
            ranked_str = ", ".join(
                f"{item.service.value} ({item.score:.2f} @ {item.onset_at.strftime('%H:%M:%S')})"
                for item in incident.suspect_scores
            )
            rows = [
                (
                    "live",
                    "yes",
                    ", ".join(incident.trigger_signals),
                    ranked_str,
                    ", ".join(svc.value for svc in incident.suspected_services),
                    incident.detected_at.isoformat(),
                )
            ]
        _print_table(
            (
                "case_id",
                "incident",
                "trigger_signals",
                "ranked_suspects",
                "suspected_services",
                "detected_at",
            ),
            rows,
        )
        return 0

    cases_dir = Path(args.cases_dir)
    if args.all:
        case_ids = _discover_case_ids(cases_dir)
    elif args.case:
        case_ids = [args.case]
    else:
        print("Specify --case <id> or --all", file=sys.stderr)
        return 1

    if not case_ids:
        print(f"No cases found in {cases_dir}", file=sys.stderr)
        return 1

    rows: list[tuple[str, ...]] = []
    for cid in case_ids:
        case_path = cases_dir / cid
        if not case_path.is_dir():
            print(f"Unknown case '{cid}' in {cases_dir}", file=sys.stderr)
            return 1
        backend = create_backend("fake", case_dir=case_path)
        start, end = backend.get_time_range()
        incident = detect_incident(backend, start, end, config=DEFAULT_SETTINGS.detector, case_id=cid)
        if incident is None:
            rows.append((cid, "no", "-", "-", "-", "-"))
        else:
            ranked_str = ", ".join(
                f"{item.service.value} ({item.score:.2f} @ {item.onset_at.strftime('%H:%M:%S')})"
                for item in incident.suspect_scores
            )
            rows.append(
                (
                    cid,
                    "yes",
                    ", ".join(incident.trigger_signals),
                    ranked_str,
                    ", ".join(svc.value for svc in incident.suspected_services),
                    incident.detected_at.isoformat(),
                )
            )

    _print_table(
        (
            "case_id",
            "incident",
            "trigger_signals",
            "ranked_suspects",
            "suspected_services",
            "detected_at",
        ),
        rows,
    )
    return 0


def _run_investigate(args: argparse.Namespace) -> int:
    try:
        backend_mode = get_backend_mode(args.backend)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    cases_dir = Path(args.cases_dir)
    try:
        enabled_agents = _parse_agents_arg(args.agents)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        llm_client = get_llm_client(provider=args.llm, model=args.model)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    batch_run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"

    if backend_mode == "live":
        live_case_id = args.case or "live"
        live_backend = create_backend(
            "live",
            prometheus_url=args.prometheus_url,
            loki_url=args.loki_url,
            start=_parse_optional_iso(args.start),
            end=_parse_optional_iso(args.end),
            window_minutes=args.window_minutes,
        )
        t0 = time.perf_counter()
        result = run_investigation(
            backend=live_backend,
            case_id=live_case_id,
            enabled_agents=enabled_agents,
            mode=args.mode,
            llm_client=llm_client,
            run_id=batch_run_id,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        incident = result["incident"]
        diagnosis = result["diagnosis"]
        traces = result.get("traces", [])
        attempts = result.get("llm_attempts", [])

        if args.json:
            payload = {
                "case_id": live_case_id,
                "backend": "live",
                "mode": args.mode,
                "enabled_agents": list(enabled_agents),
                "incident": incident.model_dump(mode="json") if incident else None,
                "findings_count": len(result["findings"]),
                "diagnosis": diagnosis.model_dump(mode="json") if diagnosis else None,
                "llm_attempts": attempts,
                "traces": [t.model_dump(mode="json") for t in traces] if args.verbose else [],
                "processing_ms": round(elapsed_ms, 2),
            }
            print(json.dumps(payload, indent=2))
            return 0

        if incident is None or diagnosis is None:
            print(f"Live window ({live_case_id}): no incident detected (healthy baseline) [{elapsed_ms:.1f} ms].")
        else:
            action_str = (
                f"{diagnosis.proposed_action.action.value}({diagnosis.proposed_action.target_service.value})"
                if diagnosis.proposed_action
                else "none"
            )
            rule_score_str = (
                f"{diagnosis.rule_evidence_score:.2f}"
                if diagnosis.rule_evidence_score is not None
                else "n/a"
            )
            print(f"Case:               {live_case_id} (live)")
            print(f"Mode:               {args.mode}")
            print(f"Incident ID:        {incident.id}")
            print(f"Category:           {diagnosis.root_cause_category.value}")
            print(f"Affected service:   {diagnosis.affected_service.value}")
            print(f"Proposed action:    {action_str}")
            print(f"Confidence:         {diagnosis.confidence:.2f} (rule cross-check: {rule_score_str})")
            print(f"Needs human review: {diagnosis.needs_human_review}")
            print(f"Summary:            {diagnosis.summary}")
            print(f"Evidence ({len(diagnosis.evidence)}):")
            for ev in diagnosis.evidence:
                print(f"  - [{ev.finding_id}] {ev.summary}")
            print(f"Processing time:    {elapsed_ms:.1f} ms")
        if args.verbose:
            print("Step traces:")
            for tr in traces:
                print(
                    f"  - [{tr.step}] ({tr.duration_ms:.2f} ms) in={tr.input_summary} -> out={tr.output_summary}"
                )
        return 0

    if args.all:
        case_ids = _discover_case_ids(cases_dir)
    elif args.case:
        case_ids = [args.case]
    else:
        print("Specify --case <id> or --all", file=sys.stderr)
        return 1

    if not case_ids:
        print(f"No cases found in {cases_dir}", file=sys.stderr)
        return 1

    if args.case and not args.all:
        case_path = cases_dir / args.case
        if not case_path.is_dir():
            print(f"Unknown case '{args.case}' in {cases_dir}", file=sys.stderr)
            return 1

        t0 = time.perf_counter()
        result = run_investigation(
            backend=create_backend("fake", case_dir=case_path),
            case_id=args.case,
            enabled_agents=enabled_agents,
            mode=args.mode,
            llm_client=llm_client,
            run_id=batch_run_id,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        incident = result["incident"]
        diagnosis = result["diagnosis"]
        traces = result.get("traces", [])
        attempts = result.get("llm_attempts", [])

        if args.json:
            payload = {
                "case_id": args.case,
                "mode": args.mode,
                "enabled_agents": list(enabled_agents),
                "incident": incident.model_dump(mode="json") if incident else None,
                "findings_count": len(result["findings"]),
                "diagnosis": diagnosis.model_dump(mode="json") if diagnosis else None,
                "llm_attempts": attempts,
                "traces": [t.model_dump(mode="json") for t in traces] if args.verbose else [],
                "processing_ms": round(elapsed_ms, 2),
            }
            print(json.dumps(payload, indent=2))
            return 0

        if incident is None or diagnosis is None:
            print(f"Case {args.case}: no incident detected (healthy baseline) [{elapsed_ms:.1f} ms].")
        else:
            action_str = (
                f"{diagnosis.proposed_action.action.value}({diagnosis.proposed_action.target_service.value})"
                if diagnosis.proposed_action
                else "none"
            )
            rule_score_str = (
                f"{diagnosis.rule_evidence_score:.2f}"
                if diagnosis.rule_evidence_score is not None
                else "n/a"
            )
            print(f"Case:               {args.case}")
            print(f"Mode:               {args.mode}")
            print(f"Incident ID:        {incident.id}")
            print(f"Category:           {diagnosis.root_cause_category.value}")
            print(f"Affected service:   {diagnosis.affected_service.value}")
            print(f"Proposed action:    {action_str}")
            print(f"Confidence:         {diagnosis.confidence:.2f} (rule cross-check: {rule_score_str})")
            print(f"Needs human review: {diagnosis.needs_human_review}")
            print(f"Summary:            {diagnosis.summary}")
            print(f"Evidence ({len(diagnosis.evidence)}):")
            for ev in diagnosis.evidence:
                print(f"  - [{ev.finding_id}] {ev.summary}")
            print(f"Processing time:    {elapsed_ms:.1f} ms")

        if args.verbose:
            print("Step traces:")
            for tr in traces:
                print(
                    f"  - [{tr.step}] ({tr.duration_ms:.2f} ms) in={tr.input_summary} -> out={tr.output_summary}"
                )
        return 0

    rows: list[tuple[str, ...]] = []
    for cid in case_ids:
        case_path = cases_dir / cid
        if not case_path.is_dir():
            print(f"Unknown case '{cid}' in {cases_dir}", file=sys.stderr)
            return 1
        t0 = time.perf_counter()
        result = run_investigation(
            backend=create_backend("fake", case_dir=case_path),
            case_id=cid,
            enabled_agents=enabled_agents,
            mode=args.mode,
            llm_client=llm_client,
            run_id=batch_run_id,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        incident = result["incident"]
        diagnosis = result["diagnosis"]

        if incident is None or diagnosis is None:
            rows.append((cid, "no", "-", "-", "-", "-", "-", f"{elapsed_ms:.1f} ms"))
        else:
            action_str = (
                f"{diagnosis.proposed_action.action.value}({diagnosis.proposed_action.target_service.value})"
                if diagnosis.proposed_action
                else "none"
            )
            rows.append(
                (
                    cid,
                    "yes",
                    diagnosis.root_cause_category.value,
                    diagnosis.affected_service.value,
                    action_str,
                    f"{diagnosis.confidence:.2f}",
                    str(diagnosis.needs_human_review).lower(),
                    f"{elapsed_ms:.1f} ms",
                )
            )
        if args.verbose:
            print(f"Traces for {cid}:", file=sys.stderr)
            for tr in result.get("traces", []):
                print(
                    f"  [{tr.step}] ({tr.duration_ms:.2f} ms) {tr.input_summary} -> {tr.output_summary}",
                    file=sys.stderr,
                )

    _print_table(
        (
            "case_id",
            "incident",
            "category",
            "affected_service",
            "proposed_action",
            "confidence",
            "needs_human_review",
            "time",
        ),
        rows,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentic_sre", description="Agentic SRE CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="List opaque case IDs")
    list_parser.add_argument(
        "--cases-dir",
        default=str(DEFAULT_SETTINGS.cases_dir),
        help="Path to cases directory",
    )

    detect_parser = subparsers.add_parser("detect", help="Run rule-based detector on recorded or live telemetry")
    detect_parser.add_argument("--case", help="Opaque case id (e.g., case_a1)")
    detect_parser.add_argument("--all", action="store_true", help="Scan all recorded cases")
    detect_parser.add_argument(
        "--cases-dir",
        default=str(DEFAULT_SETTINGS.cases_dir),
        help="Path to cases directory",
    )
    detect_parser.add_argument(
        "--backend",
        choices=["fake", "live"],
        default=None,
        help="Observability backend override: fake or live (defaults to BACKEND env var)",
    )
    detect_parser.add_argument("--prometheus-url", default=None, help="Prometheus base URL (live backend)")
    detect_parser.add_argument("--loki-url", default=None, help="Loki base URL (live backend)")
    detect_parser.add_argument("--window-minutes", type=int, default=DEFAULT_LIVE_WINDOW_MINUTES, help="Live trailing window length in minutes")
    detect_parser.add_argument("--start", default=None, help="Explicit ISO-8601 UTC window start (live backend)")
    detect_parser.add_argument("--end", default=None, help="Explicit ISO-8601 UTC window end (live backend)")

    inv_parser = subparsers.add_parser(
        "investigate", help="Run the LangGraph investigation pipeline"
    )
    inv_parser.add_argument("--case", help="Opaque case id (e.g., case_a1)")
    inv_parser.add_argument("--all", action="store_true", help="Investigate all recorded cases")
    inv_parser.add_argument("--json", action="store_true", help="Output JSON for a single case")
    inv_parser.add_argument("--verbose", action="store_true", help="Print per-step execution trace")
    inv_parser.add_argument(
        "--mode",
        choices=[m.value for m in InvestigationMode],
        default=InvestigationMode.MULTI.value,
        help="Investigation mode: multi (default), single, or threshold",
    )
    inv_parser.add_argument(
        "--agents",
        default=None,
        help="Comma-separated enabled agents (metrics,logs,changes)",
    )
    inv_parser.add_argument(
        "--llm",
        choices=["mock", "ollama"],
        default=None,
        help="LLM provider override: mock or ollama (defaults to LLM_PROVIDER env var)",
    )
    inv_parser.add_argument(
        "--model",
        default=None,
        help="Local Ollama model name override (defaults to OLLAMA_MODEL env var)",
    )
    inv_parser.add_argument(
        "--cases-dir",
        default=str(DEFAULT_SETTINGS.cases_dir),
        help="Path to cases directory",
    )
    inv_parser.add_argument(
        "--backend",
        choices=["fake", "live"],
        default=None,
        help="Observability backend override: fake or live (defaults to BACKEND env var)",
    )
    inv_parser.add_argument("--prometheus-url", default=None, help="Prometheus base URL (live backend)")
    inv_parser.add_argument("--loki-url", default=None, help="Loki base URL (live backend)")
    inv_parser.add_argument("--window-minutes", type=int, default=DEFAULT_LIVE_WINDOW_MINUTES, help="Live trailing window length in minutes")
    inv_parser.add_argument("--start", default=None, help="Explicit ISO-8601 UTC window start (live backend)")
    inv_parser.add_argument("--end", default=None, help="Explicit ISO-8601 UTC window end (live backend)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "list":
        return _run_list(args)
    if args.command == "detect":
        return _run_detect(args)
    if args.command == "investigate":
        return _run_investigate(args)
    return 1
