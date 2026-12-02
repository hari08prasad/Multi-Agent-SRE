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

## 8. General Troubleshooting
If a service fails to start in baseline mode:
1. Run `docker compose ps` to see which container is unhealthy or exiting.
2. Run `docker compose logs <service>` to inspect the JSON error message.
3. Verify `.env` exists and ports `5432`, `8000–8003` are not already in use.
