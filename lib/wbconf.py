"""Portable configuration and state helpers for factorio-workbench (Ubuntu/Linux + macOS).

Stdlib only, Python 3.9+. Config lives at ~/.config/factorio-workbench/config.json
(override with WB_CONFIG). State lives under ~/.local/share/factorio-workbench/state
(override with WB_STATE).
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
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:
    fcntl = None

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
    "git_hooks_mode": "global",
    "extra_repo_roots": [],
    "opus_review_model": "claude-opus-5-5-high",
    "gemini_review_model": "gemini-4-carbon-high",
}

_PATH_KEYS = ("code_dir", "vault_dir", "codex_home", "gemini_home", "factorio_bin", "voice_profile")


PACKS = ("core", "rust", "rust-bevy", "blender-3d", "factorio")
VIEWER_BIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_CRATE_OR_TARGET_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_IDENT_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_PKG_IDENT_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")
_TARGET_SPEC_RX = re.compile(
    r"^(?:(?:lib|bins|tests|doc)|(?:test|bin|bench|example):[A-Za-z0-9][A-Za-z0-9_-]{0,127}|[A-Za-z0-9][A-Za-z0-9_-]{0,127})$"
)
_SPEC_STR_VAL_RX = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SHELL_META_RX = re.compile(r"[;&|`$<>\\\n\r\x00'\"()]")
FULL_RELEASE_GATES = frozenset({"lavapipe_luma", "skyblock_bench_zero_alloc", "wesl_check", "manifest_sync"})
SHOT_RESOLUTIONS = frozenset({"800p", "1080p", "both"})
SHOT_VIEWS = frozenset({"z0", "z-1", "z+1", "xray"})
_CONFIG_LIMIT = 64 * 1024
_warned_paths = set()


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _valid_safe_rel_path(
    val: Any, *, suffix: Optional[str] = None, allow_trailing_slash: bool = False, allow_glob: bool = False
) -> bool:
    if not isinstance(val, str) or not (1 <= len(val) <= 512):
        return False
    if val.startswith(("/", "~", "-")) or _SHELL_META_RX.search(val):
        return False
    check = val[:-1] if (allow_trailing_slash and val.endswith("/") and len(val) > 1) else val
    if not check or check.endswith("/") or "//" in check:
        return False
    parts = check.split("/")
    for seg in parts:
        if not seg or seg in (".", "..") or ":" in seg:
            return False
        if not allow_glob and any(ch in seg for ch in ("*", "?", "[", "]", "{", "}")):
            return False
    if suffix is not None:
        if not check.endswith(suffix) or len(parts[-1]) <= len(suffix):
            return False
    return True


def _valid_safe_rel_dir(val: Any) -> bool:
    return _valid_safe_rel_path(val, allow_trailing_slash=True, allow_glob=False)


def _valid_safe_rel_glob(val: Any) -> bool:
    return _valid_safe_rel_path(val, allow_trailing_slash=False, allow_glob=True)


def _valid_str_list(val: Any, item_pred: Any) -> bool:
    return isinstance(val, list) and all(isinstance(x, str) and bool(item_pred(x)) for x in val)


def _valid_invariants_table(val: Any) -> bool:
    if not isinstance(val, dict):
        return False
    allowed = {
        "core_crates_no_engine_deps",
        "disallowed_dep_prefixes",
        "wesl_dir",
        "max_wesl_files",
        "save_schema_check",
        "brand_check_script",
    }
    if not set(val.keys()).issubset(allowed):
        return False
    if "core_crates_no_engine_deps" in val and not _valid_str_list(
        val["core_crates_no_engine_deps"], _CRATE_OR_TARGET_RX.fullmatch
    ):
        return False
    if "disallowed_dep_prefixes" in val and not _valid_str_list(
        val["disallowed_dep_prefixes"], _CRATE_OR_TARGET_RX.fullmatch
    ):
        return False
    if "wesl_dir" in val and not _valid_safe_rel_dir(val["wesl_dir"]):
        return False
    if "max_wesl_files" in val and not (_is_strict_int(val["max_wesl_files"]) and 1 <= val["max_wesl_files"] <= 64):
        return False
    if "save_schema_check" in val:
        ssc = val["save_schema_check"]
        if not isinstance(ssc, dict) or set(ssc.keys()) != {"file", "const", "value"}:
            return False
        if not _valid_safe_rel_path(ssc["file"]):
            return False
        if not (isinstance(ssc["const"], str) and _IDENT_RX.fullmatch(ssc["const"])):
            return False
        if not (_is_strict_int(ssc["value"]) and 0 <= ssc["value"] <= 1_000_000):
            return False
    if "brand_check_script" in val and not _valid_safe_rel_path(val["brand_check_script"], suffix=".py"):
        return False
    return True


def _valid_wesl_table(val: Any) -> bool:
    if not isinstance(val, dict):
        return False
    allowed = {"shader_dir", "package_name", "entry_points", "specializations"}
    if not set(val.keys()).issubset(allowed):
        return False
    if "shader_dir" in val and not _valid_safe_rel_dir(val["shader_dir"]):
        return False
    if "package_name" in val and not (
        isinstance(val["package_name"], str) and _PKG_IDENT_RX.fullmatch(val["package_name"])
    ):
        return False
    if "entry_points" in val:
        eps = val["entry_points"]
        if not isinstance(eps, dict):
            return False
        for wf, fns in eps.items():
            if not _valid_safe_rel_path(wf, suffix=".wesl"):
                return False
            if not (isinstance(fns, list) and _valid_str_list(fns, _IDENT_RX.fullmatch)):
                return False
    if "specializations" in val:
        specs = val["specializations"]
        if not isinstance(specs, dict):
            return False
        for wf, matrices in specs.items():
            if not _valid_safe_rel_path(wf, suffix=".wesl") or not isinstance(matrices, list):
                return False
            for row in matrices:
                if not isinstance(row, dict):
                    return False
                for dk, dv in row.items():
                    if not (isinstance(dk, str) and _IDENT_RX.fullmatch(dk)):
                        return False
                    if isinstance(dv, bool) or _is_strict_int(dv):
                        continue
                    if isinstance(dv, str) and _SPEC_STR_VAL_RX.fullmatch(dv):
                        continue
                    return False
    return True


def _valid_slicing_table(val: Any) -> bool:
    if not isinstance(val, dict):
        return False
    allowed = {
        "wesl_package",
        "wesl_slice_targets",
        "asset_prefixes",
        "asset_slice_targets",
        "python_unittest_globs",
        "python_pytest_globs",
        "slice_test_targets",
        "full_test_targets",
        "full_release_gates",
    }
    if not set(val.keys()).issubset(allowed):
        return False
    if "wesl_package" in val and not (
        isinstance(val["wesl_package"], str) and _CRATE_OR_TARGET_RX.fullmatch(val["wesl_package"])
    ):
        return False
    if "wesl_slice_targets" in val and not _valid_str_list(val["wesl_slice_targets"], _TARGET_SPEC_RX.fullmatch):
        return False
    if "asset_prefixes" in val and not _valid_str_list(val["asset_prefixes"], _valid_safe_rel_dir):
        return False
    if "asset_slice_targets" in val and not _valid_str_list(val["asset_slice_targets"], _TARGET_SPEC_RX.fullmatch):
        return False
    if "python_unittest_globs" in val and not _valid_str_list(val["python_unittest_globs"], _valid_safe_rel_glob):
        return False
    if "python_pytest_globs" in val and not _valid_str_list(val["python_pytest_globs"], _valid_safe_rel_glob):
        return False
    for map_key in ("slice_test_targets", "full_test_targets"):
        if map_key in val:
            tbl = val[map_key]
            if not isinstance(tbl, dict):
                return False
            for pkg_name, tlist in tbl.items():
                if not (isinstance(pkg_name, str) and _CRATE_OR_TARGET_RX.fullmatch(pkg_name)):
                    return False
                if not _valid_str_list(tlist, _TARGET_SPEC_RX.fullmatch):
                    return False
    if "full_release_gates" in val and not _valid_str_list(
        val["full_release_gates"], lambda g: g in FULL_RELEASE_GATES
    ):
        return False
    return True


def _valid_manifests_table(val: Any) -> bool:
    if not isinstance(val, dict):
        return False
    allowed = {"precedence", "pin_only_budgets", "default_max_triangles"}
    if not set(val.keys()).issubset(allowed):
        return False
    if "precedence" in val and not _valid_str_list(val["precedence"], _valid_safe_rel_path):
        return False
    if "default_max_triangles" in val and not (
        _is_strict_int(val["default_max_triangles"]) and val["default_max_triangles"] >= 1
    ):
        return False
    if "pin_only_budgets" in val:
        pob = val["pin_only_budgets"]
        if not isinstance(pob, dict):
            return False
        for glb_rel, spec in pob.items():
            if not _valid_safe_rel_path(glb_rel, suffix=".glb"):
                return False
            if not isinstance(spec, dict) or not set(spec.keys()).issubset(
                {"max_triangles", "require_trim_streams"}
            ):
                return False
            if "max_triangles" not in spec or not (_is_strict_int(spec["max_triangles"]) and spec["max_triangles"] >= 1):
                return False
            if "require_trim_streams" in spec and not isinstance(spec["require_trim_streams"], bool):
                return False
    return True


def _valid_shots_table(val: Any) -> bool:
    if not isinstance(val, dict):
        return False
    allowed = {"canonical_stems", "rules"}
    if not set(val.keys()).issubset(allowed):
        return False
    if "canonical_stems" in val and not _valid_str_list(val["canonical_stems"], _CRATE_OR_TARGET_RX.fullmatch):
        return False
    if "rules" in val:
        rules = val["rules"]
        if not isinstance(rules, list):
            return False
        for rule in rules:
            if not isinstance(rule, dict):
                return False
            if not set(rule.keys()).issubset({"globs", "shots", "requires_export_globs", "uncovered"}):
                return False
            if "globs" not in rule or not (
                isinstance(rule["globs"], list)
                and rule["globs"]
                and _valid_str_list(rule["globs"], _valid_safe_rel_glob)
            ):
                return False
            if "shots" not in rule or not isinstance(rule["shots"], list):
                return False
            for s_entry in rule["shots"]:
                if not isinstance(s_entry, dict) or not set(s_entry.keys()).issubset({"stem", "res", "view"}):
                    return False
                if "stem" not in s_entry or not (
                    isinstance(s_entry["stem"], str) and _CRATE_OR_TARGET_RX.fullmatch(s_entry["stem"])
                ):
                    return False
                if "res" in s_entry and (
                    not isinstance(s_entry["res"], str) or s_entry["res"] not in SHOT_RESOLUTIONS
                ):
                    return False
                if "view" in s_entry and (
                    not isinstance(s_entry["view"], str) or s_entry["view"] not in SHOT_VIEWS
                ):
                    return False
            if "requires_export_globs" in rule and not _valid_str_list(
                rule["requires_export_globs"], _valid_safe_rel_glob
            ):
                return False
            if "uncovered" in rule and not isinstance(rule["uncovered"], bool):
                return False
    return True


def _env_path(key: str, default: str = "") -> str:
    name = "WB_" + key
    legacy = "FACTORIO_" + name
    new = os.getenv(name)
    old = os.getenv(legacy)
    if new and old and new != old and key not in _warned_paths:
        print(f"warning: {name} overrides conflicting {legacy}", file=sys.stderr)
        _warned_paths.add(key)
    return os.path.expanduser(new or old or default)


def _valid_branch(branch: Any) -> bool:
    if (
        not isinstance(branch, str)
        or branch.startswith("-")
        or branch == "HEAD"
        or "\0" in branch
    ):
        return False
    return (
        subprocess.run(
            ["git", "check-ref-format", "refs/heads/" + branch],
            env=scrub_git_context_env(),
            capture_output=True,
            timeout=3,
        ).returncode
        == 0
    )


def load_repo_config(repo_root: str | Path) -> dict:
    """Read bounded, strictly declarative hints. Never merge into user config."""
    path = Path(repo_root) / ".wb.toml"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValueError(f"cannot safely open {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _CONFIG_LIMIT:
            raise ValueError(f"{path} must be a regular file of at most 64 KiB")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(_CONFIG_LIMIT + 1)
    finally:
        os.close(fd)
    if len(raw) > _CONFIG_LIMIT:
        raise ValueError(f"{path} exceeds 64 KiB")
    try:
        import tomllib

        hints = tomllib.loads(raw.decode("utf-8"))
    except ImportError as exc:
        raise ValueError(".wb.toml requires Python 3.11 or newer") from exc
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"invalid {path}: {exc}") from exc
    validators = {
        "packs": lambda v: isinstance(v, list) and all(p in PACKS for p in v),
        "test_adapter": lambda v: v in ("pytest", "cargo-nextest", "factorio-lab"),
        "pytest_jobs": lambda v: type(v) is int and 1 <= v <= 16,
        "viewer_bin": lambda v: isinstance(v, str) and VIEWER_BIN.fullmatch(v),
        "integration_branch": _valid_branch,
        "invariants": _valid_invariants_table,
        "wesl": _valid_wesl_table,
        "slicing": _valid_slicing_table,
        "manifests": _valid_manifests_table,
        "shots": _valid_shots_table,
    }
    for key, value in hints.items():
        if key not in validators or not validators[key](value):
            raise ValueError(f"unknown or invalid .wb.toml key {key!r}")
    return hints


def _verified_linked_worktree_common_dir(repo_root: Path) -> Optional[Path]:
    """Return resolved common .git dir only when repo_root is a genuine linked git worktree."""
    probe = repo_root if repo_root.is_dir() else repo_root.parent
    wt_top: Optional[Path] = None
    cur = probe
    while True:
        dot_git = cur / ".git"
        if dot_git.is_symlink():
            return None
        if dot_git.is_file() or dot_git.is_dir():
            wt_top = cur
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    if wt_top is None:
        return None
    clean_env = scrub_git_context_env()
    raw_cdir = ""
    try:
        r = subprocess.run(
            ["git", "-C", str(wt_top), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            env=clean_env,
            timeout=5.0,
        )
        if r.returncode == 0 and r.stdout.strip():
            cand_raw = r.stdout.strip()
            raw_cdir = cand_raw if os.path.isabs(cand_raw) else os.path.normpath(os.path.join(str(wt_top), cand_raw))
    except (OSError, subprocess.SubprocessError):
        return None
    if not raw_cdir or os.path.islink(raw_cdir) or not os.path.isdir(raw_cdir):
        return None
    cdir_str = git_common_dir(wt_top)
    if not cdir_str or not os.path.isdir(cdir_str) or os.path.islink(cdir_str):
        return None
    cdir_res = Path(cdir_str).resolve()
    dot_git = wt_top / ".git"
    if dot_git.is_dir() and not dot_git.is_symlink():
        return cdir_res if dot_git.resolve() == cdir_res else None
    gdir_str, fast_cdir_str = fast_git_dirs(wt_top, allow_subprocess=True)
    if not gdir_str or not fast_cdir_str:
        return None
    gdir_res = Path(gdir_str).resolve()
    if Path(fast_cdir_str).resolve() != cdir_res:
        return None
    if gdir_res == cdir_res or gdir_res.parent != (cdir_res / "worktrees"):
        return None
    back_ptr = gdir_res / "gitdir"
    if back_ptr.is_symlink() or not back_ptr.is_file():
        return None
    try:
        raw_back = back_ptr.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw_back:
        return None
    back_p = Path(raw_back) if os.path.isabs(raw_back) else (gdir_res / raw_back)
    if back_p.resolve() != dot_git.resolve():
        return None
    return cdir_res


def is_trusted_repo(repo_root: str | Path) -> bool:
    """Return True if repo_root (or its genuine linked-worktree common .git parent) sits under code_dir."""
    expanded = Path(os.path.expanduser(str(repo_root)))
    if not expanded.exists():
        return False
    root = expanded.resolve()
    try:
        user = json.loads(Path(config_path()).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    code_dir = user.get("code_dir") if isinstance(user, dict) else None
    if not isinstance(code_dir, str) or not code_dir:
        return False
    trusted = Path(code_dir).expanduser()
    if not trusted.is_absolute():
        return False
    trusted_res = trusted.resolve()
    if trusted_res in root.parents:
        return True
    cdir_res = _verified_linked_worktree_common_dir(root)
    if cdir_res is not None and trusted_res in cdir_res.parent.parents:
        return True
    return False


def trusted_integration_branch(repo_root: str | Path) -> Optional[str]:
    """Only an explicitly configured local code directory can authorize cleanup."""
    if not is_trusted_repo(repo_root):
        return None
    return load_repo_config(Path(os.path.expanduser(str(repo_root))).resolve()).get("integration_branch")


def config_path() -> str:
    return _env_path("CONFIG", CONFIG_PATH)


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


def trusted_vault_dir()->str:
 _b=str(DEFAULTS['vault_dir']);_c=os.path.expanduser(CONFIG_PATH)
 try:
  with open(_c,encoding='utf-8')as f:_a=json.load(f)
  if isinstance(_a,dict)and isinstance(_a.get('vault_dir'),str)and _a['vault_dir'].strip():_b=_a['vault_dir'].strip()
 except(OSError,ValueError):pass
 return os.path.expanduser(_b)


def state_root() -> str:
    return _env_path("STATE", STATE_ROOT)


def state_dir(name: str) -> str:
    path = os.path.join(state_root(), name)
    os.makedirs(path, exist_ok=True)
    return path


def validate_private_memory_dir(mem_dir:str|os.PathLike,cfg:Optional[Dict[str,Any]]=None)->str:
 _b=os.path.abspath(os.path.expanduser(os.fspath(mem_dir)));m_real=os.path.realpath(_b);_c=cfg if cfg is not None else load();_a={os.path.realpath(os.path.abspath(os.path.expanduser(str(_c.get('vault_dir')or DEFAULTS['vault_dir'])))),os.path.realpath(os.path.abspath(trusted_vault_dir()))}
 for v_real in _a:
  if not v_real:continue
  if m_real==v_real or m_real.startswith(v_real+os.sep)or v_real.startswith(m_real+os.sep):raise ValueError(f'refused memory store {mem_dir!r} (-> {m_real}): overlaps synchronized vault {v_real} (memories must remain private and unsynced)')
 return _b


def ensure_private_dir_0700(dir_path:str|os.PathLike,cfg:Optional[Dict[str,Any]]=None)->str:
 _a=validate_private_memory_dir(dir_path,cfg)
 if os.path.islink(_a):raise ValueError(f'refused symlinked private directory: {dir_path!r}')
 os.makedirs(_a,mode=448,exist_ok=True);st=os.lstat(_a)
 if os.path.islink(_a)or not stat.S_ISDIR(st.st_mode):raise ValueError(f'private path is not a regular directory: {dir_path!r}')
 if hasattr(os,'getuid')and st.st_uid!=os.getuid():raise ValueError(f'private directory {dir_path!r} is not owned by current user')
 if st.st_mode&63!=0:
  os.chmod(_a,448)
  if os.lstat(_a).st_mode&63!=0:raise ValueError(f'failed tightening permissions on private directory {dir_path!r} to 0700')
 return _a


def memory_dir(cfg: Optional[Dict[str, Any]] = None) -> str:
    """Private unsynced canonical memory directory (~/.local/share/factorio-workbench/memory)."""
    if override := _env_path("MEMORY_DIR"):
        return override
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


def scan_text_secrets(label:str,text:str)->Optional[str]:
 for kind,rx in SECRET_PATTERNS:
  if re.search(rx,text,re.ASCII):return f'refused: {kind} detected in {label}'
 return None


_STREAM_TOKEN_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
_STREAM_TOKEN_PREFIXES = (
    b"eyJ",
    b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_", b"github_pat_",
    b"sk-",
    b"glpat-", b"glrt-", b"gldt-", b"glptt-", b"glft-", b"glimt-", b"gloas-", b"glagent-", b"glcbt-", b"glsoat-",
    b"ya29.",
)


def scan_stream_window_secrets(label:str,window:bytes,default_overlap:int=16384,max_token_bytes:int=65536)->Tuple[Optional[str],bytes]:
 if not window:return(None,b'')
 _e=scan_text_secrets(label,window.decode('latin-1'))
 if _e:return(_e,b'')
 _b=len(window);_a=_b;pos=0
 while True:
  eyj=window.find(b'eyJ',pos)
  if eyj<0:break
  end=eyj+3;_g=min(_b,eyj+max_token_bytes+2)
  while end<_g and window[end]in _STREAM_TOKEN_BYTES:end+=1
  if end-eyj>max_token_bytes and b'.' in window[eyj:end]:return(f'refused: oversized JWT-like bearer candidate (> {max_token_bytes} bytes) in {label}',b'')
  if end==_b:_a=min(_a,max(0,eyj-2));break
  pos=end+1
 _c=_b;_f=max(0,_b-(max_token_bytes+2))
 while _c>_f and window[_c-1]in _STREAM_TOKEN_BYTES:_c-=1
 if _c<_b:
  tail_tok=window[_c:]
  if _b-_c>max_token_bytes:
   if b'eyJ' in tail_tok and b'.' in tail_tok:return(f'refused: oversized JWT-like bearer candidate (> {max_token_bytes} bytes) in {label}',b'')
   if any((tail_tok.startswith(pfx)for pfx in _STREAM_TOKEN_PREFIXES)):return(f'refused: oversized secret token candidate (> {max_token_bytes} bytes) in {label}',b'')
  elif b'eyJ' in tail_tok or any((pfx in tail_tok for pfx in _STREAM_TOKEN_PREFIXES)):_a=min(_a,max(0,_c-2))
 if _a<_b:_d=min(_b,max(default_overlap,_b-_a+64))
 else:_d=min(_b,default_overlap)
 return(None,window[-_d:]if _d>0 else b'')


def is_orca_ide_binary(cand:str)->bool:
 if not cand or not os.path.isfile(cand)or(not os.access(cand,os.X_OK)):return False
 try:r=subprocess.run([cand,'--help'],capture_output=True,text=True,timeout=3);_a=((r.stdout or '')+(r.stderr or '')).lower();return 'worktree' in _a or 'agent-context' in _a
 except(OSError,subprocess.SubprocessError):return False


def orca_path_status(home_dir:Optional[Path|str]=None)->Dict[str,Any]:
 h=Path(home_dir)if home_dir is not None else Path(os.path.expanduser('~'));_a=shutil.which('orca');_b=False;_c=False
 if _a:
  if is_orca_ide_binary(_a):return{'cli':_a,'which_orca':_a,'path_ok':True,'shadowed':False,'saw_non_ide':False}
  _b=True;_c=True
 _d=str(h/'.config'/'orca'/'linux-orca-cli-shim'/'orca')
 for _e in(shutil.which('orca-ide'),_d):
  if not _e or _e==_a:continue
  if os.path.isfile(_e)and os.access(_e,os.X_OK):
   if is_orca_ide_binary(_e):return{'cli':_e,'which_orca':_a,'path_ok':not _c,'shadowed':_c,'saw_non_ide':_b}
   _b=True
 return{'cli':None,'which_orca':_a,'path_ok':False,'shadowed':_c,'saw_non_ide':_b}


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
        return "pane-" + hashlib.sha256(pane.encode()).hexdigest()[:48]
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


def fsync_dir(dir_path:str|Path,strict:bool=False)->None:
 try:fd=os.open(str(dir_path),os.O_RDONLY)
 except OSError:
  if strict:raise
  return
 try:os.fsync(fd)
 except OSError:
  if strict:raise
 finally:
  try:os.close(fd)
  except OSError:
   if strict:raise


def write_all_bytes(fd:int,data:bytes)->None:
 _d=memoryview(data);_b=0;_c=len(_d)
 while _b<_c:
  _a=os.write(fd,_d[_b:])
  if _a<=0:raise OSError('short write (0 bytes written)')
  _b+=_a


def atomic_write_json(path:str|Path,data:Any,fsync_parent:bool=True) ->None:
 import tempfile as _tf

 p=os.fspath(path)
 _a=os.path.dirname(p)
 if _a:os.makedirs(_a,exist_ok=True)
 _b= (json.dumps(data,indent=2,sort_keys=True) +"\n").encode("utf-8")
 fd,tmp=_tf.mkstemp(prefix=f".{os.path.basename(p)}.",suffix=".tmp",dir=_a or ".")
 try:
  try:
   os.fchmod(fd,0o600)
   write_all_bytes(fd,_b)
   os.fsync(fd)
  finally:os.close(fd)
  os.replace(tmp,p)
  if fsync_parent and _a:fsync_dir(_a)
 finally:
  if os.path.lexists(tmp):os.unlink(tmp)


_GIT_CONTEXT_ENV_KEYS = (
 "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_SUPER_PREFIX",
 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CEILING_DIRECTORIES",
 "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_NAMESPACE", "GIT_CONFIG", "GIT_CONFIG_GLOBAL",
 "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
 "GIT_LITERAL_PATHSPECS",
 "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
)
_GIT_CONTEXT_ENV_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


def scrub_git_context_env(env:Optional[Dict[str,str]]=None)->Dict[str,str]:
 src=os.environ if env is None else env
 return{k:v for k,v in src.items()if k not in _GIT_CONTEXT_ENV_KEYS and not k.startswith(_GIT_CONTEXT_ENV_PREFIXES)}


def git_common_dir(repo_path:str|Path,timeout:float=5.0)->Optional[str]:
 rp=os.path.expanduser(str(repo_path))
 if not os.path.exists(rp):return None
 _a=scrub_git_context_env()
 try:
  r=subprocess.run(['git','-C',rp,'rev-parse','--path-format=absolute','--git-common-dir'],capture_output=True,text=True,env=_a,timeout=timeout)
  if r.returncode==0 and r.stdout.strip():return os.path.realpath(r.stdout.strip())
  r2=subprocess.run(['git','-C',rp,'rev-parse','--git-common-dir'],capture_output=True,text=True,env=_a,timeout=timeout)
  if r2.returncode==0 and r2.stdout.strip():raw=r2.stdout.strip();_b=raw if os.path.isabs(raw)else os.path.join(rp,raw);return os.path.realpath(_b)
 except(OSError,subprocess.SubprocessError):pass
 return None


VALID_WB_MODES: Tuple[str, ...] = ("prototype", "release")
WB_MODE_LOCAL_FILENAME = "wb-mode-local"
WB_MODE_DEFAULT_FILENAME = "wb-mode-default"


def fast_git_dirs(
    repo_path: str | Path,
    allow_subprocess: bool = True,
    timeout: float = 3.0,
    must_exist: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    """Return (realpath(git_dir), realpath(git_common_dir)) for a checkout or subdirectory."""
    expanded = os.path.expanduser(str(repo_path))
    if must_exist and not os.path.exists(expanded):
        return None, None
    cur = os.path.abspath(expanded)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    probe = cur
    while True:
        dot_git = os.path.join(probe, ".git")
        if os.path.isdir(dot_git) and not os.path.islink(dot_git):
            gdir = os.path.realpath(dot_git)
            cfile = os.path.join(gdir, "commondir")
            if os.path.isfile(cfile) and not os.path.islink(cfile):
                try:
                    rel_c = open(cfile, encoding="utf-8", errors="replace").readline().strip()
                    if rel_c:
                        cdir = os.path.realpath(rel_c if os.path.isabs(rel_c) else os.path.join(gdir, rel_c))
                        return gdir, cdir
                except OSError:
                    pass
            return gdir, gdir
        if os.path.isfile(dot_git) and not os.path.islink(dot_git):
            try:
                first = open(dot_git, encoding="utf-8", errors="replace").readline().strip()
                if first.startswith("gitdir:"):
                    raw_gd = first[len("gitdir:"):].strip()
                    gdir = os.path.realpath(raw_gd if os.path.isabs(raw_gd) else os.path.join(probe, raw_gd))
                    cfile = os.path.join(gdir, "commondir")
                    if os.path.isfile(cfile) and not os.path.islink(cfile):
                        rel_c = open(cfile, encoding="utf-8", errors="replace").readline().strip()
                        if rel_c:
                            cdir = os.path.realpath(rel_c if os.path.isabs(rel_c) else os.path.join(gdir, rel_c))
                            return gdir, cdir
                    return gdir, gdir
            except OSError:
                pass
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    if not allow_subprocess or not os.path.exists(cur):
        return None, None
    clean_env = scrub_git_context_env()
    try:
        r = subprocess.run(
            ["git", "-C", cur, "rev-parse", "--git-dir", "--git-common-dir"],
            capture_output=True, text=True, env=clean_env, timeout=timeout,
        )
        if r.returncode == 0:
            lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
            if len(lines) >= 2:
                gd = lines[0] if os.path.isabs(lines[0]) else os.path.join(cur, lines[0])
                cd = lines[1] if os.path.isabs(lines[1]) else os.path.join(cur, lines[1])
                return os.path.realpath(gd), os.path.realpath(cd)
    except (OSError, subprocess.SubprocessError):
        pass
    return None, None


def _read_validated_mode_file(path: str, strict: bool = True) -> Optional[str]:
    if not os.path.lexists(path):
        return None
    try:
        st = os.lstat(path)
    except OSError as exc:
        if strict:
            raise ValueError(f"cannot stat mode file {path}: {exc}") from exc
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        if strict:
            raise ValueError(f"refused non-regular or symlinked mode file: {path}")
        return None
    try:
        with open(path, encoding="utf-8") as f:
            val = f.read(64).strip().lower()
    except OSError as exc:
        if strict:
            raise ValueError(f"cannot read mode file {path}: {exc}") from exc
        return None
    if val not in VALID_WB_MODES:
        if strict:
            raise ValueError(f"invalid mode {val!r} in {path} (expected prototype or release)")
        return None
    return val


def resolve_wb_mode(
    repo_path: Optional[str | Path] = None,
    env: Optional[Dict[str, str]] = None,
    strict: bool = True,
    require_git: bool = False,
    allow_subprocess: bool = True,
) -> Tuple[str, str]:
    """Resolve effective (mode, source) where source is 'env', 'worktree', 'repo-default', or 'default'."""
    src_env = os.environ if env is None else env
    raw_env = (src_env.get("WB_MODE") or "").strip().lower()
    target = repo_path if repo_path is not None else os.getcwd()
    gdir, cdir = fast_git_dirs(target, allow_subprocess=allow_subprocess, must_exist=require_git)
    if require_git and (not gdir or not cdir):
        raise ValueError(f"not a git repository: {target}")
    if raw_env:
        if raw_env not in VALID_WB_MODES:
            if strict:
                raise ValueError(f"invalid WB_MODE={raw_env!r} (expected 'prototype' or 'release')")
        else:
            return raw_env, "env"
    if gdir:
        loc_val = _read_validated_mode_file(os.path.join(gdir, WB_MODE_LOCAL_FILENAME), strict=strict)
        if loc_val:
            return loc_val, "worktree"
    if cdir:
        def_val = _read_validated_mode_file(os.path.join(cdir, WB_MODE_DEFAULT_FILENAME), strict=strict)
        if def_val:
            return def_val, "repo-default"
    return "prototype", "default"


def write_wb_mode(repo_path: str | Path, mode_or_clear: str, repo_default: bool = False) -> str:
    """Atomically write or clear wb-mode-local (default) or wb-mode-default (--repo-default)."""
    import tempfile as _tf

    expanded = os.path.expanduser(str(repo_path))
    if not os.path.isdir(expanded):
        raise ValueError(f"not an existing git checkout directory: {repo_path}")
    gdir, cdir = fast_git_dirs(expanded, allow_subprocess=True, must_exist=True)
    if not gdir or not cdir:
        raise ValueError(f"not a git repository: {repo_path}")
    target_dir = cdir if repo_default else gdir
    target_file = os.path.join(target_dir, WB_MODE_DEFAULT_FILENAME if repo_default else WB_MODE_LOCAL_FILENAME)
    if os.path.lexists(target_file):
        st = os.lstat(target_file)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refused non-regular or symlinked mode file: {target_file}")
    norm = mode_or_clear.strip().lower()
    if norm == "clear":
        if os.path.exists(target_file):
            os.unlink(target_file)
            fsync_dir(target_dir)
        return target_file
    if norm not in VALID_WB_MODES:
        raise ValueError(f"invalid mode {mode_or_clear!r} (expected 'prototype', 'release', or 'clear')")
    payload = (norm + "\n").encode("utf-8")
    fd, tmp = _tf.mkstemp(prefix=".wb-mode.", suffix=".tmp", dir=target_dir)
    try:
        try:
            os.fchmod(fd, 0o600)
            write_all_bytes(fd, payload)
            os.fsync(fd)
            os.fchmod(fd, 0o644)
        finally:
            os.close(fd)
        os.replace(tmp, target_file)
        fsync_dir(target_dir)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    return target_file


def code_review_marker_path(common_dir:str,tree_oid:str,kind:str='code')->str:
 real_common=os.path.realpath(common_dir);digest=hashlib.sha256(f'{real_common}\x00{tree_oid}\x00{kind}'.encode('utf-8')).hexdigest();_a=os.path.join(state_dir('cross-review'),'trees');os.makedirs(_a,exist_ok=True);return os.path.join(_a, f'{digest}.json')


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
    range_inventory_sha256: str = "",
    policy_version: int = 1,
) -> Optional[str]:
    if not common_dir or not tree_oid or kind != "code":
        return None
    if not _is_strict_int(policy_version) or policy_version < 1:
        raise ValueError(f"invalid policy_version {policy_version!r}")
    if not isinstance(range_inventory_sha256, str):
        raise ValueError("range_inventory_sha256 must be a string")
    _a = os.path.realpath(common_dir)
    _b = code_review_marker_path(_a, tree_oid, kind="code")
    _c = {
        "ts": now if now is not None else time.time(),
        "git_common_dir": _a,
        "target_tree_oid": tree_oid,
        "target_commit_oid": target_commit_oid,
        "base_oid": base_oid,
        "kind": kind,
        "verdict": verdict,
        "authorizes_push": bool(authorizes_push),
        "has_blockers": bool(has_blockers),
        "reviewer": reviewer,
        "round": int(round_num),
        "range_inventory_sha256": range_inventory_sha256,
        "policy_version": int(policy_version),
    }
    atomic_write_json(_b, _c)
    return _b


def load_authorizing_code_review(
 repo_or_common_dir:str|Path,
 tree_oid:str,
 ttl_minutes:Optional[float] =None,
 now:Optional[float] =None,
 base_oid:Optional[str] =None,
 target_commit_oid:Optional[str] =None,
 min_policy_version:int =1,
 range_inventory_sha256:Optional[str] =None,
) ->Optional[Dict[str,Any]]:
 if not repo_or_common_dir or not tree_oid:return None
 if not _is_strict_int(min_policy_version)or min_policy_version<1:return None
 raw=os.path.expanduser(str(repo_or_common_dir))
 if os.path.isdir(raw)and os.path.isfile(os.path.join(raw,"HEAD"))and os.path.isdir(os.path.join(raw,"objects")):common=os.path.realpath(raw)
 else:common=git_common_dir(raw)
 if not common:return None
 ttl=float(ttl_minutes if ttl_minutes is not None else(load().get("review_ttl_minutes")or 45.0))
 _b=now if now is not None else time.time()
 path=os.path.join(
  state_root(),
  "cross-review",
  "trees",
  hashlib.sha256(f"{common}\0{tree_oid}\0code".encode("utf-8")).hexdigest() +".json",
 )
 if not os.path.isfile(path):return None
 try:
  with open(path,encoding="utf-8")as f:_a=json.load(f)
 except(OSError,ValueError):return None
 if not isinstance(_a,dict):return None
 if _a.get("git_common_dir") !=common or _a.get("target_tree_oid") !=tree_oid:return None
 if _a.get("kind") !="code" or _a.get("authorizes_push")is not True:return None
 if _a.get("has_blockers")is True or _a.get("verdict")not in("ok","adjudicated_ok"):return None
 if target_commit_oid and str(_a.get("target_commit_oid")or "") !=target_commit_oid:return None
 if base_oid and str(_a.get("base_oid")or "") !=base_oid:return None
 raw_pv=_a.get("policy_version")
 if raw_pv is None:pv=1
 elif isinstance(raw_pv,bool):return None
 else:
  try:pv=int(raw_pv)
  except(TypeError,ValueError):return None
 if pv<1 or pv<min_policy_version:return None
 if range_inventory_sha256 is not None:
  raw_ri=_a.get("range_inventory_sha256")
  if raw_ri is not None and not isinstance(raw_ri,str):return None
  if str(raw_ri or "") !=range_inventory_sha256:return None
 ts=float(_a.get("ts")or 0.0)
 if not(0.0<= (_b-ts) <=ttl*60.0):return None
 return _a


def has_authorizing_code_review(
 repo_or_common_dir:str|Path,
 tree_oid:str,
 ttl_minutes:Optional[float]=None,
 now:Optional[float]=None,
 base_oid:Optional[str]=None,
 target_commit_oid:Optional[str]=None,
 min_policy_version:int=1,
 range_inventory_sha256:Optional[str]=None,
)->bool:
 return load_authorizing_code_review(
  repo_or_common_dir,
  tree_oid,
  ttl_minutes=ttl_minutes,
  now=now,
  base_oid=base_oid,
  target_commit_oid=target_commit_oid,
  min_policy_version=min_policy_version,
  range_inventory_sha256=range_inventory_sha256,
 )is not None


DEFAULT_QUOTA_COOLDOWN_S = 900.0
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


def quota_cooldowns_path()->str:
 return os.path.join(state_root(),'quota-cooldowns.json')


def quota_cooldowns_lock_path()->str:
 return os.path.join(state_root(),'quota-cooldowns.json.lock')


@contextmanager
def _hold_quota_lock() ->Iterator[None]:
 lock_p=quota_cooldowns_lock_path()
 os.makedirs(os.path.dirname(lock_p),exist_ok=True)
 fd=os.open(lock_p,os.O_RDWR|os.O_CREAT,0o600)
 try:
  if fcntl is not None:fcntl.flock(fd,fcntl.LOCK_EX)
  yield
 finally:
  if fcntl is not None:
   try:
    fcntl.flock(fd,fcntl.LOCK_UN)
   except OSError:pass
  try:
   os.close(fd)
  except OSError:pass


def parse_quota_cooldown_seconds(detail:str,now:Optional[float]=None)->float:
 _e=detail or '';_f=now if now is not None else time.time()
 for m in _DURATION_RESET_RX.finditer(_e):
  gd=m.groupdict()
  if any((gd.get(k)for k in('d','h','m','s'))):
   _a=float(gd['d']or 0)*86400.0+float(gd['h']or 0)*3600.0+float(gd['m']or 0)*60.0+float(gd['s']or 0)
   if _a>0:return max(MIN_QUOTA_COOLDOWN_S,min(MAX_QUOTA_COOLDOWN_S,_a))
 _c=_UTC_ISO_RX.search(_e)
 if _c:
  _b=_c.group(1)
  try:
   _d=dt.datetime.fromisoformat(_b.replace('Z','+00:00'));_a=_d.timestamp()-_f
   if _a>0:return max(MIN_QUOTA_COOLDOWN_S,min(MAX_QUOTA_COOLDOWN_S,_a))
  except ValueError:pass
 return DEFAULT_QUOTA_COOLDOWN_S


def format_duration_short(seconds:float) ->str:
 s=max(0.0,float(seconds))
 if s>=3600.0:return f"{s/3600.0:.1f}h"
 if s>=60.0:return f"{max(1,int(round(s/60.0)))}m"
 return f"{max(1,int(round(s)))}s"


def load_active_quota_cooldowns(now:Optional[float]=None)->Dict[str,Dict[str,Any]]:
 _b=now if now is not None else time.time();path=quota_cooldowns_path()
 if not os.path.isfile(path):return{}
 try:
  with open(path,encoding='utf-8')as f:doc=json.load(f)
 except(OSError,ValueError):return{}
 _a=doc.get('pools')if isinstance(doc,dict)and isinstance(doc.get('pools'),dict)else doc
 if not isinstance(_a,dict):return{}
 active={}
 for key,val in _a.items():
  if not isinstance(key,str)or not isinstance(val,dict):continue
  try:exp=float(val.get('expires_at')or 0.0)
  except(TypeError,ValueError):continue
  if exp>_b:active[key]=dict(val)
 return active


def update_quota_cooldowns(updates:Dict[str,Optional[Dict[str,Any]]],now:Optional[float]=None)->Dict[str,Dict[str,Any]]:
 _d=now if now is not None else time.time();path=quota_cooldowns_path()
 with _hold_quota_lock():
  pools={}
  if os.path.isfile(path):
   try:
    with open(path,encoding='utf-8')as f:doc=json.load(f)
    _a=doc.get('pools')if isinstance(doc,dict)and isinstance(doc.get('pools'),dict)else doc
    if isinstance(_a,dict):
     for k,v in _a.items():
      if isinstance(k,str)and isinstance(v,dict):
       try:
        if float(v.get('expires_at')or 0.0)>_d:pools[k]=dict(v)
       except(TypeError,ValueError):continue
   except(OSError,ValueError):pools={}
  for _b,_c in updates.items():
   if _c is None:pools.pop(_b,None)
   else:pools[_b]=dict(_c)
  atomic_write_json(path,{'pools':pools},fsync_parent=True);return pools


REPO_SCAN_SKIP_NAMES = frozenset({
    '.cache', '.local', '.cargo', '.rustup', '.npm', '.nvm', '.mozilla', '.vscode',
    '.obsidian', '.config', '.gemini', '.codex', '.claude', '.agents', '.trash', 'Trash',
    'node_modules', 'target', '.venv', 'venv', '__pycache__', '.tox', '.mypy_cache', '.pytest_cache',
})


def discover_git_repos(roots: Iterable[Path | str], include_bare: bool=False, deadline_mono: Optional[float]=None, on_error: Optional[Any]=None) -> Tuple[List[Path], bool]:
 out: List[Path] = []
 seen_ino = set()
 deferred = False
 for r_raw in roots:
  if deadline_mono is not None and time.perf_counter() >= deadline_mono:
   deferred = True
   break
  rp = Path(os.path.expanduser(str(r_raw)))
  if not rp.is_dir() or rp.is_symlink():
   continue
  r_real = os.path.realpath(rp)
  for cur, dirs, files in os.walk(r_real, topdown=True, followlinks=False, onerror=on_error):
   if deadline_mono is not None and time.perf_counter() >= deadline_mono:
    deferred = True
    dirs[:] = []
    break
   try:
    st = os.lstat(cur)
    ino_k = (st.st_dev, st.st_ino)
   except OSError:
    dirs[:] = []
    continue
   if ino_k in seen_ino:
    dirs[:] = []
    continue
   seen_ino.add(ino_k)
   cp = Path(cur)
   if '.git' in dirs or '.git' in files:
    if not (cp / '.git').is_symlink():
     out.append(cp)
    if '.git' in dirs:
     dirs.remove('.git')
   elif include_bare and 'HEAD' in files and ('objects' in dirs) and ('refs' in dirs) and (cp / 'HEAD').is_file():
    out.append(cp)
    dirs[:] = []
    continue
   dirs[:] = [d for d in sorted(dirs) if d not in REPO_SCAN_SKIP_NAMES and (not d.startswith('.')) and (not (cp / d).is_symlink())]
 return (out, deferred)


def scan_png_compressed_chunks_secrets(data: bytes, label: str, max_decomp: int=4 * 1024 * 1024) -> Optional[str]:
 import struct as _st, zlib as _zl
 if not data.startswith(b'\x89PNG\r\n\x1a\n'):
  return None
 if len(data) < 33:
  return f'refused malformed PNG file (< 33 bytes) in {label}'
 pos = 8
 saw_iend = False
 while pos < len(data):
  if pos + 12 > len(data):
   return f'refused truncated PNG chunk in {label}'
  clen = _st.unpack('>I', data[pos:pos + 4])[0]
  ctype = data[pos + 4:pos + 8]
  if pos + 12 + clen > len(data):
   return f'refused truncated PNG {ctype!r} payload in {label}'
  cb = data[pos + 8:pos + 8 + clen]
  if ctype in (b'zTXt', b'iCCP'):
   nul = cb.find(b'\x00')
   if nul < 0 or nul + 2 > len(cb) or cb[nul + 1] != 0:
    return f'refused malformed PNG {ctype!r} metadata in {label}'
   try:
    dc = _zl.decompressobj()
    out = dc.decompress(cb[nul + 2:], max_decomp + 1)
    if dc.unconsumed_tail or len(out) > max_decomp:
     return f'refused oversized compressed PNG {ctype!r} metadata in {label}'
    out += dc.flush()
    if not dc.eof or dc.unused_data or len(out) > max_decomp:
     return f'refused truncated or trailing compressed PNG {ctype!r} metadata in {label}'
   except _zl.error:
    return f'refused corrupt compressed PNG {ctype!r} metadata in {label}'
   hit = scan_text_secrets(f"{label} ({ctype.decode('ascii', 'replace')})", out.decode('latin-1'))
   if hit:
    return hit
  elif ctype == b'iTXt':
   nul = cb.find(b'\x00')
   if nul < 0 or nul + 3 > len(cb):
    return f'refused malformed PNG iTXt metadata in {label}'
   cflag, cmeth = (cb[nul + 1], cb[nul + 2])
   rest = cb[nul + 3:]
   if cflag not in (0, 1) or (cflag == 1 and cmeth != 0):
    return f'refused unsupported PNG iTXt compression in {label}'
   for _ in range(2):
    n2 = rest.find(b'\x00')
    if n2 < 0:
     return f'refused malformed PNG iTXt fields in {label}'
    rest = rest[n2 + 1:]
   if cflag == 1:
    try:
     dc = _zl.decompressobj()
     rest = dc.decompress(rest, max_decomp + 1)
     if dc.unconsumed_tail or len(rest) > max_decomp:
      return f'refused oversized compressed PNG iTXt metadata in {label}'
     rest += dc.flush()
     if not dc.eof or dc.unused_data or len(rest) > max_decomp:
      return f'refused truncated or trailing compressed PNG iTXt metadata in {label}'
    except _zl.error:
     return f'refused corrupt compressed PNG iTXt metadata in {label}'
   hit = scan_text_secrets(f'{label} (iTXt)', rest.decode('latin-1'))
   if hit:
    return hit
  pos += 12 + clen
  if ctype == b'IEND':
   if clen != 0 or pos != len(data):
    return f'refused malformed or trailing bytes after PNG IEND in {label}'
   saw_iend = True
   break
 if not saw_iend:
  return f'refused PNG missing IEND chunk in {label}'
 return None
