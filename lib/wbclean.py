"""Disk hygiene, Cargo debuginfo config, and safe cache/worktree cleanup for factorio-workbench.

Stdlib only, Python 3.9+. Used by `bin/wb-clean`, `bin/wb-status`, `hooks/wait-guard.py`, and `install.py`.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

try:
    import fcntl
except ImportError:
    fcntl = None

import wbconf

NL = chr(10)

OWNED_WB_LOG_NAME_RX = re.compile(
    r"^(?:factorio-run|factorio-workbench|cargo-test|clippy|bevy-lavapipe|bevy-vulkan)-\d{8}-\d{6}-.+\.log$"
)


def is_owned_workbench_log_name(filename:str)->bool:
 return bool(OWNED_WB_LOG_NAME_RX.match(filename or ''))


CARGO_BLOCK_BEGIN = "# factorio-workbench: begin"
CARGO_BLOCK_END = "# factorio-workbench: end"
CACHEDIR_TAG_PREFIX = "Signature: 8a477f597d28d172789f06886806bc55"
CARGO_LOCK_NAMES = (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock")

_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_DOT_PID_RE = re.compile(r"^\..+\.(\d+)$")
_CLASSIC_HASH_RE = re.compile(r"^(.+?)-([0-9a-f]{16})(?:\..+)?$")
_INCR_HASH_RE = re.compile(r"^(.+?)-([0-9a-z]{10,})$")
_SLIM_DEBUG_INTS = {0, 1}
_SLIM_DEBUG_STRS = {"0", "false", "1", "none", "line-directives-only", "line-tables-only", "limited"}

_DISPOSABLE_IGNORED_PREFIXES = (
    ".pytest_cache/",
    "__pycache__/",
    ".mypy_cache/",
    ".ruff_cache/",
    "node_modules/",
    ".venv/",
    "venv/",
)
_DISPOSABLE_IGNORED_NAMES = {".DS_Store"}


def format_bytes(num_bytes: int) -> str:
    val = float(max(0, int(num_bytes)))
    for unit in ("B", "K", "M", "G", "T"):
        if val < 1024.0 or unit == "T":
            if unit == "B":
                return f"{int(val)}B"
            return f"{val:.1f}{unit}" if val < 100 else f"{val:.0f}{unit}"
        val /= 1024.0
    return f"{int(num_bytes)}B"


def disk_usage_info(path: str | Path) -> Dict[str, Any]:
    target = os.path.expanduser(str(path))
    while target and not os.path.exists(target):
        parent = os.path.dirname(target)
        if parent == target:
            break
        target = parent
    du = shutil.disk_usage(target or "/")
    used_pct = (du.used / du.total * 100.0) if du.total else 0.0
    return {
        "path": target or "/",
        "total_bytes": du.total,
        "used_bytes": du.used,
        "free_bytes": du.free,
        "used_pct": used_pct,
    }


def _strip_cargo_block(text: str) -> str:
    if CARGO_BLOCK_BEGIN not in text or CARGO_BLOCK_END not in text:
        return text
    pre, rest = text.split(CARGO_BLOCK_BEGIN, 1)
    _, post = rest.split(CARGO_BLOCK_END, 1)
    cleaned = (pre.rstrip() + NL + NL + post.lstrip()).strip()
    return (cleaned + NL) if cleaned else ""


def _load_toml_parser():
    for mod_name in ("tomllib", "tomli"):
        try:
            return __import__(mod_name)
        except ImportError:
            continue
    return None


def _parse_toml(text: str) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Return (parsed_dict_or_none, parser_available). Invalid TOML returns (None, True)."""
    mod = _load_toml_parser()
    if mod is None:
        return None, False
    try:
        data = mod.loads(text)
        return (data if isinstance(data, dict) else None), True
    except ValueError:
        return None, True


def _is_slim_debug_value(val: Any) -> bool:
    if isinstance(val, bool):
        return not val
    if isinstance(val, int):
        return val in _SLIM_DEBUG_INTS
    if isinstance(val, str):
        return val.strip().lower() in _SLIM_DEBUG_STRS
    return False


def cargo_config_path(home_dir: Optional[Path | str] = None) -> Path:
    if os.environ.get("CARGO_HOME") and home_dir is None:
        return Path(os.path.expanduser(os.environ["CARGO_HOME"])) / "config.toml"
    h = Path(home_dir) if home_dir is not None else Path(os.path.expanduser("~"))
    return h / ".cargo" / "config.toml"


def cargo_config_status(home_dir: Optional[Path | str] = None) -> Tuple[bool, str]:
    """Check whether ~/.cargo/config.toml sets slim debuginfo for [profile.dev]."""
    cfg_path = cargo_config_path(home_dir)
    if not cfg_path.is_file():
        return True, "wb-run scoped"
    try:
        raw = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"unreadable {cfg_path}: {exc}"

    data, has_parser = _parse_toml(raw)
    if has_parser:
        if data is None:
            return False, f"invalid TOML in {cfg_path}"
        dev = (data.get("profile") or {}).get("dev")
        if isinstance(dev, dict):
            dbg = dev.get("debug")
            pkg_star = (dev.get("package") or {}).get("*")
            dep_dbg = pkg_star.get("debug") if isinstance(pkg_star, dict) else None
            if _is_slim_debug_value(dbg):
                dep_note = f", deps debug={dep_dbg!r}" if _is_slim_debug_value(dep_dbg) else ""
                return True, f"profile.dev debug={dbg!r}{dep_note} ({cfg_path})"
        return True, "wb-run scoped"

    in_dev = False
    for line in raw.splitlines():
        s = line.split("#", 1)[0].strip()
        if not s:
            continue
        if s.startswith("["):
            in_dev = (re.sub(r"\s+", "", s) == "[profile.dev]")
            continue
        if in_dev and "=" in s:
            k, v = [p.strip() for p in s.split("=", 1)]
            if k == "debug" and v.strip("\"'").lower() in _SLIM_DEBUG_STRS:
                return True, f"profile.dev debug={v} ({cfg_path})"
    return True, "wb-run scoped"


def desired_cargo_block(include_mold: bool) -> str:
    lines = [
        CARGO_BLOCK_BEGIN,
        "# Keep Rust/Bevy dev & test binaries lean across parallel worktrees while preserving file:line backtraces.",
        "[profile.dev]",
        'debug = "line-tables-only"',
        "",
        '[profile.dev.package."*"]',
        "debug = 0",
    ]
    if include_mold:
        lines.extend([
            "",
            "[target.x86_64-unknown-linux-gnu]",
            'linker = "clang"',
            'rustflags = ["-C", "link-arg=-fuse-ld=mold"]',
        ])
    lines.append(CARGO_BLOCK_END)
    return NL.join(lines) + NL


def _write_preserving_mode(path: Path, text: str, on_before_mutate=None) -> None:
    mode: Optional[int] = None
    if path.exists():
        try:
            mode = path.lstat().st_mode & 0o7777
        except OSError:
            mode = None
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_s = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_s)
    payload = text.encode("utf-8")
    try:
        try:
            os.fchmod(fd, 0o600)
            wbconf.write_all_bytes(fd, payload)
            os.fsync(fd)
            os.fchmod(fd, mode if mode is not None else 0o644)
        finally:
            os.close(fd)
        if on_before_mutate is not None:
            on_before_mutate(path, tmp)
        os.replace(tmp, path)
        wbconf.fsync_dir(path.parent)
    finally:
        if os.path.lexists(tmp):
            tmp.unlink(missing_ok=True)


def upsert_cargo_config(home_dir: Optional[Path | str] = None, dry: bool = False, on_before_mutate=None) -> Tuple[str, Path]:
    """Upsert managed Cargo profile block without clobbering user [profile.dev], symlinks, or TOML.

    Returns (action, path) where action is one of:
      'updated', 'skipped-user-profile', 'skipped-invalid-toml', 'skipped-no-toml-parser',
      'skipped-symlink', 'dry-run'.
    """
    cfg_path = cargo_config_path(home_dir)
    if cfg_path.is_symlink():
        return "skipped-symlink", cfg_path
    existing = cfg_path.read_text(encoding="utf-8", errors="replace") if cfg_path.is_file() else ""
    outside = _strip_cargo_block(existing)

    parsed_outside: Dict[str, Any] = {}
    if outside.strip():
        data, has_parser = _parse_toml(outside)
        if not has_parser:
            return "skipped-no-toml-parser", cfg_path
        if data is None:
            return "skipped-invalid-toml", cfg_path
        parsed_outside = data

    prof = parsed_outside.get("profile")
    if isinstance(prof, dict) and "dev" in prof:
        return "skipped-user-profile", cfg_path

    tgt = parsed_outside.get("target")
    has_linux_target = isinstance(tgt, dict) and "x86_64-unknown-linux-gnu" in tgt
    include_mold = (
        platform.system() == "Linux"
        and platform.machine() == "x86_64"
        and bool(shutil.which("clang"))
        and bool(shutil.which("mold"))
        and not has_linux_target
    )
    block = desired_cargo_block(include_mold=include_mold)
    updated = (outside.rstrip() + NL + NL + block) if outside.strip() else block

    merged, has_parser = _parse_toml(updated)
    if has_parser and merged is None:
        return "skipped-invalid-toml", cfg_path

    if dry:
        return "dry-run", cfg_path
    _write_preserving_mode(cfg_path, updated, on_before_mutate=on_before_mutate)
    return "updated", cfg_path


def remove_cargo_config_block(
    home_dir: Optional[Path | str] = None, on_before_mutate=None
) -> bool:
    cfg_path = cargo_config_path(home_dir)
    if cfg_path.is_symlink() or not cfg_path.is_file():
        return False
    raw = cfg_path.read_text(encoding="utf-8", errors="replace")
    if CARGO_BLOCK_BEGIN not in raw or CARGO_BLOCK_END not in raw:
        return False
    cleaned = _strip_cargo_block(raw)
    if cleaned:
        _write_preserving_mode(cfg_path, cleaned, on_before_mutate=on_before_mutate)
    else:
        if on_before_mutate:
            on_before_mutate(cfg_path, None)
        cfg_path.unlink()
    return True


def _dir_size(path: Path, seen_inodes: Optional[Set[Tuple[int, int]]] = None) -> int:
    """Estimate unique disk bytes under path, deduplicating hardlinks by (st_dev, st_ino)."""
    total = 0
    seen = seen_inodes if seen_inodes is not None else set()
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            st = path.lstat()
            ino_key = (st.st_dev, st.st_ino)
            if ino_key in seen:
                return 0
            seen.add(ino_key)
            blocks_bytes = getattr(st, "st_blocks", 0) * 512
            return min(st.st_size, blocks_bytes) if blocks_bytes > 0 else st.st_size
        for root, dirs, files in os.walk(path, followlinks=False):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
            for fn in files:
                fp = os.path.join(root, fn)
                try:
                    st = os.lstat(fp)
                    if os.path.islink(fp):
                        continue
                    ino_key = (st.st_dev, st.st_ino)
                    if ino_key in seen:
                        continue
                    seen.add(ino_key)
                    blocks_bytes = getattr(st, "st_blocks", 0) * 512
                    total += min(st.st_size, blocks_bytes) if blocks_bytes > 0 else st.st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


def _is_within(child: Path, root_real: str) -> bool:
    try:
        creal = os.path.realpath(child)
        return creal == root_real or creal.startswith(root_real + os.sep)
    except OSError:
        return False


def _has_valid_cachedir_tag(target_dir: Path) -> bool:
    tag = target_dir / "CACHEDIR.TAG"
    if not tag.is_file() or tag.is_symlink():
        return False
    try:
        return tag.read_text(encoding="utf-8", errors="replace").startswith(CACHEDIR_TAG_PREFIX)
    except OSError:
        return False


def _has_tracked_files_under(target_dir: Path) -> bool:
    """Fail closed if an enclosing Git repo tracks any file inside target_dir."""
    parent = target_dir.parent
    try:
        top = subprocess.run(
            ["git", "-C", str(parent), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if top.returncode != 0:
        err_low = (top.stderr or "").lower()
        if "not a git repository" in err_low:
            return False
        return True
    toplevel = Path(top.stdout.strip())
    try:
        rel = os.path.relpath(os.path.realpath(target_dir), os.path.realpath(toplevel))
    except ValueError:
        return True
    try:
        r = subprocess.run(
            ["git", "-C", str(toplevel), "ls-files", "--", rel],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            return True
        return bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return True


def _newest_mtime(path: Path, max_depth: int = 4) -> float:
    newest = 0.0
    try:
        if path.is_symlink():
            return 0.0
        newest = max(newest, path.lstat().st_mtime)
    except OSError:
        return newest

    def _walk(cur: Path, depth: int) -> None:
        nonlocal newest
        if depth > max_depth:
            return
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime > newest:
                            newest = st.st_mtime
                        if entry.is_dir(follow_symlinks=False) and depth < max_depth:
                            _walk(Path(entry.path), depth + 1)
                    except OSError:
                        continue
        except OSError:
            return

    _walk(path, 1)
    return newest


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _iter_profile_dirs(target_dir: Path, root_real: str) -> List[Path]:
    """Return profile directories (target/<profile> and cross-target target/<triple>/<profile>)."""
    profiles: List[Path] = []
    try:
        children = [c for c in target_dir.iterdir() if c.is_dir() and not c.is_symlink() and not c.name.startswith(".")]
    except OSError:
        return profiles

    for child in children:
        if not _is_within(child, root_real):
            continue
        if any((child / sub).is_dir() and not (child / sub).is_symlink() for sub in ("build", "deps", "incremental")):
            profiles.append(child)
        else:
            try:
                for sub in child.iterdir():
                    if sub.is_dir() and not sub.is_symlink() and not sub.name.startswith(".") and _is_within(sub, root_real):
                        if any((sub / m).is_dir() and not (sub / m).is_symlink() for m in ("build", "deps", "incremental")):
                            profiles.append(sub)
            except OSError:
                continue
    return profiles


def _lockfile_candidates(target_dir: Path, root_real: str) -> Optional[List[Path]]:
    """Discover Cargo lockfiles across target/, target/<profile>/, and target/<triple>/<profile>/.

    Returns None (fail closed) on enumeration errors or symlinked lock entries.
    """
    candidates: List[Path] = []

    def _scan_dir(d: Path) -> bool:
        for n in CARGO_LOCK_NAMES:
            cand = d / n
            try:
                if cand.is_symlink():
                    return False
                if cand.is_file():
                    candidates.append(cand)
            except OSError:
                return False
        return True

    if not _scan_dir(target_dir):
        return None
    try:
        children = list(target_dir.iterdir())
    except OSError:
        return None

    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        if not _is_within(child, root_real):
            return None
        if not _scan_dir(child):
            return None
        try:
            subs = list(child.iterdir())
        except OSError:
            return None
        for sub in subs:
            if sub.is_symlink() or not sub.is_dir():
                continue
            if not _is_within(sub, root_real):
                return None
            if not _scan_dir(sub):
                return None
    return candidates


@contextmanager
def _hold_target_locks(
    target_dir: Path,
    root_real: str,
    recent_seconds: int = 600,
    now: Optional[float] = None,
) -> Iterator[bool]:
    """Acquire non-blocking exclusive flocks on all Cargo lockfiles for the duration of cleanup.

    Yields True if safe to clean (locks acquired and target is not recently modified), False to skip.
    Fails closed on any lock, discovery, or stat error.
    """
    now = now if now is not None else time.time()
    if fcntl is None:
        yield False
        return

    fds: List[int] = []
    try:
        lockfiles = _lockfile_candidates(target_dir, root_real)
        if lockfiles is None:
            yield False
            return
        for lf in lockfiles:
            try:
                st = lf.lstat()
                if recent_seconds > 0 and (now - st.st_mtime) < recent_seconds:
                    yield False
                    return
                fd = os.open(str(lf), os.O_RDWR)
            except OSError:
                yield False
                return
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                try:
                    os.close(fd)
                except OSError:
                    pass
                yield False
                return
            fds.append(fd)

        if recent_seconds > 0 and (now - _newest_mtime(target_dir, max_depth=3)) < recent_seconds:
            yield False
            return
        yield True
    finally:
        for fd in fds:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def discover_cargo_targets(
    code_dir: str | Path,
    orca_workspaces_dir: Optional[str | Path] = None,
    extra_roots: Optional[Iterable[str | Path]] = None,
    exclude_roots: Optional[Iterable[str | Path]] = None,
) -> List[Path]:
    """Find verified Cargo `target/` directories under code_dir, wt worktrees, and Orca workspaces."""
    found: List[Path] = []
    seen: Set[str] = set()
    excluded = [os.path.realpath(os.path.expanduser(str(r))) for r in (exclude_roots or ())]

    def _is_excluded(real_path: str) -> bool:
        return any(real_path == ex or real_path.startswith(ex + os.sep) for ex in excluded)

    def _add_if_target(tdir: Path) -> None:
        if not tdir.is_dir() or tdir.is_symlink():
            return
        if not _has_valid_cachedir_tag(tdir):
            return
        real = os.path.realpath(tdir)
        if real in seen or _is_excluded(real):
            return
        seen.add(real)
        found.append(tdir)

    cd = Path(os.path.expanduser(str(code_dir)))
    if cd.is_dir():
        for repo in sorted(cd.iterdir()):
            if repo.is_dir() and not repo.is_symlink() and not repo.name.startswith("."):
                _add_if_target(repo / "target")
        wt_root = cd / ".worktrees"
        if wt_root.is_dir() and not wt_root.is_symlink():
            for repo_dir in sorted(wt_root.iterdir()):
                if repo_dir.is_dir() and not repo_dir.is_symlink():
                    for wt in sorted(repo_dir.iterdir()):
                        if wt.is_dir() and not wt.is_symlink():
                            _add_if_target(wt / "target")

    ow = Path(os.path.expanduser(str(orca_workspaces_dir or "~/orca/workspaces")))
    if ow.is_dir() and not ow.is_symlink():
        for repo_dir in sorted(ow.iterdir()):
            if repo_dir.is_dir() and not repo_dir.is_symlink():
                for wt in sorted(repo_dir.iterdir()):
                    if wt.is_dir() and not wt.is_symlink():
                        _add_if_target(wt / "target")

    for root in extra_roots or ():
        r = Path(os.path.expanduser(str(root)))
        if r.name == "target":
            _add_if_target(r)
        elif r.is_dir() and not r.is_symlink():
            _add_if_target(r / "target")

    return found


def _delete_path(
    path: Path,
    root_real: Optional[str],
    dry_run: bool,
    errors: List[str],
    seen_inodes: Optional[Set[Tuple[int, int]]] = None,
) -> int:
    try:
        if path.is_symlink():
            return 0
        if root_real is not None and not _is_within(path, root_real):
            return 0
        size = _dir_size(path, seen_inodes=seen_inodes)
    except OSError as exc:
        errors.append(f"stat failed {path}: {exc}")
        return 0
    if not dry_run:
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError as exc:
            errors.append(f"delete failed {path}: {exc}")
            return 0
    return size


def _purge_preserving_locks(
    directory: Path,
    root_real: str,
    preserved_dirs: Set[str],
    dry_run: bool,
    errors: List[str],
    seen_inodes: Set[Tuple[int, int]],
) -> int:
    """Purge directory contents while preserving CACHEDIR.TAG, all Cargo lockfiles, and their ancestors."""
    freed = 0
    try:
        entries = list(directory.iterdir())
    except OSError as exc:
        errors.append(f"list failed {directory}: {exc}")
        return 0
    for child in entries:
        if child.is_symlink() or not _is_within(child, root_real):
            continue
        if child.name == "CACHEDIR.TAG" and os.path.realpath(directory) == root_real:
            continue
        if child.name in CARGO_LOCK_NAMES and child.is_file():
            continue
        creal = os.path.realpath(child)
        if child.is_dir() and creal in preserved_dirs:
            freed += _purge_preserving_locks(child, root_real, preserved_dirs, dry_run, errors, seen_inodes)
        else:
            freed += _delete_path(child, root_real, dry_run=dry_run, errors=errors, seen_inodes=seen_inodes)
    return freed


def _primary_out_stem(hash_dir: Path) -> Optional[str]:
    out_dir = hash_dir / "out"
    if not out_dir.is_dir() or out_dir.is_symlink():
        return None
    try:
        entries = sorted(out_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return None
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_file() or entry.is_symlink():
            continue
        m = _CLASSIC_HASH_RE.match(entry.name)
        if m:
            return m.group(1)
        return entry.name
    return None


def clean_cargo_targets(
    targets: Iterable[Path],
    artifact_max_age_days: float = 3.0,
    target_max_age_days: float = 14.0,
    recent_busy_seconds: int = 600,
    dry_run: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Sweep orphaned linker temp files, stale hashed artifacts, and idle Cargo target/ profiles."""
    now = now if now is not None else time.time()
    artifact_cutoff = now - artifact_max_age_days * 86400.0
    target_cutoff = now - target_max_age_days * 86400.0
    dup_cutoff = now - min(artifact_max_age_days * 86400.0, 12 * 3600.0)

    freed_bytes = 0
    actions: List[Dict[str, Any]] = []
    skipped_busy: List[str] = []
    errors: List[str] = []
    seen_inodes: Set[Tuple[int, int]] = set()

    for tdir in targets:
        if tdir.is_symlink() or not tdir.is_dir() or not _has_valid_cachedir_tag(tdir):
            continue
        if _has_tracked_files_under(tdir):
            skipped_busy.append(f"{tdir} (tracked-files)")
            continue
        root_real = os.path.realpath(tdir)

        with _hold_target_locks(tdir, root_real, recent_seconds=recent_busy_seconds, now=now) as acquired:
            if not acquired:
                skipped_busy.append(str(tdir))
                continue

            newest_target = _newest_mtime(tdir, max_depth=4)
            if newest_target > 0 and newest_target < target_cutoff:
                lockfiles = _lockfile_candidates(tdir, root_real) or []
                preserved_dirs: Set[str] = {root_real}
                for lf in lockfiles:
                    cur = lf.parent
                    while True:
                        creal = os.path.realpath(cur)
                        preserved_dirs.add(creal)
                        if creal == root_real or cur.parent == cur:
                            break
                        cur = cur.parent
                purged_bytes = _purge_preserving_locks(tdir, root_real, preserved_dirs, dry_run, errors, seen_inodes)
                if purged_bytes > 0:
                    freed_bytes += purged_bytes
                    actions.append({"kind": "cargo-target-idle", "path": str(tdir), "bytes": purged_bytes})
                continue

            for prof in _iter_profile_dirs(tdir, root_real):
                build_dir = prof / "build"
                if build_dir.is_dir() and not build_dir.is_symlink() and _is_within(build_dir, root_real):
                    try:
                        pkg_dirs = [
                            d for d in build_dir.iterdir()
                            if d.is_dir() and not d.is_symlink() and _is_within(d, root_real)
                        ]
                    except OSError:
                        pkg_dirs = []
                    for pkg_dir in pkg_dirs:
                        try:
                            hash_dirs = [
                                d for d in pkg_dir.iterdir()
                                if d.is_dir() and not d.is_symlink() and _HEX16_RE.match(d.name) and _is_within(d, root_real)
                            ]
                        except OSError:
                            continue
                        if not hash_dirs:
                            continue
                        for hdir in hash_dirs:
                            out_dir = hdir / "out"
                            if not out_dir.is_dir() or out_dir.is_symlink() or not _is_within(out_dir, root_real):
                                continue
                            try:
                                for f in out_dir.iterdir():
                                    m = _DOT_PID_RE.match(f.name)
                                    if not m or not f.is_file() or f.is_symlink():
                                        continue
                                    pid = int(m.group(1))
                                    if not _pid_alive(pid):
                                        sz = _delete_path(f, root_real, dry_run=dry_run, errors=errors, seen_inodes=seen_inodes)
                                        if sz > 0:
                                            freed_bytes += sz
                                            actions.append({"kind": "cargo-orphan-tmp", "path": str(f), "bytes": sz})
                            except OSError:
                                pass

                        scored: List[Tuple[float, Optional[str], Path]] = []
                        for hdir in hash_dirs:
                            mt = _newest_mtime(hdir, max_depth=3)
                            stem = _primary_out_stem(hdir)
                            scored.append((mt, stem, hdir))
                        scored.sort(key=lambda item: item[0], reverse=True)
                        seen_stems: Set[str] = set()
                        for idx, (mt, stem, hdir) in enumerate(scored):
                            is_dup_stem = stem is not None and stem in seen_stems
                            if stem is not None:
                                seen_stems.add(stem)
                            if idx == 0 and len(scored) == 1:
                                if mt < artifact_cutoff:
                                    sz = _delete_path(hdir, root_real, dry_run=dry_run, errors=errors, seen_inodes=seen_inodes)
                                    if sz > 0:
                                        freed_bytes += sz
                                        actions.append({"kind": "cargo-build-hash", "path": str(hdir), "bytes": sz})
                                continue
                            if (is_dup_stem and mt < dup_cutoff) or (mt < artifact_cutoff):
                                sz = _delete_path(hdir, root_real, dry_run=dry_run, errors=errors, seen_inodes=seen_inodes)
                                if sz > 0:
                                    freed_bytes += sz
                                    actions.append({"kind": "cargo-build-hash", "path": str(hdir), "bytes": sz})

                deps_dir = prof / "deps"
                if deps_dir.is_dir() and not deps_dir.is_symlink() and _is_within(deps_dir, root_real):
                    groups: Dict[str, List[Tuple[float, str, Path]]] = {}
                    try:
                        entries = list(deps_dir.iterdir())
                    except OSError:
                        entries = []
                    for f in entries:
                        if not f.is_file() or f.is_symlink() or not _is_within(f, root_real):
                            continue
                        mpid = _DOT_PID_RE.match(f.name)
                        if mpid and not _pid_alive(int(mpid.group(1))):
                            sz = _delete_path(f, root_real, dry_run=dry_run, errors=errors, seen_inodes=seen_inodes)
                            if sz > 0:
                                freed_bytes += sz
                                actions.append({"kind": "cargo-orphan-tmp", "path": str(f), "bytes": sz})
                            continue
                        mh = _CLASSIC_HASH_RE.match(f.name)
                        if mh:
                            stem, hsh = mh.group(1), mh.group(2)
                            try:
                                mt = f.lstat().st_mtime
                            except OSError:
                                continue
                            groups.setdefault(stem, []).append((mt, hsh, f))
                    for _stem, items in groups.items():
                        by_hash: Dict[str, Tuple[float, List[Path]]] = {}
                        for mt, hsh, f in items:
                            prev_mt, flist = by_hash.get(hsh, (0.0, []))
                            flist.append(f)
                            by_hash[hsh] = (max(prev_mt, mt), flist)
                        ordered = sorted(by_hash.items(), key=lambda kv: kv[1][0], reverse=True)
                        for idx, (_hsh, (mt, flist)) in enumerate(ordered):
                            if idx == 0:
                                continue
                            if mt < artifact_cutoff:
                                for f in flist:
                                    sz = _delete_path(f, root_real, dry_run=dry_run, errors=errors, seen_inodes=seen_inodes)
                                    if sz > 0:
                                        freed_bytes += sz
                                        actions.append({"kind": "cargo-deps-stale", "path": str(f), "bytes": sz})

                incr_dir = prof / "incremental"
                if incr_dir.is_dir() and not incr_dir.is_symlink() and _is_within(incr_dir, root_real):
                    igroups: Dict[str, List[Tuple[float, Path]]] = {}
                    try:
                        idirs = [
                            d for d in incr_dir.iterdir()
                            if d.is_dir() and not d.is_symlink() and _is_within(d, root_real)
                        ]
                    except OSError:
                        idirs = []
                    for d in idirs:
                        m = _INCR_HASH_RE.match(d.name)
                        if not m:
                            continue
                        stem = m.group(1)
                        igroups.setdefault(stem, []).append((_newest_mtime(d, max_depth=2), d))
                    for _stem, items in igroups.items():
                        items.sort(key=lambda kv: kv[0], reverse=True)
                        for idx, (mt, d) in enumerate(items):
                            if idx == 0 and mt >= artifact_cutoff:
                                continue
                            if mt < artifact_cutoff or (idx > 0 and mt < dup_cutoff):
                                sz = _delete_path(d, root_real, dry_run=dry_run, errors=errors, seen_inodes=seen_inodes)
                                if sz > 0:
                                    freed_bytes += sz
                                    actions.append({"kind": "cargo-incremental-stale", "path": str(d), "bytes": sz})

    return {
        "freed_bytes": freed_bytes,
        "actions": actions,
        "skipped_busy": skipped_busy,
        "errors": errors,
    }


def _git_default_base(path: Path, prefer_remote: bool = False) -> Optional[str]:
    has_origin = subprocess.run(
        ["git", "-C", str(path), "remote", "get-url", "origin"],
        capture_output=True,
    ).returncode == 0
    if prefer_remote and has_origin:
        candidates = ("origin/main", "origin/master")
    elif has_origin:
        candidates = ("origin/main", "origin/master", "main", "master")
    else:
        candidates = ("main", "master")
    for cand in candidates:
        r = subprocess.run(["git", "-C", str(path), "rev-parse", "--verify", cand], capture_output=True)
        if r.returncode == 0:
            return cand
    return None


def _is_disposable_ignored(wt_path: Path, rel_path: str) -> bool:
    norm = rel_path.strip().strip('"')
    if norm in _DISPOSABLE_IGNORED_NAMES or norm.endswith(".pyc"):
        return True
    clean_rel = norm.rstrip("/")
    if clean_rel == "target" or clean_rel.endswith("/target"):
        tgt_dir = wt_path / clean_rel
        if not _has_valid_cachedir_tag(tgt_dir):
            return False
        crate_parent = wt_path if clean_rel == "target" else (wt_path / clean_rel).parent
        strict_cargo = (crate_parent / "Cargo.toml").is_file()
        try:
            for directory, dirs, files in os.walk(tgt_dir, followlinks=False, onerror=_raise_walk_error):
                for entry_name in dirs + files:
                    ep = Path(directory) / entry_name
                    if strict_cargo:
                        _check_cache_entry(ep, tgt_dir)
                    else:
                        low = entry_name.lower()
                        mode = ep.lstat().st_mode
                        if stat.S_ISLNK(mode):
                            if not ep.resolve(strict=True).is_relative_to(tgt_dir):
                                return False
                        elif not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                            return False
                        elif low.startswith(".env") or low in {".git", "private", "captures", "secrets"}:
                            return False
                        elif not stat.S_ISDIR(mode) and (low.endswith(_PROTECTED_SUFFIXES) or ".tar." in low):
                            return False
        except (OSError, ValueError):
            return False
        return True
    return any(norm.startswith(pref) or f"/{pref}" in norm for pref in _DISPOSABLE_IGNORED_PREFIXES)


@contextmanager
def integrated_cleanup_lock():
    """Serialize the whole sweep with wb-clean, including dry-run validation."""
    directory = Path(wbconf.state_dir("wb-clean"))
    if fcntl is None or directory.is_symlink():
        raise ValueError("cannot safely acquire clean.lock")
    fd = os.open(directory / "clean.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("another cleanup holds clean.lock") from exc
        yield
    finally:
        os.close(fd)


_CACHE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
_PROTECTED_SUFFIXES = tuple(
    ".blend .blend1 .blend2 .zip .tar .gz .tgz .xz .zst .7z .clms .sav .key .pem .p12 .png .jpg .jpeg .webp "
    ".gif .mp4 .webm .wav .ogg .flac .mp3 .glb .gltf .ktx2 .hdr .exr .psd .svg "
    ".md .sqlite .db .scratch .patch .diff .wesl .wgsl .bak .orig".split()
)
_CARGO_TOP_SUBDIRS = {
    "debug", "release", "doc", "tmp", "package", "nextest", "criterion", "rust-analyzer", ".devtools",
}
_CARGO_ARTIFACT_SUFFIXES = (
    ".rlib", ".rmeta", ".d", ".o", ".so", ".dylib", ".a", ".dll", ".lib", ".exe", ".pdb",
    ".ll", ".s", ".bc", ".timestamp", ".cargo-ok",
)
_CARGO_BUILD_OUT_SUFFIXES = (
    ".rs", ".c", ".h", ".hpp", ".cc", ".cpp", ".o", ".a", ".so", ".dylib",
    ".dll", ".lib", ".def", ".bin", ".dat", ".json", ".d", ".lock", ".spv",
)


def _cache_root(worktree: Path, relative: Path) -> Optional[Path]:
    for index, name in enumerate(relative.parts):
        pair = relative.parts[index:index + 2]
        if pair in (("node_modules", ".cache"), (".wb", "cache")):
            return Path(*relative.parts[:index + 2])
        if name in _CACHE_DIRS:
            return Path(*relative.parts[:index + 1])
        if name == "target":
            crate_dir = worktree if index == 0 else (worktree / Path(*relative.parts[:index]))
            if (crate_dir / "Cargo.toml").is_file():
                return Path(*relative.parts[:index + 1])
    return None


def _check_managed_agents_dir(worktree: Path) -> None:
    agents = worktree / ".agents"
    if agents.is_symlink() or not agents.is_dir():
        raise ValueError("ignored path: .agents")
    import wbpacks

    for child in agents.iterdir():
        if child.name != "skills" or child.is_symlink() or not child.is_dir():
            raise ValueError(f"unmanaged .agents entry: {child}")
        for link in child.iterdir():
            if not link.is_symlink() or not wbpacks.is_managed_skill(worktree, link.name, os.readlink(link)):
                raise ValueError(f"unmanaged .agents/skills entry: {link}")


def _raise_walk_error(error):
    raise error


_CARGO_CRATE_DIR_RX = re.compile(r"^[a-z0-9_][a-z0-9_-]*$")
_CARGO_HEX16_RX = re.compile(r"^[0-9a-f]{12,16}$")
_CARGO_PKG_HASH_DIR_RX = re.compile(r"^[a-z0-9_][a-z0-9_-]*-[0-9a-f]{12,16}$")
_CARGO_INCREMENTAL_CRATE_DIR_RX = re.compile(r"^[a-z0-9_][a-z0-9_-]*-[a-z0-9]{10,20}$")
_CARGO_INCREMENTAL_LOCK_RX = re.compile(r"^s-[a-z0-9_-]+\.lock$")
_CARGO_FINGERPRINT_FILE_RX = re.compile(
    r"^(?:invoked\.timestamp|(?:lib|bin|test|example|bench|doc|dep|output|run-build-script|build-script)-[a-z0-9_-]+(?:\.(?:json|bin|d))?)$"
)


def _cargo_profile_parts(rel_parts: Tuple[str, ...]) -> Optional[Tuple[str, ...]]:
    if not rel_parts:
        return ()
    top = rel_parts[0]
    if top in _CARGO_TOP_SUBDIRS or top.startswith("flycheck"):
        return rel_parts
    if "-" in top:
        if len(rel_parts) == 1:
            return rel_parts
        if rel_parts[1] in _CARGO_TOP_SUBDIRS or rel_parts[1].startswith("flycheck"):
            return rel_parts[1:]
    return None


def _is_recognized_cargo_target_entry(
    rel_parts: Tuple[str, ...], name: str, is_dir: bool, *, is_exec: bool = False
) -> bool:
    if not rel_parts:
        return True
    if len(rel_parts) == 1 and not is_dir:
        return name in {"cachedir.tag", ".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock", ".rustc_info.json"}
    prof_parts = _cargo_profile_parts(rel_parts)
    if not prof_parts:
        return False
    if "-" in rel_parts[0] and len(rel_parts) == 1:
        return is_dir
    p0 = prof_parts[0]
    if p0 in {"doc", "criterion"}:
        return is_dir or name.endswith(
            (".html", ".svg", ".css", ".js", ".woff2", ".ttf", ".png", ".json", ".txt", ".csv", ".lock")
        )
    if p0.startswith("flycheck") or p0 in {"rust-analyzer", "nextest"}:
        return is_dir or name.endswith((".json", ".txt", ".lock", ".timestamp", *_CARGO_ARTIFACT_SUFFIXES))
    if p0 not in {"debug", "release", "tmp", "package", ".devtools"}:
        return False
    if is_dir:
        if len(prof_parts) == 1:
            return True
        sub = prof_parts[1]
        if len(prof_parts) == 2:
            return sub in {"deps", "examples", "native", ".fingerprint", "incremental", "build"}
        pkg_seg = prof_parts[2].lower()
        if sub == ".fingerprint":
            return len(prof_parts) == 3 and bool(_CARGO_PKG_HASH_DIR_RX.fullmatch(pkg_seg))
        if sub == "incremental":
            if not _CARGO_INCREMENTAL_CRATE_DIR_RX.fullmatch(pkg_seg):
                return False
            return len(prof_parts) == 3 or (len(prof_parts) == 4 and prof_parts[3].lower().startswith("s-"))
        if sub == "build":
            if _CARGO_PKG_HASH_DIR_RX.fullmatch(pkg_seg):
                return len(prof_parts) == 3 or (len(prof_parts) >= 4 and prof_parts[3] == "out")
            if _CARGO_CRATE_DIR_RX.fullmatch(pkg_seg):
                if len(prof_parts) == 3:
                    return True
                if not _CARGO_HEX16_RX.fullmatch(prof_parts[3].lower()):
                    return False
                if len(prof_parts) == 4:
                    return True
                if len(prof_parts) == 5:
                    return prof_parts[4] in {"fingerprint", "run", "out"}
                return prof_parts[4] == "out"
        return False
    if name.startswith(".") and name not in {
        ".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock", ".cargo-ok", ".rustc_info.json",
    }:
        return False
    if len(prof_parts) == 2:
        return (
            name in {".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock", ".rustc_info.json"}
            or name.endswith(_CARGO_ARTIFACT_SUFFIXES)
            or (is_exec and "." not in name)
        )
    sub = prof_parts[1]
    if len(prof_parts) == 3 and sub in {"deps", "examples", "native"}:
        if name.endswith(_CARGO_ARTIFACT_SUFFIXES):
            return True
        if sub == "deps" and is_exec and "." not in name and bool(re.search(r"-[0-9a-f]{16}$", name)):
            return True
        if sub == "examples" and is_exec and "." not in name:
            return True
        return False
    pkg_seg = prof_parts[2].lower()
    if sub == ".fingerprint":
        return (
            len(prof_parts) == 4
            and bool(_CARGO_PKG_HASH_DIR_RX.fullmatch(pkg_seg))
            and bool(_CARGO_FINGERPRINT_FILE_RX.fullmatch(name))
        )
    if sub == "incremental":
        if not _CARGO_INCREMENTAL_CRATE_DIR_RX.fullmatch(pkg_seg):
            return False
        if len(prof_parts) == 4:
            return bool(_CARGO_INCREMENTAL_LOCK_RX.fullmatch(name))
        if len(prof_parts) == 5 and prof_parts[3].lower().startswith("s-"):
            return name in {"dep-graph.bin", "query-cache.bin", "work-products.bin"} or name.endswith(
                (".o", ".lock", ".d", ".rmeta")
            )
        return False
    if sub == "build":
        if _CARGO_PKG_HASH_DIR_RX.fullmatch(pkg_seg):
            if len(prof_parts) == 4:
                return (
                    name in {"output", "root-output", "stderr", "stdout", "invoked.timestamp"}
                    or name.endswith(_CARGO_ARTIFACT_SUFFIXES)
                    or ((name.startswith("build_script_") or name.startswith("build-script-")) and "." not in name and is_exec)
                )
            if len(prof_parts) >= 5 and prof_parts[3] == "out":
                return name.endswith(_CARGO_BUILD_OUT_SUFFIXES)
            return False
        if len(prof_parts) >= 5 and _CARGO_CRATE_DIR_RX.fullmatch(pkg_seg) and _CARGO_HEX16_RX.fullmatch(prof_parts[3].lower()):
            leaf_kind = prof_parts[4]
            if len(prof_parts) == 5:
                return name in {"output", "root-output", "stderr", "stdout", "invoked.timestamp"}
            if len(prof_parts) == 6 and leaf_kind == "fingerprint":
                return bool(_CARGO_FINGERPRINT_FILE_RX.fullmatch(name))
            if len(prof_parts) == 6 and leaf_kind == "run":
                return name in {"output", "root-output", "stderr", "stdout", "invoked.timestamp"}
            if len(prof_parts) >= 6 and leaf_kind == "out":
                if name.endswith(_CARGO_BUILD_OUT_SUFFIXES) or name.endswith(_CARGO_ARTIFACT_SUFFIXES):
                    return True
                if len(prof_parts) == 6 and is_exec and "." not in name:
                    return (
                        bool(re.search(r"-[0-9a-f]{16}$", name))
                        or name.startswith("build_script_")
                        or name.startswith("build-script-")
                    )
        return False
    return False


def entry_stem_name(name: str) -> str:
    return name[1:] if name.startswith(".") else name


def _check_cache_entry(entry: Path, cache: Path) -> None:
    name = entry.name.lower()
    rel_parts = entry.relative_to(cache).parts
    lower_parts = tuple(p.lower() for p in rel_parts)
    cache_kind = cache.name
    mode = entry.lstat().st_mode
    if stat.S_ISLNK(mode):
        try:
            resolved_link = entry.resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"broken cache symlink: {entry}") from exc
        if not resolved_link.is_relative_to(cache):
            raise ValueError(f"escaping cache symlink: {entry}")
        return
    if not stat.S_ISREG(mode) and not stat.S_ISDIR(mode):
        raise ValueError(f"special cache entry: {entry}")
    is_dir = stat.S_ISDIR(mode)
    if (
        name.startswith(".env")
        or any(p.startswith(".env") or p in {".git", "private", "captures", "secrets"} for p in lower_parts)
        or any(tok in name for tok in ("credential", "secret", "private_key", "id_rsa", "id_ed25519"))
    ):
        raise ValueError(f"protected cache artifact: {entry}")
    if cache_kind == "target":
        if not is_dir and (name.endswith(_PROTECTED_SUFFIXES) or ".tar." in name):
            prof_parts = _cargo_profile_parts(rel_parts)
            in_doc_or_crit = (
                bool(prof_parts)
                and prof_parts[0] in {"doc", "criterion"}
                and name.endswith((".png", ".svg", ".md"))
            )
            if not in_doc_or_crit:
                raise ValueError(f"protected cache artifact inside Cargo target directory: {entry}")
        if not _is_recognized_cargo_target_entry(
            rel_parts, name, is_dir, is_exec=bool(mode & 0o111)
        ):
            raise ValueError(f"unrecognized or protected file inside Cargo target directory: {entry}")
        return
    if not is_dir and (name.endswith(_PROTECTED_SUFFIXES) or ".tar." in name):
        if not (cache_kind == ".pytest_cache" and rel_parts == ("README.md",)):
            raise ValueError(f"protected cache artifact: {entry}")
    if cache_kind == ".pytest_cache":
        if rel_parts in (("README.md",), ("CACHEDIR.TAG",), (".gitignore",)) and not is_dir:
            return
        if is_dir and rel_parts[0] in {"v", "d"}:
            return
        if not is_dir and len(rel_parts) >= 2 and rel_parts[0] in {"v", "d"} and "." not in entry_stem_name(name):
            return
        raise ValueError(f"unrecognized or protected file inside .pytest_cache: {entry}")
    if cache_kind == ".ruff_cache":
        if rel_parts in (("CACHEDIR.TAG",), (".gitignore",)) and not is_dir:
            return
        if is_dir or (not name.startswith(".") and "." not in name):
            return
        raise ValueError(f"unrecognized or protected file inside .ruff_cache: {entry}")
    if cache_kind == ".mypy_cache":
        if rel_parts in (("CACHEDIR.TAG",), (".gitignore",)) and not is_dir:
            return
        if is_dir or name.endswith(".json"):
            return
        raise ValueError(f"unrecognized or protected file inside .mypy_cache: {entry}")
    if cache_kind == "__pycache__":
        if is_dir or name.endswith((".pyc", ".pyo")):
            return
        raise ValueError(f"unexpected file in __pycache__: {entry}")
    if not is_dir:
        if rel_parts in (("CACHEDIR.TAG",), (".gitignore",)):
            return
        if name.endswith((".json", ".lock", ".idx", ".pack", ".tag")) or (
            not name.startswith(".") and bool(re.fullmatch(r"[0-9a-f]{8,64}", name))
        ):
            return
        raise ValueError(f"unrecognized cache entry: {entry}")


def check_sweep_status(path: Path, porcelain: bytes) -> None:
    """Inspect NUL-delimited status, including collapsed ignored directories."""
    checked = set()
    checked_agents = False
    for record in porcelain.split(b"\0"):
        if not record:
            continue
        if not record.startswith(b"!! "):
            raise ValueError(f"dirty or untracked: {os.fsdecode(record)!r}")
        relative = Path(os.fsdecode(record[3:]))
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError(f"invalid ignored path: {relative}")
        if relative.parts[0] in ("dist", "release"):
            # Root artifacts are inspected separately with SHA-256 verification.
            continue
        if relative.parts[0] == ".agents":
            if not checked_agents:
                _check_managed_agents_dir(path)
                checked_agents = True
            continue
        entry = path / relative
        root = _cache_root(path, relative)
        if root is None:
            disposable = relative.name == ".DS_Store" or relative.suffix in (".pyc", ".pyo")
            if disposable and stat.S_ISREG(entry.lstat().st_mode):
                continue
            raise ValueError(f"ignored path: {relative}")

        # Git may report the root, a collapsed child, or many individual files.
        # Inspect the entire containing cache once in all three cases.
        cache = path / root
        if cache in checked:
            continue
        if cache.resolve(strict=True) != cache or not cache.is_dir():
            raise ValueError(f"invalid cache directory: {cache}")
        checked.add(cache)
        for directory, dirs, files in os.walk(
            cache, followlinks=False, onerror=_raise_walk_error
        ):
            for name in dirs + files:
                _check_cache_entry(Path(directory) / name, cache)


def git_worktree_merge_state(
    path: str | Path,
    require_remote: bool = False,
    check_ignored: bool = False,
) -> Tuple[bool, bool, str]:
    """Return (is_clean, is_merged, base_ref) for a git worktree."""
    p = Path(path)
    env = wbconf.scrub_git_context_env()
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    gitdir = _resolve_worktree_gitdir_real(str(p))
    if gitdir and any(os.path.lexists(os.path.join(gitdir, m)) for m in _SWEEP_ACTIVE_GIT_OPS):
        return False, False, ""
    if has_masked_or_sparse_checkout(p):
        return False, False, ""
    cmd = ["git", "--no-replace-objects", "-C", str(p), "status", "--porcelain", "--untracked-files=all"]
    if check_ignored:
        cmd.append("--ignored=matching")
    st = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if st.returncode != 0:
        return False, False, ""
    is_clean = True
    for ln in st.stdout.splitlines():
        if not ln.strip():
            continue
        if ln.startswith("!! "):
            if check_ignored and not _is_disposable_ignored(p, ln[3:]):
                is_clean = False
                break
        else:
            is_clean = False
            break
    base = _git_default_base(p, prefer_remote=require_remote)
    if not base:
        return is_clean, False, ""
    anc = subprocess.run(
        ["git", "--no-replace-objects", "-C", str(p), "merge-base", "--is-ancestor", "HEAD", base],
        capture_output=True,
        env=env,
    )
    return is_clean, anc.returncode == 0, base


def _git_head_and_branch(path: Path) -> Tuple[str, str]:
    env = wbconf.scrub_git_context_env()
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        hr = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(path), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
            capture_output=True, text=True, env=env, timeout=10,
        )
        br = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(path), "symbolic-ref", "-q", "HEAD"],
            capture_output=True, text=True, env=env, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return "", ""
    head = hr.stdout.strip() if hr.returncode == 0 else ""
    branch = br.stdout.strip() if br.returncode == 0 else ""
    return head, branch


def has_masked_or_sparse_checkout(
    path: str | Path, common_dir: Optional[str] = None, timeout: float = 10.0
) -> bool:
    """Return True (fail-closed) if effective sparseCheckout is not unset/false or any index entry is non-'H '."""
    _ = common_dir
    if timeout <= 0.0:
        return True
    p_str = str(path)
    env = wbconf.scrub_git_context_env()
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    started = time.perf_counter()
    try:
        sp = subprocess.run(
            ["git", "-C", p_str, "config", "--bool", "core.sparseCheckout"],
            capture_output=True, text=True, env=env, timeout=max(0.005, timeout),
        )
        if sp.returncode == 0:
            if sp.stdout.strip() != "false":
                return True
        elif sp.returncode != 1:
            return True
    except (OSError, subprocess.SubprocessError):
        return True
    rem = timeout - (time.perf_counter() - started)
    if rem <= 0.0:
        return True
    try:
        masked = subprocess.run(
            ["git", "--no-replace-objects", "-C", p_str, "ls-files", "-v", "-z"],
            capture_output=True, env=env, timeout=rem,
        )
        if masked.returncode != 0:
            return True
        return any(not rec.startswith(b"H ") for rec in filter(None, masked.stdout.split(b"\0")))
    except (OSError, subprocess.SubprocessError):
        return True


_SWEEP_ACTIVE_GIT_OPS = (
    "rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD",
    "REVERT_HEAD", "BISECT_LOG", "sequencer",
)


def _is_integration_branch_name(branch: str) -> bool:
    short = branch.removeprefix("refs/heads/")
    return short.endswith("-integration") or short.startswith("integration/") or "/integration/" in short


def _git_clean_integration_target(
    path: Path, head_oid: str, branch_ref: str
) -> Optional[Tuple[str, str]]:
    """Return (target_branch_ref, target_oid) if path is a sweep-safe strict ancestor of a live configured integration branch."""
    if not head_oid or not branch_ref.startswith("refs/heads/") or _is_integration_branch_name(branch_ref):
        return None
    if not wbconf.is_trusted_repo(path):
        return None
    primary = resolve_primary_repo_root(path)
    try:
        if primary is not None and (primary / ".wb.toml").exists():
            cfg_branch = wbconf.trusted_integration_branch(primary)
            if (path / ".wb.toml").exists():
                path_cfg = wbconf.trusted_integration_branch(path)
                if path_cfg is not None and path_cfg != cfg_branch:
                    return None
        else:
            cfg_branch = wbconf.trusted_integration_branch(path)
    except ValueError:
        return None
    if not cfg_branch:
        return None
    expected_ref = cfg_branch if cfg_branch.startswith("refs/heads/") else f"refs/heads/{cfg_branch}"
    if branch_ref == expected_ref:
        return None
    gitdir = _resolve_worktree_gitdir_real(str(path))
    common = wbconf.git_common_dir(path)
    if not gitdir or not common or not os.path.isdir(gitdir) or not os.path.isdir(common):
        return None
    common_real = os.path.realpath(common)
    path_real = os.path.realpath(path)
    for marker in _SWEEP_ACTIVE_GIT_OPS:
        if os.path.lexists(os.path.join(gitdir, marker)):
            return None
    if os.path.lexists(os.path.join(common_real, "info", "grafts")):
        return None
    env = wbconf.scrub_git_context_env()
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        repl = subprocess.run(
            ["git", "--no-replace-objects", "--git-dir", common_real, "for-each-ref", "--count=1", "refs/replace"],
            capture_output=True, env=env, timeout=10,
        )
        if repl.returncode != 0 or repl.stdout.strip():
            return None
        if has_masked_or_sparse_checkout(path, common_dir=common_real, timeout=15.0):
            return None
        st = subprocess.run(
            [
                "git", "--no-replace-objects", "-C", str(path), "--no-optional-locks",
                "status", "--porcelain=v1", "-z", "--untracked-files=all",
                "--ignored=matching", "--ignore-submodules=none",
            ],
            capture_output=True, env=env, timeout=15,
        )
        if st.returncode != 0:
            return None
        check_sweep_status(path, st.stdout)
        import wbverify
        if not wbverify.verify_committed_tree_manifests(
            str(path), rev=head_oid, verify_hashes=False, check_disk_hashes=False, timeout=15.0
        ).get("ok"):
            return None
        wt_ls = subprocess.run(
            ["git", "--no-replace-objects", "--git-dir", common_real, "worktree", "list", "--porcelain", "-z"],
            capture_output=True, env=env, timeout=15,
        )
        if wt_ls.returncode != 0:
            return None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None

    candidates: List[Tuple[str, str]] = []
    for block in wt_ls.stdout.rstrip(b"\0").split(b"\0\0"):
        fields: Dict[str, str] = {}
        has_prunable = False
        for rec in block.split(b"\0"):
            text = os.fsdecode(rec)
            k, sep, v = text.partition(" ")
            if k == "prunable":
                has_prunable = True
            fields[k] = v if sep else ""
        if has_prunable or "bare" in fields:
            continue
        b_ref = fields.get("branch") or ""
        h_oid = fields.get("HEAD") or ""
        if not (b_ref == expected_ref and h_oid):
            continue
        w_p = Path(fields.get("worktree") or "")
        if not w_p.is_absolute() or w_p.is_symlink() or not w_p.is_dir() or not wbconf.is_trusted_repo(w_p):
            continue
        if os.path.realpath(w_p) == path_real:
            continue
        w_common = wbconf.git_common_dir(w_p)
        if not w_common or os.path.realpath(w_common) != common_real:
            continue
        live_head, live_branch = _git_head_and_branch(w_p)
        if live_branch != b_ref or live_head != h_oid:
            continue
        candidates.append((b_ref, h_oid))
    if not candidates:
        return None

    base = _git_default_base(path, prefer_remote=False)
    if not base:
        return None
    for tgt_ref, tgt_oid in candidates:
        if tgt_oid == head_oid:
            continue
        try:
            ahead = subprocess.run(
                ["git", "--no-replace-objects", "--git-dir", common_real, "rev-list", "--count", f"{base}..{tgt_oid}"],
                capture_output=True, text=True, env=env, timeout=10,
            )
            if ahead.returncode != 0 or int(ahead.stdout.strip() or "0") <= 0:
                continue
            anc = subprocess.run(
                ["git", "--no-replace-objects", "--git-dir", common_real, "merge-base", "--is-ancestor", head_oid, tgt_oid],
                capture_output=True, env=env, timeout=10,
            )
            if anc.returncode == 0:
                return (tgt_ref, tgt_oid)
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return None


def _orca_json(orca_bin: str, args: List[str], timeout: float = 15.0) -> Optional[dict]:
    try:
        r = subprocess.run([orca_bin] + args + ["--json"], capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            return None
        data = json.loads(r.stdout)
        return data if isinstance(data, dict) and data.get("ok") else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _ps_worktree_active(ps_entry: Optional[dict], w_entry: dict) -> Tuple[bool, str]:
    """Fail closed if activity entry is missing; return (is_active_or_unknown, reason)."""
    if not isinstance(ps_entry, dict):
        return True, "activity-unknown"
    live = int(ps_entry.get("liveTerminalCount") or 0)
    has_pty = bool(ps_entry.get("hasAttachedPty"))
    is_active = bool(w_entry.get("isActive") or ps_entry.get("isActive"))
    is_pinned = bool(w_entry.get("isPinned") or ps_entry.get("isPinned"))
    running_agents = [
        a for a in (ps_entry.get("agents") or [])
        if isinstance(a, dict) and a.get("state") not in ("done", "idle", "stopped", None, "")
    ]
    if live or has_pty or is_active or is_pinned or running_agents:
        return True, "active/pinned"
    return False, ""


def sweep_orca_worktrees(cli: Optional[str]) -> Dict[str, dict]:
    """Join Orca inventory and activity by canonical local checkout path."""
    if not cli:
        return {}

    def query(command):
        doc = _orca_json(cli, ["worktree", command])
        result = (doc or {}).get("result")
        items = result.get("worktrees") if isinstance(result, dict) else None
        if not isinstance(items, list):
            raise ValueError(f"Orca worktree {command} failed, activity unknown")
        index = {}
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("invalid Orca worktree entry")
            if item.get("hostId") not in (None, "local"):
                continue
            path = item.get("path")
            if not isinstance(path, str) or not path or os.path.realpath(path) in index:
                raise ValueError("ambiguous Orca worktree path")
            index[os.path.realpath(path)] = item
        return index

    inventory = query("list")
    activity = query("ps")
    for path in activity.keys() | inventory.keys():
        entry = inventory.setdefault(path, {})
        ps = activity.get(path)
        busy, reason = _ps_worktree_active(ps, entry)
        if not entry:
            busy, reason = True, "activity-unknown"
        for source in (entry, ps or {}):
            if any(source.get(field) for field in (
                "liveTerminalCount", "hasAttachedPty", "unverifiableTerminalCount",
                "activeWorkerCount", "runningAgentCount",
            )):
                busy, reason = True, "active or unverifiable terminal/worker"
            for key in ("workers", "agents"):
                for worker in source.get(key) or []:
                    if not isinstance(worker, dict) or worker.get("state") not in (
                        "done", "stopped", "idle", "completed",
                    ):
                        busy, reason = True, "active worker"
        if busy or entry.get("isMainWorktree") or entry.get("isBare"):
            entry["blocked"] = reason or "primary or bare Orca checkout"
    return inventory


def clean_orca_worktrees(
    orca_bin: Optional[str] = None,
    min_age_hours: float = 24.0,
    auto_mode: bool = False,
    dry_run: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Safely remove merged, clean, idle, unpinned Orca worktrees older than min_age_hours."""
    now = now if now is not None else time.time()
    cli = orca_bin if orca_bin is not None else wbconf.find_orca_cli()[0]
    if not cli:
        return {"freed_bytes": 0, "removed": [], "skipped": [], "errors": [], "orca_available": False}

    wt_doc = _orca_json(cli, ["worktree", "list"])
    if not wt_doc:
        return {"freed_bytes": 0, "removed": [], "skipped": [], "errors": ["orca worktree list failed"], "orca_available": True}
    ps_doc = _orca_json(cli, ["worktree", "ps"])
    if not ps_doc:
        return {"freed_bytes": 0, "removed": [], "skipped": [], "errors": ["orca worktree ps failed (fail-closed)"], "orca_available": True}

    def _index_ps(doc: dict) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for item in doc.get("result", {}).get("worktrees", []):
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                out[os.path.realpath(item["path"])] = item
        return out

    ps_by_path = _index_ps(ps_doc)
    removed: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    errors: List[str] = []
    freed_bytes = 0
    min_age_sec = max(0.0, min_age_hours * 3600.0)
    cargo_busy_sec = 600 if auto_mode else 60

    for w in wt_doc.get("result", {}).get("worktrees", []):
        if not isinstance(w, dict) or w.get("isMainWorktree") or w.get("isBare"):
            continue
        if w.get("hostId") not in (None, "local"):
            continue
        raw_path = w.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            continue
        path = Path(raw_path)
        name = str(w.get("displayName") or path.name)
        if not path.is_dir() or path.is_symlink() or not (path / ".git").is_file():
            continue

        real_p = os.path.realpath(path)
        ps = ps_by_path.get(real_p)
        busy, busy_reason = _ps_worktree_active(ps, w)
        if busy:
            skipped.append({"name": name, "path": str(path), "reason": busy_reason})
            continue
        assert ps is not None

        head0, branch0 = _git_head_and_branch(path)
        if not head0:
            skipped.append({"name": name, "path": str(path), "reason": "git-error"})
            continue

        dist_check = inspect_unique_dist_artifacts(path)
        if not dist_check["ok"]:
            skipped.append({"name": name, "path": str(path), "reason": "unique-dist-artifacts"})
            continue

        is_clean, is_merged, base = git_worktree_merge_state(
            path, require_remote=auto_mode, check_ignored=True
        )
        if not is_clean:
            skipped.append({"name": name, "path": str(path), "reason": "dirty/ignored-files"})
            continue
        int_target: Optional[Tuple[str, str]] = None
        if not is_merged and not auto_mode:
            int_target = _git_clean_integration_target(path, head0, branch0)
            if int_target is not None:
                is_merged = True
        if not is_merged:
            skipped.append({"name": name, "path": str(path), "reason": f"unmerged({base or 'no-base'})"})
            continue

        merge_base_ref = int_target[0] if int_target is not None else base
        created_ms = w.get("createdAt") or ps.get("createdAt") or 0
        created_s = float(created_ms) / 1000.0 if created_ms else 0.0
        fresh_guard_sec = 7200.0 if auto_mode else 900.0
        if created_s > 0 and (now - created_s) < fresh_guard_sec:
            if int_target is not None:
                skipped.append({"name": name, "path": str(path), "reason": "newly-created"})
                continue
            if merge_base_ref:
                base_r = subprocess.run(["git", "-C", str(path), "rev-parse", merge_base_ref], capture_output=True, text=True)
                if base_r.returncode == 0 and head0 == base_r.stdout.strip():
                    skipped.append({"name": name, "path": str(path), "reason": "newly-created"})
                    continue

        last_activity_ms = w.get("lastActivityAt") or ps.get("lastActivityAt") or 0
        last_activity_s = float(last_activity_ms) / 1000.0 if last_activity_ms else 0.0
        try:
            dir_mtime = path.lstat().st_mtime
        except OSError:
            dir_mtime = 0.0
        newest_ts = max(last_activity_s, dir_mtime)
        if min_age_sec > 0 and newest_ts > 0 and (now - newest_ts) < min_age_sec:
            skipped.append({"name": name, "path": str(path), "reason": "recent"})
            continue

        wt_target = path / "target"
        has_cargo_target = wt_target.is_dir() and not wt_target.is_symlink() and _has_valid_cachedir_tag(wt_target)

        def _perform_remove() -> None:
            nonlocal freed_bytes
            size = _dir_size(path)
            rec_meta: Dict[str, Any] = {"name": name, "path": str(path), "bytes": size}
            if int_target is not None:
                rec_meta["merged_into"] = int_target[0]
                rec_meta["branch_preserved"] = branch0
            if dry_run:
                freed_bytes += size
                removed.append({**rec_meta, "dry_run": True})
                return

            head1, branch1 = _git_head_and_branch(path)
            is_clean2, is_merged2, _ = git_worktree_merge_state(path, require_remote=auto_mode, check_ignored=True)
            if int_target is not None:
                is_merged2 = _git_clean_integration_target(path, head1, branch1) == int_target
            if head1 != head0 or branch1 != branch0 or not is_clean2 or not is_merged2 or not inspect_unique_dist_artifacts(path)["ok"]:
                skipped.append({"name": name, "path": str(path), "reason": "changed-before-rm"})
                return
            ps_recheck = _orca_json(cli, ["worktree", "ps"])
            if not ps_recheck:
                errors.append(f"{name}: orca worktree ps recheck failed (skipped)")
                return
            busy2, busy_reason2 = _ps_worktree_active(_index_ps(ps_recheck).get(real_p), w)
            if busy2:
                skipped.append({"name": name, "path": str(path), "reason": busy_reason2})
                return

            wt_id = w.get("id")
            selector = f"id:{wt_id}" if wt_id else f"path:{path}"
            rm_cmd = [cli, "worktree", "rm", "--worktree", selector]
            if int_target is None:
                rm_cmd.append("--delete-branch")
            rm_cmd.append("--json")
            try:
                r = subprocess.run(rm_cmd, capture_output=True, text=True, timeout=60)
                if r.returncode == 0:
                    freed_bytes += size
                    removed.append({**rec_meta, "dry_run": False})
                else:
                    msg = (r.stderr or r.stdout or f"exit {r.returncode}").strip().splitlines()[0][:160]
                    errors.append(f"{name}: {msg}")
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(f"{name}: {exc}")

        if has_cargo_target:
            with _hold_target_locks(wt_target, os.path.realpath(wt_target), recent_seconds=cargo_busy_sec, now=now) as ok_lock:
                if not ok_lock:
                    skipped.append({"name": name, "path": str(path), "reason": "cargo-busy"})
                    continue
                _perform_remove()
        else:
            _perform_remove()

    return {
        "freed_bytes": freed_bytes,
        "removed": removed,
        "skipped": skipped,
        "errors": errors,
        "orca_available": True,
    }


def clean_dev_caches(
    home_dir: Optional[Path | str] = None,
    tmp_dir: Optional[str | Path] = None,
    tmp_max_age_hours: float = 24.0,
    cli_backup_min_age_hours: float = 24.0,
    keep_newest_cli_backups: int = 1,
    dry_run: bool = False,
    now: Optional[float] = None,
    *,
    prune_user_caches: bool = False,
    prune_cli_backups: bool = False,
) -> Dict[str, Any]:
    """Clean workbench logs and cards. User caches and CLI backups default to os-clean."""
    now = now if now is not None else time.time()
    h = Path(home_dir) if home_dir is not None else Path(os.path.expanduser("~"))
    freed_bytes = 0
    actions: List[Dict[str, Any]] = []
    errors: List[str] = []

    allow_user_cleanup = os.environ.get("WB_CLEAN_SKIP_USER_CACHES") != "1"
    uv_bin = shutil.which("uv") if allow_user_cleanup and prune_user_caches else None
    uv_cache = h / ".cache" / "uv"
    if uv_bin and uv_cache.is_dir():
        if dry_run:
            actions.append({"kind": "uv-cache-prune", "path": str(uv_cache), "bytes": 0, "note": "would run `uv cache prune`"})
        else:
            before = _dir_size(uv_cache)
            try:
                r = subprocess.run([uv_bin, "cache", "prune"], capture_output=True, text=True, timeout=120)
                if r.returncode == 0:
                    after = _dir_size(uv_cache)
                    delta = max(0, before - after)
                    freed_bytes += delta
                    actions.append({"kind": "uv-cache-prune", "path": str(uv_cache), "bytes": delta})
                else:
                    msg = (r.stderr or r.stdout or f"exit {r.returncode}").strip().splitlines()[0][:160]
                    errors.append(f"uv cache prune failed: {msg}")
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(f"uv cache prune failed: {exc}")

    resolved_tmp = tmp_dir if tmp_dir is not None else (os.environ.get("WB_CLEAN_TMP_DIR") or "/tmp")
    tdir = Path(resolved_tmp)
    if tdir.is_dir() and not tdir.is_symlink():
        tcutoff = now - tmp_max_age_hours * 3600.0
        troot = os.path.realpath(tdir)
        try:
            for entry in tdir.iterdir():
                if not (entry.name.startswith(("factorio-run-", "factorio-workbench-")) and entry.name.endswith(".log")):
                    continue
                if entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    st = entry.lstat()
                    if st.st_uid != os.getuid():
                        continue
                    if st.st_mtime < tcutoff:
                        sz = _delete_path(entry, troot, dry_run=dry_run, errors=errors)
                        if sz > 0:
                            freed_bytes += sz
                            actions.append({"kind": "tmp-log", "path": str(entry), "bytes": sz})
                except OSError:
                    continue
            wb_logs_dir = tdir / "wb-logs"
            if wb_logs_dir.is_dir() and not wb_logs_dir.is_symlink():
                try:
                    wb_dir_st = wb_logs_dir.lstat()
                except OSError:
                    wb_dir_st = None
                if wb_dir_st is not None and wb_dir_st.st_uid == os.getuid():
                    wb_root = os.path.realpath(wb_logs_dir)
                    for log_entry in wb_logs_dir.iterdir():
                        if not is_owned_workbench_log_name(log_entry.name) or log_entry.is_symlink() or not log_entry.is_file():
                            continue
                        try:
                            st = log_entry.lstat()
                            if st.st_uid == os.getuid() and st.st_mtime < tcutoff:
                                sz = _delete_path(log_entry, wb_root, dry_run=dry_run, errors=errors)
                                if sz > 0:
                                    freed_bytes += sz
                                    actions.append({"kind": "tmp-wb-log", "path": str(log_entry), "bytes": sz})
                        except OSError:
                            continue
        except OSError as exc:
            errors.append(f"tmp scan failed {tdir}: {exc}")

    local_bin = h / ".local" / "bin"
    live_agy = local_bin / "agy"
    if (
        allow_user_cleanup and prune_cli_backups
        and local_bin.is_dir() and not local_bin.is_symlink()
        and live_agy.is_file() and not live_agy.is_symlink()
    ):
        lbin_root = os.path.realpath(local_bin)
        try:
            uid = os.getuid()
            live_st = live_agy.lstat()
            live_ok = (
                live_st.st_uid == uid
                and live_st.st_size > 0
                and bool(live_st.st_mode & 0o111)
                and os.access(live_agy, os.X_OK)
            )
            if live_ok:
                candidates: List[Tuple[float, str, Path, bool]] = []
                for entry in sorted(local_bin.iterdir(), key=lambda p: p.name):
                    m_old = re.fullmatch(r"agy\.(\d+)\.old", entry.name)
                    if not m_old or entry.is_symlink() or not entry.is_file():
                        continue
                    st = entry.lstat()
                    if st.st_uid != uid:
                        continue
                    digits = m_old.group(1)
                    name_ts: Optional[float] = None
                    try:
                        raw_num = int(digits)
                        if 18 <= len(digits) <= 20:
                            name_ts = raw_num / 1_000_000_000.0
                        elif 15 <= len(digits) <= 17:
                            name_ts = raw_num / 1_000_000.0
                        elif 12 <= len(digits) <= 14:
                            name_ts = raw_num / 1_000.0
                        elif 9 <= len(digits) <= 11:
                            name_ts = float(raw_num)
                    except ValueError:
                        name_ts = None
                    if name_ts is None or not (946_684_800.0 <= name_ts <= now + 3600.0):
                        # Unrecognized or implausible suffix: retain conservatively rather than trusting preserved mtime.
                        continue
                    eff_ts = name_ts
                    usable_rb = st.st_size > 0 and bool(st.st_mode & 0o111) and os.access(entry, os.X_OK)
                    candidates.append((eff_ts, entry.name, entry, usable_rb))
                candidates.sort(key=lambda item: (item[0], item[1]))
                keep_n = max(0, int(keep_newest_cli_backups))
                usable_only = [item for item in candidates if item[3]]
                kept_paths = {item[2] for item in usable_only[-keep_n:]} if keep_n > 0 else set()
                backup_cutoff = now - max(0.0, float(cli_backup_min_age_hours)) * 3600.0
                for eff_ts, _ename, entry, _usable in candidates:
                    if entry in kept_paths or eff_ts > backup_cutoff:
                        continue
                    sz = _delete_path(entry, lbin_root, dry_run=dry_run, errors=errors)
                    if sz > 0:
                        freed_bytes += sz
                        actions.append({"kind": "stale-cli-backup", "path": str(entry), "bytes": sz})
        except OSError as exc:
            errors.append(f"local bin scan failed {local_bin}: {exc}")

    if home_dir is not None and not (os.getenv("WB_STATE") or os.getenv("FACTORIO_WB_STATE")):
        cards_file = h / ".local" / "share" / "factorio-workbench" / "state" / "wt" / "cards.json"
    else:
        cards_file = Path(wbconf.state_dir("wt")) / "cards.json"
    if cards_file.is_file():
        try:
            cards = json.loads(cards_file.read_text(encoding="utf-8"))
            if isinstance(cards, dict):
                stale_keys = [k for k, v in cards.items() if not isinstance(v, dict) or not os.path.isdir(str(v.get("path") or ""))]
                if stale_keys:
                    if not dry_run:
                        for k in stale_keys:
                            cards.pop(k, None)
                        _write_preserving_mode(cards_file, json.dumps(cards, indent=2) + NL)
                    actions.append({"kind": "wt-prune", "path": str(cards_file), "bytes": 0, "count": len(stale_keys)})
        except (OSError, ValueError) as exc:
            errors.append(f"wt cards prune failed: {exc}")

    tx_dir = h / ".cache" / "factorio-workbench" / "install-tx"
    tx_pending = tx_dir / "pending.json"
    if tx_dir.is_dir() and not tx_dir.is_symlink() and os.path.lexists(tx_pending):
        lock_fd: Optional[int] = None
        locked_tx = False
        try:
            lock_p = tx_dir / ".tx.lock"
            if dry_run:
                if lock_p.is_file() and not lock_p.is_symlink():
                    lock_fd = os.open(str(lock_p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    if fcntl is not None:
                        try:
                            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            locked_tx = True
                        except BlockingIOError:
                            locked_tx = False
                    else:
                        locked_tx = True
                elif not lock_p.is_symlink():
                    locked_tx = True
            elif not lock_p.is_symlink():
                lock_fd = os.open(str(lock_p), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                if fcntl is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked_tx = True
                    except BlockingIOError:
                        locked_tx = False
                else:
                    locked_tx = True
            if locked_tx and os.path.lexists(tx_pending):
                check_now = time.time() if now is None else max(now, time.time())
                tx_wal = tx_dir / "journal.jsonl"
                stale_tx = False
                if tx_pending.is_symlink() or not tx_pending.is_file() or tx_wal.is_symlink():
                    if tx_pending.is_symlink() or not tx_pending.is_file():
                        errors.append(f"preserved non-regular install recovery bundle: {tx_pending}")
                else:
                    try:
                        st_tx = tx_pending.lstat()
                        tx_doc = json.loads(tx_pending.read_text(encoding="utf-8"))
                        if isinstance(tx_doc, dict) and tx_doc.get("tx_completed") is True:
                            sz_tx = st_tx.st_size + (tx_wal.lstat().st_size if tx_wal.is_file() else 0)
                            if not dry_run:
                                if tx_wal.is_file():
                                    tx_wal.unlink(missing_ok=True)
                                    wbconf.fsync_dir(tx_dir)
                                tx_pending.unlink(missing_ok=True)
                                wbconf.fsync_dir(tx_dir)
                            freed_bytes += sz_tx
                            actions.append({"kind": "abandoned-install-tx", "path": str(tx_pending), "bytes": sz_tx})
                        elif os.path.lexists(tx_wal):
                            stale_tx = False
                        elif (
                            not isinstance(tx_doc, dict)
                            or not str(tx_doc.get("tx_id") or "").strip()
                            or "ts" not in tx_doc
                            or ("snapshot" in tx_doc and not isinstance(tx_doc["snapshot"], dict))
                        ):
                            errors.append(f"preserved malformed install recovery bundle: {tx_pending}")
                        else:
                            tx_ts = float(tx_doc["ts"])
                            if tx_doc.get("rollback_incomplete") is True or tx_doc.get("install_in_progress") is True:
                                stale_tx = False
                            elif tx_ts > 0.0 and (check_now - tx_ts > 300.0):
                                stale_tx = True
                    except (OSError, UnicodeDecodeError, ValueError, TypeError) as exc:
                        errors.append(f"preserved unreadable or damaged install recovery bundle {tx_pending}: {exc}")
                if stale_tx:
                    sz_tx = st_tx.st_size
                    if not dry_run:
                        tx_pending.unlink(missing_ok=True)
                    freed_bytes += sz_tx
                    actions.append({"kind": "abandoned-install-tx", "path": str(tx_pending), "bytes": sz_tx})
        except OSError as exc:
            errors.append(f"install-tx cleanup failed: {exc}")
        finally:
            if lock_fd is not None:
                if locked_tx and fcntl is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass

    return {"freed_bytes": freed_bytes, "actions": actions, "errors": errors}


def record_last_run(summary: Dict[str, Any]) -> Path:
    marker = Path(wbconf.state_dir("wb-clean")) / "last_run.json"
    _write_preserving_mode(marker, json.dumps(summary, indent=2) + NL)
    return marker


def load_last_run() -> Optional[Dict[str, Any]]:
    marker = Path(wbconf.state_dir("wb-clean")) / "last_run.json"
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _sha256_regular_file(path):
 h=hashlib.sha256()
 try:
  st=path.lstat()
  if stat.S_ISLNK(st.st_mode)or not stat.S_ISREG(st.st_mode):return None
  with open(path,'rb')as f:
   while True:
    _a=f.read(1024*1024)
    if not _a:break
    h.update(_a)
  return h.hexdigest()
 except OSError:return None


def resolve_primary_repo_root(wt_path:str|Path)->Optional[Path]:
 wp=Path(wt_path);_d=wbconf.scrub_git_context_env()
 try:
  r=subprocess.run(['git','-C',str(wp),'worktree','list','--porcelain'],capture_output=True,text=True,env=_d,timeout=10)
  if r.returncode==0:
   _a=False;_f=None;_b=False
   for ln in r.stdout.splitlines()+['']:
    if not ln.strip():
     if _f is not None:
      if not _a:
       _a=True
       if _b:return None
       if(_f/'.git').is_dir():
        return Path(os.path.realpath(_f))
      elif not _b and(_f/'.git').is_dir():return Path(os.path.realpath(_f))
     _f=None;_b=False;continue
    if ln.startswith('worktree '):_f=Path(ln[len('worktree '):].strip())
    elif ln.strip()=='bare':_b=True
   return None
 except(OSError,subprocess.SubprocessError):pass
 _c=wbconf.git_common_dir(wp)
 if _c and os.path.basename(_c)=='.git':
  _e=Path(os.path.realpath(os.path.dirname(_c)))
  if(_e/'.git').is_dir():
   return _e
 return None


def inspect_unique_dist_artifacts(wt_path:str|Path,primary_repo:Optional[str|Path]=None,_mountinfo_text:Optional[str]=None)->Dict[str,Any]:
 eff_mi=_preload_mountinfo(_mountinfo_text);wp=Path(os.path.realpath(os.path.expanduser(str(wt_path))));primary=Path(os.path.realpath(os.path.expanduser(str(primary_repo))))if primary_repo else resolve_primary_repo_root(wp)
 if primary is not None and os.path.realpath(primary)==os.path.realpath(wp):primary=None
 wt_real_top=os.path.realpath(wp);wt_gd_top=_resolve_worktree_gitdir_real(wt_real_top)
 if primary is not None and _check_bind_mount_alias(os.path.realpath(primary),[wt_real_top,wt_gd_top],mountinfo_text=eff_mi):primary=None
 unique=[];unsafe=[]
 for nmp in _find_nested_mountpoints(wt_real_top,eff_mi):unsafe.append(f'nested mountpoint inside worktree ({nmp})')
 for sub_name in('dist','release'):
  sub=wp/sub_name
  try:st_sub=sub.lstat()
  except FileNotFoundError:continue
  except OSError as exc:unsafe.append(f'cannot stat {sub}: {exc}');continue
  if stat.S_ISLNK(st_sub.st_mode):unsafe.append(f'{sub_name} is a symlink ({sub})');continue
  if stat.S_ISREG(st_sub.st_mode):unsafe.append(f'{sub_name} is a file rather than directory ({sub})');continue
  if not stat.S_ISDIR(st_sub.st_mode):unsafe.append(f'{sub_name} is a special file ({sub})');continue
  def _on_walk_err(exc:OSError)->None:
   unsafe.append(f'unreadable directory inside {sub_name}/: {exc}')
  primary_real=os.path.realpath(primary)if primary is not None else '';wt_real=os.path.realpath(wp)
  for root,dirs,files in os.walk(sub,followlinks=False,onerror=_on_walk_err):
   root_p=Path(root);kept_dirs=[]
   for d in sorted(dirs):
    dp=root_p/d
    try:dst=dp.lstat()
    except OSError as exc:unsafe.append(f'cannot stat {dp}: {exc}');continue
    if stat.S_ISLNK(dst.st_mode):unsafe.append(f'symlink directory inside {sub_name}/: {dp.relative_to(wp).as_posix()}');continue
    if not stat.S_ISDIR(dst.st_mode):unsafe.append(f'special entry inside {sub_name}/: {dp.relative_to(wp).as_posix()}');continue
    kept_dirs.append(d)
   dirs[:]=kept_dirs
   for fn in sorted(files):
    fp=root_p/fn;rel=fp.relative_to(wp).as_posix()
    try:fst=fp.lstat()
    except OSError as exc:unsafe.append(f'cannot stat {rel}: {exc}');continue
    if stat.S_ISLNK(fst.st_mode):unsafe.append(f'symlink file inside {sub_name}/: {rel}');continue
    if not stat.S_ISREG(fst.st_mode):unsafe.append(f'non-regular file inside {sub_name}/: {rel}');continue
    wt_sha=_sha256_regular_file(fp)
    if not wt_sha:unsafe.append(f'unreadable file inside {sub_name}/: {rel}');continue
    wt_exec=bool(fst.st_mode&73);p_sha=None;p_exec=False;p_exists=False
    if primary is not None:
     cur_p=primary;has_sym_comp=False
     for comp in rel.split('/'):
      cur_p=cur_p/comp
      if cur_p.is_symlink():has_sym_comp=True;break
     pf=primary/rel
     if not has_sym_comp and pf.exists():
      pf_real=os.path.realpath(pf);inside_primary=pf_real==primary_real or pf_real.startswith(primary_real+os.sep);inside_removed_wt=pf_real==wt_real or pf_real.startswith(wt_real+os.sep)
      if inside_primary and(not inside_removed_wt)and pf.is_file()and(not pf.is_symlink()):
       pf_st=pf.lstat();pf_bm=_check_bind_mount_alias(os.path.realpath(pf.parent),[wt_real,wt_gd_top],mountinfo_text=eff_mi)
       if not os.path.samestat(pf_st,fst)and(not pf_bm):p_exists=True;p_sha=_sha256_regular_file(pf);p_exec=bool(pf_st.st_mode&73)
    if p_sha!=wt_sha or(p_exists and p_exec!=wt_exec):reason='missing-in-primary' if not p_exists else 'sha256-differs' if p_sha!=wt_sha else 'exec-mode-differs';unique.append({'rel_path':rel,'src_path':str(fp),'sha256':wt_sha,'is_exec':wt_exec,'bytes':fst.st_size,'reason':reason})
 return{'ok':len(unique)==0 and len(unsafe)==0,'unique':unique,'unsafe':unsafe,'primary_repo':str(primary)if primary else ''}


def _resolve_projected_realpath(raw_dest):
 _e=Path(os.path.abspath(str(raw_dest)));_a=False;cur=_e;_f=[]
 while not cur.exists()and(not cur.is_symlink()):
  if cur.parent==cur:break
  _f.append(cur.name);cur=cur.parent
 _d=cur
 while True:
  if _d.is_symlink():_a=True;break
  if _d.parent==_d:break
  _d=_d.parent
 _b=os.path.realpath(cur)
 if _f:_c=os.path.join(_b,*reversed(_f))
 else:_c=_b
 return(os.path.normpath(_c),_a)


def _resolve_worktree_gitdir_real(wt_path):
 _a=Path(wt_path)/'.git'
 try:
  if _a.is_file()and(not _a.is_symlink()):
   _b=_a.read_text(encoding='utf-8',errors='replace').splitlines()[0].strip()
   if _b.startswith('gitdir:'):raw=_b[len('gitdir:'):].strip();_c=raw if os.path.isabs(raw)else os.path.join(str(wt_path),raw);return os.path.realpath(_c)
 except(OSError,IndexError):pass
 return ''


def _unescape_mountinfo_path(raw_s):
 return re.sub('\\\\([0-7]{3})',lambda m:chr(int(m.group(1),8)),raw_s)

def _preload_mountinfo(mountinfo_text=None):
 if mountinfo_text is not None:return mountinfo_text
 try:return open('/proc/self/mountinfo',encoding='utf-8',errors='replace').read()
 except OSError:return None

def _find_nested_mountpoints(root_real:str,mountinfo_text:Optional[str])->List[str]:
 import sys as _sys
 is_lx=_sys.platform.startswith('linux')
 if mountinfo_text is None:return([f'<unreadable /proc/self/mountinfo under {root_real}>']if is_lx else[])
 hits=[];seen_mp=set();pref=root_real.rstrip('/')+'/'
 for ln in mountinfo_text.splitlines():
  ps=ln.split()
  if len(ps)>=5:
   mp=os.path.normpath(_unescape_mountinfo_path(ps[4]))
   if(mp==root_real or mp.startswith(pref))and mp not in seen_mp:seen_mp.add(mp);hits.append(mp)
 if not seen_mp and is_lx and not any(len(ln.split())>=5 for ln in mountinfo_text.splitlines()):return[f'<malformed /proc/self/mountinfo under {root_real}>']
 return hits

def _check_bind_mount_alias(dest_real:str,forbidden_roots:List[str],mountinfo_text:Optional[str]=None) ->Optional[str]:
 import sys as _sys
 _b=mountinfo_text;_a=_sys.platform.startswith('linux')
 if _b is None:
  if not _a and not os.path.isfile('/proc/self/mountinfo'):return None
  try:_b=open('/proc/self/mountinfo',encoding='utf-8',errors='replace').read()
  except OSError:return 'cannot verify mount topology (/proc/self/mountinfo unreadable)' if _a else None
 mounts:List[Tuple[str,str,str]]=[]
 for ln in _b.splitlines():
  _c=ln.split()
  if len(_c)>=5:mounts.append((_c[2],os.path.normpath(_unescape_mountinfo_path(_c[3])),os.path.normpath(_unescape_mountinfo_path(_c[4]))))
 if not mounts:return 'cannot verify mount topology (/proc/self/mountinfo empty or malformed)' if _a else None
 def _fs_loc(abs_p:str)->Optional[Tuple[str,str]]:
  np=os.path.normpath(abs_p);best:Optional[Tuple[int,str,str,str]]=None
  for dev,mroot,mp in mounts:
   if np==mp or mp=='/' or np.startswith(mp+'/'):
    if best is None or len(mp)>best[0]:best=(len(mp),dev,mroot,mp)
  if best is None:return None
  _,dev,mroot,mp=best;rel='' if np==mp else(np[1:]if mp=='/' else np[len(mp)+1:])
  return dev,(os.path.normpath(os.path.join(mroot,rel))if rel else mroot)
 _d=[(fr,_fs_loc(fr))for fr in forbidden_roots if fr]
 _e=_fs_loc(dest_real)
 for fr,fl in _d:
  if _e is not None and fl is not None and _e[0]==fl[0]:
   fp=fl[1].rstrip('/');dp=_e[1]
   if dp==fl[1]or dp.startswith(fp+'/'):return f"--preserve-dist target aliases worktree/gitdir via bind mount ({dest_real} -> {fr})"
  for dev,mroot,mp in mounts:
   if fl is not None and dev==fl[0]and(mp==dest_real or mp.startswith(dest_real.rstrip('/')+'/')):
    fp=fl[1].rstrip('/')
    if mroot==fl[1]or mroot.startswith(fp+'/'):return f"--preserve-dist submount {mp} aliases worktree/gitdir via bind mount ({fr})"
 return None

def preserve_dist_artifacts(wt_path:str|Path,inspection:Dict[str,Any],preserve_dir:str|Path,dry_run:bool=False,_mountinfo_text:Optional[str]=None)->Tuple[bool,List[str],List[str]]:
 wt_real=os.path.realpath(os.path.expanduser(str(wt_path)));wt_gitdir_real=_resolve_worktree_gitdir_real(wt_real);_g=Path(os.path.expanduser(str(preserve_dir)));dest_real,_n=_resolve_projected_realpath(_g)
 if _n or _g.is_symlink():return(False,[],[f'--preserve-dist target or ancestor traverses a symlink: {preserve_dir}'])
 if dest_real==wt_real or dest_real.startswith(wt_real+os.sep):return(False,[],[f'--preserve-dist target resolves inside removed worktree ({dest_real} inside {wt_real})'])
 if wt_gitdir_real and(dest_real==wt_gitdir_real or dest_real.startswith(wt_gitdir_real+os.sep)):return(False,[],[f'--preserve-dist target resolves inside worktree administrative gitdir removed with worktree ({dest_real} inside {wt_gitdir_real})'])
 _j=_check_bind_mount_alias(dest_real,[wt_real,wt_gitdir_real],mountinfo_text=_mountinfo_text)
 if _j:return(False,[],[_j])
 _v=set()
 for _k in(wt_real,wt_gitdir_real):
  if _k and os.path.exists(_k):
   try:_o=os.lstat(_k);_v.add((_o.st_dev,_o.st_ino))
   except OSError:pass
 if os.path.exists(dest_real):
  try:
   _p=os.lstat(dest_real)
   if(_p.st_dev,_p.st_ino)in _v:
    return(False,[],[f'--preserve-dist target aliases worktree/gitdir inode: {dest_real}'])
  except OSError:pass
 if inspection.get('unsafe'):return(False,[],[f"unsafe entries in worktree dist/release: {'; '.join(inspection['unsafe'])}"])
 _u=list(inspection.get('unique')or[])
 if not _u:return(True,[],[])
 _w=[];_t=[]
 if not dry_run:
  try:Path(dest_real).mkdir(parents=True,exist_ok=True)
  except OSError as exc:return(False,[],[f'cannot create --preserve-dist directory {dest_real}: {exc}'])
  recheck_real=os.path.realpath(dest_real)
  if recheck_real!=dest_real or recheck_real==wt_real or recheck_real.startswith(wt_real+os.sep)or(wt_gitdir_real and(recheck_real==wt_gitdir_real or recheck_real.startswith(wt_gitdir_real+os.sep))):return(False,[],[f'--preserve-dist directory escaped expected realpath: {recheck_real}'])
 for _q in _u:
  rel=str(_q['rel_path']);src_p=Path(_q['src_path']);_a=str(_q['sha256']);dst_p=Path(dest_real)/rel;dst_proj,_h=_resolve_projected_realpath(dst_p)
  if _h:_t.append(f'--preserve-dist destination traverses a symlink: {dst_p}');continue
  if dst_proj==wt_real or dst_proj.startswith(wt_real+os.sep):_t.append(f'--preserve-dist artifact destination resolves inside removed worktree ({dst_proj} inside {wt_real})');continue
  if wt_gitdir_real and(dst_proj==wt_gitdir_real or dst_proj.startswith(wt_gitdir_real+os.sep)):_t.append(f'--preserve-dist artifact destination resolves inside removed worktree gitdir ({dst_proj} inside {wt_gitdir_real})');continue
  cur_sub=Path(dest_real);_i=False
  for _s in rel.split('/')[:-1]:
   cur_sub=cur_sub/_s
   if cur_sub.is_symlink():_t.append(f'refusing symlinked subdirectory inside --preserve-dist: {cur_sub}');_i=True;break
  if _i:continue
  try:
   _d=src_p.lstat()
   if stat.S_ISLNK(_d.st_mode)or not stat.S_ISREG(_d.st_mode):_t.append(f'refusing non-regular source artifact during copy: {src_p}');continue
   _b=_d.st_mode&511 or 420
  except OSError as exc:_t.append(f'cannot stat source artifact {src_p}: {exc}');continue
  if dst_p.exists()or dst_p.is_symlink():
   if dst_p.is_symlink()or not dst_p.is_file():_t.append(f'refusing conflicting non-regular target in --preserve-dist: {dst_p}');continue
   if os.path.samestat(dst_p.lstat(),_d):_t.append(f'refusing --preserve-dist target that aliases source file inode (hardlink or bind mount): {dst_p}');continue
   _e=_sha256_regular_file(dst_p)
   if _e!=_a:_t.append(f'refusing conflicting overwrite in --preserve-dist (SHA-256 differs): {dst_p}');continue
   if dst_p.lstat().st_mode&73!=_b&73:_t.append(f'refusing conflicting target with mismatched executable permissions in --preserve-dist: {dst_p}');continue
   _w.append(str(dst_p));continue
  if dry_run:_w.append(str(dst_p));continue
  try:
   dst_p.parent.mkdir(parents=True,exist_ok=True);_c=os.path.realpath(dst_p.parent)
   if not(_c==dest_real or _c.startswith(dest_real+os.sep)):_t.append(f'destination parent escaped --preserve-dist boundary: {dst_p.parent}');continue
   fd,_r=tempfile.mkstemp(dir=str(dst_p.parent),prefix=f'.{dst_p.name}.',suffix='.tmp');_l=Path(_r);h=hashlib.sha256()
   try:
    try:
     os.fchmod(fd,384)
     with open(src_p,'rb')as rf:
      while True:
       _m=rf.read(1024*1024)
       if not _m:break
       h.update(_m);wbconf.write_all_bytes(fd,_m)
     os.fchmod(fd,_b);os.fsync(fd)
    finally:os.close(fd)
    if h.hexdigest()!=_a:_t.append(f'source file changed during copy: {src_p}');continue
    try:os.link(_l,dst_p)
    except FileExistsError:
     if dst_p.is_symlink()or not dst_p.is_file()or _sha256_regular_file(dst_p)!=_a or(dst_p.lstat().st_mode&73!=_b&73):_t.append(f'refusing conflicting concurrent overwrite in --preserve-dist: {dst_p}');continue
     _w.append(str(dst_p));continue
   finally:
    if os.path.lexists(_l):_l.unlink(missing_ok=True)
   wbconf.fsync_dir(dst_p.parent);_f=_sha256_regular_file(dst_p)
   if _f!=_a or dst_p.lstat().st_mode&73!=_b&73:_t.append(f'copied SHA-256 or executable permission verification failed for {dst_p}');continue
   _w.append(str(dst_p))
  except OSError as exc:_t.append(f'failed preserving {rel} -> {dst_p}: {exc}')
 return(len(_t)==0,_w,_t)

def verify_preserved_dist_destination(wt_path:str|Path,inspection:Dict[str,Any],preserve_dir:str|Path,_mountinfo_text:Optional[str]=None)->List[str]:
 _p=_preload_mountinfo(_mountinfo_text);_b=os.path.realpath(os.path.expanduser(str(wt_path)));_a=_resolve_worktree_gitdir_real(_b);_e=Path(os.path.expanduser(str(preserve_dir)));dest_real,_h=_resolve_projected_realpath(_e)
 if _h or _e.is_symlink():return[f'--preserve-dist target or ancestor traverses a symlink: {preserve_dir}']
 if dest_real==_b or dest_real.startswith(_b+os.sep)or(_a and(dest_real==_a or dest_real.startswith(_a+os.sep))):return[f'--preserve-dist target resolves inside removed worktree or gitdir: {dest_real}']
 _f=_check_bind_mount_alias(dest_real,[_b,_a],mountinfo_text=_p)
 if _f:return[_f]
 _n=set()
 for _g in(_b,_a):
  if _g and os.path.exists(_g):
   try:_j=os.lstat(_g);_n.add((_j.st_dev,_j.st_ino))
   except OSError:pass
 try:
  _k=os.lstat(dest_real)
  if(_k.st_dev,_k.st_ino)in _n:
   return[f'--preserve-dist target aliases worktree/gitdir inode: {dest_real}']
 except OSError as exc:return[f'cannot stat --preserve-dist target {dest_real}: {exc}']
 _o=[]
 for _i in inspection.get('unique')or[]:
  rel=str(_i['rel_path']);_m=Path(_i['src_path']);_d=Path(dest_real)/rel;_c,_l=_resolve_projected_realpath(_d)
  if _l or _d.is_symlink()or(not _d.is_file()):_o.append(f'unpreserved or non-regular artifact: {rel}');continue
  if _c==_b or _c.startswith(_b+os.sep)or(_a and(_c==_a or _c.startswith(_a+os.sep))):_o.append(f'preserved artifact resolves inside worktree/gitdir: {rel}');continue
  pbm=_check_bind_mount_alias(os.path.realpath(_d.parent),[_b,_a],mountinfo_text=_p)
  if pbm:_o.append(pbm);continue
  try:
   pst=_d.lstat();sst=_m.lstat()
   if os.path.samestat(pst,sst):_o.append(f'preserved artifact aliases source inode: {rel}');continue
   if _sha256_regular_file(_d)!=_i['sha256']or bool(pst.st_mode&73)!=bool(_i.get('is_exec')):_o.append(f'preserved artifact SHA-256 or mode mismatch: {rel}')
  except OSError as exc:_o.append(f'cannot verify preserved artifact {rel}: {exc}')
 return _o


_SEG_SPLIT_RE = re.compile(r"(?:&&|\|\||[;&|\n])+")
_WRAPPER_PREFIX = (
    r"^\s*"
    r"(?:(?:env|nice|ionice|timeout|nohup|time|command|exec)\s+(?:-[A-Za-z0-9=]+(?:\s+\S+)?\s+|[0-9]+(?:\.[0-9]+)?[smhd]?\s+)*)*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|[^\s]+)\s+)*"
)
_SEG_CARGO_RE = re.compile(
    _WRAPPER_PREFIX + r"(?:\S*/)?cargo\s+(?:[+-]\S+\s+|--\S+(?:\s+\S+)?\s+)*(?:build|test|run|check|clippy|bench|install|doc|b|t|r|c)\b"
)
_SEG_BLENDER_RE = re.compile(
    _WRAPPER_PREFIX
    + r"(?:(?:\S*/)?factorio-run\s+(?:--[a-z-]+(?:\s+\S+)?\s+)*)?"
    + r"(?:\S*/)?blender\s+.*(?:-b|--background)\b"
)
_SEG_SKIP_RE = re.compile(r"^\s*(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*WB_SKIP_DISK_GUARD=1\b")


def _command_has_guarded_build(command: str) -> bool:
    for seg in _SEG_SPLIT_RE.split(command):
        if not seg.strip():
            continue
        if _SEG_SKIP_RE.search(seg):
            continue
        if _SEG_CARGO_RE.search(seg) or _SEG_BLENDER_RE.search(seg):
            return True
    return False


def disk_guard_reason(
    command: str,
    paths: Optional[Iterable[str | Path]] = None,
    min_free_gb: float = 10.0,
    max_used_pct: float = 95.0,
) -> Optional[str]:
    """Return a deny reason if command launches a heavy build/render while disk is critically low."""
    if not command or os.environ.get("WB_SKIP_DISK_GUARD") == "1":
        return None
    if not _command_has_guarded_build(command):
        return None
    try:
        min_free_gb = float(os.environ.get("WB_DISK_GUARD_MIN_FREE_GB") or min_free_gb)
    except ValueError:
        pass
    try:
        max_used_pct = float(os.environ.get("WB_DISK_GUARD_MAX_USED_PCT") or max_used_pct)
    except ValueError:
        pass

    check_paths: List[str] = [os.path.expanduser("~")]
    if paths:
        for p in paths:
            if p:
                check_paths.append(os.path.expanduser(str(p)))
    seen_devs: Set[int] = set()
    for target in check_paths:
        try:
            probe = target
            while probe and not os.path.exists(probe):
                parent = os.path.dirname(probe)
                if parent == probe:
                    break
                probe = parent
            dev = os.stat(probe or "/").st_dev
            if dev in seen_devs:
                continue
            seen_devs.add(dev)
            du = disk_usage_info(probe or "/")
        except OSError:
            continue
        free_gb = du["free_bytes"] / float(1024 ** 3)
        if free_gb < min_free_gb or du["used_pct"] >= max_used_pct:
            return (
                f"Disk critically low on {du['path']} ({format_bytes(du['free_bytes'])} free, {du['used_pct']:.1f}% used) - "
                "refusing heavy build/render before ENOSPC kills active agent sessions. "
                "Run `wb-clean --prune-worktrees` (or `cargo clean`) first, or bypass with WB_SKIP_DISK_GUARD=1."
            )
    return None
