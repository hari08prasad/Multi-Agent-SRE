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
