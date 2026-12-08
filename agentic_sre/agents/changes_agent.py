"""Read-only Changes Agent: lists deployments, config/env updates, and resource limit changes."""

from __future__ import annotations

from datetime import datetime, timedelta

from agentic_sre.models import Finding, Incident, Severity
from agentic_sre.tools.interfaces import ChangesReader


def analyze_changes(
    backend: ChangesReader,
    incident: Incident,
    start: datetime,
    end: datetime,
) -> list[Finding]:
    """Return chronological change context around `incident` (never proof by itself)."""
    cutoff = min(end, incident.detected_at + timedelta(seconds=30))
    events = backend.get_recent_changes(start, cutoff)
    events.sort(key=lambda ev: ev.timestamp)

    findings: list[Finding] = []
    for idx, ev in enumerate(events, start=1):
        delta_seconds = int((incident.detected_at - ev.timestamp).total_seconds())
        timing_note = (
            f"{delta_seconds}s before detection"
            if delta_seconds >= 0
            else f"{abs(delta_seconds)}s around detection"
        )
        findings.append(
            Finding(
                id=f"f_changes_{ev.service.value}_{ev.change_type}_{idx}",
                source_agent="changes_agent",
                service=ev.service,
                signal=f"change_{ev.change_type}",
                # Changes are always informational context, never proof on their own.
                severity=Severity.INFO,
                detail=(
                    f"Recent {ev.change_type} change on {ev.service.value} ({timing_note}): "
                    f"{ev.summary} (context only)."
                ),
                values={
                    "change_type": ev.change_type,
                    "summary": ev.summary,
                    "before": ev.before,
                    "after": ev.after,
                    "timestamp": ev.timestamp.isoformat(),
                    "context_only": True,
                },
            )
        )
    return findings
