"""Portable configuration and state helpers for factorio-workbench (Ubuntu/Linux + macOS).

Stdlib only, Python 3.9+. Config lives at ~/.config/factorio-workbench/config.json
(override with FACTORIO_WB_CONFIG). State lives under ~/.local/share/factorio-workbench/state
(override with FACTORIO_WB_STATE).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ORCA_SKILLS: Tuple[str, ...] = ("orca-cli", "orchestration")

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
    "opus_review_model": "claude-opus-5-5-high",
    "gemini_review_model": "gemini-4-carbon-high",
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


def find_orca_cli() -> Tuple[Optional[str], bool]:
    """Return (cli_path, saw_non_ide), ignoring Ubuntu GNOME's /usr/bin/orca screen reader."""
    seen: List[str] = []
    saw_non_ide = False
    for name in ("orca", "orca-ide"):
        cand = shutil.which(name)
        if not cand or cand in seen:
            continue
        seen.append(cand)
        try:
            r = subprocess.run([cand, "--help"], capture_output=True, text=True, timeout=3)
            out_low = ((r.stdout or "") + (r.stderr or "")).lower()
            if "worktree" in out_low or "agent-context" in out_low:
                return cand, False
            saw_non_ide = True
        except (OSError, subprocess.SubprocessError):
            pass
    return None, saw_non_ide


def missing_orca_skills(home_dir: Path | str, harnesses: Iterable[str]) -> List[str]:
    """Return Orca bundled skills missing from shared or active-harness skill directories."""
    h = Path(home_dir)
    active = set(harnesses)
    roots = [h / ".agents" / "skills"]
    if "antigravity" in active:
        roots.append(h / ".gemini" / "config" / "skills")
    if "claude" in active:
        roots.append(h / ".claude" / "skills")
    missing: List[str] = []
    for skill in ORCA_SKILLS:
        if any(not (root / skill / "SKILL.md").is_file() for root in roots):
            missing.append(skill)
    return missing


def git_global_identity() -> Tuple[str, str]:
    """Return global git (user.name, user.email), or empty strings when unset."""
    vals: List[str] = []
    for key in ("user.name", "user.email"):
        val = ""
        try:
            r = subprocess.run(["git", "config", "--global", "--get", key], capture_output=True, text=True, timeout=3)
            if r.returncode == 0:
                val = (r.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            pass
        vals.append(val)
    return vals[0], vals[1]


def codex_expected_hooks(hooks_dir: Path | str) -> List[Tuple[str, str, str]]:
    hd = Path(hooks_dir)
    return [
        ("UserPromptSubmit", "", f"WB_HOOK_ADAPTER=codex {hd / 'memory-inject.py'}"),
        ("PreToolUse", "Bash", f"WB_HOOK_ADAPTER=codex {hd / 'memory-inject.py'}"),
        ("PreToolUse", "Bash", f"WB_HOOK_ADAPTER=codex {hd / 'helper-hint.sh'}"),
        ("PreToolUse", "Bash", f"WB_HOOK_ADAPTER=codex {hd / 'wait-guard.sh'}"),
        ("PreToolUse", "Bash", f"WB_HOOK_ADAPTER=codex {hd / 'review-gate.sh'}"),
        ("Stop", "", str(hd / "daily-log-stop.sh")),
    ]


def _parse_codex_hook_states_fallback(text: str) -> Dict[str, Dict[str, Any]]:
    """Conservative Python 3.9-3.10 fallback for [hooks.state.*] entries without tomllib."""
    states: Dict[str, Dict[str, Any]] = {}
    cur_key: Optional[str] = None
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("["):
            header = s.split("#", 1)[0].strip()
            m = re.match(r'^\[hooks\.state\."([^"]+)"\]$', header)
            cur_key = m.group(1) if m else None
            if cur_key is not None:
                states.setdefault(cur_key, {})
            continue
        if cur_key is None or "=" not in s:
            continue
        k, v = [part.strip() for part in s.split("=", 1)]
        if k == "trusted_hash":
            qm = re.match(r'^"([^"]*)"(?:\s*(?:#.*)?)$', v) or re.match(r"^'([^']*)'(?:\s*(?:#.*)?)$", v)
            states[cur_key]["trusted_hash"] = qm.group(1) if qm else ""
        elif k == "enabled":
            bare = v.split("#", 1)[0].strip().lower()
            if bare == "false":
                states[cur_key]["enabled"] = False
            elif bare == "true":
                states[cur_key]["enabled"] = True
    return states


def _load_codex_hook_states(config_toml: Path) -> Dict[str, Dict[str, Any]]:
    if not config_toml.is_file():
        return {}
    try:
        raw_text = config_toml.read_text(encoding="utf-8")
    except OSError:
        return {}
    for mod_name in ("tomllib", "tomli"):
        try:
            mod = __import__(mod_name)
            data = mod.loads(raw_text)
            state = (data.get("hooks") or {}).get("state") or {}
            if isinstance(state, dict):
                return {k: v for k, v in state.items() if isinstance(k, str) and isinstance(v, dict)}
            return {}
        except ImportError:
            continue
        except ValueError:
            return {}
    return _parse_codex_hook_states_fallback(raw_text)


def codex_hooks_trust_status(
    config_toml: Path | str,
    hooks_json: Path | str,
    expected_hooks: Iterable[Tuple[str, str, str]],
) -> Tuple[int, int]:
    """Count expected workbench hooks that have enabled trust entries in Codex config.toml."""
    expected = list(expected_hooks)
    total = len(expected)
    hj = Path(hooks_json)
    if not hj.is_file():
        return 0, total
    try:
        doc = json.loads(hj.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, total
    hooks_map = doc.get("hooks") if isinstance(doc, dict) else None
    if not isinstance(hooks_map, dict):
        return 0, total

    states = _load_codex_hook_states(Path(config_toml))
    if not states:
        return 0, total
    path_variants = tuple(dict.fromkeys((str(hj), str(hj.resolve()))))

    trusted = 0
    for ev, matcher, cmd in expected:
        ev_snake = re.sub(r"(?<!^)(?=[A-Z])", "_", ev).lower()
        groups = hooks_map.get(ev) or []
        slot: Optional[Tuple[int, int]] = None
        for g_idx, g in enumerate(groups):
            if not isinstance(g, dict) or (g.get("matcher") or "") != (matcher or ""):
                continue
            for h_idx, h in enumerate(g.get("hooks") or []):
                if isinstance(h, dict) and h.get("command") == cmd:
                    slot = (g_idx, h_idx)
                    break
            if slot is not None:
                break
        if slot is None:
            continue
        g_idx, h_idx = slot
        for pfx in path_variants:
            entry = states.get(f"{pfx}:{ev_snake}:{g_idx}:{h_idx}")
            if isinstance(entry, dict) and bool(entry.get("trusted_hash")) and entry.get("enabled") is not False:
                trusted += 1
                break
    return trusted, total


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
