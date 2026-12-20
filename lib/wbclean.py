"""Disk hygiene, Cargo debuginfo config, and safe cache/worktree cleanup for factorio-workbench.

Stdlib only, Python 3.9+. Used by `bin/wb-clean`, `bin/wb-status`, `hooks/wait-guard.py`, and `install.py`.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

import wbconf

NL = chr(10)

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
    # Handle bool BEFORE int because isinstance(True, int) and True == 1 in Python.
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
        return False, f"missing {cfg_path} (Rust dev/test builds default to full DWARF debuginfo)"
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
        return False, f"no slim [profile.dev] debug setting in {cfg_path}"

    # Conservative fallback for Python 3.9-3.10 without tomllib/tomli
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
    return False, f"no slim [profile.dev] debug setting in {cfg_path}"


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


def _write_preserving_mode(path: Path, text: str) -> None:
    mode: Optional[int] = None
    if path.exists():
        try:
            mode = path.lstat().st_mode & 0o7777
        except OSError:
            mode = None
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


def upsert_cargo_config(home_dir: Optional[Path | str] = None, dry: bool = False) -> Tuple[str, Path]:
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
    _write_preserving_mode(cfg_path, updated)
    return "updated", cfg_path


def remove_cargo_config_block(home_dir: Optional[Path | str] = None) -> bool:
    cfg_path = cargo_config_path(home_dir)
    if cfg_path.is_symlink() or not cfg_path.is_file():
        return False
    raw = cfg_path.read_text(encoding="utf-8", errors="replace")
    if CARGO_BLOCK_BEGIN not in raw or CARGO_BLOCK_END not in raw:
        return False
    cleaned = _strip_cargo_block(raw)
    if cleaned:
        _write_preserving_mode(cfg_path, cleaned)
    else:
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
        return True  # fail closed on unexpected git failure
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
                    return False  # fail closed on ambiguous symlinked lockfile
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
                # Preserve CACHEDIR.TAG, ALL Cargo lockfiles (root & nested), and their ancestor dirs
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
                # 1. Cargo 1.100+ layout: target/<profile>/build/<pkg>/<16hex>/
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

                # 2. Classic Cargo layout: target/<profile>/deps/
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

                # 3. Incremental compilation dirs: target/<profile>/incremental/<crate>-<hash>/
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
    # Only allow an ignored target/ directory if it is a verified Cargo cache directory (CACHEDIR.TAG)
    clean_rel = norm.rstrip("/")
    if clean_rel == "target" or clean_rel.endswith("/target"):
        return _has_valid_cachedir_tag(wt_path / clean_rel)
    return any(norm.startswith(pref) or f"/{pref}" in norm for pref in _DISPOSABLE_IGNORED_PREFIXES)


def git_worktree_merge_state(
    path: str | Path,
    require_remote: bool = False,
    check_ignored: bool = False,
) -> Tuple[bool, bool, str]:
    """Return (is_clean, is_merged, base_ref) for a git worktree."""
    p = Path(path)
    cmd = ["git", "-C", str(p), "status", "--porcelain", "--untracked-files=all"]
    if check_ignored:
        cmd.append("--ignored=matching")
    st = subprocess.run(cmd, capture_output=True, text=True)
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
    anc = subprocess.run(["git", "-C", str(p), "merge-base", "--is-ancestor", "HEAD", base], capture_output=True)
    return is_clean, anc.returncode == 0, base


def _git_head_and_branch(path: Path) -> Tuple[str, str]:
    hr = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True)
    br = subprocess.run(["git", "-C", str(path), "symbolic-ref", "-q", "HEAD"], capture_output=True, text=True)
    head = hr.stdout.strip() if hr.returncode == 0 else ""
    branch = br.stdout.strip() if br.returncode == 0 else ""
    return head, branch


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

        is_clean, is_merged, base = git_worktree_merge_state(
            path, require_remote=auto_mode, check_ignored=True
        )
        if not is_clean:
            skipped.append({"name": name, "path": str(path), "reason": "dirty/ignored-files"})
            continue
        if not is_merged:
            skipped.append({"name": name, "path": str(path), "reason": f"unmerged({base or 'no-base'})"})
            continue

        created_ms = w.get("createdAt") or ps.get("createdAt") or 0
        created_s = float(created_ms) / 1000.0 if created_ms else 0.0
        fresh_guard_sec = 7200.0 if auto_mode else 900.0
        if created_s > 0 and (now - created_s) < fresh_guard_sec:
            base_r = subprocess.run(["git", "-C", str(path), "rev-parse", base], capture_output=True, text=True)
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
            if dry_run:
                freed_bytes += size
                removed.append({"name": name, "path": str(path), "bytes": size, "dry_run": True})
                return

            # Recheck git identity, cleanliness, ignored files, ancestry AND Orca activity right before rm
            head1, branch1 = _git_head_and_branch(path)
            is_clean2, is_merged2, _ = git_worktree_merge_state(path, require_remote=auto_mode, check_ignored=True)
            if head1 != head0 or branch1 != branch0 or not is_clean2 or not is_merged2:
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
            try:
                r = subprocess.run(
                    [cli, "worktree", "rm", "--worktree", selector, "--delete-branch", "--json"],
                    capture_output=True, text=True, timeout=60,
                )
                if r.returncode == 0:
                    freed_bytes += size
                    removed.append({"name": name, "path": str(path), "bytes": size, "dry_run": False})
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
    dry_run: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Prune safe developer caches: uv cache, stale workbench log files in tmp_dir, and stale wt cards."""
    now = now if now is not None else time.time()
    h = Path(home_dir) if home_dir is not None else Path(os.path.expanduser("~"))
    freed_bytes = 0
    actions: List[Dict[str, Any]] = []
    errors: List[str] = []

    uv_bin = shutil.which("uv")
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
        except OSError as exc:
            errors.append(f"tmp scan failed {tdir}: {exc}")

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
