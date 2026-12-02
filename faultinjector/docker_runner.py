"""Safe Docker Compose subprocess wrapper scoped strictly to this project."""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

import httpx

# Only these compose services can ever be targeted by the injector.
ALLOWED_SERVICES = frozenset(
    {"postgres", "inventory", "payments", "checkout", "frontend", "loadgen"}
)

SERVICE_HEALTH_URLS: dict[str, str] = {
    "inventory": "http://localhost:8001/health",
    "payments": "http://localhost:8002/health",
    "checkout": "http://localhost:8003/health",
    "frontend": "http://localhost:8000/health",
}


def resolve_project_name(repo_root: Path) -> str:
    """Determine the Compose project name from env, .env, or folder name."""
    env_project = os.getenv("COMPOSE_PROJECT_NAME", "").strip()
    if env_project:
        return env_project

    dotenv_path = repo_root / ".env"
    if dotenv_path.exists():
        for line in dotenv_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("COMPOSE_PROJECT_NAME="):
                value = stripped.split("=", 1)[1].strip().strip("\"'")
                if value:
                    return value

    # Match Docker Compose v2 default normalization of the folder name.
    sanitized = re.sub(r"[^a-z0-9_-]", "", repo_root.name.lower())
    return sanitized or "agentic-sre"


class DockerComposeRunner:
    """Executes safe, project-scoped Docker Compose commands with timeouts."""

    def __init__(self, repo_root: Path, project_name: str | None = None) -> None:
        self.repo_root = repo_root
        self.compose_file = repo_root / "docker-compose.yml"
        self.project_name = project_name or resolve_project_name(repo_root)

    def _base_cmd(self, override_file: Path | None = None) -> list[str]:
        cmd = [
            "docker",
            "compose",
            "-p",
            self.project_name,
            "-f",
            str(self.compose_file),
        ]
        if override_file is not None:
            cmd.extend(["-f", str(override_file)])
        return cmd

    def _run(self, args: list[str], timeout_seconds: int = 60) -> subprocess.CompletedProcess[str]:
        # Always pass a fixed argument list with shell=False to prevent shell injection.
        result = subprocess.run(
            args,
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            shell=False,
            check=False,
        )
        if result.returncode != 0:
            stderr = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(f"Command failed ({' '.join(args)}): {stderr}")
        return result

    @staticmethod
    def _validate_service(service: str) -> None:
        if service not in ALLOWED_SERVICES:
            raise ValueError(f"Service '{service}' is not an allowed shop service.")

    def build_service(
        self, service: str, override_file: Path | None = None, timeout_seconds: int = 60
    ) -> None:
        """Rebuild a single service using Docker's layer cache."""
        self._validate_service(service)
        cmd = [*self._base_cmd(override_file), "build", service]
        self._run(cmd, timeout_seconds=timeout_seconds)

    def up_service(
        self, service: str, override_file: Path | None = None, timeout_seconds: int = 60
    ) -> None:
        """Recreate only the target service without blocking on dependent healthchecks."""
        self._validate_service(service)
        cmd = [
            *self._base_cmd(override_file),
            "up",
            "-d",
            "--no-deps",
            "--force-recreate",
            service,
        ]
        self._run(cmd, timeout_seconds=timeout_seconds)

    def reset_stack(self, timeout_seconds: int = 60) -> None:
        """Restore all services defined in the base docker-compose.yml."""
        cmd = [*self._base_cmd(None), "up", "-d"]
        self._run(cmd, timeout_seconds=timeout_seconds)

    def get_running_services(self) -> set[str]:
        """Return names of currently running compose services for this project."""
        cmd = [*self._base_cmd(None), "ps", "--services", "--status", "running"]
        result = self._run(cmd, timeout_seconds=15)
        return {line.strip() for line in result.stdout.splitlines() if line.strip()}

    def wait_until_healthy(
        self, timeout_seconds: int = 60, poll_interval: float = 2.0
    ) -> tuple[bool, dict[str, str]]:
        """Poll HTTP /health endpoints and compose status up to timeout_seconds (max 60s)."""
        capped_timeout = min(max(1, timeout_seconds), 60)
        deadline = time.monotonic() + capped_timeout
        last_status: dict[str, str] = {}

        while True:
            last_status = {}
            all_ok = True
            for service, url in SERVICE_HEALTH_URLS.items():
                try:
                    resp = httpx.get(url, timeout=2.0)
                    if resp.status_code == 200:
                        last_status[service] = "healthy"
                    else:
                        last_status[service] = f"http_{resp.status_code}"
                        all_ok = False
                except httpx.RequestError as exc:
                    last_status[service] = f"unreachable ({type(exc).__name__})"
                    all_ok = False

            try:
                running = self.get_running_services()
                for required in ("postgres", "loadgen"):
                    if required in running:
                        last_status[required] = "running"
                    else:
                        last_status[required] = "not_running"
                        all_ok = False
            except Exception as exc:
                last_status["compose_ps"] = f"error ({exc})"
                all_ok = False

            if all_ok:
                return True, last_status

            if time.monotonic() >= deadline:
                return False, last_status

            time.sleep(poll_interval)
