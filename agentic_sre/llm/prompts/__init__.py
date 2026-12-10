"""Prompt loader and SHA-256 hashing helpers for reproducible LLM runs."""

from __future__ import annotations

import hashlib

from agentic_sre.config import PROMPTS_DIR


def hash_prompt_text(text: str) -> str:
    """Return a deterministic SHA-256 hex digest for prompt tracking."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_prompt(name: str) -> str:
    """Read a prompt file from `agentic_sre/llm/prompts/<name>.txt`."""
    path = PROMPTS_DIR / f"{name}.txt"
    return path.read_text(encoding="utf-8").strip()


def get_prompt_hashes() -> dict[str, str]:
    """Return `{filename: sha256}` for all prompt files in `PROMPTS_DIR`."""
    if not PROMPTS_DIR.is_dir():
        return {}
    return {
        p.name: hash_prompt_text(p.read_text(encoding="utf-8").strip())
        for p in sorted(PROMPTS_DIR.glob("*.txt"))
    }
