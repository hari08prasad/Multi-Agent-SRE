# Prompt Tuning Log (Phase 3E)

Tuning is allowed **only** on synthetic DEV and `real_dev` splits, capped at **6 prompt versions per mode** (aiming for at most 3 versions).

## Multi & Single Prompts (`agentic_sre/llm/prompts/`)

| Version | Prompt File Hashes (first 16 of SHA-256) | What Changed | Synthetic DEV (`n=22` fault, `2` healthy) | Real DEV (`n=6` fault) |
| :--- | :--- | :--- | :--- | :--- |
| `v1` | `multi_system.txt`: `f2f5fdf5df7077ad`<br>`single_system.txt`: `37749735a6d84603` | Initial A2 prompts: free-text `short_rationale` last (`<=25 words`), `alternatives` max 3 items, untrusted log data rule, changes-as-context rule, origin-over-caller rule, strict `finding_id` citation, allowlist bounds, and low-confidence human-review rule. | Cat: `19/22`<br>Svc: `21/22`<br>LLM Action: `6/22`<br>Playbook Action: `21/22`<br>Att1 Valid: `21/22`, Fallbacks: `0/22`<br>Healthy no-diag: `2/2` | Cat: `5/6`<br>Svc: `6/6`<br>LLM Action: `2/6`<br>Playbook Action: `6/6`<br>Att1 Valid: `6/6`, Fallbacks: `0/6` |
| `v2` **(FROZEN)** | `multi_system.txt`: `f2f5fdf5df7077ad`<br>`single_system.txt`: `37749735a6d84603`<br>`category_definitions.txt`: `bde7a5f08750fbb0` | Added neutral one-line definitions for each allowed category (`category_definitions.txt`) in the user prompt for both `multi` and `single` modes (no injector wording copied; no action-mapping hints). | Cat: `22/22`<br>Svc: `22/22`<br>LLM Action: `5/22`<br>Playbook Action: `22/22`<br>Att1 Valid: `22/22`, Fallbacks: `0/22`<br>Healthy no-diag: `2/2` | Cat: `6/6`<br>Svc: `6/6`<br>LLM Action: `1/6`<br>Playbook Action: `6/6`<br>Att1 Valid: `6/6`, Fallbacks: `0/6` |

> **Finding on DEV:** Adding neutral category definitions raised `qwen2.5:3b` category accuracy from `19/22` to `22/22` (synthetic DEV) and `5/6` to `6/6` (`real_dev`). `qwen2.5:3b` still frequently proposes `restart_service` for issues whose registry fix is `rollback_deployment` or `scale_service` (`5/22` and `1/6` raw LLM action accuracy vs. `22/22` and `6/6` code-mapped playbook action accuracy). Per protocol, we did not patch action selection in the prompt; prompts were frozen at `v2`.
