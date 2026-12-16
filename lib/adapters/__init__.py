"""Harness adapters for Claude Code and Gemini CLI."""
from __future__ import annotations

from adapters import claude, gemini

_REGISTRY = {
    "claude": claude,
    "gemini": gemini,
}


def get(name: str):
    if name not in _REGISTRY:
        raise KeyError(f"unknown harness adapter: {name}")
    return _REGISTRY[name]
