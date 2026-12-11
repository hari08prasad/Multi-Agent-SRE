"""Action runners for Phase 4 safe execution (FakeRunner for tests, DockerComposeRunner in Stage B)."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

from agentic_sre.models import ActionType, Service
from approval_service.config import (
    ACTIONABLE_SERVICES,
    COMPOSE_PROJECT_NAME,
    DEFAULT_BASE_COMPOSE_PATH,
    DEFAULT_SERVICE_PORTS,
    MAX_SCALE_REPLICAS,
)
from approval_service.models import ExecutionResult
from approval_service.security import SafetyError, validate_action_and_service


@runtime_checkable
class ActionRunner(Protocol):
    """Interface implemented by FakeRunner (tests) and DockerComposeRunner (live Docker)."""

    def service_exists(self, service: Service) -> bool:
        """Return True if the target service exists in the managed compose stack."""
        ...

    def build_command_preview(
        self,
        action: ActionType,
        target_service: Service,
        parameters: dict[str, Any] | None = None,
    ) -> list[str]:
        """Return the exact argument list that would be executed (never shell=True)."""
        ...

    def execute(
        self,
        action: ActionType,
        target_service: Service,
        parameters: dict[str, Any] | None = None,
        dry_run: bool = False,
        timeout_seconds: int = 90,
    ) -> ExecutionResult:
        """Execute one allowlisted action (or simulate it if dry_run=True)."""
        ...


def build_compose_command(
    action: ActionType,
    target_service: Service,
    parameters: dict[str, Any] | None = None,
    project_name: str = COMPOSE_PROJECT_NAME,
    base_compose_path: Path = DEFAULT_BASE_COMPOSE_PATH,
    max_scale_replicas: int = MAX_SCALE_REPLICAS,
) -> list[str]:
    """Build a shell=False argument list from validated enums only (no free text)."""
    action_enum, svc_enum, clean_params = validate_action_and_service(
        action=action,
        target_service=target_service,
        parameters=parameters,
        max_scale_replicas=max_scale_replicas,
    )
    compose_str = str(base_compose_path)
    svc_str = svc_enum.value

    if action_enum == ActionType.RESTART_SERVICE:
        return ["docker", "compose", "-p", project_name, "restart", svc_str]

    if action_enum == ActionType.ROLLBACK_DEPLOYMENT:
        # Uses ONLY the base docker-compose.yml (no override file) and recreates one service.
        return [
            "docker",
            "compose",
            "-p",
            project_name,
            "-f",
            compose_str,
            "up",
            "-d",
            "--no-deps",
            "--force-recreate",
            svc_str,
        ]

    if action_enum == ActionType.SCALE_SERVICE:
        replicas = int(clean_params.get("replicas", 2))
        return [
            "docker",
            "compose",
            "-p",
            project_name,
            "-f",
            compose_str,
            "up",
            "-d",
            "--no-deps",
            "--scale",
            f"{svc_str}={replicas}",
            svc_str,
        ]

    # ActionType.CLEAR_CACHE has no external cache container in the demo shop.
    return []


class FakeRunner:
    """In-memory deterministic ActionRunner for unit tests (no Docker required)."""

    def __init__(
        self,
        existing_services: set[Service] | None = None,
        cache_supported_services: set[Service] | None = None,
        health_after_action: bool | dict[Service, bool] = True,
        fail_actions: set[tuple[ActionType, Service]] | None = None,
        base_compose_path: Path = DEFAULT_BASE_COMPOSE_PATH,
        project_name: str = COMPOSE_PROJECT_NAME,
        max_scale_replicas: int = MAX_SCALE_REPLICAS,
    ) -> None:
        self.existing_services = (
            set(existing_services) if existing_services is not None else set(ACTIONABLE_SERVICES)
        )
        self.cache_supported_services = set(cache_supported_services or set())
        self.health_after_action = health_after_action
        self.fail_actions = set(fail_actions or set())
        self.base_compose_path = base_compose_path
        self.project_name = project_name
        self.max_scale_replicas = max_scale_replicas
        self.executed_calls: list[dict[str, Any]] = []

    def service_exists(self, service: Service) -> bool:
        return service in self.existing_services

    def build_command_preview(
        self,
        action: ActionType,
        target_service: Service,
        parameters: dict[str, Any] | None = None,
    ) -> list[str]:
        return build_compose_command(
            action=action,
            target_service=target_service,
            parameters=parameters,
            project_name=self.project_name,
            base_compose_path=self.base_compose_path,
            max_scale_replicas=self.max_scale_replicas,
        )

    def _is_healthy_after(self, service: Service) -> bool:
        if isinstance(self.health_after_action, dict):
            return bool(self.health_after_action.get(service, True))
        return bool(self.health_after_action)

    def execute(
        self,
        action: ActionType,
        target_service: Service,
        parameters: dict[str, Any] | None = None,
        dry_run: bool = False,
        timeout_seconds: int = 90,
    ) -> ExecutionResult:
        started_at = datetime.now(timezone.utc)
        action_enum, svc_enum, clean_params = validate_action_and_service(
            action=action,
            target_service=target_service,
            parameters=parameters,
            max_scale_replicas=self.max_scale_replicas,
        )

        # Preconditions enforced even in FakeRunner so tests catch violations early.
        if not self.service_exists(svc_enum):
            raise SafetyError(f"Precondition failed: service '{svc_enum.value}' does not exist.")

        if action_enum == ActionType.ROLLBACK_DEPLOYMENT and not self.base_compose_path.is_file():
            raise SafetyError(
                f"Precondition failed: base compose file not found at '{self.base_compose_path}'."
            )

        cmd_preview = self.build_command_preview(action_enum, svc_enum, clean_params)

        if dry_run:
            finished_at = datetime.now(timezone.utc)
            self.executed_calls.append(
                {
                    "action": action_enum,
                    "service": svc_enum,
                    "parameters": clean_params,
                    "dry_run": True,
                    "command": cmd_preview,
                }
            )
            return ExecutionResult(
                success=True,
                supported=True,
                dry_run=True,
                action=action_enum,
                target_service=svc_enum.value,
                message=(
                    f"[DRY RUN] Would run {action_enum.value} on '{svc_enum.value}' "
                    f"(timeout={timeout_seconds}s)."
                ),
                started_at=started_at,
                finished_at=finished_at,
                details={"command": cmd_preview, "parameters": clean_params},
            )

        self.executed_calls.append(
            {
                "action": action_enum,
                "service": svc_enum,
                "parameters": clean_params,
                "dry_run": False,
                "command": cmd_preview,
            }
        )

        if action_enum == ActionType.CLEAR_CACHE and svc_enum not in self.cache_supported_services:
            finished_at = datetime.now(timezone.utc)
            return ExecutionResult(
                success=False,
                supported=False,
                dry_run=False,
                action=action_enum,
                target_service=svc_enum.value,
                message=(
                    f"not supported: '{svc_enum.value}' does not expose a clearable cache."
                ),
                started_at=started_at,
                finished_at=finished_at,
                details={"reason": "no_cache_configured"},
            )

        if (action_enum, svc_enum) in self.fail_actions:
            finished_at = datetime.now(timezone.utc)
            return ExecutionResult(
                success=False,
                supported=True,
                dry_run=False,
                action=action_enum,
                target_service=svc_enum.value,
                message=f"Simulated execution failure for {action_enum.value} on '{svc_enum.value}'.",
                started_at=started_at,
                finished_at=finished_at,
                details={"command": cmd_preview},
            )

        if not self._is_healthy_after(svc_enum):
            finished_at = datetime.now(timezone.utc)
            return ExecutionResult(
                success=False,
                supported=True,
                dry_run=False,
                action=action_enum,
                target_service=svc_enum.value,
                message=(
                    f"{action_enum.value} completed on '{svc_enum.value}', "
                    f"but /health did not pass within {timeout_seconds}s."
                ),
                started_at=started_at,
                finished_at=finished_at,
                details={"command": cmd_preview, "health_passed": False},
            )

        details: dict[str, Any] = {
            "command": cmd_preview,
            "parameters": clean_params,
            "health_passed": True,
        }
        if action_enum == ActionType.ROLLBACK_DEPLOYMENT:
            details["compose_file"] = str(self.base_compose_path)
            details["override_file_used"] = False
        elif action_enum == ActionType.SCALE_SERVICE:
            details["replicas"] = clean_params.get("replicas", 2)
            details["scaling_note"] = (
                "Base docker-compose.yml binds fixed host ports (8000-8003) and container_name; "
                "real Docker multi-replica scaling is blocked unless host ports are removed and "
                "a load balancer is used, and scaling cannot fix code bugs, leaks, or bad config."
            )

        finished_at = datetime.now(timezone.utc)
        return ExecutionResult(
            success=True,
            supported=True,
            dry_run=False,
            action=action_enum,
            target_service=svc_enum.value,
            message=f"{action_enum.value} succeeded on '{svc_enum.value}' and /health is OK.",
            started_at=started_at,
            finished_at=finished_at,
            details=details,
        )


def _run_docker_cmd(
    args: list[str],
    cwd: Path,
    timeout_seconds: int = 30,
) -> subprocess.CompletedProcess[str]:
    """Run a docker/compose command safely with shell=False and a strict timeout."""
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_seconds,
        shell=False,
        check=False,
    )


def inspect_project_containers(
    service: str,
    project_name: str = COMPOSE_PROJECT_NAME,
    cwd: Path | None = None,
    timeout_seconds: int = 15,
) -> list[dict[str, Any]]:
    """Return docker inspect payloads ONLY for containers carrying the expected compose project label."""
    work_dir = cwd or DEFAULT_BASE_COMPOSE_PATH.parent
    ps = _run_docker_cmd(
        [
            "docker",
            "ps",
            "-a",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project_name}",
            "--filter",
            f"label=com.docker.compose.service={service}",
        ],
        cwd=work_dir,
        timeout_seconds=timeout_seconds,
    )
    if ps.returncode != 0:
        return []
    ids = [line.strip() for line in ps.stdout.splitlines() if line.strip()]
    if not ids:
        return []

    insp = _run_docker_cmd(["docker", "inspect", *ids], cwd=work_dir, timeout_seconds=timeout_seconds)
    if insp.returncode != 0:
        return []
    try:
        items = json.loads(insp.stdout)
    except json.JSONDecodeError:
        return []

    verified: list[dict[str, Any]] = []
    for item in items:
        labels = item.get("Config", {}).get("Labels", {}) or {}
        if (
            labels.get("com.docker.compose.project") == project_name
            and labels.get("com.docker.compose.service") == service
        ):
            verified.append(item)
    return verified


def get_container_restart_count(
    service: str,
    project_name: str = COMPOSE_PROJECT_NAME,
    cwd: Path | None = None,
) -> int | None:
    """Return current Docker RestartCount for one compose-labeled service container."""
    items = inspect_project_containers(service=service, project_name=project_name, cwd=cwd)
    if not items:
        return None
    return int(items[0].get("RestartCount", 0))


class DockerComposeRunner:
    """Real ActionRunner targeting ONLY compose project 'agentic-sre' containers."""

    def __init__(
        self,
        base_compose_path: Path = DEFAULT_BASE_COMPOSE_PATH,
        project_name: str = COMPOSE_PROJECT_NAME,
        max_scale_replicas: int = MAX_SCALE_REPLICAS,
        service_health_urls: dict[str, str] | None = None,
    ) -> None:
        self.base_compose_path = base_compose_path
        self.project_name = project_name
        self.max_scale_replicas = max_scale_replicas
        self.work_dir = base_compose_path.parent
        self.service_health_urls = service_health_urls or {
            svc: f"http://127.0.0.1:{port}/health"
            for svc, port in DEFAULT_SERVICE_PORTS.items()
        }

    def service_exists(self, service: Service) -> bool:
        if service not in ACTIONABLE_SERVICES:
            return False
        containers = inspect_project_containers(
            service=service.value,
            project_name=self.project_name,
            cwd=self.work_dir,
        )
        return len(containers) > 0

    def build_command_preview(
        self,
        action: ActionType,
        target_service: Service,
        parameters: dict[str, Any] | None = None,
    ) -> list[str]:
        return build_compose_command(
            action=action,
            target_service=target_service,
            parameters=parameters,
            project_name=self.project_name,
            base_compose_path=self.base_compose_path,
            max_scale_replicas=self.max_scale_replicas,
        )

    def _wait_for_health(self, service: Service, timeout_seconds: int) -> tuple[bool, str]:
        url = self.service_health_urls.get(service.value)
        if not url:
            return False, f"No health URL configured for '{service.value}'."
        deadline = time.monotonic() + max(5, timeout_seconds)
        last_err = "not polled yet"
        while time.monotonic() < deadline:
            try:
                resp = httpx.get(url, timeout=3.0)
                if resp.status_code == 200:
                    return True, "HTTP 200"
                last_err = f"HTTP {resp.status_code}"
            except httpx.RequestError as exc:
                last_err = str(exc)
            time.sleep(2.0)
        return False, f"Timed out after {timeout_seconds}s ({last_err})"

    def execute(
        self,
        action: ActionType,
        target_service: Service,
        parameters: dict[str, Any] | None = None,
        dry_run: bool = False,
        timeout_seconds: int = 90,
    ) -> ExecutionResult:
        started_at = datetime.now(timezone.utc)
        action_enum, svc_enum, clean_params = validate_action_and_service(
            action=action,
            target_service=target_service,
            parameters=parameters,
            max_scale_replicas=self.max_scale_replicas,
        )

        containers = inspect_project_containers(
            service=svc_enum.value,
            project_name=self.project_name,
            cwd=self.work_dir,
        )
        if not containers:
            raise SafetyError(
                f"Precondition failed: no container with label "
                f"com.docker.compose.project={self.project_name} found for '{svc_enum.value}'."
            )

        if action_enum == ActionType.ROLLBACK_DEPLOYMENT and not self.base_compose_path.is_file():
            raise SafetyError(
                f"Precondition failed: base compose file not found at '{self.base_compose_path}'."
            )

        cmd = self.build_command_preview(action_enum, svc_enum, clean_params)

        if dry_run:
            finished_at = datetime.now(timezone.utc)
            return ExecutionResult(
                success=True,
                supported=True,
                dry_run=True,
                action=action_enum,
                target_service=svc_enum.value,
                message=(
                    f"[DRY RUN] Would run {' '.join(cmd) if cmd else action_enum.value} "
                    f"on project '{self.project_name}' (timeout={timeout_seconds}s)."
                ),
                started_at=started_at,
                finished_at=finished_at,
                details={
                    "command": cmd,
                    "parameters": clean_params,
                    "compose_project": self.project_name,
                },
            )

        if action_enum == ActionType.CLEAR_CACHE:
            finished_at = datetime.now(timezone.utc)
            return ExecutionResult(
                success=False,
                supported=False,
                dry_run=False,
                action=action_enum,
                target_service=svc_enum.value,
                message=f"not supported: '{svc_enum.value}' has no external/clearable cache.",
                started_at=started_at,
                finished_at=finished_at,
                details={"reason": "no_cache_configured"},
            )

        res = _run_docker_cmd(cmd, cwd=self.work_dir, timeout_seconds=timeout_seconds)
        if res.returncode != 0:
            finished_at = datetime.now(timezone.utc)
            err_text = (res.stderr or res.stdout or "").strip()[-400:]
            extra = {}
            if action_enum == ActionType.SCALE_SERVICE:
                extra["scaling_note"] = (
                    "Base docker-compose.yml binds fixed host ports (8000-8003) and container_name; "
                    "scaling >1 replica conflicts unless host ports/container_name are removed."
                )
            return ExecutionResult(
                success=False,
                supported=True,
                dry_run=False,
                action=action_enum,
                target_service=svc_enum.value,
                message=f"Command failed (rc={res.returncode}): {err_text}",
                started_at=started_at,
                finished_at=finished_at,
                details={"command": cmd, "returncode": res.returncode, **extra},
            )

        health_ok, health_detail = self._wait_for_health(svc_enum, timeout_seconds=timeout_seconds)
        finished_at = datetime.now(timezone.utc)
        details: dict[str, Any] = {
            "command": cmd,
            "parameters": clean_params,
            "compose_project": self.project_name,
            "health_passed": health_ok,
            "health_detail": health_detail,
        }
        if action_enum == ActionType.ROLLBACK_DEPLOYMENT:
            details["compose_file"] = str(self.base_compose_path)
            details["override_file_used"] = False

        if not health_ok:
            return ExecutionResult(
                success=False,
                supported=True,
                dry_run=False,
                action=action_enum,
                target_service=svc_enum.value,
                message=(
                    f"{action_enum.value} ran for '{svc_enum.value}', "
                    f"but /health check failed: {health_detail}"
                ),
                started_at=started_at,
                finished_at=finished_at,
                details=details,
            )

        return ExecutionResult(
            success=True,
            supported=True,
            dry_run=False,
            action=action_enum,
            target_service=svc_enum.value,
            message=f"{action_enum.value} succeeded on '{svc_enum.value}' ({health_detail}).",
            started_at=started_at,
            finished_at=finished_at,
            details=details,
        )
