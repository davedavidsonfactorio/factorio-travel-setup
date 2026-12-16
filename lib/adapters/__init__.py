"""Harness adapters for Claude Code, Codex CLI, and Gemini CLI."""
from __future__ import annotations

from adapters import claude, codex, gemini

_REGISTRY = {
    "claude": claude,
    "codex": codex,
    "gemini": gemini,
}


def get(name: str):
    if name not in _REGISTRY:
        raise KeyError(f"unknown harness adapter: {name}")
    return _REGISTRY[name]
