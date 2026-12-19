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
- **Removed root-cause giveaway text across all 6 faults**: Replaced explicit fault terms (`leak`, `leaked`, `exhausted`, `injected`, `fault`, `simulated`, `chaos`) in service logs, HTTP error details, and extra fields with realistic operational messages (`"Response cache entry stored"`, `"Timed out waiting for database connection from pool"`, `"Upstream card processor response latency elevated"`, plain HTTP `500` `"Internal server error"`).

## Phase 3 — Read-Only Investigation Agents & LangGraph Coordinator

### What was built
- **Strict schemas & config (`agentic_sre/models.py`, `agentic_sre/config.py`)**: Pydantic v2 models (`Incident`, `Finding`, `EvidenceItem`, `ProposedAction`, `Diagnosis`) with enums for `Service`, `RootCauseCategory`, and the 4 allowlisted `ActionType` values (`restart_service`, `rollback_deployment`, `scale_service`, `clear_cache`).
- **Tool interfaces & offline sample data (`agentic_sre/tools/`, `agentic_sre/data/`)**: Read-only `Protocol` interfaces (`MetricsReader`, `LogsReader`, `ChangesReader`, `ObservabilityBackend`), `FakeBackend`, and deterministic generator `make_fixtures.py` producing 57 opaque 10-minute cases across DEV (seeds 1–3, 3 decoys, 1 noisy-healthy, 1 overlapping) and HELD-OUT (seeds 11–15 + 3 healthy baselines) with top-level JSON logs matching `JsonLogFormatter` and zero cause words.
- **Detector & specialist agents (`agentic_sre/agents/`)**: Explainable rule-based `detector.py` (with per-suspect anomaly scores, onset timestamps, and dependency-chain propagation ranking), `metrics_agent.py` (error rate, p95 latency, restarts, memory slope/% limit, request-rate jump), `logs_agent.py` (level/status counts, normalized errors, last-line exception extraction, trace IDs), and `changes_agent.py` (chronological context only).
- **LLM abstraction, baselines & traces (`agentic_sre/llm/`, `agentic_sre/graph.py`, `agentic_sre/cli.py`)**: `LLMClient` protocol with deterministic `MockLLMClient` (evidence-strength + margin confidence) and optional `OllamaLLMClient`, wired into `detect -> [metrics_agent, logs_agent, changes_agent] -> coordinator -> validate` plus `--mode single` and `--mode threshold` baselines, `--verbose`, and per-step traces in `agentic_sre/data/traces/<case>.jsonl`.

### Why it was designed this way
- **Protocol-based tool layer**: Keeps agents decoupled from file fixtures so Phase 5 can plug in Prometheus, Loki, and Docker/cAdvisor without changing agent logic.
- **Deterministic mock + strict validation**: Lets tests and CI run offline with zero API keys while guaranteeing every diagnosis cites real `Finding` IDs and only allowlisted actions.
- **Configurable `--agents` flag**: Enables Phase 6 ablation runs comparing full vs. partial agent configurations.

## Phase 3C — Live Docker Real-Data Capture & Giveaway Audit

### What was built
- **Env-var giveaway audit**: Renamed giveaway fault knobs in `faultinjector/registry.py` and `services/` (`FAULT_LEAK_DB_CONNECTIONS` -> `DB_POOL_RETAIN_CONNECTIONS`, `FAULT_MEMORY_LEAK` -> `RESPONSE_CACHE_ENABLED`, `MEMORY_LEAK_CHUNK_KB` -> `RESPONSE_CACHE_BLOCK_KB`, `MEMORY_LEAK_INTERVAL_SECONDS` -> `RESPONSE_CACHE_INTERVAL_SECONDS`, `ARTIFICIAL_DELAY_MS` -> `PAYMENT_GATEWAY_DELAY_MS`, `FAULT_ERROR_RATE` -> `PURCHASE_ERROR_RATE`).
- **Read-only live capture script (`scripts/capture_case.py`)**: Records ~2 min healthy baseline, injects via `faultinjector`, records ~4 min (5 min for `memory_leak`) using `/metrics`, `docker inspect`, `docker logs` (all `WARNING`/`ERROR` kept; `INFO` sampled <= 2 per service per 15s bucket), and `docker stats`, then resets via `faultinjector`. Redacts any accidental cause words and logs redaction counts.
- **Real dataset (`agentic_sre/data/cases_real/`, `manifest_real.json`)**: Captured 14 live cases (`real_01`–`real_14`: 2 runs of all 6 faults + 2 healthy baselines). All 14/14 (`6/6` `real_dev` + `8/8` `real_held_out`) were detected and diagnosed accurately with 0 banned cause-word hits.

### Why it was designed this way
- **Outside `agentic_sre/`**: Keeps `agentic_sre` completely free of `docker`, `subprocess`, and `scripts` imports (verified by unit tests).
- **Exact synthetic format parity**: Uses the same `metrics.json`, `logs.jsonl`, and `changes.json` schemas so `FakeBackend` and the LangGraph agents run identically on synthetic and real Docker captures.

## Phase 3D — Hardening: Latency Histogram, Harder Real Cases & Confidence Calibration

### What was built
- **Finer latency histogram (`services/common/metrics.py`)**: Replaced coarse `(..., 1.0, 2.5, 5.0)` buckets with 16 finer buckets (`0.005` through `10.0`), bringing real `2.5s` fault p95 readings from `~4.85s` down to `~2.97s`.
- **Expanded real dataset (`scripts/capture_case.py`, `agentic_sre/data/manifest_real.json`)**: Pre-committed `manifest_real.json` with 26 real cases (14 re-captured standard/healthy + 4 benign + 4 decoy + 4 lower-intensity variants), all captured sequentially with zero cause-word redactions.
- **Calibrated non-saturated confidence (`agentic_sre/llm/mock.py`)**: Tuned on synthetic DEV only using signal strength, top-two hypothesis margin, runtime source agreement (`metrics`/`logs`), and change fit/distraction penalty (`0.631–0.899` across standard/decoy/overlapping cases).

### Why it was designed this way
- **Pre-committed ground truth**: Locking `manifest_real.json` before capture prevents post-hoc label adjustments, and leaving `p95_latency_threshold_seconds=1.0` untouched exposes real sensitivity limits honestly (`variant_slow_dependency_800ms` missed at `0.972s` p95).

## Phase 3E — Real Local LLM Evaluation (`Ollama`)

### What was built

- **Ollama structured-output client (`agentic_sre/llm/ollama.py`, `base.py`, `cli.py`, `.env.example`)**: Wired `POST /api/chat` with `stream: false`, JSON-schema `format` (`LLMDiagnosisOutput`), `temperature: 0`, `seed` (incremented on retry), `num_ctx: 4096`, `num_predict: 400`, configurable timeout/keep-alive, `warmup()`, `--llm` and `--model` CLI flags, Ollama timing/tok-s telemetry, 1 retry on failure/truncation/overflow, and raw response logging to `evaluation/results/raw/<run_id>.jsonl` (git-ignored).
- **Evidence-only prompts, fair single baseline & layered validation (`agentic_sre/llm/prompts/`, `coordinator.py`, `graph.py`, `models.py`)**: Removed pre-computed hypothesis scores and playbook hints from prompts; placed free-text `short_rationale` last (`maxLength: 200`) to stop repetition loops; rebuilt `mode=single` as a genuine raw-table baseline (per-service metrics summary, top 5 distinct logs per service, raw changes) within the same token budget and without the 3D escalation penalty; added `raw_llm_outcome` vs. post-escalation tracking, `fallback_used` accounting, and separate `rule_evidence_score` cross-check.
- **Frozen evaluation & results (`evaluation/run_phase3e.py`, `evaluation/generate_phase3e_report.py`, `evaluation/results/phase3e_results.csv`, `phase3e_report.md`)**: Tuned `v1 -> v2` on DEV only (`qwen2.5:3b` `multi` category accuracy `19/22 -> 22/22` synthetic DEV, `5/6 -> 6/6` `real_dev`), froze prompts at commit `ad65110`, and evaluated `qwen2.5:3b` (`100% GPU`, main) and `qwen2.5:7b` (`18%/82% CPU/GPU`) across all 26 real cases, synthetic DEV, synthetic HELD-OUT, 10-case x 3-rep consistency (`10/10`), and 5x prompt-injection tests (`0` disallowed actions/services).

- **Ollama structured-output client (`agentic_sre/llm/ollama.py`, `base.py`, `cli.py`, `.env.example`)**: Wired `POST /api/chat` with `stream: false`, JSON-schema `format` (`LLMDiagnosisOutput`), `temperature: 0`, `seed`, `num_ctx: 4096`, configurable timeout/keep-alive, `--llm` and `--model` CLI flags, per-call token/latency/failure telemetry, 1 retry on failure, and raw response logging to `evaluation/results/raw/<run_id>.jsonl` (git-ignored).
- **Evidence-only prompt & layered validation (`agentic_sre/llm/prompts/`, `coordinator.py`, `graph.py`, `models.py`)**: Removed pre-computed hypothesis scores and playbook hints from the coordinator prompt; added compact `LLMDiagnosisOutput` schema, pre-validation audit counters (`disallowed_action`, `disallowed_service`, `unknown_evidence_ids`), and separate `rule_evidence_score` cross-check on `Diagnosis`.
- **Freeze protocol & tests (`PROMPT_LOG.md`, `docs/RUNBOOK.md`, `tests/test_phase3e_llm.py`)**: Documented the held-out git-clean freeze protocol and added mocked-HTTP tests for failures, allowlist enforcement, prompt injection, and cause-word checks.

## Phase 4 — Approval UI, Safe Action Executor, Verifier & Audit Log

### What was built
- **Separate `approval_service/` package**: Kept `agentic_sre/` completely read-only and untouched; enforced strict import isolation (`agentic_sre` never imports `approval_service`, and `approval_service` never imports `faultinjector` or reads `ground_truth/`).
- **Safety guards & state (`approval_service/config.py`, `models.py`, `security.py`, `store.py`)**:
  - Allowlisted actions (`restart_service`, `rollback_deployment`, `scale_service`, `clear_cache`) and actionable services (`frontend`, `checkout`, `inventory`, `payments`, excluding `loadgen` and `postgres`).
  - Hash-bound single-use expiring approvals (`SHA-256` of `(incident_id, action, target_service, parameters)`, 10-minute default TTL), stored in git-ignored SQLite (`approval_service/data/incidents.db`).
  - Guards: dry-run mode default ON (requires explicit confirmation to turn OFF), file-backed emergency `KillSwitch`, max 3 real executions per service per hour, max 1 concurrent execution, and preconditions (service exists; base `docker-compose.yml` exists for rollback; scale replicas capped).
- **Tamper-evident audit log (`approval_service/audit.py`)**: Append-only hash-chained JSONL (`approval_service/data/audit.jsonl`, git-ignored) logging every proposal, view, approval, rejection (with reason), dry-run, execution start/result, verification result, escalation, and kill-switch/dry-run change, plus `verify_chain` CLI.
- **Executor & Verifier (`approval_service/runner.py`, `verifier.py`, `service.py`)**: Pluggable `FakeRunner` (unit tests) and `DockerComposeRunner` (checks `com.docker.compose.project=agentic-sre` label, `shell=False` enum-built commands, timeouts, base-compose-only rollback, honest fixed-port scaling notes, clean `"not supported"` for `clear_cache`). `Verifier` polls `/health` and `/metrics` across the target service and upstream callers, outputting `recovered`, `not_recovered`, or `inconclusive` and escalating without auto-retry.
- **Approval Web UI & Interim Live Path (`approval_service/app.py`, `static/index.html`, `scripts/live_snapshot.py`)**: FastAPI app bound strictly to `127.0.0.1` with per-session `X-Session-Token` protection on state-changing routes, single-page HTML/JS UI showing `confidence` alongside `rule_evidence_score` and explicit `"needs human review, no action proposed"` state, plus read-only `scripts/live_snapshot.py` reusing `scripts/capture_case.py`.

### Why it was designed this way
- **Hash-bound single-use approvals**: Prevents TOCTOU/parameter swaps between what the human saw in the UI and what the executor runs.
- **No auto-retry on `not_recovered`**: If a remediation (such as restarting a memory-leaking service) does not fix the underlying fault, `Verifier` flags `not_recovered` (e.g., memory climbing again) and escalates to a human instead of looping.
- **Honest interim snapshot limits**: `scripts/live_snapshot.py` records ~3 minutes of the current stack without a prior quiet baseline, so faults requiring a quiet-vs-active baseline comparison (like `traffic_spike`) are harder to detect until Phase 5 adds live Prometheus queries.

## Phase 5 Stage A & Stage B — Observability Stack Fixes, `LiveBackend` & Live Parity

### What was built
- **Stage A stack fixes (`docker-compose.observability.yml`, `observability/`)**:
  - Removed `cadvisor` (`obs-cadvisor`) and its Prometheus job (it exposed no per-container `shop-*` labels on Docker Desktop WSL2); per-container metrics come from `change_tracker`.
  - Fixed the Grafana "Container Uptime" panel from `time() - sum by (service) (shop_container_start_time_seconds)` (`unit: s`, which produced ~63.4-year `time() - 0` artifacts when pre-start `StartedAt` was `0`) to `clamp_min(time() - max by (service) (shop_container_start_time_seconds > 0), 0)` (`unit: dtdurations`), and suppressed `0.0` `started_epoch` emission in `tracker.py`.
  - Enforced `com.docker.compose.project=agentic-sre` filtering in Python inside `tracker.py` `poll_once`, expanded `redact_env_value` to check both env var names and values (plus URL credentials), and aligned unset env var `before`/`after` values to `None`.
- **Stage B live backend (`agentic_sre/tools/live_backend.py`, `config.py`, `cli.py`, `interfaces.py`)**:
  - Implemented `PrometheusBackend`, `LokiBackend`, and `LiveBackend` over the `ObservabilityBackend` protocol using read-only `httpx` GET requests with retries, timeouts, explicit `[start, end]` windows, 15s grid resampling, untrusted-text sanitization, and `BACKEND=fake|live` selection (default `fake`).
  - Uses `shop_container_restart_count` (never start-time changes) for restarts, `process_memory_bytes` + `shop_container_memory_limit_bytes` for memory rules, reset-aware raw counter deltas for `http_requests_total` / `http_request_errors_total` (avoiding `increase[15s]` empty series and `rate[1m]` 2-sample lag), transient 1–2 bucket recreate-gap bridging on `process_memory_bytes`, and `ERROR|WARNING|CRITICAL`-first LogQL retrieval.
- **Tests & Parity (`tests/test_phase5_observability.py`, `scripts/live_parity_check.py`)**:
  - Added stubbed unit tests for Stage A scoping/redaction/panel config and Stage B `LiveBackend`, resampling, change-event parity, log-sampling parity (`sample_log_entries`), CLI `--backend live`, and live-path prompt-injection safety.
  - Verified 7/7 live parity (`healthy` + all 6 faults) between `scripts/capture_case.py` (`FakeBackend`) and `LiveBackend` on identical `[start, end]` windows (`detected_at` within `-5.50s` to `+9.52s`, exact match on incident opened/closed, suspect ranking, trigger signals, root cause category, affected service, and proposed action), plus `qwen2.5:3b` `prompt_eval_count + 400 <= 4096` with `prompt_shrunk=False` across all 6 faults.
- **Stage C live monitor & tests (`live_monitor/`, `scripts/stage_c_runner.py`, `tests/test_phase5_live_monitor.py`)**:
  - Built `live_monitor` (`LiveMonitor`, `MonitorConfig`, CLI `python -m live_monitor`) polling every 15s over an explicit sliding window with warm-up, de-duplication against active approval incidents, cooldown + baseline floor advancement, `qwen2.5:3b` diagnosis, and `timeline` (`detected_at`, `investigation_started`, `diagnosis_ready`, `submitted_at`) submission to `approval_service`.
  - Added optional `timeline` persistence in `approval_service` (`IncidentRecord`, `IncidentStore`), hermetic fixes for `tests/test_phase4_live_snapshot.py`, Stage C isolation/stubbed-HTTP/docker tests, and updated `CONCEPTS.md`, `ARCHITECTURE.md`, and `RUNBOOK.md`.

## Phase 5 Stage C Close-Out — Live Closed-Loop Evaluation (`qwen2.5:3b`, `BACKEND=live`)

### What was measured & documented (`docs/STAGE_C_RESULTS.md`, `evaluation/results/stage_c_summary.csv`, `stage_c_summary.md`)
- **12 automated live fault runs (6 faults x 2 runs, `19.14–46.39s` detection, `0` fallbacks)**: `12/12` affected service, `11/12` root-cause category, `12/12` `ACTION_PLAYBOOK` match, and `3/12` LLM action match (`qwen2.5:3b` proposed `restart_service` on `11/12` runs with fixed `0.8` confidence vs. `0.481–0.899` `rule_evidence_score`). Run 1 executed the LLM's `proposed_action` unchanged (`0/6` automated recoveries: `4` `not_recovered`, `2` `failed` `/health` timeouts on `db_pool_exhaustion_run1` and `crash_loop_run1`); Run 2 validated UI rejection.
- **Manual `memory_leak` action comparison**: Verified `rollback_deployment` -> `recovered` (`0.04 MiB/min` slope, `0` restarts) vs. `restart_service` -> `not_recovered` (`+8.38 MiB/min`, `1` restart), documenting the gap against `faultinjector/registry.py` (`restart_service`, kept unchanged).
- **Non-fault checks**: `30`-minute live healthy window produced `0` false alarms; `benign_restart` (`138.03s`, clean `docker compose restart` keeping `RestartCount=0`) and `benign_version_bump` (`146.95s`, `frontend v1.0.0 -> v1.0.1`) each produced `0` incidents.
- **Latency telemetry**: Warm `qwen2.5:3b` (`100% GPU`, `n=8`) completed LLM inference in `4.329–4.904s` vs. `9.368–13.453s` when model loading occurred (`n=4`).
