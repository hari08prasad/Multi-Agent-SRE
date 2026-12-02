"""Command-line interface for the Agentic SRE fault injector."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from faultinjector.engine import FaultInjector


def _format_duration(seconds: int) -> str:
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins}m {secs}s"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m faultinjector",
        description="Inject repeatable faults into the Agentic SRE demo shop.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list", help="List all 6 available faults.")

    inject_parser = subparsers.add_parser(
        "inject", help="Inject a fault and write its ground-truth file."
    )
    inject_parser.add_argument("fault_name", help="Name of the fault to inject.")
    inject_parser.add_argument(
        "--no-build",
        action="store_true",
        help="Skip rebuilding the target service image (use existing cached image).",
    )

    subparsers.add_parser("status", help="Show the currently active fault and duration.")

    reset_parser = subparsers.add_parser(
        "reset", help="Restore healthy baseline v1 services and wait until healthy."
    )
    reset_parser.add_argument(
        "--timeout",
        type=int,
        default=60,
        help="Max seconds to wait for services to become healthy (max 60).",
    )
    return parser


def main(argv: Sequence[str] | None = None, injector: FaultInjector | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    engine = injector or FaultInjector()

    try:
        if args.command == "list":
            for spec in engine.available_faults():
                print(f"{spec.name:<20} {spec.description}")
            return 0

        if args.command == "inject":
            record, gt_path = engine.inject(args.fault_name, skip_build=args.no_build)
            print(f"Injected fault: {record.fault_name}")
            print(f"Run ID:         {record.run_id}")
            print(f"Affected svc:   {record.affected_service}")
            print(f"Ground truth:   {gt_path}")
            print("Expected symptoms:")
            for symptom in record.expected_symptoms:
                print(f"  - {symptom}")
            return 0

        if args.command == "status":
            info = engine.status()
            if not info["active"]:
                print(info["message"])
                return 0
            elapsed = _format_duration(info["elapsed_seconds"])
            print(f"Active fault:   {info['fault_name']}")
            print(f"Run ID:         {info['run_id']}")
            print(f"Affected svc:   {info['affected_service']}")
            print(f"Injected at:    {info['injected_at']}")
            print(f"Active for:     {elapsed} ({info['elapsed_seconds']}s)")
            print(f"Ground truth:   {info['ground_truth_file']}")
            return 0

        if args.command == "reset":
            print("Restoring healthy v1 baseline and waiting for services...")
            result = engine.reset(timeout_seconds=args.timeout)
            print(f"Baseline restored at {result['reset_at']}")
            for svc, state in result["services"].items():
                print(f"  - {svc}: {state}")
            if result["ground_truth_file"]:
                print(f"Updated ground truth reset_at: {result['ground_truth_file']}")
            return 0

    except (ValueError, RuntimeError, TimeoutError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 1
