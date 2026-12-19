# Agentic SRE — Architecture

## High-Level System Overview

Agentic SRE is built in two layers:
1. **The Demo App ("Shop")** *(built in Phase 1)* — a small 4-service microservice application plus PostgreSQL and a steady traffic generator.
2. **The Observability & Agentic SRE Control Plane** *(built in Phases 2–5)* — Prometheus, Loki, LangGraph investigation agents, a human-in-the-loop approval UI, and a safe action executor.

```mermaid
flowchart LR
    LG["loadgen (Steady Traffic)"] -->|"GET /products, POST /buy (X-Trace-ID)"| FE["frontend :8000"]
    FE -->|"GET /products"| INV["inventory :8001"]
    FE -->|"POST /orders"| CHK["checkout :8003"]
    CHK -->|"POST /reserve"| INV
    CHK -->|"POST /charge"| PAY["payments :8002"]
    INV -->|"SQL (products)"| PG[("postgres :5432")]
    CHK -->|"SQL (orders)"| PG
```

## Phase 1 Request & Observability Data Flow

1. **Traffic Generation**: `loadgen` sends one `GET /products` and one `POST /buy` request every second (configurable via `LOADGEN_INTERVAL_SECONDS`) to `frontend:8000`, attaching a unique `X-Trace-ID` header.
2. **Trace Propagation**: `frontend` middleware reads `X-Trace-ID` (or creates one if missing) and forwards it to `inventory`, `checkout`, and `payments`. Every log line across all services shares that `trace_id`.
3. **Structured JSON Logs**: Each service writes single-line JSON logs to `stdout` (`timestamp`, `service`, `level`, `message`, `trace_id`). Docker captures `stdout`, and in Phase 5 Promtail will ship these logs to Loki.
4. **Metrics Exposition**: Every Python service exposes `/metrics` in Prometheus text format (`http_requests_total`, `http_request_errors_total`, `http_request_duration_seconds`, `process_memory_bytes`, `service_info`).
5. **Health & Version**: Every Python service exposes `/health` (checks dependencies like Postgres) and `/version` (reads `SERVICE_VERSION`).

## Target End-State Loop (Phases 2–5)

```mermaid
flowchart TD
    SHOP["Shop Microservices"] -->|"/metrics"| PROM["Prometheus"]
    SHOP -->|"JSON stdout logs"| LOKI["Loki + Promtail"]
    PROM --> DET["Detector (Rule-Based)"]
    DET -->|"Opens Incident"| LG["LangGraph Coordinator"]
    LG --> MA["Metrics Agent"]
    LG --> LA["Logs Agent"]
    LG --> CA["Changes Agent"]
    MA & LA & CA -->|"Evidence"| LG
    LG -->|"Diagnosis + Safe Action"| UI["Approval Web UI"]
    UI -->|"Human Approve"| EXEC["Safe Executor + Verifier"]
    EXEC -->|"Docker Action & Audit Log"| SHOP
```

## Phase 3 Investigation Graph & Data Flow

In Phase 3, agents operate strictly read-only over `ObservabilityBackend` (`FakeBackend` on `agentic_sre/data/cases/<case_id>/` or real Docker captures in `agentic_sre/data/cases_real/<case_id>/` today; Prometheus/Loki/Docker in Phase 5). Agents never read `manifest.json`, `manifest_real.json`, or `ground_truth/`. Three execution modes share the same `Diagnosis` output schema (`--mode multi` default, `--mode single` raw snapshot baseline, `--mode threshold` detector-only baseline), and every step appends a `StepTrace` record written to `agentic_sre/data/traces/<case_id>.jsonl`.

Live capture (`scripts/capture_case.py`) sits strictly outside `agentic_sre/` and converts `/metrics` scrapes, `docker inspect` diffs, `docker stats`, and sampled `docker logs` into the exact same case format.

## Known Limitations
- **Rule-based mock LLM**: In default `mock` mode, `MockLLMClient` is a deterministic pattern scorer rather than a generative language model.
- **Rules tied to shop names/signals**: Several scoring rules in `agentic_sre/llm/mock.py` rely on service topology (`payments`, `inventory` as leaf dependencies), log phrases (`"database connection"`, `"latency elevated"`, `"failed to process purchase"`, `"invalid database_url"`, `"cache"`), and corroborating change tokens (`db_pool_size`, `delay_ms`, `database_url`, `loadgen_interval_seconds`).
- **Deterministic injector repeats**: Repeat runs (`run 1`, `run 2`) inject the same deterministic `faultinjector` overrides, so standard real runs exhibit low variance across repeats.
- **Single-fault real captures**: Overlapping multi-fault scenarios exist in the synthetic suite (`case_b17`), while real Docker captures (`cases_real/`) cover single faults, decoys, benign operations, and intensity variants (not simultaneous overlapping Docker faults).
- **Fixed detector threshold trade-off**: A `1.0s` p95 threshold avoids false alarms on healthy/benign traffic but misses milder latency regressions below `1.0s` (`variant_slow_dependency_800ms` peaked at `0.972s` p95).
- **Small 3B model action bias & uncalibrated confidence (Stage C)**: In live closed-loop evaluation (`qwen2.5:3b`, `12` automated runs), the model chose `restart_service` in `11/12` runs (matching `registry_correct_fix` in `3/12`), while `ACTION_PLAYBOOK` matched `12/12`; LLM confidence was `0.8` across all `12` runs whereas `rule_evidence_score` ranged `0.481–0.899`.
- **Warm vs. cold Ollama load latency**: Warm `qwen2.5:3b` (`100% GPU`) took `4.33–4.90s` (`n=8`), whereas `4` calls triggering VRAM model loading took `9.37–13.45s` (`load_duration_ms` `4,417–8,347ms`).
- **`memory_leak` registry label vs. verified fix**: `faultinjector/registry.py` lists `restart_service` for `memory_leak` (kept unchanged), which failed verification in both automated Run 1 and manual comparison (`+8.38` to `+11.90 MiB/min`, 1 OOM restart), while `rollback_deployment` recovered (`0.04 MiB/min`, `0` restarts).
- **`scale_service` fixed-port Compose limit & small `n`**: Base `docker-compose.yml` binds fixed host ports (`8000`–`8003`) and `container_name`s, so `scale_service` `>1` fails with port/name conflicts; live evaluation covers `n=12` automated fault runs (`2` repeats x `6` faults), `2` manual comparisons, `2` benign events, and `1` 30-minute healthy window.
- **Clean restart vs. `RestartCount`**: Operational `docker compose restart` (`benign_restart`) keeps Docker `RestartCount=0` and emits no crash-restart change events (`RestartCount` increments only on container crashes restarted by policy).

```mermaid
flowchart TD
    START(("Start")) --> DET["detect_node (Rule-Based Detector)"]
    DET -->|"incident is None (Healthy)"| DONE(("End: no diagnosis"))
    DET -->|"Incident opened"| MA["metrics_agent (parallel)"]
    DET -->|"Incident opened"| LA["logs_agent (parallel)"]
    DET -->|"Incident opened"| CA["changes_agent (parallel)"]
    MA & LA & CA -->|"Compact findings (no pre-computed scores)"| COORD["coordinator (Ollama JSON-schema / Mock)"]
    COORD --> AUDIT["Pre-validation audit (count disallowed actions/services/IDs)"]
    AUDIT --> VAL["validate (LLMDiagnosisOutput + finding_id + allowlist + rule cross-check)"]
    VAL -->|"Valid"| DONE2(("End: Diagnosis"))
    VAL -->|"Network/Timeout/JSON/Schema/Validation error (retry 1)"| COORD
    VAL -->|"Invalid after retry"| FB["Safe Fallback (needs_human_review=true, action=None)"] --> DONE2
```

### Phase 3E LLM Data Flow & Validation Layers
1. **Evidence-Only Prompting (`multi` vs. `single`)**: In `multi` mode, the coordinator formats compact specialist findings (`id`, `source`, `service`, `signal`, short text, key numbers), trigger signals/suspects, and neutral category definitions without passing pre-computed hypothesis scores. In `single` mode, `single_gather` builds raw size-capped per-service metrics tables, top 5 distinct log lines per service, and raw changes under the same `num_ctx` token budget without specialist findings or the 3D confidence penalty.
2. **Structured Output Transport**: `OllamaLLMClient` calls local `POST /api/chat` (`stream: false`, `format: LLMDiagnosisOutput.model_json_schema()`, `temperature: 0`, `seed` incremented on retry, `num_ctx: 4096`, `num_predict: 400`) and writes every attempt's raw response and timing/token telemetry to `evaluation/results/raw/<run_id>.jsonl`.
3. **Layered Validation**:
   - **Pre-validation audit**: Counts any disallowed action, unknown service, or non-existent `finding_id` emitted by the raw model output before Pydantic rejects them.
   - **Schema & domain checks**: Validates `LLMDiagnosisOutput`, verifies all `evidence_finding_ids` exist, enforces `ActionType` and `Service` allowlists, and forces `needs_human_review=True` + `proposed_action=None` when confidence `< 0.6` or category is `unknown`.
   - **Independent cross-check**: Computes `rule_evidence_score` after LLM completion and stores it alongside `Diagnosis.confidence` for comparison.

## Phase 4 Approval, Safe Execution & Verification Flow

```mermaid
flowchart TD
    SNAP["scripts/live_snapshot.py (Interim 3m read-only capture)"] -->|"FakeBackend + agentic_sre"| DIAG["Diagnosis JSON"]
    DIAG -->|"POST /api/incidents (X-Session-Token)"| API["FastAPI Approval Service (127.0.0.1:8050)"]
    UI["Single-Page HTML/JS UI"] <-->|"Inspect evidence, Approve/Reject, Dry-Run, Kill Switch"| API
    API -->|"Hash-bound single-use approval + guards"| EXEC["Executor (DockerComposeRunner, shell=False)"]
    EXEC -->|"Restart / Base-compose Rollback / Scale"| SHOP["agentic-sre Containers ONLY"]
    EXEC -->|"Post-action window (default 90s)"| VER["Verifier (Target + Callers /health & /metrics)"]
    VER -->|"recovered / not_recovered / inconclusive"| API
    API -->|"Append-only SHA-256 chain"| AUDIT["approval_service/data/audit.jsonl"]
    VER -->|"not_recovered / inconclusive"| ESC["Escalate to Human (No Auto-Retry)"]
```

### Phase 4 Trust Boundaries & Scaling Limits
1. **Package & Data Isolation**: `agentic_sre/` remains read-only and never imports `approval_service/`. `approval_service/` never imports `faultinjector` and never reads `ground_truth/`.
2. **Network & Session Boundary**: `approval_service/app.py` refuses any bind host other than `127.0.0.1` / `localhost`, and every state-changing endpoint requires `X-Session-Token`.
3. **Container & Command Boundary**: `DockerComposeRunner` builds `shell=False` argument lists solely from validated `ActionType` and `ACTIONABLE_SERVICES` (`frontend`, `checkout`, `inventory`, `payments`, excluding `loadgen` and `postgres`), verifies the `com.docker.compose.project=agentic-sre` label before touching any container, and enforces timeouts on every subprocess call.
4. **Rollback vs. Scaling Reality**:
   - `rollback_deployment` recreates only the single target service from the base `docker-compose.yml` (no override file), restoring `v1.0.0` and clean environment config.
   - `scale_service` passes `--scale <svc>=<replicas>` up to `MAX_SCALE_REPLICAS=3`. In the current base `docker-compose.yml`, all 4 HTTP services bind fixed host ports (`8000`–`8003`) and `container_name`s, so real multi-replica scaling fails with port/name conflicts unless host ports/container names are removed behind a load balancer; furthermore, scaling cannot fix code bugs, memory leaks, or bad configs.
   - `clear_cache` cleanly returns `"not supported"` because the demo shop services have no external/clearable cache endpoint.
5. **Interim Live Snapshot Limits**: `scripts/live_snapshot.py` reuses `scripts/capture_case.py` read-only functions to capture ~3 minutes of the current stack. Because the detector uses the opening buckets as baseline, a fault that started *before* the snapshot (especially `traffic_spike`) is harder to detect and lacks pre-snapshot change events; Phase 5 replaces this with live Prometheus + Loki queries.

## Phase 5 Stage A — Live Observability Stack & Socket Trade-offs

- **Separate Compose File (`docker-compose.observability.yml`)**: Runs Prometheus (`prom/prometheus:v2.54.1`, 15s scrape, 2d retention), Loki (`grafana/loki:3.1.1`, 24h retention), Promtail (`grafana/promtail:3.1.1`), `change_tracker`, `docker-socket-proxy` (`tecnativa/docker-socket-proxy:0.3.0`), and Grafana (`grafana/grafana:11.2.2`, password from `.env`) in project `agentic-sre`. Every host port binds strictly to `127.0.0.1`, and all persistent data lives under git-ignored `observability/data/`.
- **Docker Socket Proxy & Residual Risk**: Mounting `/var/run/docker.sock:ro` directly into consumers does *not* stop HTTP `POST` mutations over the Unix socket. Instead, only `obs-docker-socket-proxy` mounts `/var/run/docker.sock:ro` and sits exclusively on the `internal: true` network `docker_proxy_internal` with no host ports. It enables only read-only `CONTAINERS=1`, `EVENTS=1`, `NETWORKS=1` (needed by Promtail `docker_sd_configs` network label computation), `PING=1`, and `INFO=1`, while setting `POST=0`, `EXEC=0`, `VOLUMES=0`, `IMAGES=0`, `ALLOW_START=0`, `ALLOW_STOP=0`, and `ALLOW_RESTARTS=0`. Only `promtail` and `change_tracker` connect to `docker_proxy_internal`; shop services, `prometheus`, `loki`, `grafana`, `agentic_sre`, and `approval_service` cannot reach the proxy. **Residual risk**: `obs-docker-socket-proxy` itself holds the `:ro` socket mount, and `CONTAINERS=1` permits `GET` requests on container metadata, logs, and stats (including inspecting container env vars) for containers on the Docker host.
- **cAdvisor Removal (Docker Desktop Compatibility)**: cAdvisor required privileged/host mounts (`/:/rootfs:ro`, `/var/run:/var/run:ro`, `/sys:/sys:ro`, `/var/lib/docker/:/var/lib/docker:ro`) and on Docker Desktop 29.9.3/WSL2 with containerd overlayfs storage failed to expose per-container `shop-*` labels (only top-level slices `id="/"` and `id="/docker"`). cAdvisor and its Prometheus scrape job were removed from the default observability stack. Instead, `observability/change_tracker/` queries `/containers/{id}/json` and `/containers/{id}/stats?stream=false` strictly for `com.docker.compose.project=agentic-sre` containers through the socket proxy and exposes `shop_container_memory_working_set_bytes`, `shop_container_memory_usage_bytes`, `shop_container_memory_limit_bytes`, `shop_container_restart_count`, `shop_container_start_time_seconds`, and `shop_container_info`.
- **Restart Parity vs. Start-Time Changes**: Fault injection and `approval_service` rollbacks recreate containers (`docker compose up -d --force-recreate`), which changes `container_start_time_seconds` even when zero crashes occurred. `shop_container_restart_count` mirrors Docker `RestartCount` (stays `0` on recreate and increments only on in-place container restarts such as OOM kills or `crash_loop`), preserving parity with the recorded Phase 3 thresholds; `shop_container_start_time_seconds` is kept strictly as a cross-check (and Grafana filters `> 0` with `max by (service)` so pre-start `0` samples never render ~63-year `time() - 0` uptimes).
- **Change Tracker & Secret Redaction**: `change_tracker` inspects only `com.docker.compose.project=agentic-sre` containers, hashes env vars with secrets redacted (matching `PASSWORD`/`SECRET`/`TOKEN`/`KEY`/`PASS`/`CREDENTIAL`/`AUTH` in either key name or value, plus embedded URL credentials), and publishes neutral `job=changes` JSON events (`version`, `resource_limit`, `config`, `container_start`) to Loki without exposing secrets.

## Phase 5 Stage B — Read-Only `LiveBackend` (Prometheus + Loki)

- **`agentic_sre/tools/live_backend.py`**: Implements `PrometheusBackend` (`MetricsReader`), `LokiBackend` (`LogsReader` + `ChangesReader`), and combined `LiveBackend` (`ObservabilityBackend`), selected via `BACKEND=fake|live` (default `fake`) or `--backend live`. Uses read-only `httpx` GET requests with bounded timeouts and retries; never imports `docker`, `subprocess`, `faultinjector`, `approval_service`, or `scripts`.
- **PromQL & 15s Resampling**:
  - `http_requests_total`: `sum(http_requests_total{job="shop-services",service="<svc>"})` over `[start-15s, end]` converted to reset-aware 15s deltas (avoids empty `increase(...[15s])` at 15s scrape interval and `rate()[1m]` 2-sample startup lag).
  - `http_request_errors_total`: `sum(http_request_errors_total{job="shop-services",service="<svc>"})` over `[start-15s, end]` converted to reset-aware 15s deltas (`0.0` when healthy series absent).
  - `http_request_duration_seconds`: `histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{job="shop-services",service="<svc>"}[1m])))` (`NaN` converted to `0.0`).
  - `process_memory_bytes`: `max(process_memory_bytes{job="shop-services",service="<svc>"})` (bridges 1–2 bucket recreate scrape gaps; sustained downtime like `crash_loop` stays `0.0`).
  - `restart_count`: `max by (service) (shop_container_restart_count{service="<svc>"})` (Docker `RestartCount`; forward-filled).
  - `memory_limit_bytes`: `max by (service) (shop_container_memory_limit_bytes{service="<svc>"})` (forward/back-filled).
- **LogQL & Change-Event Parity**:
  - `get_logs`: Queries `{job="shop",service="<svc>",level=~"ERROR|WARNING|CRITICAL"}` first so high `INFO` volume never hides errors, then samples `INFO` lines across the full window (skipping flooded 15s buckets if needed) and applies `sample_log_entries` (keep all `WARNING`/`ERROR`/`CRITICAL`, at most 2 `INFO` per service per 15s bucket, matching `scripts/capture_case.py`).
  - `get_recent_changes`: Queries `{job="changes"}`, excludes `container_start` events (restarts are tracked by `restart_count`), normalizes `"unset"` to `None`, strips extra metadata (`env_hash`, `container_id`, etc.) to match the 6-field `ChangeEvent` schema, and enforces deterministic tie-breaking. Live `DATABASE_URL` password redaction (`[REDACTED]`) intentionally differs from unredacted recorded `changes.json` so secrets never reach Loki.
- **Explicit Window & Untrusted Data**: Every query is scoped to an explicit `[start, end]` window (default trailing `LIVE_WINDOW_MINUTES=10`) so prior TSDB/Loki history does not pollute runs. All Prometheus/Loki strings are sanitized (control chars stripped, bounded lengths) and strictly Pydantic-validated as untrusted data.

## Phase 5 Stage C — Live Monitor & End-to-End Closed Loop

```mermaid
flowchart LR
    PROM["Prometheus :9090"] -->|"LiveBackend (read-only)"| MON["live_monitor (15s loop)"]
    LOKI["Loki :3100"] -->|"LiveBackend (read-only)"| MON
    MON -->|"detect_incident + qwen2.5:3b (Ollama)"| DIAG["Diagnosis + Timeline + Baselines"]
    DIAG -->|"POST /api/incidents (X-Session-Token)"| APP["Approval Service (127.0.0.1:8050)"]
    APP -->|"Human Approve (dry-run OFF)"| EXEC["DockerComposeRunner + Verifier"]
    APP -->|"GET /api/incidents/{id}"| MON
```

- **Package & Trust Boundaries (`live_monitor/`)**: Lives outside `agentic_sre/`. May import `agentic_sre` read-only (`detect_incident`, `run_investigation`, `LiveBackend`, `DetectorConfig`), never imports `docker`, `subprocess`, `faultinjector`, `approval_service`, or `scripts`, and never reads `ground_truth/` or `manifest*.json`.
- **Warm-up, De-duplication & Cooldown**:
  - Requires a clean healthy warm-up (`warmup_seconds=90`, `warmup_healthy_polls=3`) after startup and after every closed incident or reset before arming.
  - Polls `GET /api/incidents/{id}` on `approval_service`; while an incident is `pending`, `approved`, `executing`, or `verifying`, no duplicate incident is opened. Once terminal (`recovered`, `not_recovered`, `rejected`, `expired`, `failed`, `executed`), enters a `65s` cooldown and advances `window_floor` so `[1m]` Prometheus windows drain cleanly before re-arming.
- **Episode Timeline**: Records `detected_at`, `investigation_started`, `diagnosis_ready`, and `submitted_at` both inside the submitted `IncidentRecord.timeline` and in git-ignored `live_monitor/data/episodes.jsonl`.
