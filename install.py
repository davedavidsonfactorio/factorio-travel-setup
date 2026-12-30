#!/usr/bin/env python3
"""Portable installer for agent-workbench (Ubuntu/Linux + macOS).

Usage:
  ./install.sh [install] [--harnesses antigravity,codex] [--symlink] [--systemd] [--prune-unselected-harnesses] [--dry-run]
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
import wbpacks
from wbpacks import lab_dir
import wbverify
from adapters import antigravity as antigravity_adapter
from adapters import claude as claude_adapter
from adapters import codex as codex_adapter
from adapters import gemini as gemini_adapter

BLOCK_BEGIN = "<!-- factorio-workbench: begin -->"
BLOCK_END = "<!-- factorio-workbench: end -->"


SYSTEMD_UNITS = (
    "vault-backup.service",
    "vault-backup.timer",
    "wb-clean.service",
    "wb-clean.timer",
)
# Original vault-backup service from a0ee1b6, before vault-sync.
LEGACY_UNIT_DIGESTS = {
    "vault-backup.service": "e8cbba83c66a84b948d5b4fab127c125f31e6dd5e5fd58d1389eb901c22f8205",
}


def _managed_unit(path: Path) -> bool:
    if path.name not in SYSTEMD_UNITS:
        return False
    if path.parent.resolve() != home().resolve() / ".config/systemd/user":
        return False
    try:
        if path.is_symlink() or not path.is_file():
            return False
        content = path.read_bytes()
        return content == (REPO / "systemd" / path.name).read_bytes() or hashlib.sha256(
            content
        ).hexdigest() == LEGACY_UNIT_DIGESTS.get(path.name)
    except OSError:
        return False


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
        "tools": share / "tools",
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
 b=(json.dumps(entry)+NL).encode('utf-8');a=os.open(str(_ACTIVE_JOURNAL_WAL_PATH),os.O_WRONLY|os.O_CREAT|os.O_APPEND|getattr(os,'O_NOFOLLOW',0),384)
 try:
  wbconf.write_all_bytes(a,b)
  if fsync_disk:os.fsync(a)
 finally:os.close(a)


def _record_mutation_intent(path,expected_snap,force_fsync=False):
 a=os.path.abspath(str(path))
 if _ACTIVE_POST_STATES is not None:_ACTIVE_POST_STATES[a]=expected_snap
 _append_journal_wal({'op':'post','path':a,'snap':_encode_snap_json(expected_snap)},fsync_disk=force_fsync or os.path.basename(a)in _FSYNC_SHARED_BASENAMES)


def _record_displacement_intent(dst,old_dir,expected_snap):
 a=os.path.abspath(str(dst));b=os.path.abspath(str(old_dir))
 if _ACTIVE_POST_STATES is not None:_ACTIVE_POST_STATES[a]=expected_snap
 if _ACTIVE_DISPLACED_BACKUPS is not None:_ACTIVE_DISPLACED_BACKUPS[a]=b
 _append_journal_wal({'op':'displace','path':a,'backup':b,'snap':_encode_snap_json(expected_snap)},fsync_disk=True)


def _record_hook_before_mutate(dst,staged_src):
 a=_snapshot_single_path(staged_src)if staged_src is not None else{'kind':'absent'};_record_mutation_intent(dst,a,force_fsync=True)


def _record_post_state(path):
 if _ACTIVE_POST_STATES is not None:
  a=os.path.abspath(str(path));b=_snapshot_single_path(Path(a));c=_ACTIVE_POST_STATES.get(a);_ACTIVE_POST_STATES[a]=b
  if c!=b:_append_journal_wal({'op':'post','path':a,'snap':_encode_snap_json(b)},fsync_disk=os.path.basename(a)in _FSYNC_SHARED_BASENAMES)


def _assert_shared_config_unchanged(path):
 if _ACTIVE_PRE_SNAPSHOT is None:return
 a=os.path.abspath(str(path))
 if _ACTIVE_POST_STATES is not None and a in _ACTIVE_POST_STATES:b=_ACTIVE_POST_STATES.get(a)
 else:b=_ACTIVE_PRE_SNAPSHOT.get(a)
 if b is not None and _snapshot_single_path(Path(a))!=b:raise RuntimeError(f'concurrent user modification detected on shared configuration file {path} during installation; aborting and rolling back to preserve user edits')


def _maybe_simulate_concurrent_edit(path):
 if _ACTIVE_BEFORE_REPLACE_HOOK is not None:_ACTIVE_BEFORE_REPLACE_HOOK(path)


def _check_unmanaged_dir_entries(src,dst):
 if not dst.is_dir()or dst.is_symlink():return None
 if not src.is_dir():
  for g in sorted(dst.iterdir(),key=lambda x:x.name):return g.name
  return None
 for d,h,i in os.walk(dst,followlinks=False):
  a=Path(d).relative_to(dst);f=src/a if str(a)!='.' else src
  for b in sorted(h):
   j=Path(d)/b;e=str(a/b if str(a)!='.' else Path(b))
   if j.is_symlink()or not(f/b).is_dir():return e
  for c in sorted(i):
   k=Path(d)/c;e=str(a/c if str(a)!='.' else Path(c))
   if k.is_symlink()or not(f/c).is_file():return e
 return None

def _place(src:Path,dst:Path,symlink:bool,executable:bool,dry:bool) ->None:
 unmgd=_check_unmanaged_dir_entries(src,dst)
 if unmgd is not None:raise OSError(f'refusing to overwrite directory {dst} containing unmanaged entry {unmgd!r}; move or remove custom files first')
 if dry:
  print(f"  [dry] {'link' if symlink else 'copy'} {dst} <- {src}");return
 dst.parent.mkdir(parents=True,exist_ok=True);sim_fail=os.environ.get("WB_SIMULATE_WRITE_FAIL")or ""

 if symlink:
  stage_box=Path(tempfile.mkdtemp(prefix=f".{dst.name}.",suffix=".stage",dir=str(dst.parent)));tmp_link=stage_box/dst.name;tmp_link.symlink_to(src)
  try:
   if dst.is_dir()and not dst.is_symlink():
    old_dir=dst.parent/f".{dst.name}.{os.getpid()}.{os.urandom(6).hex()}.old"
    if os.path.lexists(old_dir):raise FileExistsError(f"refusing existing backup destination: {old_dir}")
    exp_lnk_snap=_snapshot_single_path(tmp_link);_record_displacement_intent(dst,old_dir,exp_lnk_snap);os.replace(dst,old_dir)
    try:
     if sim_fail=="symlink_swap":raise OSError("Simulated symlink swap failure after moving directory aside")
     os.replace(tmp_link,dst);_record_post_state(dst)
    except BaseException:
     if os.path.lexists(old_dir)and not os.path.lexists(dst):os.replace(old_dir,dst)
     raise
    _remove_existing_path(old_dir)
   else:
    _record_mutation_intent(dst,_snapshot_single_path(tmp_link));os.replace(tmp_link,dst);_record_post_state(dst)
  finally:
   if os.path.lexists(tmp_link):_remove_existing_path(tmp_link)
   if os.path.lexists(stage_box):_remove_existing_path(stage_box)
  return

 if src.is_dir():
  stage_box=Path(tempfile.mkdtemp(prefix=f".{dst.name}.",suffix=".stage",dir=str(dst.parent)));tmp_dir=stage_box/dst.name
  try:
   shutil.copytree(src,tmp_dir)
   if sim_fail=="copytree":raise OSError("Simulated copytree failure before swap")
   old_dir=dst.parent/f".{dst.name}.{os.getpid()}.{os.urandom(6).hex()}.old"
   if os.path.lexists(old_dir):raise FileExistsError(f"refusing existing backup destination: {old_dir}")
   exp_dir_snap=_snapshot_single_path(tmp_dir);had_existing=os.path.lexists(dst)
   if had_existing:
    _record_displacement_intent(dst,old_dir,exp_dir_snap);os.replace(dst,old_dir)
   else:_record_mutation_intent(dst,exp_dir_snap)
   try:
    if sim_fail=="swap_after_move":raise OSError("Simulated swap failure after moving dst aside")
    os.replace(tmp_dir,dst);_record_post_state(dst)
   except BaseException:
    if had_existing and os.path.lexists(old_dir)and not os.path.lexists(dst):os.replace(old_dir,dst)
    raise
   if had_existing and os.path.lexists(old_dir):_remove_existing_path(old_dir)
  finally:
   if os.path.lexists(tmp_dir):_remove_existing_path(tmp_dir)
   if os.path.lexists(stage_box):_remove_existing_path(stage_box)
  return

 tfd_p,tmp_p_s=tempfile.mkstemp(prefix=f".{dst.name}.",suffix=".tmp",dir=str(dst.parent));os.close(tfd_p);tmp_file=Path(tmp_p_s)
 try:
  shutil.copy2(src,tmp_file)
  if sim_fail=="copy2":raise OSError("Simulated copy2 failure before swap")
  if executable:tmp_file.chmod(tmp_file.stat().st_mode|stat.S_IXUSR|stat.S_IXGRP|stat.S_IXOTH)
  if dst.is_dir()and not dst.is_symlink():
   old_dir=dst.parent/f".{dst.name}.{os.getpid()}.{os.urandom(6).hex()}.old"
   if os.path.lexists(old_dir):raise FileExistsError(f"refusing existing backup destination: {old_dir}")
   exp_file_snap=_snapshot_single_path(tmp_file);_record_displacement_intent(dst,old_dir,exp_file_snap);os.replace(dst,old_dir)
   try:
    os.replace(tmp_file,dst);_record_post_state(dst)
   except BaseException:
    if os.path.lexists(old_dir)and not os.path.lexists(dst):os.replace(old_dir,dst)
    raise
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
    _write_rules(path, updated)


def _write_rules(path: Path, updated: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    target_mode = path.lstat().st_mode & 0o777 if path.exists() else 0o600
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


def _remove_block(path: Path, dry: bool = False) -> None:
    if path.is_symlink() or not path.is_file():
        return
    text = path.read_bytes().decode("utf-8")
    before, begin, rest = text.partition(BLOCK_BEGIN)
    _, end, after = rest.partition(BLOCK_END)
    if not begin or not end:
        return
    if dry:
        print(f"  [dry] remove marked block in {path}")
        return
    _assert_shared_config_unchanged(path)
    cleaned = before + after.removeprefix(NL)
    if cleaned.strip():
        _write_rules(path, cleaned)
    else:
        _record_mutation_intent(path, {"kind": "absent"})
        path.unlink()
        _record_post_state(path)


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


def _retired_memory_hooks(hooks_dir: Path, harness: str) -> List[tuple]:
    path = hooks_dir / "memory-inject.py"
    if harness == "gemini":
        return [("AfterTool", "run_shell_command", f"WB_HOOK_ADAPTER=gemini {path}")]
    if harness == "antigravity":
        return [
            (
                "factorio-workbench-memory-shell",
                "PreToolUse",
                "run_command",
                f"WB_HOOK_ADAPTER=antigravity {path}",
            )
        ]
    prefix = "WB_HOOK_ADAPTER=codex " if harness == "codex" else ""
    return [("PreToolUse", "Bash", prefix + str(path))]


def _prune_named_hooks(doc: dict, entries: List[tuple]) -> bool:
    changed = False
    for name, event, matcher, command in entries:
        groups = doc.get(name)
        if not isinstance(groups, dict) or not isinstance(groups.get(event), list):
            continue
        if event in antigravity_adapter.MATCHED_EVENTS:
            wrapped = {"hooks": groups}
            if _any_hook_present(wrapped, [(event, matcher, command)]):
                codex_adapter.remove_hook(wrapped, event, matcher, command)
                changed = True
        else:
            kept = [
                item
                for item in groups[event]
                if not isinstance(item, dict) or item.get("command") != command
            ]
            if len(kept) == len(groups[event]):
                continue
            changed = True
            if kept:
                groups[event] = kept
            else:
                del groups[event]
        if not groups:
            del doc[name]
    return changed


def _prune_hooks(paths, cfg, harnesses, prune_unselected, dry):
    hooks = paths["hooks"]
    settings = {
        "claude": (paths["claude_settings"], _claude_hooks(hooks) + _claude_legacy_hooks(hooks)),
        "codex": (codex_dir(cfg) / "hooks.json", _codex_hooks(hooks)),
        "gemini": (
            gemini_dir(cfg) / "settings.json",
            _gemini_hooks(hooks) + _gemini_legacy_hooks(hooks),
        ),
        "antigravity": (antigravity_dir() / "config/hooks.json", _antigravity_hooks(hooks)),
    }
    for harness, (path, current) in settings.items():
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        entries = _retired_memory_hooks(hooks, harness)
        # Inactive Gemini settings have always been cleaned on upgrade.
        if harness not in harnesses and (prune_unselected or harness == "gemini"):
            entries.extend(current)
        doc = _load_json(path)
        if harness == "antigravity":
            if not _prune_named_hooks(doc, entries):
                continue
        elif _any_hook_present(doc, entries):
            for event, matcher, command in entries:
                codex_adapter.remove_hook(doc, event, matcher, command)
        else:
            continue
        if dry:
            print(f"  [dry] prune legacy workbench hooks from {path}")
        else:
            _save_json(path, doc, dry=False)


def _skill_digests(source: Path) -> dict[str, str]:
    return {
        path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(source.rglob("*"))
        if not path.is_symlink() and path.is_file()
    }


def _prune_copied_skill(skill: Path, recorded: dict, template: dict, dry: bool) -> None:
    # Walk the installed tree, never paths supplied by the manifest. Do not follow
    # symlinked directories or remove unrelated empty user directories.
    files = []
    directories = set()
    for parent, _, names in os.walk(skill, followlinks=False):
        for name in names:
            target = Path(parent) / name
            relative = target.relative_to(skill).as_posix()
            if relative not in recorded and relative not in template:
                continue
            if target.is_symlink() or not target.is_file():
                continue
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            if digest not in (recorded.get(relative), template.get(relative)):
                continue
            files.append(target)
            directories.update(skill / part for part in Path(relative).parents)
    if not files:
        return
    if dry:
        for path in files:
            print(f"  [dry] prune managed skill file {path}")
        return
    _assert_shared_config_unchanged(skill)
    for path in files:
        _record_mutation_intent(path, {"kind": "absent"})
        path.unlink()
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        if not any(directory.iterdir()):
            _record_mutation_intent(directory, {"kind": "absent"})
            directory.rmdir()
    _record_post_state(skill)


def _prune_skills(root: Path, cfg: dict, previous: dict, dry: bool, *, domain_only=False) -> None:
    if root.is_symlink() or not root.is_dir():
        return
    sources = (REPO / "skills", lab_dir(cfg) / "skills")
    if any(root.resolve() == source.resolve() for source in sources):
        return
    ownership = previous.get("skill_files")
    if not isinstance(ownership, dict):
        ownership = {}
    links = previous.get("skill_links") or {}
    for skill in root.iterdir():
        if domain_only and skill.name not in wbpacks.DOMAIN_SKILLS:
            continue
        templates = [
            source / skill.name
            for source in sources
            if (source / skill.name / "SKILL.md").is_file()
        ]
        if skill.is_symlink():
            recorded = links.get(str(skill)) if isinstance(links, dict) else None
            if recorded != os.readlink(skill) and not any(
                os.path.realpath(skill) == os.path.realpath(src) for src in templates
            ):
                continue
            if dry:
                print(f"  [dry] prune managed skill link {skill}")
                continue
            _assert_shared_config_unchanged(skill)
            _record_mutation_intent(skill, {"kind": "absent"})
            skill.unlink()
            _record_post_state(skill)
        elif skill.is_dir():
            recorded = ownership.get(str(skill))
            if not isinstance(recorded, dict):
                recorded = {}
            if templates or recorded:
                # Bundled templates take precedence over lab skills of the same name.
                template = _skill_digests(templates[0]) if templates else {}
                _prune_copied_skill(skill, recorded, template, dry)


def _prune_unselected(paths, cfg, harnesses, dry):
    gemini = gemini_dir(cfg)
    agy = antigravity_dir()
    rules = {
        "claude": paths["claude_md"],
        "codex": codex_dir(cfg) / "AGENTS.md",
        "gemini": gemini / "GEMINI.md",
        "antigravity": agy / "GEMINI.md",
    }
    # Gemini and Antigravity share a rule file under the default configuration.
    active_rules = {path.resolve() for name, path in rules.items() if name in harnesses}
    for path in set(rules.values()):
        if not path.parent.is_symlink() and path.resolve() not in active_rules:
            _remove_block(path, dry)

    previous = _load_json(paths["manifest"])
    roots = {
        "claude": paths["claude_skills"],
        "codex": codex_dir(cfg) / "skills",
        "gemini": gemini / "skills",
        "antigravity": agy / "config/skills",
    }
    protected = {paths["agents_skills"].resolve()}
    protected.update(root.resolve() for name, root in roots.items() if name in harnesses)
    for harness, root in roots.items():
        if harness in harnesses or root.parent.is_symlink():
            continue
        resolved = root.resolve()
        if any(
            resolved.is_relative_to(active) or active.is_relative_to(resolved)
            for active in protected
        ):
            continue
        _prune_skills(root, cfg, previous, dry)


CLAUDE_ALLOW = [
    "Bash(wbconf *)",
    "Bash(wb-status*)",
    "Bash(wb-clean*)",
    "Bash(wb-verify*)",
    "Bash(wb-wesl-check*)",
    "Bash(wb-manifest-sync --check*)",
    "Bash(wb-viewer status*)",
    "Bash(wb-viewer changed-shots --json*)",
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


_KNOWN_LEGACY_SKILL_SHAS = {("cross-review", "SKILL.md"): "9969d14768743db20dd68d30ede44af132937fb383672f6fd5ec87a6efbb7bc3"}
_KNOWN_LEGACY_BIN_SHAS = {'blender-gpu-check':'621490f5ddaca7f43da01a46c1551715cd9bf0f5c7fdb36516e284b9c4302a28','cross-review':'b25005da4a558e77bdb51fe4594f0ad76f9aea24d3ced0893b8639f353134f63','factorio-fetch-headless':'22ba8a60e8de5d026fcc203bb82996bb4a8443ea0eea020239a63b44ddef9905','factorio-run':'5c3abe0930dbc121a42eaeea5ca8bb57d63cd5789a86e5fcd421994a9843b814','hook-timings':'983d48287ed8a81651115d4aa74d1c89a324474598725f4ee7b314a4ebbdbaee','lab':'0c7fb52b3ffbbab5d20712e8abf5233273c60da5276cf4d7207dcc7cc4c4825d','memory-stale':'3b0c1fdd498049625a54da10d149e41746ca38ac60559b632842b7b90c158019','orca-install-ubuntu':'4b3db434464822e43dc5a5e0ce2f65af9e08030e34c130a0f752d6ea676b78bd','vault-log':'eb8b411e1c2b5931426ba10924cbeee6f3b770ab7e65474050a1bbdcb07377a4','vault-recall':'24ae032f2a7e8a113afbb2911761b34ab78c445b62fe442e9938736b24480112','vault-sync':'31e5b3b3089b7534d3b2d0911f2f35df85a6371bf9bd0d3cd9e876a5ca900903','wait-for':'d5720fb12b45a7b48313cd880020e997280f71f79631f4577bb3b395cb85ac5a','wb-clean':'69f350253128eec5e2bd5db63bc9d127423b4811edc00ea3fe1a05df190a824d','wb-hook':'736f9e2baea5b135e1570fd891670843f37ce116389b14be57e7b6724d03de13','wb-status':'74429c4888ecdf98810bd2bbc75b8480b48808b0f838ca71ac18475ed9187780','wbconf':'e8c53540190cdea81761e393943a535aea9efde0299fd085325a93a6b743f41c','wt':'bdeff0172e13a68cb4a684aaea7170afd126db5d068d811d361f27a5c545ef2b'}

def _verify_bin_file_managed_for_install(src:Path,dst:Path,prev_manifest:dict)->Optional[str]:
 if not os.path.lexists(dst):return None
 if dst.is_symlink():
  cur_lnk=os.readlink(dst);rec_l=prev_manifest.get('file_links')if isinstance(prev_manifest.get('file_links'),dict)else None
  if os.path.realpath(dst)==os.path.realpath(src):return None
  if rec_l is not None and rec_l.get(str(dst))==cur_lnk:return None
  return f'pre-existing unmanaged symlink -> {cur_lnk!r}'
 if not dst.is_file():return 'pre-existing non-regular entry'
 raw_b=dst.read_bytes()
 if raw_b==src.read_bytes():return None
 got_sha=hashlib.sha256(raw_b).hexdigest()
 rec_d=prev_manifest.get('file_digests')if isinstance(prev_manifest.get('file_digests'),dict)else None
 prev_f=set(prev_manifest.get('files')or[])if isinstance(prev_manifest.get('files'),list)else set()
 if rec_d is not None:
  if rec_d.get(str(dst))==got_sha:return None
  return 'customized or pre-existing unmanaged executable'
 if str(dst)in prev_f and got_sha==_KNOWN_LEGACY_BIN_SHAS.get(src.name):return None
 return 'customized or pre-existing unmanaged executable'

def _verify_skill_dir_managed_for_install(src:Path,dst:Path,prev_manifest:dict)->Optional[str]:
 if dst.is_symlink():
  cur_lnk=os.readlink(dst);rec_l=prev_manifest.get('skill_links')if isinstance(prev_manifest.get('skill_links'),dict)else None
  if os.path.realpath(dst)==os.path.realpath(src):return None
  if rec_l is not None and rec_l.get(str(dst))==cur_lnk:return None
  return f'pre-existing unmanaged symlink -> {cur_lnk!r}'
 if os.path.lexists(dst)and not dst.is_dir():return 'pre-existing non-directory entry'
 unmgd=_check_unmanaged_dir_entries(src,dst)
 if unmgd is not None:return f'unmanaged entry {unmgd!r}'
 if not dst.is_dir():return None
 b=prev_manifest.get('skill_files')if isinstance(prev_manifest.get('skill_files'),dict)else None
 e=b.get(str(dst))if isinstance(b,dict)and isinstance(b.get(str(dst)),dict)else None
 f=set(prev_manifest.get('skills')or[])if isinstance(prev_manifest.get('skills'),list)else set()
 for c in sorted(src.rglob('*')):
  if not c.is_file()or c.is_symlink():continue
  rel=c.relative_to(src).as_posix();a=dst/rel
  if not a.exists()and not a.is_symlink():continue
  if a.is_symlink()or not a.is_file():return f'non-regular entry {rel!r}'
  d=a.read_bytes()
  if d==c.read_bytes():continue
  g=hashlib.sha256(d).hexdigest()
  if e is not None and e.get(rel)==g:continue
  if b is None and str(dst)in f and g==_KNOWN_LEGACY_SKILL_SHAS.get((src.name,rel)):continue
  return f'customized or pre-existing unmanaged file {rel!r}'
 return None

def _skill_roots(paths, harnesses, gemini_home, *, include_gemini=True):
    roots = [paths["agents_skills"]]
    if "claude" in harnesses:
        roots.append(paths["claude_skills"])
    if (
        include_gemini
        and "gemini" in harnesses
        and gemini_home.parent.resolve() != home().resolve()
    ):
        roots.append(gemini_home / "skills")
    return roots


def _iter_managed_tool_sources(tools_root: Path):
    if not tools_root.is_dir():
        return
    wesl_root = tools_root / "wb-wesl-check"
    if not wesl_root.is_dir():
        return
    for fixed_rel in ("Cargo.toml", "Cargo.lock"):
        cand = wesl_root / fixed_rel
        if cand.is_file() and not cand.is_symlink():
            yield cand, cand.relative_to(tools_root)
    src_sub = wesl_root / "src"
    if src_sub.is_dir() and not src_sub.is_symlink():
        for cand in sorted(src_sub.rglob("*.rs")):
            if cand.is_file() and not cand.is_symlink():
                yield cand, cand.relative_to(tools_root)


def _validate_install_destination_roots(enable_systemd=False, harnesses_arg=None):
    paths = install_paths()
    config = paths["config"]
    cfg = (
        _load_json(config)
        if config.is_file() and not config.is_symlink()
        else dict(wbconf.DEFAULTS)
    )
    manifest = paths["manifest"]
    previous = _load_json(manifest) if manifest.is_file() and not manifest.is_symlink() else {}
    harnesses = cfg.get("harnesses") or DEFAULT_HARNESSES
    if harnesses_arg:
        harnesses = [name.strip().lower() for name in harnesses_arg.split(",") if name.strip()]
    elif harnesses in LEGACY_DEFAULT_HARNESSES and not cfg.get("harnesses_explicit"):
        harnesses = DEFAULT_HARNESSES
    agy = antigravity_dir()
    gemini = gemini_dir(cfg)
    roots = _skill_roots(paths, harnesses, gemini)
    destinations = [
        config.parent,
        paths["share"],
        paths["share"] / "git-hooks",
        paths["share"] / "skills",
        paths["lib"],
        paths["hooks"],
        paths["tools"],
        paths["bin"],
        home() / ".cargo",
        home() / ".agents",
        agy,
        agy / "config",
        agy / "config/skills",
        codex_dir(cfg),
        gemini,
        *roots,
    ]
    if "claude" in harnesses:
        destinations.append(paths["claude_dir"])
    if enable_systemd:
        destinations.extend([home() / ".config", home() / ".config/systemd", paths["systemd_user"]])
    for destination in destinations:
        if destination.is_symlink():
            raise RuntimeError(
                f"refused writing through symlinked install destination root: {destination}"
            )

    for name in (*wbpacks.CORE_SKILLS, *wbpacks.BUNDLED.values()):
        source = REPO / "skills" / name
        for root in roots if name in wbpacks.CORE_SKILLS else [paths["share"] / "skills"]:
            target = root / name
            error = _verify_skill_dir_managed_for_install(source, target, previous)
            if error is not None:
                raise RuntimeError(f"refusing to overwrite skill directory {target} ({error})")

    for source in sorted((REPO / "bin").iterdir()):
        if source.is_file():
            target = paths["bin"] / source.name
            error = _verify_bin_file_managed_for_install(source, target, previous)
            if error is not None:
                raise RuntimeError(f"refusing to overwrite executable {target} ({error})")
    tools_src = REPO / "tools"
    for source, rel in _iter_managed_tool_sources(tools_src):
        target = paths["tools"] / rel
        error = _verify_bin_file_managed_for_install(source, target, previous)
        if error is not None:
            raise RuntimeError(f"refusing to overwrite tool source {target} ({error})")
    if enable_systemd and platform.system() == "Linux" and not shutil.which("systemctl"):
        raise RuntimeError("--systemd requested, but systemctl is not available on PATH")


def _discover_existing_git_repos(home_dir,code_root,vault_dir,extra_roots=(),scan_all_home=True,include_bare=True,explicit_repos=()):
 g=[code_root,home_dir/'orca'/'workspaces',vault_dir,*[Path(os.path.expanduser(str(r)))for r in(extra_roots or())if r]]
 if scan_all_home and home_dir.is_dir()and(not home_dir.is_symlink()):
  try:
   for ch in sorted(home_dir.iterdir()):
    if not ch.name.startswith('.')and ch.name not in wbconf.REPO_SCAN_SKIP_NAMES and ch.name!='orca' and ch.is_dir()and(not ch.is_symlink()):g.append(ch)
  except OSError:pass
 l=os.environ.get('WB_EXTRA_REPO_ROOTS')or ''
 for h in l.split(os.pathsep):
  if h.strip():g.append(Path(os.path.expanduser(h.strip())))
 repos,_=wbconf.discover_git_repos(g,include_bare=include_bare,on_error=lambda e:print(f'WARN: incomplete repository hook scan under {e.filename or home_dir}: {e.strerror or e}',file=sys.stderr))
 for ex_r in(explicit_repos or()):
  if not ex_r:continue
  ep=Path(os.path.abspath(os.path.expanduser(str(ex_r))))
  if ep not in repos:repos.append(ep)
 return repos


def _record_cargo_removal(path: Path, temporary: Optional[Path]) -> None:
    _assert_shared_config_unchanged(path)
    intended = _snapshot_single_path(temporary) if temporary else {"kind": "absent"}
    _record_mutation_intent(path, intended)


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
    req_gh_mode = getattr(args, "git_hooks", None)
    if req_gh_mode in ("global", "repo"):
        cur_gh = _load_json(p["config"]) if p["config"].exists() else dict(wbconf.DEFAULTS)
        if cur_gh.get("git_hooks_mode") != req_gh_mode:
            cur_gh["git_hooks_mode"] = req_gh_mode
            _save_json(p["config"], cur_gh, args.dry_run)
    cfg = wbconf.load(str(p["config"]))
    if req_gh_mode in ("global", "repo"):
        cfg["git_hooks_mode"] = req_gh_mode
    if args.dry_run:
        cfg["harnesses"] = _load_json(p["config"]).get("harnesses") or cfg.get("harnesses")
        if getattr(args, "harnesses", None):
            cfg["harnesses"] = chosen
        elif cfg.get("harnesses") in LEGACY_DEFAULT_HARNESSES and not _load_json(p["config"]).get("harnesses_explicit"):
            cfg["harnesses"] = list(DEFAULT_HARNESSES)
    harnesses = cfg.get("harnesses") or ["antigravity", "codex"]
    cd = codex_dir(cfg)
    gd = gemini_dir(cfg)

    installed_files: List[str] = []
    installed_file_digests: Dict[str, str] = {}
    installed_file_links: Dict[str, str] = {}

    def _record_installed_file(src_f: Path, dst_f: Path) -> None:
        installed_files.append(str(dst_f))
        if not args.symlink:
            installed_file_digests[str(dst_f)] = hashlib.sha256(src_f.read_bytes()).hexdigest()
        elif not args.dry_run and dst_f.is_symlink():
            installed_file_links[str(dst_f)] = os.readlink(dst_f)

    for src in sorted((REPO / "lib").rglob("*.py")):
        rel = src.relative_to(REPO / "lib")
        dst = p["lib"] / rel
        _place(src, dst, args.symlink, executable=False, dry=args.dry_run)
        _record_installed_file(src, dst)

    for src in sorted((REPO / "hooks").iterdir()):
        if src.is_file():
            dst = p["hooks"] / src.name
            _place(src, dst, args.symlink, executable=True, dry=args.dry_run)
            _record_installed_file(src, dst)

    for src in sorted((REPO / "bin").iterdir()):
        if src.is_file():
            dst = p["bin"] / src.name
            _place(src, dst, args.symlink, executable=True, dry=args.dry_run)
            _record_installed_file(src, dst)

    tools_repo_dir = REPO / "tools"
    for src, rel in _iter_managed_tool_sources(tools_repo_dir):
        dst = p["tools"] / rel
        _place(src, dst, args.symlink, executable=False, dry=args.dry_run)
        _record_installed_file(src, dst)

    skill_roots = _skill_roots(p, harnesses, gd)
    previous = _load_json(p["manifest"])
    # Private templates remain available to wb-pack even for a copy install.
    templates = p["share"] / "skills"
    skill_names = (*wbpacks.CORE_SKILLS, *wbpacks.BUNDLED.values())
    installed_skills: List[str] = []
    installed_skill_files: Dict[str, Dict[str, str]] = {}
    installed_skill_links: Dict[str, str] = {}
    for name in skill_names:
        src = REPO / "skills" / name
        rel_hashes = _skill_digests(src)
        for root in skill_roots if name in wbpacks.CORE_SKILLS else [templates]:
            dst = root / name
            _place(src, dst, args.symlink, executable=False, dry=args.dry_run)
            installed_skills.append(str(dst))
            if not args.symlink:
                installed_skill_files[str(dst)] = dict(rel_hashes)
            elif not args.dry_run and dst.is_symlink():
                installed_skill_links[str(dst)] = os.readlink(dst)

    discovery = {
        *skill_roots, cd / "skills", gd / "skills",
        antigravity_dir() / "config/skills", p["claude_skills"],
    }
    for root in sorted(discovery):
        if not root.parent.is_symlink():
            _prune_skills(root, cfg, previous, args.dry_run, domain_only=True)

    prune = getattr(args, "prune_unselected_harnesses", False)
    _prune_hooks(p, cfg, harnesses, prune, args.dry_run)
    if prune:
        _prune_unselected(p, cfg, harnesses, args.dry_run)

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
    gh_mode = str(cfg.get("git_hooks_mode") or "global").strip().lower()
    discovered_repos = []; seen_common = set()
    for crepo in _discover_existing_git_repos(home(), code_root, vault_dir, cfg.get("extra_repo_roots") or (), scan_all_home=(gh_mode != "repo"), include_bare=(gh_mode != "repo"), explicit_repos=getattr(args, "repo", None) or ()):
        c_gd = wbconf.git_common_dir(str(crepo))
        if not c_gd: raise RuntimeError(f"cannot resolve git_common_dir for discovered repository {crepo}; aborting before hook activation")
        rc_gd = os.path.realpath(c_gd); wt_key = ""; dot_g = crepo / ".git"
        if dot_g.is_file():
            try:
                gln = dot_g.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
                if gln.startswith("gitdir:"):
                    wraw = gln[7:].strip(); wadm = Path(wraw) if os.path.isabs(wraw) else (crepo / wraw); wcfg = wadm / "config.worktree"
                    if wcfg.is_file():
                        whp, winc = wbverify._parse_local_git_config_hooks_path(str(wcfg))
                        if whp is not None or winc: wt_key = os.path.realpath(wadm)
            except (OSError, IndexError): pass
        d_key = (rc_gd, wt_key)
        if d_key not in seen_common: seen_common.add(d_key); discovered_repos.append(crepo)
    preserved_list = journal.setdefault("preserved_repos", []) if isinstance(journal, dict) else []
    if gh_mode == "repo":
        managed_gh_dir = wbverify.managed_git_hooks_dir(p["share"]); repo_installed = []; repo_admin_dirs = []; clean_git_env = wbconf.scrub_git_context_env()
        for crepo in discovered_repos:
            c_gd_raw = wbconf.git_common_dir(str(crepo))
            if not c_gd_raw: raise RuntimeError(f"cannot resolve git_common_dir for discovered repository {crepo}")
            c_gd = os.path.realpath(c_gd_raw); eff_before = wbverify.resolve_effective_hooks_dir(crepo, ignore_dir=managed_gh_dir)
            if eff_before is None: raise RuntimeError(f"cannot resolve effective core.hooksPath in {crepo}")
            has_sp = any((Path(c_gd) / "hooks" / sp_h).is_file() and os.access(Path(c_gd) / "hooks" / sp_h, os.X_OK) for sp_h in wbverify.NON_PASSTHROUGH_SPECIAL_HOOKS) and os.path.realpath(eff_before) == os.path.realpath(Path(c_gd) / "hooks")
            cfg_sc = "--local"
            try:
                r_sc = subprocess.run(["git", "-C", str(crepo), "config", "-z", "--includes", "--show-scope", "--get-all", "core.hooksPath"], capture_output=True, text=False, env=clean_git_env, timeout=5)
                if r_sc.returncode == 0 and r_sc.stdout:
                    stoks = [b.decode("utf-8", errors="surrogateescape") for b in r_sc.stdout.split(b"\x00") if b]
                    for ix_s in range(len(stoks) - 2, -1, -2):
                        vs_exp = os.path.expanduser(stoks[ix_s + 1])
                        if os.path.isabs(vs_exp) and os.path.realpath(vs_exp) == os.path.realpath(managed_gh_dir): continue
                        if stoks[ix_s].strip().lower() == "worktree": cfg_sc = "--worktree"
                        break
            except (OSError, subprocess.SubprocessError): pass
            dry_info = wbverify.preserve_local_hooks_for_repo(crepo, str(p["bin"] / "wb-git-pre-push"), dry=True) if has_sp else wbverify.install_repo_pre_push_hook(crepo, str(p["bin"] / "wb-git-pre-push"), dry=True, ignore_global_dir=managed_gh_dir, force_admin_dispatcher=True)
            target_hdir = Path(dry_info["hook"]).parent; was_already_managed = wbverify._is_our_managed_hook(target_hdir / "pre-push")
            if not args.dry_run:
                prev_scoped_hp = wbverify._git_config_get_strict(["git", "-C", str(crepo), "config", cfg_sc, "--get", "core.hooksPath"], clean_git_env) or None
                meta_ex = target_hdir / ".wb-preserved-hookspath.json"
                if meta_ex.is_file() and not meta_ex.is_symlink():
                    try:
                        mdoc_ex = json.loads(meta_ex.read_text(encoding="utf-8"))
                        if isinstance(mdoc_ex, dict) and "previous_local_hooks_path" in mdoc_ex: prev_scoped_hp = mdoc_ex["previous_local_hooks_path"]
                    except (OSError, ValueError): pass
                p_rec = [str(crepo), str(target_hdir), bool(was_already_managed), prev_scoped_hp, cfg_sc]; preserved_list.append(p_rec); _append_journal_wal({"op": "repo", "entry": p_rec}, fsync_disk=True)
            if has_sp: wbverify.preserve_local_hooks_for_repo(crepo, str(p["bin"] / "wb-git-pre-push"), dry=args.dry_run)
            else: wbverify.install_repo_pre_push_hook(crepo, str(p["bin"] / "wb-git-pre-push"), dry=args.dry_run, ignore_global_dir=managed_gh_dir, force_admin_dispatcher=True)
            repo_installed.append(str(crepo))
            if c_gd not in repo_admin_dirs:
                repo_admin_dirs.append(c_gd)
        if not args.dry_run:
            prev_gh_st = (_load_json(p["manifest"]).get("git_hooks") if p["manifest"].is_file() else None)
            wbverify.uninstall_global_git_hooks(
                home(), p["share"], prev_gh_st,
                on_mutated=_record_post_state,
                on_before_mutate=_record_hook_before_mutate,
            )
        git_hooks_state = {"mode": "repo-scoped", "repos": repo_installed, "admin_dirs": repo_admin_dirs}
    else:
        preserved_admin_dirs: List[str] = []
        # Preserve repositories whose native local `<common>/hooks` are currently active and carry executable special hooks
        # (`push-to-checkout`, `proc-receive`, `fsmonitor-watchman`) BEFORE activating global `core.hooksPath`!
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
                    if c_gd not in preserved_admin_dirs:
                        preserved_admin_dirs.append(c_gd)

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
        if preserved_admin_dirs:
            git_hooks_state["admin_dirs"] = preserved_admin_dirs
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

    cargo_managed = bool(previous.get("cargo_config_managed"))
    if getattr(args, "remove_global_cargo_slim", False):
        path = wbclean.cargo_config_path(home())
        if args.dry_run:
            print(f"  [dry] remove managed block from {path}")
        else:
            _assert_shared_config_unchanged(path)
            if wbclean.remove_cargo_config_block(home(), _record_cargo_removal):
                _record_post_state(path)
            cargo_managed = False
    elif getattr(args, "global_cargo_slim", False):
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

    unit_paths = [p["systemd_user"] / name for name in SYSTEMD_UNITS]
    if args.systemd:
        if platform.system() != "Linux":
            raise RuntimeError("--systemd is only supported on Linux")
        if not shutil.which("systemctl"):
            raise RuntimeError("--systemd requested, but systemctl is not available on PATH")
        for dst in unit_paths:
            _place(REPO / "systemd" / dst.name, dst, symlink=False, executable=False, dry=args.dry_run)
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
                "file_digests": installed_file_digests,
                "file_links": installed_file_links,
                "skills": installed_skills,
                "skill_files": installed_skill_files,
                "skill_links": installed_skill_links,
                "harnesses": harnesses,
                "codex_dir": str(cd),
                "gemini_dir": str(gd),
                "antigravity_dir": str(antigravity_dir()),
                # Rebuild ownership even when an earlier plain upgrade lost the list.
                "systemd": [str(path) for path in unit_paths if _managed_unit(path)],
                "cargo_config_managed": cargo_managed,
                "git_hooks": git_hooks_state,
            },
            dry=False,
        )

    if args.dry_run:
        _maybe_prewarm_wesl_validator(p, dry=True)
    print("Installed agent-workbench.")
    if "codex" in harnesses:
        print(f"Note: Codex requires one-time hook approval: run /hooks inside codex to review & trust {cd / 'hooks.json'}.")
    for w in _harness_warnings(harnesses):
        print(f"WARN: {w}", file=sys.stderr)
    if str(p["bin"]) not in os.environ.get("PATH", "").split(os.pathsep):
        print('Tip: add ~/.local/bin to PATH: export PATH="$HOME/.local/bin:$PATH"')
    return 0


def _uninstall_systemd(root: Path, recorded: list[str]) -> None:
    units = [root / name for name in SYSTEMD_UNITS]
    managed = [path for path in units if str(path) in recorded and _managed_unit(path)]
    if not managed:
        return
    if not shutil.which("systemctl"):
        raise RuntimeError("systemctl is required to remove managed user units")

    # Both services are static oneshots. Only timers were enabled by the
    # installer. Stopping a service could interrupt a backup in progress.
    timers = [path.name for path in managed if path.suffix == ".timer"]
    if timers:
        subprocess.run(["systemctl", "--user", "disable", "--now", *timers], check=True)

    removed = {}
    try:
        for path in managed:
            if _managed_unit(path):
                removed[path] = _snapshot_single_path(path)
                path.unlink()
        if removed:
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    except (OSError, subprocess.CalledProcessError):
        for path, snapshot in removed.items():
            _restore_single_path(path, snapshot, post_snap={"kind": "absent"})
        raise


def cmd_uninstall(_args) -> int:
    p = install_paths()
    manifest = _load_json(p["manifest"])
    cfg = wbconf.load(str(p["config"]))

    try:
        wbverify.uninstall_tracked_repo_hooks(cfg=cfg, state_entry=manifest.get("git_hooks"))
        wbverify.uninstall_global_git_hooks(home(), p["share"], manifest.get("git_hooks"))
    except RuntimeError as exc:
        print(f"ERROR: uninstall aborted before removing hook binaries: {exc}", file=sys.stderr)
        return 1

    try:
        _uninstall_systemd(p["systemd_user"], manifest.get("systemd") or [])
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(
            f"ERROR: systemd cleanup failed, retaining install state for retry: {exc}",
            file=sys.stderr,
        )
        return 1

    file_digests_map = manifest.get("file_digests") if isinstance(manifest.get("file_digests"), dict) else None
    file_links_map = manifest.get("file_links") if isinstance(manifest.get("file_links"), dict) else None
    for f in manifest.get("files", []):
        fp = Path(f)
        if fp.is_symlink():
            cur_fl = os.readlink(fp)
            if (file_links_map.get(str(fp)) == cur_fl) if file_links_map is not None else os.path.realpath(fp).startswith(os.path.realpath(REPO) + os.sep): fp.unlink()
            else: print(f"WARN: retaining modified/unmanaged file symlink {fp} -> {cur_fl}", file=sys.stderr)
        elif fp.is_file():
            got_fsha = hashlib.sha256(fp.read_bytes()).hexdigest()
            if file_digests_map is not None:
                if file_digests_map.get(str(fp)) == got_fsha: fp.unlink()
                else: print(f"WARN: retaining modified file {fp}", file=sys.stderr)
            elif fp.parent == p["bin"] and got_fsha != _KNOWN_LEGACY_BIN_SHAS.get(fp.name): print(f"WARN: retaining modified legacy executable {fp}", file=sys.stderr)
            else: fp.unlink()
    if p["tools"].is_dir() and not p["tools"].is_symlink():
        for td in sorted(p["tools"].rglob("*"), key=lambda x: len(x.parts), reverse=True):
            if td.is_dir() and not td.is_symlink():
                try: td.rmdir()
                except OSError: pass
        try: p["tools"].rmdir()
        except OSError: pass
    skill_files_map = manifest.get("skill_files") if isinstance(manifest.get("skill_files"), dict) else {}
    skill_links_map = manifest.get("skill_links") if isinstance(manifest.get("skill_links"), dict) else None
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for sdir in manifest.get("skills", []):
        sp = Path(sdir)
        if sp.is_symlink():
            cur_lnk = os.readlink(sp)
            if skill_links_map is not None:
                if skill_links_map.get(str(sp)) == cur_lnk: sp.unlink()
                else: print(f"WARN: retaining modified/unmanaged skill symlink {sp} -> {cur_lnk}", file=sys.stderr)
            elif os.path.realpath(sp).startswith(os.path.realpath(REPO) + os.sep) or os.path.realpath(sp).startswith(os.path.realpath(lab_dir(cfg)) + os.sep): sp.unlink()
            else: print(f"WARN: retaining unmanaged skill symlink {sp} -> {cur_lnk}", file=sys.stderr)
        elif sp.is_dir():
            rec_map = skill_files_map.get(str(sp))
            if not isinstance(rec_map, dict): print(f"WARN: retaining skill directory {sp} without recorded file digests in install-state.json", file=sys.stderr); continue
            try: root_fd = os.open(str(sp), dir_flags)
            except OSError: continue
            try:
                prune_rels = set()
                for rel_posix, exp_sha in sorted(rec_map.items()):
                    segs = [seg for seg in str(rel_posix).split("/") if seg and seg not in (".", "..")]
                    if not segs or not isinstance(exp_sha, str) or len(exp_sha) != 64: continue
                    opened_fds = []; cur_fd = root_fd; ok_anc = True
                    try:
                        for idx_s, seg in enumerate(segs[:-1]):
                            nfd = os.open(seg, dir_flags, dir_fd=cur_fd); opened_fds.append(nfd); cur_fd = nfd; prune_rels.add("/".join(segs[: idx_s + 1]))
                    except OSError: ok_anc = False
                    try:
                        if ok_anc:
                            leaf_n = segs[-1]
                            try:
                                lst = os.stat(leaf_n, dir_fd=cur_fd, follow_symlinks=False)
                                if stat.S_ISREG(lst.st_mode) and not stat.S_ISLNK(lst.st_mode):
                                    lfd = os.open(leaf_n, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=cur_fd)
                                    try:
                                        h_lf = hashlib.sha256()
                                        while True:
                                            b_lf = os.read(lfd, 65536)
                                            if not b_lf: break
                                            h_lf.update(b_lf)
                                        got_sha = h_lf.hexdigest()
                                    finally: os.close(lfd)
                                    if got_sha == exp_sha: os.unlink(leaf_n, dir_fd=cur_fd)
                                    else: print(f"WARN: retaining modified skill file {sp / rel_posix}", file=sys.stderr)
                            except OSError: pass
                    finally:
                        for ofd in reversed(opened_fds): os.close(ofd)
                for prel in sorted(prune_rels, key=lambda x: x.count("/"), reverse=True):
                    psegs = prel.split("/"); opened_p = []; p_fd = root_fd
                    try:
                        for pseg in psegs[:-1]: nfd = os.open(pseg, dir_flags, dir_fd=p_fd); opened_p.append(nfd); p_fd = nfd
                        os.rmdir(psegs[-1], dir_fd=p_fd)
                    except OSError: pass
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
        entries = _claude_hooks(p["hooks"]) + _claude_legacy_hooks(p["hooks"])
        for ev, matcher, cmd in entries + _retired_memory_hooks(p["hooks"], "claude"):
            claude_adapter.remove_hook(s, ev, matcher, cmd)
        allow = (s.get("permissions") or {}).get("allow")
        if isinstance(allow, list):
            s["permissions"]["allow"] = [r for r in allow if r not in CLAUDE_ALLOW]
        _save_json(p["claude_settings"], s, dry=False)

    cd = Path(manifest.get("codex_dir") or str(codex_dir(cfg)))
    _remove_block(cd / "AGENTS.md")
    if (cd / "hooks.json").exists():
        cs = _load_json(cd / "hooks.json")
        entries = _codex_hooks(p["hooks"]) + _retired_memory_hooks(p["hooks"], "codex")
        for ev, matcher, cmd in entries:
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
        entries = _antigravity_hooks(p["hooks"]) + _retired_memory_hooks(p["hooks"], "antigravity")
        _prune_named_hooks(ahs, entries)
        if ahs:
            _save_json(agy_hooks_path, ahs, dry=False)
        else:
            agy_hooks_path.unlink()
    if (gd / "settings.json").exists():
        gs = _load_json(gd / "settings.json")
        entries = _gemini_hooks(p["hooks"]) + _gemini_legacy_hooks(p["hooks"])
        for ev, matcher, cmd in entries + _retired_memory_hooks(p["hooks"], "gemini"):
            gemini_adapter.remove_hook(gs, ev, matcher, cmd)
        _save_json(gd / "settings.json", gs, dry=False)

    wbclean.remove_cargo_config_block(home())

    if p["manifest"].exists():
        p["manifest"].unlink()
    print("Uninstalled agent-workbench (kept ~/vault and config).")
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
                ("orca", False), ("tmux", False), ("sccache", False), ("cargo-nextest", False),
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

    for harness, config_path in (
        ("claude", p["claude_settings"]),
        ("codex", codex_dir(cfg) / "hooks.json"),
        ("gemini", gemini_dir(cfg) / "settings.json"),
        ("antigravity", antigravity_dir() / "config/hooks.json"),
    ):
        if harness not in harnesses:
            continue
        doc = _load_json(config_path)
        retired = _retired_memory_hooks(p["hooks"], harness)
        stale = (
            _antigravity_hooks_present(doc, retired) if harness == "antigravity"
            else _any_hook_present(doc, retired)
        )
        if stale:
            line(False, f"{harness}-memory", f"stale tool hook in {config_path}")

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

    if p["manifest"].exists():
        gh_m_chk = str(cfg.get("git_hooks_mode") or "global").strip().lower()
        if gh_m_chk == "repo":
            rec_gh = (_load_json(p["manifest"]).get("git_hooks") or {})
            rec_rps = [rp_s for rp_s in (rec_gh.get("repos") or []) if isinstance(rp_s, str) and os.path.exists(rp_s)]
            bad_rps = []
            for rp_s in rec_rps:
                ehd = wbverify.resolve_effective_hooks_dir(rp_s)
                if ehd is None or not wbverify._is_active_managed_pre_push(ehd / "pre-push"):
                    bad_rps.append(rp_s)
            line(not bad_rps, "git-pre-push", f"repo-scoped ({len(rec_rps)} repo(s) gated)" if not bad_rps else f"missing active pre-push gate in {', '.join(bad_rps)}")
        else:
            gh_iss = wbverify.inspect_global_pre_push_hook(home())
            line(not gh_iss, "git-pre-push", str(wbverify.managed_git_hooks_dir(p["share"])) if not gh_iss else gh_iss)

    cr = p["bin"] / "cross-review"
    if cr.exists():
        r = subprocess.run(
            [str(cr), "--kind", "doc", "--goal", "healthcheck", "--file", str(REPO / "AGENTS.md"), "--dry-run"],
            capture_output=True, text=True,
        )
        line(r.returncode == 0, "cross-review", (r.stdout or r.stderr).strip())

    wchk = p["bin"] / "wb-wesl-check"
    if wchk.exists():
        wtool_ok = (
            os.access(wchk, os.X_OK)
            and (p["tools"] / "wb-wesl-check" / "Cargo.toml").is_file()
            and (p["tools"] / "wb-wesl-check" / "Cargo.lock").is_file()
            and (p["tools"] / "wb-wesl-check" / "src" / "main.rs").is_file()
        )
        line(
            wtool_ok,
            "wb-wesl-check",
            str(wchk) if wtool_ok else f"incomplete validator sources under {p['tools'] / 'wb-wesl-check'}",
        )

    msync = p["bin"] / "wb-manifest-sync"
    if msync.exists():
        msync_ok = os.access(msync, os.X_OK) and (p["share"] / "lib" / "wbmanifest.py").is_file()
        line(
            msync_ok,
            "wb-manifest-sync",
            str(msync) if msync_ok else f"missing wbmanifest.py under {p['share'] / 'lib'}",
        )

    if os.environ.get("WB_SIMULATE_CHECK_FAIL") == "1":
        line(False, "simulated-check", "WB_SIMULATE_CHECK_FAIL=1")

    if quiet_fast and problems:
        for cln in captured_lines:
            print(cln, file=sys.stderr)

    return 1 if problems else 0


def _has_offline_wesl_crates(paths: Optional[Dict[str, Path]] = None) -> bool:
    cargo_bin = shutil.which("cargo")
    if not cargo_bin:
        return False
    cargo_home = Path(os.path.expanduser(os.environ.get("CARGO_HOME") or str(home() / ".cargo")))
    if not (cargo_home / "registry" / "cache").is_dir():
        return False
    p = paths or install_paths()
    manifest = p["tools"] / "wb-wesl-check" / "Cargo.toml"
    lockfile = p["tools"] / "wb-wesl-check" / "Cargo.lock"
    if not manifest.is_file() or not lockfile.is_file():
        manifest = REPO / "tools" / "wb-wesl-check" / "Cargo.toml"
        lockfile = REPO / "tools" / "wb-wesl-check" / "Cargo.lock"
    if not manifest.is_file() or not lockfile.is_file():
        return False
    try:
        res = subprocess.run(
            [cargo_bin, "metadata", "--locked", "--offline", "--format-version", "1", "--manifest-path", str(manifest)],
            cwd=str(manifest.parent),
            capture_output=True,
            timeout=10,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _maybe_prewarm_wesl_validator(paths: Dict[str, Path], dry: bool = False) -> None:
    if os.environ.get("WB_SKIP_WESL_PREWARM") == "1" or dry:
        return
    wchk = paths["bin"] / "wb-wesl-check"
    if not dry and not wchk.is_file():
        return
    if not _has_offline_wesl_crates(paths):
        return
    if dry:
        print(f"  [dry] prewarm {wchk} validator binary")
        return
    prewarm_env = dict(os.environ)
    prewarm_env["WB_OFFLINE_ONLY"] = "1"
    try:
        r = subprocess.run([sys.executable, str(wchk), "--prewarm"], env=prewarm_env, capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            detail = ((r.stderr or "") + "\n" + (r.stdout or "")).strip().splitlines()
            short = detail[0][:160] if detail else f"exit {r.returncode}"
            print(f"WARN: wb-wesl-check prewarm skipped ({short})", file=sys.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"WARN: wb-wesl-check prewarm skipped ({exc})", file=sys.stderr)


def managed_inventory_paths()->List[Path]:
 p=install_paths();h=home();b=wbconf.load(str(p['config']));l=_load_json(p['manifest']);m=codex_dir(b);f=gemini_dir(b);g=antigravity_dir();a=[p['config'],p['manifest'],p['lib'],p['hooks'],p['tools'],p['share']/'git-hooks',p['share']/'git-hooks-wrapped.json',h/'.gitconfig',wbclean.cargo_config_path(h),p['claude_md'],p['claude_settings'],g/'GEMINI.md',g/'config'/'hooks.json',m/'AGENTS.md',m/'hooks.json',f/'GEMINI.md',f/'settings.json'];a.append(h/'.config'/'git'/'config');n=os.environ.get('XDG_CONFIG_HOME')
 if n:a.append(Path(os.path.expanduser(n))/'git'/'config')
 y,o=wbverify.resolve_global_configured_hooks_dir(h)
 if o is not None:a.extend(wbverify.hook_inventory_paths_for_dir(o))
 try:
  for u in wbverify.load_tracked_global_wrapped_dirs(p['share']):a.extend(wbverify.hook_inventory_paths_for_dir(Path(u)))
 except RuntimeError:pass
 for e in sorted((REPO/'bin').iterdir()):
  if e.is_file():a.append(p['bin']/e.name)
 for i in l.get('files')or[]:
  if isinstance(i,str)and i:a.append(Path(i))
 q = [p["share"] / "skills", p["agents_skills"], p["claude_skills"], g / "config/skills", f / "skills", m / "skills"]
 j=set(wbconf.ORCA_SKILLS);j.update((d.name for d in(REPO/'skills').iterdir()if d.is_dir()));lab_sk=lab_dir(b)/'skills'
 if lab_sk.is_dir():j.update((d.name for d in lab_sk.iterdir()if d.is_dir()))
 for v in sorted(j):
  for w in q:a.append(w/v)
 for k in l.get('skills')or[]:
  if isinstance(k,str)and k:a.append(Path(k))
 a.extend(p["systemd_user"] / name for name in SYSTEMD_UNITS)
 a.append(Path(os.path.expanduser(b['vault_dir']))/'.gitignore');r=[];s=set()
 for t in a:
  c=os.path.abspath(str(t))
  if c not in s:s.add(c);r.append(Path(c))
 return r


def _snapshot_single_path(path):
 if path.is_symlink():return{'kind':'symlink','link':os.readlink(path)}
 if path.is_file():a=path.lstat();return{'kind':'file','mode':a.st_mode&4095,'bytes':path.read_bytes()}
 if path.is_dir():
  a=path.lstat();b=[]
  for c in sorted(path.iterdir(),key=lambda x:x.name):b.append((c.name,_snapshot_single_path(c)))
  return{'kind':'dir','mode':a.st_mode&4095,'entries':b}
 return{'kind':'absent'}


def _seeded_user_paths():
 p=install_paths();b=wbconf.load(str(p['config']));a=Path(os.path.expanduser(b['vault_dir']));c=Path(os.path.expanduser(b['voice_profile']));d=Path(wbconf.memory_dir(b));e=[a/'Open Threads.md',a/'Templates'/'Project.md',a/'.gitignore',c];f=[d,a/'Log',a/'Projects',a/'Plans',a/'Templates',a];return(e,f)


def _snapshot_systemd_timers(enable_systemd):
 c={}
 if not enable_systemd:return c
 if platform.system()!='Linux':raise RuntimeError('--systemd is only supported on Linux')
 if not shutil.which('systemctl'):raise RuntimeError('--systemd requested, but systemctl is not available on PATH')
 f=install_paths()['systemd_user']
 for unit in('vault-backup.timer','wb-clean.timer'):
  g=(f/unit).exists()or Path(f'/usr/lib/systemd/user/{unit}').exists()or Path(f'/lib/systemd/user/{unit}').exists();r_en=subprocess.run(['systemctl','--user','is-enabled',unit],capture_output=True,text=True);b=subprocess.run(['systemctl','--user','is-active',unit],capture_output=True,text=True);d=((r_en.stderr or '')+' '+(b.stderr or '')).lower()
  if r_en.returncode<0 or b.returncode<0 or 'connect to bus' in d or('not been booted with systemd' in d):raise RuntimeError(f'systemd --user bus unavailable while snapshotting {unit}; aborting before --systemd installation')
  e=[ln.strip().lower()for ln in(r_en.stdout or '').splitlines()if ln.strip()];en_state=e[0]if e else 'enabled' if r_en.returncode==0 else 'disabled'
  if en_state.startswith('masked'):raise RuntimeError(f'systemd user timer {unit} is {en_state}; unmask it before running --systemd')
  if not g and r_en.returncode!=0 and(b.returncode!=0):a='absent'
  else:a='present'
  c[unit]=(r_en.returncode==0,b.returncode==0,a,en_state)
 return c

def _pre_stop_systemd_timers(timer_states):
 if not timer_states:return True
 if platform.system()!='Linux' or not shutil.which('systemctl'):return False
 d=True;i=install_paths()['systemd_user']
 for c,a in timer_states.items():
  e,j=(bool(a[0]),bool(a[1]));b=str(a[2])if len(a)>=3 else 'present';f=str(a[3])if len(a)>=4 else 'enabled' if e else 'disabled'
  if b=='indeterminate':d=False;continue
  g=(i/c).exists()
  if not j:
   k=subprocess.run(['systemctl','--user','is-active',c],capture_output=True).returncode==0
   if k or(g and b=='absent'):
    if subprocess.run(['systemctl','--user','stop',c],check=False,capture_output=True).returncode!=0:d=False
  if not e or f=='enabled-runtime':
   h=subprocess.run(['systemctl','--user','is-enabled',c],capture_output=True,text=True);l=((h.stdout or '').strip().splitlines()or[''])[0].strip().lower()
   if not e and(h.returncode==0 or(g and b=='absent'))or(f=='enabled-runtime' and l=='enabled'):
    if subprocess.run(['systemctl','--user','disable',c],check=False,capture_output=True).returncode!=0:d=False
 return d

def _restore_systemd_timers(timer_states,pre_ok=True):
 if not timer_states:return True
 if not pre_ok or platform.system()!='Linux' or(not shutil.which('systemctl')):return False
 b=subprocess.run(['systemctl','--user','daemon-reload'],check=False,capture_output=True).returncode==0
 for d,a in timer_states.items():
  e,f=(bool(a[0]),bool(a[1]));c=str(a[2])if len(a)>=3 else 'present';g=str(a[3])if len(a)>=4 else 'enabled' if e else 'disabled'
  if c=='indeterminate':b=False;continue
  if c=='present':
   if e:
    j=['systemctl','--user','enable']+(['--runtime']if g=='enabled-runtime' else[])+[d]
    if subprocess.run(j,check=False,capture_output=True).returncode!=0:b=False
   if f and subprocess.run(['systemctl','--user','start',d],check=False,capture_output=True).returncode!=0:b=False
  h=subprocess.run(['systemctl','--user','is-enabled',d],capture_output=True,text=True);k=h.returncode==0;i=((h.stdout or '').strip().splitlines()or[''])[0].strip().lower();l=subprocess.run(['systemctl','--user','is-active',d],capture_output=True).returncode==0
  if k!=e or l!=f or(g=='enabled-runtime' and i and(i!='enabled-runtime')):b=False
 return b

def snapshot_managed_inventory(enable_systemd:bool=False)->dict:
 seed_files,create_dirs=_seeded_user_paths();return{'managed':[(path,_snapshot_single_path(path))for path in managed_inventory_paths()],'absent_seed_files':[fp for fp in seed_files if not fp.exists()and(not fp.is_symlink())],'absent_dirs':[dp for dp in create_dirs if not dp.exists()and(not dp.is_symlink())],'systemd_timers':_snapshot_systemd_timers(enable_systemd)}

def _remove_existing_path(path):
 if path.is_symlink()or path.is_file():path.unlink()
 elif path.is_dir():shutil.rmtree(path)

def _lookup_recorded_post_snap(path,post_map):
 if post_map is None:return None
 d=os.path.abspath(str(path))
 if d in post_map:return post_map[d]
 a=Path(d);i=[]
 while a.parent!=a:
  i.append(a.name);a=a.parent;j=str(a)
  if j in post_map:
   e=post_map[j]
   for c in reversed(i):
    if e.get('kind')!='dir':return None
    l=dict(e.get('entries')or[])
    if c not in l:return{'kind':'absent'}
    e=l[c]
   return e
 prefix=d+os.sep;m={k:v for k,v in post_map.items()if k.startswith(prefix)}
 if m and path.is_dir()and(not path.is_symlink()):
  f=[];g=set()
  for h in sorted(path.iterdir(),key=lambda x:x.name):
   n=_lookup_recorded_post_snap(h,post_map)
   if n is not None:f.append((h.name,n));g.add(h.name)
  for k,v in m.items():
   b=k[len(prefix):]
   if os.sep not in b and b and(b not in g):f.append((b,v));g.add(b)
  return{'kind':'dir','mode':path.lstat().st_mode&4095,'entries':f,'partial_journal':True}
 return None

def _restore_single_path(path:Path,snap:dict,post_snap:Optional[dict]=None,has_post_journal:bool=False,allow_absent_override:bool=False) ->None:
 f=_snapshot_single_path(path)
 if f==snap:return
 if has_post_journal and post_snap is None:return
 if post_snap is not None and(not post_snap.get('partial_journal'))and(post_snap==snap):return
 e=snap['kind']
 if e=='dir' and f['kind'] =='dir':
  if post_snap is not None and post_snap.get('kind') !='dir' and not(post_snap.get('kind')=='absent' and not f.get('entries')):print(f'WARN: preserving concurrent user directory replacement at {path} during rollback',file=sys.stderr);return
  b=dict(post_snap['entries'])if post_snap and post_snap.get('kind') =='dir' else None;i=bool(post_snap and post_snap.get('partial_journal'));g=dict(snap['entries']);j=sorted(snap['entries'],key=lambda kv:1 if '.wb-chained' in kv[0]else 0)
  for a,h in j:
   if i and b is not None and(a not in b):continue
   k=b.get(a, {'kind':'absent'})if b is not None else None;_restore_single_path(path/a,h,post_snap=k,has_post_journal=b is not None)
  for child in list(path.iterdir()):
   a=child.name
   if a not in g:
    if a.startswith('pre-push.wb-chained')and 'pre-push' in g:
     if _snapshot_single_path(path/'pre-push') !=g['pre-push']:print(f"WARN: retaining backup {child} because {path/'pre-push'} had a concurrent edit conflict",file=sys.stderr);continue
    if b is not None and a not in b:continue
    if b is not None and _snapshot_single_path(child) !=b[a]:print(f'WARN: preserving concurrent user edit at {child}',file=sys.stderr);continue
    _remove_existing_path(child)
  try:os.chmod(path,snap['mode'])
  except OSError:pass
  return
 if e=='absent' and f['kind'] =='dir' and post_snap and post_snap.get('partial_journal'):
  b=dict(post_snap.get('entries')or[])
  for child in list(path.iterdir()):
   a=child.name
   if a not in b:continue
   _restore_single_path(child, {'kind':'absent'},post_snap=b[a],has_post_journal=True)
  try:path.rmdir()
  except OSError:pass
  return
 if post_snap is not None and f!=post_snap and(not(allow_absent_override and f['kind'] =='absent')):print(f'WARN: preserving concurrent user edit at {path} during rollback',file=sys.stderr);return
 if e=='absent':_remove_existing_path(path);return
 path.parent.mkdir(parents=True,exist_ok=True)
 if e=='symlink':_remove_existing_path(path);os.symlink(snap['link'],path);return
 if e=='file':
  if path.is_symlink()or path.is_dir():_remove_existing_path(path)
  c,l=tempfile.mkstemp(prefix=f'.{path.name}.rollback-',suffix='.tmp',dir=str(path.parent));d=Path(l)
  try:
   try:os.fchmod(c,384);wbconf.write_all_bytes(c,snap['bytes']);os.fsync(c);os.fchmod(c,snap['mode'])
   finally:os.close(c)
   os.replace(d,path)
  finally:
   if os.path.lexists(d):_remove_existing_path(d)
  return
 if e=='dir':
  _remove_existing_path(path);path.mkdir(parents=True,exist_ok=True)
  for a,h in snap['entries']:_restore_single_path(path/a,h)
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
  m=snap.get('mode');b=snap.get('entries')
  if not isinstance(m,int)or isinstance(m,bool)or(not 0<=m<=4095)or(not isinstance(b,list)):raise ValueError('invalid dir snapshot')
  for a in b:
   if not isinstance(a,(list,tuple))or len(a)!=2 or(not isinstance(a[0],str))or(not a[0])or('/' in a[0])or(a[0]in('.','..')):raise ValueError('invalid dir entry in snapshot')
   _validate_decoded_snap_tree(a[1])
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
 _validate_decoded_snap_tree(snap);a={'kind':snap['kind']}
 if snap['kind']=='symlink':a['link']=snap['link']
 elif snap['kind']=='file':a['mode']=snap['mode'];a['b64']=base64.b64encode(snap['bytes']).decode('ascii')
 elif snap['kind']=='dir':a['mode']=snap['mode'];a['entries']=[[n,_encode_snap_json(s)]for n,s in snap['entries']]
 return a

def _decode_snap_json(doc):
 import binascii as _ba
 if not isinstance(doc,dict):raise ValueError('snapshot JSON entry must be an object')
 kind=doc.get('kind')
 if kind=='absent':return{'kind':'absent'}
 if kind=='symlink':
  b=doc.get('link')
  if not isinstance(b,str)or not b:raise ValueError('symlink snapshot requires non-empty link')
  return{'kind':'symlink','link':b}
 if kind=='file':
  m=doc.get('mode');c=doc.get('b64')
  if not isinstance(m,int)or isinstance(m,bool)or(not 0<=m<=4095)or(not isinstance(c,str)):raise ValueError('invalid file snapshot fields')
  try:f=base64.b64decode(c.encode('ascii'),validate=True)
  except(_ba.Error,UnicodeEncodeError)as exc:raise ValueError(f'invalid base64 in file snapshot: {exc}')from exc
  return{'kind':'file','mode':int(m),'bytes':f}
 if kind=='dir':
  m=doc.get('mode');d=doc.get('entries')
  if not isinstance(m,int)or isinstance(m,bool)or(not 0<=m<=4095)or(not isinstance(d,list)):raise ValueError('invalid dir snapshot fields')
  e=[]
  for a in d:
   if not isinstance(a,(list,tuple))or len(a)!=2 or(not isinstance(a[0],str))or(not a[0])or('/' in a[0])or(a[0]in('.','..')):raise ValueError('invalid dir snapshot child')
   e.append((a[0],_decode_snap_json(a[1])))
  return{'kind':'dir','mode':int(m),'entries':e}
 raise ValueError(f'unknown snapshot kind: {kind!r}')

def _serialize_inventory_json(inv):
 return{'managed':[[str(p),_encode_snap_json(s)]for p,s in inv.get('managed')or[]],'absent_seed_files':[str(p)for p in inv.get('absent_seed_files')or[]],'absent_dirs':[str(p)for p in inv.get('absent_dirs')or[]],'systemd_timers':{k:list(v)for k,v in(inv.get('systemd_timers')or{}).items()}}

def _deserialize_inventory_json(doc):
 if not isinstance(doc,dict)or not isinstance(doc.get('managed'),list):raise ValueError('inventory JSON requires managed list')
 b=[]
 for a in doc['managed']:
  if not isinstance(a,(list,tuple))or len(a)!=2 or(not isinstance(a[0],str))or(not a[0]):raise ValueError('invalid managed entry')
  b.append((Path(a[0]),_decode_snap_json(a[1])))
 asf=doc.get('absent_seed_files')if 'absent_seed_files' in doc else[];adirs=doc.get('absent_dirs')if 'absent_dirs' in doc else[];c=doc.get('systemd_timers')if 'systemd_timers' in doc else{}
 if not isinstance(asf,list)or any((not isinstance(x,str)or not x for x in asf)):raise ValueError('invalid absent_seed_files')
 if not isinstance(adirs,list)or any((not isinstance(x,str)or not x for x in adirs)):raise ValueError('invalid absent_dirs')
 if not isinstance(c,dict):raise ValueError('invalid systemd_timers')
 d={}
 for k,v in c.items():
  if not isinstance(k,str)or not isinstance(v,(list,tuple))or len(v)not in(2,3,4)or(not isinstance(v[0],bool))or(not isinstance(v[1],bool)):raise ValueError('invalid systemd_timers entry')
  knd_v=str(v[2])if len(v)>=3 else 'present';e=str(v[3])if len(v)==4 else 'enabled' if v[0]else 'disabled'
  if knd_v not in('present','absent'):raise ValueError(f'invalid systemd timer state kind: {knd_v!r}')
  d[k]=(v[0],v[1],knd_v,e)
 return{'managed':b,'absent_seed_files':[Path(p)for p in asf],'absent_dirs':[Path(p)for p in adirs],'systemd_timers':d}

def _private_tx_dir():
 d=home()/'.cache'/'factorio-workbench'/'install-tx'
 if d.is_symlink():raise RuntimeError(f'refused symlinked transaction directory: {d}')
 d.mkdir(parents=True,mode=448,exist_ok=True);a=d.lstat()
 if not stat.S_ISDIR(a.st_mode)or(hasattr(os,'getuid')and a.st_uid!=os.getuid()):raise RuntimeError(f'transaction directory {d} is not a private user-owned directory')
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
 b=tx_dir/'pending.json';c=tx_dir/'journal.jsonl'
 if os.path.lexists(c)and b.is_file()and(not b.is_symlink()):
  f=os.path.realpath(str(home()))
  try:
   d=json.loads(b.read_text(encoding='utf-8'))
   if isinstance(d,dict)and isinstance(d.get('home'),str)and d['home']:f=d['home']
  except(OSError,UnicodeDecodeError,ValueError):pass
  g=(json.dumps({'tx_completed':True,'ts':time.time(),'home':f,'tx_id':'completed'})+NL).encode('utf-8');a,h=tempfile.mkstemp(prefix='.pending-done-',suffix='.tmp',dir=str(tx_dir));e=Path(h)
  try:
   try:os.fchmod(a,384);wbconf.write_all_bytes(a,g);os.fsync(a)
   finally:os.close(a)
   os.replace(e,b);wbconf.fsync_dir(tx_dir)
  finally:
   if os.path.lexists(e):e.unlink(missing_ok=True)
  if _step_hook is not None:_step_hook('after_mark_completed')
 if c.is_file()or c.is_symlink():c.unlink(missing_ok=True);wbconf.fsync_dir(tx_dir)
 if _step_hook is not None:_step_hook('after_wal_unlink')
 if b.is_file()or b.is_symlink():b.unlink(missing_ok=True);wbconf.fsync_dir(tx_dir)

def _save_pending_rollback_bundle(tx_dir,snapshot,post_snapshot,journal,tx_id='',rollback_incomplete=False,install_in_progress=False):
 f=tx_dir/'pending.json';g={os.path.abspath(str(k)):_encode_snap_json(v)for k,v in(journal.get('post_states')or{}).items()};b={'ts':time.time(),'home':os.path.realpath(str(home())),'repo_real':os.path.realpath(str(REPO)),'ppid':os.getppid(),'tx_id':tx_id or 'rollback-recovery','rollback_incomplete':bool(rollback_incomplete),'install_in_progress':bool(install_in_progress),'snapshot':_serialize_inventory_json(snapshot),'post_snapshot':_serialize_inventory_json(post_snapshot)if isinstance(post_snapshot,dict)else None,'journal':{'seeded_files':{os.path.abspath(str(k)):v for k,v in(journal.get('seeded_files')or{}).items()},'post_states':g,'preserved_repos':list(journal.get('preserved_repos')or[]),'displaced_backups':{os.path.abspath(str(k)):os.path.abspath(str(v))for k,v in(journal.get('displaced_backups')or{}).items()},'global_hookspath':list(journal.get('global_hookspath')or[]),'systemd_activated':bool(journal.get('systemd_activated'))}};h=(json.dumps(b)+NL).encode('utf-8');e=tempfile.NamedTemporaryFile(mode='wb',dir=str(tx_dir),prefix='.pending-',suffix='.tmp',delete=False);a=Path(e.name)
 try:
  e.close();os.chmod(a,384);c=os.open(str(a),os.O_WRONLY|os.O_TRUNC)
  try:wbconf.write_all_bytes(c,h);os.fsync(c)
  finally:os.close(c)
  os.replace(a,f);d=tx_dir/'journal.jsonl'
  if d.is_file()or d.is_symlink():d.unlink(missing_ok=True)
  wbconf.fsync_dir(tx_dir)
 except BaseException:a.unlink(missing_ok=True);raise

def _peek_pending_rollback_unlocked(tx_dir,req_tx_id='',read_only=False,max_age_s=300.0,allow_any_tx=False,allow_foreign_repo=False):
 if read_only:return None
 bp=tx_dir/'pending.json';wal_p=tx_dir/'journal.jsonl'
 if bp.is_symlink()or wal_p.is_symlink():raise _CorruptRecoveryBundleError(f'refused symlinked recovery bundle/journal in {tx_dir}')
 if not os.path.lexists(bp):
  if os.path.lexists(wal_p):raise _CorruptRecoveryBundleError(f'orphan recovery journal without pending.json: {wal_p}')
  return None
 if not bp.is_file():raise _CorruptRecoveryBundleError(f'non-regular recovery bundle: {bp}')
 try:
  q=bp.lstat()
  if hasattr(os,'getuid')and q.st_uid!=os.getuid():raise _CorruptRecoveryBundleError(f'recovery bundle {bp} is not owned by current user')
  a=json.loads(bp.read_text(encoding='utf-8'))
 except _CorruptRecoveryBundleError:raise
 except(OSError,UnicodeDecodeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'unreadable or malformed recovery bundle {bp}: {exc}')from exc
 if not isinstance(a,dict):raise _CorruptRecoveryBundleError(f'invalid recovery bundle root in {bp}')
 if a.get('tx_completed')is True:
  if a.get('home')==os.path.realpath(str(home())):
   if wal_p.is_file()or wal_p.is_symlink():wal_p.unlink(missing_ok=True);wbconf.fsync_dir(tx_dir)
   bp.unlink(missing_ok=True);wbconf.fsync_dir(tx_dir)
  return None
 c=str(a.get('tx_id')or '').strip()
 if not c or not isinstance(a.get('snapshot'),dict):raise _CorruptRecoveryBundleError(f'incomplete recovery bundle metadata in {bp}')
 try:s=float(a.get('ts')or 0.0)
 except(TypeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'invalid timestamp in recovery bundle {bp}: {exc}')from exc
 h=bool(a.get('install_in_progress'));d=bool(a.get('rollback_incomplete'))or h
 if not d and(not os.path.lexists(wal_p))and(time.time()-s>max_age_s):
  if a.get('home')==os.path.realpath(str(home())):bp.unlink(missing_ok=True)
  return None
 if a.get('home')!=os.path.realpath(str(home())):return None
 if not allow_foreign_repo and a.get('repo_real')and(a.get('repo_real')!=os.path.realpath(str(REPO))):return None
 if not allow_any_tx and c!=req_tx_id and(not(d and(not req_tx_id))):return None
 try:
  raw_j=a.get('journal')or{}
  if not isinstance(raw_j,dict):raise ValueError('journal must be a dict')
  e={k:_decode_snap_json(v)for k,v in(raw_j.get('post_states')or{}).items()};i=dict(raw_j.get('seeded_files')or{});f=list(raw_j.get('preserved_repos')or[]);j={os.path.abspath(str(k)):os.path.abspath(str(v))for k,v in(raw_j.get('displaced_backups')or{}).items()};l=list(raw_j.get('global_hookspath')or[]);m=bool(raw_j.get('systemd_activated'));t=_deserialize_inventory_json(a['snapshot']);n=a.get('post_snapshot');u=_deserialize_inventory_json(n)if isinstance(n,dict)else None
 except(KeyError,TypeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'damaged recovery snapshot in {bp}: {exc}')from exc
 if os.path.lexists(wal_p):
  if not wal_p.is_file():raise _CorruptRecoveryBundleError(f'non-regular recovery journal: {wal_p}')
  try:w=wal_p.read_bytes()
  except OSError as exc:raise _CorruptRecoveryBundleError(f'unreadable recovery journal {wal_p}: {exc}')from exc
  o=w.splitlines(keepends=True)
  for idx_w,g in enumerate(o):
   if not g.endswith(b'\n'):
    if idx_w==len(o)-1:break
    raise _CorruptRecoveryBundleError(f'unterminated interior journal record at {wal_p}:{idx_w+1}')
   if not g.strip():continue
   try:b=json.loads(g.decode('utf-8'))
   except(UnicodeDecodeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'corrupt journal record at {wal_p}:{idx_w+1}: {exc}')from exc
   if not isinstance(b,dict):raise _CorruptRecoveryBundleError(f'non-object journal record at {wal_p}:{idx_w+1}')
   wop=b.get('op')
   try:
    if wop=='post' and isinstance(b.get('path'),str)and isinstance(b.get('snap'),dict):e[os.path.abspath(b['path'])]=_decode_snap_json(b['snap'])
    elif wop=='displace' and isinstance(b.get('path'),str)and isinstance(b.get('backup'),str)and isinstance(b.get('snap'),dict):p=os.path.abspath(b['path']);j[p]=os.path.abspath(b['backup']);e[p]=_decode_snap_json(b['snap'])
    elif wop=='seed' and isinstance(b.get('path'),str)and isinstance(b.get('sha256'),str):i[os.path.abspath(b['path'])]=b['sha256']
    elif wop=='repo' and isinstance(b.get('entry'),list)and(len(b['entry'])>=3):
     if b['entry']not in f:f.append(b['entry'])
    elif wop=='global_hookspath' and isinstance(b.get('gitconfig'),str)and isinstance(b.get('hooks_dir'),str):l=[os.path.abspath(b['gitconfig']),os.path.abspath(b['hooks_dir'])]
    elif wop=='systemd_activate':m=True
    else:raise ValueError(f'unrecognized or malformed op {wop!r}')
   except(KeyError,TypeError,ValueError)as exc:raise _CorruptRecoveryBundleError(f'invalid journal entry at {wal_p}:{idx_w+1}: {exc}')from exc
 return{'tx_id':c,'repo_real':str(a.get('repo_real')or ''),'rollback_incomplete':d,'install_in_progress':h,'snapshot':t,'post_snapshot':u,'journal':{'seeded_files':i,'post_states':e,'preserved_repos':f,'displaced_backups':j,'global_hookspath':l,'systemd_activated':m}}

def _has_foreign_incomplete_recovery_unlocked(tx_dir):
 b=tx_dir/'pending.json'
 if not b.is_file()or b.is_symlink():return None
 try:
  d=b.lstat()
  if hasattr(os,'getuid')and d.st_uid!=os.getuid():return None
  a=json.loads(b.read_text(encoding='utf-8'))
  if not isinstance(a,dict)or a.get('home')!=os.path.realpath(str(home())):return None
  if not(bool(a.get('rollback_incomplete'))or bool(a.get('install_in_progress'))):return None
  c=str(a.get('repo_real')or '')
  if c and c!=os.path.realpath(str(REPO)):return c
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
    _maybe_prewarm_wesl_validator(install_paths(), dry=False)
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
def _parse_args(argv):
    ap = argparse.ArgumentParser(description="Install, check, or uninstall agent-workbench.")
    ap.add_argument(
        "action", nargs="?", default="install", choices=("install", "check", "uninstall")
    )
    ap.add_argument(
        "--symlink", action="store_true", help="Symlink files into repo instead of copying"
    )
    ap.add_argument(
        "--systemd",
        action="store_true",
        help="Enable the vault-backup and wb-clean user timers on Linux",
    )
    ap.add_argument(
        "--harnesses",
        default=None,
        help="Comma-separated harnesses to save in config.json (e.g. antigravity,codex)",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="Print actions without changing anything"
    )
    ap.add_argument(
        "--check-after",
        action="store_true",
        help="Run `check` immediately after install and roll back full inventory on failure",
    )
    ap.add_argument(
        "--tx-id", default="", help="Optional transaction identifier pairing install and check"
    )
    ap.add_argument(
        "--read-only",
        action="store_true",
        help="Run diagnostic check without consuming or rolling back any pending install transaction",
    )
    ap.add_argument(
        "--git-hooks",
        choices=("global", "repo"),
        default=None,
        help="Git pre-push hook scope: global core.hooksPath (default) or repo-scoped",
    )
    ap.add_argument(
        "--repo",
        action="append",
        default=[],
        help="Explicit repository path to include in --git-hooks repo installation (repeatable)",
    )
    ap.add_argument(
        "--prune-unselected-harnesses",
        action="store_true",
        help="Remove managed rules, hooks and skills from inactive harnesses",
    )
    cargo = ap.add_mutually_exclusive_group()
    cargo.add_argument("--global-cargo-slim", action="store_true",
                       help="Opt into slim Cargo debug profiles globally")
    cargo.add_argument("--remove-global-cargo-slim", action="store_true",
                       help="Remove only the workbench-managed Cargo block")
    return ap.parse_args(argv)


def main(argv: List[str]) -> int:
 args = _parse_args(argv)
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
