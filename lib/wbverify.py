"""Committed-tree regular-blob manifest verification and authoritative Git pre-push hook runtime.

Stdlib only, Python 3.9+. Used by `bin/wb-git-pre-push`, `bin/wb-verify`, `bin/wb-status`, and `install.py`.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:
    import fcntl
except ImportError:
    fcntl = None

import wbconf

NL = chr(10)
HOOK_MARKER = "# factorio-workbench-managed-pre-push-v1"
PASSTHROUGH_MARKER = "# factorio-workbench-managed-passthrough-v1"
ZERO_OID_RX = re.compile(r"^(?:0{40}|0{64})$")
SHA256_LINE_RX = re.compile(r"^([0-9a-fA-F]{64})(?: [ *]|\s+)(.+)$")
PROTECTED_REFS = ("refs/heads/main", "refs/heads/master", "main", "master")
PASSTHROUGH_CLIENT_HOOKS = (
    "applypatch-msg",
    "pre-applypatch",
    "post-applypatch",
    "pre-commit",
    "pre-merge-commit",
    "prepare-commit-msg",
    "commit-msg",
    "post-commit",
    "pre-rebase",
    "post-checkout",
    "post-merge",
    "pre-receive",
    "update",
    "post-receive",
    "post-update",
    "reference-transaction",
    "pre-auto-gc",
    "post-rewrite",
    "sendemail-validate",
    "post-index-change",
)


SIGNATURE_SIDECAR_SUFFIXES = (
    ".asc", ".sig", ".gpg", ".pgp", ".minisig", ".ots",
    ".pem", ".crt", ".cer", ".der", ".p7s", ".cms", ".pub", ".dsse", ".bundle",
)


def is_manifest_filename(basename: str) -> Optional[str]:
    blow = basename.lower()
    if blow.endswith(SIGNATURE_SIDECAR_SUFFIXES):
        return None
    if basename == "SHA256SUMS" or basename.startswith(("SHA256SUMS.", "SHA256SUMS-", "SHA256SUMS_")):
        return "sha256sums"
    if basename.endswith("glb_manifest.json") or basename == "ARCHIVE_MANIFEST.json":
        return "json_manifest"
    return None


def normalize_manifest_relpath(raw_rel: str) -> Optional[str]:
    if not isinstance(raw_rel, str):
        return None
    s = raw_rel.strip("\r\n")
    if not s or "\x00" in s or "\\" in s or s.startswith("/"):
        return None
    if re.match(r"^[A-Za-z]:", s):
        return None
    while s.startswith("./"):
        s = s[2:]
    if not s or s.startswith("/"):
        return None
    segs = s.split("/")
    if any(seg in ("", ".", "..") for seg in segs):
        return None
    return "/".join(segs)


def _no_replace_env() -> Dict[str, str]:
    env = dict(os.environ)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def resolve_worktree_toplevel(repo: str, timeout: float = 5.0) -> Optional[str]:
    try:
        r = subprocess.run(
            ["git", "--no-replace-objects", "-C", repo, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, env=_no_replace_env(), timeout=timeout,
        )
        if r.returncode == 0 and r.stdout.strip():
            return os.path.realpath(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def resolve_commit_oid(repo: str, rev: str = "HEAD", timeout: float = 5.0) -> Optional[str]:
    clean_rev = (rev or "").strip()
    if not clean_rev or clean_rev.startswith("-"):
        return None
    try:
        r = subprocess.run(
            ["git", "--no-replace-objects", "-C", repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{clean_rev}^{{commit}}"],
            capture_output=True, text=True, env=_no_replace_env(), timeout=timeout,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def resolve_tree_oid(repo: str, rev: str = "HEAD", timeout: float = 10.0) -> Optional[str]:
    try:
        r = subprocess.run(
            ["git", "--no-replace-objects", "-C", repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}"],
            capture_output=True, text=True, env=_no_replace_env(), timeout=timeout,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def parse_ls_tree_rz(
    repo: str,
    rev: str,
    timeout: float = 20.0,
) -> Optional[Dict[str, Tuple[str, str, str]]]:
    """Parse `git --no-replace-objects ls-tree --full-tree -rz <rev>` into `{tree_path: (mode, obj_type, obj_oid)}` independent of cwd."""
    try:
        r = subprocess.run(
            ["git", "--no-replace-objects", "-C", repo, "ls-tree", "--full-tree", "-rz", rev],
            capture_output=True, text=False, env=_no_replace_env(), timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    entries: Dict[str, Tuple[str, str, str]] = {}
    raw = r.stdout or b""
    for rec in raw.split(b"\x00"):
        if not rec:
            continue
        tab_idx = rec.find(b"\t")
        if tab_idx <= 0:
            continue
        meta_b = rec[:tab_idx]
        path_b = rec[tab_idx + 1:]
        try:
            meta_parts = meta_b.decode("ascii", errors="strict").split(" ")
            tree_path = path_b.decode("utf-8", errors="surrogateescape")
        except UnicodeDecodeError:
            continue
        if len(meta_parts) != 3:
            continue
        mode, obj_type, obj_oid = meta_parts
        entries[tree_path] = (mode, obj_type, obj_oid)
    return entries


def _hash_blobs_streaming(
    repo: str,
    blob_oids: List[str],
    timeout: float = 20.0,
    deadline_mono: Optional[float] = None,
) -> Optional[Dict[str, str]]:
    """Request one OID at a time over `git cat-file --batch` (zero bidirectional pipe deadlock) with a hard watchdog."""
    unique_oids = list(dict.fromkeys(oid for oid in blob_oids if oid))
    if not unique_oids:
        return {}
    eff_deadline = time.perf_counter() + max(0.01, timeout)
    if deadline_mono is not None:
        eff_deadline = min(eff_deadline, deadline_mono)
    rem_init = eff_deadline - time.perf_counter()
    if rem_init <= 0.0:
        return None
    proc: Optional[subprocess.Popen] = None
    watchdog: Optional[threading.Timer] = None
    timed_out_flag = [False]
    try:
        proc = subprocess.Popen(
            ["git", "--no-replace-objects", "-C", repo, "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_no_replace_env(),
        )
        assert proc.stdin is not None and proc.stdout is not None

        def _kill_on_deadline() -> None:
            timed_out_flag[0] = True
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

        watchdog = threading.Timer(max(0.01, eff_deadline - time.perf_counter()), _kill_on_deadline)
        watchdog.daemon = True
        watchdog.start()

        digests: Dict[str, str] = {}
        for req_oid in unique_oids:
            if timed_out_flag[0] or time.perf_counter() >= eff_deadline:
                proc.kill()
                return None
            proc.stdin.write((req_oid + NL).encode("ascii"))
            proc.stdin.flush()

            header_b = proc.stdout.readline()
            if not header_b or timed_out_flag[0]:
                return None
            hparts = header_b.decode("ascii", errors="replace").strip().split()
            if len(hparts) < 3 or hparts[1] != "blob" or not hparts[2].isdigit():
                return None
            oid = hparts[0]
            rem = int(hparts[2])
            h = hashlib.sha256()
            while rem > 0:
                if timed_out_flag[0] or time.perf_counter() >= eff_deadline:
                    proc.kill()
                    return None
                chunk = proc.stdout.read(min(1024 * 1024, rem))
                if not chunk:
                    return None
                h.update(chunk)
                rem -= len(chunk)
            proc.stdout.read(1)
            digests[oid] = h.hexdigest()

        proc.stdin.close()
        proc.stdin = None
        rem_wait = max(0.01, eff_deadline - time.perf_counter())
        proc.wait(timeout=rem_wait)
        return digests if (not timed_out_flag[0] and proc.returncode == 0) else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if watchdog is not None:
            watchdog.cancel()
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                pass
def _rem_timeout(default_cap: float, deadline_mono: Optional[float]) -> Optional[float]:
    if deadline_mono is None:
        return default_cap
    rem = deadline_mono - time.perf_counter()
    if rem <= 0.0:
        return None
    return max(0.005, min(default_cap, rem))


def _read_blobs_batched(
    repo: str,
    blob_oids: List[str],
    timeout: float = 15.0,
) -> Optional[Dict[str, bytes]]:
    """Read multiple committed blobs in a single `git cat-file --batch` subprocess."""
    unique_oids = list(dict.fromkeys(oid for oid in blob_oids if oid))
    if not unique_oids:
        return {}
    stdin_payload = (NL.join(unique_oids) + NL).encode("ascii")
    try:
        r = subprocess.run(
            ["git", "--no-replace-objects", "-C", repo, "cat-file", "--batch"],
            input=stdin_payload,
            capture_output=True,
            text=False,
            env=_no_replace_env(),
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    buf = r.stdout or b""
    pos = 0
    n = len(buf)
    out: Dict[str, bytes] = {}
    for _ in unique_oids:
        nl_idx = buf.find(b"\n", pos)
        if nl_idx < 0:
            return None
        header = buf[pos:nl_idx].decode("ascii", errors="replace").strip()
        pos = nl_idx + 1
        hparts = header.split()
        if len(hparts) < 3 or hparts[1] != "blob" or not hparts[2].isdigit():
            return None
        oid = hparts[0]
        size = int(hparts[2])
        if pos + size > n:
            return None
        out[oid] = buf[pos:pos + size]
        pos += size
        if pos < n and buf[pos:pos + 1] == b"\n":
            pos += 1
    return out


def _check_regular_blob_entry(
    entries: Dict[str, Tuple[str, str, str]],
    target_path: str,
    context_label: str,
    errors: List[str],
) -> Optional[str]:
    entry = entries.get(target_path)
    if entry is None:
        errors.append(
            f"{context_label}: referenced asset '{target_path}' is missing from committed tree "
            "(gitignored/untracked or staged-only)"
        )
        return None
    mode, obj_type, obj_oid = entry
    if mode == "120000":
        errors.append(
            f"{context_label}: referenced asset '{target_path}' is a symlink (mode 120000); "
            "regular committed blob (100644/100755) required"
        )
        return None
    if mode == "160000" or obj_type == "commit":
        errors.append(
            f"{context_label}: referenced asset '{target_path}' is a gitlink/submodule (mode {mode}); "
            "regular committed blob (100644/100755) required"
        )
        return None
    if mode not in ("100644", "100755") or obj_type != "blob":
        errors.append(
            f"{context_label}: referenced asset '{target_path}' has unsupported git mode/type ({mode} {obj_type}); "
            "regular committed blob required"
        )
        return None
    return obj_oid


def _sha256_file(path: str) -> Optional[str]:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def verify_committed_tree_manifests(
    repo: str,
    rev: str = "HEAD",
    verify_hashes: bool = False,
    check_disk_hashes: bool = False,
    timeout: float = 20.0,
    deadline_mono: Optional[float] = None,
) -> Dict[str, Any]:
    """Verify all committed manifests and referenced assets in `<rev>` are regular committed blobs."""
    to_tree = _rem_timeout(min(10.0, timeout), deadline_mono)
    if to_tree is None:
        return {
            "ok": False, "timed_out": True, "transient_error": True,
            "tree_oid": "", "manifests_checked": 0, "assets_checked": 0,
            "hash_verified_assets": 0, "path_only_assets": 0,
            "errors": ["deadline expired before resolving tree OID"],
        }
    tree_oid = resolve_tree_oid(repo, rev, timeout=to_tree)
    if not tree_oid:
        return {
            "ok": False, "timed_out": (deadline_mono is not None and time.perf_counter() >= deadline_mono),
            "transient_error": True,
            "tree_oid": "", "manifests_checked": 0, "assets_checked": 0,
            "hash_verified_assets": 0, "path_only_assets": 0,
            "errors": [f"cannot resolve tree OID for {rev!r} in {repo}"],
        }
    to_ls = _rem_timeout(timeout, deadline_mono)
    if to_ls is None:
        return {
            "ok": False, "timed_out": True, "transient_error": True,
            "tree_oid": tree_oid, "manifests_checked": 0, "assets_checked": 0,
            "hash_verified_assets": 0, "path_only_assets": 0,
            "errors": ["deadline expired before git ls-tree"],
        }
    entries = parse_ls_tree_rz(repo, tree_oid, timeout=to_ls)
    if entries is None:
        return {
            "ok": False, "timed_out": (deadline_mono is not None and time.perf_counter() >= deadline_mono),
            "transient_error": True,
            "tree_oid": tree_oid, "manifests_checked": 0, "assets_checked": 0,
            "hash_verified_assets": 0, "path_only_assets": 0,
            "errors": [f"git ls-tree --full-tree -rz {tree_oid} failed in {repo}"],
        }

    disk_root = repo
    if check_disk_hashes:
        to_top = _rem_timeout(min(5.0, timeout), deadline_mono)
        if to_top is None:
            return {
                "ok": False, "timed_out": True, "transient_error": True,
                "tree_oid": tree_oid, "manifests_checked": 0, "assets_checked": 0,
                "hash_verified_assets": 0, "path_only_assets": 0,
                "errors": ["deadline expired before resolving worktree toplevel"],
            }
        disk_root = resolve_worktree_toplevel(repo, timeout=to_top) or repo

    errors: List[str] = []
    manifests_checked = 0
    assets_checked = 0
    hash_verified_assets = 0
    path_only_assets = 0

    manifest_candidates: List[Tuple[str, str, str, str, str]] = []
    manifest_oids_to_read: List[str] = []
    for tree_path, (mode, obj_type, manifest_oid) in sorted(entries.items()):
        base = posixpath.basename(tree_path)
        mkind = is_manifest_filename(base)
        if mkind is None:
            continue
        manifests_checked += 1
        if mode == "120000":
            errors.append(f"manifest '{tree_path}' is a symlink (mode 120000); regular committed blob required")
            continue
        if mode == "160000" or obj_type == "commit":
            errors.append(f"manifest '{tree_path}' is a gitlink/submodule (mode {mode}); regular committed blob required")
            continue
        if mode not in ("100644", "100755") or obj_type != "blob":
            errors.append(f"manifest '{tree_path}' has unsupported mode/type ({mode} {obj_type})")
            continue
        manifest_candidates.append((tree_path, base, mkind, manifest_oid, posixpath.dirname(tree_path)))
        manifest_oids_to_read.append(manifest_oid)

    manifest_blobs: Dict[str, bytes] = {}
    if manifest_oids_to_read:
        to_mb = _rem_timeout(min(15.0, timeout), deadline_mono)
        if to_mb is None:
            return {
                "ok": False, "timed_out": True, "transient_error": True,
                "tree_oid": tree_oid, "manifests_checked": manifests_checked, "assets_checked": 0,
                "hash_verified_assets": 0, "path_only_assets": 0,
                "errors": ["deadline expired before reading manifest blobs"],
            }
        read_res = _read_blobs_batched(repo, manifest_oids_to_read, timeout=to_mb)
        if read_res is None:
            return {
                "ok": False, "timed_out": (deadline_mono is not None and time.perf_counter() >= deadline_mono),
                "transient_error": True,
                "tree_oid": tree_oid, "manifests_checked": manifests_checked, "assets_checked": 0,
                "hash_verified_assets": 0, "path_only_assets": 0,
                "errors": [f"git cat-file --batch failed reading manifest blobs in {repo}"],
            }
        manifest_blobs = read_res

    pending_hash_checks: List[Tuple[str, str, str, str]] = []

    for tree_path, base, mkind, manifest_oid, manifest_dir in manifest_candidates:
        if deadline_mono is not None and time.perf_counter() >= deadline_mono:
            return {
                "ok": False, "timed_out": True, "transient_error": True,
                "tree_oid": tree_oid, "manifests_checked": manifests_checked, "assets_checked": assets_checked,
                "hash_verified_assets": hash_verified_assets, "path_only_assets": path_only_assets,
                "errors": ["deadline expired while parsing manifests"],
            }
        raw_bytes = manifest_blobs.get(manifest_oid)
        if raw_bytes is None:
            errors.append(f"cannot read committed manifest '{tree_path}' ({manifest_oid[:12]})")
            continue
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            errors.append(f"manifest '{tree_path}' is not valid UTF-8: {exc}")
            continue

        if mkind == "sha256sums":
            for lineno, raw_line in enumerate(text.splitlines(), 1):
                line = raw_line.rstrip("\r")
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                m = SHA256_LINE_RX.match(line)
                if not m:
                    errors.append(f"{tree_path}:{lineno}: malformed SHA256SUMS line: {line[:120]!r}")
                    continue
                expected_hex = m.group(1).lower()
                clean_rel = normalize_manifest_relpath(m.group(2))
                if not clean_rel:
                    errors.append(f"{tree_path}:{lineno}: invalid or traversal asset path: {m.group(2)[:120]!r}")
                    continue
                target_path = f"{manifest_dir}/{clean_rel}" if manifest_dir else clean_rel
                assets_checked += 1
                ctx_lbl = f"{tree_path}:{lineno}"
                blob_oid = _check_regular_blob_entry(entries, target_path, ctx_lbl, errors)
                if blob_oid:
                    if verify_hashes or check_disk_hashes:
                        pending_hash_checks.append((ctx_lbl, target_path, blob_oid, expected_hex))
                    else:
                        path_only_assets += 1

        elif mkind == "json_manifest":
            try:
                doc = json.loads(text)
            except ValueError as exc:
                errors.append(f"{tree_path}: invalid JSON: {exc}")
                continue
            if not isinstance(doc, dict):
                errors.append(f"{tree_path}: expected top-level JSON object")
                continue
            has_list_key = False
            raw_items: List[Tuple[str, Any]] = []
            for key_name in ("files", "assets"):
                if key_name in doc:
                    val = doc[key_name]
                    if not isinstance(val, list):
                        errors.append(f"{tree_path}: '{key_name}' must be a JSON array")
                        has_list_key = True
                        continue
                    has_list_key = True
                    for idx, item in enumerate(val):
                        raw_items.append((f"{key_name}[{idx}]", item))
            if not has_list_key:
                errors.append(f"{tree_path}: JSON manifest must contain 'files' or 'assets' list")
                continue

            is_archive_manifest = (base == "ARCHIVE_MANIFEST.json")
            if is_archive_manifest:
                if not isinstance(doc.get("assets"), list) or len(doc["assets"]) == 0:
                    errors.append(f"{tree_path}: ARCHIVE_MANIFEST.json must contain a non-empty 'assets' array with sha256 digests")
                    continue
                raw_items = [(f"assets[{idx}]", item) for idx, item in enumerate(doc["assets"])]
                if "files" in doc and isinstance(doc["files"], list):
                    norm_files = [normalize_manifest_relpath(x) if isinstance(x, str) else None for x in doc["files"]]
                    norm_assets = [
                        normalize_manifest_relpath(a.get("path") if isinstance(a, dict) and isinstance(a.get("path"), str) else "")
                        for a in doc["assets"]
                    ]
                    if any(nf is None for nf in norm_files) or norm_files != norm_assets:
                        errors.append(f"{tree_path}: ARCHIVE_MANIFEST.json 'files' list does not match 'assets' paths")
                        continue

            for slot_label, item in raw_items:
                expected_sha: Optional[str] = None
                has_sha_field = False
                if isinstance(item, str):
                    if is_archive_manifest:
                        errors.append(f"{tree_path} ({slot_label}): ARCHIVE_MANIFEST.json entry must be an object with sha256")
                        continue
                    raw_rel = item
                elif isinstance(item, dict):
                    raw_rel = item.get("path") if "path" in item else (item.get("file") if "file" in item else item.get("rel_path"))
                    if "sha256" in item:
                        has_sha_field = True
                        raw_sha = item["sha256"]
                        if isinstance(raw_sha, str) and re.fullmatch(r"[0-9a-fA-F]{64}", raw_sha):
                            expected_sha = raw_sha.lower()
                        else:
                            errors.append(
                                f"{tree_path} ({slot_label}): malformed sha256 value {raw_sha!r} (expected 64 hex chars)"
                            )
                            continue
                else:
                    errors.append(f"{tree_path} ({slot_label}): invalid asset entry {item!r}")
                    continue

                if is_archive_manifest and not has_sha_field:
                    errors.append(f"{tree_path} ({slot_label}): ARCHIVE_MANIFEST.json asset entry missing required sha256")
                    continue

                clean_rel = normalize_manifest_relpath(raw_rel) if isinstance(raw_rel, str) else None
                if not clean_rel:
                    errors.append(f"{tree_path} ({slot_label}): invalid or traversal asset path {raw_rel!r}")
                    continue
                target_path = f"{manifest_dir}/{clean_rel}" if manifest_dir else clean_rel
                if (
                    not is_archive_manifest
                    and manifest_dir
                    and target_path not in entries
                    and clean_rel.startswith(manifest_dir + "/")
                    and clean_rel in entries
                ):
                    target_path = clean_rel
                assets_checked += 1
                ctx_lbl = f"{tree_path} ({slot_label})"
                blob_oid = _check_regular_blob_entry(entries, target_path, ctx_lbl, errors)
                if blob_oid:
                    if expected_sha and (verify_hashes or check_disk_hashes):
                        pending_hash_checks.append((ctx_lbl, target_path, blob_oid, expected_sha))
                    else:
                        path_only_assets += 1

    asset_digests: Dict[str, str] = {}
    if pending_hash_checks and verify_hashes:
        to_ab = _rem_timeout(timeout, deadline_mono)
        if to_ab is None:
            return {
                "ok": False, "timed_out": True, "transient_error": True,
                "tree_oid": tree_oid, "manifests_checked": manifests_checked, "assets_checked": assets_checked,
                "hash_verified_assets": hash_verified_assets, "path_only_assets": path_only_assets,
                "errors": ["deadline expired before verifying committed asset blob hashes"],
            }
        streamed = _hash_blobs_streaming(
            repo,
            [b_oid for (_c, _t, b_oid, _e) in pending_hash_checks],
            timeout=to_ab,
            deadline_mono=deadline_mono,
        )
        if streamed is None:
            return {
                "ok": False, "timed_out": (deadline_mono is not None and time.perf_counter() >= deadline_mono),
                "transient_error": True,
                "tree_oid": tree_oid, "manifests_checked": manifests_checked, "assets_checked": assets_checked,
                "hash_verified_assets": hash_verified_assets, "path_only_assets": path_only_assets,
                "errors": [f"streaming git cat-file --batch failed hashing referenced asset blobs in {repo}"],
            }
        asset_digests = streamed

    for ctx_lbl, target_path, blob_oid, expected_hex in pending_hash_checks:
        if deadline_mono is not None and time.perf_counter() >= deadline_mono:
            return {
                "ok": False, "timed_out": True, "transient_error": True,
                "tree_oid": tree_oid, "manifests_checked": manifests_checked, "assets_checked": assets_checked,
                "hash_verified_assets": hash_verified_assets, "path_only_assets": path_only_assets,
                "errors": ["deadline expired while hashing asset files"],
            }
        verified_ok = True
        if verify_hashes:
            actual_hex = asset_digests.get(blob_oid)
            if actual_hex is None:
                errors.append(f"{ctx_lbl}: failed reading committed blob '{target_path}'")
                verified_ok = False
            elif actual_hex != expected_hex:
                errors.append(
                    f"{ctx_lbl}: committed blob SHA-256 mismatch for '{target_path}' "
                    f"(expected {expected_hex[:12]}..., got {actual_hex[:12]}...)"
                )
                verified_ok = False
        if check_disk_hashes:
            cur_disk = disk_root
            has_sym_comp = False
            for seg in target_path.split("/"):
                cur_disk = os.path.join(cur_disk, seg)
                if os.path.islink(cur_disk):
                    has_sym_comp = True
                    break
            disk_file = os.path.join(disk_root, *target_path.split("/"))
            if has_sym_comp or not os.path.isfile(disk_file):
                errors.append(f"{ctx_lbl}: working-tree file missing or traverses a symlink: '{target_path}'")
                verified_ok = False
            else:
                disk_hex = _sha256_file(disk_file)
                if disk_hex != expected_hex:
                    errors.append(
                        f"{ctx_lbl}: working-tree SHA-256 mismatch for '{target_path}' "
                        f"(expected {expected_hex[:12]}..., got {(disk_hex or 'unreadable')[:12]}...)"
                    )
                    verified_ok = False
        if verified_ok:
            hash_verified_assets += 1

    return {
        "ok": len(errors) == 0,
        "timed_out": False,
        "transient_error": False,
        "tree_oid": tree_oid,
        "manifests_checked": manifests_checked,
        "assets_checked": assets_checked,
        "hash_verified_assets": hash_verified_assets,
        "path_only_assets": path_only_assets,
        "errors": errors,
    }


def is_vault_common_dir(common_dir: str, cfg: Optional[Dict[str, Any]] = None) -> bool:
    """Establish vault push exemption strictly from trusted persistent config (NEVER caller `VAULT_DIR` env var)."""
    if isinstance(cfg, dict) and isinstance(cfg.get("vault_dir"), str) and cfg["vault_dir"].strip():
        vault_raw = cfg["vault_dir"]
    else:
        vault_raw = wbconf.trusted_vault_dir()
    vault_real = os.path.realpath(os.path.expanduser(str(vault_raw)))
    common_real = os.path.realpath(common_dir)
    if os.path.exists(os.path.join(vault_real, ".git")):
        top = resolve_worktree_toplevel(vault_real)
        if top and os.path.realpath(top) == vault_real:
            vault_common = wbconf.git_common_dir(vault_real)
            if vault_common:
                return common_real == os.path.realpath(vault_common)
    return False


def _is_ancestor(repo: str, anc_oid: str, desc_oid: str) -> bool:
    if anc_oid == desc_oid:
        return True
    try:
        r = subprocess.run(
            ["git", "--no-replace-objects", "-C", repo, "merge-base", "--is-ancestor", anc_oid, desc_oid],
            capture_output=True, env=_no_replace_env(), timeout=5.0,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _review_covers_outgoing_push(repo: str, marker: Dict[str, Any], local_oid: str, remote_oid: str) -> bool:
    """Require exact reviewed base == remote_oid (or EMPTY..local_oid on new protected refs) and target == local_oid."""
    base_oid = str(marker.get("base_oid") or "").strip()
    target_oid = str(marker.get("target_commit_oid") or "").strip()
    if not base_oid or not target_oid or base_oid == target_oid:
        return False
    if target_oid != local_oid:
        return False
    if ZERO_OID_RX.match(remote_oid):
        return bool(ZERO_OID_RX.match(base_oid))
    return base_oid == remote_oid


def evaluate_workbench_pre_push(
    repo: str,
    stdin_bytes: bytes,
    env: Optional[Dict[str, str]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[int, List[str]]:
    """Run workbench pre-push Check A (review freshness + range coverage) and Check B (committed regular-blob manifests)."""
    use_env = env if env is not None else os.environ
    loaded = cfg if cfg is not None else wbconf.load()

    protected_updates: List[Tuple[str, str, str]] = []
    for raw_rec in stdin_bytes.split(b"\n"):
        if raw_rec.endswith(b"\r"):
            raw_rec = raw_rec[:-1]
        if not raw_rec:
            continue
        parts = raw_rec.split(b" ")
        if len(parts) != 4 or any(not p for p in parts):
            return 1, [
                "[wb-pre-push] BLOCKED push: malformed pre-push stdin record (expected 4 ASCII-space-delimited fields)."
            ]
        _lref_b, loid_b, rref_b, roid_b = parts
        if (
            len(loid_b) not in (40, 64)
            or len(roid_b) != len(loid_b)
            or not re.fullmatch(rb"[0-9a-fA-F]+", loid_b)
            or not re.fullmatch(rb"[0-9a-fA-F]+", roid_b)
        ):
            return 1, [
                "[wb-pre-push] BLOCKED push: malformed commit OID in pre-push stdin record (expected matching 40- or 64-hex OIDs)."
            ]
        local_oid = loid_b.decode("ascii").lower()
        remote_oid = roid_b.decode("ascii").lower()
        remote_ref = rref_b.decode("utf-8", errors="surrogateescape")
        if ZERO_OID_RX.match(local_oid):
            continue
        if remote_ref in PROTECTED_REFS:
            protected_updates.append((local_oid, remote_ref, remote_oid))

    if not protected_updates:
        return 0, []

    common_dir = wbconf.git_common_dir(repo)
    if not common_dir:
        return 1, [
            f"[wb-pre-push] BLOCKED protected push in {repo}: failed to resolve git_common_dir (fail-closed)."
        ]
    if is_vault_common_dir(common_dir, cfg):
        return 0, []

    ttl_min = float(loaded.get("review_ttl_minutes") or 45.0)
    review_skip = str(use_env.get("REVIEW_SKIP") or "").strip()
    messages: List[str] = []
    errors: List[str] = []

    for local_oid, remote_ref, remote_oid in protected_updates:
        tree_oid = resolve_tree_oid(repo, local_oid)
        if not tree_oid:
            errors.append(f"[wb-pre-push] Cannot resolve tree OID for outgoing commit {local_oid[:12]} -> {remote_ref}.")
            continue

        if review_skip:
            messages.append(
                f"[wb-pre-push] REVIEW_SKIP={review_skip!r}: bypassing code-review check for {local_oid[:12]} -> {remote_ref} "
                "(committed asset manifest verification still enforced)."
            )
        else:
            sug_range = f"EMPTY..{local_oid[:12]}" if ZERO_OID_RX.match(remote_oid) else f"{remote_oid[:12]}..{local_oid[:12]}"
            marker = wbconf.load_authorizing_code_review(common_dir, tree_oid, ttl_minutes=ttl_min)
            if marker is None:
                errors.append(
                    f"[wb-pre-push] BLOCKED push of {local_oid[:12]} (tree {tree_oid[:12]}) -> {remote_ref}: "
                    f"no fresh authorizing `cross-review --kind code` marker found within {int(ttl_min)}m.\n"
                    f"  Run: cross-review --kind code --goal '...' --repo . --diff {sug_range}\n"
                    f"  (Or prefix trivial one-line/offline pushes with REVIEW_SKIP='<reason>'.)"
                )
            elif not _review_covers_outgoing_push(repo, marker, local_oid, remote_oid):
                errors.append(
                    f"[wb-pre-push] BLOCKED push of {local_oid[:12]} -> {remote_ref}: "
                    f"recorded review base {str(marker.get('base_oid', ''))[:12]} does not cover remote tip {remote_oid[:12]}.\n"
                    f"  Re-run against the full outgoing range: cross-review --kind code --goal '...' --repo . --diff {sug_range}"
                )

        mres = verify_committed_tree_manifests(repo, rev=local_oid, verify_hashes=True, check_disk_hashes=False)
        if not mres["ok"]:
            errors.append(
                f"[wb-pre-push] BLOCKED push of {local_oid[:12]} -> {remote_ref}: "
                "committed-tree asset manifest integrity failed (NEVER bypassed by REVIEW_SKIP):"
            )
            for err in mres["errors"]:
                errors.append(f"  - {err}")

    if errors:
        return 1, messages + errors
    return 0, messages


NON_PASSTHROUGH_SPECIAL_HOOKS = ("push-to-checkout", "proc-receive", "fsmonitor-watchman")


def _reject_control_chars_in_hook_spec(val: str, field_name: str) -> None:
    if any(ch in val for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"refused CR/LF/NUL control character in {field_name}")


def _parse_local_git_config_hooks_path(config_file: str) -> Tuple[Optional[str], bool]:
    """Pure-Python `<common_dir>/config` reader returning `(local_hooks_path_or_None, needs_effective_git_lookup)`."""
    if not os.path.isfile(config_file):
        return None, False
    sec = ""
    needs_lookup = False
    found: Optional[str] = None
    try:
        with open(config_file, encoding="utf-8", errors="replace") as f:
            for raw_ln in f:
                s = raw_ln.strip()
                if not s or s.startswith(("#", ";")):
                    continue
                if s.startswith("[") and "]" in s:
                    sec = s[1:s.index("]")].strip().lower()
                    if sec == "include" or sec.startswith("includeif ") or sec.startswith('includeif"'):
                        needs_lookup = True
                    continue
                if "=" in s:
                    k, v = s.split("=", 1)
                    kl = k.strip().lower()
                    val = v.strip()
                    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                        val = val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
                    if sec == "core" and kl == "hookspath":
                        found = val
                    elif sec == "extensions" and kl == "worktreeconfig" and val.lower() in ("true", "1", "yes", "on"):
                        needs_lookup = True
    except OSError:
        return None, True
    return found, needs_lookup


def inspect_repo_local_hooks_fast(
    repo: str | Path,
    common_dir: Optional[str] = None,
    timeout: float = 0.25,
) -> Dict[str, Any]:
    """Zero-subprocess inspection of repo-local `core.hooksPath` ungated dirs and shadowed special hooks."""
    rp = os.path.abspath(os.path.expanduser(str(repo)))
    cd = common_dir or wbconf.git_common_dir(rp)
    if not cd:
        return {"indeterminate": False, "ungated_hooks_dir": "", "shadowed_special_hooks": []}
    cd_real = os.path.realpath(cd)
    local_hooks_dir = Path(cd_real) / "hooks"
    raw_hp, needs_lookup = _parse_local_git_config_hooks_path(os.path.join(cd_real, "config"))
    if needs_lookup:
        if timeout <= 0:
            return {"indeterminate": True, "ungated_hooks_dir": "", "shadowed_special_hooks": []}
        clean_env = {k: v for k, v in _no_replace_env().items() if k not in wbconf._GIT_CONTEXT_ENV_KEYS}
        try:
            r = subprocess.run(
                ["git", "-C", rp, "config", "--includes", "--path", "--get", "core.hooksPath"],
                capture_output=True, text=True, env=clean_env, timeout=timeout,
            )
            raw_hp = r.stdout.strip() if (r.returncode == 0 and r.stdout.strip()) else None
        except subprocess.TimeoutExpired:
            return {"indeterminate": True, "ungated_hooks_dir": "", "shadowed_special_hooks": []}
        except (OSError, subprocess.SubprocessError):
            pass

    if raw_hp:
        cand = Path(os.path.expanduser(raw_hp))
        if not cand.is_absolute():
            cand = Path(rp) / cand
        ungated = "" if _is_active_managed_pre_push(cand / "pre-push") else str(cand)
        shadowed: List[str] = []
        if os.path.realpath(cand) != os.path.realpath(local_hooks_dir):
            for hname in NON_PASSTHROUGH_SPECIAL_HOOKS:
                hp = local_hooks_dir / hname
                if hp.is_file() and os.access(hp, os.X_OK):
                    shadowed.append(hname)
        return {"indeterminate": False, "ungated_hooks_dir": ungated, "shadowed_special_hooks": shadowed}

    shadowed = []
    for hname in NON_PASSTHROUGH_SPECIAL_HOOKS:
        hp = local_hooks_dir / hname
        if hp.is_file() and os.access(hp, os.X_OK):
            shadowed.append(hname)
    return {"indeterminate": False, "ungated_hooks_dir": "", "shadowed_special_hooks": shadowed}


def find_shadowed_special_local_hooks(repo: str | Path) -> List[str]:
    """Detect executable repo-local `<common>/hooks/{push-to-checkout,proc-receive}` shadowed by global `core.hooksPath`."""
    return list(inspect_repo_local_hooks_fast(repo).get("shadowed_special_hooks") or [])


_HOOKS_DIR_LOCKS_GUARD = threading.Lock()
_HOOKS_DIR_PROCESS_LOCKS: Dict[str, threading.RLock] = {}
_HOOKS_DIR_LOCAL = threading.local()


@contextlib.contextmanager
def _hold_hooks_dir_lock(hooks_dir: Path):
    """Serialize snapshot, backup slot selection, no-replace backup creation, publication, and rollback per canonical `hooks_dir`."""
    real_hd = os.path.realpath(str(hooks_dir))
    with _HOOKS_DIR_LOCKS_GUARD:
        rlock = _HOOKS_DIR_PROCESS_LOCKS.get(real_hd)
        if rlock is None:
            rlock = threading.RLock()
            _HOOKS_DIR_PROCESS_LOCKS[real_hd] = rlock
    held_depths: Dict[str, int] = getattr(_HOOKS_DIR_LOCAL, "depths", None)
    if held_depths is None:
        held_depths = {}
        _HOOKS_DIR_LOCAL.depths = held_depths

    with rlock:
        depth = held_depths.get(real_hd, 0)
        if depth > 0:
            held_depths[real_hd] = depth + 1
            try:
                yield
            finally:
                held_depths[real_hd] = depth
            return

        locks_root = Path(wbconf.state_dir("git-hooks")) / "dir-locks"
        locks_root.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(real_hd.encode("utf-8", errors="surrogateescape")).hexdigest()[:32]
        lock_file = locks_root / f"{digest}.lock"
        fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        held_depths[real_hd] = 1
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            held_depths.pop(real_hd, None)
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass


def _create_backup_noreplace(
    src_name: str,
    dst_name: str,
    dir_fd: Optional[int] = None,
    hooks_dir: Optional[Path] = None,
) -> None:
    """Create `dst_name` backup from `src_name` with strict kernel no-replace (`EEXIST`) semantics."""
    try:
        if dir_fd is not None:
            os.link(src_name, dst_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
        else:
            assert hooks_dir is not None
            os.link(str(hooks_dir / src_name), str(hooks_dir / dst_name), follow_symlinks=False)
        return
    except FileExistsError:
        raise
    except OSError:
        import ctypes as _ctypes
        import platform as _platform
        if _platform.system() == "Linux":
            mach = _platform.machine()
            sys_nr = 316 if mach in ("x86_64", "amd64") else (276 if mach in ("aarch64", "arm64") else 0)
            if sys_nr:
                libc = _ctypes.CDLL(None, use_errno=True)
                _ctypes.set_errno(0)
                dfd = _ctypes.c_int(dir_fd if dir_fd is not None else -100)
                s_arg = src_name if dir_fd is not None else str(hooks_dir / src_name)
                d_arg = dst_name if dir_fd is not None else str(hooks_dir / dst_name)
                rc = libc.syscall(
                    _ctypes.c_long(sys_nr),
                    dfd,
                    _ctypes.c_char_p(os.fsencode(s_arg)),
                    dfd,
                    _ctypes.c_char_p(os.fsencode(d_arg)),
                    _ctypes.c_uint(1),
                )
                if rc == 0:
                    return
                err_no = _ctypes.get_errno() or 17
                raise OSError(err_no, os.strerror(err_no))
        raise


def _is_valid_chained_backup_name(name: str) -> bool:
    if name == "pre-push.wb-chained":
        return True
    if name.startswith("pre-push.wb-chained."):
        suf = name[len("pre-push.wb-chained."):]
        return bool(suf.isdigit() and not suf.startswith("0") and int(suf) >= 2)
    return False


_REPO_HOOKS_RLOCK = threading.RLock()
_REPO_HOOKS_LOCAL = threading.local()


def _repo_hooks_registry_path() -> Path:
    return Path(wbconf.state_dir("git-hooks")) / "repo-installs.json"


@contextlib.contextmanager
def _hold_repo_hooks_lock():
    """Re-entrant global repo-hooks registry lock; ALWAYS acquired BEFORE `_hold_hooks_dir_lock()` across repo operations."""
    with _REPO_HOOKS_RLOCK:
        depth = int(getattr(_REPO_HOOKS_LOCAL, "depth", 0) or 0)
        if depth > 0:
            _REPO_HOOKS_LOCAL.depth = depth + 1
            try:
                yield
            finally:
                _REPO_HOOKS_LOCAL.depth = depth
            return
        lock_path = Path(wbconf.state_dir("git-hooks")) / ".repo-installs.lock"
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        _REPO_HOOKS_LOCAL.depth = 1
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            _REPO_HOOKS_LOCAL.depth = 0
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)


def _canonical_repo_and_git_dir(repo_or_git_dir: str | Path) -> Tuple[str, str]:
    raw_p = os.path.realpath(str(repo_or_git_dir))
    common = wbconf.git_common_dir(raw_p)
    if common:
        gd_real = os.path.realpath(common)
        rp_real = os.path.dirname(gd_real) if os.path.basename(gd_real) == ".git" else gd_real
        return rp_real, gd_real
    if os.path.isfile(os.path.join(raw_p, "HEAD")) and os.path.isdir(os.path.join(raw_p, "objects")):
        rp_real = os.path.dirname(raw_p) if os.path.basename(raw_p) == ".git" else raw_p
        return rp_real, raw_p
    return raw_p, ""


def _load_repo_hooks_registry_strict(reg_p: Path) -> List[Dict[str, str]]:
    if reg_p.is_symlink():
        raise RuntimeError(f"refused symlinked tracked repo hook registry: {reg_p}")
    if not reg_p.exists():
        return []
    try:
        doc = json.loads(reg_p.read_text(encoding="utf-8"))
        if not isinstance(doc, list):
            raise ValueError("registry root must be a JSON list")
        entries: List[Dict[str, str]] = []
        for e in doc:
            if not isinstance(e, dict) or not isinstance(e.get("hooks_dir"), str) or not e["hooks_dir"]:
                raise ValueError("invalid registry entry")
            if not (isinstance(e.get("repo"), str) and e["repo"]) and not (isinstance(e.get("git_dir"), str) and e["git_dir"]):
                raise ValueError("registry entry missing repo/git_dir")
            item: Dict[str, str] = {
                "repo": str(e.get("repo") or e.get("git_dir")),
                "hooks_dir": str(e["hooks_dir"]),
            }
            if isinstance(e.get("git_dir"), str) and e["git_dir"]:
                item["git_dir"] = str(e["git_dir"])
            if isinstance(e.get("worktree_git_dir"), str) and e["worktree_git_dir"]:
                item["worktree_git_dir"] = str(e["worktree_git_dir"])
            if isinstance(e.get("chained_backup"), str) and e["chained_backup"]:
                item["chained_backup"] = str(e["chained_backup"])
            entries.append(item)
        return entries
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"corrupted or unreadable tracked repo hook registry {reg_p}: {exc}") from exc


def record_repo_hook_install(
    repo: str | Path,
    hooks_dir: Path,
    chained_backup: str = "none",
    worktree_git_dir: str = "",
) -> None:
    rec_cb = chained_backup if chained_backup else "none"
    wt_gd_real = os.path.realpath(worktree_git_dir) if worktree_git_dir else ""
    with _hold_repo_hooks_lock():
        reg_p = _repo_hooks_registry_path()
        entries = _load_repo_hooks_registry_strict(reg_p)
        rp_real, gd_real = _canonical_repo_and_git_dir(repo)
        hd_real = os.path.realpath(str(hooks_dir))
        eff_key = wt_gd_real or gd_real or rp_real
        updated = False
        for existing_e in entries:
            ex_key = existing_e.get("worktree_git_dir") or existing_e.get("git_dir") or existing_e.get("repo")
            if ex_key == eff_key and existing_e.get("hooks_dir") == hd_real:
                changed = False
                if existing_e.get("chained_backup") != rec_cb:
                    existing_e["chained_backup"] = rec_cb
                    changed = True
                if wt_gd_real and existing_e.get("worktree_git_dir") != wt_gd_real:
                    existing_e["worktree_git_dir"] = wt_gd_real
                    changed = True
                if changed:
                    wbconf.atomic_write_json(reg_p, entries, fsync_parent=True)
                updated = True
                break
        if not updated:
            new_e: Dict[str, str] = {"repo": rp_real, "hooks_dir": hd_real, "chained_backup": rec_cb}
            if gd_real:
                new_e["git_dir"] = gd_real
            if wt_gd_real:
                new_e["worktree_git_dir"] = wt_gd_real
            entries.append(new_e)
            wbconf.atomic_write_json(reg_p, entries, fsync_parent=True)


def _unrecord_repo_hook_install_unlocked(repo: str | Path, hooks_dir: Path, worktree_git_dir: str = "") -> None:
    reg_p = _repo_hooks_registry_path()
    if not reg_p.exists() and not reg_p.is_symlink():
        return
    entries = _load_repo_hooks_registry_strict(reg_p)
    rp_real, gd_real = _canonical_repo_and_git_dir(repo)
    hd_real = os.path.realpath(str(hooks_dir))
    wt_gd_real = os.path.realpath(worktree_git_dir) if worktree_git_dir else ""
    if wt_gd_real:
        kept = [
            e for e in entries
            if not ((e.get("worktree_git_dir") or "") == wt_gd_real and e.get("hooks_dir") == hd_real)
        ]
    else:
        match_keys = {k for k in (rp_real, gd_real, os.path.realpath(str(repo))) if k}
        kept = [
            e for e in entries
            if not (
                not e.get("worktree_git_dir")
                and ((e.get("git_dir") or "") in match_keys or (e.get("repo") or "") in match_keys)
                and e.get("hooks_dir") == hd_real
            )
        ]
    wbconf.atomic_write_json(reg_p, kept, fsync_parent=True)


def _unrecord_repo_hook_install(repo: str | Path, hooks_dir: Path, _locked: bool = False, worktree_git_dir: str = "") -> None:
    if _locked:
        _unrecord_repo_hook_install_unlocked(repo, hooks_dir, worktree_git_dir=worktree_git_dir)
    else:
        with _hold_repo_hooks_lock():
            _unrecord_repo_hook_install_unlocked(repo, hooks_dir, worktree_git_dir=worktree_git_dir)


def _git_config_get_strict(cmd: List[str], env: Dict[str, str]) -> str:
    """Run `git config ... --get <key>`, returning `""` ONLY on clean exit 1 (key absent) and raising `RuntimeError` on malformed config/error."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"{' '.join(cmd)} failed: {exc}") from exc
    if r.returncode == 0:
        return r.stdout.strip()
    if r.returncode == 1 and not (r.stderr or "").strip():
        return ""
    raise RuntimeError(f"{' '.join(cmd)} failed (exit {r.returncode}): {(r.stderr or r.stdout).strip()}")


def uninstall_tracked_repo_hooks(cfg: Optional[Dict[str, Any]] = None) -> None:
    """Restore all tracked repository-scoped `pre-push` wrappers and `--preserve-local-hooks` overrides during full uninstall."""
    with _hold_repo_hooks_lock():
        reg_p = _repo_hooks_registry_path()
        reg_entries = _load_repo_hooks_registry_strict(reg_p)
        candidates: List[Tuple[str, str, Path, bool, Dict[str, str]]] = []
        for e in reg_entries:
            rp_s = str(e.get("repo") or "")
            gd_s = str(e.get("git_dir") or "")
            hd_p = Path(str(e["hooks_dir"]))
            if not gd_s and hd_p.name == "hooks" and (hd_p.parent / "HEAD").is_file():
                gd_s = str(hd_p.parent)
            candidates.append((rp_s, gd_s, hd_p, True, e))
        loaded = cfg if cfg is not None else wbconf.load()
        code_root = Path(os.path.expanduser(str(loaded.get("code_dir") or "~/code")))
        if code_root.is_dir() and not code_root.is_symlink():
            for child in sorted(code_root.iterdir()):
                if child.is_dir() and not child.is_symlink() and (child / ".git").is_dir() and not (child / ".git").is_symlink():
                    gd_path = (child / ".git").resolve()
                    gd_c = str(gd_path)
                    for admin_sub in ("hooks", "wb-hooks"):
                        ch_hooks = gd_path / admin_sub
                        if not ch_hooks.is_symlink() and (
                            _is_our_managed_hook(ch_hooks / "pre-push") or (ch_hooks / ".wb-preserved-hookspath.json").is_file()
                        ):
                            candidates.append((str(child), gd_c, ch_hooks, False, {}))
                    wt_root = gd_path / "worktrees"
                    if wt_root.is_dir() and not wt_root.is_symlink():
                        for wt_adm in sorted(wt_root.iterdir()):
                            if wt_adm.is_dir() and not wt_adm.is_symlink():
                                wt_wbh = wt_adm / "wb-hooks"
                                if not wt_wbh.is_symlink() and (
                                    _is_our_managed_hook(wt_wbh / "pre-push") or (wt_wbh / ".wb-preserved-hookspath.json").is_file()
                                ):
                                    candidates.append((str(child), gd_c, wt_wbh, False, {"worktree_git_dir": str(wt_adm.resolve())}))
        def _build_complete_registry_record(rp_s: str, gd_s: str, hd_p: Path, wt_gd_s: str, raw_e: Dict[str, str]) -> Dict[str, str]:
            rec: Dict[str, str] = {
                "repo": os.path.realpath(rp_s or gd_s or wt_gd_s),
                "hooks_dir": os.path.realpath(str(hd_p)),
                "chained_backup": str(raw_e.get("chained_backup") or "none"),
            }
            if gd_s:
                rec["git_dir"] = os.path.realpath(gd_s)
            if wt_gd_s:
                rec["worktree_git_dir"] = os.path.realpath(wt_gd_s)
            return rec

        seen: Set[Tuple[str, str]] = set()
        failures: List[str] = []
        failed_entries: List[Dict[str, str]] = []
        for rp, gd, hd, from_reg, raw_entry in candidates:
            wt_gd_e = str(raw_entry.get("worktree_git_dir") or "")
            target = wt_gd_e if (wt_gd_e and os.path.isdir(wt_gd_e)) else (gd if (gd and os.path.isdir(gd)) else rp)
            key = (os.path.abspath(target or rp), os.path.abspath(str(hd)))
            if key in seen:
                continue
            seen.add(key)
            if wt_gd_e and not os.path.exists(wt_gd_e):
                if gd and os.path.isdir(gd) and (Path(gd) / "HEAD").is_file():
                    if hd.is_dir():
                        try:
                            uninstall_pre_push_hook_at(hd, recorded_chained=raw_entry.get("chained_backup"))
                        except (OSError, RuntimeError) as exc:
                            failures.append(f"{wt_gd_e}: {exc}")
                            failed_entries.append(_build_complete_registry_record(rp, gd, hd, wt_gd_e, raw_entry))
                    continue
                if from_reg:
                    failures.append(f"{wt_gd_e}: tracked worktree repository unavailable ({gd})")
                    failed_entries.append(_build_complete_registry_record(rp, gd, hd, wt_gd_e, raw_entry))
                continue
            if not target or not os.path.isdir(target) or not hd.is_dir():
                if from_reg:
                    failures.append(f"{wt_gd_e or rp or gd}: tracked repository or hooks directory unavailable ({hd})")
                    failed_entries.append(_build_complete_registry_record(rp, gd, hd, wt_gd_e, raw_entry))
                continue
            try:
                rec_cb_e = raw_entry.get("chained_backup") if from_reg else None
                uninstall_repo_pre_push_hook(
                    target, hd, dry=False, _registry_locked=True, recorded_chained=rec_cb_e, worktree_git_dir=wt_gd_e,
                )
            except RuntimeError as exc:
                failures.append(f"{target}: {exc}")
                failed_entries.append(_build_complete_registry_record(rp or target, gd, hd, wt_gd_e, raw_entry))
        if failed_entries:
            wbconf.atomic_write_json(reg_p, failed_entries, fsync_parent=True)
        elif reg_p.is_file():
            reg_p.unlink(missing_ok=True)
        if failures:
            raise RuntimeError("failed restoring repository Git hooks: " + "; ".join(failures))


def _external_dir_passthrough_script(ext_hooks_spec: str, hook_name: str) -> str:
    _reject_control_chars_in_hook_spec(ext_hooks_spec, "external hooks directory")
    _reject_control_chars_in_hook_spec(hook_name, "hook name")
    exp_spec = os.path.expanduser(ext_hooks_spec)
    if os.path.isabs(exp_spec):
        hook_expr = f"ext_hook={shlex.quote(os.path.join(exp_spec, hook_name))}"
    else:
        rel_target = shlex.quote(os.path.join(ext_hooks_spec, hook_name))
        hook_expr = NL.join([
            'top=$(git rev-parse --show-toplevel 2>/dev/null || pwd)',
            f'ext_hook="$top"/{rel_target}',
        ])
    return NL.join([
        "#!/bin/sh",
        PASSTHROUGH_MARKER,
        hook_expr,
        'if [ -f "$ext_hook" ] && [ -x "$ext_hook" ] && [ "$ext_hook" != "$0" ]; then',
        '  exec "$ext_hook" "$@"',
        'fi',
        'exit 0',
        "",
    ])


def _resolve_repo_worktree_gitdir(rp: str, clean_env: Dict[str, str]) -> str:
    try:
        r_gd = subprocess.run(
            ["git", "-C", rp, "rev-parse", "--git-dir"],
            capture_output=True, text=True, env=clean_env, timeout=5,
        )
        if r_gd.returncode == 0 and r_gd.stdout.strip():
            raw_gd = r_gd.stdout.strip()
            return os.path.realpath(raw_gd if os.path.isabs(raw_gd) else os.path.join(rp, raw_gd))
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _read_entry_at_dirfd(dir_fd: int, name: str) -> Tuple[str, Any]:
    """Read `name` directly under `dir_fd` without traversing symlinks or resolving pathnames."""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return ("absent", None)
    if stat.S_ISLNK(st.st_mode):
        return ("symlink", os.readlink(name, dir_fd=dir_fd))
    if stat.S_ISDIR(st.st_mode):
        return ("dir", None)
    if stat.S_ISREG(st.st_mode):
        ffd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
        try:
            fst = os.fstat(ffd)
            if not stat.S_ISREG(fst.st_mode):
                raise OSError(f"non-regular entry {name!r}")
            with os.fdopen(ffd, "rb") as rf:
                return ("file", (rf.read(), fst.st_mode & 0o7777))
        except BaseException:
            try:
                os.close(ffd)
            except OSError:
                pass
            raise
    return ("other", None)


def _atomic_write_at_dirfd(
    dir_fd: int,
    name: str,
    data: bytes,
    mode: int,
    check_sim_fail: bool = False,
) -> None:
    """Atomically stage, fsync, chmod, and `os.replace` `name` strictly relative to pinned `dir_fd`."""
    tmp_nm = f".{name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tfd = os.open(tmp_nm, flags, 0o600, dir_fd=dir_fd)
    published = False
    try:
        try:
            os.fchmod(tfd, 0o600)
            wbconf.write_all_bytes(tfd, data)
            os.fsync(tfd)
            os.fchmod(tfd, mode)
        finally:
            os.close(tfd)
        if check_sim_fail and os.environ.get("WB_SIMULATE_HOOK_WRITE_FAIL") == "1":
            raise OSError("Simulated pre-push wrapper staging failure")
        os.replace(tmp_nm, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        published = True
    finally:
        if not published:
            try:
                os.unlink(tmp_nm, dir_fd=dir_fd)
            except OSError:
                pass


def _is_valid_managed_hook_text(text: str) -> bool:
    """Compare hook text byte-for-byte against complete generated workbench wrapper/passthrough templates."""
    norm = text.replace("\r\n", "\n")
    if not norm.endswith("\n"):
        return False
    lns = norm.split("\n")
    if len(lns) < 4 or lns[0] != "#!/bin/sh" or lns[-1] != "":
        return False
    if lns[1] == HOOK_MARKER:
        if len(lns) not in (4, 5, 6, 7):
            return False
        cmd_ln = lns[-2]
        try:
            toks = shlex.split(cmd_ln)
        except ValueError:
            return False
        if len(toks) not in (4, 7) or toks[0] != "exec":
            return False
        exe_p = toks[1]
        if any(c in exe_p for c in ("\r", "\n", "\x00")):
            return False
        if not os.path.isabs(exe_p) or os.path.basename(exe_p) != "wb-git-pre-push":
            return False
        if len(toks) == 4:
            if toks[2:] != ["run", "$@"]:
                return False
            expected_leg = NL.join(["#!/bin/sh", HOOK_MARKER, f'exec {shlex.quote(exe_p)} run "$@"', ""])
            return norm == expected_leg
        if toks[2:] != ["run", "--invoked-hook", "$0", "--", "$@"]:
            return False
        cb_val: Optional[str] = None
        ce_val: Optional[bool] = None
        ext_val = ""
        for hdr in lns[2:-2]:
            if hdr.startswith("# wb-chained-backup: ") and cb_val is None:
                cand_cb = hdr[len("# wb-chained-backup: "):]
                if cand_cb != "none" and not _is_valid_chained_backup_name(cand_cb):
                    return False
                cb_val = cand_cb
            elif hdr.startswith("# wb-chained-exec: ") and ce_val is None:
                cand_ce = hdr[len("# wb-chained-exec: "):]
                if cand_ce not in ("0", "1") or cb_val in (None, "none"):
                    return False
                ce_val = (cand_ce == "1")
            elif hdr.startswith("# wb-chained-external-dir: ") and not ext_val:
                cand_ext = hdr[len("# wb-chained-external-dir: "):]
                if not cand_ext or any(c in cand_ext for c in ("\r", "\n", "\x00")):
                    return False
                ext_val = cand_ext
            else:
                return False
        if cb_val is None:
            return False
        try:
            expected_wrap = _wrapper_script(
                exe_p,
                "" if cb_val == "none" else cb_val,
                external_hooks_dir=ext_val,
                chained_exec=ce_val,
            )
        except ValueError:
            return False
        return norm == expected_wrap
    if lns[1] == PASSTHROUGH_MARKER:
        for hname in PASSTHROUGH_CLIENT_HOOKS:
            if norm == _passthrough_script(hname):
                return True
        if lns[2].startswith("ext_hook="):
            try:
                etoks = shlex.split(lns[2][len("ext_hook="):])
            except ValueError:
                return False
            if len(etoks) == 1 and etoks[0]:
                hname_e = os.path.basename(etoks[0])
                spec_e = os.path.dirname(etoks[0])
                if hname_e in PASSTHROUGH_CLIENT_HOOKS and spec_e:
                    return norm == _external_dir_passthrough_script(spec_e, hname_e)
        elif (
            len(lns) >= 7
            and lns[2] == "top=$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
            and lns[3].startswith('ext_hook="$top"/')
        ):
            try:
                rtoks = shlex.split(lns[3][len('ext_hook="$top"/'):])
            except ValueError:
                return False
            if len(rtoks) == 1 and rtoks[0]:
                hname_r = os.path.basename(rtoks[0])
                spec_r = os.path.dirname(rtoks[0])
                if hname_r in PASSTHROUGH_CLIENT_HOOKS and spec_r:
                    return norm == _external_dir_passthrough_script(spec_r, hname_r)
        return False
    return False


def _is_modified_managed_hook_bytes(raw_b: bytes) -> bool:
    """Return True when `raw_b` carries the exact 2-line workbench script header yet fails byte-for-byte template validation."""
    head_txt = raw_b[:256].decode("utf-8", errors="replace").replace("\r\n", "\n")
    hlns = head_txt.split("\n")
    if len(hlns) < 2 or hlns[0] != "#!/bin/sh" or hlns[1] not in (HOOK_MARKER, PASSTHROUGH_MARKER):
        return False
    if len(raw_b) > 4096:
        return True
    try:
        full_txt = raw_b.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return not _is_valid_managed_hook_text(full_txt)


def _is_modified_managed_hook(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return False
        with open(path, "rb") as f:
            sample = f.read(4097)
        return _is_modified_managed_hook_bytes(sample)
    except OSError:
        return False


def _is_git_admin_managed_hooks_dir(common_real: str, hooks_dir: Path, wt_git_dir: str = "") -> bool:
    """Return True strictly when `hooks_dir` is an unsymlinked workbench-eligible Git admin hooks dir (`<common>/hooks`, `<common>/wb-hooks`, or `<wt_gitdir>/wb-hooks`)."""
    if not common_real or hooks_dir.is_symlink() or hooks_dir.parent.is_symlink():
        return False
    hd_real = os.path.realpath(hooks_dir)
    if hd_real in (os.path.join(common_real, "hooks"), os.path.join(common_real, "wb-hooks")):
        return True
    if wt_git_dir:
        wt_real = os.path.realpath(wt_git_dir)
        if hd_real == os.path.join(wt_real, "wb-hooks"):
            return True
    worktrees_root = os.path.join(common_real, "worktrees")
    parent_dir = os.path.dirname(hd_real)
    if os.path.basename(hd_real) == "wb-hooks" and os.path.dirname(parent_dir) == worktrees_root:
        return True
    return False


def _is_hooks_dir_registered_for_repo(
    common_real: str,
    rp_real: str,
    hooks_dir: Path,
    wt_git_dir: str = "",
    _locked: bool = False,
) -> bool:
    reg_p = _repo_hooks_registry_path()
    if not reg_p.exists() and not reg_p.is_symlink():
        return False
    if _locked:
        entries = _load_repo_hooks_registry_strict(reg_p)
    else:
        with _hold_repo_hooks_lock():
            entries = _load_repo_hooks_registry_strict(reg_p)
    hd_real = os.path.realpath(hooks_dir)
    wt_real = os.path.realpath(wt_git_dir) if wt_git_dir else ""
    match_keys = {k for k in (common_real, rp_real, wt_real) if k}
    for e in entries:
        if e.get("hooks_dir") != hd_real:
            continue
        e_keys = {e.get("git_dir") or "", e.get("repo") or "", e.get("worktree_git_dir") or ""}
        if e_keys & match_keys:
            return True
    return False


def _load_verified_admin_preserved_meta(
    repo: str | Path,
    hooks_dir: Path,
    wt_git_dir: str = "",
    _registry_locked: bool = False,
    require_owned: bool = True,
) -> Optional[Dict[str, Any]]:
    """Verify `.wb-preserved-hookspath.json` resides inside a real Git admin dir AND belongs to a workbench install (never a worktree-tracked spoof)."""
    rp_real, gd_real = _canonical_repo_and_git_dir(repo)
    if not gd_real or not _is_git_admin_managed_hooks_dir(gd_real, hooks_dir, wt_git_dir=wt_git_dir):
        return None
    meta_file = hooks_dir / ".wb-preserved-hookspath.json"
    if not meta_file.is_file() or meta_file.is_symlink():
        return None
    if require_owned:
        has_managed_pp = _is_our_managed_hook(hooks_dir / "pre-push")
        is_reg = _is_hooks_dir_registered_for_repo(gd_real, rp_real, hooks_dir, wt_git_dir=wt_git_dir, _locked=_registry_locked)
        if not has_managed_pp and not is_reg:
            return None
    try:
        doc = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"cannot read {meta_file}: {exc}") from exc
    if not isinstance(doc, dict):
        return None
    inst_hp = str(doc.get("installed_hooks_path") or "")
    if not inst_hp or os.path.realpath(inst_hp) != os.path.realpath(hooks_dir):
        return None
    return doc


def install_repo_pre_push_hook(repo: str | Path, pre_push_bin: str, dry: bool = False) -> Dict[str, Any]:
    """Install workbench `pre-push` for `repo`, acquiring `_hold_repo_hooks_lock()` BEFORE `_hold_hooks_dir_lock()` everywhere."""
    outer_lock = contextlib.nullcontext() if dry else _hold_repo_hooks_lock()
    with outer_lock:
        return _install_repo_pre_push_hook_locked(repo, pre_push_bin, dry=dry)


def _install_repo_pre_push_hook_locked(repo: str | Path, pre_push_bin: str, dry: bool = False) -> Dict[str, Any]:
    rp = os.path.abspath(os.path.expanduser(str(repo)))
    common = wbconf.git_common_dir(rp)
    if not common:
        raise RuntimeError(f"not a Git repository: {repo}")
    hooks_dir = resolve_effective_hooks_dir(rp)
    if hooks_dir is None:
        raise RuntimeError(f"not a Git repository: {repo}")

    real_hd = os.path.realpath(hooks_dir)
    real_cd = os.path.realpath(common)
    toplevel = resolve_worktree_toplevel(rp)
    real_top = os.path.realpath(toplevel) if toplevel else ""
    clean_env = {k: v for k, v in _no_replace_env().items() if k not in wbconf._GIT_CONTEXT_ENV_KEYS}

    cfg_scope = "--local"
    try:
        r_sc = subprocess.run(
            ["git", "-C", rp, "config", "--includes", "--show-scope", "--get-all", "core.hooksPath"],
            capture_output=True, text=True, env=clean_env, timeout=5,
        )
        if r_sc.returncode == 0 and r_sc.stdout.strip():
            sc_lines = [ln for ln in r_sc.stdout.splitlines() if ln.strip()]
            if sc_lines and sc_lines[-1].split("\t", 1)[0].strip().lower() == "worktree":
                cfg_scope = "--worktree"
    except (OSError, subprocess.SubprocessError):
        pass
    wt_git_dir = _resolve_repo_worktree_gitdir(rp, clean_env) if cfg_scope == "--worktree" else ""
    admin_dir = Path(wt_git_dir) if wt_git_dir else Path(real_cd)
    expected_ext_hooks_dir = admin_dir / "wb-hooks"
    if admin_dir.is_symlink() or expected_ext_hooks_dir.is_symlink():
        raise RuntimeError(f"refused symlinked Git hooks dispatcher path: {expected_ext_hooks_dir}")
    if os.path.lexists(expected_ext_hooks_dir) and not expected_ext_hooks_dir.is_dir():
        raise RuntimeError(f"refused non-directory Git hooks dispatcher path: {expected_ext_hooks_dir}")

    in_worktree = bool(
        real_top
        and (real_hd == real_top or real_hd.startswith(real_top + os.sep))
        and not (real_hd == real_cd or real_hd.startswith(real_cd + os.sep))
    )

    existing_ext_src = ""
    if not in_worktree and real_hd == os.path.realpath(expected_ext_hooks_dir) and not hooks_dir.is_symlink():
        mdoc = _load_verified_admin_preserved_meta(rp, hooks_dir, wt_git_dir=wt_git_dir)
        if (
            isinstance(mdoc, dict)
            and isinstance(mdoc.get("external_source_hooks_dir"), str)
            and mdoc["external_source_hooks_dir"]
            and mdoc.get("config_scope") in (None, cfg_scope)
        ):
            existing_ext_src = mdoc["external_source_hooks_dir"]

    if not in_worktree and not existing_ext_src:
        was_managed = _is_our_managed_hook(hooks_dir / "pre-push")
        info = install_pre_push_hook_at(hooks_dir, pre_push_bin, dry=dry)
        if not dry and not is_inherited_global_hooks_dir(rp, hooks_dir):
            rec_cb = Path(info["chained"]).name if info.get("chained") else "none"
            try:
                record_repo_hook_install(rp, hooks_dir, chained_backup=rec_cb, worktree_git_dir=wt_git_dir)
            except (OSError, RuntimeError):
                if not was_managed:
                    uninstall_pre_push_hook_at(hooks_dir, recorded_chained=rec_cb)
                raise
        return info

    raw_cfg_hp = ""
    try:
        r_raw_hp = subprocess.run(
            ["git", "-C", rp, "config", "-z", "--includes", "--get-all", "core.hooksPath"],
            capture_output=True, text=False, env=clean_env, timeout=5,
        )
        if r_raw_hp.returncode == 0 and r_raw_hp.stdout:
            hp_vals = [b.decode("utf-8", errors="surrogateescape") for b in r_raw_hp.stdout.split(b"\x00") if b]
            if hp_vals:
                raw_cfg_hp = hp_vals[-1]
    except (OSError, subprocess.SubprocessError):
        pass
    if any(c in raw_cfg_hp for c in ("\r", "\n", "\x00")):
        raise RuntimeError(f"refused core.hooksPath containing CR/LF/NUL control characters in {rp}")

    ext_hooks_dir = hooks_dir if existing_ext_src else (admin_dir / "wb-hooks")
    if existing_ext_src:
        ext_src_spec = existing_ext_src
    elif raw_cfg_hp and not os.path.isabs(os.path.expanduser(raw_cfg_hp)):
        ext_src_spec = raw_cfg_hp
    else:
        ext_src_spec = str(hooks_dir)
    if any(c in ext_src_spec for c in ("\r", "\n", "\x00")) or any(c in pre_push_bin for c in ("\r", "\n", "\x00")):
        raise RuntimeError(f"refused hook specification containing CR/LF/NUL control characters in {rp}")
    exp_src_spec = os.path.expanduser(ext_src_spec)
    ext_src_dir = Path(exp_src_spec) if os.path.isabs(exp_src_spec) else ((Path(real_top) / exp_src_spec) if real_top else hooks_dir)

    if ext_src_dir.is_dir():
        for sp_h in NON_PASSTHROUGH_SPECIAL_HOOKS:
            sp_p = ext_src_dir / sp_h
            if sp_p.is_file() and os.access(sp_p, os.X_OK):
                raise RuntimeError(
                    f"refusing external dispatcher for worktree hooks directory {ext_src_dir} containing executable special hook "
                    f"{sp_h!r} (presence/absence alters native Git special-hook semantics)"
                )

    meta_file = ext_hooks_dir / ".wb-preserved-hookspath.json"
    ext_src_pp = ext_src_dir / "pre-push"
    chained_disp = str(ext_src_pp) if (ext_src_pp.is_file() and not _is_our_managed_hook(ext_src_pp)) else ""
    if dry:
        return {"hook": str(ext_hooks_dir / "pre-push"), "chained": chained_disp, "preserved": False}

    if ext_hooks_dir.is_symlink() or (os.path.lexists(ext_hooks_dir) and not ext_hooks_dir.is_dir()):
        raise RuntimeError(f"refused symlinked or non-directory Git hooks dispatcher path: {ext_hooks_dir}")

    ext_lock_ctx = _hold_hooks_dir_lock(ext_hooks_dir)
    ext_lock_ctx.__enter__()
    try:
        if ext_hooks_dir.is_symlink() or (os.path.lexists(ext_hooks_dir) and not ext_hooks_dir.is_dir()):
            raise RuntimeError(f"refused symlinked or non-directory Git hooks dispatcher path: {ext_hooks_dir}")

        pre_call_hp = _git_config_get_strict(
            ["git", "-C", rp, "config", cfg_scope, "--get", "core.hooksPath"], clean_env,
        ) or None
        historical_prev_hp: Optional[str] = pre_call_hp
        historical_scope = cfg_scope
        historical_wt_gd = wt_git_dir
        prev_doc = _load_verified_admin_preserved_meta(rp, ext_hooks_dir, wt_git_dir=wt_git_dir)
        if isinstance(prev_doc, dict):
            if "previous_local_hooks_path" in prev_doc:
                historical_prev_hp = prev_doc["previous_local_hooks_path"]
            if isinstance(prev_doc.get("config_scope"), str) and prev_doc["config_scope"] in ("--local", "--worktree"):
                historical_scope = prev_doc["config_scope"]
            if isinstance(prev_doc.get("worktree_git_dir"), str) and prev_doc["worktree_git_dir"]:
                historical_wt_gd = prev_doc["worktree_git_dir"]

        created_ext_dir = not os.path.lexists(ext_hooks_dir)
        if created_ext_dir:
            try:
                os.mkdir(ext_hooks_dir, 0o755)
            except FileExistsError:
                created_ext_dir = False
        ext_dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            ext_dir_fd = os.open(str(ext_hooks_dir), ext_dir_flags)
        except OSError as exc:
            raise RuntimeError(f"refused opening Git hooks dispatcher directory {ext_hooks_dir}: {exc}") from exc
    except BaseException:
        ext_lock_ctx.__exit__(*sys.exc_info())
        raise
    try:
        if not os.path.samestat(os.fstat(ext_dir_fd), os.lstat(ext_hooks_dir)):
            raise RuntimeError(f"concurrent replacement detected on Git hooks dispatcher directory: {ext_hooks_dir}")
        pre_ext_entries: Dict[str, Tuple[str, Any]] = {}
        try:
            for e_name in sorted(os.listdir(ext_dir_fd)):
                ekind, epayload = _read_entry_at_dirfd(ext_dir_fd, e_name)
                if ekind != "absent":
                    pre_ext_entries[e_name] = (ekind, epayload)
        except OSError as exc:
            if created_ext_dir and os.path.samestat(os.fstat(ext_dir_fd), os.lstat(ext_hooks_dir)):
                try:
                    ext_hooks_dir.rmdir()
                except OSError:
                    pass
            raise RuntimeError(f"cannot snapshot existing dispatcher directory {ext_hooks_dir}: {exc}") from exc

        mutated_ext_names: Set[str] = set()
        displaced_ext_backup: List[str] = [""]

        def _rollback_ext_dir_mutations() -> List[str]:
            rb_errors: List[str] = []
            pending = set(mutated_ext_names)
            pre_push_restored = ("pre-push" not in pending)
            bak_slot = displaced_ext_backup[0]

            if bak_slot and bak_slot in pending and bak_slot not in pre_ext_entries:
                try:
                    if _read_entry_at_dirfd(ext_dir_fd, "pre-push") == pre_ext_entries.get("pre-push"):
                        pre_push_restored = True
                        pending.discard("pre-push")
                    else:
                        bk_kind, _ = _read_entry_at_dirfd(ext_dir_fd, bak_slot)
                        if bk_kind != "absent":
                            os.replace(bak_slot, "pre-push", src_dir_fd=ext_dir_fd, dst_dir_fd=ext_dir_fd)
                            if _read_entry_at_dirfd(ext_dir_fd, "pre-push") == pre_ext_entries.get("pre-push"):
                                pre_push_restored = True
                                pending.discard("pre-push")
                                if _read_entry_at_dirfd(ext_dir_fd, bak_slot)[0] == "absent":
                                    pending.discard(bak_slot)
                except OSError:
                    pass

            for nm in sorted(n for n in pending if ".wb-chained" not in n):
                prev_entry = pre_ext_entries.get(nm)
                expected_state = prev_entry if prev_entry is not None else ("absent", None)
                try:
                    cur_k, _ = _read_entry_at_dirfd(ext_dir_fd, nm)
                    if prev_entry is None:
                        if cur_k in ("file", "symlink"):
                            os.unlink(nm, dir_fd=ext_dir_fd)
                    elif prev_entry[0] == "symlink":
                        if cur_k in ("file", "symlink"):
                            os.unlink(nm, dir_fd=ext_dir_fd)
                        os.symlink(prev_entry[1], nm, dir_fd=ext_dir_fd)
                    elif prev_entry[0] == "file":
                        _atomic_write_at_dirfd(ext_dir_fd, nm, prev_entry[1][0], prev_entry[1][1])
                    actual_after = _read_entry_at_dirfd(ext_dir_fd, nm)
                    if actual_after != expected_state:
                        raise OSError(f"restored state verification mismatch for {nm!r}")
                    if nm == "pre-push":
                        pre_push_restored = True
                except OSError as r_exc:
                    rec_hint = f" (recovery backup retained at {ext_hooks_dir / bak_slot})" if (nm == "pre-push" and bak_slot) else ""
                    rb_errors.append(f"failed restoring {ext_hooks_dir / nm}: {r_exc}{rec_hint}")

            for nm in sorted(n for n in pending if ".wb-chained" in n):
                prev_entry = pre_ext_entries.get(nm)
                if prev_entry is None and nm == bak_slot and not pre_push_restored:
                    continue
                try:
                    cur_k, _ = _read_entry_at_dirfd(ext_dir_fd, nm)
                    if prev_entry is None:
                        if cur_k in ("file", "symlink"):
                            os.unlink(nm, dir_fd=ext_dir_fd)
                    elif prev_entry[0] == "symlink":
                        if cur_k in ("file", "symlink"):
                            os.unlink(nm, dir_fd=ext_dir_fd)
                        os.symlink(prev_entry[1], nm, dir_fd=ext_dir_fd)
                    elif prev_entry[0] == "file":
                        _atomic_write_at_dirfd(ext_dir_fd, nm, prev_entry[1][0], prev_entry[1][1])
                except OSError as b_exc:
                    rb_errors.append(f"failed restoring backup slot {ext_hooks_dir / nm}: {b_exc}")

            try:
                os.fsync(ext_dir_fd)
            except OSError:
                pass
            if not rb_errors:
                try:
                    if (
                        created_ext_dir
                        and os.path.lexists(ext_hooks_dir)
                        and os.path.samestat(os.fstat(ext_dir_fd), os.lstat(ext_hooks_dir))
                    ):
                        ext_hooks_dir.rmdir()
                except OSError:
                    pass
            return rb_errors

        info: Dict[str, Any] = {"hook": str(ext_hooks_dir / "pre-push"), "chained": chained_disp, "preserved": False}
        try:
            selected_ext_chained = ""
            ext_pp_prev = pre_ext_entries.get("pre-push")
            if ext_pp_prev is not None and ext_pp_prev[0] == "file" and _is_modified_managed_hook_bytes(ext_pp_prev[1][0]):
                raise RuntimeError(
                    f"modified workbench hook wrapper conflict at {ext_hooks_dir / 'pre-push'}; preserving customized hook untouched"
                )
            ext_baks: List[Tuple[int, str]] = []
            for bnm in pre_ext_entries:
                if bnm == "pre-push.wb-chained":
                    ext_baks.append((1, bnm))
                elif bnm.startswith("pre-push.wb-chained."):
                    bsuf = bnm[len("pre-push.wb-chained."):]
                    if bsuf.isdigit() and int(bsuf) >= 2:
                        ext_baks.append((int(bsuf), bnm))
            ext_baks.sort(key=lambda pair: pair[0])
            is_prev_managed = bool(
                ext_pp_prev is not None
                and ext_pp_prev[0] == "file"
                and len(ext_pp_prev[1][0]) <= 4096
                and _is_valid_managed_hook_text(ext_pp_prev[1][0].decode("utf-8", errors="replace"))
            )
            dest_ext_bak = ""
            selected_ext_exec: Optional[bool] = None
            if is_prev_managed and ext_pp_prev is not None:
                prev_txt = ext_pp_prev[1][0].decode("utf-8", errors="replace")
                for pln in prev_txt.splitlines():
                    if pln.startswith("# wb-chained-backup:"):
                        pval = pln.split(":", 1)[1].strip()
                        if pval and pval != "none":
                            if pval not in pre_ext_entries:
                                raise RuntimeError(
                                    f"recorded chained pre-push backup is missing ({ext_hooks_dir / pval}); refusing reinstall"
                                )
                            selected_ext_chained = pval
                    elif pln.startswith("# wb-chained-exec:"):
                        eval_s = pln.split(":", 1)[1].strip()
                        if eval_s in ("0", "1"):
                            selected_ext_exec = (eval_s == "1")
                if selected_ext_chained and selected_ext_exec is None:
                    bk_ent = pre_ext_entries.get(selected_ext_chained)
                    if bk_ent is not None and bk_ent[0] == "file":
                        selected_ext_exec = bool((bk_ent[1][1] & 0o111) != 0)
            elif ext_pp_prev is not None:
                if not ext_baks and "pre-push.wb-chained" not in pre_ext_entries:
                    dest_ext_bak = "pre-push.wb-chained"
                else:
                    nxt_idx = max({1} | {idx for idx, _n in ext_baks}) + 1
                    while f"pre-push.wb-chained.{nxt_idx}" in pre_ext_entries:
                        nxt_idx += 1
                    dest_ext_bak = f"pre-push.wb-chained.{nxt_idx}"
                selected_ext_chained = dest_ext_bak
                if ext_pp_prev[0] == "file":
                    selected_ext_exec = bool((ext_pp_prev[1][1] & 0o111) != 0)
                else:
                    selected_ext_exec = bool(os.access(ext_hooks_dir / "pre-push", os.X_OK))

            pp_txt = _wrapper_script(
                pre_push_bin,
                selected_ext_chained,
                external_hooks_dir=ext_src_spec,
                chained_exec=selected_ext_exec if selected_ext_chained else None,
            )
            if not _is_valid_managed_hook_text(pp_txt):
                raise RuntimeError("generated pre-push wrapper failed template validation")
            pp_payload = pp_txt.encode("utf-8")
            if dest_ext_bak:
                tmp_pp = f".pre-push.{os.getpid()}.{time.monotonic_ns()}.tmp"
                pfd0 = os.open(tmp_pp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=ext_dir_fd)
                pub_pp = False
                try:
                    try:
                        os.fchmod(pfd0, 0o600)
                        wbconf.write_all_bytes(pfd0, pp_payload)
                        os.fsync(pfd0)
                        os.fchmod(pfd0, 0o755)
                    finally:
                        os.close(pfd0)
                    if os.environ.get("WB_SIMULATE_HOOK_WRITE_FAIL") == "1":
                        raise OSError("Simulated pre-push wrapper staging failure")
                    _create_backup_noreplace("pre-push", dest_ext_bak, dir_fd=ext_dir_fd)
                    displaced_ext_backup[0] = dest_ext_bak
                    mutated_ext_names.add(dest_ext_bak)
                    mutated_ext_names.add("pre-push")
                    os.replace(tmp_pp, "pre-push", src_dir_fd=ext_dir_fd, dst_dir_fd=ext_dir_fd)
                    pub_pp = True
                finally:
                    if not pub_pp:
                        try:
                            os.unlink(tmp_pp, dir_fd=ext_dir_fd)
                        except OSError:
                            pass
            else:
                _atomic_write_at_dirfd(ext_dir_fd, "pre-push", pp_payload, 0o755, check_sim_fail=True)
                mutated_ext_names.add("pre-push")

            for hname in sorted(PASSTHROUGH_CLIENT_HOOKS):
                cur_h = pre_ext_entries.get(hname)
                if cur_h is not None and cur_h[0] == "file" and _is_modified_managed_hook_bytes(cur_h[1][0]):
                    raise RuntimeError(
                        f"modified workbench passthrough hook conflict at {ext_hooks_dir / hname}; preserving customized hook untouched"
                    )
                cur_is_managed = bool(
                    cur_h is not None
                    and cur_h[0] == "file"
                    and len(cur_h[1][0]) <= 4096
                    and _is_valid_managed_hook_text(cur_h[1][0].decode("utf-8", errors="replace"))
                )
                if cur_h is None or cur_is_managed:
                    pt_txt = _external_dir_passthrough_script(ext_src_spec, hname)
                    if not _is_valid_managed_hook_text(pt_txt):
                        raise RuntimeError(f"generated passthrough script for {hname} failed template validation")
                    pt_bytes = pt_txt.encode("utf-8")
                    _atomic_write_at_dirfd(ext_dir_fd, hname, pt_bytes, 0o755)
                    mutated_ext_names.add(hname)
            if not os.path.samestat(os.fstat(ext_dir_fd), os.lstat(ext_hooks_dir)):
                raise RuntimeError(f"concurrent replacement detected on Git hooks dispatcher directory: {ext_hooks_dir}")
            os.fsync(ext_dir_fd)
        except BaseException as stage_exc:
            rb_errs = _rollback_ext_dir_mutations()
            if rb_errs:
                if isinstance(stage_exc, (KeyboardInterrupt, SystemExit)):
                    raise
                raise RuntimeError(f"hook dispatcher install failed ({stage_exc}); rollback incomplete: {'; '.join(rb_errs)}") from stage_exc
            raise

        cfg_git_base = (
            ["git", "--git-dir", historical_wt_gd]
            if (historical_scope == "--worktree" and historical_wt_gd)
            else ["git", "-C", rp]
        )
        rec_ext_cb = selected_ext_chained if selected_ext_chained else "none"
        meta_doc: Dict[str, Any] = {
            "previous_local_hooks_path": historical_prev_hp,
            "config_scope": historical_scope,
            "installed_hooks_path": str(ext_hooks_dir),
            "external_source_hooks_dir": ext_src_spec,
            "chained_backup": rec_ext_cb,
        }
        if historical_wt_gd:
            meta_doc["worktree_git_dir"] = historical_wt_gd
        meta_bytes = (json.dumps(meta_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
        try:
            rc = subprocess.run(
                cfg_git_base + ["config", historical_scope, "core.hooksPath", str(ext_hooks_dir)],
                capture_output=True, text=True, env=clean_env, timeout=5,
            )
            if rc.returncode != 0:
                raise RuntimeError(f"git config {historical_scope} core.hooksPath failed: {(rc.stderr or rc.stdout).strip()}")
            eff_hd = resolve_effective_hooks_dir(rp)
            if eff_hd is None or os.path.realpath(eff_hd) != os.path.realpath(ext_hooks_dir):
                raise RuntimeError(
                    f"effective core.hooksPath for {rp} resolves to {eff_hd} instead of {ext_hooks_dir}"
                )
            _atomic_write_at_dirfd(ext_dir_fd, meta_file.name, meta_bytes, 0o600)
            mutated_ext_names.add(meta_file.name)
            os.fsync(ext_dir_fd)
            if not os.path.samestat(os.fstat(ext_dir_fd), os.lstat(ext_hooks_dir)):
                raise RuntimeError(f"concurrent replacement detected on Git hooks dispatcher directory: {ext_hooks_dir}")
            record_repo_hook_install(rp, ext_hooks_dir, chained_backup=rec_ext_cb, worktree_git_dir=historical_wt_gd)
        except BaseException as exc:
            expected_pre = pre_call_hp or ""
            try:
                cur_now = _git_config_get_strict(cfg_git_base + ["config", historical_scope, "--get", "core.hooksPath"], clean_env)
            except RuntimeError:
                cur_now = "<unknown>"
            if cur_now == expected_pre:
                cfg_rb_ok = True
            else:
                cfg_rb_ok = False
                try:
                    if isinstance(pre_call_hp, str) and pre_call_hp:
                        rb_r = subprocess.run(cfg_git_base + ["config", historical_scope, "core.hooksPath", pre_call_hp], capture_output=True, text=True, env=clean_env, timeout=5)
                        rb_exit_ok = rb_r.returncode == 0
                    else:
                        rb_r = subprocess.run(cfg_git_base + ["config", historical_scope, "--unset", "core.hooksPath"], capture_output=True, text=True, env=clean_env, timeout=5)
                        rb_exit_ok = rb_r.returncode in (0, 5)
                    if rb_exit_ok:
                        ver_after = _git_config_get_strict(cfg_git_base + ["config", historical_scope, "--get", "core.hooksPath"], clean_env)
                        cfg_rb_ok = (ver_after == expected_pre)
                except (OSError, subprocess.SubprocessError, RuntimeError):
                    cfg_rb_ok = False
            if cfg_rb_ok:
                rb_errs2 = _rollback_ext_dir_mutations()
                if rb_errs2:
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        raise
                    raise RuntimeError(
                        f"failed configuring external worktree hooks dispatcher ({exc}); rollback incomplete: {'; '.join(rb_errs2)}"
                    ) from exc
            else:
                try:
                    _atomic_write_at_dirfd(ext_dir_fd, meta_file.name, meta_bytes, 0o600)
                    os.fsync(ext_dir_fd)
                except OSError:
                    pass
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                raise RuntimeError(
                    f"failed configuring external worktree hooks dispatcher ({exc}); "
                    f"ALSO failed restoring {historical_scope} core.hooksPath (preserved active dispatcher and recovery metadata in {ext_hooks_dir})"
                ) from exc
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise RuntimeError(f"failed configuring external worktree hooks dispatcher: {exc}") from exc
    finally:
        try:
            os.close(ext_dir_fd)
        except OSError:
            pass
        ext_lock_ctx.__exit__(None, None, None)

    info["chained"] = chained_disp
    return info


def preserve_local_hooks_for_repo(repo: str | Path, pre_push_bin: str, dry: bool = False) -> Dict[str, Any]:
    """Install wrapper in `<common>/hooks/pre-push` FIRST, then pin `--local core.hooksPath` under canonical lock order."""
    outer_lock = contextlib.nullcontext() if dry else _hold_repo_hooks_lock()
    with outer_lock:
        return _preserve_local_hooks_for_repo_locked(repo, pre_push_bin, dry=dry)


def _preserve_local_hooks_for_repo_locked(repo: str | Path, pre_push_bin: str, dry: bool = False) -> Dict[str, Any]:
    rp = str(repo)
    common = wbconf.git_common_dir(rp)
    if not common:
        raise RuntimeError(f"not a Git repository: {repo}")
    common_real = os.path.realpath(common)
    local_hooks_dir = Path(common_real) / "hooks"
    meta_file = local_hooks_dir / ".wb-preserved-hookspath.json"
    clean_env = {k: v for k, v in _no_replace_env().items() if k not in wbconf._GIT_CONTEXT_ENV_KEYS}

    pre_call_local_hp = _git_config_get_strict(
        ["git", "--git-dir", common_real, "config", "--local", "--get", "core.hooksPath"], clean_env,
    ) or None
    had_meta_bytes: Optional[bytes] = None
    historical_prev_hp: Optional[str] = pre_call_local_hp
    if meta_file.is_file() and not meta_file.is_symlink():
        had_meta_bytes = meta_file.read_bytes()
        prev_doc = json.loads(had_meta_bytes.decode("utf-8"))
        if isinstance(prev_doc, dict) and "previous_local_hooks_path" in prev_doc:
            historical_prev_hp = prev_doc["previous_local_hooks_path"]

    was_managed = _is_our_managed_hook(local_hooks_dir / "pre-push")
    info = install_pre_push_hook_at(local_hooks_dir, pre_push_bin, dry=dry)
    if not dry:
        rec_cb = Path(info["chained"]).name if info.get("chained") else "none"
        try:
            rc = subprocess.run(
                ["git", "--git-dir", common_real, "config", "--local", "core.hooksPath", str(local_hooks_dir)],
                capture_output=True, text=True, env=clean_env, timeout=5,
            )
            if rc.returncode != 0:
                raise RuntimeError(f"git config --local core.hooksPath failed: {(rc.stderr or rc.stdout).strip()}")
            eff_hd = resolve_effective_hooks_dir(rp)
            if eff_hd is None or os.path.realpath(eff_hd) != os.path.realpath(local_hooks_dir):
                raise RuntimeError(
                    f"effective core.hooksPath for {rp} resolves to {eff_hd} instead of {local_hooks_dir} "
                    "(overridden by higher-precedence --worktree or environment Git config)"
                )
            wbconf.atomic_write_json(
                meta_file,
                {
                    "previous_local_hooks_path": historical_prev_hp,
                    "installed_hooks_path": str(local_hooks_dir),
                    "chained_backup": rec_cb,
                },
                fsync_parent=True,
            )
            record_repo_hook_install(common_real, local_hooks_dir, chained_backup=rec_cb)
        except BaseException as exc:
            try:
                cur_local_now = _git_config_get_strict(
                    ["git", "--git-dir", common_real, "config", "--local", "--get", "core.hooksPath"], clean_env,
                ) or None
            except RuntimeError:
                cur_local_now = "<unknown>"
            if cur_local_now == pre_call_local_hp:
                cfg_rb_ok = True
            else:
                try:
                    if isinstance(pre_call_local_hp, str) and pre_call_local_hp:
                        rb_r = subprocess.run(
                            ["git", "--git-dir", common_real, "config", "--local", "core.hooksPath", pre_call_local_hp],
                            capture_output=True, text=True, env=clean_env, timeout=5,
                        )
                        cfg_rb_ok = rb_r.returncode == 0
                    else:
                        rb_r = subprocess.run(
                            ["git", "--git-dir", common_real, "config", "--local", "--unset", "core.hooksPath"],
                            capture_output=True, text=True, env=clean_env, timeout=5,
                        )
                        cfg_rb_ok = rb_r.returncode in (0, 5)
                except (OSError, subprocess.SubprocessError):
                    cfg_rb_ok = False
            if had_meta_bytes is not None:
                try:
                    meta_file.write_bytes(had_meta_bytes)
                except OSError:
                    pass
            elif cfg_rb_ok:
                meta_file.unlink(missing_ok=True)
            if cfg_rb_ok and not was_managed:
                uninstall_pre_push_hook_at(local_hooks_dir, recorded_chained=rec_cb)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise RuntimeError(f"failed persisting preserved local hooks metadata: {exc}") from exc
    info["local_hooks_dir"] = str(local_hooks_dir)
    return info


def uninstall_repo_pre_push_hook(
    repo: str | Path,
    hooks_dir: Path,
    dry: bool = False,
    _registry_locked: bool = False,
    recorded_chained: Optional[str] = None,
    worktree_git_dir: str = "",
) -> bool:
    """Restore and verify `--local`/`--worktree` `core.hooksPath` FIRST under canonical lock order, then restore/remove `pre-push`."""
    outer_lock = contextlib.nullcontext() if (dry or _registry_locked) else _hold_repo_hooks_lock()
    with outer_lock:
        return _uninstall_repo_pre_push_hook_locked(
            repo, hooks_dir, dry=dry, _registry_locked=True, recorded_chained=recorded_chained, worktree_git_dir=worktree_git_dir,
        )


def _uninstall_repo_pre_push_hook_locked(
    repo: str | Path,
    hooks_dir: Path,
    dry: bool = False,
    _registry_locked: bool = True,
    recorded_chained: Optional[str] = None,
    worktree_git_dir: str = "",
) -> bool:
    meta_file = hooks_dir / ".wb-preserved-hookspath.json"
    eff_recorded_chained = recorded_chained
    eff_wt_gd = worktree_git_dir
    if not eff_wt_gd:
        clean_env_probe = {k: v for k, v in _no_replace_env().items() if k not in wbconf._GIT_CONTEXT_ENV_KEYS}
        try:
            r_sc_u = subprocess.run(
                ["git", "-C", str(repo), "config", "--includes", "--show-scope", "--get-all", "core.hooksPath"],
                capture_output=True, text=True, env=clean_env_probe, timeout=5,
            )
            if r_sc_u.returncode == 0 and r_sc_u.stdout.strip():
                sc_u_lns = [ln for ln in r_sc_u.stdout.splitlines() if ln.strip()]
                if sc_u_lns and sc_u_lns[-1].split("\t", 1)[0].strip().lower() == "worktree":
                    eff_wt_gd = _resolve_repo_worktree_gitdir(str(repo), clean_env_probe)
        except (OSError, subprocess.SubprocessError):
            pass
    verified_doc = _load_verified_admin_preserved_meta(
        repo,
        hooks_dir,
        wt_git_dir=eff_wt_gd,
        _registry_locked=_registry_locked,
        require_owned=True,
    )
    is_external_dispatcher = False
    restored_cfg = False
    if verified_doc is not None:
        if isinstance(verified_doc.get("chained_backup"), str):
            eff_recorded_chained = verified_doc["chained_backup"]
        if isinstance(verified_doc.get("worktree_git_dir"), str) and verified_doc["worktree_git_dir"]:
            eff_wt_gd = verified_doc["worktree_git_dir"]
        is_external_dispatcher = bool(verified_doc.get("external_source_hooks_dir"))
        if dry:
            restored_cfg = True
        else:
            _rp_real, gd_real = _canonical_repo_and_git_dir(repo)
            clean_env = {k: v for k, v in _no_replace_env().items() if k not in wbconf._GIT_CONTEXT_ENV_KEYS}
            cfg_scope = str(verified_doc.get("config_scope") or "--local")
            if cfg_scope not in ("--local", "--worktree"):
                cfg_scope = "--local"
            if cfg_scope == "--worktree":
                if eff_wt_gd and os.path.isdir(eff_wt_gd):
                    git_base = ["git", "--git-dir", eff_wt_gd]
                else:
                    git_base = ["git", "-C", str(repo)]
            else:
                git_base = ["git", "--git-dir", gd_real] if gd_real else ["git", "-C", str(repo)]
            inst_hp = str(verified_doc.get("installed_hooks_path") or "")
            prev_hp = verified_doc.get("previous_local_hooks_path")
            cur_hp = _git_config_get_strict(git_base + ["config", cfg_scope, "--get", "core.hooksPath"], clean_env)
            if cur_hp and inst_hp and os.path.realpath(os.path.expanduser(cur_hp)) == os.path.realpath(inst_hp):
                if isinstance(prev_hp, str) and prev_hp:
                    r_set = subprocess.run(
                        git_base + ["config", cfg_scope, "core.hooksPath", prev_hp],
                        capture_output=True, text=True, env=clean_env, timeout=5,
                    )
                    if r_set.returncode != 0:
                        raise RuntimeError(f"failed restoring {cfg_scope} core.hooksPath: {(r_set.stderr or r_set.stdout).strip()}")
                    ver_hp = _git_config_get_strict(git_base + ["config", cfg_scope, "--get", "core.hooksPath"], clean_env)
                    if ver_hp != prev_hp:
                        raise RuntimeError(f"verification failed after restoring {cfg_scope} core.hooksPath")
                else:
                    r_un = subprocess.run(
                        git_base + ["config", cfg_scope, "--unset", "core.hooksPath"],
                        capture_output=True, text=True, env=clean_env, timeout=5,
                    )
                    if r_un.returncode not in (0, 5):
                        raise RuntimeError(f"failed unsetting {cfg_scope} core.hooksPath: {(r_un.stderr or r_un.stdout).strip()}")
                    ver_hp = _git_config_get_strict(git_base + ["config", cfg_scope, "--get", "core.hooksPath"], clean_env)
                    if ver_hp:
                        raise RuntimeError(f"{cfg_scope} core.hooksPath remained set after --unset")
                restored_cfg = True

    rp_chk, gd_chk = _canonical_repo_and_git_dir(repo)
    is_registered = _is_hooks_dir_registered_for_repo(
        gd_chk, rp_chk, hooks_dir, wt_git_dir=eff_wt_gd, _locked=_registry_locked,
    )
    is_admin_dir = bool(gd_chk and _is_git_admin_managed_hooks_dir(gd_chk, hooks_dir, wt_git_dir=eff_wt_gd))
    if verified_doc is None and not is_registered and not is_admin_dir:
        return False

    removed = uninstall_pre_push_hook_at(
        hooks_dir,
        dry=dry,
        recorded_chained=eff_recorded_chained,
    )
    if not dry:
        if verified_doc is not None and meta_file.is_file() and not meta_file.is_symlink():
            meta_file.unlink(missing_ok=True)
        if is_external_dispatcher and hooks_dir.is_dir() and not hooks_dir.is_symlink():
            for child in list(hooks_dir.iterdir()):
                if _is_our_managed_hook(child):
                    try:
                        child.unlink()
                    except OSError:
                        pass
            try:
                hooks_dir.rmdir()
            except OSError:
                pass
        _unrecord_repo_hook_install(repo, hooks_dir, _locked=_registry_locked, worktree_git_dir=eff_wt_gd)
    return bool(removed or restored_cfg)


def managed_git_hooks_dir(share_dir: Optional[Path] = None) -> Path:
    if share_dir is not None:
        return share_dir / "git-hooks"
    return Path(os.path.expanduser("~/.local/share/factorio-workbench")) / "git-hooks"


def is_inherited_global_hooks_dir(repo: str | Path, hooks_dir: Path) -> bool:
    """Return True if `hooks_dir` resolves to the managed global `git-hooks` dir or any globally configured `core.hooksPath`."""
    real_hd = os.path.realpath(hooks_dir)
    if real_hd == os.path.realpath(managed_git_hooks_dir()):
        return True
    try:
        _graw, gabs = resolve_global_configured_hooks_dir(Path(os.path.expanduser("~")))
        if gabs is not None and real_hd == os.path.realpath(gabs):
            return True
    except RuntimeError:
        pass
    rp = str(repo)
    common = wbconf.git_common_dir(rp)
    if common and real_hd == os.path.realpath(Path(common) / "hooks"):
        return False
    clean_env = {k: v for k, v in os.environ.items() if k not in wbconf._GIT_CONTEXT_ENV_KEYS}
    try:
        r = subprocess.run(
            ["git", "-C", rp, "config", "--includes", "--show-scope", "--get-all", "core.hooksPath"],
            capture_output=True, text=True, env=clean_env, timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
            if lines:
                scope = lines[-1].split("\t", 1)[0].strip().lower()
                if scope in ("local", "worktree"):
                    return False
    except (OSError, subprocess.SubprocessError):
        pass
    return True


def resolve_effective_hooks_dir(repo: str | Path, ignore_dir: Optional[Path] = None) -> Optional[Path]:
    rp = str(repo)
    common = wbconf.git_common_dir(rp)
    if not common:
        return None
    toplevel = resolve_worktree_toplevel(rp)
    base_for_rel = Path(toplevel) if toplevel else Path(common)
    try:
        r = subprocess.run(
            ["git", "-C", rp, "config", "--path", "--get", "core.hooksPath"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            cand = Path(os.path.expanduser(r.stdout.strip()))
            if not cand.is_absolute():
                cand = base_for_rel / cand
            if ignore_dir is None or os.path.realpath(cand) != os.path.realpath(ignore_dir):
                return cand
    except (OSError, subprocess.SubprocessError):
        pass
    return Path(common) / "hooks"


def _is_our_managed_hook(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > 4096:
            return False
        with open(path, encoding="utf-8", errors="replace") as f:
            content = f.read(4096)
        return _is_valid_managed_hook_text(content)
    except OSError:
        return False


def _is_our_managed_pre_push_wrapper(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > 4096:
            return False
        with open(path, encoding="utf-8", errors="replace") as f:
            content = f.read(4096)
        norm = content.replace("\r\n", "\n")
        lns = norm.split("\n")
        return len(lns) >= 4 and lns[0] == "#!/bin/sh" and lns[1] == HOOK_MARKER and _is_valid_managed_hook_text(content)
    except OSError:
        return False


def _is_active_managed_pre_push(path: Path) -> bool:
    """Require an exact executable `pre-push` wrapper (never a passthrough script) pointing to an existing executable `wb-git-pre-push`."""
    if not _is_our_managed_pre_push_wrapper(path) or not os.access(path, os.X_OK):
        return False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            norm = f.read(4096).replace("\r\n", "\n")
        lns = norm.split("\n")
        toks = shlex.split(lns[-2])
        exe_p = toks[1] if len(toks) >= 2 else ""
        return bool(exe_p and os.path.isfile(exe_p) and os.access(exe_p, os.X_OK))
    except (OSError, ValueError):
        return False


def _wrapper_script(
    pre_push_bin: str,
    chained_name: str = "",
    external_hooks_dir: str = "",
    chained_exec: Optional[bool] = None,
) -> str:
    _reject_control_chars_in_hook_spec(pre_push_bin, "pre-push binary path")
    _reject_control_chars_in_hook_spec(chained_name, "chained backup name")
    _reject_control_chars_in_hook_spec(external_hooks_dir, "external hooks directory")
    rec = chained_name if chained_name else "none"
    lines = [
        "#!/bin/sh",
        HOOK_MARKER,
        f"# wb-chained-backup: {rec}",
    ]
    if rec != "none" and chained_exec is not None:
        lines.append(f"# wb-chained-exec: {'1' if chained_exec else '0'}")
    if external_hooks_dir:
        lines.append(f"# wb-chained-external-dir: {external_hooks_dir}")
    lines.append(f'exec {shlex.quote(pre_push_bin)} run --invoked-hook "$0" -- "$@"')
    lines.append("")
    return NL.join(lines)


def _read_recorded_chained_exec(path: Path) -> Optional[bool]:
    if not _is_our_managed_hook(path):
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(1024)
    except OSError:
        return None
    for ln in head.splitlines():
        if ln.startswith("# wb-chained-exec:"):
            val = ln.split(":", 1)[1].strip()
            if val in ("0", "1"):
                return val == "1"
    return None


def _read_recorded_external_hooks_dir(path: Path) -> Optional[str]:
    if not _is_our_managed_hook(path):
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(1024)
    except OSError:
        return None
    for ln in head.splitlines():
        if ln.startswith("# wb-chained-external-dir:"):
            val = ln.split(":", 1)[1].strip()
            if val:
                return val
    return None


def _read_recorded_chained_backup(path: Path) -> Tuple[bool, Optional[Path]]:
    """Return `(has_recorded_field, recorded_backup_path_or_None)` from our managed wrapper header."""
    if not _is_our_managed_hook(path):
        return False, None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(1024)
    except OSError:
        return False, None
    for ln in head.splitlines():
        if ln.startswith("# wb-chained-backup:"):
            val = ln.split(":", 1)[1].strip()
            if not val or val == "none":
                return True, None
            if "/" not in val and val.startswith("pre-push.wb-chained"):
                return True, path.parent / val
            return True, None
    return False, None


def _passthrough_script(hook_name: str) -> str:
    return NL.join([
        "#!/bin/sh",
        PASSTHROUGH_MARKER,
        'common=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || git rev-parse --git-common-dir 2>/dev/null || true)',
        '[ -n "$common" ] || exit 0',
        f'local_hook="$common/hooks/{hook_name}"',
        'if [ -f "$local_hook" ] && [ -x "$local_hook" ] && [ "$local_hook" != "$0" ]; then',
        '  exec "$local_hook" "$@"',
        'fi',
        'exit 0',
        "",
    ])


def _list_chained_backups(hooks_dir: Path) -> List[Path]:
    """Return all preserved `pre-push.wb-chained*` entries in `hooks_dir` (including dangling symlinks), ordered numerically."""
    numbered: List[Tuple[int, Path]] = []
    if not os.path.isdir(hooks_dir):
        return []
    try:
        with os.scandir(hooks_dir) as it:
            for entry in it:
                nm = entry.name
                if nm == "pre-push.wb-chained":
                    numbered.append((1, hooks_dir / nm))
                elif nm.startswith("pre-push.wb-chained."):
                    suf = nm[len("pre-push.wb-chained."):]
                    if suf.isdigit() and int(suf) >= 2:
                        numbered.append((int(suf), hooks_dir / nm))
    except OSError:
        return []
    numbered.sort(key=lambda pair: pair[0])
    return [p for _idx, p in numbered]


def _next_chained_backup_slot(hooks_dir: Path, existing_backups: Optional[List[Path]] = None) -> Path:
    baks = existing_backups if existing_backups is not None else _list_chained_backups(hooks_dir)
    primary = hooks_dir / "pre-push.wb-chained"
    if not baks and not os.path.lexists(primary):
        return primary
    used = {1}
    for p in baks:
        if p.name.startswith("pre-push.wb-chained."):
            suf = p.name[len("pre-push.wb-chained."):]
            if suf.isdigit():
                used.add(int(suf))
    idx = max(used) + 1
    while os.path.lexists(hooks_dir / f"pre-push.wb-chained.{idx}"):
        idx += 1
    return hooks_dir / f"pre-push.wb-chained.{idx}"


def install_pre_push_hook_at(
    hooks_dir: Path,
    pre_push_bin: str,
    dry: bool = False,
    on_mutated: Optional[Callable[[Path], None]] = None,
    external_hooks_dir: str = "",
) -> Dict[str, Any]:
    """Install workbench `pre-push` wrapper in `hooks_dir`, serialized per canonical `hooks_dir` with no-replace backup creation."""
    lock_ctx = contextlib.nullcontext() if dry else _hold_hooks_dir_lock(hooks_dir)
    with lock_ctx:
        target = hooks_dir / "pre-push"
        if _is_modified_managed_hook(target):
            raise RuntimeError(f"modified workbench hook wrapper conflict at {target}; preserving customized hook untouched")
        dest_bak: Optional[Path] = None
        selected_chained = ""
        selected_chained_exec: Optional[bool] = None
        if _is_our_managed_pre_push_wrapper(target):
            has_rec, rec_p = _read_recorded_chained_backup(target)
            selected_chained_exec = _read_recorded_chained_exec(target)
            if has_rec:
                if rec_p is not None and not os.path.lexists(rec_p):
                    raise RuntimeError(
                        f"recorded chained pre-push backup is missing ({rec_p}); refusing reinstall so missing backup reference is preserved"
                    )
                selected_chained = rec_p.name if rec_p is not None else ""
                if rec_p is not None and selected_chained_exec is None:
                    selected_chained_exec = bool(rec_p.is_file() and os.access(rec_p, os.X_OK))
            else:
                existing_baks = _list_chained_backups(hooks_dir)
                selected_chained = existing_baks[-1].name if existing_baks else ""
                if existing_baks and selected_chained_exec is None:
                    selected_chained_exec = bool(existing_baks[-1].is_file() and os.access(existing_baks[-1], os.X_OK))
        elif os.path.lexists(target):
            selected_chained_exec = bool(target.is_file() and os.access(target, os.X_OK))
            existing_backups = _list_chained_backups(hooks_dir)
            latest_bak = existing_backups[-1] if existing_backups else None
            matches_latest_active = False
            if latest_bak is not None:
                if target.is_symlink() and latest_bak.is_symlink():
                    try:
                        matches_latest_active = (os.readlink(target) == os.readlink(latest_bak))
                    except OSError:
                        matches_latest_active = False
                elif target.is_file() and not target.is_symlink() and latest_bak.is_file() and not latest_bak.is_symlink():
                    target_perm = target.lstat().st_mode & 0o7777
                    bak_perm = latest_bak.lstat().st_mode & 0o7777
                    matches_latest_active = (target_perm == bak_perm) and (target.read_bytes() == latest_bak.read_bytes())
            if matches_latest_active and latest_bak is not None:
                selected_chained = latest_bak.name
            else:
                dest_bak = _next_chained_backup_slot(hooks_dir, existing_backups)
                selected_chained = dest_bak.name

        wrapper_txt = _wrapper_script(
            pre_push_bin,
            selected_chained,
            external_hooks_dir=external_hooks_dir,
            chained_exec=selected_chained_exec if selected_chained else None,
        )
        if not _is_valid_managed_hook_text(wrapper_txt):
            raise RuntimeError(f"generated pre-push wrapper for {target} failed template validation")
        chained_full = str(hooks_dir / selected_chained) if selected_chained else ""
        if dry:
            return {"hook": str(target), "chained": chained_full, "preserved": dest_bak is not None}

        hooks_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_s = tempfile.mkstemp(prefix=".pre-push.", suffix=".tmp", dir=str(hooks_dir))
        tmp = Path(tmp_s)
        payload = wrapper_txt.encode("utf-8")
        try:
            try:
                os.fchmod(fd, 0o600)
                wbconf.write_all_bytes(fd, payload)
                os.fsync(fd)
                os.fchmod(fd, 0o755)
            finally:
                os.close(fd)
            if os.environ.get("WB_SIMULATE_HOOK_WRITE_FAIL") == "1":
                raise OSError("Simulated pre-push wrapper staging failure")

            moved_backup: Optional[Path] = None
            if dest_bak is not None and os.path.lexists(target):
                _create_backup_noreplace("pre-push", dest_bak.name, hooks_dir=hooks_dir)
                moved_backup = dest_bak

            try:
                os.replace(tmp, target)
            except BaseException:
                if moved_backup is not None and os.path.lexists(moved_backup):
                    if not os.path.lexists(target):
                        os.replace(moved_backup, target)
                    else:
                        moved_backup.unlink(missing_ok=True)
                raise
            if moved_backup is not None and on_mutated is not None:
                on_mutated(moved_backup)
            if on_mutated is not None:
                on_mutated(target)
            wbconf.fsync_dir(hooks_dir)
        finally:
            if os.path.lexists(tmp):
                tmp.unlink(missing_ok=True)
        return {"hook": str(target), "chained": chained_full, "preserved": dest_bak is not None}


def uninstall_pre_push_hook_at(
    hooks_dir: Path,
    dry: bool = False,
    recorded_chained: Optional[str] = None,
) -> bool:
    lock_ctx = contextlib.nullcontext() if dry else _hold_hooks_dir_lock(hooks_dir)
    with lock_ctx:
        target = hooks_dir / "pre-push"
        if _is_modified_managed_hook(target):
            raise RuntimeError(f"modified workbench hook wrapper conflict at {target}; preserving customized hook untouched")
        backups = _list_chained_backups(hooks_dir)
        has_managed = _is_our_managed_pre_push_wrapper(target)
        explicit_rec: Optional[Path] = None
        has_explicit_rec = False
        if recorded_chained is not None:
            has_explicit_rec = True
            if recorded_chained and recorded_chained != "none" and "/" not in recorded_chained and recorded_chained.startswith("pre-push.wb-chained"):
                explicit_rec = hooks_dir / recorded_chained

        if has_managed:
            has_rec, rec_p = _read_recorded_chained_backup(target)
            if not has_rec and has_explicit_rec:
                has_rec = True
                rec_p = explicit_rec
            if has_rec and rec_p is not None and not os.path.lexists(rec_p):
                raise RuntimeError(
                    f"recorded chained pre-push backup is missing ({rec_p}); retaining wrapper at {target} and registry entry for recovery"
                )
            if dry:
                return True
            restore_src: Optional[Path] = None
            if has_rec:
                if rec_p is not None and os.path.lexists(rec_p):
                    restore_src = rec_p
            elif backups:
                restore_src = backups[-1]
            if restore_src is not None:
                os.replace(restore_src, target)
            else:
                target.unlink()
            wbconf.fsync_dir(hooks_dir)
            return True
        if explicit_rec is not None and not os.path.lexists(explicit_rec) and not os.path.lexists(target):
            raise RuntimeError(
                f"recorded chained pre-push backup is missing ({explicit_rec}); retaining registry entry for recovery"
            )
        if dry:
            return bool(explicit_rec is not None and os.path.lexists(explicit_rec))
        if explicit_rec is not None and os.path.lexists(explicit_rec) and not os.path.lexists(target):
            os.replace(explicit_rec, target)
            wbconf.fsync_dir(hooks_dir)
            return True
        return False


def _git_env_for_home(home_dir: Path) -> Dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    if "XDG_CONFIG_HOME" not in env:
        env["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    return env


def resolve_global_configured_hooks_dir(home_dir: Path) -> Tuple[str, Optional[Path]]:
    """Read effective user-global `core.hooksPath` across both XDG (`$XDG_CONFIG_HOME/git/config`)
    and `~/.gitconfig` in Git precedence order (including `--includes`).

    Returns `(raw_value, absolute_path_or_None)`. Raises `RuntimeError` if Git config lookup fails
    with an error code other than `1` (key absent).
    """
    git_env = _git_env_for_home(home_dir)
    xdg_root = Path(os.path.expanduser(git_env.get("XDG_CONFIG_HOME") or str(home_dir / ".config")))
    cfg_files = [xdg_root / "git" / "config", home_dir / ".gitconfig"]
    raw_val = ""
    for cf in cfg_files:
        if not cf.exists() and not cf.is_symlink():
            continue
        try:
            r = subprocess.run(
                ["git", "config", "--file", str(cf), "--includes", "--get-all", "core.hooksPath"],
                capture_output=True, text=True, env=git_env, timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"git config --file {cf} core.hooksPath failed: {exc}") from exc
        if r.returncode == 1 and not (r.stderr or "").strip():
            continue
        if r.returncode != 0:
            raise RuntimeError(
                f"git config --file {cf} core.hooksPath failed (exit {r.returncode}): {(r.stderr or r.stdout).strip()}"
            )
        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
        if lines:
            raw_val = lines[-1]
    if not raw_val:
        return "", None
    expanded = os.path.expanduser(raw_val)
    return raw_val, (Path(expanded) if os.path.isabs(expanded) else None)


def inspect_global_pre_push_hook(home_dir: Optional[Path] = None, timeout: float = 0.25) -> str:
    """Zero-subprocess verification that global `core.hooksPath` exists and carries an executable workbench `pre-push` wrapper."""
    h = home_dir if home_dir is not None else Path(os.path.expanduser("~"))
    xdg_root = Path(os.path.expanduser(os.environ.get("XDG_CONFIG_HOME") or str(h / ".config")))
    xdg_cfg = xdg_root / "git" / "config"
    home_cfg = h / ".gitconfig"
    raw_val: Optional[str] = None
    needs_lookup = False
    for cf in (xdg_cfg, home_cfg):
        if cf.is_file():
            found, has_inc = _parse_local_git_config_hooks_path(str(cf))
            if found is not None:
                raw_val = found
            if has_inc:
                needs_lookup = True
    if needs_lookup:
        if timeout <= 0:
            return ""
        git_env = _git_env_for_home(h)
        for cf in (xdg_cfg, home_cfg):
            if not cf.is_file():
                continue
            try:
                r = subprocess.run(
                    ["git", "config", "--file", str(cf), "--includes", "--get-all", "core.hooksPath"],
                    capture_output=True, text=True, env=git_env, timeout=timeout,
                )
                lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
                if r.returncode == 0 and lines:
                    raw_val = lines[-1]
            except subprocess.TimeoutExpired:
                return "[deferred: use --deep]"
            except (OSError, subprocess.SubprocessError):
                pass
    if not raw_val:
        return "UNGATED GLOBAL HOOKS: global core.hooksPath is not configured (run ./install.sh)"
    expanded = os.path.expanduser(raw_val)
    if not os.path.isabs(expanded):
        return f"UNGATED GLOBAL HOOKS: global core.hooksPath is relative ({raw_val!r})"
    gabs = Path(expanded)
    if not _is_active_managed_pre_push(gabs / "pre-push"):
        return f"UNGATED GLOBAL HOOKS: {gabs / 'pre-push'} is missing or non-executable (run ./install.sh)"
    return ""


def hook_inventory_paths_for_dir(hooks_dir: Path) -> List[Path]:
    """Return `pre-push`, all existing `pre-push.wb-chained*` backups, plus the next backup slot."""
    backups = _list_chained_backups(hooks_dir)
    next_slot = _next_chained_backup_slot(hooks_dir, backups)
    return [hooks_dir / "pre-push"] + backups + [next_slot]


def _global_wrapped_registry_path(share_dir: Path) -> Path:
    return share_dir / "git-hooks-wrapped.json"


def _load_tracked_global_wrapped_entries(share_dir: Path) -> List[Dict[str, str]]:
    reg_p = _global_wrapped_registry_path(share_dir)
    if reg_p.is_symlink():
        raise RuntimeError(f"refused symlinked global wrapped hooks registry: {reg_p}")
    if not reg_p.exists():
        return []
    try:
        doc = json.loads(reg_p.read_text(encoding="utf-8"))
        if not isinstance(doc, list):
            raise ValueError("global wrapped hooks registry must be a JSON list")
        out: List[Dict[str, str]] = []
        for item in doc:
            if isinstance(item, str) and item:
                out.append({"hooks_dir": item})
            elif isinstance(item, dict) and isinstance(item.get("hooks_dir"), str) and item["hooks_dir"]:
                entry: Dict[str, str] = {"hooks_dir": str(item["hooks_dir"])}
                if isinstance(item.get("chained_backup"), str) and item["chained_backup"]:
                    entry["chained_backup"] = str(item["chained_backup"])
                out.append(entry)
            else:
                raise ValueError("invalid global wrapped hooks registry entry")
        return out
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"corrupted global wrapped hooks registry {reg_p}: {exc}") from exc


def load_tracked_global_wrapped_dirs(share_dir: Path) -> List[str]:
    return [e["hooks_dir"] for e in _load_tracked_global_wrapped_entries(share_dir)]


def _record_global_wrapped_dir(
    share_dir: Path,
    hooks_dir: Path,
    chained_backup: str = "none",
    on_mutated: Optional[Callable[[Path], None]] = None,
) -> List[str]:
    reg_p = _global_wrapped_registry_path(share_dir)
    entries = _load_tracked_global_wrapped_entries(share_dir)
    real_d = os.path.realpath(str(hooks_dir))
    rec_cb = chained_backup if chained_backup else "none"
    found = False
    mutated = False
    for e in entries:
        if e["hooks_dir"] == real_d:
            found = True
            if e.get("chained_backup") != rec_cb:
                e["chained_backup"] = rec_cb
                mutated = True
            break
    if not found:
        entries.append({"hooks_dir": real_d, "chained_backup": rec_cb})
        mutated = True
    if mutated:
        share_dir.mkdir(parents=True, exist_ok=True)
        wbconf.atomic_write_json(reg_p, entries, fsync_parent=True)
        if on_mutated is not None:
            on_mutated(reg_p)
    return [e["hooks_dir"] for e in entries]


def install_global_git_hooks(
    home_dir: Path,
    share_dir: Path,
    pre_push_bin: str,
    dry: bool = False,
    on_mutated: Optional[Callable[[Path], None]] = None,
) -> Dict[str, Any]:
    """Configure global `core.hooksPath` safely via Git, or wrap an existing absolute user `core.hooksPath`."""
    gitconfig = home_dir / ".gitconfig"
    gdir = managed_git_hooks_dir(share_dir)
    git_env = _git_env_for_home(home_dir)
    xdg_root = Path(os.path.expanduser(git_env.get("XDG_CONFIG_HOME") or str(home_dir / ".config")))
    xdg_gitconfig = xdg_root / "git" / "config"

    existing_raw, existing_abs = resolve_global_configured_hooks_dir(home_dir)
    if existing_raw:
        if existing_abs is None:
            raise RuntimeError(
                f"global core.hooksPath is relative ({existing_raw!r}); set an absolute core.hooksPath "
                "or unset it so workbench pre-push enforcement applies deterministically across repositories"
            )
        if os.path.realpath(existing_abs) != os.path.realpath(gdir):
            info = install_pre_push_hook_at(existing_abs, pre_push_bin, dry=dry, on_mutated=on_mutated)
            rec_cb = Path(info["chained"]).name if info.get("chained") else "none"
            tracked_w = (
                load_tracked_global_wrapped_dirs(share_dir)
                if dry
                else _record_global_wrapped_dir(share_dir, existing_abs, chained_backup=rec_cb, on_mutated=on_mutated)
            )
            return {
                "mode": "wrapped-existing",
                "hooks_dir": str(existing_abs),
                "wrapped_dirs": tracked_w,
                "chained_backup": rec_cb,
                "gitconfig": str(gitconfig),
                "detail": info,
            }

    for cfg_cand in (gitconfig, xdg_gitconfig):
        if cfg_cand.is_symlink():
            raise RuntimeError(
                f"refused writing through symlinked Git config {cfg_cand} (-> {os.path.realpath(cfg_cand)}); "
                "configure core.hooksPath explicitly in your dotfiles or replace the symlink with a regular file"
            )

    if not dry:
        gdir.mkdir(parents=True, exist_ok=True)
        install_pre_push_hook_at(gdir, pre_push_bin, dry=False, on_mutated=on_mutated)
        pending_swaps: List[Tuple[Path, Path]] = []
        try:
            for hname in PASSTHROUGH_CLIENT_HOOKS:
                hp = gdir / hname
                data = _passthrough_script(hname).encode("utf-8")
                if hp.is_file() and not hp.is_symlink() and os.access(hp, os.X_OK):
                    try:
                        if hp.read_bytes() == data:
                            continue
                    except OSError:
                        pass
                if not os.path.lexists(hp) or _is_our_managed_hook(hp):
                    pfd, ptmp_s = tempfile.mkstemp(prefix=f".{hname}.", suffix=".tmp", dir=str(gdir))
                    tmp = Path(ptmp_s)
                    try:
                        os.fchmod(pfd, 0o600)
                        wbconf.write_all_bytes(pfd, data)
                        os.fsync(pfd)
                        os.fchmod(pfd, 0o755)
                    except BaseException:
                        os.close(pfd)
                        tmp.unlink(missing_ok=True)
                        raise
                    os.close(pfd)
                    pending_swaps.append((tmp, hp))
            for tmp, hp in pending_swaps:
                os.replace(tmp, hp)
                if on_mutated is not None:
                    on_mutated(hp)
        finally:
            for tmp_left, _hp_left in pending_swaps:
                if os.path.lexists(tmp_left):
                    tmp_left.unlink(missing_ok=True)
        if pending_swaps:
            wbconf.fsync_dir(gdir)
        for legacy_h in NON_PASSTHROUGH_SPECIAL_HOOKS:
            lp = gdir / legacy_h
            if _is_our_managed_hook(lp):
                lp.unlink()
                if on_mutated is not None:
                    on_mutated(lp)
        rc_cfg = subprocess.run(
            ["git", "config", "--file", str(gitconfig), "core.hooksPath", str(gdir)],
            capture_output=True, text=True, env=git_env, timeout=5,
        )
        if rc_cfg.returncode != 0:
            raise RuntimeError(f"git config core.hooksPath failed: {(rc_cfg.stderr or rc_cfg.stdout).strip()}")
        if on_mutated is not None:
            on_mutated(gitconfig)

    return {
        "mode": "global-hooks-path",
        "hooks_dir": str(gdir),
        "gitconfig": str(gitconfig),
    }


def uninstall_global_git_hooks(home_dir: Path, share_dir: Path, state_entry: Optional[Dict[str, Any]] = None) -> None:
    gitconfig = home_dir / ".gitconfig"
    gdir = managed_git_hooks_dir(share_dir)
    git_env = _git_env_for_home(home_dir)
    mode = (state_entry or {}).get("mode")
    recorded_dir = (state_entry or {}).get("hooks_dir")
    wrapped_entries = _load_tracked_global_wrapped_entries(share_dir)
    wrapped_rec_map: Dict[str, Optional[str]] = {e["hooks_dir"]: e.get("chained_backup") for e in wrapped_entries}
    wrapped_candidates: List[str] = [e["hooks_dir"] for e in wrapped_entries]
    for extra_w in (state_entry or {}).get("wrapped_dirs") or []:
        if isinstance(extra_w, str) and extra_w and extra_w not in wrapped_candidates:
            wrapped_candidates.append(extra_w)
    if mode == "wrapped-existing" and isinstance(recorded_dir, str) and recorded_dir:
        if recorded_dir not in wrapped_candidates:
            wrapped_candidates.append(recorded_dir)
        if recorded_dir not in wrapped_rec_map and isinstance((state_entry or {}).get("chained_backup"), str):
            wrapped_rec_map[recorded_dir] = str((state_entry or {})["chained_backup"])

    remaining_wrapped: List[Dict[str, str]] = []
    wrap_failures: List[str] = []
    for wd_s in wrapped_candidates:
        wd_p = Path(wd_s)
        rec_cb_w = wrapped_rec_map.get(wd_s)
        rem_item: Dict[str, str] = {"hooks_dir": wd_s}
        if rec_cb_w:
            rem_item["chained_backup"] = rec_cb_w
        if not wd_p.is_dir():
            wrap_failures.append(f"wrapped global hooks directory unavailable: {wd_p}")
            remaining_wrapped.append(rem_item)
            continue
        try:
            uninstall_pre_push_hook_at(wd_p, recorded_chained=rec_cb_w)
        except (OSError, RuntimeError) as exc:
            wrap_failures.append(f"{wd_p}: {exc}")
            remaining_wrapped.append(rem_item)
    wreg_p = _global_wrapped_registry_path(share_dir)
    if remaining_wrapped:
        share_dir.mkdir(parents=True, exist_ok=True)
        wbconf.atomic_write_json(wreg_p, remaining_wrapped, fsync_parent=True)
    elif wreg_p.exists():
        wreg_p.unlink(missing_ok=True)
    if wrap_failures:
        raise RuntimeError("failed restoring wrapped global hooks: " + "; ".join(wrap_failures))

    points_to_gdir = False
    if gitconfig.exists() or gitconfig.is_symlink():
        raw_cur = _git_config_get_strict(["git", "config", "--file", str(gitconfig), "--get", "core.hooksPath"], git_env)
        cur = os.path.expanduser(raw_cur) if raw_cur else ""
        if cur and os.path.realpath(cur) == os.path.realpath(gdir):
            points_to_gdir = True

    has_user_hooks = False
    if gdir.is_dir():
        has_user_hooks = any(not _is_our_managed_hook(child) for child in gdir.iterdir())

    if points_to_gdir and not has_user_hooks:
        if gitconfig.is_symlink():
            raise RuntimeError(f"refused modifying symlinked Git config {gitconfig}")
        try:
            r_un = subprocess.run(
                ["git", "config", "--file", str(gitconfig), "--unset", "core.hooksPath"],
                capture_output=True, text=True, env=git_env, timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"git config --unset core.hooksPath failed: {exc}") from exc
        if r_un.returncode not in (0, 5):
            raise RuntimeError(
                f"git config --unset core.hooksPath failed (exit {r_un.returncode}): {(r_un.stderr or r_un.stdout).strip()}"
            )
        raw_rem = _git_config_get_strict(["git", "config", "--file", str(gitconfig), "--get", "core.hooksPath"], git_env)
        if raw_rem:
            rem = os.path.expanduser(raw_rem)
            if os.path.realpath(rem) == os.path.realpath(gdir):
                raise RuntimeError("global core.hooksPath still points to managed git-hooks dir after --unset")

    if gdir.is_dir():
        uninstall_pre_push_hook_at(gdir)
        if not (has_user_hooks and points_to_gdir):
            for child in list(gdir.iterdir()):
                if _is_our_managed_hook(child):
                    try:
                        child.unlink()
                    except OSError:
                        pass
            try:
                gdir.rmdir()
            except OSError:
                pass


def _verify_and_discover_chained_pre_push_hooks(
    repo: str,
    invoked_hook: Optional[str] = None,
) -> Tuple[List[Path], Optional[str]]:
    """Return `(active_chained_hooks, missing_backup_integrity_error_or_None)`."""
    candidates: List[Path] = []
    invoked_real = os.path.realpath(invoked_hook) if invoked_hook else ""
    delegate_to_repo_local = True
    def _resolve_ext_hook_spec(spec_s: str) -> Path:
        exp_s = os.path.expanduser(spec_s)
        if os.path.isabs(exp_s):
            return Path(exp_s)
        inv_top = resolve_worktree_toplevel(repo)
        return (Path(inv_top) / exp_s) if inv_top else (Path(repo) / exp_s)

    def _validate_recorded_backup(wrapper_p: Path, rec_p: Path) -> Optional[str]:
        if not os.path.lexists(rec_p) or (rec_p.is_symlink() and not rec_p.exists()):
            return (
                f"[wb-pre-push] BLOCKED push: recorded chained pre-push backup is missing ({rec_p}); "
                f"restore {rec_p} or reinstall your pre-push hook before pushing."
            )
        if not rec_p.is_file():
            return (
                f"[wb-pre-push] BLOCKED push: recorded chained pre-push backup is not a regular file ({rec_p}); "
                f"restore {rec_p} or reinstall your pre-push hook before pushing."
            )
        if _read_recorded_chained_exec(wrapper_p) is True and not os.access(rec_p, os.X_OK):
            return (
                f"[wb-pre-push] BLOCKED push: recorded executable chained pre-push backup lost execute permission ({rec_p}); "
                f"restore `chmod +x {rec_p}` or reinstall your pre-push hook before pushing."
            )
        return None

    if invoked_hook:
        ih = Path(invoked_hook)
        ext_spec = _read_recorded_external_hooks_dir(ih)
        has_rec, rec_p = _read_recorded_chained_backup(ih)
        if has_rec:
            if rec_p is not None:
                berr = _validate_recorded_backup(ih, rec_p)
                if berr:
                    return [], berr
                candidates.append(rec_p)
        elif ext_spec is None:
            ih_backups = _list_chained_backups(ih.parent)
            if ih_backups:
                candidates.append(ih_backups[-1])
        if ext_spec is not None:
            candidates.append(_resolve_ext_hook_spec(ext_spec) / "pre-push")
            delegate_to_repo_local = False
        else:
            managed_gdir = os.path.realpath(managed_git_hooks_dir())
            if os.path.realpath(ih.parent) != managed_gdir:
                delegate_to_repo_local = False

    if delegate_to_repo_local:
        common = wbconf.git_common_dir(repo)
        if common:
            ch_dir = Path(common) / "hooks"
            if _is_our_managed_hook(ch_dir / "pre-push"):
                ext_cspec = _read_recorded_external_hooks_dir(ch_dir / "pre-push")
                has_crec, crec_p = _read_recorded_chained_backup(ch_dir / "pre-push")
                if has_crec:
                    if crec_p is not None:
                        berr_c = _validate_recorded_backup(ch_dir / "pre-push", crec_p)
                        if berr_c:
                            return [], berr_c
                        candidates.append(crec_p)
                elif ext_cspec is None:
                    ch_baks = _list_chained_backups(ch_dir)
                    if ch_baks:
                        candidates.append(ch_baks[-1])
                if ext_cspec is not None:
                    candidates.append(_resolve_ext_hook_spec(ext_cspec) / "pre-push")
            else:
                candidates.append(ch_dir / "pre-push")

    out: List[Path] = []
    seen: Set[str] = set()
    for cand in candidates:
        if not cand.is_file():
            continue
        real_c = os.path.realpath(cand)
        if real_c == invoked_real or real_c in seen:
            continue
        if _is_our_managed_hook(cand):
            continue
        if not os.access(cand, os.X_OK):
            continue
        seen.add(real_c)
        out.append(cand)
    return out, None


def discover_chained_pre_push_hooks(repo: str, invoked_hook: Optional[str] = None) -> List[Path]:
    """Return active non-workbench `pre-push` hook(s) to delegate to, preserving native Git precedence."""
    hooks, _err = _verify_and_discover_chained_pre_push_hooks(repo, invoked_hook=invoked_hook)
    return hooks


def _invoke_chained_hook_preserving_basename(
    ch: Path,
    hook_cli_args: List[str],
    stdin_bytes: bytes,
    repo: str,
    env: Optional[Dict[str, str]],
) -> int:
    """Execute `ch` under its original `<parent>/<dir>/pre-push` hierarchy from executable user state (never `/tmp`)."""
    if ch.name == "pre-push":
        r = subprocess.run([str(ch)] + list(hook_cli_args), input=stdin_bytes, cwd=repo, env=env)
        return r.returncode
    src_dir = ch.parent.resolve()
    src_parent = src_dir.parent
    exec_root = wbconf.state_dir("hook-exec")
    os.chmod(exec_root, 0o700)
    with tempfile.TemporaryDirectory(prefix=".run-", dir=exec_root) as root_raw:
        root_dir = Path(root_raw)
        os.chmod(root_dir, 0o700)
        dir_seg = src_dir.name or "hooks"
        if src_parent != src_dir:
            try:
                for p_sib in src_parent.iterdir():
                    if p_sib.name == dir_seg:
                        continue
                    lp1 = root_dir / p_sib.name
                    if not lp1.exists() and not lp1.is_symlink():
                        lp1.symlink_to(p_sib.resolve() if not p_sib.is_symlink() else os.path.abspath(str(p_sib)))
            except OSError:
                pass
        disp_dir = root_dir / dir_seg
        disp_dir.mkdir(mode=0o700, exist_ok=True)
        exec_target = disp_dir / "pre-push"
        shutil.copy2(ch, exec_target)
        os.chmod(exec_target, (ch.stat().st_mode & 0o777) | 0o700)
        try:
            for sib in src_dir.iterdir():
                if sib.name == "pre-push" or sib.name.startswith(("pre-push.wb-chained", ".pre-push.")):
                    continue
                lp2 = disp_dir / sib.name
                if not lp2.exists() and not lp2.is_symlink():
                    lp2.symlink_to(sib.resolve() if not sib.is_symlink() else os.path.abspath(str(sib)))
        except OSError:
            pass
        r = subprocess.run([str(exec_target)] + list(hook_cli_args), input=stdin_bytes, cwd=repo, env=env)
        return r.returncode


def run_pre_push_with_chaining(
    repo: str,
    hook_cli_args: List[str],
    stdin_bytes: bytes,
    invoked_hook: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, List[str]]:
    """Run workbench pre-push gate first; only invoke chained hooks when the workbench gate passes, stopping on first failure."""
    wb_rc, messages = evaluate_workbench_pre_push(repo, stdin_bytes, env=env)
    if wb_rc != 0:
        return wb_rc, messages
    chained_hooks, integrity_err = _verify_and_discover_chained_pre_push_hooks(repo, invoked_hook=invoked_hook)
    if integrity_err:
        messages.append(integrity_err)
        return 1, messages
    for ch in chained_hooks:
        try:
            rc_ch = _invoke_chained_hook_preserving_basename(ch, hook_cli_args, stdin_bytes, repo, env)
            if rc_ch != 0:
                return rc_ch, messages
        except OSError as exc:
            messages.append(f"[wb-pre-push] Failed executing chained hook {ch}: {exc}")
            return 1, messages
    return 0, messages
