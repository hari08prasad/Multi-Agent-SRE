"""Read-only 15s sliding-window live monitor feeding Diagnosis proposals to approval_service.

Boundary rules:
- Lives outside `agentic_sre/` (imports `agentic_sre` read-only detection/graph/LiveBackend).
- Never imports `docker`, `subprocess`, `faultinjector`, `approval_service`, or `scripts`.
- Never reads `ground_truth/` or `manifest*.json`.
- Never executes remediation actions; only POSTs proposals to `approval_service`.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from agentic_sre.agents.detector import detect_incident
from agentic_sre.config import DEFAULT_SETTINGS, DetectorConfig
from agentic_sre.graph import run_investigation
from agentic_sre.llm.base import LLMClient, get_llm_client
from agentic_sre.models import Diagnosis, Incident, Service
from agentic_sre.tools.live_backend import LiveBackend
from live_monitor.config import DEFAULT_TOKEN_PATH, MonitorConfig

_ACTIVE_APPROVAL_STATUSES = frozenset({"pending", "approved", "executing", "verifying"})
_TERMINAL_APPROVAL_STATUSES = frozenset(
    {"recovered", "not_recovered", "failed", "executed", "rejected", "expired"}
)


def resolve_session_token(
    explicit_token: str | None = None,
    token_path: Path = DEFAULT_TOKEN_PATH,
) -> str:
    """Resolve the approval service X-Session-Token from arg, env, or local token file."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    env_tok = os.getenv("APPROVAL_SESSION_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if token_path.exists():
        tok = token_path.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    raise RuntimeError(
        f"No approval session token found. Start approval_service.app first (writes {token_path}) "
        "or pass --token."
    )


def query_ollama_gpu_placement(
    http_client: httpx.Client,
    ollama_url: str,
    model_name: str,
    timeout_seconds: float = 3.0,
) -> str | None:
    """Read Ollama /api/ps (equivalent to `ollama ps`) for GPU/CPU VRAM split."""
    url = f"{ollama_url.rstrip('/')}/api/ps"
    try:
        resp = http_client.get(url, timeout=timeout_seconds)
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


def compute_healthy_baselines(
    backend: LiveBackend,
    start: datetime,
    end: datetime,
    detector_cfg: DetectorConfig = DEFAULT_SETTINGS.detector,
) -> dict[str, dict[str, Any]]:
    """Compute pre-incident per-service baselines matching approval_service ServiceBaseline fields."""
    baselines: dict[str, dict[str, Any]] = {}
    for svc in backend.list_services():
        reqs = backend.get_metric(svc, "http_requests_total", start, end)
        errs = backend.get_metric(svc, "http_request_errors_total", start, end)
        lats = backend.get_metric(svc, "http_request_duration_seconds", start, end)
        mems = backend.get_metric(svc, "process_memory_bytes", start, end)
        restarts = backend.get_metric(svc, "restart_count", start, end)
        limits = backend.get_metric(svc, "memory_limit_bytes", start, end)

        n = min(len(reqs), len(errs), len(lats), len(mems), len(restarts), len(limits))
        if n == 0:
            continue
        base_n = min(detector_cfg.baseline_buckets, max(1, n // 4))
        total_req = sum(p.value for p in reqs[:base_n])
        total_err = sum(p.value for p in errs[:base_n])
        err_rate = min(1.0, (total_err / total_req)) if total_req > 0 else 0.0
        avg_p95 = sum(p.value for p in lats[:base_n]) / base_n
        mem_vals = [p.value for p in mems[:base_n] if p.value > 0]
        avg_mem = (sum(mem_vals) / len(mem_vals)) if mem_vals else 68_000_000.0
        limit_val = limits[0].value if limits[0].value > 0 else float(256 * 1024 * 1024)
        baselines[svc.value] = {
            "error_rate": round(err_rate, 4),
            "p95_latency_s": round(max(0.0, avg_p95), 4),
            "restart_count": int(max(0.0, restarts[0].value)),
            "memory_bytes": round(avg_mem, 2),
            "memory_limit_bytes": round(limit_val, 2),
        }
    return baselines


class LiveMonitor:
    """Polls Prometheus/Loki every 15s, enforces warm-up/dedup/cooldown, and submits Diagnoses."""

    def __init__(
        self,
        config: MonitorConfig | None = None,
        *,
        backend_factory: Callable[[datetime, datetime], LiveBackend] | None = None,
        llm_client: LLMClient | None = None,
        http_client: httpx.Client | None = None,
        token: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        detector_config: DetectorConfig = DEFAULT_SETTINGS.detector,
    ) -> None:
        self.config = config or MonitorConfig()
        self.detector_config = detector_config
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._sleep_fn = sleep_fn
        self._explicit_token = token
        self._http_client = http_client or httpx.Client(timeout=self.config.http_timeout_seconds)
        self._llm_client = llm_client
        self._backend_factory = backend_factory or (
            lambda s, e: LiveBackend(
                prometheus_url=self.config.prometheus_url,
                loki_url=self.config.loki_url,
                start=s,
                end=e,
            )
        )

        self.window_floor: datetime = self._now_fn()
        self.warmup_consecutive_healthy: int = 0
        self.armed: bool = False
        self.active_approval_incident_id: str | None = None
        self.cooldown_until: datetime | None = None
        self.episodes: list[dict[str, Any]] = []
        self._load_state()

    def _get_llm(self) -> LLMClient:
        if self._llm_client is None:
            self._llm_client = get_llm_client(
                provider=self.config.llm_provider,
                model=self.config.llm_model,
            )
        return self._llm_client

    def _load_state(self) -> None:
        if not self.config.state_path.exists():
            return
        try:
            raw = json.loads(self.config.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if raw.get("window_floor"):
            self.window_floor = datetime.fromisoformat(raw["window_floor"])
        self.warmup_consecutive_healthy = int(raw.get("warmup_consecutive_healthy", 0))
        self.armed = bool(raw.get("armed", False))
        self.active_approval_incident_id = raw.get("active_approval_incident_id")
        self.cooldown_until = (
            datetime.fromisoformat(raw["cooldown_until"]) if raw.get("cooldown_until") else None
        )

    def _save_state(self) -> None:
        self.config.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "window_floor": self.window_floor.isoformat(),
            "warmup_consecutive_healthy": self.warmup_consecutive_healthy,
            "armed": self.armed,
            "active_approval_incident_id": self.active_approval_incident_id,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
        }
        self.config.state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def _append_episode(self, episode: dict[str, Any]) -> None:
        self.episodes.append(episode)
        self.config.episodes_path.parent.mkdir(parents=True, exist_ok=True)
        with self.config.episodes_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(episode) + "\n")

    def reset_baseline(self, now: datetime | None = None) -> None:
        """Advance window_floor to `now` and require a fresh healthy warm-up."""
        ts = now or self._now_fn()
        self.window_floor = ts
        self.warmup_consecutive_healthy = 0
        self.armed = False
        self.cooldown_until = None
        self.active_approval_incident_id = None
        self._save_state()

    def _poll_active_incident(self, now: datetime) -> dict[str, Any] | None:
        """Check whether the previously submitted approval incident is still open."""
        inc_id = self.active_approval_incident_id
        if not inc_id:
            return None
        url = f"{self.config.approval_url.rstrip('/')}/api/incidents/{inc_id}"
        try:
            resp = self._http_client.get(url, timeout=self.config.http_timeout_seconds)
        except httpx.RequestError as exc:
            return {"action": "waiting_active", "incident_id": inc_id, "error": str(exc)}

        if resp.status_code == 404:
            # Approval DB was cleared/reset; transition into cooldown + fresh baseline.
            self.active_approval_incident_id = None
            self.cooldown_until = now + timedelta(seconds=self.config.cooldown_seconds)
            self.window_floor = self.cooldown_until
            self.armed = False
            self.warmup_consecutive_healthy = 0
            self._save_state()
            return None

        if resp.status_code >= 400:
            return {"action": "waiting_active", "incident_id": inc_id, "status_code": resp.status_code}

        data = resp.json()
        status = str(data.get("status", "pending"))
        if status in _ACTIVE_APPROVAL_STATUSES:
            return {"action": "waiting_active", "incident_id": inc_id, "status": status}

        # Terminal status reached (recovered, not_recovered, rejected, expired, failed, executed).
        ver = data.get("verification_result") or {}
        terminal_record = {
            "event": "episode_closed",
            "approval_incident_id": inc_id,
            "status": status,
            "verification_outcome": ver.get("outcome"),
            "verification_reasons": ver.get("reasons", []),
            "rejection_reason": data.get("rejection_reason"),
            "closed_at": now.isoformat(),
        }
        self._append_episode(terminal_record)
        self.active_approval_incident_id = None
        self.cooldown_until = now + timedelta(seconds=self.config.cooldown_seconds)
        self.window_floor = self.cooldown_until
        self.armed = False
        self.warmup_consecutive_healthy = 0
        self._save_state()
        return {"action": "cooldown_started", "closed_incident_id": inc_id, "status": status}

    def _post_diagnosis(
        self,
        diagnosis: Diagnosis,
        baseline_metrics: dict[str, dict[str, Any]],
        timeline: dict[str, Any],
    ) -> dict[str, Any]:
        url = f"{self.config.approval_url.rstrip('/')}/api/incidents"
        payload = {
            "diagnosis": diagnosis.model_dump(mode="json"),
            "baseline_metrics": baseline_metrics,
            "actor": f"system:live_monitor:{self.config.llm_provider}",
            "timeline": timeline,
        }
        token = resolve_session_token(self._explicit_token, self.config.token_path)
        resp = self._http_client.post(
            url,
            headers={"X-Session-Token": token},
            json=payload,
            timeout=self.config.http_timeout_seconds,
        )
        # If approval_service restarted and rotated .session_token, re-read once from disk.
        if resp.status_code == 403 and not self._explicit_token:
            token = resolve_session_token(None, self.config.token_path)
            resp = self._http_client.post(
                url,
                headers={"X-Session-Token": token},
                json=payload,
                timeout=self.config.http_timeout_seconds,
            )
        resp.raise_for_status()
        created = resp.json()
        if not isinstance(created, dict) or "id" not in created:
            raise RuntimeError(f"Unexpected response from approval_service: {created!r}")
        return created

    def step_once(self) -> dict[str, Any]:
        """Execute a single 15s monitoring tick over the explicit sliding window."""
        now = self._now_fn()

        # 1. De-duplicate against any pending / approved / executing / verifying incident.
        active_status = self._poll_active_incident(now)
        if active_status is not None:
            return active_status

        # 2. Enforce post-episode cooldown so Prometheus [1m] rate/quantile windows flush.
        if self.cooldown_until is not None and now < self.cooldown_until:
            remaining = round((self.cooldown_until - now).total_seconds(), 1)
            return {"action": "cooldown", "remaining_seconds": remaining}
        if self.cooldown_until is not None and now >= self.cooldown_until:
            self.cooldown_until = None

        # 3. Build explicit sliding window strictly >= window_floor.
        win_end = now.replace(microsecond=0)
        raw_start = win_end - timedelta(minutes=max(1, self.config.window_minutes))
        win_start = max(raw_start, self.window_floor.replace(microsecond=0))
        if (win_end - win_start).total_seconds() < self.config.min_window_seconds:
            return {
                "action": "buffering",
                "window_seconds": round((win_end - win_start).total_seconds(), 1),
            }

        backend = self._backend_factory(win_start, win_end)
        incident: Incident | None = detect_incident(
            backend=backend,
            start=win_start,
            end=win_end,
            config=self.detector_config,
            case_id="live_monitor",
        )

        if incident is None:
            self.warmup_consecutive_healthy += 1
            elapsed_clean = (now - self.window_floor).total_seconds()
            if (
                not self.armed
                and elapsed_clean >= self.config.warmup_seconds
                and self.warmup_consecutive_healthy >= self.config.warmup_healthy_polls
            ):
                self.armed = True
            self._save_state()
            return {
                "action": "healthy",
                "armed": self.armed,
                "warmup_healthy_polls": self.warmup_consecutive_healthy,
                "window": [win_start.isoformat(), win_end.isoformat()],
            }

        # Incident thresholds tripped during warm-up before a clean baseline was established.
        if not self.armed:
            self.warmup_consecutive_healthy = 0
            self.window_floor = now
            self._save_state()
            return {
                "action": "warmup_unhealthy",
                "suspects": [s.value for s in incident.suspected_services],
                "signals": list(incident.trigger_signals),
            }

        # 4. Armed and incident opened: run frozen investigation pipeline + Ollama.
        detected_at = self._now_fn()
        case_id = f"live_{detected_at.strftime('%Y%m%dT%H%M%SZ')}"
        investigation_started = self._now_fn()
        llm_client = self._get_llm()
        result = run_investigation(
            backend=backend,
            case_id=case_id,
            llm_client=llm_client,
            settings=DEFAULT_SETTINGS,
            traces_dir=None,
            raw_log_dir=self.config.raw_log_dir,
            run_id=f"monitor_{case_id}",
        )
        diagnosis_ready = self._now_fn()

        diagnosis: Diagnosis | None = result.get("diagnosis")
        if diagnosis is None:
            return {"action": "no_diagnosis", "case_id": case_id}

        attempts = result.get("llm_attempts", []) or []
        llm_seconds = round(sum(float(a.get("latency_ms") or 0.0) for a in attempts) / 1000.0, 3)
        last_attempt = attempts[-1] if attempts else {}
        prompt_tokens = last_attempt.get("prompt_tokens")
        output_tokens = last_attempt.get("output_tokens")
        load_duration_ms = last_attempt.get("load_duration_ms")
        prompt_eval_duration_ms = last_attempt.get("prompt_eval_duration_ms")
        eval_duration_ms = last_attempt.get("eval_duration_ms")
        eval_tokens_per_sec = last_attempt.get("eval_tokens_per_sec")
        fallback_used = bool(result.get("fallback_used", False))
        gpu_placement = (
            query_ollama_gpu_placement(
                self._http_client,
                self.config.ollama_url,
                self.config.llm_model,
            )
            if self.config.llm_provider == "ollama"
            else None
        )

        baseline_end = min(win_end, incident.detected_at)
        baselines = compute_healthy_baselines(backend, win_start, baseline_end, self.detector_config)

        submitted_at = self._now_fn()
        timeline = {
            "detected_at": detected_at.isoformat(),
            "detector_onset_at": incident.detected_at.isoformat(),
            "investigation_started": investigation_started.isoformat(),
            "diagnosis_ready": diagnosis_ready.isoformat(),
            "submitted_at": submitted_at.isoformat(),
            "llm_seconds": llm_seconds,
            "prompt_tokens": prompt_tokens,
            "output_tokens": output_tokens,
            "load_duration_ms": load_duration_ms,
            "prompt_eval_duration_ms": prompt_eval_duration_ms,
            "eval_duration_ms": eval_duration_ms,
            "eval_tokens_per_sec": eval_tokens_per_sec,
            "gpu_placement": gpu_placement,
            "fallback_used": fallback_used,
        }
        created = self._post_diagnosis(diagnosis, baselines, timeline)
        approval_id = str(created["id"])

        self.active_approval_incident_id = approval_id
        self.armed = False
        self.warmup_consecutive_healthy = 0
        self._save_state()

        episode = {
            "event": "incident_submitted",
            "case_id": case_id,
            "approval_incident_id": approval_id,
            "action_hash": created.get("action_hash"),
            "window": [win_start.isoformat(), win_end.isoformat()],
            "detected_at": detected_at.isoformat(),
            "detector_onset_at": incident.detected_at.isoformat(),
            "investigation_started": investigation_started.isoformat(),
            "diagnosis_ready": diagnosis_ready.isoformat(),
            "submitted_at": submitted_at.isoformat(),
            "time_to_diagnosis_s": round((diagnosis_ready - investigation_started).total_seconds(), 3),
            "llm_seconds": llm_seconds,
            "time_to_submission_s": round((submitted_at - detected_at).total_seconds(), 3),
            "prompt_tokens": prompt_tokens,
            "output_tokens": output_tokens,
            "load_duration_ms": load_duration_ms,
            "prompt_eval_duration_ms": prompt_eval_duration_ms,
            "eval_duration_ms": eval_duration_ms,
            "eval_tokens_per_sec": eval_tokens_per_sec,
            "gpu_placement": gpu_placement,
            "fallback_used": fallback_used,
            "trigger_signals": list(incident.trigger_signals),
            "suspected_services": [s.value for s in incident.suspected_services],
            "category": diagnosis.root_cause_category.value,
            "affected_service": diagnosis.affected_service.value,
            "proposed_action": (
                diagnosis.proposed_action.action.value if diagnosis.proposed_action else None
            ),
            "confidence": diagnosis.confidence,
            "rule_evidence_score": diagnosis.rule_evidence_score,
            "needs_human_review": diagnosis.needs_human_review,
        }
        self._append_episode(episode)
        return {"action": "submitted", **episode}

    def run_loop(self, *, max_polls: int | None = None) -> list[dict[str, Any]]:
        """Run the 15s monitoring loop until `max_polls` or KeyboardInterrupt."""
        events: list[dict[str, Any]] = []
        polls = 0
        while max_polls is None or polls < max_polls:
            polls += 1
            try:
                outcome = self.step_once()
            except Exception as exc:  # pragma: no cover - defensive loop guard
                outcome = {"action": "error", "error": str(exc)}
            events.append(outcome)
            stamp = self._now_fn().strftime("%H:%M:%SZ")
            print(f"[live_monitor {stamp}] {json.dumps(outcome)}", flush=True)
            if max_polls is not None and polls >= max_polls:
                break
            self._sleep_fn(float(self.config.poll_interval_seconds))
        return events
