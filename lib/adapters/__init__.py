"""Harness adapters for Antigravity CLI, Codex CLI, Claude Code, and Gemini CLI."""
from __future__ import annotations

from adapters import antigravity, claude, codex, gemini

_REGISTRY = {
    "antigravity": antigravity,
    "claude": claude,
    "codex": codex,
    "gemini": gemini,
}


def get(name: str):
    if name not in _REGISTRY:
        raise KeyError(f"unknown harness adapter: {name}")
    return _REGISTRY[name]
