# Build Progress Log

## Phase 1 — Repo Structure, Demo Shop App, Load Generator & JSON Logs

### What was built
- **Project scaffolding**: `.env.example`, `.gitignore`, `pyproject.toml`, `requirements-dev.txt`, `Makefile`, and `docker-compose.yml`.
- **Shared observability library (`services/common/`)**:
  - `logging_utils.py`: Single-line JSON stdout logger with `timestamp`, `service`, `level`, `message`, and `trace_id` backed by Python `contextvars`.
  - `metrics.py`: Per-service Prometheus `CollectorRegistry` exposing `http_requests_total`, `http_request_errors_total`, `http_request_duration_seconds`, `process_memory_bytes`, and `service_info`.
  - `app_factory.py`: Shared FastAPI builder that automatically attaches `/health`, `/version`, `/metrics`, and `X-Trace-ID` propagation middleware.
- **Demo "Shop" microservices (`services/`)**:
  - `postgres/init.sql`: Creates and seeds `products` and `orders` tables on first boot.
  - `inventory` (`:8001`): Lists products and reserves stock in Postgres (with an in-memory `USE_FAKE_DB` mode for fast unit tests).
  - `payments` (`:8002`): Authorizes simulated charges.
  - `checkout` (`:8003`): Orchestrates stock reservation + payment authorization + order persistence while forwarding `X-Trace-ID`.
  - `frontend` (`:8000`): Public gateway exposing `/`, `/products`, `/buy`, and `/orders`.
  - `loadgen`: Waits for `frontend` health and sends steady browse + purchase traffic every second.
- **Documentation & tests**: Initial `ARCHITECTURE.md`, `CONCEPTS.md`, `RUNBOOK.md`, and `tests/test_phase1_services.py`.

### Why it was designed this way
- **Shared `common` package**: Keeps observability identical across all 4 microservices so Prometheus and Loki can query every service with the exact same metric names and JSON keys in Phase 5.
- **Per-app `CollectorRegistry`**: Prevents duplicate metric registration errors when testing multiple FastAPI apps inside one `pytest` process.
- **`USE_FAKE_DB` + `TestClient` compatibility**: Lets beginners run the entire test suite in under a second without needing Docker or Postgres running, while still running real SQL against Postgres in Docker Compose.

## Phase 2 — Fault Injector & Evaluation Ground Truth

### What was built
- **Fault injector CLI (`faultinjector/`)**:
  - `models.py` & `registry.py`: Pydantic v2 schemas (`GroundTruthRecord`, `FaultSpec`, `ActiveFaultState`) and definitions for all 6 faults (`db_pool_exhaustion`, `memory_leak`, `crash_loop`, `slow_dependency`, `traffic_spike`, `bad_deploy_5xx`).
  - `docker_runner.py`: Project-scoped `docker compose` wrapper (`shell=False`, allowlisted services, 60s capped health polling).
  - `engine.py` & `cli.py`: `list`, `inject <fault_name>`, `status`, and `reset` commands generating temporary Compose overrides and restoring healthy `v1.0.0` baseline.
- **Minimal env-var fault hooks (`services/`)**: Added disabled-by-default fault toggles to `checkout` (bounded/leaked DB pool), `payments` (artificial delay and RSS memory leak), `inventory` (startup `DATABASE_URL` validation), and `frontend` (simulated v2 5xx rate).
- **Evaluation answer key (`ground_truth/`)**: Writes one validated JSON file per injection with `run_id`, `fault_name`, `injected_at`, `affected_service`, `root_cause`, `correct_fix`, `expected_symptoms`, and `reset_at` (updated on `reset`). Kept separate from agent code—agents in Phases 3+ must never read `ground_truth/`.
- **Tests & docs**: Added `tests/test_phase2_faultinjector.py` (unit tests with mocked Docker + optional `@pytest.mark.docker` test) and updated `docs/RUNBOOK.md`.

### Why it was designed this way
- **Compose overrides + env vars**: Keeps faults reversible via `reset` without mutating source code at runtime, and uses `--no-deps` during injection so deliberately unhealthy containers (like `crash_loop`) do not hang Compose startup.
- **Per-service targeted rebuilds**: Reuses Docker build cache and only rebuilds the single affected service when needed, keeping `inject` and `reset` fast.

### Phase 2 Quality Fixes
- **Time-based, traffic-independent `memory_leak`**: Moved `payments` memory growth to a background daemon thread (`1024 KiB` every `0.8s`) allocating non-zero resident pages (`bytearray(b"\x01") * size`) so `process_memory_bytes` and `docker stats` climb smoothly regardless of traffic. Raised `memory_leak` `mem_limit` (and `memswap_limit`) from `96m` to `160m` because the healthy `payments` baseline is ~64.5 MiB and needed headroom for a ~90s climb (~3 restarts in 5 minutes) instead of a ~20s crash loop.
- **Removed root-cause giveaway text across all 6 faults**: Replaced explicit fault terms (`leak`, `leaked`, `exhausted`, `simulated`, `bad deploy`, `slow dependency`, `crash-loop`) in service logs, HTTP error details, and extra fields with realistic operational messages (`"Response cache entry stored"`, `"Timed out waiting for database connection from pool"`, `"Upstream card processor response latency elevated"`, plain HTTP `500` `"Internal server error"`).
