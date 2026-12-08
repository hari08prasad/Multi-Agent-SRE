"""Read-only Logs Agent: summarizes log levels, status codes, normalized errors, exceptions, and trace IDs."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta

from agentic_sre.models import Finding, Incident, Severity
from agentic_sre.tools.interfaces import LogsReader

_PREFETCH_ID_RE = re.compile(r"\b(?:ord|tx)_[0-9a-zA-Z]+\b")
_HEX_ID_RE = re.compile(r"\b[0-9a-fA-F]{8,}\b")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


def normalize_log_message(message: str) -> str:
    """Strip variable numbers and transaction/hex IDs so repeated errors group cleanly."""
    normalized = _PREFETCH_ID_RE.sub("<id>", message)
    normalized = _HEX_ID_RE.sub("<id>", normalized)
    normalized = _NUM_RE.sub("<n>", normalized)
    return normalized


def extract_last_exception_line(traceback_text: str) -> str:
    """Extract only the final exception line from a Python traceback string."""
    lines = [line.strip() for line in traceback_text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def analyze_logs(
    backend: LogsReader,
    incident: Incident,
    start: datetime,
    end: datetime,
    limit_per_service: int = 500,
) -> list[Finding]:
    """Summarize service logs during the incident window into structured Findings."""
    findings: list[Finding] = []
    window_start = max(start, incident.detected_at - timedelta(seconds=30))

    for svc in backend.list_services():
        entries = backend.get_logs(svc, window_start, end, level=None, limit=limit_per_service)
        if not entries:
            continue

        level_counts: Counter[str] = Counter()
        status_counts: Counter[str] = Counter()
        normalized_errors: Counter[str] = Counter()
        exception_lines: Counter[str] = Counter()
        sample_traces: list[str] = []

        for entry in entries:
            lvl = entry.level.upper()
            level_counts[lvl] += 1

            if entry.status_code is not None:
                status_counts[str(entry.status_code)] += 1

            is_error_or_warn = lvl in {"ERROR", "WARNING", "CRITICAL"} or (
                entry.status_code is not None and entry.status_code >= 500
            )
            if is_error_or_warn:
                normalized_errors[normalize_log_message(entry.message)] += 1
                if entry.trace_id and entry.trace_id != "-" and entry.trace_id not in sample_traces:
                    if len(sample_traces) < 5:
                        sample_traces.append(entry.trace_id)

            if entry.exception:
                last_line = extract_last_exception_line(entry.exception)
                if last_line:
                    exception_lines[last_line] += 1

        error_total = level_counts.get("ERROR", 0) + level_counts.get("CRITICAL", 0)
        warn_total = level_counts.get("WARNING", 0)
        top_messages = [
            {"message": msg, "count": cnt}
            for msg, cnt in normalized_errors.most_common(3)
        ]
        top_exceptions = [
            {"exception": exc, "type": exc.split(":", 1)[0].strip(), "count": cnt}
            for exc, cnt in exception_lines.most_common(3)
        ]

        if error_total > 0 or warn_total > 0:
            top_msg_text = top_messages[0]["message"] if top_messages else "anomalous log entries"
            exc_suffix = (
                f"; exception {top_exceptions[0]['exception']}" if top_exceptions else ""
            )
            findings.append(
                Finding(
                    id=f"f_logs_{svc.value}_errors",
                    source_agent="logs_agent",
                    service=svc,
                    signal="log_errors" if error_total > 0 else "log_warnings",
                    severity=Severity.CRITICAL if error_total >= 5 else Severity.WARNING,
                    detail=(
                        f"{svc.value} logged {error_total} ERROR and {warn_total} WARNING "
                        f"entries; top pattern '{top_msg_text}'{exc_suffix}."
                    ),
                    values={
                        "level_counts": dict(level_counts),
                        "status_codes": dict(status_counts),
                        "top_normalized_messages": top_messages,
                        "exceptions": top_exceptions,
                        "sample_trace_ids": sample_traces,
                    },
                )
            )
        elif svc in incident.suspected_services or len(entries) >= 25:
            # Capture normal-level volume and trace context (useful for traffic surge cases).
            info_traces = [
                e.trace_id for e in entries[:5] if e.trace_id and e.trace_id != "-"
            ]
            findings.append(
                Finding(
                    id=f"f_logs_{svc.value}_summary",
                    source_agent="logs_agent",
                    service=svc,
                    signal="log_volume",
                    severity=Severity.INFO,
                    detail=(
                        f"{svc.value} recorded {len(entries)} log lines with "
                        f"status distribution {dict(status_counts)} and zero ERROR logs."
                    ),
                    values={
                        "level_counts": dict(level_counts),
                        "status_codes": dict(status_counts),
                        "top_normalized_messages": [],
                        "exceptions": [],
                        "sample_trace_ids": info_traces[:5],
                    },
                )
            )

    return findings
