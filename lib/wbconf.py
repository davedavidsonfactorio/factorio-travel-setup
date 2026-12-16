"""Portable configuration and state helpers for factorio-workbench (Ubuntu/Linux + macOS).

Stdlib only, Python 3.9+. Config lives at ~/.config/factorio-workbench/config.json
(override with FACTORIO_WB_CONFIG). State lives under ~/.local/share/factorio-workbench/state
(override with FACTORIO_WB_STATE).
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, Optional, Tuple

CONFIG_PATH = "~/.config/factorio-workbench/config.json"
STATE_ROOT = "~/.local/share/factorio-workbench/state"
LIB_DIR = "~/.local/share/factorio-workbench/lib"
HOOKS_DIR = "~/.local/share/factorio-workbench/hooks"

DEFAULTS: Dict[str, Any] = {
    "name": "Dave",
    "code_dir": "~/code",
    "vault_dir": "~/vault",
    "harnesses": ["antigravity", "codex"],
    "codex_home": "",
    "gemini_home": "",
    "factorio_bin": "",
    "recall_skip_pages": ["Voice Profile"],
    "inject_skip_memories": [],
    "memory_trigger_ask": False,
    "review_ttl_minutes": 45,
}

_PATH_KEYS = ("code_dir", "vault_dir", "codex_home", "gemini_home", "factorio_bin", "voice_profile")


def config_path() -> str:
    return os.path.expanduser(os.environ.get("FACTORIO_WB_CONFIG") or CONFIG_PATH)


def load(path: Optional[str] = None) -> Dict[str, Any]:
    cfg = dict(DEFAULTS)
    p = os.path.expanduser(path or config_path())
    try:
        with open(p, encoding="utf-8") as f:
            user = json.load(f)
        if isinstance(user, dict):
            cfg.update(user)
    except (OSError, ValueError):
        pass
    if os.environ.get("VAULT_DIR"):
        cfg["vault_dir"] = os.environ["VAULT_DIR"]
    for key in _PATH_KEYS:
        val = cfg.get(key)
        if isinstance(val, str) and val:
            cfg[key] = os.path.expanduser(val)
    if not cfg.get("voice_profile"):
        cfg["voice_profile"] = os.path.join(cfg["vault_dir"], "Projects", "Voice Profile.md")
    return cfg


def state_root() -> str:
    return os.path.expanduser(os.environ.get("FACTORIO_WB_STATE") or STATE_ROOT)


def state_dir(name: str) -> str:
    path = os.path.join(state_root(), name)
    os.makedirs(path, exist_ok=True)
    return path


def memory_dir(cfg: Optional[Dict[str, Any]] = None) -> str:
    """Claude Code's memory directory for code_dir (e.g. ~/.claude/projects/-home-user-code/memory)."""
    if os.environ.get("FACTORIO_WB_MEMORY_DIR"):
        return os.path.expanduser(os.environ["FACTORIO_WB_MEMORY_DIR"])
    cfg = cfg or load()
    code_dir = os.path.abspath(os.path.expanduser(cfg.get("code_dir") or "~/code"))
    slug = re.sub(r"[^A-Za-z0-9]", "-", code_dir)
    return os.path.expanduser(f"~/.claude/projects/{slug}/memory")


def append_capped(path: str, text: str, cap_bytes: int) -> None:
    if not text:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)
        size = f.tell()
    if size > cap_bytes:
        tmp = f"{path}.{os.getpid()}.tmp"
        try:
            with open(path, "rb") as rf:
                cur = rf.seek(0, os.SEEK_END)
                if cur <= cap_bytes:
                    return
                rf.seek(cur - cap_bytes // 2)
                tail = rf.read()
            nl = tail.find(bytes([10]))
            if nl >= 0:
                tail = tail[nl + 1:]
            with open(tmp, "wb") as wf:
                wf.write(tail)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


def prune_old(directory: str, suffixes: Tuple[str, ...], max_age_days: int) -> None:
    """Prune old session state files at most once per day per directory."""
    marker = os.path.join(directory, ".last_prune")
    now = time.time()
    try:
        if now - os.path.getmtime(marker) < 86400:
            return
    except OSError:
        pass
    try:
        with open(marker, "w") as f:
            f.write(str(int(now)))
    except OSError:
        return
    cutoff = now - max_age_days * 86400
    try:
        for name in os.listdir(directory):
            if not name.endswith(suffixes):
                continue
            full = os.path.join(directory, name)
            try:
                if os.path.getmtime(full) < cutoff:
                    os.unlink(full)
            except OSError:
                continue
    except OSError:
        pass


def review_scope() -> str:
    """Pair Antigravity hooks and shells without a shared conversation ID."""
    import hashlib

    pane = os.environ.get("ORCA_PANE_KEY")
    if pane:
        return "pane-" + hashlib.sha256(pane.encode()).hexdigest()[:48]  # Keep the marker under the gate’s 64-character limit.
    pid = os.getppid()
    for _ in range(32):
        if pid <= 1:
            break
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
                name, _, tail = f.read().rpartition(")")
            fields = tail.split()
            if name.partition("(")[2] == "agy":
                return f"agy-{pid}-{fields[19]}"
            pid = int(fields[1])
        except (OSError, ValueError, IndexError):
            break
    return ""
