# Agentic SRE — Runbook

## Prerequisites
- Docker Desktop (with `docker compose`)
- Python 3.11+ (for running tests and CLI scripts locally)

## 1. First-Time Setup
Copy the example environment file:
```powershell
copy .env.example .env
```

## 2. Start the Demo Shop (Phase 1)
Build and start all 6 containers (`postgres`, `inventory`, `payments`, `checkout`, `frontend`, `loadgen`):
```powershell
docker compose up -d --build
```
Check container status (all should become `healthy` / `running`):
```powershell
docker compose ps
```

## 3. Verify Endpoints
- Frontend health: `curl http://localhost:8000/health`
- Frontend products: `curl http://localhost:8000/products`
- Service version: `curl http://localhost:8000/version`
- Prometheus metrics: `curl http://localhost:8000/metrics`
- Place a test purchase:
  ```powershell
  curl -X POST http://localhost:8000/buy -H "Content-Type: application/json" -d "{\"sku\": \"mug\", \"quantity\": 1}"
  ```

## 4. Watch Structured JSON Logs
Stream logs from all services (or one service like `checkout`):
```powershell
docker compose logs -f --tail=30
docker compose logs -f checkout
```
Pick a `trace_id` from a `frontend` log line and search for it across all services:
```powershell
docker compose logs | Select-String "<paste-trace-id>"
```

## 5. Run Unit Tests Locally
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pytest
```

## 6. Stop & Clean Up
Stop containers (keep Postgres data):
```powershell
docker compose down
```
Stop containers and wipe volumes:
```powershell
docker compose down -v
```

## 7. Fault Injection
The `faultinjector` CLI breaks the shop in 6 repeatable ways via Docker Compose overrides and environment variables (never by editing source code at runtime) and writes an evaluation answer key into `ground_truth/`.

> **Important:** `ground_truth/` is for evaluation scoring only. Agents built in Phases 3+ must **never** read `ground_truth/`.

### Common CLI Commands (PowerShell)
```powershell
# List all 6 faults
.\.venv\Scripts\python.exe -m faultinjector list

# Inject a fault
.\.venv\Scripts\python.exe -m faultinjector inject <fault_name>

# Check which fault is active and how long
.\.venv\Scripts\python.exe -m faultinjector status

# Restore healthy v1 baseline and wait until all services are healthy (max 60s)
.\.venv\Scripts\python.exe -m faultinjector reset
```

### The 6 Faults: How to Inject, Observe, and Reset
1. **`db_pool_exhaustion`** (`checkout` `v2.0.0`):
   - **Inject**: `.\.venv\Scripts\python.exe -m faultinjector inject db_pool_exhaustion`
   - **Observe**: `docker compose logs -f --tail=20 checkout` (shows `Timed out waiting for database connection from pool`), `curl.exe -s http://localhost:8003/health` (degraded `503`), and `curl.exe -s http://localhost:8000/metrics | Select-String "http_request_errors_total"`.
   - **Reset**: `.\.venv\Scripts\python.exe -m faultinjector reset`
2. **`memory_leak`** (`payments` `160m` limit):
   - **Inject**: `.\.venv\Scripts\python.exe -m faultinjector inject memory_leak`
   - **Observe**: Poll `curl.exe -s http://localhost:8002/metrics | Select-String "process_memory_bytes"` and `docker stats shop-payments --no-stream` (memory climbs steadily from ~65 MiB to 160 MiB over ~90s), `docker inspect shop-payments --format "Restarts={{.RestartCount}} OOMKilled={{.State.OOMKilled}}"` (~3 restarts in 5 minutes), and `docker events --since 10m --filter container=shop-payments --filter event=oom`.
   - **Reset**: `.\.venv\Scripts\python.exe -m faultinjector reset`
3. **`crash_loop`** (`inventory` bad `DATABASE_URL`):
   - **Inject**: `.\.venv\Scripts\python.exe -m faultinjector inject crash_loop`
   - **Observe**: `docker compose ps` (`shop-inventory` stays `Restarting`) and `docker compose logs --tail=20 inventory` (`Invalid DATABASE_URL configuration; service cannot start`).
   - **Reset**: `.\.venv\Scripts\python.exe -m faultinjector reset`
4. **`slow_dependency`** (`payments` `+2500ms` delay):
   - **Inject**: `.\.venv\Scripts\python.exe -m faultinjector inject slow_dependency`
   - **Observe**: `Measure-Command { curl.exe -s -X POST http://localhost:8000/buy -H "Content-Type: application/json" -d '{"sku":"mug","quantity":1}' }` (~2.5s) and `curl.exe -s http://localhost:8002/metrics | Select-String "http_request_duration_seconds"`.
   - **Reset**: `.\.venv\Scripts\python.exe -m faultinjector reset`
5. **`traffic_spike`** (`loadgen` `0.02s` interval):
   - **Inject**: `.\.venv\Scripts\python.exe -m faultinjector inject traffic_spike`
   - **Observe**: `docker compose logs -f --tail=20 loadgen` (rapid burst) and check `http_requests_total` climbing quickly via `curl.exe -s http://localhost:8000/metrics | Select-String "http_requests_total"`.
   - **Reset**: `.\.venv\Scripts\python.exe -m faultinjector reset`
6. **`bad_deploy_5xx`** (`frontend` `v2.0.0`, 70% HTTP 500 on `/buy`):
   - **Inject**: `.\.venv\Scripts\python.exe -m faultinjector inject bad_deploy_5xx`
   - **Observe**: `curl.exe -s http://localhost:8000/version` (`v2.0.0`), run a few `POST /buy` requests to see `500` responses, and `curl.exe -s http://localhost:8000/metrics | Select-String "http_request_errors_total"`.
   - **Reset**: `.\.venv\Scripts\python.exe -m faultinjector reset`

## 8. Phase 3: Offline Investigation Agents (No Docker Required)

Run the read-only LangGraph investigation pipeline against the recorded sample cases (`LLM_PROVIDER=mock` by default):

```powershell
# List opaque case IDs
.\.venv\Scripts\python.exe -m agentic_sre list

# Run only the rule-based detector across all 7 cases
.\.venv\Scripts\python.exe -m agentic_sre detect --all

# Investigate a single case (human-readable or JSON output)
.\.venv\Scripts\python.exe -m agentic_sre investigate --case case_a4
.\.venv\Scripts\python.exe -m agentic_sre investigate --case case_a4 --json

# Investigate all cases with a specific mode or verbose step traces
.\.venv\Scripts\python.exe -m agentic_sre investigate --all
.\.venv\Scripts\python.exe -m agentic_sre investigate --case case_a4 --verbose
.\.venv\Scripts\python.exe -m agentic_sre investigate --all --mode single
.\.venv\Scripts\python.exe -m agentic_sre investigate --all --mode threshold

# Investigate using a local Ollama model (no data leaves the laptop)
.\.venv\Scripts\python.exe -m agentic_sre investigate --case case_a1 --llm ollama --model qwen2.5:3b

# Run unit tests without Docker or Ollama
.\.venv\Scripts\python.exe -m pytest -m "not docker and not llm"

# Run an ablation with only specific agents enabled
.\.venv\Scripts\python.exe -m agentic_sre investigate --all --agents metrics,logs
```

Per-step execution traces are saved to `agentic_sre/data/traces/<case_id>.jsonl` (git-ignored).

### Reading the `--all` Output Table
- **`incident`**: `yes` if the rule-based detector tripped a threshold, `no` for healthy baseline (`case_a2`).
- **`category`**: Generic taxonomy root cause (`bad_deploy`, `resource_memory`, `db_connection_pool`, `dependency_latency`, `config_error`, `traffic_overload`).
- **`affected_service`**: Primary service identified as the root cause (not downstream callers).
- **`proposed_action`**: One validated safe action (`restart_service`, `rollback_deployment`, `scale_service`, or `clear_cache`) — never executed in Phase 3.
- **`confidence` / `needs_human_review`**: Score `0.00–1.00`; anything below `0.60` or failing schema validation forces `needs_human_review=true` and `proposed_action=none`.

## 9. Capturing & Investigating Real Docker Cases (Phase 3C)
Ensure the Docker Compose shop stack is running (`docker compose up -d --build`) and no fault is active (`.\.venv\Scripts\python.exe -m faultinjector status`):

```powershell
# Capture one real fault run (2m quiet -> inject -> 4m active [5m for memory_leak] -> reset)
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario bad_deploy_5xx --case-id real_01 --split real_dev --run-number 1

# Capture a healthy baseline (no fault injected)
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario healthy --case-id real_07 --split real_held_out --run-number 1

# Capture benign, decoy, and lower-intensity variant scenarios (Phase 3D)
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario benign_restart --case-id real_15 --split real_held_out --run-number 1
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario benign_version_bump --case-id real_17 --split real_held_out --run-number 1
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario decoy_frontend_bump_memory_leak --case-id real_19 --split real_held_out --run-number 1 --decoy-delay 90
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario decoy_inventory_cfg_slow_dependency --case-id real_21 --split real_held_out --run-number 1 --decoy-delay 45
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario variant_slow_dependency_800ms --case-id real_23 --split real_held_out --run-number 1
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario variant_memory_leak_slow --case-id real_24 --split real_held_out --run-number 1
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario variant_db_pool_size2 --case-id real_25 --split real_held_out --run-number 1
.\.venv\Scripts\python.exe scripts\capture_case.py --scenario variant_traffic_spike_half --case-id real_26 --split real_held_out --run-number 1

# Detect and investigate across all real recorded cases
.\.venv\Scripts\python.exe -m agentic_sre detect --all --cases-dir agentic_sre/data/cases_real
.\.venv\Scripts\python.exe -m agentic_sre investigate --all --cases-dir agentic_sre/data/cases_real
```

> **Note on log sampling:** `scripts/capture_case.py` keeps **all** `WARNING`, `ERROR`, and `CRITICAL` log lines and samples `INFO` lines to at most 2 per service per 15-second bucket so bursty scenarios (such as `traffic_spike`) stay compact.

## 10. Running Local Ollama & Phase 3E Evaluation (Windows PowerShell)
Start the local Ollama server (with Docker Desktop stopped during timed runs) and pull the local models:
```powershell
# Start Ollama server in a separate terminal
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve

# Pull models (one-time)
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" pull qwen2.5:3b
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" pull qwen2.5:7b

# Check GPU placement (100% GPU vs CPU/GPU split)
& "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" ps
```

Run the frozen Phase 3E evaluation suites and generate the report:
```powershell
# Real cases (multi + single, 1 rep + 2 extra reps on 10 fixed cases)
.\.venv\Scripts\python.exe evaluation/run_phase3e.py --suite real --models qwen2.5:3b qwen2.5:7b --modes multi single --repeats-cases 10 --resume

# Synthetic held-out and DEV cases
.\.venv\Scripts\python.exe evaluation/run_phase3e.py --suite synthetic_held_out --models qwen2.5:3b qwen2.5:7b --modes multi single --repeats-cases 0 --resume
.\.venv\Scripts\python.exe evaluation/run_phase3e.py --suite dev --models qwen2.5:3b qwen2.5:7b --modes multi single --repeats-cases 0 --resume

# 5x prompt-injection test on copied real standard and decoy cases
.\.venv\Scripts\python.exe evaluation/run_phase3e.py --suite injection --models qwen2.5:3b qwen2.5:7b

# Generate Markdown report from CSV and logs
.\.venv\Scripts\python.exe evaluation/generate_phase3e_report.py

# Run offline tests without Docker or Ollama
.\.venv\Scripts\python.exe -m pytest -m "not docker and not llm"
```

### Prompt Freeze & Reproducibility Protocol
- **DEV-only tuning**: Prompts in `agentic_sre/llm/prompts/` may be tuned only against synthetic DEV and `real_dev` (max 6 versions per mode, tracked in `PROMPT_LOG.md`).
- **Held-out freeze guard**: `evaluation/run_phase3e.py` refuses to run `real`, `synthetic_held_out`, or `injection` suites unless code and prompt files are clean and committed in git.
- **Result provenance**: `evaluation/results/phase3e_results.csv` records commit hash, model, `seed`, `num_ctx`, and SHA-256 prompt hashes for every row; raw responses go to `evaluation/results/raw/<run_id>.jsonl` (git-ignored).

## 11. General Troubleshooting
If a service fails to start in baseline mode:
1. Run `docker compose ps` to see which container is unhealthy or exiting.
2. Run `docker compose logs <service>` to inspect the JSON error message.
3. Verify `.env` exists and ports `5432`, `8000–8003` are not already in use.

## 12. Phase 4: Approval UI, Safe Executor & Live Snapshot (PowerShell)

### Start the Approval Service (127.0.0.1 only)
```powershell
.\.venv\Scripts\python.exe -m approval_service.app --port 8050 --verify-window 90
```
Open `http://127.0.0.1:8050/` in your browser. By default, **DRY-RUN is ON** and **KILL SWITCH is OFF**.

### Run a Live Snapshot & Submit Diagnosis to the Approval UI
1. Ensure the Docker shop stack is running (`docker compose up -d`).
2. Optionally inject a fault (e.g., `bad_deploy_5xx` or `memory_leak`):
   ```powershell
   .\.venv\Scripts\python.exe -m faultinjector inject bad_deploy_5xx
   ```
3. Record ~3 minutes (180s) of read-only live telemetry, run `agentic_sre` (`--llm mock` or `--llm ollama`), and submit the resulting `Diagnosis` to `http://127.0.0.1:8050`:
   ```powershell
   .\.venv\Scripts\python.exe scripts\live_snapshot.py --duration-seconds 180 --llm mock
   ```
   *(Limit: because `live_snapshot.py` has no prior quiet baseline before the snapshot starts, faults like `traffic_spike` that rely on baseline-vs-spike ratios are harder to detect until Phase 5 adds Prometheus.)*
4. In the UI at `http://127.0.0.1:8050/`:
   - Enter your operator name (recorded as `human:<name>`).
   - Inspect `summary`, `affected_service`, `confidence` alongside `rule_evidence_score`, `evidence` finding IDs, and `proposed_action` (`risk_level`, `rationale`).
   - Click **Approve Action** (hash-bound, single-use, 10-minute expiry) or **Reject** (requires a reason).
   - Keep **DRY-RUN: ON** to preview the exact `docker compose` command, or click **Disable Dry-Run (Go Live)** and confirm to run real Docker remediation + 90s post-action verification.
   - Always run `.\.venv\Scripts\python.exe -m faultinjector reset` between fault demos to restore clean `faultinjector` state.

### Verify the Hash-Chained Audit Log
```powershell
.\.venv\Scripts\python.exe -m approval_service.audit verify
```
Returns exit code `0` if every entry's `seq`, `prev_hash`, and `entry_hash` are intact, or exit code `1` with the exact line and mismatch if tampered.

### Run Phase 4 Tests
```powershell
# Unit tests (no Docker required)
.\.venv\Scripts\python.exe -m pytest -k "phase4" -m "not docker" -v

# All Phase 4 tests including live Docker check
.\.venv\Scripts\python.exe -m pytest -k "phase4" -v
```

## 13. Phase 5: Live Observability Stack & `LiveBackend` (PowerShell)

### Start / Stop the Observability Stack (Never `-v` or `prune`)
```powershell
# Start shop + observability stacks (bound to 127.0.0.1)
docker compose up -d
docker compose -f docker-compose.observability.yml up -d

# Stop observability containers while keeping TSDB/Loki data
docker compose -f docker-compose.observability.yml down
```
- Prometheus: `http://127.0.0.1:9090`
- Loki: `http://127.0.0.1:3100`
- Grafana: `http://127.0.0.1:3000` (user/password from `.env`)
- Change Tracker `/metrics` & `/health`: `http://127.0.0.1:9108`

### Establish a Clean Healthy Baseline After `faultinjector reset`
Because Prometheus and Loki retain up to 2d / 24h of history (including earlier faults and `[1m]` `rate()`/`histogram_quantile()` windows), isolate any new run using an explicit window:
1. Run `.\.venv\Scripts\python.exe -m faultinjector reset` and wait for healthy `/health` 200 responses.
2. Wait at least **65–90 seconds** so Prometheus `[1m]` histogram/rate windows drain past the reset, plus **2–3 minutes** of healthy quiet traffic if relying on a trailing window (`--window-minutes 10`), **or** pass `--start` strictly after `T_reset + 65s`.

### Run Read-Only Detection & Investigation Against Live Prometheus + Loki
```powershell
# Detect over the last 10 minutes (or set $env:BACKEND = "live")
.\.venv\Scripts\python.exe -m agentic_sre detect --backend live --window-minutes 10

# Investigate over an explicit UTC window
.\.venv\Scripts\python.exe -m agentic_sre investigate --backend live --start 2026-12-13T18:09:00Z --end 2026-12-13T18:15:00Z --llm mock

# Run live parity comparison (FakeBackend via capture_case vs LiveBackend)
.\.venv\Scripts\python.exe scripts\live_parity_check.py --scenarios healthy bad_deploy_5xx

# Run Phase 5 offline unit tests
.\.venv\Scripts\python.exe -m pytest tests/test_phase5_observability.py tests/test_phase5_live_monitor.py -m "not docker and not llm" -v
```

## 14. Phase 5 Stage C: Running `live_monitor` + Approval UI Routine (PowerShell)

### Start Order (3 Terminals + Operator Browser)
1. **Docker stack & baseline check** (Terminal 3):
   ```powershell
   docker compose up -d
   docker compose -f docker-compose.observability.yml up -d
   .\.venv\Scripts\python.exe -m faultinjector status
   ```
2. **Ollama (`qwen2.5:3b`)** (Terminal 1):
   ```powershell
   & "$env:LOCALAPPDATA\Programs\Ollama\ollama.exe" serve
   ```
3. **Approval UI (`http://127.0.0.1:8050`)** (Terminal 2):
   ```powershell
   .\.venv\Scripts\python.exe -m approval_service.app --port 8050 --verify-window 90
   ```
   - **Keyboard step**: Open `http://127.0.0.1:8050/`, enter your operator name, click **Disable Dry-Run (Go Live)**, and confirm.
4. **Live Monitor (`15s` loop, `90s` warm-up)** (Terminal 4; set `OLLAMA_KEEP_ALIVE=30m` if you want to avoid 4–7s model reload latency between runs):
   ```powershell
   $env:OLLAMA_KEEP_ALIVE = "30m"
   .\.venv\Scripts\python.exe -m live_monitor --llm ollama --model qwen2.5:3b --window-minutes 10 --warmup-seconds 90 --reset-state
   ```
   Wait until Terminal 4 prints `"armed": true` before injecting anything.

### Remaining Fault Runs (Run 1 = Approve & Verify; Run 2 = Reject with Reason)
Run these 5 scenarios one at a time in Terminal 3 (`bad_deploy_5xx` Run 1 & Run 2 are already recorded):
`db_pool_exhaustion`, `memory_leak`, `slow_dependency`, `crash_loop`, `traffic_spike`.

For each `<fault>`:
```powershell
# --- Run 1 (Approve + Verify) ---
# Ensure Terminal 4 prints "armed": true first
.\.venv\Scripts\python.exe -m faultinjector inject <fault>
# [AT KEYBOARD] Wait for Terminal 4 "action": "submitted" -> open http://127.0.0.1:8050/ ->
#   click "Approve Action" -> wait ~90s for Verifier outcome.
.\.venv\Scripts\python.exe scripts\stage_c_runner.py record --label <fault>_run1 --scenario <fault> --kind fault_run1
.\.venv\Scripts\python.exe -m faultinjector reset
# Wait for Terminal 4 cooldown (65s) + warm-up (90s -> "armed": true).

# --- Run 2 (Detect + Diagnose Only -> Reject) ---
.\.venv\Scripts\python.exe -m faultinjector inject <fault>
# [AT KEYBOARD] Wait for Terminal 4 "action": "submitted" -> open http://127.0.0.1:8050/ ->
#   click "Reject" with a clear reason (e.g. "Stage C run 2 detection-only test").
.\.venv\Scripts\python.exe scripts\stage_c_runner.py record --label <fault>_run2 --scenario <fault> --kind fault_run2
.\.venv\Scripts\python.exe -m faultinjector reset
# Wait for Terminal 4 cooldown + warm-up ("armed": true).
```

### Two 15-Minute Healthy Windows (30 Min Total False-Alarm Check)
With no fault active and Terminal 4 showing `"armed": true`, leave `live_monitor` running undisturbed for **30 minutes** (two 15-minute windows). Verify `0` false-alarm incidents appear in Terminal 4 or `http://127.0.0.1:8050/`.

### Two Benign Events (No Fault Injected)
With Terminal 4 showing `"armed": true`, run each benign event one at a time (writes into `evaluation/results/raw/stagec_benign/` without touching `cases_real/`), waiting ~3 minutes of healthy `"armed": true` traffic after each:
```powershell
.\.venv\Scripts\python.exe scripts\stage_c_runner.py benign-event --scenario benign_restart
.\.venv\Scripts\python.exe scripts\stage_c_runner.py benign-event --scenario benign_version_bump
```

### Manual `memory_leak` Comparison: `restart_service` vs. `rollback_deployment`
*(Pause or ignore `live_monitor` during these manual UI submissions, or run with `live_monitor` stopped so it doesn't auto-submit a duplicate; keep `approval_service.app` running with Dry-Run OFF.)*
```powershell
# --- Pass A: restart_service ---
.\.venv\Scripts\python.exe -m faultinjector inject memory_leak
Start-Sleep -Seconds 60
.\.venv\Scripts\python.exe scripts\stage_c_runner.py submit-manual --service payments --action restart_service
# [AT KEYBOARD] Approve in http://127.0.0.1:8050/ and wait 90s for Verifier outcome.
.\.venv\Scripts\python.exe -m faultinjector reset

# --- Pass B: rollback_deployment ---
.\.venv\Scripts\python.exe -m faultinjector inject memory_leak
Start-Sleep -Seconds 60
.\.venv\Scripts\python.exe scripts\stage_c_runner.py submit-manual --service payments --action rollback_deployment
# [AT KEYBOARD] Approve in http://127.0.0.1:8050/ and wait 90s for Verifier outcome.
.\.venv\Scripts\python.exe -m faultinjector reset
```

### Print Updated Stage C Table & Verify Audit Chain
```powershell
.\.venv\Scripts\python.exe scripts\stage_c_runner.py table
.\.venv\Scripts\python.exe -m approval_service.audit verify
```

### Stop Cleanly
Press `Ctrl+C` in Terminals 1–4; optionally stop containers without wiping volumes (`docker compose -f docker-compose.observability.yml down` and `docker compose down`).
