"""Core fault injection, status, and baseline reset engine."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from faultinjector.docker_runner import DockerComposeRunner
from faultinjector.models import ActiveFaultState, FaultSpec, GroundTruthRecord
from faultinjector.registry import get_fault, list_faults


class ComposeRunnerProtocol(Protocol):
    """Minimal interface expected from a Docker Compose runner (easy to mock in tests)."""

    project_name: str

    def build_service(
        self, service: str, override_file: Path | None = None, timeout_seconds: int = 60
    ) -> None: ...

    def up_service(
        self, service: str, override_file: Path | None = None, timeout_seconds: int = 60
    ) -> None: ...

    def reset_stack(self, timeout_seconds: int = 60) -> None: ...

    def wait_until_healthy(
        self, timeout_seconds: int = 60, poll_interval: float = 2.0
    ) -> tuple[bool, dict[str, str]]: ...


def render_compose_override_yaml(spec: FaultSpec) -> str:
    """Build a small Docker Compose override YAML string for one fault."""
    service = spec.target_compose_service
    lines = ["services:", f"  {service}:"]
    if spec.image_version:
        lines.append(f"    image: agentic-sre/{service}:{spec.image_version}")
    if spec.mem_limit:
        lines.append(f"    mem_limit: {spec.mem_limit}")
    if spec.memswap_limit:
        lines.append(f"    memswap_limit: {spec.memswap_limit}")
    if spec.env_overrides:
        lines.append("    environment:")
        for key, value in spec.env_overrides.items():
            # Quote values safely so numbers/booleans are passed as strings to Docker.
            escaped = value.replace('"', '\\"')
            lines.append(f'      {key}: "{escaped}"')
    return "\n".join(lines) + "\n"


class FaultInjector:
    """Coordinates Compose overrides, Docker updates, and ground-truth files."""

    def __init__(
        self,
        repo_root: Path | None = None,
        ground_truth_dir: Path | None = None,
        state_dir: Path | None = None,
        runner: ComposeRunnerProtocol | None = None,
    ) -> None:
        self.repo_root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
        self.ground_truth_dir = ground_truth_dir or (self.repo_root / "ground_truth")
        self.state_dir = state_dir or (self.repo_root / "faultinjector")
        self.override_file = self.state_dir / ".compose.override.yml"
        self.active_state_file = self.state_dir / ".active_fault.json"
        self.runner: ComposeRunnerProtocol = runner or DockerComposeRunner(self.repo_root)

    def available_faults(self) -> list[FaultSpec]:
        """Return all registered faults."""
        return list_faults()

    def get_active_state(self) -> ActiveFaultState | None:
        """Load active fault metadata if a fault is currently injected."""
        if not self.active_state_file.exists():
            return None
        return ActiveFaultState.model_validate_json(
            self.active_state_file.read_text(encoding="utf-8")
        )

    def inject(self, fault_name: str, skip_build: bool = False) -> tuple[GroundTruthRecord, Path]:
        """Apply one fault via Compose override and write its ground-truth JSON file."""
        spec = get_fault(fault_name)
        existing = self.get_active_state()
        if existing is not None:
            raise RuntimeError(
                f"Fault '{existing.fault_name}' (run_id={existing.run_id}) is already active. "
                "Run 'reset' before injecting another fault."
            )

        self.ground_truth_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Write temporary compose override for only the target service.
        override_yaml = render_compose_override_yaml(spec)
        self.override_file.write_text(override_yaml, encoding="utf-8")

        target_service = spec.target_compose_service
        if spec.rebuild_service and not skip_build:
            self.runner.build_service(
                target_service, override_file=self.override_file, timeout_seconds=60
            )
        self.runner.up_service(
            target_service, override_file=self.override_file, timeout_seconds=60
        )

        now = datetime.now(timezone.utc)
        run_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}_{spec.name}_{uuid.uuid4().hex[:6]}"
        record = GroundTruthRecord(
            run_id=run_id,
            fault_name=spec.name,
            injected_at=now,
            affected_service=spec.affected_service,
            root_cause=spec.root_cause,
            correct_fix=spec.correct_fix,
            expected_symptoms=list(spec.expected_symptoms),
            reset_at=None,
        )

        gt_path = self.ground_truth_dir / f"{run_id}.json"
        gt_path.write_text(record.model_dump_json(indent=2) + "\n", encoding="utf-8")

        active_state = ActiveFaultState(
            run_id=run_id,
            fault_name=spec.name,
            affected_service=spec.affected_service,
            injected_at=now,
            ground_truth_file=str(gt_path),
        )
        self.active_state_file.write_text(
            active_state.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        return record, gt_path

    def status(self) -> dict[str, Any]:
        """Return whether a fault is active and how long it has been running."""
        active = self.get_active_state()
        if active is None:
            return {"active": False, "message": "No active fault (baseline healthy)."}

        now = datetime.now(timezone.utc)
        elapsed_seconds = max(0, int((now - active.injected_at).total_seconds()))
        return {
            "active": True,
            "run_id": active.run_id,
            "fault_name": active.fault_name,
            "affected_service": active.affected_service,
            "injected_at": active.injected_at.isoformat(),
            "elapsed_seconds": elapsed_seconds,
            "ground_truth_file": active.ground_truth_file,
        }

    def reset(self, timeout_seconds: int = 60) -> dict[str, Any]:
        """Restore baseline v1 services, wait for health, and stamp reset_at."""
        capped_timeout = min(max(1, timeout_seconds), 60)
        if self.override_file.exists():
            self.override_file.unlink()

        self.runner.reset_stack(timeout_seconds=capped_timeout)
        healthy, health_details = self.runner.wait_until_healthy(
            timeout_seconds=capped_timeout
        )

        reset_time = datetime.now(timezone.utc)
        active = self.get_active_state()
        updated_gt_path: str | None = None
        if active is not None:
            gt_path = Path(active.ground_truth_file)
            if gt_path.exists():
                record = GroundTruthRecord.model_validate_json(
                    gt_path.read_text(encoding="utf-8")
                )
                record = record.model_copy(update={"reset_at": reset_time})
                gt_path.write_text(record.model_dump_json(indent=2) + "\n", encoding="utf-8")
                updated_gt_path = str(gt_path)
            if healthy and self.active_state_file.exists():
                self.active_state_file.unlink()

        if not healthy:
            raise TimeoutError(
                f"Timed out after {capped_timeout}s waiting for services to become healthy: "
                f"{health_details}"
            )

        if self.active_state_file.exists():
            self.active_state_file.unlink()

        return {
            "status": "healthy",
            "reset_at": reset_time.isoformat(),
            "services": health_details,
            "ground_truth_file": updated_gt_path,
        }
