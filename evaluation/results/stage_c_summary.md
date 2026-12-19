# Stage C Evaluation Summary (Sanitised)

Structured CSV companion: [stage_c_summary.csv](stage_c_summary.csv)  
Full narrative & findings: [docs/STAGE_C_RESULTS.md](../../docs/STAGE_C_RESULTS.md)

## Headline Metrics (`qwen2.5:3b`, `BACKEND=live`, Frozen `ad65110` Prompts)

| Metric | Result | Notes |
| :--- | :--- | :--- |
| Automated fault detection | **12 / 12 (100%)** | `time_to_detect_s`: `19.14s` – `46.39s` |
| Healthy false alarms (`30m`, 2 windows) | **0 / 2 windows (0 alarms)** | No spurious incidents or LLM calls |
| Benign operational events | **0 / 2 incidents** | `benign_restart` (`138.03s`), `benign_version_bump` (`146.95s`) |
| Affected service accuracy | **12 / 12 (100%)** | Every run named the true target service |
| Root-cause category accuracy | **11 / 12 (91.7%)** | `db_pool_exhaustion_run2` labeled `bad_deploy` on `checkout` |
| LLM proposed action == registry fix | **3 / 12 (25.0%)** | LLM proposed `restart_service` on **11 / 12** runs |
| `ACTION_PLAYBOOK` == registry fix | **12 / 12 (100%)** | Deterministic playbook recovered all 12 targets |
| Fallback rate | **0 / 12 (0%)** | Zero schema retries/fallbacks |
| LLM confidence vs. `rule_evidence_score` | **`0.8` fixed** vs. **`0.481` – `0.899`** | Model confidence uncalibrated across all 12 runs |
| LLM inference latency (`llm_seconds`) | **`4.329s` – `4.904s` warm** (`n=8`) | **`9.368s` – `13.453s` cold** (`n=4`, `4.4–8.3s` model load) |
| Run 1 automated recovery (LLM action) | **0 / 6** (`4` `not_recovered`, `2` `failed`) | Reflects LLM `restart_service` bias + `memory_leak` override persistence |
| Manual `memory_leak` comparison | **`rollback_deployment` recovered** | `restart_service` **`not_recovered`** (memory `+8.38 MiB/min`, 1 restart) |

## Caveats Summary

1. **Action bias & Run 1 outcomes:** All Run 1 approvals executed the LLM's `proposed_action` unchanged (`restart_service` in 5 of 6 faults), so `0/6` automated recoveries measures the small model's action choice rather than detection, playbook mapping, execution, or verification.
2. **`memory_leak` registry label vs. verified fix:** `faultinjector/registry.py` (`correct_fix=restart_service`, unchanged) did not recover `memory_leak` in either automated Run 1 or manual testing; `rollback_deployment` recovered cleanly by removing the injected leak override.
3. **Failed `restart_service` executions:** `db_pool_exhaustion_run1` (`checkout` `/health` timed out after `90s` with HTTP `503`) and `crash_loop_run1` (`inventory` `/health` timed out after `90s` with connection refused) both failed because restarting preserves the injected fault environment.
4. **Operational constraints:** Small sample (`n=12` automated runs + `2` manual + `2` benign + `30m` healthy); `scale_service` >1 replica conflicts with fixed host ports (`8000`–`8003`) and `container_name` in base `docker-compose.yml`; clean `docker compose restart` in `benign_restart` did not increment Docker `RestartCount`.
