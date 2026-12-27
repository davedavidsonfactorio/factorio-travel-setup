#!/usr/bin/env python3
"""Portable installer for factorio-travel-setup (Ubuntu/Linux + macOS).

Usage:
  ./install.sh [install] [--harnesses antigravity,codex] [--symlink] [--systemd] [--dry-run]
  ./install.sh check
  ./install.sh uninstall
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

try:
    import fcntl
except ImportError:
    fcntl = None

NL = chr(10)
REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO / "lib"))

import wbclean
import wbconf
import wbverify
from adapters import antigravity as antigravity_adapter
from adapters import claude as claude_adapter
from adapters import codex as codex_adapter
from adapters import gemini as gemini_adapter

BLOCK_BEGIN = "<!-- factorio-workbench: begin -->"
BLOCK_END = "<!-- factorio-workbench: end -->"


def home() -> Path:
    return Path(os.path.expanduser("~"))


def install_paths() -> Dict[str, Path]:
    h = home()
    share = h / ".local" / "share" / "factorio-workbench"
    return {
        "bin": h / ".local" / "bin",
        "share": share,
        "lib": share / "lib",
        "hooks": share / "hooks",
        "state": share / "state",
        "manifest": share / "install-state.json",
        "config": Path(wbconf.config_path()),
        "claude_dir": h / ".claude",
        "claude_md": h / ".claude" / "CLAUDE.md",
        "claude_settings": h / ".claude" / "settings.json",
        "claude_skills": h / ".claude" / "skills",
        "agents_skills": h / ".agents" / "skills",
        "systemd_user": h / ".config" / "systemd" / "user",
    }


def lab_dir(cfg: dict) -> Path:
    """factorio-agent-lab checkout: $FACTORIO_AGENT_LAB_DIR, else <code_dir>/factorio-agent-lab."""
    explicit = os.environ.get("FACTORIO_AGENT_LAB_DIR")
    if explicit:
        return Path(os.path.expanduser(explicit))
    return Path(os.path.expanduser(str(cfg.get("code_dir") or "~/code"))) / "factorio-agent-lab"


def codex_dir(cfg: dict) -> Path:
    ch = cfg.get("codex_home") or os.environ.get("CODEX_HOME") or "~/.codex"
    return Path(os.path.expanduser(str(ch)))


def antigravity_dir() -> Path:
    return home() / ".gemini"


def gemini_dir(cfg: dict) -> Path:
    gh = cfg.get("gemini_home") or os.environ.get("GEMINI_CLI_HOME") or "~"
    return Path(os.path.expanduser(str(gh))) / ".gemini"


_ACTIVE_POST_STATES: Optional[Dict[str, dict]] = None
_ACTIVE_DISPLACED_BACKUPS: Optional[Dict[str, str]] = None
_ACTIVE_PRE_SNAPSHOT: Optional[Dict[str, dict]] = None
_ACTIVE_BEFORE_REPLACE_HOOK = None
_ACTIVE_JOURNAL_WAL_PATH: Optional[Path] = None


class _CorruptRecoveryBundleError(RuntimeError):
    pass


_FSYNC_SHARED_BASENAMES = frozenset({
    ".gitconfig", "config", "GEMINI.md", "AGENTS.md", "CLAUDE.md",
    "settings.json", "hooks.json", "config.toml", ".gitignore", "config.json",
})


def _append_journal_wal(entry,fsync_disk=False):
 if _ACTIVE_JOURNAL_WAL_PATH is None:return
 _a=(json.dumps(entry)+NL).encode('utf-8');fd=os.open(str(_ACTIVE_JOURNAL_WAL_PATH),os.O_WRONLY|os.O_CREAT|os.O_APPEND|getattr(os,'O_NOFOLLOW',0),384)
 try:
  wbconf.write_all_bytes(fd,_a)
  if fsync_disk:os.fsync(fd)
 finally:os.close(fd)


def _record_mutation_intent(path,expected_snap,force_fsync=False):
 ap=os.path.abspath(str(path))
 if _ACTIVE_POST_STATES is not None:_ACTIVE_POST_STATES[ap]=expected_snap
 _append_journal_wal({'op':'post','path':ap,'snap':_encode_snap_json(expected_snap)},fsync_disk=force_fsync or os.path.basename(ap)in _FSYNC_SHARED_BASENAMES)


def _record_displacement_intent(dst,old_dir,expected_snap):
 ap=os.path.abspath(str(dst));ab=os.path.abspath(str(old_dir))
 if _ACTIVE_POST_STATES is not None:_ACTIVE_POST_STATES[ap]=expected_snap
 if _ACTIVE_DISPLACED_BACKUPS is not None:_ACTIVE_DISPLACED_BACKUPS[ap]=ab
 _append_journal_wal({'op':'displace','path':ap,'backup':ab,'snap':_encode_snap_json(expected_snap)},fsync_disk=True)


def _record_hook_before_mutate(dst,staged_src):
 _a=_snapshot_single_path(staged_src)if staged_src is not None else{'kind':'absent'};_record_mutation_intent(dst,_a,force_fsync=True)


def _record_post_state(path):
 if _ACTIVE_POST_STATES is not None:
  ap=os.path.abspath(str(path));_a=_snapshot_single_path(Path(ap));_b=_ACTIVE_POST_STATES.get(ap);_ACTIVE_POST_STATES[ap]=_a
  if _b!=_a:_append_journal_wal({'op':'post','path':ap,'snap':_encode_snap_json(_a)},fsync_disk=os.path.basename(ap)in _FSYNC_SHARED_BASENAMES)


def _assert_shared_config_unchanged(path):
 if _ACTIVE_PRE_SNAPSHOT is None:return
 ap=os.path.abspath(str(path))
 if _ACTIVE_POST_STATES is not None and ap in _ACTIVE_POST_STATES:_a=_ACTIVE_POST_STATES.get(ap)
 else:_a=_ACTIVE_PRE_SNAPSHOT.get(ap)
 if _a is not None and _snapshot_single_path(Path(ap))!=_a:raise RuntimeError(f'concurrent user modification detected on shared configuration file {path} during installation; aborting and rolling back to preserve user edits')


def _maybe_simulate_concurrent_edit(path):
 if _ACTIVE_BEFORE_REPLACE_HOOK is not None:_ACTIVE_BEFORE_REPLACE_HOOK(path)


def _check_unmanaged_dir_entries(src,dst):
 if not dst.is_dir()or dst.is_symlink():return None
 if not src.is_dir():
  for ch in sorted(dst.iterdir(),key=lambda x:x.name):return ch.name
  return None
 for _e,_h,_g in os.walk(dst,followlinks=False):
  _a=Path(_e).relative_to(dst);_b=src/_a if str(_a)!='.' else src
  for _c in sorted(_h):
   dp=Path(_e)/_c;_f=str(_a/_c if str(_a)!='.' else Path(_c))
   if dp.is_symlink()or not(_b/_c).is_dir():return _f
  for _d in sorted(_g):
   fp=Path(_e)/_d;_f=str(_a/_d if str(_a)!='.' else Path(_d))
   if fp.is_symlink()or not(_b/_d).is_file():return _f
 return None

def _place(src:Path,dst:Path,symlink:bool,executable:bool,dry:bool) ->None:
 unmgd=_check_unmanaged_dir_entries(src,dst)
 if unmgd is not None:raise OSError(f'refusing to overwrite directory {dst} containing unmanaged entry {unmgd!r}; move or remove custom files first')
 if dry:
  print(f"  [dry] {'link' if symlink else 'copy'} {dst} <- {src}");return
 dst.parent.mkdir(parents=True,exist_ok=True);sim_fail=os.environ.get("WB_SIMULATE_WRITE_FAIL")or ""

 if symlink:
  tmp_link=dst.parent/f".{dst.name}.{os.getpid()}.lnktmp"
  if tmp_link.is_symlink()or tmp_link.exists():_remove_existing_path(tmp_link)
  tmp_link.symlink_to(src)
  try:
   if dst.is_dir()and not dst.is_symlink():
    old_dir=dst.parent/f".{dst.name}.{os.getpid()}.old"
    if old_dir.exists()or old_dir.is_symlink():_remove_existing_path(old_dir)
    exp_lnk_snap=_snapshot_single_path(tmp_link);_record_displacement_intent(dst,old_dir,exp_lnk_snap);os.replace(dst,old_dir)
    try:
     if sim_fail=="symlink_swap":raise OSError("Simulated symlink swap failure after moving directory aside")
     os.replace(tmp_link,dst);_record_post_state(dst)
    except BaseException:
     if(old_dir.exists()or old_dir.is_symlink())and not dst.exists():os.replace(old_dir,dst)
     raise
    if old_dir.exists()or old_dir.is_symlink():_remove_existing_path(old_dir)
   else:
    _record_mutation_intent(dst,_snapshot_single_path(tmp_link));os.replace(tmp_link,dst);_record_post_state(dst)
  finally:
   if tmp_link.is_symlink()or tmp_link.exists():_remove_existing_path(tmp_link)
  return

 if src.is_dir():
  tmp_dir=dst.parent/f".{dst.name}.{os.getpid()}.dirtmp"
  if tmp_dir.exists()or tmp_dir.is_symlink():_remove_existing_path(tmp_dir)
  try:
   shutil.copytree(src,tmp_dir)
   if sim_fail=="copytree":raise OSError("Simulated copytree failure before swap")
   old_dir=dst.parent/f".{dst.name}.{os.getpid()}.old"
   if old_dir.exists()or old_dir.is_symlink():_remove_existing_path(old_dir)
   exp_dir_snap=_snapshot_single_path(tmp_dir);had_existing=dst.exists()or dst.is_symlink()
   if had_existing:
    _record_displacement_intent(dst,old_dir,exp_dir_snap);os.replace(dst,old_dir)
   else:_record_mutation_intent(dst,exp_dir_snap)
   try:
    if sim_fail=="swap_after_move":raise OSError("Simulated swap failure after moving dst aside")
    os.replace(tmp_dir,dst);_record_post_state(dst)
   except BaseException:
    if had_existing and(old_dir.exists()or old_dir.is_symlink())and not dst.exists():os.replace(old_dir,dst)
    raise
   if old_dir.exists()or old_dir.is_symlink():_remove_existing_path(old_dir)
  finally:
   if tmp_dir.exists()or tmp_dir.is_symlink():_remove_existing_path(tmp_dir)
  return

 tfd_p,tmp_p_s=tempfile.mkstemp(prefix=f".{dst.name}.",suffix=".tmp",dir=str(dst.parent));os.close(tfd_p);tmp_file=Path(tmp_p_s)
 try:
  shutil.copy2(src,tmp_file)
  if sim_fail=="copy2":raise OSError("Simulated copy2 failure before swap")
  if executable:tmp_file.chmod(tmp_file.stat().st_mode|stat.S_IXUSR|stat.S_IXGRP|stat.S_IXOTH)
  if dst.is_dir()and not dst.is_symlink():
   old_dir=dst.parent/f".{dst.name}.{os.getpid()}.old"
   if old_dir.exists()or old_dir.is_symlink():_remove_existing_path(old_dir)
   exp_file_snap=_snapshot_single_path(tmp_file);_record_displacement_intent(dst,old_dir,exp_file_snap);os.replace(dst,old_dir)
   try:
    os.replace(tmp_file,dst);_record_post_state(dst)
   except BaseException:
    os.replace(old_dir,dst);raise
   _remove_existing_path(old_dir)
  else:
   _record_mutation_intent(dst,_snapshot_single_path(tmp_file));os.replace(tmp_file,dst);_record_post_state(dst)
 finally:
  if os.path.lexists(tmp_file):_remove_existing_path(tmp_file)


def _upsert_block(path: Path, body: str, dry: bool) -> None:
    if path.is_symlink():
        raise RuntimeError(f"refusing to write through symlinked configuration file: {path}")
    if not dry:
        _assert_shared_config_unchanged(path)
    block = BLOCK_BEGIN + NL + body.rstrip() + NL + BLOCK_END + NL
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    orig_mode = (path.lstat().st_mode & 0o777) if path.exists() else None
    if BLOCK_BEGIN in existing and BLOCK_END in existing:
        pre, rest = existing.split(BLOCK_BEGIN, 1)
        _, post = rest.split(BLOCK_END, 1)
        updated = pre + block + post.lstrip(NL)
    else:
        if not existing:
            sep = ""
        elif existing.endswith(NL + NL):
            sep = ""
        elif existing.endswith(NL):
            sep = NL
        else:
            sep = NL + NL
        updated = existing + sep + block
    if dry:
        print(f"  [dry] update marked block in {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    target_mode = orig_mode if orig_mode is not None else 0o600
    tfd, tmp_s = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_s)
    try:
        try:
            os.fchmod(tfd, 0o600)
            wbconf.write_all_bytes(tfd, updated.encode("utf-8"))
            os.fsync(tfd)
            os.fchmod(tfd, target_mode)
        finally:
            os.close(tfd)
        if os.environ.get("WB_SIMULATE_WRITE_FAIL") == "upsert_write":
            raise OSError("Simulated _upsert_block write failure before swap")
        _maybe_simulate_concurrent_edit(path)
        if path.is_symlink():
            raise RuntimeError(f"refusing to write through symlinked configuration file: {path}")
        _assert_shared_config_unchanged(path)
        _record_mutation_intent(path, _snapshot_single_path(tmp))
        os.replace(tmp, path)
        _record_post_state(path)
    finally:
        if os.path.lexists(tmp):
            _remove_existing_path(tmp)


def _remove_block(path: Path) -> None:
    if not path.exists() or path.is_symlink():
        return
    text = path.read_text(encoding="utf-8")
    if BLOCK_BEGIN not in text or BLOCK_END not in text:
        return
    pre, rest = text.split(BLOCK_BEGIN, 1)
    _, post = rest.split(BLOCK_END, 1)
    cleaned = (pre.rstrip() + NL + NL + post.lstrip()).strip()
    if cleaned:
        path.write_text(cleaned + NL, encoding="utf-8")
    else:
        path.unlink()


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _save_json(path: Path, data: dict, dry: bool) -> None:
    if path.is_symlink():
        raise RuntimeError(f"refusing to write through symlinked JSON configuration file: {path}")
    if dry:
        print(f"  [dry] write {path}")
        return
    _assert_shared_config_unchanged(path)
    orig_mode = (path.lstat().st_mode & 0o777) if path.exists() else 0o600
    path.parent.mkdir(parents=True, exist_ok=True)
    jfd, tmp_s = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_s)
    try:
        payload = (json.dumps(data, indent=2) + NL).encode("utf-8")
        try:
            os.fchmod(jfd, 0o600)
            wbconf.write_all_bytes(jfd, payload)
            os.fsync(jfd)
            os.fchmod(jfd, orig_mode)
        finally:
            os.close(jfd)
        _maybe_simulate_concurrent_edit(path)
        if path.is_symlink():
            raise RuntimeError(f"refusing to write through symlinked JSON configuration file: {path}")
        _assert_shared_config_unchanged(path)
        _record_mutation_intent(path, _snapshot_single_path(tmp))
        os.replace(tmp, path)
        _record_post_state(path)
    finally:
        if os.path.lexists(tmp):
            _remove_existing_path(tmp)


def _claude_hooks(hooks_dir: Path) -> List[tuple]:
    return [
        ("UserPromptSubmit", "", str(hooks_dir / "memory-inject.py")),
        ("PreToolUse", "Bash", str(hooks_dir / "memory-inject.py")),
        ("PreToolUse", "Bash", str(hooks_dir / "helper-hint.sh")),
        ("PreToolUse", "Bash|Monitor", str(hooks_dir / "wait-guard.sh")),
        ("PreToolUse", "Bash", str(hooks_dir / "review-gate.sh")),
        ("Stop", "", str(hooks_dir / "daily-log-stop.sh")),
    ]


def _claude_legacy_hooks(hooks_dir: Path) -> List[tuple]:
    return [
        ("PreToolUse", "Bash", str(hooks_dir / "helper-hint.py")),
        ("PreToolUse", "Bash|Monitor", str(hooks_dir / "wait-guard.py")),
        ("PreToolUse", "Bash", str(hooks_dir / "review-gate.py")),
    ]


def _antigravity_hooks(hooks_dir: Path) -> List[tuple]:
    return [
        ("factorio-workbench-memory-prompt", "PreInvocation", "", f"WB_HOOK_ADAPTER=antigravity {hooks_dir / 'memory-inject.py'}"),
        ("factorio-workbench-memory-shell", "PreToolUse", "run_command", f"WB_HOOK_ADAPTER=antigravity {hooks_dir / 'memory-inject.py'}"),
        ("factorio-workbench-helper-hint", "PreToolUse", "run_command", f"WB_HOOK_ADAPTER=antigravity {hooks_dir / 'helper-hint.sh'}"),
        ("factorio-workbench-wait-guard", "PreToolUse", "run_command", f"WB_HOOK_ADAPTER=antigravity {hooks_dir / 'wait-guard.sh'}"),
        ("factorio-workbench-review-gate", "PreToolUse", "run_command", f"WB_HOOK_ADAPTER=antigravity {hooks_dir / 'review-gate.sh'}"),
        ("factorio-workbench-daily-log", "Stop", "", f"WB_HOOK_ADAPTER=antigravity {hooks_dir / 'daily-log-stop.sh'}"),
    ]


def _codex_hooks(hooks_dir: Path) -> List[tuple]:
    return wbconf.codex_expected_hooks(hooks_dir)


def _gemini_hooks(hooks_dir: Path) -> List[tuple]:
    return [
        ("BeforeAgent", "", f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'memory-inject.py'}"),
        ("AfterTool", "run_shell_command", f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'memory-inject.py'}"),
        ("AfterTool", "run_shell_command", f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'helper-hint.sh'}"),
        ("BeforeTool", "run_shell_command", f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'wait-guard.sh'}"),
        ("BeforeTool", "run_shell_command", f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'review-gate.sh'}"),
        ("AfterAgent", "", str(hooks_dir / "daily-log-stop.sh")),
    ]


def _gemini_legacy_hooks(hooks_dir: Path) -> List[tuple]:
    return [
        ("AfterTool", "run_shell_command", f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'helper-hint.py'}"),
        ("BeforeTool", "run_shell_command", f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'wait-guard.py'}"),
        ("BeforeTool", "run_shell_command", f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'review-gate.py'}"),
    ]


CLAUDE_ALLOW = [
    "Bash(wbconf *)",
    "Bash(wb-status*)",
    "Bash(wb-clean*)",
    "Bash(wb-verify*)",
    "Bash(wb-memory list*)",
    "Bash(wb-memory import --preview*)",
    "Bash(vault-recall *)",
    "Bash(vault-compact * --dry-run*)",
    "Bash(vault-log *)",
    "Bash(vault-sync*)",
    "Bash(memory-stale*)",
    "Bash(hook-timings*)",
    "Bash(wait-for *)",
    "Bash(cross-review *)",
    "Bash(factorio-run *)",
    "Bash(blender-gpu-check*)",
    "Bash(wt *)",
    "Bash(lab *)",
]


def seed_vault(
    vault_dir: Path,
    dry: bool,
    voice_profile: Path | None = None,
    seeded_out: Dict[Path, str] | None = None,
) -> None:
    if os.environ.get("WB_SKIP_VAULT_SEED") and not vault_dir.exists():
        print(f"  skip vault seed: {vault_dir} absent and WB_SKIP_VAULT_SEED set (clone your vault, then re-run install.sh)");return
    tmpl = REPO / "vault-template"
    for sub in ("Log", "Projects", "Plans", "Templates"):
        d = vault_dir / sub
        if not d.exists():
            if dry:
                print(f"  [dry] mkdir {d}")
            else:
                d.mkdir(parents=True, exist_ok=True)
    for rel in ("Open Threads.md", "Templates/Project.md", ".gitignore"):
        dst = vault_dir / rel
        if not dst.exists():
            if not dry and (tmpl / rel).is_file():
                s_sha = hashlib.sha256((tmpl / rel).read_bytes()).hexdigest()
                if seeded_out is not None:
                    seeded_out[Path(os.path.abspath(str(dst)))] = s_sha
                _append_journal_wal({"op": "seed", "path": os.path.abspath(str(dst)), "sha256": s_sha}, fsync_disk=True)
            _place(tmpl / rel, dst, symlink=False, executable=False, dry=dry)
        elif rel == ".gitignore" and dst.is_file() and not dst.is_symlink():
            raw_gi = dst.read_bytes();gi_entries = {
                ln.strip()
                for ln in raw_gi.splitlines()
                if ln.strip() and not ln.lstrip().startswith(b"#")
            };missing_gi: List[bytes] = []
            if b"Projects/.vault-compact.lock" not in gi_entries and b".vault-compact.lock" not in gi_entries:
                missing_gi.append(b"Projects/.vault-compact.lock")
            for req_gi in (b".wb-archive-stage/", b".*.wb-stage-*/"):
                if req_gi not in gi_entries:
                    missing_gi.append(req_gi)
            if missing_gi:
                if dry:
                    print(f"  [dry] update workbench ignore rules in {dst}")
                else:
                    _assert_shared_config_unchanged(dst);sep_b = b"" if (not raw_gi or raw_gi.endswith(b"\n")) else b"\n";updated_gi = raw_gi + sep_b + b"\n".join(missing_gi) + b"\n";orig_gi_mode = dst.lstat().st_mode & 0o7777;gfd, gtmp_s = tempfile.mkstemp(prefix=".gitignore.", suffix=".tmp", dir=str(dst.parent));gtmp = Path(gtmp_s)
                    try:
                        try:
                            os.fchmod(gfd, 0o600);wbconf.write_all_bytes(gfd, updated_gi);os.fsync(gfd);os.fchmod(gfd, orig_gi_mode)
                        finally:
                            os.close(gfd)
                        _maybe_simulate_concurrent_edit(dst)
                        if dst.is_symlink():
                            raise RuntimeError(f"refusing to write through symlinked vault .gitignore: {dst}")
                        _assert_shared_config_unchanged(dst);_record_mutation_intent(dst, _snapshot_single_path(gtmp));os.replace(gtmp, dst);_record_post_state(dst)
                    finally:
                        if os.path.lexists(gtmp):
                            _remove_existing_path(gtmp)
    vp_dst = voice_profile or (vault_dir / "Projects" / "Voice Profile.md")
    if not vp_dst.exists():
        vp_tmpl = tmpl / "Projects" / "Voice Profile.md"
        if not dry and vp_tmpl.is_file():
            vp_sha = hashlib.sha256(vp_tmpl.read_bytes()).hexdigest()
            if seeded_out is not None:
                seeded_out[Path(os.path.abspath(str(vp_dst)))] = vp_sha
            _append_journal_wal({"op": "seed", "path": os.path.abspath(str(vp_dst)), "sha256": vp_sha}, fsync_disk=True)
        _place(vp_tmpl, vp_dst, symlink=False, executable=False, dry=dry)


VALID_HARNESSES = ("antigravity", "codex", "claude", "gemini")
DEFAULT_HARNESSES = ("antigravity", "codex")
LEGACY_DEFAULT_HARNESSES = (["claude", "codex"], ["claude", "gemini"])
HARNESS_BIN = {
    "antigravity": "agy",
    "codex": "codex",
    "claude": "claude",
    "gemini": "gemini",
}


def _harness_warnings(harnesses: List[str]) -> List[str]:
    warns: List[str] = []
    if shutil.which("agy") and "antigravity" not in harnesses:
        warns.append(
            f"Antigravity CLI (agy) is on PATH but not in config.json harnesses ({harnesses}); "
            "run `./install.sh --harnesses antigravity,codex` to enable it."
        )
    if shutil.which("codex") and "codex" not in harnesses:
        warns.append(
            f"codex CLI is on PATH but not in config.json harnesses ({harnesses}); "
            "run `./install.sh --harnesses antigravity,codex` to switch."
        )
    if "gemini" in harnesses and "antigravity" not in harnesses:
        warns.append(
            "config.json lists legacy 'gemini' (individual Code Assist login is retired in favor of Antigravity CLI); "
            "run `./install.sh --harnesses antigravity,codex` to migrate."
        )
    return warns


def _orca_skills_cmd(orca_bin: str, harnesses: List[str]) -> List[str]:
    agents = list(dict.fromkeys(h for h in harnesses if h in VALID_HARNESSES))
    cmd = [orca_bin, "skills", "install"]
    for sk in wbconf.ORCA_SKILLS:
        cmd.extend(["--skill", sk])
    if agents:
        cmd.extend(["--agent", ",".join(agents)])
    return cmd


def _configure_orca_skills(harnesses: List[str], dry: bool) -> bool:
    orca_bin, _ = wbconf.find_orca_cli()
    if not orca_bin:
        return False
    cmd = _orca_skills_cmd(orca_bin, harnesses)
    retry_cmd = " ".join(_orca_skills_cmd("orca", harnesses))
    if dry:
        print(f"  [dry] {' '.join(cmd)}")
        return False
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raw = (r.stderr or "").strip() or (r.stdout or "").strip()
            detail = raw.splitlines()[0][:160] if raw else f"exit {r.returncode}"
            print(
                f"WARN: orca skills install failed ({detail}); retry with '{retry_cmd}'",
                file=sys.stderr,
            )
            return False
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"WARN: orca skills install failed ({exc}); retry with '{retry_cmd}'",
            file=sys.stderr,
        )
        return False


def _antigravity_hooks_present(doc: dict, expected: List[tuple]) -> bool:
    for name, ev, matcher, cmd in expected:
        entry = doc.get(name)
        if not isinstance(entry, dict) or ev not in entry:
            return False
        items = entry.get(ev) or []
        if ev in antigravity_adapter.MATCHED_EVENTS:
            found = any(
                isinstance(g, dict)
                and (g.get("matcher") or "") == (matcher or "")
                and any(isinstance(h, dict) and h.get("command") == cmd for h in (g.get("hooks") or []))
                for g in items
            )
        else:
            found = any(isinstance(h, dict) and h.get("command") == cmd for h in items)
        if not found:
            return False
    return True


def _hooks_present(doc: dict, expected: List[tuple]) -> bool:
    for ev, matcher, cmd in expected:
        groups = (doc.get("hooks") or {}).get(ev) or []
        found = any(
            (g.get("matcher") or "") == (matcher or "")
            and any(h.get("command") == cmd for h in (g.get("hooks") or []))
            for g in groups
            if isinstance(g, dict)
        )
        if not found:
            return False
    return True


def _hooks_structure_valid(doc: dict, events: List[str]) -> bool:
    hooks = doc.get("hooks") if isinstance(doc, dict) else None
    if not isinstance(hooks, dict):
        return False
    for ev in events:
        if ev not in hooks:
            continue
        groups = hooks.get(ev)
        if not isinstance(groups, list):
            return False
        for g in groups:
            if not isinstance(g, dict):
                return False
            ghooks = g.get("hooks")
            if ghooks is not None and (not isinstance(ghooks, list) or not all(isinstance(h, dict) for h in ghooks)):
                return False
    return True


def _any_hook_present(doc: dict, entries: List[tuple]) -> bool:
    events = list(dict.fromkeys(ev for ev, _, _ in entries))
    if not _hooks_structure_valid(doc, events):
        return False
    hooks = doc["hooks"]
    for ev, matcher, cmd in entries:
        for g in hooks.get(ev) or []:
            if (g.get("matcher") or "") != (matcher or ""):
                continue
            if any(h.get("command") == cmd for h in (g.get("hooks") or [])):
                return True
    return False


def _validate_install_destination_roots(enable_systemd=False,harnesses_arg=None):
 p=install_paths();h=home();cfg=_load_json(p['config'])if p['config'].is_file()and(not p['config'].is_symlink())else dict(wbconf.DEFAULTS);_b=[x.strip().lower()for x in harnesses_arg.split(',')if x.strip()]if harnesses_arg else cfg.get('harnesses')or list(DEFAULT_HARNESSES);cd=codex_dir(cfg);gd=gemini_dir(cfg);ad=antigravity_dir();_c=[p['config'].parent,p['share'],p['share']/'git-hooks',p['lib'],p['hooks'],p['bin'],h/'.cargo',h/'.agents',p['agents_skills'],h/'.claude',p['claude_skills'],ad,ad/'config',ad/'config'/'skills',cd,gd]
 if 'gemini' in _b and gd.parent.resolve()!=h.resolve():_c.append(gd/'skills')
 if enable_systemd:_c.extend([h/'.config',h/'.config'/'systemd',p['systemd_user']])
 for rcand in _c:
  if rcand.is_symlink():raise RuntimeError(f'refused writing through symlinked install destination root: {rcand}')
 _a=[p['agents_skills'],p['claude_skills']]
 if 'gemini' in _b and gd.parent.resolve()!=h.resolve():_a.append(gd/'skills')
 for sk_src in sorted((REPO/'skills').iterdir()):
  if sk_src.is_dir():
   for sroot in _a:
    unmgd=_check_unmanaged_dir_entries(sk_src,sroot/sk_src.name)
    if unmgd is not None:raise RuntimeError(f'refusing to overwrite skill directory {sroot/sk_src.name} containing unmanaged entry {unmgd!r}')
 if enable_systemd and platform.system()=='Linux' and(not shutil.which('systemctl')):raise RuntimeError('--systemd requested, but systemctl is not available on PATH')

def _discover_existing_git_repos(home_dir,code_root,vault_dir):
 skip_names={'.cache','.local','.cargo','.rustup','.npm','.nvm','.mozilla','.vscode','node_modules','target','.venv','venv','__pycache__','.tox','.mypy_cache','.pytest_cache'};found=[];seen_inodes=set()
 for _b in(code_root,home_dir/'orca'/'workspaces',vault_dir,home_dir):
  if not _b.is_dir()or _b.is_symlink():continue
  _a=os.path.realpath(_b)
  for _c,dirs,_d in os.walk(_a,topdown=True,followlinks=False):
   try:_e=os.lstat(_c);cid=(_e.st_dev,_e.st_ino)
   except OSError:dirs[:]=[];continue
   if cid in seen_inodes:dirs[:]=[];continue
   seen_inodes.add(cid);cur_p=Path(_c)
   if '.git' in dirs or '.git' in _d:
    if not(cur_p/'.git').is_symlink():found.append(cur_p)
    if '.git' in dirs:dirs.remove('.git')
   elif 'HEAD' in _d and 'objects' in dirs and('refs' in dirs)and(cur_p/'HEAD').is_file():found.append(cur_p);dirs[:]=[];continue
   dirs[:]=[d for d in sorted(dirs)if d not in skip_names and(not d.startswith('.wb-'))and(not(cur_p/d).is_symlink())]
 return found


def cmd_install(args, journal: dict | None = None) -> int:
    _validate_install_destination_roots(
        enable_systemd=bool(getattr(args, "systemd", False)),
        harnesses_arg=getattr(args, "harnesses", None),
    )
    p = install_paths()
    if not p["config"].exists():
        _place(REPO / "config.example.json", p["config"], symlink=False, executable=False, dry=args.dry_run)
    if getattr(args, "harnesses", None):
        chosen = [x.strip().lower() for x in args.harnesses.split(",") if x.strip()]
        invalid = [x for x in chosen if x not in VALID_HARNESSES]
        if not chosen or invalid:
            print(f"Invalid --harnesses {args.harnesses!r}; choose from {', '.join(VALID_HARNESSES)}", file=sys.stderr)
            return 2
        cur = _load_json(p["config"]) if p["config"].exists() else dict(wbconf.DEFAULTS)
        cur["harnesses"] = chosen
        cur["harnesses_explicit"] = True
        _save_json(p["config"], cur, args.dry_run)
    elif p["config"].exists():
        cur = _load_json(p["config"])
        if cur.get("harnesses") in LEGACY_DEFAULT_HARNESSES and not cur.get("harnesses_explicit"):
            print(f"Note: updating harnesses {cur['harnesses']} -> {list(DEFAULT_HARNESSES)} (previous default pairing).")
            cur["harnesses"] = list(DEFAULT_HARNESSES)
            _save_json(p["config"], cur, args.dry_run)
    cfg = wbconf.load(str(p["config"]))
    if args.dry_run and p["config"].exists():
        cfg["harnesses"] = _load_json(p["config"]).get("harnesses") or cfg.get("harnesses")
        if getattr(args, "harnesses", None):
            cfg["harnesses"] = chosen
        elif cfg.get("harnesses") in LEGACY_DEFAULT_HARNESSES and not _load_json(p["config"]).get("harnesses_explicit"):
            cfg["harnesses"] = list(DEFAULT_HARNESSES)
    harnesses = cfg.get("harnesses") or ["antigravity", "codex"]
    cd = codex_dir(cfg)
    gd = gemini_dir(cfg)

    installed_files: List[str] = []

    for src in sorted((REPO / "lib").rglob("*.py")):
        rel = src.relative_to(REPO / "lib")
        dst = p["lib"] / rel
        _place(src, dst, args.symlink, executable=False, dry=args.dry_run)
        installed_files.append(str(dst))

    for src in sorted((REPO / "hooks").iterdir()):
        if src.is_file():
            dst = p["hooks"] / src.name
            _place(src, dst, args.symlink, executable=True, dry=args.dry_run)
            installed_files.append(str(dst))

    for src in sorted((REPO / "bin").iterdir()):
        if src.is_file():
            dst = p["bin"] / src.name
            _place(src, dst, args.symlink, executable=True, dry=args.dry_run)
            installed_files.append(str(dst))

    skill_roots = [p["agents_skills"], p["claude_skills"]]
    if "gemini" in harnesses and gd.parent.resolve() != home().resolve():
        skill_roots.append(gd / "skills")

    skill_names = sorted(d.name for d in (REPO / "skills").iterdir() if d.is_dir())
    installed_skills: List[str] = []
    installed_skill_files: Dict[str, Dict[str, str]] = {}
    for name in skill_names:
        src = REPO / "skills" / name
        rel_hashes = {
            sf.relative_to(src).as_posix(): hashlib.sha256(sf.read_bytes()).hexdigest()
            for sf in sorted(src.rglob("*"))
            if sf.is_file() and not sf.is_symlink()
        }
        for root in skill_roots:
            dst = root / name
            _place(src, dst, args.symlink, executable=False, dry=args.dry_run)
            installed_skills.append(str(dst))
            if not args.symlink:
                installed_skill_files[str(dst)] = dict(rel_hashes)

    lab_skills = lab_dir(cfg) / "skills"
    if lab_skills.is_dir():
        for src in sorted(d for d in lab_skills.iterdir() if (d / "SKILL.md").is_file()):
            if src.name in skill_names:
                continue
            for root in (p["agents_skills"], p["claude_skills"]):
                dst = root / src.name
                _place(src, dst, symlink=True, executable=False, dry=args.dry_run)
                installed_skills.append(str(dst))
    else:
        print(f"Note: {lab_dir(cfg)} not found; lab skills skipped (bootstrap-ubuntu.sh clones it).")

    rules = (REPO / "AGENTS.md").read_text(encoding="utf-8")

    if "claude" in harnesses:
        _upsert_block(p["claude_md"], rules, args.dry_run)
        s = _load_json(p["claude_settings"])
        for ev, matcher, cmd in _claude_legacy_hooks(p["hooks"]):
            claude_adapter.remove_hook(s, ev, matcher, cmd)
        for ev, matcher, cmd in _claude_hooks(p["hooks"]):
            claude_adapter.add_hook(s, ev, matcher, cmd)
        allow = s.setdefault("permissions", {}).setdefault("allow", [])
        for rule in CLAUDE_ALLOW:
            if rule not in allow:
                allow.append(rule)
        _save_json(p["claude_settings"], s, args.dry_run)

    if "antigravity" in harnesses:
        ad = antigravity_dir()
        _upsert_block(ad / "GEMINI.md", rules, args.dry_run)
        agy_hooks_path = ad / "config" / "hooks.json"
        ahs = _load_json(agy_hooks_path)
        for name, ev, matcher, cmd in _antigravity_hooks(p["hooks"]):
            antigravity_adapter.add_hook(ahs, name, ev, matcher, cmd)
        _save_json(agy_hooks_path, ahs, args.dry_run)

    if not args.dry_run and os.environ.get("WB_SIMULATE_INSTALL_FAIL") == "mid":
        raise RuntimeError("Simulated mid-install failure (WB_SIMULATE_INSTALL_FAIL=mid)")

    if "codex" in harnesses:
        _upsert_block(cd / "AGENTS.md", rules, args.dry_run)
        cs = _load_json(cd / "hooks.json")
        for ev, matcher, cmd in _codex_hooks(p["hooks"]):
            codex_adapter.add_hook(cs, ev, matcher, cmd)
        _save_json(cd / "hooks.json", cs, args.dry_run)

    if "gemini" in harnesses:
        _upsert_block(gd / "GEMINI.md", rules, args.dry_run)
        gs = _load_json(gd / "settings.json")
        for ev, matcher, cmd in _gemini_legacy_hooks(p["hooks"]):
            gemini_adapter.remove_hook(gs, ev, matcher, cmd)
        for ev, matcher, cmd in _gemini_hooks(p["hooks"]):
            gemini_adapter.add_hook(gs, ev, matcher, cmd)
        _save_json(gd / "settings.json", gs, args.dry_run)
    elif (gd / "settings.json").is_file():
        gs_path = gd / "settings.json"
        gs = _load_json(gs_path)
        stale_gemini = _gemini_hooks(p["hooks"]) + _gemini_legacy_hooks(p["hooks"])
        if _any_hook_present(gs, stale_gemini):
            if args.dry_run:
                print(f"  [dry] prune legacy workbench hooks from {gs_path}")
            else:
                for ev, matcher, cmd in stale_gemini:
                    gemini_adapter.remove_hook(gs, ev, matcher, cmd)
                _save_json(gs_path, gs, dry=False)

    vault_dir = Path(os.path.expanduser(cfg["vault_dir"]))
    voice_profile = Path(os.path.expanduser(cfg["voice_profile"]))
    seeded_map = journal.setdefault("seeded_files", {}) if isinstance(journal, dict) else None
    seed_vault(vault_dir, args.dry_run, voice_profile=voice_profile, seeded_out=seeded_map)
    if not args.dry_run:
        Path(wbconf.memory_dir(cfg)).mkdir(parents=True, mode=0o700, exist_ok=True)
    orca_roots = [p["agents_skills"]]
    if "claude" in harnesses:
        orca_roots.append(p["claude_skills"])
    if "antigravity" in harnesses:
        orca_roots.append(antigravity_dir() / "config" / "skills")
    orca_pre_snaps: Dict[Path, dict] = {}
    orca_link_pre_snaps: Dict[Path, dict] = {}
    orca_dir_existed: Dict[Path, bool] = {}
    for sroot in orca_roots:
        if sroot.is_symlink():
            raise RuntimeError(f"refused writing through symlinked Orca skills root: {sroot}")
    allowed_orca_skill_targets = {
        (sk_n, os.path.join(os.path.realpath(str(r)), sk_n))
        for r in orca_roots
        if not r.is_symlink()
        for sk_n in wbconf.ORCA_SKILLS
        if not (r / sk_n).is_symlink()
    }
    allowed_orca_md_targets = {
        (sk_n, os.path.join(t_dir, "SKILL.md"))
        for (sk_n, t_dir) in allowed_orca_skill_targets
    }
    for sroot in orca_roots:
        for sk_n in wbconf.ORCA_SKILLS:
            sk_dir = sroot / sk_n
            if sk_dir.is_symlink():
                resolved_sk_dir = os.path.realpath(str(sk_dir))
                if (sk_n, resolved_sk_dir) not in allowed_orca_skill_targets:
                    raise RuntimeError(
                        f"refused writing through external symlinked Orca skill directory: {sk_dir} -> {resolved_sk_dir}"
                    )
                if not args.dry_run:
                    orca_dir_existed[sk_dir] = True
                    orca_link_pre_snaps[sk_dir] = _snapshot_single_path(sk_dir)
                continue
            sk_md = sk_dir / "SKILL.md"
            if sk_dir.is_dir() and sk_md.is_symlink():
                resolved_sk_md = os.path.realpath(str(sk_md))
                if (sk_n, resolved_sk_md) not in allowed_orca_md_targets:
                    raise RuntimeError(
                        f"refused writing through external symlinked Orca skill file: {sk_md} -> {resolved_sk_md}"
                    )
            if not args.dry_run:
                orca_dir_existed[sk_dir] = sk_dir.exists()
                orca_link_pre_snaps[sk_dir] = {"kind": "absent"}
                orca_pre_snaps[sk_md] = _snapshot_single_path(sk_md) if sk_dir.is_dir() else {"kind": "absent"}
    orca_ran = False
    try:
        orca_ran = _configure_orca_skills(harnesses, args.dry_run)
    finally:
        if not args.dry_run:
            for sk_dir, pre_lnk_snap in orca_link_pre_snaps.items():
                if sk_dir.is_symlink() or pre_lnk_snap.get("kind") == "symlink":
                    cur_lnk_snap = _snapshot_single_path(sk_dir) if (sk_dir.is_symlink() or not sk_dir.exists()) else None
                    if cur_lnk_snap is not None and cur_lnk_snap != pre_lnk_snap:
                        if not orca_ran:
                            _restore_single_path(sk_dir, pre_lnk_snap)
                        _record_post_state(sk_dir)
            for sk_md, pre_md_snap in orca_pre_snaps.items():
                sk_dir = sk_md.parent
                if sk_dir.is_symlink():
                    continue
                cur_md_snap = _snapshot_single_path(sk_md) if sk_dir.is_dir() else {"kind": "absent"}
                if cur_md_snap != pre_md_snap:
                    if not orca_ran:
                        _restore_single_path(sk_md, pre_md_snap)
                    _record_post_state(sk_md)
                if not orca_ran and not orca_dir_existed.get(sk_dir, True) and sk_dir.is_dir():
                    try:
                        sk_dir.rmdir()
                    except OSError:
                        pass

    if not args.dry_run:
        xdg_root = Path(os.path.expanduser(os.environ.get("XDG_CONFIG_HOME") or str(home() / ".config")))
        for shared_cfg in (home() / ".gitconfig", xdg_root / "git" / "config", home() / ".cargo" / "config.toml"):
            _assert_shared_config_unchanged(shared_cfg)
    code_root = Path(os.path.expanduser(str(cfg.get("code_dir") or "~/code")))
    discovered_repos: List[Path] = []
    seen_common: Set[str] = set()
    for crepo in _discover_existing_git_repos(home(), code_root, vault_dir):
        c_gd = wbconf.git_common_dir(str(crepo))
        if not c_gd:
            raise RuntimeError(f"cannot resolve git_common_dir for discovered repository {crepo}; aborting before global core.hooksPath activation")
        rc_gd = os.path.realpath(c_gd)
        if rc_gd not in seen_common:
            seen_common.add(rc_gd)
            discovered_repos.append(crepo)
    # Preserve repositories whose native local `<common>/hooks` are currently active and carry executable special hooks
    # (`push-to-checkout`, `proc-receive`, `fsmonitor-watchman`) BEFORE activating global `core.hooksPath`!
    preserved_list = journal.setdefault("preserved_repos", []) if isinstance(journal, dict) else []
    for crepo in discovered_repos:
        c_gd_raw = wbconf.git_common_dir(str(crepo))
        if not c_gd_raw:
            raise RuntimeError(f"cannot resolve git_common_dir for discovered repository {crepo}; aborting before global core.hooksPath activation")
        c_gd = os.path.realpath(c_gd_raw)
        h_pre_diag = wbverify.inspect_repo_local_hooks_fast(crepo, c_gd)
        if h_pre_diag["indeterminate"]:
            raise RuntimeError(f"indeterminate local Git hooks inspection in {crepo}; aborting before global core.hooksPath activation")
        if h_pre_diag["shadowed_special_hooks"] and not h_pre_diag["ungated_hooks_dir"]:
            eff_before = wbverify.resolve_effective_hooks_dir(crepo)
            if eff_before is None:
                raise RuntimeError(f"cannot resolve effective core.hooksPath in {crepo}; aborting before global core.hooksPath activation")
            if os.path.realpath(eff_before) == os.path.realpath(Path(c_gd) / "hooks"):
                was_already_managed = wbverify._is_our_managed_hook(Path(c_gd) / "hooks" / "pre-push")
                if not args.dry_run:
                    clean_git_env = wbconf.scrub_git_context_env()
                    prev_local_hp = wbverify._git_config_get_strict(
                        ["git", "--git-dir", c_gd, "config", "--local", "--get", "core.hooksPath"], clean_git_env,
                    ) or None
                    meta_p_pre = Path(c_gd) / "hooks" / ".wb-preserved-hookspath.json"
                    if meta_p_pre.is_file() and not meta_p_pre.is_symlink():
                        try:
                            prev_mdoc = json.loads(meta_p_pre.read_text(encoding="utf-8"))
                            if isinstance(prev_mdoc, dict) and "previous_local_hooks_path" in prev_mdoc:
                                prev_local_hp = prev_mdoc["previous_local_hooks_path"]
                        except (OSError, ValueError):
                            pass
                    p_rec = [str(crepo), str(Path(c_gd) / "hooks"), bool(was_already_managed), prev_local_hp, "--local"]
                    preserved_list.append(p_rec)
                    _append_journal_wal({"op": "repo", "entry": p_rec}, fsync_disk=True)
                wbverify.preserve_local_hooks_for_repo(crepo, str(p["bin"] / "wb-git-pre-push"), dry=args.dry_run)

    def _on_before_global_hp(gc_p: Path, gd_p: Path) -> None:
        if gc_p.is_file() and not gc_p.is_symlink():
            try:
                r_pre_hp = subprocess.run(
                    ["git", "config", "--file", str(gc_p), "--get", "core.hooksPath"],
                    capture_output=True, text=True, env=dict(os.environ, HOME=str(home())), timeout=3,
                )
                cur_pre = os.path.expanduser(r_pre_hp.stdout.strip()) if (r_pre_hp.returncode == 0 and r_pre_hp.stdout.strip()) else ""
                if cur_pre and os.path.realpath(cur_pre) == os.path.realpath(gd_p):
                    return
            except (OSError, subprocess.SubprocessError):
                pass
        pair = [os.path.abspath(str(gc_p)), os.path.abspath(str(gd_p))]
        if isinstance(journal, dict):
            journal["global_hookspath"] = pair
        _append_journal_wal({"op": "global_hookspath", "gitconfig": pair[0], "hooks_dir": pair[1]}, fsync_disk=True)

    git_hooks_state = wbverify.install_global_git_hooks(
        home(), p["share"], str(p["bin"] / "wb-git-pre-push"),
        dry=args.dry_run, on_mutated=_record_post_state,
        on_before_mutate=_record_hook_before_mutate,
        on_before_gitconfig_hookspath=_on_before_global_hp,
    )
    for crepo in discovered_repos:
        c_gd = os.path.realpath(wbconf.git_common_dir(str(crepo)) or str(crepo / ".git"))
        h_diag = wbverify.inspect_repo_local_hooks_fast(crepo, c_gd)
        if h_diag["ungated_hooks_dir"]:
            print(
                f"WARN: {crepo} sets local core.hooksPath ({h_diag['ungated_hooks_dir']}) without workbench pre-push; "
                f"run `wb-git-pre-push install --repo {crepo}` to gate protected pushes.",
                file=sys.stderr,
            )
        if h_diag["shadowed_special_hooks"]:
            print(
                f"WARN: {crepo} has local {', '.join(h_diag['shadowed_special_hooks'])} hook(s) shadowed by global core.hooksPath; "
                f"run `wb-git-pre-push install --repo {crepo} --preserve-local-hooks` to keep them active.",
                file=sys.stderr,
            )

    cargo_managed = False
    if shutil.which("cargo") or (home() / ".cargo").is_dir():
        def _on_before_cargo(dst_p: Path, tmp_p: Path) -> None:
            _maybe_simulate_concurrent_edit(dst_p)
            if dst_p.is_symlink():
                raise RuntimeError(f"refusing to write through symlinked Cargo config: {dst_p}")
            _assert_shared_config_unchanged(dst_p)
            _record_mutation_intent(dst_p, _snapshot_single_path(tmp_p))

        c_before_cb = _on_before_cargo if not args.dry_run else None
        c_action, c_path = wbclean.upsert_cargo_config(home(), dry=args.dry_run, on_before_mutate=c_before_cb)
        if not args.dry_run and c_action == "updated":
            _record_post_state(c_path)
        if c_action == "dry-run":
            print(f"  [dry] update managed block in {c_path}")
        elif c_action == "updated":
            cargo_managed = True
        elif c_action == "skipped-user-profile":
            print(f"Note: {c_path} already defines [profile.dev]; keeping user Cargo config.")
        elif c_action == "skipped-invalid-toml":
            print(f"WARN: {c_path} could not be parsed as valid TOML; keeping file untouched.", file=sys.stderr)
        elif c_action == "skipped-no-toml-parser":
            print(f"Note: no TOML parser available to validate existing {c_path}; keeping file untouched.")
        elif c_action == "skipped-symlink":
            print(f"Note: {c_path} is a symlink; keeping managed Cargo config skipped.")

    systemd_installed: List[str] = []
    systemd_units = ("vault-backup.service", "vault-backup.timer", "wb-clean.service", "wb-clean.timer")
    if args.systemd:
        if platform.system() != "Linux":
            raise RuntimeError("--systemd is only supported on Linux")
        if not shutil.which("systemctl"):
            raise RuntimeError("--systemd requested, but systemctl is not available on PATH")
        for fname in systemd_units:
            dst = p["systemd_user"] / fname
            _place(REPO / "systemd" / fname, dst, symlink=False, executable=False, dry=args.dry_run)
            systemd_installed.append(str(dst))
        if not args.dry_run:
            if isinstance(journal, dict):
                journal["systemd_activated"] = True
            _append_journal_wal({"op": "systemd_activate"}, fsync_disk=True)
            r_dr = subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, text=True)
            if r_dr.returncode != 0:
                raise RuntimeError(f"systemctl --user daemon-reload failed (exit {r_dr.returncode}): {(r_dr.stderr or r_dr.stdout).strip()}")
            r_en = subprocess.run(
                ["systemctl", "--user", "enable", "--now", "vault-backup.timer", "wb-clean.timer"],
                capture_output=True, text=True,
            )
            if r_en.returncode != 0:
                raise RuntimeError(f"systemctl --user enable --now failed (exit {r_en.returncode}): {(r_en.stderr or r_en.stdout).strip()}")
            for t_u in ("vault-backup.timer", "wb-clean.timer"):
                if subprocess.run(["systemctl", "--user", "is-enabled", t_u], capture_output=True).returncode != 0 or subprocess.run(["systemctl", "--user", "is-active", t_u], capture_output=True).returncode != 0:
                    raise RuntimeError(f"systemd user timer {t_u} failed post-activation verification")

    if not args.dry_run:
        _save_json(
            p["manifest"],
            {
                "files": installed_files,
                "skills": installed_skills,
                "skill_files": installed_skill_files,
                "harnesses": harnesses,
                "codex_dir": str(cd),
                "gemini_dir": str(gd),
                "antigravity_dir": str(antigravity_dir()),
                "systemd": systemd_installed,
                "cargo_config_managed": cargo_managed,
                "git_hooks": git_hooks_state,
            },
            dry=False,
        )

    print("Installed factorio-travel-setup.")
    if "codex" in harnesses:
        print(f"Note: Codex requires one-time hook approval: run /hooks inside codex to review & trust {cd / 'hooks.json'}.")
    for w in _harness_warnings(harnesses):
        print(f"WARN: {w}", file=sys.stderr)
    if str(p["bin"]) not in os.environ.get("PATH", "").split(os.pathsep):
        print('Tip: add ~/.local/bin to PATH: export PATH="$HOME/.local/bin:$PATH"')
    return 0


def cmd_uninstall(_args) -> int:
    p = install_paths()
    manifest = _load_json(p["manifest"])
    cfg = wbconf.load(str(p["config"]))

    try:
        wbverify.uninstall_tracked_repo_hooks(cfg=cfg)
        wbverify.uninstall_global_git_hooks(home(), p["share"], manifest.get("git_hooks"))
    except RuntimeError as exc:
        print(f"ERROR: uninstall aborted before removing hook binaries: {exc}", file=sys.stderr)
        return 1

    for f in manifest.get("files", []):
        fp = Path(f)
        if fp.is_symlink() or fp.is_file():
            fp.unlink()

    skill_files_map = manifest.get("skill_files") if isinstance(manifest.get("skill_files"), dict) else {}
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for sdir in manifest.get("skills", []):
        sp = Path(sdir)
        if sp.is_symlink():
            sp.unlink()
        elif sp.is_dir():
            rec_map = skill_files_map.get(str(sp))
            if not isinstance(rec_map, dict):
                repo_sk = REPO / "skills" / sp.name
                rec_map = (
                    {sf.relative_to(repo_sk).as_posix(): "" for sf in sorted(repo_sk.rglob("*")) if sf.is_file() and not sf.is_symlink()}
                    if repo_sk.is_dir()
                    else {}
                )
            try:
                root_fd = os.open(str(sp), dir_flags)
            except OSError:
                continue
            try:
                prune_rels: Set[str] = set()
                for rel_posix in sorted(rec_map):
                    segs = [seg for seg in str(rel_posix).split("/") if seg and seg not in (".", "..")]
                    if not segs:
                        continue
                    opened_fds: List[int] = []
                    cur_fd = root_fd
                    ok_anc = True
                    try:
                        for idx_s, seg in enumerate(segs[:-1]):
                            nfd = os.open(seg, dir_flags, dir_fd=cur_fd)
                            opened_fds.append(nfd)
                            cur_fd = nfd
                            prune_rels.add("/".join(segs[: idx_s + 1]))
                    except OSError:
                        ok_anc = False
                    try:
                        if ok_anc:
                            leaf_n = segs[-1]
                            try:
                                lst = os.stat(leaf_n, dir_fd=cur_fd, follow_symlinks=False)
                                if stat.S_ISREG(lst.st_mode) and not stat.S_ISLNK(lst.st_mode):
                                    os.unlink(leaf_n, dir_fd=cur_fd)
                            except OSError:
                                pass
                    finally:
                        for ofd in reversed(opened_fds):
                            os.close(ofd)
                for prel in sorted(prune_rels, key=lambda x: x.count("/"), reverse=True):
                    psegs = prel.split("/")
                    opened_p: List[int] = []
                    p_fd = root_fd
                    try:
                        for pseg in psegs[:-1]:
                            nfd = os.open(pseg, dir_flags, dir_fd=p_fd)
                            opened_p.append(nfd)
                            p_fd = nfd
                        os.rmdir(psegs[-1], dir_fd=p_fd)
                    except OSError:
                        pass
                    finally:
                        for ofd in reversed(opened_p):
                            os.close(ofd)
            finally:
                os.close(root_fd)
            try:
                sp.rmdir()
            except OSError:
                pass

    _remove_block(p["claude_md"])
    if p["claude_settings"].exists():
        s = _load_json(p["claude_settings"])
        for ev, matcher, cmd in _claude_hooks(p["hooks"]) + _claude_legacy_hooks(p["hooks"]):
            claude_adapter.remove_hook(s, ev, matcher, cmd)
        allow = (s.get("permissions") or {}).get("allow")
        if isinstance(allow, list):
            s["permissions"]["allow"] = [r for r in allow if r not in CLAUDE_ALLOW]
        _save_json(p["claude_settings"], s, dry=False)

    cd = Path(manifest.get("codex_dir") or str(codex_dir(cfg)))
    _remove_block(cd / "AGENTS.md")
    if (cd / "hooks.json").exists():
        cs = _load_json(cd / "hooks.json")
        for ev, matcher, cmd in _codex_hooks(p["hooks"]):
            codex_adapter.remove_hook(cs, ev, matcher, cmd)
        if cs:
            _save_json(cd / "hooks.json", cs, dry=False)
        else:
            (cd / "hooks.json").unlink()

    gd = Path(manifest.get("gemini_dir") or str(gemini_dir(cfg)))
    _remove_block(gd / "GEMINI.md")
    ad = Path(manifest.get("antigravity_dir") or str(antigravity_dir()))
    _remove_block(ad / "GEMINI.md")
    agy_hooks_path = ad / "config" / "hooks.json"
    if agy_hooks_path.exists():
        ahs = _load_json(agy_hooks_path)
        for name, _, _, _ in _antigravity_hooks(p["hooks"]):
            antigravity_adapter.remove_hook(ahs, name)
        if ahs:
            _save_json(agy_hooks_path, ahs, dry=False)
        else:
            agy_hooks_path.unlink()
    if (gd / "settings.json").exists():
        gs = _load_json(gd / "settings.json")
        for ev, matcher, cmd in _gemini_hooks(p["hooks"]) + _gemini_legacy_hooks(p["hooks"]):
            gemini_adapter.remove_hook(gs, ev, matcher, cmd)
        _save_json(gd / "settings.json", gs, dry=False)

    wbclean.remove_cargo_config_block(home())

    if manifest.get("systemd"):
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "disable", "--now", "vault-backup.timer", "wb-clean.timer"], check=False)
        for sf in manifest["systemd"]:
            sp = Path(sf)
            if sp.exists():
                sp.unlink()

    if p["manifest"].exists():
        p["manifest"].unlink()
    print("Uninstalled factorio-travel-setup (kept ~/vault and config).")
    return 0


def cmd_check(_args, quiet_fast: bool = False) -> int:
    p = install_paths()
    cfg = wbconf.load(str(p["config"]))
    problems = 0
    captured_lines: List[str] = []

    def line(ok: bool, label: str, detail: str, warn_only: bool = False):
        nonlocal problems
        tag = "OK  " if ok else ("WARN" if warn_only else "FAIL")
        if not ok and not warn_only:
            problems += 1
        msg = f"[{tag}] {label:18} {detail}"
        if quiet_fast:
            captured_lines.append(msg)
        else:
            print(msg)

    line(sys.version_info >= (3, 9), "python3", platform.python_version())
    if not quiet_fast:
        in_path = str(p["bin"]) in os.environ.get("PATH", "").split(os.pathsep)
        line(in_path, "PATH", f"{p['bin']} {'on PATH' if in_path else 'NOT on PATH'}", warn_only=True)
    line(p["manifest"].exists(), "installed", str(p["manifest"]))

    vault = Path(os.path.expanduser(cfg["vault_dir"]))
    line(
        (vault / "Log").is_dir() and (vault / "Projects").is_dir(),
        "vault",
        str(vault),
        warn_only=(os.environ.get("WB_SKIP_VAULT_SEED") == "1"),
    )

    if not quiet_fast:
        du = wbclean.disk_usage_info(cfg.get("code_dir") or home())
        line(
            du["used_pct"] < 85.0,
            "disk",
            f"{du['used_pct']:.1f}% used, {wbclean.format_bytes(du['free_bytes'])} free / {wbclean.format_bytes(du['total_bytes'])}",
            warn_only=True,
        )
        if shutil.which("cargo") or (home() / ".cargo").is_dir():
            c_ok, c_detail = wbclean.cargo_config_status(home())
            line(c_ok, "cargo-debug", c_detail, warn_only=True)

    harnesses = cfg.get("harnesses") or ["antigravity", "codex"]
    if quiet_fast:
        git_found = shutil.which("git")
        line(bool(git_found), "git", git_found or "not installed", warn_only=False)
    else:
        harness_tools = [(HARNESS_BIN[h], False) for h in VALID_HARNESSES if h in harnesses]
        orca_found: str | None = None
        for tool, required in (
            [("git", True)] + harness_tools + [
                ("gh", False),
                ("lua5.2", False), ("luac5.2", False), ("luacheck", False),
                ("rg", False), ("jq", False), ("blender", False), ("nvidia-smi", False),
                ("orca", False), ("tmux", False),
            ]
        ):
            found = shutil.which(tool)
            if tool == "orca":
                ost = wbconf.orca_path_status(home())
                orca_found = ost["cli"]
                if ost["shadowed"]:
                    line(
                        False,
                        tool,
                        f"PATH 'orca' resolves to non-IDE {ost['which_orca']} (GNOME screen reader collision; prepend ~/.local/bin or run orca-install-ubuntu)",
                        warn_only=True,
                    )
                    continue
                if not orca_found and ost["saw_non_ide"]:
                    line(False, tool, "found non-IDE 'orca' (GNOME screen reader?); run orca-install-ubuntu", warn_only=True)
                    continue
                found = orca_found
            line(bool(found), tool, found or "not installed", warn_only=not required)

        if orca_found:
            missing_orca = wbconf.missing_orca_skills(home(), harnesses)
            retry_cmd = " ".join(_orca_skills_cmd("orca", harnesses))
            line(
                not missing_orca,
                "orca-skills",
                ", ".join(wbconf.ORCA_SKILLS)
                if not missing_orca
                else f"missing {', '.join(missing_orca)} (run ./install.sh or {retry_cmd})",
                warn_only=True,
            )

        g_name, g_email = wbconf.git_global_identity()
        line(
            bool(g_name and g_email),
            "git-identity",
            f"{g_name} <{g_email}>" if (g_name and g_email) else "missing global user.name/user.email (required for vault-sync)",
            warn_only=True,
        )

        frun = p["bin"] / "factorio-run"
        if frun.exists():
            r = subprocess.run([str(frun), "which"], capture_output=True, text=True)
            line(r.returncode == 0, "factorio", (r.stdout or r.stderr).strip(), warn_only=True)

        lab = lab_dir(cfg)
        line((lab / "workbench" / "lab.py").is_file(), "factorio-agent-lab", str(lab), warn_only=True)

        for w in _harness_warnings(harnesses):
            line(False, "harnesses", w, warn_only=True)

    if "antigravity" in harnesses:
        ad = antigravity_dir()
        gemini_md = ad / "GEMINI.md"
        agy_hooks = ad / "config" / "hooks.json"
        has_rules = gemini_md.is_file() and BLOCK_BEGIN in gemini_md.read_text(encoding="utf-8", errors="replace")
        has_hooks = agy_hooks.is_file() and _antigravity_hooks_present(_load_json(agy_hooks), _antigravity_hooks(p["hooks"]))
        line(has_rules and has_hooks, "antigravity-config", f"{gemini_md} + {agy_hooks}")

    if not quiet_fast and "gemini" not in harnesses:
        gs_path = gemini_dir(cfg) / "settings.json"
        if gs_path.is_file() and _any_hook_present(_load_json(gs_path), _gemini_hooks(p["hooks"]) + _gemini_legacy_hooks(p["hooks"])):
            line(False, "legacy-gemini-hooks", f"stale workbench hooks in {gs_path} (run ./install.sh to prune)", warn_only=True)

    if "codex" in harnesses:
        cd = codex_dir(cfg)
        agents_md = cd / "AGENTS.md"
        hooks_json = cd / "hooks.json"
        has_rules = agents_md.is_file() and BLOCK_BEGIN in agents_md.read_text(encoding="utf-8", errors="replace")
        has_hooks = hooks_json.is_file() and _hooks_present(_load_json(hooks_json), _codex_hooks(p["hooks"]))
        line(has_rules and has_hooks, "codex-config", f"{agents_md} + {hooks_json}")
        if not quiet_fast:
            codex_toml = cd / "config.toml"
            trusted_n, total_n = wbconf.codex_hooks_trust_status(codex_toml, hooks_json, _codex_hooks(p["hooks"]))
            hooks_trusted = total_n > 0 and trusted_n == total_n
            line(
                hooks_trusted,
                "codex-hooks-trust",
                f"{trusted_n}/{total_n} workbench hook trust entries present in {codex_toml}"
                if hooks_trusted
                else f"{trusted_n}/{total_n} workbench hook trust entries present in {codex_toml} (run /hooks inside codex)",
                warn_only=True,
            )
            override = cd / "AGENTS.override.md"
            if override.is_file() and override.read_text(encoding="utf-8", errors="replace").strip():
                line(False, "codex-override", f"{override} exists and overrides AGENTS.md in Codex", warn_only=True)
            if platform.system() == "Linux" and shutil.which("codex"):
                try:
                    sr = subprocess.run(["codex", "sandbox", "--", "true"], capture_output=True, text=True, timeout=5)
                    line(
                        sr.returncode == 0,
                        "codex-sandbox",
                        "linux sandbox ok" if sr.returncode == 0 else f"failed (Ubuntu AppArmor/bubblewrap?): {(sr.stderr or sr.stdout).strip()[:120]}",
                        warn_only=True,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    line(False, "codex-sandbox", str(exc)[:120], warn_only=True)

    cr = p["bin"] / "cross-review"
    if cr.exists():
        r = subprocess.run(
            [str(cr), "--kind", "doc", "--goal", "healthcheck", "--file", str(REPO / "AGENTS.md"), "--dry-run"],
            capture_output=True, text=True,
        )
        line(r.returncode == 0, "cross-review", (r.stdout or r.stderr).strip())

    if os.environ.get("WB_SIMULATE_CHECK_FAIL") == "1":
        line(False, "simulated-check", "WB_SIMULATE_CHECK_FAIL=1")

    if quiet_fast and problems:
        for cln in captured_lines:
            print(cln, file=sys.stderr)

    return 1 if problems else 0


def managed_inventory_paths()->List[Path]:
 p=install_paths();h=home();cfg=wbconf.load(str(p['config']));_b=_load_json(p['manifest']);cd=codex_dir(cfg);gd=gemini_dir(cfg);ad=antigravity_dir();targets=[p['config'],p['manifest'],p['lib'],p['hooks'],p['share']/'git-hooks',p['share']/'git-hooks-wrapped.json',h/'.gitconfig',wbclean.cargo_config_path(h),p['claude_md'],p['claude_settings'],ad/'GEMINI.md',ad/'config'/'hooks.json',cd/'AGENTS.md',cd/'hooks.json',gd/'GEMINI.md',gd/'settings.json'];targets.append(h/'.config'/'git'/'config');_f=os.environ.get('XDG_CONFIG_HOME')
 if _f:targets.append(Path(os.path.expanduser(_f))/'git'/'config')
 _m,_g=wbverify.resolve_global_configured_hooks_dir(h)
 if _g is not None:targets.extend(wbverify.hook_inventory_paths_for_dir(_g))
 try:
  for _h in wbverify.load_tracked_global_wrapped_dirs(p['share']):targets.extend(wbverify.hook_inventory_paths_for_dir(Path(_h)))
 except RuntimeError:pass
 for src in sorted((REPO/'bin').iterdir()):
  if src.is_file():targets.append(p['bin']/src.name)
 for _d in _b.get('files')or[]:
  if isinstance(_d,str)and _d:targets.append(Path(_d))
 _c=[p['agents_skills'],p['claude_skills'],ad/'config'/'skills']
 if gd.parent.resolve()!=h.resolve():_c.append(gd/'skills')
 _a=set(wbconf.ORCA_SKILLS);_a.update((d.name for d in(REPO/'skills').iterdir()if d.is_dir()));lab_sk=lab_dir(cfg)/'skills'
 if lab_sk.is_dir():_a.update((d.name for d in lab_sk.iterdir()if d.is_dir()))
 for _i in sorted(_a):
  for _j in _c:targets.append(_j/_i)
 for _e in _b.get('skills')or[]:
  if isinstance(_e,str)and _e:targets.append(Path(_e))
 for _k in('vault-backup.service','vault-backup.timer','wb-clean.service','wb-clean.timer'):targets.append(p['systemd_user']/_k)
 targets.append(Path(os.path.expanduser(cfg['vault_dir']))/'.gitignore');deduped=[];_l=set()
 for t in targets:
  key=os.path.abspath(str(t))
  if key not in _l:_l.add(key);deduped.append(Path(key))
 return deduped


def _snapshot_single_path(path):
 if path.is_symlink():return{'kind':'symlink','link':os.readlink(path)}
 if path.is_file():st=path.lstat();return{'kind':'file','mode':st.st_mode&4095,'bytes':path.read_bytes()}
 if path.is_dir():
  st=path.lstat();_a=[]
  for _b in sorted(path.iterdir(),key=lambda x:x.name):_a.append((_b.name,_snapshot_single_path(_b)))
  return{'kind':'dir','mode':st.st_mode&4095,'entries':_a}
 return{'kind':'absent'}


def _seeded_user_paths():
 p=install_paths();cfg=wbconf.load(str(p['config']));_a=Path(os.path.expanduser(cfg['vault_dir']));_b=Path(os.path.expanduser(cfg['voice_profile']));_e=Path(wbconf.memory_dir(cfg));_d=[_a/'Open Threads.md',_a/'Templates'/'Project.md',_a/'.gitignore',_b];_c=[_e,_a/'Log',_a/'Projects',_a/'Plans',_a/'Templates',_a];return(_d,_c)


def _snapshot_systemd_timers(enable_systemd):
 states={}
 if not enable_systemd:return states
 if platform.system()!='Linux':raise RuntimeError('--systemd is only supported on Linux')
 if not shutil.which('systemctl'):raise RuntimeError('--systemd requested, but systemctl is not available on PATH')
 _e=install_paths()['systemd_user']
 for unit in('vault-backup.timer','wb-clean.timer'):
  _d=(_e/unit).exists()or Path(f'/usr/lib/systemd/user/{unit}').exists()or Path(f'/lib/systemd/user/{unit}').exists();r_en=subprocess.run(['systemctl','--user','is-enabled',unit],capture_output=True,text=True);_b=subprocess.run(['systemctl','--user','is-active',unit],capture_output=True,text=True);_c=((r_en.stderr or '')+' '+(_b.stderr or '')).lower()
  if r_en.returncode<0 or _b.returncode<0 or 'connect to bus' in _c or('not been booted with systemd' in _c):raise RuntimeError(f'systemd --user bus unavailable while snapshotting {unit}; aborting before --systemd installation')
  _a=[ln.strip().lower()for ln in(r_en.stdout or '').splitlines()if ln.strip()];en_state=_a[0]if _a else 'enabled' if r_en.returncode==0 else 'disabled'
  if en_state.startswith('masked'):raise RuntimeError(f'systemd user timer {unit} is {en_state}; unmask it before running --systemd')
  if not _d and r_en.returncode!=0 and(_b.returncode!=0):knd='absent'
  else:knd='present'
  states[unit]=(r_en.returncode==0,_b.returncode==0,knd,en_state)
 return states

def _pre_stop_systemd_timers(timer_states):
 if not timer_states:return True
 if platform.system()!='Linux' or not shutil.which('systemctl'):return False
 ok=True;_i=install_paths()['systemd_user']
 for _c,rec in timer_states.items():
  _b,_f=(bool(rec[0]),bool(rec[1]));knd=str(rec[2])if len(rec)>=3 else 'present';_a=str(rec[3])if len(rec)>=4 else 'enabled' if _b else 'disabled'
  if knd=='indeterminate':ok=False;continue
  _d=(_i/_c).exists()
  if not _f:
   _g=subprocess.run(['systemctl','--user','is-active',_c],capture_output=True).returncode==0
   if _g or(_d and knd=='absent'):
    if subprocess.run(['systemctl','--user','stop',_c],check=False,capture_output=True).returncode!=0:ok=False
  if not _b or _a=='enabled-runtime':
   _e=subprocess.run(['systemctl','--user','is-enabled',_c],capture_output=True,text=True);_h=((_e.stdout or '').strip().splitlines()or[''])[0].strip().lower()
   if not _b and(_e.returncode==0 or(_d and knd=='absent'))or(_a=='enabled-runtime' and _h=='enabled'):
    if subprocess.run(['systemctl','--user','disable',_c],check=False,capture_output=True).returncode!=0:ok=False
 return ok

def _restore_systemd_timers(timer_states,pre_ok=True):
 if not timer_states:return True
 if not pre_ok or platform.system()!='Linux' or(not shutil.which('systemctl')):return False
 ok=subprocess.run(['systemctl','--user','daemon-reload'],check=False,capture_output=True).returncode==0
 for _f,rec in timer_states.items():
  _c,_d=(bool(rec[0]),bool(rec[1]));knd=str(rec[2])if len(rec)>=3 else 'present';_a=str(rec[3])if len(rec)>=4 else 'enabled' if _c else 'disabled'
  if knd=='indeterminate':ok=False;continue
  if knd=='present':
   if _c:
    _g=['systemctl','--user','enable']+(['--runtime']if _a=='enabled-runtime' else[])+[_f]
    if subprocess.run(_g,check=False,capture_output=True).returncode!=0:ok=False
   if _d and subprocess.run(['systemctl','--user','start',_f],check=False,capture_output=True).returncode!=0:ok=False
  _b=subprocess.run(['systemctl','--user','is-enabled',_f],capture_output=True,text=True);_h=_b.returncode==0;_e=((_b.stdout or '').strip().splitlines()or[''])[0].strip().lower();_i=subprocess.run(['systemctl','--user','is-active',_f],capture_output=True).returncode==0
  if _h!=_c or _i!=_d or(_a=='enabled-runtime' and _e and(_e!='enabled-runtime')):ok=False
 return ok

def snapshot_managed_inventory(enable_systemd:bool=False)->dict:
 seed_files,create_dirs=_seeded_user_paths();return{'managed':[(path,_snapshot_single_path(path))for path in managed_inventory_paths()],'absent_seed_files':[fp for fp in seed_files if not fp.exists()and(not fp.is_symlink())],'absent_dirs':[dp for dp in create_dirs if not dp.exists()and(not dp.is_symlink())],'systemd_timers':_snapshot_systemd_timers(enable_systemd)}

def _remove_existing_path(path):
 if path.is_symlink()or path.is_file():path.unlink()
 elif path.is_dir():shutil.rmtree(path)

def _lookup_recorded_post_snap(path,post_map):
 if post_map is None:return None
 ap=os.path.abspath(str(path))
 if ap in post_map:return post_map[ap]
 cur=Path(ap);parts=[]
 while cur.parent!=cur:
  parts.append(cur.name);cur=cur.parent;_e=str(cur)
  if _e in post_map:
   _d=post_map[_e]
   for seg in reversed(parts):
    if _d.get('kind')!='dir':return None
    _f=dict(_d.get('entries')or[])
    if seg not in _f:return{'kind':'absent'}
    _d=_f[seg]
   return _d
 prefix=ap+os.sep;_g={k:v for k,v in post_map.items()if k.startswith(prefix)}
 if _g and path.is_dir()and(not path.is_symlink()):
  _b=[];_a=set()
  for _c in sorted(path.iterdir(),key=lambda x:x.name):
   cs=_lookup_recorded_post_snap(_c,post_map)
   if cs is not None:_b.append((_c.name,cs));_a.add(_c.name)
  for k,v in _g.items():
   rel=k[len(prefix):]
   if os.sep not in rel and rel and(rel not in _a):_b.append((rel,v));_a.add(rel)
  return{'kind':'dir','mode':path.lstat().st_mode&4095,'entries':_b,'partial_journal':True}
 return None

def _restore_single_path(path:Path,snap:dict,post_snap:Optional[dict]=None,has_post_journal:bool=False,allow_absent_override:bool=False) ->None:
 _c=_snapshot_single_path(path)
 if _c==snap:return
 if has_post_journal and post_snap is None:return
 if post_snap is not None and(not post_snap.get('partial_journal'))and(post_snap==snap):return
 _g=snap['kind']
 if _g=='dir' and _c['kind'] =='dir':
  if post_snap is not None and post_snap.get('kind') !='dir':print(f'WARN: preserving concurrent user directory replacement at {path} during rollback',file=sys.stderr);return
  _a=dict(post_snap['entries'])if post_snap and post_snap.get('kind') =='dir' else None;_f=bool(post_snap and post_snap.get('partial_journal'));_e=dict(snap['entries']);_d=sorted(snap['entries'],key=lambda kv:1 if '.wb-chained' in kv[0]else 0)
  for _b,_h in _d:
   if _f and _a is not None and(_b not in _a):continue
   _i=_a.get(_b, {'kind':'absent'})if _a is not None else None;_restore_single_path(path/_b,_h,post_snap=_i,has_post_journal=_a is not None)
  for child in list(path.iterdir()):
   _b=child.name
   if _b not in _e:
    if _b.startswith('pre-push.wb-chained')and 'pre-push' in _e:
     if _snapshot_single_path(path/'pre-push') !=_e['pre-push']:print(f"WARN: retaining backup {child} because {path/'pre-push'} had a concurrent edit conflict",file=sys.stderr);continue
    if _a is not None and _b not in _a:continue
    if _a is not None and _snapshot_single_path(child) !=_a[_b]:print(f'WARN: preserving concurrent user edit at {child}',file=sys.stderr);continue
    _remove_existing_path(child)
  try:os.chmod(path,snap['mode'])
  except OSError:pass
  return
 if _g=='absent' and _c['kind'] =='dir' and post_snap and post_snap.get('partial_journal'):
  _a=dict(post_snap.get('entries')or[])
  for child in list(path.iterdir()):
   _b=child.name
   if _b not in _a:continue
   _restore_single_path(child, {'kind':'absent'},post_snap=_a[_b],has_post_journal=True)
  try:path.rmdir()
  except OSError:pass
  return
 if post_snap is not None and _c!=post_snap and(not(allow_absent_override and _c['kind'] =='absent')):print(f'WARN: preserving concurrent user edit at {path} during rollback',file=sys.stderr);return
 if _g=='absent':_remove_existing_path(path);return
 path.parent.mkdir(parents=True,exist_ok=True)
 if _g=='symlink':_remove_existing_path(path);os.symlink(snap['link'],path);return
 if _g=='file':
  if path.is_symlink()or path.is_dir():_remove_existing_path(path)
  tfd,_j=tempfile.mkstemp(prefix=f'.{path.name}.rollback-',suffix='.tmp',dir=str(path.parent));tmp=Path(_j)
  try:
   try:os.fchmod(tfd,384);wbconf.write_all_bytes(tfd,snap['bytes']);os.fsync(tfd);os.fchmod(tfd,snap['mode'])
   finally:os.close(tfd)
   os.replace(tmp,path)
  finally:
   if os.path.lexists(tmp):_remove_existing_path(tmp)
  return
 if _g=='dir':
  _remove_existing_path(path);path.mkdir(parents=True,exist_ok=True)
  for _b,_h in snap['entries']:_restore_single_path(path/_b,_h)
  try:os.chmod(path,snap['mode'])
  except OSError:pass

def _validate_decoded_snap_tree(snap):
 if not isinstance(snap,dict):raise ValueError('snapshot node must be a dict')
 k=snap.get('kind')
 if k=='absent':return
 if k=='symlink':
  if not isinstance(snap.get('link'),str)or not snap['link']:raise ValueError('invalid symlink snapshot')
  return
 if k=='file':
  m=snap.get('mode')
  if not isinstance(m,int)or isinstance(m,bool)or(not 0<=m<=4095)or(not isinstance(snap.get('bytes'),(bytes,bytearray))):raise ValueError('invalid file snapshot')
  return
 if k=='dir':
  m=snap.get('mode');_b=snap.get('entries')
  if not isinstance(m,int)or isinstance(m,bool)or(not 0<=m<=4095)or(not isinstance(_b,list)):raise ValueError('invalid dir snapshot')
  for _a in _b:
   if not isinstance(_a,(list,tuple))or len(_a)!=2 or(not isinstance(_a[0],str))or(not _a[0])or('/' in _a[0])or(_a[0]in('.','..')):raise ValueError('invalid dir entry in snapshot')
   _validate_decoded_snap_tree(_a[1])
  return
 raise ValueError(f'unknown snapshot kind: {k!r}')

def restore_managed_inventory(snapshot,journal:dict|None=None,post_snapshot:dict|None=None)->bool:
 if isinstance(snapshot,list):
  for _p,sn in snapshot:_validate_decoded_snap_tree(sn)
  for path,snap in snapshot:_restore_single_path(Path(path),snap)
  return True
 if not isinstance(snapshot,dict)or not isinstance(snapshot.get('managed'),list):raise ValueError('invalid managed inventory snapshot')
 for _p,sn in snapshot.get('managed')or[]:_validate_decoded_snap_tree(sn)
 if isinstance(post_snapshot,dict):
  for _p,sn in post_snapshot.get('managed')or[]:_validate_decoded_snap_tree(sn)
 if isinstance(journal,dict)and isinstance(journal.get('post_states'),dict):
  for sn in journal['post_states'].values():_validate_decoded_snap_tree(sn)
 failed_preserved=[]
 for p_entry in reversed((journal or{}).get('preserved_repos')or[]if isinstance(journal,dict)else[]):
  if isinstance(p_entry,(list,tuple))and len(p_entry)>=3:
   crepo_s,hdir_s,was_mgd=(str(p_entry[0]),str(p_entry[1]),bool(p_entry[2]));fb_prev=p_entry[3]if len(p_entry)>=4 else wbverify._UNSET;fb_scope=str(p_entry[4])if len(p_entry)>=5 else '--local'
   if not was_mgd:
    try:wbverify.uninstall_repo_pre_push_hook(crepo_s,Path(hdir_s),dry=False,fallback_prev_hooks_path=fb_prev,fallback_config_scope=fb_scope)
    except RuntimeError as exc:print(f'ERROR: rollback failed restoring repo hooks in {crepo_s} ({exc}); retaining hook runtime binaries and recovery bundle for retry.',file=sys.stderr);failed_preserved.append(list(p_entry))
 if isinstance(journal,dict):journal['preserved_repos']=list(reversed(failed_preserved))
 ip=install_paths();journal_states=(journal or{}).get('post_states')if isinstance(journal,dict)else None;post_map=None
 if isinstance(journal_states,dict):post_map={os.path.abspath(str(k)):v for k,v in journal_states.items()}
 elif isinstance(post_snapshot,dict):post_map={os.path.abspath(str(p)):s for p,s in post_snapshot.get('managed')or[]}
 has_journal=post_map is not None;pre_snap_by_abs={os.path.abspath(str(p)):s for p,s in snapshot.get('managed')or[]};displaced_map={os.path.abspath(str(k)):os.path.abspath(str(v))for k,v in(((journal or{}).get('displaced_backups')or{}).items()if isinstance(journal,dict)else())};h_dir=home();gcfg=h_dir/'.gitconfig';gcfg_abs=os.path.abspath(str(gcfg));managed_gh=wbverify.managed_git_hooks_dir(ip['share']);has_gh_intent=bool(isinstance(journal,dict)and journal.get('global_hookspath'));gcfg_pre=pre_snap_by_abs.get(gcfg_abs)
 if gcfg_pre is not None:
  gcfg_ps=_lookup_recorded_post_snap(gcfg,post_map)if has_journal else None;_restore_single_path(gcfg,gcfg_pre,post_snap=gcfg_ps,has_post_journal=has_journal,allow_absent_override=gcfg_abs in displaced_map)
  if gcfg_abs in displaced_map and os.path.lexists(displaced_map[gcfg_abs])and(_snapshot_single_path(gcfg)==gcfg_pre):_remove_existing_path(Path(displaced_map[gcfg_abs]))
 gcfg_matches_pre=bool(gcfg_pre is not None and _snapshot_single_path(gcfg)==gcfg_pre);gh_cleanup_failed=False
 if has_gh_intent and(not gcfg_matches_pre)and gcfg.is_file()and(not gcfg.is_symlink()):
  try:
   git_env=dict(os.environ,HOME=str(h_dir));r_hp=subprocess.run(['git','config','--file',str(gcfg),'--get','core.hooksPath'],capture_output=True,text=True,env=git_env,timeout=3);cur_hp=os.path.expanduser(r_hp.stdout.strip())if r_hp.returncode==0 and r_hp.stdout.strip()else ''
   if r_hp.returncode not in(0,1):gh_cleanup_failed=True
   elif cur_hp and os.path.realpath(cur_hp)==os.path.realpath(managed_gh):
    r_un=subprocess.run(['git','config','--file',str(gcfg),'--unset','core.hooksPath'],check=False,capture_output=True,text=True,env=git_env,timeout=3);r_ver=subprocess.run(['git','config','--file',str(gcfg),'--get','core.hooksPath'],capture_output=True,text=True,env=git_env,timeout=3);rem_hp=os.path.expanduser(r_ver.stdout.strip())if r_ver.returncode==0 and r_ver.stdout.strip()else ''
    if r_un.returncode not in(0,5)or r_ver.returncode not in(0,1)or(rem_hp and os.path.realpath(rem_hp)==os.path.realpath(managed_gh)):gh_cleanup_failed=True
  except(OSError,subprocess.SubprocessError):gh_cleanup_failed=True
  if gh_cleanup_failed:print(f'ERROR: rollback failed unsetting global core.hooksPath in {gcfg}; retaining managed git-hooks and recovery bundle for retry.',file=sys.stderr)
 sys_activated=bool(isinstance(journal,dict)and journal.get('systemd_activated'));sys_timers=snapshot.get('systemd_timers')or{}if sys_activated else{};pre_timers_ok=_pre_stop_systemd_timers(sys_timers)if sys_activated else True;ret_list=[]
 if failed_preserved or gh_cleanup_failed:ret_list.extend([os.path.abspath(str(ip['bin']/'wb-git-pre-push')),os.path.abspath(str(ip['bin']/'wb-verify')),os.path.abspath(str(ip['lib'])),os.path.abspath(str(Path(wbconf.state_dir('git-hooks'))))])
 if gh_cleanup_failed:ret_list.append(os.path.abspath(str(managed_gh)))
 if not pre_timers_ok:ret_list.append(os.path.abspath(str(ip['systemd_user'])))
 retained_prefixes=tuple(ret_list)
 def _is_retained_runtime(cand_p:Path)->bool:
  if not retained_prefixes:return False
  ap=os.path.abspath(str(cand_p));return any((ap==pref or ap.startswith(pref+os.sep)for pref in retained_prefixes))
 for abs_dst_d,abs_bak_d in displaced_map.items():
  if abs_dst_d==gcfg_abs or _is_retained_runtime(Path(abs_dst_d)):continue
  if not os.path.lexists(abs_dst_d)and os.path.lexists(abs_bak_d):os.replace(abs_bak_d,abs_dst_d)
 ordered_managed=sorted(snapshot.get('managed')or[],key=lambda kv:1 if '.wb-chained' in Path(kv[0]).name else 0)
 for path,snap in ordered_managed:
  p_obj=Path(path);abs_po=os.path.abspath(str(p_obj))
  if abs_po==gcfg_abs or _is_retained_runtime(p_obj):continue
  if snap.get('kind')=='absent' and p_obj.name.startswith('pre-push.wb-chained')and p_obj.exists():
   sib_pp=os.path.abspath(str(p_obj.parent/'pre-push'));sib_pre=pre_snap_by_abs.get(sib_pp)
   if sib_pre is not None and _snapshot_single_path(Path(sib_pp))!=sib_pre:print(f'WARN: retaining backup {p_obj} because {sib_pp} had a concurrent edit conflict during rollback', file=sys.stderr);continue
  ps=_lookup_recorded_post_snap(p_obj,post_map)if has_journal else None;_restore_single_path(p_obj,snap,post_snap=ps,has_post_journal=has_journal,allow_absent_override=abs_po in displaced_map)
  if abs_po in displaced_map and os.path.lexists(displaced_map[abs_po])and(_snapshot_single_path(p_obj)==snap):_remove_existing_path(Path(displaced_map[abs_po]))
 seeded_hashes=(journal or{}).get('seeded_files')if isinstance(journal,dict)else None;norm_seeded={os.path.abspath(str(k)):v for k,v in(seeded_hashes or{}).items()}if seeded_hashes is not None else None
 for fp in snapshot.get('absent_seed_files')or[]:
  abs_s=os.path.abspath(str(fp));abs_fp=Path(abs_s)
  if norm_seeded is not None:
   expected_sha=norm_seeded.get(abs_s)
   if not expected_sha:continue
   if abs_fp.is_file()and(not abs_fp.is_symlink()):
    try:
     if hashlib.sha256(abs_fp.read_bytes()).hexdigest()==expected_sha:abs_fp.unlink()
    except OSError:pass
  elif abs_fp.is_file()and(not abs_fp.is_symlink()):
   try:abs_fp.unlink()
   except OSError:pass
 for dp in snapshot.get('absent_dirs')or[]:
  dp_obj=Path(dp)
  if _is_retained_runtime(dp_obj):continue
  if dp_obj.is_dir()and(not dp_obj.is_symlink()):
   try:dp_obj.rmdir()
   except OSError:pass
 timers_ok=_restore_systemd_timers(sys_timers,pre_ok=pre_timers_ok)if sys_activated else True
 if not timers_ok:print('ERROR: rollback failed restoring systemd user timer states; retaining recovery bundle for retry.',file=sys.stderr)
 return len(failed_preserved)==0 and(not gh_cleanup_failed)and timers_ok

def _encode_snap_json(snap):
 _validate_decoded_snap_tree(snap);out={'kind':snap['kind']}
 if snap['kind']=='symlink':out['link']=snap['link']
 elif snap['kind']=='file':out['mode']=snap['mode'];out['b64']=base64.b64encode(snap['bytes']).decode('ascii')
 elif snap['kind']=='dir':out['mode']=snap['mode'];out['entries']=[[n,_encode_snap_json(s)]for n,s in snap['entries']]
 return out

def _decode_snap_json(doc):
 import binascii as _ba
 if not isinstance(doc,dict):raise ValueError('snapshot JSON entry must be an object')
 kind=doc.get('kind')
 if kind=='absent':return{'kind':'absent'}
 if kind=='symlink':
  lnk=doc.get('link')
  if not isinstance(lnk,str)or not lnk:raise ValueError('symlink snapshot requires non-empty link')
  return{'kind':'symlink','link':lnk}
 if kind=='file':
  m=doc.get('mode');b64=doc.get('b64')
  if not isinstance(m,int)or isinstance(m,bool)or(not 0<=m<=4095)or(not isinstance(b64,str)):raise ValueError('invalid file snapshot fields')
  try:_c=base64.b64decode(b64.encode('ascii'),validate=True)
  except(_ba.Error,UnicodeEncodeError)as exc:raise ValueError(f'invalid base64 in file snapshot: {exc}')from exc
  return{'kind':'file','mode':int(m),'bytes':_c}
 if kind=='dir':
  m=doc.get('mode');_d=doc.get('entries')
  if not isinstance(m,int)or isinstance(m,bool)or(not 0<=m<=4095)or(not isinstance(_d,list)):raise ValueError('invalid dir snapshot fields')
  _b=[]
  for _a in _d:
   if not isinstance(_a,(list,tuple))or len(_a)!=2 or(not isinstance(_a[0],str))or(not _a[0])or('/' in _a[0])or(_a[0]in('.','..')):raise ValueError('invalid dir snapshot child')
   _b.append((_a[0],_decode_snap_json(_a[1])))
  return{'kind':'dir','mode':int(m),'entries':_b}
 raise ValueError(f'unknown snapshot kind: {kind!r}')

def _serialize_inventory_json(inv):
 return{'managed':[[str(p),_encode_snap_json(s)]for p,s in inv.get('managed')or[]],'absent_seed_files':[str(p)for p in inv.get('absent_seed_files')or[]],'absent_dirs':[str(p)for p in inv.get('absent_dirs')or[]],'systemd_timers':{k:list(v)for k,v in(inv.get('systemd_timers')or{}).items()}}

def _deserialize_inventory_json(doc):
 if not isinstance(doc,dict)or not isinstance(doc.get('managed'),list):raise ValueError('inventory JSON requires managed list')
 _a=[]
 for _b in doc['managed']:
  if not isinstance(_b,(list,tuple))or len(_b)!=2 or(not isinstance(_b[0],str))or(not _b[0]):raise ValueError('invalid managed entry')
  _a.append((Path(_b[0]),_decode_snap_json(_b[1])))
 asf=doc.get('absent_seed_files')if 'absent_seed_files' in doc else[];adirs=doc.get('absent_dirs')if 'absent_dirs' in doc else[];_c=doc.get('systemd_timers')if 'systemd_timers' in doc else{}
 if not isinstance(asf,list)or any((not isinstance(x,str)or not x for x in asf)):raise ValueError('invalid absent_seed_files')
 if not isinstance(adirs,list)or any((not isinstance(x,str)or not x for x in adirs)):raise ValueError('invalid absent_dirs')
 if not isinstance(_c,dict):raise ValueError('invalid systemd_timers')
 _d={}
 for k,v in _c.items():
  if not isinstance(k,str)or not isinstance(v,(list,tuple))or len(v)not in(2,3,4)or(not isinstance(v[0],bool))or(not isinstance(v[1],bool)):raise ValueError('invalid systemd_timers entry')
  knd_v=str(v[2])if len(v)>=3 else 'present';_e=str(v[3])if len(v)==4 else 'enabled' if v[0]else 'disabled'
  if knd_v not in('present','absent'):raise ValueError(f'invalid systemd timer state kind: {knd_v!r}')
  _d[k]=(v[0],v[1],knd_v,_e)
 return{'managed':_a,'absent_seed_files':[Path(p)for p in asf],'absent_dirs':[Path(p)for p in adirs],'systemd_timers':_d}

def _private_tx_dir():
 d=home()/'.cache'/'factorio-workbench'/'install-tx'
 if d.is_symlink():raise RuntimeError(f'refused symlinked transaction directory: {d}')
 d.mkdir(parents=True,mode=448,exist_ok=True);st=d.lstat()
 if not stat.S_ISDIR(st.st_mode)or(hasattr(os,'getuid')and st.st_uid!=os.getuid()):raise RuntimeError(f'transaction directory {d} is not a private user-owned directory')
 os.chmod(d,448);return d

@contextmanager
def _hold_tx_lock():
 tx_dir=_private_tx_dir();lock_p=tx_dir/'.tx.lock';fd=os.open(str(lock_p),os.O_RDWR|os.O_CREAT,384)
 try:
  if fcntl is not None:fcntl.flock(fd,fcntl.LOCK_EX)
  yield tx_dir
 finally:
  if fcntl is not None:
   try:
    fcntl.flock(fd,fcntl.LOCK_UN)
   except OSError:pass
  try:
   os.close(fd)
  except OSError:pass

def _clear_pending_rollback_unlocked(tx_dir,_step_hook=None):
 bp=tx_dir/'pending.json';_c=tx_dir/'journal.jsonl'
 if os.path.lexists(_c)and bp.is_file()and(not bp.is_symlink()):
  _b=os.path.realpath(str(home()))
  try:
   _a=json.loads(bp.read_text(encoding='utf-8'))
   if isinstance(_a,dict)and isinstance(_a.get('home'),str)and _a['home']:_b=_a['home']
  except(OSError,UnicodeDecodeError,ValueError):pass
  _d=(json.dumps({'tx_completed':True,'ts':time.time(),'home':_b,'tx_id':'completed'})+NL).encode('utf-8');cfd,_e=tempfile.mkstemp(prefix='.pending-done-',suffix='.tmp',dir=str(tx_dir));_f=Path(_e)
  try:
   try:os.fchmod(cfd,384);wbconf.write_all_bytes(cfd,_d);os.fsync(cfd)
   finally:os.close(cfd)
   os.replace(_f,bp);wbconf.fsync_dir(tx_dir)
  finally:
   if os.path.lexists(_f):_f.unlink(missing_ok=True)
  if _step_hook is not None:_step_hook('after_mark_completed')
 if _c.is_file()or _c.is_symlink():_c.unlink(missing_ok=True);wbconf.fsync_dir(tx_dir)
 if _step_hook is not None:_step_hook('after_wal_unlink')
 if bp.is_file()or bp.is_symlink():bp.unlink(missing_ok=True);wbconf.fsync_dir(tx_dir)

def _save_pending_rollback_bundle(tx_dir,snapshot,post_snapshot,journal,tx_id='',rollback_incomplete=False,install_in_progress=False):
 bp=tx_dir/'pending.json';_a={os.path.abspath(str(k)):_encode_snap_json(v)for k,v in(journal.get('post_states')or{}).items()};doc={'ts':time.time(),'home':os.path.realpath(str(home())),'repo_real':os.path.realpath(str(REPO)),'ppid':os.getppid(),'tx_id':tx_id or 'rollback-recovery','rollback_incomplete':bool(rollback_incomplete),'install_in_progress':bool(install_in_progress),'snapshot':_serialize_inventory_json(snapshot),'post_snapshot':_serialize_inventory_json(post_snapshot)if isinstance(post_snapshot,dict)else None,'journal':{'seeded_files':{os.path.abspath(str(k)):v for k,v in(journal.get('seeded_files')or{}).items()},'post_states':_a,'preserved_repos':list(journal.get('preserved_repos')or[]),'displaced_backups':{os.path.abspath(str(k)):os.path.abspath(str(v))for k,v in(journal.get('displaced_backups')or{}).items()},'global_hookspath':list(journal.get('global_hookspath')or[]),'systemd_activated':bool(journal.get('systemd_activated'))}};_d=(json.dumps(doc)+NL).encode('utf-8');tf=tempfile.NamedTemporaryFile(mode='wb',dir=str(tx_dir),prefix='.pending-',suffix='.tmp',delete=False);_b=Path(tf.name)
 try:
  tf.close();os.chmod(_b,384);fd=os.open(str(_b),os.O_WRONLY|os.O_TRUNC)
  try:wbconf.write_all_bytes(fd,_d);os.fsync(fd)
  finally:os.close(fd)
  os.replace(_b,bp);_c=tx_dir/'journal.jsonl'
  if _c.is_file()or _c.is_symlink():_c.unlink(missing_ok=True)
  wbconf.fsync_dir(tx_dir)
 except BaseException:_b.unlink(missing_ok=True);raise

def _peek_pending_rollback_unlocked(tx_dir,req_tx_id='',read_only=False,max_age_s=300.0,allow_any_tx=False,allow_foreign_repo=False):
 if read_only:return None
 bp=tx_dir/'pending.json';wal_p=tx_dir/'journal.jsonl'
 if bp.is_symlink()or wal_p.is_symlink():raise _CorruptRecoveryBundleError(f'refused symlinked recovery bundle/journal in {tx_dir}')
 if not os.path.lexists(bp):
  if os.path.lexists(wal_p):raise _CorruptRecoveryBundleError(f'orphan recovery journal without pending.json: {wal_p}')
  return None
 if not bp.is_file():raise _CorruptRecoveryBundleError(f'non-regular recovery bundle: {bp}')
 try:
  st=bp.lstat()
  if hasattr(os,'getuid')and st.st_uid!=os.getuid():raise _CorruptRecoveryBundleError(f'recovery bundle {bp} is not owned by current user')
  doc=json.loads(bp.read_text(encoding='utf-8'))
 except _CorruptRecoveryBundleError:raise
 except(OSError,UnicodeDecodeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'unreadable or malformed recovery bundle {bp}: {exc}')from exc
 if not isinstance(doc,dict):raise _CorruptRecoveryBundleError(f'invalid recovery bundle root in {bp}')
 if doc.get('tx_completed')is True:
  if doc.get('home')==os.path.realpath(str(home())):
   if wal_p.is_file()or wal_p.is_symlink():wal_p.unlink(missing_ok=True);wbconf.fsync_dir(tx_dir)
   bp.unlink(missing_ok=True);wbconf.fsync_dir(tx_dir)
  return None
 _f=str(doc.get('tx_id')or '').strip()
 if not _f or not isinstance(doc.get('snapshot'),dict):raise _CorruptRecoveryBundleError(f'incomplete recovery bundle metadata in {bp}')
 try:_q=float(doc.get('ts')or 0.0)
 except(TypeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'invalid timestamp in recovery bundle {bp}: {exc}')from exc
 _g=bool(doc.get('install_in_progress'));_e=bool(doc.get('rollback_incomplete'))or _g
 if not _e and(not os.path.lexists(wal_p))and(time.time()-_q>max_age_s):
  if doc.get('home')==os.path.realpath(str(home())):bp.unlink(missing_ok=True)
  return None
 if doc.get('home')!=os.path.realpath(str(home())):return None
 if not allow_foreign_repo and doc.get('repo_real')and(doc.get('repo_real')!=os.path.realpath(str(REPO))):return None
 if not allow_any_tx and _f!=req_tx_id and(not(_e and(not req_tx_id))):return None
 try:
  raw_j=doc.get('journal')or{}
  if not isinstance(raw_j,dict):raise ValueError('journal must be a dict')
  _a={k:_decode_snap_json(v)for k,v in(raw_j.get('post_states')or{}).items()};_h=dict(raw_j.get('seeded_files')or{});_d=list(raw_j.get('preserved_repos')or[]);_c={os.path.abspath(str(k)):os.path.abspath(str(v))for k,v in(raw_j.get('displaced_backups')or{}).items()};_i=list(raw_j.get('global_hookspath')or[]);_m=bool(raw_j.get('systemd_activated'));_k=_deserialize_inventory_json(doc['snapshot']);_o=doc.get('post_snapshot');_p=_deserialize_inventory_json(_o)if isinstance(_o,dict)else None
 except(KeyError,TypeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'damaged recovery snapshot in {bp}: {exc}')from exc
 if os.path.lexists(wal_p):
  if not wal_p.is_file():raise _CorruptRecoveryBundleError(f'non-regular recovery journal: {wal_p}')
  try:_n=wal_p.read_bytes()
  except OSError as exc:raise _CorruptRecoveryBundleError(f'unreadable recovery journal {wal_p}: {exc}')from exc
  _j=_n.splitlines(keepends=True)
  for idx_w,_l in enumerate(_j):
   if not _l.endswith(b'\n'):
    if idx_w==len(_j)-1:break
    raise _CorruptRecoveryBundleError(f'unterminated interior journal record at {wal_p}:{idx_w+1}')
   if not _l.strip():continue
   try:_b=json.loads(_l.decode('utf-8'))
   except(UnicodeDecodeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'corrupt journal record at {wal_p}:{idx_w+1}: {exc}')from exc
   if not isinstance(_b,dict):raise _CorruptRecoveryBundleError(f'non-object journal record at {wal_p}:{idx_w+1}')
   wop=_b.get('op')
   try:
    if wop=='post' and isinstance(_b.get('path'),str)and isinstance(_b.get('snap'),dict):_a[os.path.abspath(_b['path'])]=_decode_snap_json(_b['snap'])
    elif wop=='displace' and isinstance(_b.get('path'),str)and isinstance(_b.get('backup'),str)and isinstance(_b.get('snap'),dict):_r=os.path.abspath(_b['path']);_c[_r]=os.path.abspath(_b['backup']);_a[_r]=_decode_snap_json(_b['snap'])
    elif wop=='seed' and isinstance(_b.get('path'),str)and isinstance(_b.get('sha256'),str):_h[os.path.abspath(_b['path'])]=_b['sha256']
    elif wop=='repo' and isinstance(_b.get('entry'),list)and(len(_b['entry'])>=3):
     if _b['entry']not in _d:_d.append(_b['entry'])
    elif wop=='global_hookspath' and isinstance(_b.get('gitconfig'),str)and isinstance(_b.get('hooks_dir'),str):_i=[os.path.abspath(_b['gitconfig']),os.path.abspath(_b['hooks_dir'])]
    elif wop=='systemd_activate':_m=True
    else:raise ValueError(f'unrecognized or malformed op {wop!r}')
   except(KeyError,TypeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'invalid journal entry at {wal_p}:{idx_w+1}: {exc}')from exc
 return{'tx_id':_f,'repo_real':str(doc.get('repo_real')or ''),'rollback_incomplete':_e,'install_in_progress':_g,'snapshot':_k,'post_snapshot':_p,'journal':{'seeded_files':_h,'post_states':_a,'preserved_repos':_d,'displaced_backups':_c,'global_hookspath':_i,'systemd_activated':_m}}

def _has_foreign_incomplete_recovery_unlocked(tx_dir):
 bp=tx_dir/'pending.json'
 if not bp.is_file()or bp.is_symlink():return None
 try:
  st=bp.lstat()
  if hasattr(os,'getuid')and st.st_uid!=os.getuid():return None
  doc=json.loads(bp.read_text(encoding='utf-8'))
  if not isinstance(doc,dict)or doc.get('home')!=os.path.realpath(str(home())):return None
  if not(bool(doc.get('rollback_incomplete'))or bool(doc.get('install_in_progress'))):return None
  rr=str(doc.get('repo_real')or '')
  if rr and rr!=os.path.realpath(str(REPO)):return rr
 except Exception:return None
 return None

def run_install_with_rollback(args,_before_replace_hook=None)->int:
 global _ACTIVE_POST_STATES,_ACTIVE_DISPLACED_BACKUPS,_ACTIVE_PRE_SNAPSHOT,_ACTIVE_BEFORE_REPLACE_HOOK,_ACTIVE_JOURNAL_WAL_PATH
 try:_validate_install_destination_roots(enable_systemd=bool(getattr(args,'systemd',False)),harnesses_arg=getattr(args,'harnesses',None))
 except RuntimeError as exc:print(f'ERROR: {exc}',file=sys.stderr);return 1
 if getattr(args,'dry_run',False):return cmd_install(args)
 if getattr(args,'harnesses',None):
  chosen=[x.strip().lower()for x in args.harnesses.split(',')if x.strip()]
  if not chosen or[x for x in chosen if x not in VALID_HARNESSES]:return cmd_install(args)
 with _hold_tx_lock()as tx_dir:
  try:existing_tx=_peek_pending_rollback_unlocked(tx_dir,allow_any_tx=True,allow_foreign_repo=True)
  except _CorruptRecoveryBundleError as exc:print(f'ERROR: refusing install while recovery transaction is damaged/unreadable ({exc}).',file=sys.stderr);return 1
  if existing_tx is not None:msg_kind='incomplete rollback recovery' if existing_tx.get('rollback_incomplete')else 'paired install transaction';print(f"ERROR: {msg_kind} {existing_tx['tx_id']!r} is still awaiting './install.sh check'; complete recovery/check before starting another installation.",file=sys.stderr);return 1
  enable_sys=bool(getattr(args,'systemd',False))
  try:snapshot=snapshot_managed_inventory(enable_systemd=enable_sys)
  except RuntimeError as exc:print(f'ERROR: {exc}',file=sys.stderr);return 1
  post_states={};displaced_backups={};journal={'seeded_files':{},'post_states':post_states,'displaced_backups':displaced_backups};post_snapshot=None;tx_id=str(getattr(args,'tx_id',None)or os.environ.get('WB_INSTALL_TX_ID')or '').strip();_save_pending_rollback_bundle(tx_dir,snapshot,None,journal,tx_id=tx_id or 'in-progress-install',rollback_incomplete=True,install_in_progress=True);_ACTIVE_POST_STATES=post_states;_ACTIVE_DISPLACED_BACKUPS=displaced_backups;_ACTIVE_PRE_SNAPSHOT={os.path.abspath(str(p)):s for p,s in snapshot.get('managed')or[]};_ACTIVE_BEFORE_REPLACE_HOOK=_before_replace_hook;_ACTIVE_JOURNAL_WAL_PATH=tx_dir/'journal.jsonl'
  try:
   rc=cmd_install(args,journal=journal);_ACTIVE_POST_STATES=None;_ACTIVE_DISPLACED_BACKUPS=None;_ACTIVE_PRE_SNAPSHOT=None;_ACTIVE_BEFORE_REPLACE_HOOK=None;_ACTIVE_JOURNAL_WAL_PATH=None
   if rc!=0:
    print(f'ERROR: install failed (exit {rc}); rolling back full managed-file inventory.',file=sys.stderr);rb_ok=restore_managed_inventory(snapshot,journal=journal,post_snapshot=None)
    if rb_ok:_clear_pending_rollback_unlocked(tx_dir)
    else:_save_pending_rollback_bundle(tx_dir,snapshot,snapshot_managed_inventory(enable_systemd=enable_sys),journal,tx_id=tx_id or 'rollback-recovery',rollback_incomplete=True)
    return rc
   post_snapshot=snapshot_managed_inventory(enable_systemd=enable_sys);explicit_check=bool(getattr(args,'check_after',False))
   if explicit_check or not tx_id:
    chk_rc=cmd_check(args,quiet_fast=not explicit_check)
    if chk_rc!=0:
     print(f'ERROR: post-install check failed (exit {chk_rc}); rolling back full managed-file inventory.',file=sys.stderr);rb_ok=restore_managed_inventory(snapshot,journal=journal,post_snapshot=post_snapshot)
     if rb_ok:_clear_pending_rollback_unlocked(tx_dir)
     else:_save_pending_rollback_bundle(tx_dir,snapshot,post_snapshot,journal,tx_id=tx_id or 'rollback-recovery',rollback_incomplete=True)
     return chk_rc
    _clear_pending_rollback_unlocked(tx_dir)
   else:_save_pending_rollback_bundle(tx_dir,snapshot,post_snapshot,journal,tx_id=tx_id)
   return 0
  except SystemExit as sexc:
   _ACTIVE_POST_STATES=None;_ACTIVE_DISPLACED_BACKUPS=None;_ACTIVE_PRE_SNAPSHOT=None;_ACTIVE_BEFORE_REPLACE_HOOK=None;_ACTIVE_JOURNAL_WAL_PATH=None;code=sexc.code if isinstance(sexc.code,int)else 1 if sexc.code else 0
   if code!=0:
    print(f'ERROR: install exited ({code}); rolling back full managed-file inventory.',file=sys.stderr);rb_ok=restore_managed_inventory(snapshot,journal=journal,post_snapshot=post_snapshot)
    if rb_ok:_clear_pending_rollback_unlocked(tx_dir)
    else:_save_pending_rollback_bundle(tx_dir,snapshot,post_snapshot or snapshot_managed_inventory(enable_systemd=enable_sys),journal,tx_id='rollback-recovery',rollback_incomplete=True)
   else:_clear_pending_rollback_unlocked(tx_dir)
   raise
  except BaseException as exc:
   _ACTIVE_POST_STATES=None;_ACTIVE_DISPLACED_BACKUPS=None;_ACTIVE_PRE_SNAPSHOT=None;_ACTIVE_BEFORE_REPLACE_HOOK=None;_ACTIVE_JOURNAL_WAL_PATH=None;print(f'ERROR: install interrupted/failed ({exc}); rolling back full managed-file inventory.',file=sys.stderr);rb_ok=restore_managed_inventory(snapshot,journal=journal,post_snapshot=post_snapshot)
   if rb_ok:_clear_pending_rollback_unlocked(tx_dir)
   else:_save_pending_rollback_bundle(tx_dir,snapshot,post_snapshot or snapshot_managed_inventory(enable_systemd=enable_sys),journal,tx_id='rollback-recovery',rollback_incomplete=True)
   if isinstance(exc,KeyboardInterrupt):raise
   return 1
def main(argv:List[str])->int:
 ap=argparse.ArgumentParser(description='Install, check, or uninstall factorio-travel-setup.');ap.add_argument('action',nargs='?',default='install',choices=('install','check','uninstall'));ap.add_argument('--symlink',action='store_true',help='Symlink files into repo instead of copying');ap.add_argument('--systemd',action='store_true',help='Enable systemd --user vault-backup.timer on Linux');ap.add_argument('--harnesses',default=None,help='Comma-separated harnesses to save in config.json (e.g. antigravity,codex)');ap.add_argument('--dry-run',action='store_true',help='Print actions without changing anything')
 ap.add_argument('--check-after',action='store_true',help='Run `check` immediately after install and roll back full inventory on failure');ap.add_argument('--tx-id',default='',help='Optional transaction identifier pairing install and check');ap.add_argument('--read-only',action='store_true',help='Run diagnostic check without consuming or rolling back any pending install transaction');args=ap.parse_args(argv)
 if args.dry_run and args.action!='install':
  print(f"ERROR: --dry-run is only supported for 'install' (got action {args.action!r}).",file=sys.stderr);return 2
 if args.action=='check':
  if args.read_only:return cmd_check(args)
  req_tx=str(args.tx_id or os.environ.get('WB_INSTALL_TX_ID')or '')
  with _hold_tx_lock()as tx_dir:
   try:
    pending=_peek_pending_rollback_unlocked(tx_dir,req_tx_id=req_tx,read_only=bool(args.read_only))
   except _CorruptRecoveryBundleError as exc:
    print(f'ERROR: recovery transaction is damaged/unreadable ({exc}); preserving bundle untouched.',file=sys.stderr);return 1
   if pending is not None and pending.get('rollback_incomplete'):
    rb_ok=restore_managed_inventory(pending['snapshot'],journal=pending.get('journal'),post_snapshot=pending.get('post_snapshot'))
    if rb_ok:_clear_pending_rollback_unlocked(tx_dir)
    else:_save_pending_rollback_bundle(tx_dir,pending['snapshot'],pending['post_snapshot'],pending['journal'],tx_id=pending.get('tx_id')or req_tx or 'rollback-recovery',rollback_incomplete=True)
    return 1 
   try:
    rc=cmd_check(args)
   except KeyboardInterrupt:raise
   except BaseException as exc:
    if pending is not None:
     print(f'ERROR: post-install check raised ({exc}); rolling back full managed-file inventory from preceding install.',file=sys.stderr);rb_ok=restore_managed_inventory(pending['snapshot'],journal=pending.get('journal'),post_snapshot=pending.get('post_snapshot'))
     if rb_ok:_clear_pending_rollback_unlocked(tx_dir)
     else:_save_pending_rollback_bundle(tx_dir,pending['snapshot'],pending['post_snapshot'],pending['journal'],tx_id=pending.get('tx_id')or req_tx or 'rollback-recovery',rollback_incomplete=True)
    if isinstance(exc,SystemExit):raise
    return 1 
   if pending is not None:
    if rc!=0:
     print(f'ERROR: post-install check failed (exit {rc}); rolling back full managed-file inventory from preceding install.',file=sys.stderr);rb_ok=restore_managed_inventory(pending['snapshot'],journal=pending.get('journal'),post_snapshot=pending.get('post_snapshot'))
     if rb_ok:_clear_pending_rollback_unlocked(tx_dir)
     else:_save_pending_rollback_bundle(tx_dir,pending['snapshot'],pending['post_snapshot'],pending['journal'],tx_id=pending.get('tx_id')or req_tx or 'rollback-recovery',rollback_incomplete=True)
    else:_clear_pending_rollback_unlocked(tx_dir)
   return rc 
 if args.action=='uninstall':
  with _hold_tx_lock()as tx_dir:
   foreign_rr=_has_foreign_incomplete_recovery_unlocked(tx_dir)
   if foreign_rr is not None:
    print(f"ERROR: incomplete rollback recovery bundle from checkout {foreign_rr!r} is pending; complete './install.sh check' from {foreign_rr!r} before uninstalling.",file=sys.stderr);return 1
   try:
    pending_u=_peek_pending_rollback_unlocked(tx_dir,req_tx_id='')
   except _CorruptRecoveryBundleError as exc:
    print(f'ERROR: refusing uninstall while recovery transaction is damaged/unreadable ({exc}).',file=sys.stderr);return 1
   if pending_u is not None and pending_u.get('rollback_incomplete'):
    rb_ok=restore_managed_inventory(pending_u['snapshot'],journal=pending_u.get('journal'),post_snapshot=pending_u.get('post_snapshot'))
    if not rb_ok:
     _save_pending_rollback_bundle(tx_dir,pending_u['snapshot'],pending_u['post_snapshot'],pending_u['journal'],tx_id=pending_u.get('tx_id')or 'rollback-recovery',rollback_incomplete=True,install_in_progress=bool(pending_u.get('install_in_progress')));print("ERROR: cannot uninstall while incomplete rollback recovery is blocked; resolve repository lock/conflict and run './install.sh check' first.",file=sys.stderr);return 1
    _clear_pending_rollback_unlocked(tx_dir)
    if not install_paths()['manifest'].exists():
     print('Completed pending rollback recovery; workbench uninstalled.');return 0
   un_rc=cmd_uninstall(args)
   if un_rc==0:_clear_pending_rollback_unlocked(tx_dir)
   return un_rc 
 return run_install_with_rollback(args)
if __name__ =='__main__':
 sys .exit (main (sys .argv [1 :]))
