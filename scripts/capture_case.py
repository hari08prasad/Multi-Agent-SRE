"""Read-only live Docker capture script for recording real shop incidents.

Lives OUTSIDE `agentic_sre/` so the agent package never imports docker or subprocess.
Uses ONLY:
  - each service's HTTP /metrics endpoint every 15 seconds
  - `docker inspect` (restart count, memory limit, image/version, env, start time)
  - `docker logs` (keeps all WARNING/ERROR lines, samples INFO lines per 15s bucket)
  - `docker stats --no-stream` (memory fallback when /metrics is unavailable)

Writes `metrics.json`, `logs.jsonl`, and `changes.json` into
`agentic_sre/data/cases_real/<opaque_id>/`, and records the scenario mapping in
`agentic_sre/data/manifest_real.json`.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_CASES_DIR = REPO_ROOT / "agentic_sre" / "data" / "cases_real"
REAL_MANIFEST_PATH = REPO_ROOT / "agentic_sre" / "data" / "manifest_real.json"

SERVICES = ("frontend", "inventory", "payments", "checkout", "loadgen")
METRICS_URLS: dict[str, str] = {
    "frontend": "http://localhost:8000/metrics",
    "inventory": "http://localhost:8001/metrics",
    "payments": "http://localhost:8002/metrics",
    "checkout": "http://localhost:8003/metrics",
}
HEALTH_URLS: dict[str, str] = {
    "frontend": "http://localhost:8000/health",
    "inventory": "http://localhost:8001/health",
    "payments": "http://localhost:8002/health",
    "checkout": "http://localhost:8003/health",
}
CONTAINER_NAMES: dict[str, str] = {svc: f"shop-{svc}" for svc in SERVICES}
DEFAULT_MEM_LIMITS: dict[str, int] = {
    "frontend": 256 * 1024 * 1024,
    "inventory": 256 * 1024 * 1024,
    "payments": 256 * 1024 * 1024,
    "checkout": 256 * 1024 * 1024,
    "loadgen": 128 * 1024 * 1024,
}

# Cause words banned from captured case data (same patterns as Phase 3 tests).
BANNED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"leak", re.IGNORECASE),
    re.compile(r"inject", re.IGNORECASE),
    re.compile(r"\bfault\b", re.IGNORECASE),
    re.compile(r"simulat", re.IGNORECASE),
    re.compile(r"chaos", re.IGNORECASE),
    re.compile(r"exhaust", re.IGNORECASE),
)


def redact_cause_words(text: str, removed: list[str]) -> str:
    """Replace any accidental cause word in captured text and log what was removed."""
    cleaned = text
    for pat in BANNED_PATTERNS:
        for match in pat.finditer(cleaned):
            removed.append(match.group(0))
        cleaned = pat.sub("[redacted]", cleaned)
    return cleaned


def _redact_obj(obj: Any, removed: list[str]) -> Any:
    if isinstance(obj, str):
        return redact_cause_words(obj, removed)
    if isinstance(obj, list):
        return [_redact_obj(x, removed) for x in obj]
    if isinstance(obj, dict):
        return {redact_cause_words(str(k), removed): _redact_obj(v, removed) for k, v in obj.items()}
    return obj


def _run_cmd(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        check=False,
    )


def verify_baseline_healthy() -> None:
    """Confirm all 4 HTTP services return /health 200 and containers are running."""
    for svc, url in HEALTH_URLS.items():
        resp = httpx.get(url, timeout=3.0)
        if resp.status_code != 200:
            raise RuntimeError(f"{svc} /health returned {resp.status_code}: {resp.text}")
    ps = _run_cmd(["docker", "compose", "ps", "--services", "--status", "running"], timeout=15)
    running = {line.strip() for line in ps.stdout.splitlines() if line.strip()}
    for required in ("postgres", "loadgen", "frontend", "inventory", "payments", "checkout"):
        if required not in running:
            raise RuntimeError(f"Service '{required}' is not running (running={sorted(running)})")


def _parse_size_to_bytes(raw: str) -> float:
    """Convert Docker stats size like '64.5MiB' or '1.2GiB' into bytes."""
    m = re.match(r"^\s*([0-9.]+)\s*([a-zA-Z]+)\s*$", raw.strip())
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).lower()
    factors = {
        "b": 1,
        "kb": 1000,
        "kib": 1024,
        "mb": 1000**2,
        "mib": 1024**2,
        "gb": 1000**3,
        "gib": 1024**3,
    }
    return val * factors.get(unit, 1)


def docker_stats_memory() -> dict[str, float]:
    """Read current memory usage in bytes via `docker stats --no-stream`."""
    res = _run_cmd(
        ["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"],
        timeout=15,
    )
    out: dict[str, float] = {}
    if res.returncode != 0:
        return out
    for line in res.stdout.splitlines():
        if "\t" not in line:
            continue
        name, mem_part = line.split("\t", 1)
        used = mem_part.split("/", 1)[0].strip()
        svc = name.removeprefix("shop-")
        out[svc] = _parse_size_to_bytes(used)
    return out


def docker_inspect_services() -> dict[str, dict[str, Any]]:
    """Inspect all 5 shop containers in one read-only call."""
    names = [CONTAINER_NAMES[svc] for svc in SERVICES]
    res = _run_cmd(["docker", "inspect", *names], timeout=15)
    if res.returncode != 0:
        return {}
    try:
        items = json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}

    parsed: dict[str, dict[str, Any]] = {}
    for item in items:
        cname = str(item.get("Name", "")).lstrip("/")
        svc = cname.removeprefix("shop-")
        env_map: dict[str, str] = {}
        for entry in item.get("Config", {}).get("Env", []) or []:
            if "=" in entry:
                k, v = entry.split("=", 1)
                env_map[k] = v
        mem_limit = int(item.get("HostConfig", {}).get("Memory") or 0)
        if mem_limit <= 0:
            mem_limit = DEFAULT_MEM_LIMITS.get(svc, 256 * 1024 * 1024)
        parsed[svc] = {
            "restart_count": int(item.get("RestartCount", 0)),
            "memory_limit_bytes": mem_limit,
            "image": str(item.get("Config", {}).get("Image", "")),
            "started_at": str(item.get("State", {}).get("StartedAt", "")),
            "oom_killed": bool(item.get("State", {}).get("OOMKilled", False)),
            "env": env_map,
        }
    return parsed


def _parse_prometheus_text(text: str) -> dict[str, Any]:
    """Extract summed counters, histogram buckets, and RSS memory from /metrics text."""
    requests_total = 0.0
    errors_total = 0.0
    memory_bytes = 0.0
    buckets: dict[str, float] = {}

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.rsplit(" ", 1)
        if len(parts) != 2:
            continue
        metric_part, val_str = parts
        try:
            val = float(val_str)
        except ValueError:
            continue

        if metric_part.startswith("http_requests_total"):
            requests_total += val
        elif metric_part.startswith("http_request_errors_total"):
            errors_total += val
        elif metric_part.startswith("process_memory_bytes"):
            memory_bytes = val
        elif metric_part.startswith("http_request_duration_seconds_bucket"):
            le_match = re.search(r'le="([^"]+)"', metric_part)
            if le_match:
                le = le_match.group(1)
                buckets[le] = buckets.get(le, 0.0) + val

    return {
        "requests_total": requests_total,
        "errors_total": errors_total,
        "memory_bytes": memory_bytes,
        "buckets": buckets,
    }


def _histogram_quantile_p95(
    curr_buckets: dict[str, float],
    prev_buckets: dict[str, float] | None,
) -> float:
    """Compute p95 latency (seconds) from cumulative Prometheus histogram bucket deltas."""
    if not curr_buckets:
        return 0.0

    # Detect counter reset on container restart via +Inf bucket.
    curr_inf = curr_buckets.get("+Inf", 0.0)
    prev_inf = prev_buckets.get("+Inf", 0.0) if prev_buckets else 0.0
    reset = prev_buckets is None or curr_inf < prev_inf

    numeric_les = sorted((float(k), k) for k in curr_buckets if k != "+Inf")
    delta_buckets: list[tuple[float, float]] = []
    for bound, key in numeric_les:
        c_val = curr_buckets.get(key, 0.0)
        p_val = 0.0 if reset else prev_buckets.get(key, 0.0)  # type: ignore[union-attr]
        delta_buckets.append((bound, max(0.0, c_val - p_val)))

    total_delta = curr_inf if reset else max(0.0, curr_inf - prev_inf)
    if total_delta <= 0.0:
        return 0.0

    target = 0.95 * total_delta
    prev_bound = 0.0
    prev_count = 0.0
    for bound, cum_count in delta_buckets:
        if cum_count >= target:
            bucket_span = cum_count - prev_count
            if bucket_span <= 0.0:
                return bound
            frac = (target - prev_count) / bucket_span
            return prev_bound + (bound - prev_bound) * frac
        prev_bound = bound
        prev_count = cum_count

    return numeric_les[-1][0] if numeric_les else 5.0


def _scrape_all_services(
    prev_raw: dict[str, dict[str, Any]],
    stats_fallback: dict[str, float],
    inspect_info: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
    """Scrape /metrics across services and compute 15s deltas + container metrics."""
    sample: dict[str, dict[str, float]] = {}
    new_raw: dict[str, dict[str, Any]] = {}

    for svc in SERVICES:
        insp = inspect_info.get(svc, {})
        restarts = float(insp.get("restart_count", 0))
        mem_limit = float(insp.get("memory_limit_bytes", DEFAULT_MEM_LIMITS[svc]))

        url = METRICS_URLS.get(svc)
        parsed: dict[str, Any] | None = None
        if url:
            try:
                resp = httpx.get(url, timeout=2.5)
                if resp.status_code == 200:
                    parsed = _parse_prometheus_text(resp.text)
            except httpx.RequestError:
                parsed = None

        if parsed is not None:
            new_raw[svc] = parsed
            prev = prev_raw.get(svc)
            if prev is None:
                req_delta = 0.0
                err_delta = 0.0
                p95 = 0.0
            else:
                req_delta = (
                    parsed["requests_total"] - prev["requests_total"]
                    if parsed["requests_total"] >= prev["requests_total"]
                    else parsed["requests_total"]
                )
                err_delta = (
                    parsed["errors_total"] - prev["errors_total"]
                    if parsed["errors_total"] >= prev["errors_total"]
                    else parsed["errors_total"]
                )
                p95 = _histogram_quantile_p95(parsed["buckets"], prev["buckets"])
            mem_bytes = parsed["memory_bytes"] or stats_fallback.get(svc, 0.0)
        else:
            # Service unreachable (e.g. crash-looping) or loadgen (no /metrics server).
            req_delta = 0.0
            err_delta = 0.0
            p95 = 0.0
            mem_bytes = stats_fallback.get(svc, 0.0)

        sample[svc] = {
            "http_requests_total": round(max(0.0, req_delta), 4),
            "http_request_errors_total": round(max(0.0, err_delta), 4),
            "http_request_duration_seconds": round(max(0.0, p95), 4),
            "process_memory_bytes": round(max(0.0, mem_bytes), 4),
            "restart_count": restarts,
            "memory_limit_bytes": mem_limit,
        }

    return sample, new_raw


def _diff_inspect_to_changes(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
    change_ts: datetime,
) -> list[dict[str, Any]]:
    """Convert docker inspect differences (image, memory limit, env) into neutral ChangeEvents."""
    changes: list[dict[str, Any]] = []
    ts_iso = change_ts.isoformat()
    ignored_env = {"HOSTNAME", "PATH", "HOME", "PYTHON_VERSION"}

    for svc in SERVICES:
        b = before.get(svc, {})
        a = after.get(svc, {})
        if not b or not a:
            continue

        b_img = b.get("image", "")
        a_img = a.get("image", "")
        if b_img and a_img and b_img != a_img:
            b_ver = b_img.rsplit(":", 1)[-1]
            a_ver = a_img.rsplit(":", 1)[-1]
            changes.append(
                {
                    "timestamp": ts_iso,
                    "service": svc,
                    "change_type": "version",
                    "summary": f"{svc} version {b_ver} -> {a_ver}",
                    "before": b_ver,
                    "after": a_ver,
                }
            )

        b_mem = int(b.get("memory_limit_bytes", 0))
        a_mem = int(a.get("memory_limit_bytes", 0))
        if b_mem and a_mem and b_mem != a_mem:
            b_mib = f"{b_mem // (1024 * 1024)}m"
            a_mib = f"{a_mem // (1024 * 1024)}m"
            changes.append(
                {
                    "timestamp": ts_iso,
                    "service": svc,
                    "change_type": "resource_limit",
                    "summary": f"{svc} memory limit {b_mib} -> {a_mib}",
                    "before": b_mib,
                    "after": a_mib,
                }
            )

        b_env = b.get("env", {})
        a_env = a.get("env", {})
        for key in sorted(set(b_env.keys()) | set(a_env.keys())):
            if key in ignored_env:
                continue
            bv = b_env.get(key)
            av = a_env.get(key)
            if bv != av:
                # SERVICE_VERSION change already captured above or record if image tag stayed same.
                if key == "SERVICE_VERSION":
                    changes.append(
                        {
                            "timestamp": ts_iso,
                            "service": svc,
                            "change_type": "version",
                            "summary": f"{svc} SERVICE_VERSION {bv or 'unset'} -> {av or 'unset'}",
                            "before": bv,
                            "after": av,
                        }
                    )
                else:
                    changes.append(
                        {
                            "timestamp": ts_iso,
                            "service": svc,
                            "change_type": "config",
                            "summary": f"{svc} env var {key} changed {bv or 'unset'} -> {av or 'unset'}",
                            "before": bv,
                            "after": av,
                        }
                    )
    return changes


def _collect_docker_logs(since_ts: datetime, until_ts: datetime) -> list[dict[str, Any]]:
    """Collect docker logs across all 5 services: keep all WARN/ERROR, sample INFO per 15s."""
    since_str = since_ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    until_str = until_ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    kept: list[dict[str, Any]] = []
    info_counts_per_bucket: dict[tuple[str, int], int] = {}

    for svc in SERVICES:
        cname = CONTAINER_NAMES[svc]
        res = _run_cmd(
            ["docker", "logs", "--since", since_str, "--until", until_str, cname],
            timeout=30,
        )
        combined_lines = (res.stdout or "").splitlines() + (res.stderr or "").splitlines()

        for raw_line in combined_lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                # Ignore benign uvicorn INFO banners; preserve unexpected non-JSON errors.
                low = stripped.lower()
                if "error" in low or "traceback" in low or "exception" in low:
                    kept.append(
                        {
                            "timestamp": until_ts.isoformat(),
                            "service": svc,
                            "level": "ERROR",
                            "message": stripped[:300],
                            "trace_id": "-",
                        }
                    )
                continue

            if not isinstance(parsed, dict) or "message" not in parsed:
                continue

            parsed.setdefault("service", svc)
            parsed.setdefault("level", "INFO")
            parsed.setdefault("trace_id", "-")
            parsed.setdefault("timestamp", until_ts.isoformat())
            if parsed["service"] not in SERVICES:
                parsed["service"] = svc

            level = str(parsed["level"]).upper()
            if level in {"WARNING", "ERROR", "CRITICAL"}:
                kept.append(parsed)
                continue

            # Sample INFO lines to <= 2 per service per 15s bucket so bursts stay compact.
            try:
                ts_val = datetime.fromisoformat(str(parsed["timestamp"]).replace("Z", "+00:00"))
                bucket = int(ts_val.timestamp()) // 15
            except ValueError:
                bucket = 0
            key = (svc, bucket)
            cnt = info_counts_per_bucket.get(key, 0)
            if cnt < 2:
                info_counts_per_bucket[key] = cnt + 1
                kept.append(parsed)

    kept.sort(key=lambda entry: str(entry.get("timestamp", "")))
    return kept


def capture_case(
    scenario: str,
    case_id: str,
    split: str = "real_dev",
    run_number: int = 1,
    quiet_seconds: int = 120,
    fault_seconds: int | None = None,
    step_seconds: int = 15,
    cases_dir: Path = REAL_CASES_DIR,
    manifest_path: Path = REAL_MANIFEST_PATH,
) -> dict[str, Any]:
    """Capture one live Docker case: baseline quiet -> fault inject -> record -> reset."""
    t_start = time.monotonic()
    resolved_fault_seconds = (
        fault_seconds if fault_seconds is not None else (300 if scenario == "memory_leak" else 240)
    )
    quiet_steps = max(2, quiet_seconds // step_seconds)
    fault_steps = max(4, resolved_fault_seconds // step_seconds)

    print(f"[{case_id}] Verifying healthy baseline before capture...")
    verify_baseline_healthy()

    inspect_before = docker_inspect_services()
    stats_0 = docker_stats_memory()
    # Anchor initial /metrics counters so bucket 0 holds an exact 15s delta.
    _, prev_raw = _scrape_all_services({}, stats_0, inspect_before)

    metrics_by_svc: dict[str, dict[str, list[dict[str, Any]]]] = {
        svc: {
            "http_requests_total": [],
            "http_request_errors_total": [],
            "http_request_duration_seconds": [],
            "process_memory_bytes": [],
            "restart_count": [],
            "memory_limit_bytes": [],
        }
        for svc in SERVICES
    }

    capture_start_ts = datetime.now(timezone.utc)
    next_tick = time.monotonic() + step_seconds

    def _record_step(step_label: str) -> None:
        nonlocal next_tick, prev_raw
        sleep_for = next_tick - time.monotonic()
        if sleep_for > 0:
            time.sleep(sleep_for)
        tick_ts = datetime.now(timezone.utc)
        next_tick += step_seconds

        insp = docker_inspect_services()
        stats = docker_stats_memory()
        sample, prev_raw = _scrape_all_services(prev_raw, stats, insp)
        for svc in SERVICES:
            for m_name, val in sample[svc].items():
                metrics_by_svc[svc][m_name].append(
                    {
                        "timestamp": tick_ts.isoformat(),
                        "value": val,
                        "labels": {"service": svc},
                    }
                )
        print(f"  [{case_id}] {step_label} @ {tick_ts.strftime('%H:%M:%S')}Z", flush=True)

    print(f"[{case_id}] Recording {quiet_steps} quiet baseline buckets ({quiet_seconds}s)...")
    for idx in range(quiet_steps):
        _record_step(f"quiet {idx + 1}/{quiet_steps}")

    pre_inject_ts = datetime.now(timezone.utc)
    # Capture quiet-phase logs BEFORE inject recreates the target container.
    quiet_logs = _collect_docker_logs(capture_start_ts, pre_inject_ts)

    changes: list[dict[str, Any]] = []
    injected = False
    try:
        if scenario != "healthy":
            inject_ts = datetime.now(timezone.utc)
            print(f"[{case_id}] Injecting '{scenario}' via faultinjector CLI...")
            inj = _run_cmd(
                [sys.executable, "-m", "faultinjector", "inject", scenario],
                timeout=150,
            )
            if inj.returncode != 0:
                raise RuntimeError(f"faultinjector inject failed: {inj.stderr or inj.stdout}")
            injected = True
            inspect_after = docker_inspect_services()
            changes = _diff_inspect_to_changes(inspect_before, inspect_after, inject_ts)
            # Re-align next tick after docker recreate overhead.
            next_tick = time.monotonic() + step_seconds

        print(f"[{case_id}] Recording {fault_steps} active buckets ({resolved_fault_seconds}s)...")
        for idx in range(fault_steps):
            _record_step(f"active {idx + 1}/{fault_steps}")

        capture_end_ts = datetime.now(timezone.utc)
        active_logs = _collect_docker_logs(pre_inject_ts, capture_end_ts)
        seen_log_keys: set[tuple[str, str, str, str]] = set()
        logs = []
        for entry in quiet_logs + active_logs:
            dedup_key = (
                str(entry.get("timestamp", "")),
                str(entry.get("service", "")),
                str(entry.get("message", "")),
                str(entry.get("trace_id", "")),
            )
            if dedup_key not in seen_log_keys:
                seen_log_keys.add(dedup_key)
                logs.append(entry)
        logs.sort(key=lambda entry: str(entry.get("timestamp", "")))
    finally:
        if injected:
            print(f"[{case_id}] Resetting stack via faultinjector CLI...")
            rst = _run_cmd(
                [sys.executable, "-m", "faultinjector", "reset", "--timeout", "60"],
                timeout=150,
            )
            if rst.returncode != 0:
                print(
                    f"[{case_id}] WARNING: reset failed: {rst.stderr or rst.stdout}",
                    file=sys.stderr,
                )

    removed_words: list[str] = []
    metrics_payload = _redact_obj(
        {
            "case_id": case_id,
            "resolution_seconds": step_seconds,
            "services": metrics_by_svc,
        },
        removed_words,
    )
    logs_clean = _redact_obj(logs, removed_words)
    changes_clean = _redact_obj({"case_id": case_id, "changes": changes}, removed_words)

    case_dir = cases_dir / case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "metrics.json").write_text(
        json.dumps(metrics_payload, separators=(",", ":")),
        encoding="utf-8",
    )
    (case_dir / "logs.jsonl").write_text(
        "\n".join(json.dumps(entry) for entry in logs_clean) + ("\n" if logs_clean else ""),
        encoding="utf-8",
    )
    (case_dir / "changes.json").write_text(
        json.dumps(changes_clean, indent=2) + "\n",
        encoding="utf-8",
    )

    elapsed = round(time.monotonic() - t_start, 2)
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest[case_id] = {
        "scenario": scenario,
        "split": split,
        "run_number": run_number,
        "captured_at": capture_start_ts.isoformat(),
        "duration_seconds": elapsed,
        "quiet_buckets": quiet_steps,
        "active_buckets": fault_steps,
        "redacted_terms": sorted(set(removed_words)),
        "redacted_count": len(removed_words),
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(
        f"[{case_id}] Capture complete in {elapsed:.1f}s "
        f"(logs={len(logs_clean)}, changes={len(changes_clean['changes'])}, redacted={len(removed_words)})."
    )
    return manifest[case_id]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture one real Docker incident case")
    parser.add_argument("--scenario", required=True, help="Fault name from faultinjector or 'healthy'")
    parser.add_argument("--case-id", required=True, help="Opaque output case ID (e.g. real_01)")
    parser.add_argument("--split", default="real_dev", help="Manifest split tag (real_dev | real_held_out)")
    parser.add_argument("--run-number", type=int, default=1, help="Run number (1 or 2)")
    parser.add_argument("--quiet-seconds", type=int, default=120, help="Baseline quiet duration")
    parser.add_argument("--fault-seconds", type=int, default=None, help="Post-injection duration")
    args = parser.parse_args(argv)

    capture_case(
        scenario=args.scenario,
        case_id=args.case_id,
        split=args.split,
        run_number=args.run_number,
        quiet_seconds=args.quiet_seconds,
        fault_seconds=args.fault_seconds,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
