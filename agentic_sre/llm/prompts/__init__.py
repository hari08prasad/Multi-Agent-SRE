"""Prompt loader and SHA-256 hashing helpers for reproducible LLM runs."""

from __future__ import annotations

import hashlib
import json

from agentic_sre.config import PROMPTS_DIR


def hash_prompt_text(text: str) -> str:
    """Return a deterministic SHA-256 hex digest for prompt tracking."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_prompt(name: str) -> str:
    """Read a prompt file from `agentic_sre/llm/prompts/<name>.txt`."""
    path = PROMPTS_DIR / f"{name}.txt"
    return path.read_text(encoding="utf-8").strip()


def load_category_definitions() -> dict[str, str]:
    """Read neutral one-line category definitions for user prompts."""
    raw = load_prompt("category_definitions")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("category_definitions.txt must contain a JSON object")
    return {str(k): str(v) for k, v in parsed.items()}


def get_prompt_hashes() -> dict[str, str]:
    """Return `{filename: sha256}` for all prompt files in `PROMPTS_DIR`."""
    if not PROMPTS_DIR.is_dir():
        return {}
    return {
        p.name: hash_prompt_text(p.read_text(encoding="utf-8").strip())
        for p in sorted(PROMPTS_DIR.glob("*.txt"))
    }
