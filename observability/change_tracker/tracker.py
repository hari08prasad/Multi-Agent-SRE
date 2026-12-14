"""Read-only Docker change tracker and container metric exporter.

Polls Docker Engine read-only endpoints through docker-socket-proxy (never mounts
docker.sock directly), publishes neutral change events to Loki (`job=changes`),
and exposes per-service container restart_count, start_time, container_id, and
memory usage/limit metrics on /metrics for Prometheus.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, generate_latest

DOCKER_PROXY_URL = os.getenv("DOCKER_PROXY_URL", "http://docker-socket-proxy:2375").rstrip("/")
LOKI_PUSH_URL = os.getenv("LOKI_PUSH_URL", "http://loki:3100/loki/api/v1/push")
COMPOSE_PROJECT_NAME = os.getenv("COMPOSE_PROJECT_NAME", "agentic-sre")
POLL_INTERVAL_SECONDS = max(2.0, float(os.getenv("POLL_INTERVAL_SECONDS", "5")))

TRACKED_SERVICES: tuple[str, ...] = ("frontend", "inventory", "payments", "checkout", "loadgen")
DEFAULT_MEM_LIMITS: dict[str, int] = {
    "frontend": 256 * 1024 * 1024,
    "inventory": 256 * 1024 * 1024,
    "payments": 256 * 1024 * 1024,
    "checkout": 256 * 1024 * 1024,
    "loadgen": 128 * 1024 * 1024,
}

# Ignore container runtime env vars that never represent app config changes.
IGNORED_ENV_KEYS = frozenset(
    {
        "HOSTNAME",
        "PATH",
        "HOME",
        "LANG",
        "GPG_KEY",
        "PYTHON_VERSION",
        "PYTHON_SHA256",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONUNBUFFERED",
        "PYTHONPATH",
    }
)

_SECRET_KEY_RE = re.compile(r"(PASSWORD|SECRET|TOKEN|KEY|PASS|CREDENTIAL|AUTH)", re.IGNORECASE)
_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)([^@/\s]+)(@)")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("change_tracker")


def redact_env_value(key: str, value: str) -> tuple[str, bool]:
    """Redact secret env values (by name or value) and embedded URL credentials."""
    if _SECRET_KEY_RE.search(key):
        return "[REDACTED]", True
    if _URL_CREDS_RE.search(value):
        redacted_url = _URL_CREDS_RE.sub(r"\1[REDACTED]\3", value)
        # If the rest of the URL also contains a secret-like token/key, redact fully.
        if _SECRET_KEY_RE.search(redacted_url):
            return "[REDACTED]", True
        return redacted_url, False
    if _SECRET_KEY_RE.search(value):
        return "[REDACTED]", True
    return value, False


def compute_redacted_env_hash(env_map: dict[str, str]) -> str:
    """Compute a deterministic SHA-256 hash over sorted, secret-redacted env pairs."""
    pairs: list[tuple[str, str]] = []
    for key in sorted(env_map.keys()):
        if key in IGNORED_ENV_KEYS:
            continue
        redacted, _ = redact_env_value(key, env_map[key])
        pairs.append((key, redacted))
    encoded = json.dumps(pairs, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()[:16]


def parse_docker_timestamp(raw_ts: str) -> float:
    """Parse Docker RFC3339Nano timestamp into Unix epoch seconds (0.0 if unset/invalid)."""
    if not raw_ts or raw_ts.startswith("0001-01-01"):
        return 0.0
    # Python 3.12 fromisoformat handles up to 6 fractional digits; trim nanoseconds if 9 digits.
    normalized = raw_ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    if "." in normalized:
        head, tail = normalized.split(".", 1)
        tz_pos = max(tail.find("+"), tail.find("-"))
        if tz_pos != -1:
            frac = tail[:tz_pos][:6]
            tz_part = tail[tz_pos:]
            normalized = f"{head}.{frac}{tz_part}"
        else:
            normalized = f"{head}.{tail[:6]}"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def extract_container_snapshot(
    inspect_payload: dict[str, Any],
    stats_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    """Normalize Docker inspect + stats JSON into tracked service state."""
    labels = inspect_payload.get("Config", {}).get("Labels", {}) or {}
    service = str(labels.get("com.docker.compose.service", ""))
    full_id = str(inspect_payload.get("Id", ""))
    short_id = full_id[:12]

    env_map: dict[str, str] = {}
    for entry in inspect_payload.get("Config", {}).get("Env", []) or []:
        if "=" in entry:
            k, v = entry.split("=", 1)
            env_map[k] = v

    image = str(inspect_payload.get("Config", {}).get("Image", ""))
    service_version = env_map.get("SERVICE_VERSION") or (
        image.rsplit(":", 1)[-1] if ":" in image else "unknown"
    )
    started_at = str(inspect_payload.get("State", {}).get("StartedAt", ""))
    started_epoch = parse_docker_timestamp(started_at)
    restart_count = int(inspect_payload.get("RestartCount", 0))
    running = bool(inspect_payload.get("State", {}).get("Running", False))

    mem_limit = int(inspect_payload.get("HostConfig", {}).get("Memory") or 0)
    mem_usage = 0
    mem_working_set = 0
    if stats_payload and isinstance(stats_payload.get("memory_stats"), dict):
        mstats = stats_payload["memory_stats"]
        mem_usage = int(mstats.get("usage") or 0)
        detail = mstats.get("stats") or {}
        # Match cAdvisor's working_set calculation: usage - inactive_file.
        inactive_file = int(
            detail.get("inactive_file") or detail.get("total_inactive_file") or 0
        )
        mem_working_set = max(0, mem_usage - inactive_file)
        if mem_limit <= 0:
            mem_limit = int(mstats.get("limit") or 0)

    if mem_limit <= 0:
        mem_limit = DEFAULT_MEM_LIMITS.get(service, 256 * 1024 * 1024)

    return {
        "service": service,
        "full_id": full_id,
        "container_id": short_id,
        "image": image,
        "service_version": service_version,
        "started_at": started_at,
        "started_epoch": started_epoch,
        "restart_count": restart_count,
        "running": running,
        "memory_limit_bytes": mem_limit,
        "memory_usage_bytes": mem_usage,
        "memory_working_set_bytes": mem_working_set,
        "env": env_map,
        "env_hash": compute_redacted_env_hash(env_map),
    }


def diff_snapshots(
    before: dict[str, Any],
    after: dict[str, Any],
    observed_at: datetime,
) -> list[dict[str, Any]]:
    """Build neutral change events when a container's image, config, limit, or start changes."""
    svc = after["service"]
    ts_iso = observed_at.isoformat()
    events: list[dict[str, Any]] = []

    def _base_event(change_type: str, summary: str, old_val: str | None, new_val: str | None) -> dict[str, Any]:
        return {
            "timestamp": ts_iso,
            "service": svc,
            "change_type": change_type,
            "summary": summary,
            "before": old_val,
            "after": new_val,
            "image": after["image"],
            "service_version": after["service_version"],
            "memory_limit_bytes": after["memory_limit_bytes"],
            "started_at": after["started_at"],
            "container_id": after["container_id"],
            "env_hash": after["env_hash"],
            "restart_count": after["restart_count"],
        }

    if before["image"] != after["image"]:
        b_ver = before["image"].rsplit(":", 1)[-1] if ":" in before["image"] else before["image"]
        a_ver = after["image"].rsplit(":", 1)[-1] if ":" in after["image"] else after["image"]
        events.append(
            _base_event("version", f"{svc} version {b_ver} -> {a_ver}", b_ver, a_ver)
        )

    b_lim = int(before["memory_limit_bytes"])
    a_lim = int(after["memory_limit_bytes"])
    if b_lim != a_lim:
        b_mib = f"{b_lim // (1024 * 1024)}m"
        a_mib = f"{a_lim // (1024 * 1024)}m"
        events.append(
            _base_event("resource_limit", f"{svc} memory limit {b_mib} -> {a_mib}", b_mib, a_mib)
        )

    b_env = before["env"]
    a_env = after["env"]
    for key in sorted(set(b_env.keys()) | set(a_env.keys())):
        if key in IGNORED_ENV_KEYS:
            continue
        raw_bv = b_env.get(key)
        raw_av = a_env.get(key)
        if raw_bv == raw_av:
            continue

        red_bv, is_secret = redact_env_value(key, raw_bv) if raw_bv is not None else ("unset", False)
        red_av, is_secret_a = redact_env_value(key, raw_av) if raw_av is not None else ("unset", False)
        secret_key = is_secret or is_secret_a
        before_val: str | None = None if raw_bv is None else ("[REDACTED]" if secret_key else red_bv)
        after_val: str | None = None if raw_av is None else ("[REDACTED]" if secret_key else red_av)

        if key == "SERVICE_VERSION":
            events.append(
                _base_event(
                    "version",
                    f"{svc} SERVICE_VERSION {red_bv} -> {red_av}",
                    before_val,
                    after_val,
                )
            )
        elif secret_key:
            events.append(
                _base_event(
                    "config",
                    f"{svc} env var {key} updated (value redacted)",
                    before_val,
                    after_val,
                )
            )
        else:
            events.append(
                _base_event(
                    "config",
                    f"{svc} env var {key} changed {red_bv} -> {red_av}",
                    before_val,
                    after_val,
                )
            )

    if before["container_id"] != after["container_id"]:
        events.append(
            _base_event(
                "container_start",
                f"{svc} container recreated (id {before['container_id']} -> {after['container_id']})",
                before["container_id"],
                after["container_id"],
            )
        )
    elif (before["started_at"] and before["started_at"] != after["started_at"]) or (
        before["restart_count"] != after["restart_count"]
    ):
        events.append(
            _base_event(
                "container_start",
                f"{svc} container started (restart_count {before['restart_count']} -> {after['restart_count']})",
                str(before["restart_count"]),
                str(after["restart_count"]),
            )
        )

    return events


class TrackerState:
    """Holds Prometheus metrics and polls Docker via the read-only socket proxy."""

    def __init__(self, project_name: str = COMPOSE_PROJECT_NAME) -> None:
        self.project_name = project_name
        self.registry = CollectorRegistry()
        self.restart_count_gauge = Gauge(
            "shop_container_restart_count",
            "Docker RestartCount from container inspect (stays 0 on recreate)",
            ["service", "container_id"],
            registry=self.registry,
        )
        self.start_time_gauge = Gauge(
            "shop_container_start_time_seconds",
            "Container State.StartedAt as Unix epoch seconds (cross-check)",
            ["service", "container_id"],
            registry=self.registry,
        )
        self.container_info_gauge = Gauge(
            "shop_container_info",
            "Static metadata for active tracked shop containers (always 1)",
            ["service", "container_id", "image", "version"],
            registry=self.registry,
        )
        self.mem_working_set_gauge = Gauge(
            "shop_container_memory_working_set_bytes",
            "Container memory working set in bytes from Docker stats",
            ["service", "container_id"],
            registry=self.registry,
        )
        self.mem_usage_gauge = Gauge(
            "shop_container_memory_usage_bytes",
            "Container memory usage in bytes from Docker stats",
            ["service", "container_id"],
            registry=self.registry,
        )
        self.mem_limit_gauge = Gauge(
            "shop_container_memory_limit_bytes",
            "Container configured memory limit in bytes",
            ["service", "container_id"],
            registry=self.registry,
        )

        self._lock = threading.Lock()
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._active_info_labels: dict[str, tuple[str, str, str, str]] = {}
        self._last_poll_ok: bool = False
        self._last_error: str | None = None

    def _clear_old_labels(self, svc: str, old_snap: dict[str, Any] | None) -> None:
        if old_snap is None:
            return
        old_cid = old_snap["container_id"]
        for gauge in (
            self.restart_count_gauge,
            self.start_time_gauge,
            self.mem_working_set_gauge,
            self.mem_usage_gauge,
            self.mem_limit_gauge,
        ):
            try:
                gauge.remove(svc, old_cid)
            except KeyError:
                pass
        old_info = self._active_info_labels.pop(svc, None)
        if old_info is not None:
            try:
                self.container_info_gauge.remove(*old_info)
            except KeyError:
                pass

    def _update_metrics(self, snap: dict[str, Any], prev_snap: dict[str, Any] | None) -> None:
        svc = snap["service"]
        cid = snap["container_id"]
        if prev_snap is not None and (
            prev_snap["container_id"] != cid
            or prev_snap["image"] != snap["image"]
            or prev_snap["service_version"] != snap["service_version"]
        ):
            self._clear_old_labels(svc, prev_snap)

        self.restart_count_gauge.labels(service=svc, container_id=cid).set(snap["restart_count"])
        if snap["started_epoch"] > 0:
            self.start_time_gauge.labels(service=svc, container_id=cid).set(snap["started_epoch"])
        else:
            try:
                self.start_time_gauge.remove(svc, cid)
            except KeyError:
                pass
        info_labels = (svc, cid, snap["image"], snap["service_version"])
        self.container_info_gauge.labels(*info_labels).set(1)
        self._active_info_labels[svc] = info_labels

        self.mem_working_set_gauge.labels(service=svc, container_id=cid).set(
            snap["memory_working_set_bytes"]
        )
        self.mem_usage_gauge.labels(service=svc, container_id=cid).set(snap["memory_usage_bytes"])
        self.mem_limit_gauge.labels(service=svc, container_id=cid).set(snap["memory_limit_bytes"])

    def _push_events_to_loki(self, client: httpx.Client, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        streams: list[dict[str, Any]] = []
        now_ns = time.time_ns()
        for idx, ev in enumerate(events):
            # Offset nanoseconds slightly so multiple events in one poll preserve order.
            ts_ns = str(now_ns + idx)
            streams.append(
                {
                    "stream": {
                        "job": "changes",
                        "service": str(ev["service"]),
                        "change_type": str(ev["change_type"]),
                    },
                    "values": [[ts_ns, json.dumps(ev, separators=(",", ":"))]],
                }
            )
        try:
            resp = client.post(LOKI_PUSH_URL, json={"streams": streams}, timeout=5.0)
            if resp.status_code >= 300:
                logger.warning("Loki push failed (%s): %s", resp.status_code, resp.text[:200])
        except httpx.RequestError as exc:
            logger.warning("Loki push unreachable: %s", exc)

    def poll_once(self, client: httpx.Client) -> None:
        filters = quote(
            json.dumps({"label": [f"com.docker.compose.project={self.project_name}"]})
        )
        resp = client.get(f"{DOCKER_PROXY_URL}/containers/json?all=1&filters={filters}", timeout=5.0)
        resp.raise_for_status()
        containers = resp.json()

        # Sort newest first and prefer running containers if a service is mid-recreate.
        containers.sort(
            key=lambda c: (1 if c.get("State") == "running" else 0, int(c.get("Created") or 0)),
            reverse=True,
        )
        by_service: dict[str, dict[str, Any]] = {}
        for item in containers:
            labels = item.get("Labels") or {}
            # Enforce project scoping locally even if an upstream proxy ignores query filters.
            if str(labels.get("com.docker.compose.project", "")) != self.project_name:
                continue
            svc = str(labels.get("com.docker.compose.service", ""))
            if svc not in TRACKED_SERVICES:
                continue
            by_service.setdefault(svc, item)

        pending_events: list[dict[str, Any]] = []
        observed_at = datetime.now(timezone.utc)

        for svc, item in by_service.items():
            cid = str(item.get("Id", ""))
            if not cid:
                continue
            insp_resp = client.get(f"{DOCKER_PROXY_URL}/containers/{cid}/json", timeout=5.0)
            if insp_resp.status_code != 200:
                continue
            insp_json = insp_resp.json()
            insp_labels = insp_json.get("Config", {}).get("Labels") or {}
            if str(insp_labels.get("com.docker.compose.project", "")) != self.project_name:
                continue

            stats_json: dict[str, Any] | None = None
            if bool(insp_json.get("State", {}).get("Running", False)):
                try:
                    stats_resp = client.get(
                        f"{DOCKER_PROXY_URL}/containers/{cid}/stats?stream=false",
                        timeout=5.0,
                    )
                    if stats_resp.status_code == 200:
                        stats_json = stats_resp.json()
                except httpx.RequestError:
                    stats_json = None

            snap = extract_container_snapshot(insp_json, stats_json)
            with self._lock:
                prev = self._snapshots.get(svc)
                self._update_metrics(snap, prev)
                self._snapshots[svc] = snap
                if prev is not None:
                    pending_events.extend(diff_snapshots(prev, snap, observed_at))

        self._push_events_to_loki(client, pending_events)
        for ev in pending_events:
            logger.info("Change detected: %s", ev["summary"])

        with self._lock:
            self._last_poll_ok = True
            self._last_error = None

    def health_payload(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": "ok" if self._last_poll_ok else "initializing",
                "tracked_services": sorted(self._snapshots.keys()),
                "last_error": self._last_error,
            }


state = TrackerState()


def _poll_loop(stop_event: threading.Event) -> None:
    with httpx.Client() as client:
        while not stop_event.is_set():
            try:
                state.poll_once(client)
            except Exception as exc:
                with state._lock:
                    state._last_poll_ok = False
                    state._last_error = str(exc)
                logger.warning("Docker proxy poll failed: %s", exc)
            stop_event.wait(POLL_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    stop_event = threading.Event()
    worker = threading.Thread(target=_poll_loop, args=(stop_event,), daemon=True, name="tracker-poll")
    worker.start()
    try:
        yield
    finally:
        stop_event.set()
        worker.join(timeout=2.0)


app = FastAPI(title="change-tracker", lifespan=lifespan)


@app.get("/health")
def health() -> JSONResponse:
    payload = state.health_payload()
    code = 200 if payload["status"] == "ok" else 503
    return JSONResponse(status_code=code, content=payload)


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(state.registry), media_type=CONTENT_TYPE_LATEST)
