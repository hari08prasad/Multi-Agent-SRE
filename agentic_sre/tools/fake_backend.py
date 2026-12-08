"""File-based observability backend for recorded Phase 3 sample cases.

Reads only metrics.json, logs.jsonl, and changes.json inside a single opaque case
directory. Never reads manifest.json or external evaluation files.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from agentic_sre.models import ChangeEvent, LogEntry, MetricPoint, Service


def _coerce_service(service: Service | str) -> Service:
    """Convert a string or Service enum into a validated Service member."""
    if isinstance(service, Service):
        return service
    return Service(service)


class FakeBackend:
    """Read-only ObservabilityBackend backed by a recorded case directory."""

    def __init__(self, case_dir: Path) -> None:
        self.case_dir = Path(case_dir)
        if not self.case_dir.is_dir():
            raise FileNotFoundError(f"Case directory does not exist: {self.case_dir}")

        self._metrics: dict[str, dict[str, list[MetricPoint]]] = {}
        self._logs: list[LogEntry] = []
        self._changes: list[ChangeEvent] = []
        self._services: list[Service] = []
        self._time_range: tuple[datetime, datetime] | None = None

        self._load_metrics()
        self._load_logs()
        self._load_changes()

    def _load_metrics(self) -> None:
        metrics_path = self.case_dir / "metrics.json"
        raw = json.loads(metrics_path.read_text(encoding="utf-8"))
        services_data = raw.get("services", {})

        seen_services: list[Service] = []
        all_timestamps: list[datetime] = []

        for svc_name, metric_map in services_data.items():
            svc = _coerce_service(svc_name)
            seen_services.append(svc)
            parsed_map: dict[str, list[MetricPoint]] = {}
            for metric_name, points in metric_map.items():
                parsed_points = [MetricPoint.model_validate(pt) for pt in points]
                parsed_points.sort(key=lambda p: p.timestamp)
                parsed_map[metric_name] = parsed_points
                if parsed_points:
                    all_timestamps.append(parsed_points[0].timestamp)
                    all_timestamps.append(parsed_points[-1].timestamp)
            self._metrics[svc.value] = parsed_map

        self._services = seen_services or list(Service)
        if all_timestamps:
            self._time_range = (min(all_timestamps), max(all_timestamps))

    def _load_logs(self) -> None:
        logs_path = self.case_dir / "logs.jsonl"
        entries: list[LogEntry] = []
        for line in logs_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            entries.append(LogEntry.model_validate_json(stripped))
        entries.sort(key=lambda entry: entry.timestamp)
        self._logs = entries

    def _load_changes(self) -> None:
        changes_path = self.case_dir / "changes.json"
        raw = json.loads(changes_path.read_text(encoding="utf-8"))
        events = [ChangeEvent.model_validate(item) for item in raw.get("changes", [])]
        events.sort(key=lambda ev: ev.timestamp)
        self._changes = events

    def get_time_range(self) -> tuple[datetime, datetime]:
        """Return (start, end) timestamps covering the recorded case."""
        if self._time_range is None:
            raise ValueError(f"No metric timestamps found in case {self.case_dir.name}")
        return self._time_range

    def list_services(self) -> list[Service]:
        """Return all services present in this case."""
        return list(self._services)

    def get_metric(
        self,
        service: Service | str,
        name: str,
        start: datetime,
        end: datetime,
    ) -> list[MetricPoint]:
        """Return time-filtered metric points for `service` and `name`."""
        svc = _coerce_service(service)
        points = self._metrics.get(svc.value, {}).get(name, [])
        return [pt for pt in points if start <= pt.timestamp <= end]

    def get_logs(
        self,
        service: Service | str,
        start: datetime,
        end: datetime,
        level: str | None = None,
        limit: int = 200,
    ) -> list[LogEntry]:
        """Return time- and level-filtered log entries for `service`."""
        svc = _coerce_service(service)
        target_level = level.upper() if level else None
        matched = [
            entry
            for entry in self._logs
            if entry.service == svc
            and start <= entry.timestamp <= end
            and (target_level is None or entry.level.upper() == target_level)
        ]
        return matched[: max(0, limit)]

    def get_recent_changes(
        self,
        start: datetime,
        end: datetime,
    ) -> list[ChangeEvent]:
        """Return operational changes within [start, end], sorted by timestamp."""
        return [
            ev
            for ev in self._changes
            if start <= ev.timestamp <= end
        ]
