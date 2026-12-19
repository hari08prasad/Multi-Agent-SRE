# Phase 5 Stage C — Live Closed-Loop Evaluation Results

## 1. Setup & Configuration

- **Monitor:** `live_monitor` polling Prometheus (`:9090`) and Loki (`:3100`) every `15s` over a sliding `10m` window (`BACKEND=live`, read-only `LiveBackend`, `warmup_seconds=90`, `warmup_healthy_polls=3`, `cooldown_seconds=65`).
- **Model:** `qwen2.5:3b` via local Ollama (`temperature=0`, `num_ctx=4096`, `num_predict=400`, multi-agent mode, frozen `ad65110` prompts unchanged).
- **Approval & Execution:** `approval_service.app` on `127.0.0.1:8050` with Dry-Run **OFF**, `verify_window=90`s, `action_timeout=90`s, `DockerComposeRunner` (`shell=False`), and SHA-256 hash-chained `audit.jsonl`.
- **Protocol:** 2 runs per fault across all 6 faults (`bad_deploy`, `db_pool_exhaustion`, `memory_leak`, `slow_dependency`, `crash_loop`, `traffic_spike`), reset to clean baseline + re-armed between runs:
  - **Run 1:** Human approved & executed the LLM's `proposed_action` unchanged, then waited for `Verifier`.
  - **Run 2:** Human rejected in the UI (detection + diagnosis telemetry only).
- **Provenance:** Telemetry & outcomes summarized from local Stage C run records (`evaluation/results/raw/stage_c_results.json`, git-ignored) and the SQLite approval store (`approval_service/data/incidents.db`). No pipeline, detector threshold, prompt, or `faultinjector/registry.py` entry was modified.

---

## 2. Automated Fault Runs (12 Runs: 6 Faults x 2 Runs)

| Run | Scenario | Time to Detect (s) | Category | Service | LLM Action | Playbook Action | Registry Fix | LLM Match | Playbook Match | Rule Evidence Score | LLM Conf | Fallback | Verification / Approval Outcome |
| :--- | :--- | ---: | :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: | :--- | :--- |
| `bad_deploy_run1` | `bad_deploy` | 31.57 | `bad_deploy` | `frontend` | `restart_service` | `rollback_deployment` | `rollback_deployment` | No | Yes | 0.863 | 0.8 | No | `not_recovered` (`frontend` error rate `31.4% > 5.0%`) |
| `bad_deploy_run2` | `bad_deploy` | 21.52 | `bad_deploy` | `frontend` | `restart_service` | `rollback_deployment` | `rollback_deployment` | No | Yes | 0.863 | 0.8 | No | `rejected` (Run 2 protocol) |
| `db_pool_exhaustion_run1` | `db_pool_exhaustion` | 29.89 | `db_connection_pool` | `checkout` | `restart_service` | `rollback_deployment` | `rollback_deployment` | No | Yes | 0.484 | 0.8 | No | `failed` (execution `/health` 503 timeout; see Sec. 6d) |
| `db_pool_exhaustion_run2` | `db_pool_exhaustion` | 29.99 | `bad_deploy` | `checkout` | `rollback_deployment` | `rollback_deployment` | `rollback_deployment` | Yes | Yes | 0.484 | 0.8 | No | `rejected` (Run 2 protocol) |
| `memory_leak_run1` | `memory_leak` | 33.32 | `resource_memory` | `payments` | `restart_service` | `restart_service` | `restart_service` | Yes | Yes | 0.770 | 0.8 | No | `not_recovered` (1 restart; memory `+11.90 MiB/min`, caller `checkout` p95 `4.450s`) |
| `memory_leak_run2` | `memory_leak` | 28.62 | `resource_memory` | `payments` | `restart_service` | `restart_service` | `restart_service` | Yes | Yes | 0.770 | 0.8 | No | `rejected` (Run 2 protocol) |
| `slow_dependency_run1` | `slow_dependency` | 46.39 | `dependency_latency` | `payments` | `restart_service` | `rollback_deployment` | `rollback_deployment` | No | Yes | 0.899 | 0.8 | No | `not_recovered` (`payments` p95 `2.962s`, `checkout` `2.950s`, `frontend` `2.944s`) |
| `slow_dependency_run2` | `slow_dependency` | 42.25 | `dependency_latency` | `payments` | `restart_service` | `rollback_deployment` | `rollback_deployment` | No | Yes | 0.899 | 0.8 | No | `rejected` (Run 2 protocol) |
| `crash_loop_run1` | `crash_loop` | 21.27 | `config_error` | `inventory` | `restart_service` | `rollback_deployment` | `rollback_deployment` | No | Yes | 0.481 | 0.8 | No | `failed` (execution `/health` connection refused; see Sec. 6d) |
| `crash_loop_run2` | `crash_loop` | 19.14 | `config_error` | `inventory` | `restart_service` | `rollback_deployment` | `rollback_deployment` | No | Yes | 0.812 | 0.8 | No | `rejected` (Run 2 protocol) |
| `traffic_spike_run1` | `traffic_spike` | 26.09 | `traffic_overload` | `frontend` | `restart_service` | `scale_service` | `scale_service` | No | Yes | 0.720 | 0.8 | No | `not_recovered` (`frontend` memory climbing `+6.83 MiB/min`, `+10.24 MiB`, `30%` of limit) |
| `traffic_spike_run2` | `traffic_spike` | 25.58 | `traffic_overload` | `frontend` | `restart_service` | `scale_service` | `scale_service` | No | Yes | 0.720 | 0.8 | No | `rejected` (Run 2 protocol) |

### Diagnosis & Ollama Timing Breakdown (Automated Runs)

| Run | Diagnosis Total (s) | LLM Time (s) | Submit Time (s) | Model Load (ms) | Prompt Eval (ms) | Eval (ms) | Eval Tok/s | Prompt Tokens | GPU Placement |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `bad_deploy_run1` | 11.871 | 11.726 | 11.935 | 6734.38 | 668.39 | 2050.33 | 59.99 | 1605 | `n/a (recorded before change)` |
| `bad_deploy_run2` | 9.504 | 9.368 | 9.588 | 4417.44 | 644.71 | 2056.38 | 59.81 | 1607 | `n/a (recorded before change)` |
| `db_pool_exhaustion_run1` | 10.610 | 10.475 | 10.709 | 5460.57 | 818.58 | 1975.67 | 73.39 | 2401 | `100% GPU` |
| `db_pool_exhaustion_run2` | 13.648 | 13.453 | 13.740 | 8347.07 | 811.39 | 1986.78 | 72.98 | 2423 | `100% GPU` |
| `memory_leak_run1` | 4.997 | 4.840 | 5.067 | 4.65 | 619.75 | 1862.66 | 74.09 | 2092 | `100% GPU` |
| `memory_leak_run2` | 5.044 | 4.904 | 5.118 | 4.76 | 635.82 | 1828.43 | 75.47 | 2092 | `100% GPU` |
| `slow_dependency_run1` | 4.464 | 4.329 | 4.509 | 3.61 | 459.47 | 1574.60 | 74.30 | 1343 | `100% GPU` |
| `slow_dependency_run2` | 4.519 | 4.400 | 4.580 | 4.48 | 572.29 | 1532.93 | 75.67 | 1346 | `100% GPU` |
| `crash_loop_run1` | 4.827 | 4.676 | 4.904 | 10.57 | 715.68 | 1495.52 | 74.22 | 1957 | `100% GPU` |
| `crash_loop_run2` | 4.717 | 4.583 | 4.799 | 3.50 | 735.00 | 1534.17 | 72.35 | 2069 | `100% GPU` |
| `traffic_spike_run1` | 4.832 | 4.629 | 4.891 | 3.40 | 494.63 | 1830.20 | 74.31 | 1524 | `100% GPU` |
| `traffic_spike_run2` | 4.593 | 4.338 | 4.659 | 3.78 | 530.71 | 1497.09 | 74.14 | 1363 | `100% GPU` |

---

## 3. Manual `memory_leak` Action Comparison (`rollback_deployment` vs. `restart_service`)

Injected `memory_leak` on `payments` (`160m` limit, `RESPONSE_CACHE_ENABLED=true`), waited `60s` for memory growth, submitted via `scripts/stage_c_runner.py submit-manual`, approved & executed in the UI, and waited for `Verifier`:

| Run Label | Action Tested | Target Service | Registry `correct_fix` Label | Verification Outcome | Verifier Reasons |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `memory_leak_manual_rollback` | `rollback_deployment` | `payments` | `restart_service` (unchanged) | **`recovered`** | `payments` and callers passed `/health`; error rate `0.0%`, p95 `0.005s`, restarts `0`, memory slope `0.04 MiB/min` are healthy. |
| `memory_leak_manual_restart` | `restart_service` | `payments` | `restart_service` (unchanged) | **`not_recovered`** | `payments` restarted `1` time(s) during verification; `payments` memory still climbing at `8.38 MiB/min` (`+55.05 MiB`, `44%` of limit); caller `checkout` p95 `4.700s`, caller `frontend` p95 `4.600s` (`> 1.000s` limit). |

---

## 4. Healthy Operation Check (30-Minute Window)

- **Scope:** Live stack running under normal `loadgen` traffic with `live_monitor` armed across two 15-minute sliding windows (`30` minutes total).
- **Result:** **`0` false alarms** (`0` incidents opened, `0` LLM calls triggered).

---

## 5. Benign Operational Events (2 Scenarios)

Captured with `scripts/stage_c_runner.py benign-event` (`real_dev`, no fault injected) and verified against `DetectorConfig()`:

| Scenario | Case Label | Duration (s) | Operational Event | Incidents Opened | Notes |
| :--- | :--- | ---: | :--- | ---: | :--- |
| `benign_restart` | `stagec_benign_restart` | 138.03 | `docker compose -p agentic-sre restart payments` | **0** | Clean `SIGTERM` restart kept `RestartCount=0` (`changes: []`); 2 transient errors (`3.77% < 5.0%`) did not trip detection. |
| `benign_version_bump` | `stagec_benign_bump` | 146.95 | `frontend SERVICE_VERSION v1.0.0 -> v1.0.1` | **0** | Recorded 1 `version` change event without metric degradation; detector stayed silent. |

---

## 6. Key Findings & Caveats

- **(a) LLM Action Bias vs. Deterministic Playbook:** `qwen2.5:3b` proposed `restart_service` in **11 of 12** automated runs (only `db_pool_exhaustion_run2` proposed `rollback_deployment`) and matched `registry_correct_fix` in **3 of 12 (`25.0%`)** runs (`db_pool_exhaustion_run2`, `memory_leak_run1`, `memory_leak_run2`). Meanwhile, the code's deterministic `ACTION_PLAYBOOK` (`agentic_sre/llm/mock.py`) matched `registry_correct_fix` in **12 of 12 (`100.0%`)** runs, because localization and categorization were accurate (**12 of 12** right `service`, **11 of 12** right `category` — only `db_pool_exhaustion_run2` labeled `bad_deploy` on `checkout`).
- **(b) `memory_leak` Registry Fix vs. Verified Recovery:** In `faultinjector/registry.py`, `memory_leak.correct_fix` is labeled `restart_service` (unchanged). In `memory_leak_run1`, `restart_service` was proposed by the LLM, matched both `ACTION_PLAYBOOK` and `registry_correct_fix`, and was approved/executed — yet the verifier reported **`not_recovered`** (`payments` restarted `1` time during verification; memory climbed at `11.90 MiB/min`, `+65.07 MiB`, `49%` of limit; `checkout` caller p95 `4.450s`). In the controlled manual comparison, **`rollback_deployment` recovered** (`0.04 MiB/min` slope, `0` restarts, `0.005s` p95), whereas **`restart_service` did not recover** (`8.38 MiB/min` slope, `1` restart). Thus `restart_service` in the registry does not eliminate the persistent `RESPONSE_CACHE_ENABLED=true` leak override and does not match the verified effective fix (`rollback_deployment`). Both results are reported above; the registry was **not** modified.
- **(c) Why Run 1 Recovery Was `0 of 6`:** Every Run 1 approval intentionally executed the LLM's `proposed_action` unchanged (never overriding with `ACTION_PLAYBOOK`). Consequently, `0 of 6` automated recoveries primarily reflects the 3B model picking `restart_service` (`5` faults needing `rollback_deployment` or `scale_service`) plus the `memory_leak` restart persistence behavior — **not** detector, investigation, executor, or verifier malfunction.
- **(d) Exact Execution Errors on the Two `failed` Incidents:** Both `failed` statuses occurred because `restart_service` keeps the broken override environment active after `docker compose restart`, so the post-restart `/health` check in `approval_service/runner.py` timed out after `90s`:
  - **`db_pool_exhaustion_run1` (`checkout`):**
    > `restart_service ran for 'checkout', but /health check failed: Timed out after 90s (HTTP 503)`
    `checkout` restarted with `DB_POOL_SIZE=1` and `DB_POOL_RETAIN_CONNECTIONS=true`, immediately leaked its sole DB connection on incoming `loadgen` traffic, and returned HTTP `503` from `/health` for all `90s`.
  - **`crash_loop_run1` (`inventory`):**
    > `restart_service ran for 'inventory', but /health check failed: Timed out after 90s ([WinError 10061] No connection could be made because the target machine actively refused it)`
    `inventory` restarted with the invalid `DATABASE_URL` (`tcp://postgres:5432/shop`), exited `1` repeatedly during startup validation, and never opened port `8001` during the `90s` wait.
- **(e) Confidence Calibration vs. Rule Score:** LLM `confidence` was **`0.8` in every single automated run (12 of 12)** regardless of whether the proposed action matched the fix, whereas independent `rule_evidence_score` varied across **`0.481` to `0.899`** (`0.48` to `0.90`).
- **(f) Warm vs. Cold LLM Latency:** Warm `qwen2.5:3b` (`100% GPU`, `72.35–75.67 tok/s`, `n=8`) took **`4.329s` to `4.904s`** (`4.3–5.0s`; `4.464–5.044s` total diagnosis time) with `load_duration_ms` of `3.40–10.57ms`. The 4 cold/reload calls (`bad_deploy_run1`, `bad_deploy_run2`, `db_pool_exhaustion_run1`, `db_pool_exhaustion_run2`) took **`9.368s` to `13.453s`** (`9.4–13.5s`; `9.504–13.648s` total diagnosis time) because Ollama spent `4,417.44–8,347.07ms` loading weights into VRAM.
- **(g) Sample Size, Scaling & Benign Restart Mechanics:**
  - **Small `n`:** `12` automated runs (`2` deterministic repeats per fault across `6` single-fault scenarios) plus `2` manual comparisons, `2` benign events, and `1` 30-minute healthy window.
  - **`scale_service` Docker Compose limit:** `DockerComposeRunner` cannot scale any shop service to `>1` replica on the base `docker-compose.yml` because each service binds a fixed host port (`8000`–`8003`) and fixed `container_name`.
  - **Clean `RestartCount` behavior:** `docker compose restart payments` in `benign_restart` stopped/started cleanly (`exit 0`) without incrementing Docker's `RestartCount` (`restart_count=0.0`, `changes: []`), because Docker increments `RestartCount` only when a crashed container is restarted by its restart policy.
