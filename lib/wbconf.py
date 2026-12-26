"""Portable configuration and state helpers for factorio-workbench (Ubuntu/Linux + macOS).

Stdlib only, Python 3.9+. Config lives at ~/.config/factorio-workbench/config.json
(override with FACTORIO_WB_CONFIG). State lives under ~/.local/share/factorio-workbench/state
(override with FACTORIO_WB_STATE).
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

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


def trusted_vault_dir() -> str:
    """Resolve `vault_dir` exclusively from persistent workbench config on disk (ignoring `VAULT_DIR`/`FACTORIO_WB_CONFIG` env overrides)."""
    raw_v = str(DEFAULTS["vault_dir"])
    cfg_p = os.path.expanduser(CONFIG_PATH)
    try:
        with open(cfg_p, encoding="utf-8") as f:
            user = json.load(f)
        if isinstance(user, dict) and isinstance(user.get("vault_dir"), str) and user["vault_dir"].strip():
            raw_v = user["vault_dir"].strip()
    except (OSError, ValueError):
        pass
    return os.path.expanduser(raw_v)


def state_root() -> str:
    return os.path.expanduser(os.environ.get("FACTORIO_WB_STATE") or STATE_ROOT)


def state_dir(name: str) -> str:
    path = os.path.join(state_root(), name)
    os.makedirs(path, exist_ok=True)
    return path


def validate_private_memory_dir(mem_dir: str | os.PathLike, cfg: Optional[Dict[str, Any]] = None) -> str:
    """Enforce that `mem_dir` never points inside or overlaps synchronized `vault_dir` (including via symlinks)."""
    raw_m = os.path.abspath(os.path.expanduser(os.fspath(mem_dir)))
    m_real = os.path.realpath(raw_m)
    loaded = cfg if cfg is not None else load()
    vault_roots = {
        os.path.realpath(os.path.abspath(os.path.expanduser(str(loaded.get("vault_dir") or DEFAULTS["vault_dir"])))),
        os.path.realpath(os.path.abspath(trusted_vault_dir())),
    }
    for v_real in vault_roots:
        if not v_real:
            continue
        if m_real == v_real or m_real.startswith(v_real + os.sep) or v_real.startswith(m_real + os.sep):
            raise ValueError(
                f"refused memory store {mem_dir!r} (-> {m_real}): overlaps synchronized vault {v_real} "
                "(memories must remain private and unsynced)"
            )
    return raw_m


def ensure_private_dir_0700(dir_path: str | os.PathLike, cfg: Optional[Dict[str, Any]] = None) -> str:
    """Validate `dir_path` is outside `vault_dir`, non-symlink, user-owned, and tightened to `0700`."""
    raw_d = validate_private_memory_dir(dir_path, cfg)
    if os.path.islink(raw_d):
        raise ValueError(f"refused symlinked private directory: {dir_path!r}")
    os.makedirs(raw_d, mode=0o700, exist_ok=True)
    st = os.lstat(raw_d)
    if os.path.islink(raw_d) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"private path is not a regular directory: {dir_path!r}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ValueError(f"private directory {dir_path!r} is not owned by current user")
    if (st.st_mode & 0o077) != 0:
        os.chmod(raw_d, 0o700)
        if (os.lstat(raw_d).st_mode & 0o077) != 0:
            raise ValueError(f"failed tightening permissions on private directory {dir_path!r} to 0700")
    return raw_d


def memory_dir(cfg: Optional[Dict[str, Any]] = None) -> str:
    """Private unsynced canonical memory directory (~/.local/share/factorio-workbench/memory)."""
    if os.environ.get("FACTORIO_WB_MEMORY_DIR"):
        return os.path.expanduser(os.environ["FACTORIO_WB_MEMORY_DIR"])
    if cfg and cfg.get("memory_dir"):
        return os.path.expanduser(str(cfg["memory_dir"]))
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return os.path.join(os.path.expanduser(xdg_data), "factorio-workbench", "memory")
    return os.path.expanduser("~/.local/share/factorio-workbench/memory")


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


_TOK_BOUND = r"(?:^|(?<=[^0-9A-Za-z]))"
SECRET_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("AWS access key", _TOK_BOUND + r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Za-z])"),
    ("GitHub token", _TOK_BOUND + r"(?:gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,})"),
    ("GitLab token", _TOK_BOUND + r"gl(?:pat|rt|dt|ptt|ft|imt|oas|agent|cbt|soat)-[0-9A-Za-z_-]{20,}"),
    ("API key sk-", _TOK_BOUND + r"sk-[A-Za-z0-9_-]{20,}"),
    ("Google API key", _TOK_BOUND + r"AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z])"),
    ("Google OAuth token", _TOK_BOUND + r"ya29\.[0-9A-Za-z_-]{20,}"),
    ("JWT", _TOK_BOUND + r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)


def scan_text_secrets(label: str, text: str) -> Optional[str]:
    for kind, rx in SECRET_PATTERNS:
        if re.search(rx, text, re.ASCII):
            return f"refused: {kind} detected in {label}"
    return None


_STREAM_TOKEN_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
_STREAM_TOKEN_PREFIXES = (
    b"eyJ",
    b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_", b"github_pat_",
    b"sk-",
    b"glpat-", b"glrt-", b"gldt-", b"glptt-", b"glft-", b"glimt-", b"gloas-", b"glagent-", b"glcbt-", b"glsoat-",
    b"ya29.",
)


def scan_stream_window_secrets(
    label: str,
    window: bytes,
    default_overlap: int = 16384,
    max_token_bytes: int = 65536,
) -> Tuple[Optional[str], bytes]:
    """Scan `window` for secrets and return `(error_or_None, next_carry)` preserving unfinished 24-64 KiB tokens across chunks."""
    if not window:
        return None, b""
    sec_err = scan_text_secrets(label, window.decode("latin-1"))
    if sec_err:
        return sec_err, b""

    wlen = len(window)
    earliest_tail_start = wlen
    pos = 0
    while True:
        eyj = window.find(b"eyJ", pos)
        if eyj < 0:
            break
        end = eyj + 3
        limit = min(wlen, eyj + max_token_bytes + 2)
        while end < limit and window[end] in _STREAM_TOKEN_BYTES:
            end += 1
        if (end - eyj) > max_token_bytes and b"." in window[eyj:end]:
            return f"refused: oversized JWT-like bearer candidate (> {max_token_bytes} bytes) in {label}", b""
        if end == wlen:
            earliest_tail_start = min(earliest_tail_start, max(0, eyj - 2))
            break
        pos = end + 1

    # Also check any trailing `[A-Za-z0-9_.-]+` token run reaching the end of `window`
    t_idx = wlen
    t_limit = max(0, wlen - (max_token_bytes + 2))
    while t_idx > t_limit and window[t_idx - 1] in _STREAM_TOKEN_BYTES:
        t_idx -= 1
    if t_idx < wlen:
        tail_tok = window[t_idx:]
        if (wlen - t_idx) > max_token_bytes:
            if b"eyJ" in tail_tok and b"." in tail_tok:
                return f"refused: oversized JWT-like bearer candidate (> {max_token_bytes} bytes) in {label}", b""
            if any(tail_tok.startswith(pfx) for pfx in _STREAM_TOKEN_PREFIXES):
                return f"refused: oversized secret token candidate (> {max_token_bytes} bytes) in {label}", b""
        elif b"eyJ" in tail_tok or any(pfx in tail_tok for pfx in _STREAM_TOKEN_PREFIXES):
            earliest_tail_start = min(earliest_tail_start, max(0, t_idx - 2))

    if earliest_tail_start < wlen:
        keep_n = min(wlen, max(default_overlap, (wlen - earliest_tail_start) + 64))
    else:
        keep_n = min(wlen, default_overlap)
    return None, (window[-keep_n:] if keep_n > 0 else b"")


def is_orca_ide_binary(cand: str) -> bool:
    if not cand or not os.path.isfile(cand) or not os.access(cand, os.X_OK):
        return False
    try:
        r = subprocess.run([cand, "--help"], capture_output=True, text=True, timeout=3)
        out_low = ((r.stdout or "") + (r.stderr or "")).lower()
        return "worktree" in out_low or "agent-context" in out_low
    except (OSError, subprocess.SubprocessError):
        return False


def orca_path_status(home_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    """Verify `shutil.which('orca')` resolves to Orca IDE CLI (never GNOME screen reader `/usr/bin/orca`)."""
    h = Path(home_dir) if home_dir is not None else Path(os.path.expanduser("~"))
    which_orca = shutil.which("orca")
    saw_non_ide = False
    shadowed = False

    if which_orca:
        if is_orca_ide_binary(which_orca):
            return {
                "cli": which_orca,
                "which_orca": which_orca,
                "path_ok": True,
                "shadowed": False,
                "saw_non_ide": False,
            }
        saw_non_ide = True
        shadowed = True

    shim_cand = str(h / ".config" / "orca" / "linux-orca-cli-shim" / "orca")
    for cand in (shutil.which("orca-ide"), shim_cand):
        if not cand or cand == which_orca:
            continue
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            if is_orca_ide_binary(cand):
                return {
                    "cli": cand,
                    "which_orca": which_orca,
                    "path_ok": not shadowed,
                    "shadowed": shadowed,
                    "saw_non_ide": saw_non_ide,
                }
            saw_non_ide = True

    return {
        "cli": None,
        "which_orca": which_orca,
        "path_ok": False,
        "shadowed": shadowed,
        "saw_non_ide": saw_non_ide,
    }


def find_orca_cli() -> Tuple[Optional[str], bool]:
    """Return (cli_path, saw_non_ide_without_fallback), ignoring Ubuntu GNOME's /usr/bin/orca screen reader."""
    st = orca_path_status()
    return st["cli"], bool(st["saw_non_ide"] and not st["cli"])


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


def fsync_dir(dir_path: str | Path, strict: bool = False) -> None:
    """Fsync a directory file descriptor on POSIX filesystems (`strict=True` propagates OSError)."""
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
    except OSError:
        if strict:
            raise
        return
    try:
        os.fsync(fd)
    except OSError:
        if strict:
            raise
    finally:
        try:
            os.close(fd)
        except OSError:
            if strict:
                raise


def write_all_bytes(fd: int, data: bytes) -> None:
    """Write the complete byte buffer to `fd`, looping on short POSIX writes."""
    view = memoryview(data)
    total = 0
    length = len(view)
    while total < length:
        written = os.write(fd, view[total:])
        if written <= 0:
            raise OSError("short write (0 bytes written)")
        total += written


def atomic_write_json(path: str | Path, data: Any, fsync_parent: bool = True) -> None:
    p = os.fspath(path)
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{p}.{os.getpid()}.{int(time.monotonic_ns() % 1_000_000_000)}.tmp"
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        write_all_bytes(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, p)
    if fsync_parent and parent:
        fsync_dir(parent)


_GIT_CONTEXT_ENV_KEYS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX")


def git_common_dir(repo_path: str | Path, timeout: float = 5.0) -> Optional[str]:
    """Return canonical realpath of Git common dir across primary checkouts and linked worktrees."""
    rp = os.path.expanduser(str(repo_path))
    if not os.path.exists(rp):
        return None
    clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_CONTEXT_ENV_KEYS}
    try:
        r = subprocess.run(
            ["git", "-C", rp, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, env=clean_env, timeout=timeout,
        )
        if r.returncode == 0 and r.stdout.strip():
            return os.path.realpath(r.stdout.strip())
        r2 = subprocess.run(
            ["git", "-C", rp, "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, env=clean_env, timeout=timeout,
        )
        if r2.returncode == 0 and r2.stdout.strip():
            raw = r2.stdout.strip()
            joined = raw if os.path.isabs(raw) else os.path.join(rp, raw)
            return os.path.realpath(joined)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def code_review_marker_path(common_dir: str, tree_oid: str, kind: str = "code") -> str:
    real_common = os.path.realpath(common_dir)
    digest = hashlib.sha256(f"{real_common}\0{tree_oid}\0{kind}".encode("utf-8")).hexdigest()
    trees_dir = os.path.join(state_dir("cross-review"), "trees")
    os.makedirs(trees_dir, exist_ok=True)
    return os.path.join(trees_dir, f"{digest}.json")


def write_code_review_marker(
    common_dir: str,
    tree_oid: str,
    target_commit_oid: str,
    base_oid: str,
    kind: str,
    verdict: str,
    authorizes_push: bool,
    has_blockers: bool,
    reviewer: str,
    round_num: int,
    now: Optional[float] = None,
) -> Optional[str]:
    if not common_dir or not tree_oid or kind != "code":
        return None
    real_common = os.path.realpath(common_dir)
    marker = code_review_marker_path(real_common, tree_oid, kind="code")
    payload = {
        "ts": now if now is not None else time.time(),
        "git_common_dir": real_common,
        "target_tree_oid": tree_oid,
        "target_commit_oid": target_commit_oid,
        "base_oid": base_oid,
        "kind": kind,
        "verdict": verdict,
        "authorizes_push": bool(authorizes_push),
        "has_blockers": bool(has_blockers),
        "reviewer": reviewer,
        "round": int(round_num),
    }
    atomic_write_json(marker, payload)
    return marker


def load_authorizing_code_review(
    repo_or_common_dir: str | Path,
    tree_oid: str,
    ttl_minutes: Optional[float] = None,
    now: Optional[float] = None,
    base_oid: Optional[str] = None,
    target_commit_oid: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not repo_or_common_dir or not tree_oid:
        return None
    raw = os.path.expanduser(str(repo_or_common_dir))
    # Fast-check if raw is already a git common dir (contains HEAD + objects) to save a subprocess when pre-resolved
    if os.path.isdir(raw) and os.path.isfile(os.path.join(raw, "HEAD")) and os.path.isdir(os.path.join(raw, "objects")):
        common = os.path.realpath(raw)
    else:
        common = git_common_dir(raw)
    if not common:
        return None
    ttl = float(ttl_minutes if ttl_minutes is not None else (load().get("review_ttl_minutes") or 45.0))
    now_s = now if now is not None else time.time()
    path = os.path.join(
        state_root(),
        "cross-review",
        "trees",
        hashlib.sha256(f"{common}\0{tree_oid}\0code".encode("utf-8")).hexdigest() + ".json",
    )
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("git_common_dir") != common or data.get("target_tree_oid") != tree_oid:
        return None
    if data.get("kind") != "code" or data.get("authorizes_push") is not True:
        return None
    if data.get("has_blockers") is True or data.get("verdict") not in ("ok", "adjudicated_ok"):
        return None
    if target_commit_oid and str(data.get("target_commit_oid") or "") != target_commit_oid:
        return None
    if base_oid and str(data.get("base_oid") or "") != base_oid:
        return None
    ts = float(data.get("ts") or 0.0)
    if not (0.0 <= (now_s - ts) <= ttl * 60.0):
        return None
    return data


def has_authorizing_code_review(
    repo_or_common_dir: str | Path,
    tree_oid: str,
    ttl_minutes: Optional[float] = None,
    now: Optional[float] = None,
    base_oid: Optional[str] = None,
    target_commit_oid: Optional[str] = None,
) -> bool:
    return (
        load_authorizing_code_review(
            repo_or_common_dir,
            tree_oid,
            ttl_minutes=ttl_minutes,
            now=now,
            base_oid=base_oid,
            target_commit_oid=target_commit_oid,
        )
        is not None
    )


DEFAULT_QUOTA_COOLDOWN_S = 900.0  # 15m cap for ambiguous clock or bare quota errors
MAX_QUOTA_COOLDOWN_S = 14 * 86400.0
MIN_QUOTA_COOLDOWN_S = 30.0

_DURATION_RESET_RX = re.compile(
    r"(?:resets?|try again|retry)\s+(?:in|after)\s+"
    r"(?:(?P<d>\d+)\s*d(?:ays?)?\s*)?"
    r"(?:(?P<h>\d+)\s*h(?:ours?|rs?)?\s*)?"
    r"(?:(?P<m>\d+)\s*m(?:in(?:ute)?s?)?\s*)?"
    r"(?:(?P<s>\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?)?",
    re.IGNORECASE,
)
_UTC_ISO_RX = re.compile(r"\b(20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)\b")


def quota_cooldowns_path() -> str:
    return os.path.join(state_root(), "quota-cooldowns.json")


def quota_cooldowns_lock_path() -> str:
    return os.path.join(state_root(), "quota-cooldowns.json.lock")


@contextmanager
def _hold_quota_lock() -> Iterator[None]:
    lock_p = quota_cooldowns_lock_path()
    os.makedirs(os.path.dirname(lock_p), exist_ok=True)
    fd = os.open(lock_p, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def parse_quota_cooldown_seconds(detail: str, now: Optional[float] = None) -> float:
    text = detail or ""
    now_s = now if now is not None else time.time()
    for m in _DURATION_RESET_RX.finditer(text):
        gd = m.groupdict()
        if any(gd.get(k) for k in ("d", "h", "m", "s")):
            secs = (
                float(gd["d"] or 0) * 86400.0
                + float(gd["h"] or 0) * 3600.0
                + float(gd["m"] or 0) * 60.0
                + float(gd["s"] or 0)
            )
            if secs > 0:
                return max(MIN_QUOTA_COOLDOWN_S, min(MAX_QUOTA_COOLDOWN_S, secs))
    m_iso = _UTC_ISO_RX.search(text)
    if m_iso:
        raw_iso = m_iso.group(1)
        try:
            parsed = dt.datetime.fromisoformat(raw_iso.replace("Z", "+00:00"))
            secs = parsed.timestamp() - now_s
            if secs > 0:
                return max(MIN_QUOTA_COOLDOWN_S, min(MAX_QUOTA_COOLDOWN_S, secs))
        except ValueError:
            pass
    return DEFAULT_QUOTA_COOLDOWN_S


def format_duration_short(seconds: float) -> str:
    s = max(0.0, float(seconds))
    if s >= 3600.0:
        return f"{s / 3600.0:.1f}h"
    if s >= 60.0:
        return f"{max(1, int(round(s / 60.0)))}m"
    return f"{max(1, int(round(s)))}s"


def load_active_quota_cooldowns(now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    now_s = now if now is not None else time.time()
    path = quota_cooldowns_path()
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return {}
    pools = doc.get("pools") if isinstance(doc, dict) and isinstance(doc.get("pools"), dict) else doc
    if not isinstance(pools, dict):
        return {}
    active: Dict[str, Dict[str, Any]] = {}
    for key, val in pools.items():
        if not isinstance(key, str) or not isinstance(val, dict):
            continue
        try:
            exp = float(val.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            continue
        if exp > now_s:
            active[key] = dict(val)
    return active


def update_quota_cooldowns(
    updates: Dict[str, Optional[Dict[str, Any]]],
    now: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """Atomically update or clear `(provider, quota_pool)` entries under permanent sibling lockfile."""
    now_s = now if now is not None else time.time()
    path = quota_cooldowns_path()
    with _hold_quota_lock():
        pools: Dict[str, Dict[str, Any]] = {}
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    doc = json.load(f)
                raw_pools = doc.get("pools") if isinstance(doc, dict) and isinstance(doc.get("pools"), dict) else doc
                if isinstance(raw_pools, dict):
                    for k, v in raw_pools.items():
                        if isinstance(k, str) and isinstance(v, dict):
                            try:
                                if float(v.get("expires_at") or 0.0) > now_s:
                                    pools[k] = dict(v)
                            except (TypeError, ValueError):
                                continue
            except (OSError, ValueError):
                pools = {}
        for pool_key, entry in updates.items():
            if entry is None:
                pools.pop(pool_key, None)
            else:
                pools[pool_key] = dict(entry)
        atomic_write_json(path, {"pools": pools}, fsync_parent=True)
        return pools
