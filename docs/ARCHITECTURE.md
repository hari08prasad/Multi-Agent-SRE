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
