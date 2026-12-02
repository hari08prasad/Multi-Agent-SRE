# Plain-English Concepts Guide

This guide explains the core tools used in Agentic SRE without jargon.

---

## 1. Docker & Docker Compose
- **What it is**: Docker packages each microservice (`frontend`, `checkout`, `payments`, `inventory`) with its exact Python version and libraries into an isolated container so it runs identically on every laptop.
- **Docker Compose**: A single file (`docker-compose.yml`) that starts all containers together on a private virtual network. Inside that network, `frontend` can reach `checkout` simply by calling `http://checkout:8003`.
- **Why we use it here**: Microservice incidents (memory leaks, crash loops, bad deploys) happen across containers. Docker lets us simulate them safely on one machine and later lets our Safe Executor restart or roll back containers.

## 2. Structured JSON Logs & Trace IDs
- **What it is**: Instead of printing plain sentences like `Error buying mug`, our services print one JSON object per line:
  `{"timestamp": "...", "service": "checkout", "level": "ERROR", "message": "...", "trace_id": "a1b2c3d4"}`
- **Why `trace_id` matters**: One user click (`POST /buy`) hops across `frontend -> checkout -> inventory -> payments`. Sharing one `trace_id` across all four services lets you (and our Logs Agent) filter all logs belonging to a single failing request.

## 3. Prometheus (Metrics) — *wired in Phase 5, exposed in Phase 1*
- **What it is**: A time-series database that scrapes (fetches) `/metrics` from every service every few seconds and stores numbers over time.
- **Four metrics every service exposes**:
  1. `http_requests_total` — how many requests arrived (traffic).
  2. `http_request_errors_total` — how many failed with HTTP 5xx (errors).
  3. `http_request_duration_seconds` — a histogram of response times so we can compute **p95 latency** (the speed of the slowest 5% of requests).
  4. `process_memory_bytes` — how much RAM the service is using (catches memory leaks before an OOM kill).

## 4. Loki & Promtail (Logs) — *added in Phase 5*
- **Promtail** is a lightweight log collector that reads container `stdout` JSON logs.
- **Loki** stores and indexes those logs by labels (like `service="checkout"`), acting like "Prometheus for logs." Our Logs Agent will query Loki when investigating an incident.

## 5. LangGraph (Multi-Agent Investigation) — *added in Phase 3*
- **What it is**: A Python framework for building AI workflows as a graph of steps (nodes) sharing a state dictionary.
- **Why a graph instead of one big prompt?** We separate concerns:
  - **Metrics Agent** checks latency, error rate, and memory.
  - **Logs Agent** searches error logs and trace IDs.
  - **Changes Agent** checks recent deploys or config changes.
  - **Coordinator** merges their findings into one diagnosis + one safe proposed action.
- **Safety boundary**: Agents only *read* and *propose*. Only a separate Python executor—after a human clicks **Approve**—can touch Docker.
