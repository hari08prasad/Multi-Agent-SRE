# Prompt Tuning Log (Phase 3E)

Tuning is allowed **only** on synthetic DEV and `real_dev` splits, capped at **6 prompt versions per mode** before freezing and committing prompts prior to any held-out evaluation.

## Multi Mode (`agentic_sre/llm/prompts/multi_system.txt`)

| Version | File SHA-256 (first 16) | What Changed | DEV Results |
| :--- | :--- | :--- | :--- |
| `v1` | `f3560f3f1f6f79e0` | Initial multi-mode system prompt: untrusted log data rule, changes-as-context rule, origin-over-caller rule, strict finding ID citation, allowlist bounds, and low-confidence human-review instruction. | Pending Stage 2 DEV tuning (Stage 1 smoke test only). |
