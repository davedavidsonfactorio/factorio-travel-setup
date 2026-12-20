#!/usr/bin/env python3
"""Portable installer for factorio-travel-setup (Ubuntu/Linux + macOS).

Usage:
  ./install.sh [install] [--harnesses antigravity,codex] [--symlink] [--systemd] [--dry-run]
  ./install.sh check
  ./install.sh uninstall
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

NL = chr(10)
REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO / "lib"))

import wbclean
import wbconf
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
    # agy reads ~/.gemini/GEMINI.md and ~/.gemini/config/hooks.json; it ignores GEMINI_CLI_HOME.
    return home() / ".gemini"


def gemini_dir(cfg: dict) -> Path:
    gh = cfg.get("gemini_home") or os.environ.get("GEMINI_CLI_HOME") or "~"
    return Path(os.path.expanduser(str(gh))) / ".gemini"


def _place(src: Path, dst: Path, symlink: bool, executable: bool, dry: bool) -> None:
    if dry:
        print(f"  [dry] {'link' if symlink else 'copy'} {dst} <- {src}")
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    if symlink:
        dst.symlink_to(src)
    elif src.is_dir():
        shutil.copytree(src, dst)
    else:
        shutil.copy2(src, dst)
        if executable:
            dst.chmod(dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _upsert_block(path: Path, body: str, dry: bool) -> None:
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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(updated, encoding="utf-8")


def _remove_block(path: Path) -> None:
    if not path.exists():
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
    if dry:
        print(f"  [dry] write {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + NL, encoding="utf-8")
    os.replace(tmp, path)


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
    "Bash(vault-recall *)",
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


def seed_vault(vault_dir: Path, dry: bool, voice_profile: Path | None = None) -> None:
    if os.environ.get("WB_SKIP_VAULT_SEED") and not vault_dir.exists():
        # bootstrap's vault clone failed: keep ~/vault absent so the retry `git clone` can create it.
        print(f"  skip vault seed: {vault_dir} absent and WB_SKIP_VAULT_SEED set (clone your vault, then re-run install.sh)")
        return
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
            _place(tmpl / rel, dst, symlink=False, executable=False, dry=dry)
    vp_dst = voice_profile or (vault_dir / "Projects" / "Voice Profile.md")
    if not vp_dst.exists():
        _place(tmpl / "Projects" / "Voice Profile.md", vp_dst, symlink=False, executable=False, dry=dry)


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


def _configure_orca_skills(harnesses: List[str], dry: bool) -> None:
    orca_bin, _ = wbconf.find_orca_cli()
    if not orca_bin:
        return
    cmd = _orca_skills_cmd(orca_bin, harnesses)
    retry_cmd = " ".join(_orca_skills_cmd("orca", harnesses))
    if dry:
        print(f"  [dry] {' '.join(cmd)}")
        return
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raw = (r.stderr or "").strip() or (r.stdout or "").strip()
            detail = raw.splitlines()[0][:160] if raw else f"exit {r.returncode}"
            print(
                f"WARN: orca skills install failed ({detail}); retry with '{retry_cmd}'",
                file=sys.stderr,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"WARN: orca skills install failed ({exc}); retry with '{retry_cmd}'",
            file=sys.stderr,
        )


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


def cmd_install(args) -> int:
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
        # Re-running install on a machine set up by an older version updates it in place: configs still on a
        # previous default pairing move to the current one (Antigravity + Codex). Explicit --harnesses wins.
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
    for name in skill_names:
        src = REPO / "skills" / name
        for root in skill_roots:
            dst = root / name
            _place(src, dst, args.symlink, executable=False, dry=args.dry_run)
            installed_skills.append(str(dst))

    # Skills from the factorio-agent-lab checkout, symlinked so `git pull` there updates them.
    lab_skills = lab_dir(cfg) / "skills"
    if lab_skills.is_dir():
        for src in sorted(d for d in lab_skills.iterdir() if (d / "SKILL.md").is_file()):
            if src.name in skill_names:
                continue  # never shadow a travel-setup skill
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
        # Prune stale workbench hooks left over after migrating off legacy Gemini CLI, keeping user/Orca hooks intact.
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
    seed_vault(vault_dir, args.dry_run, voice_profile=voice_profile)
    _configure_orca_skills(harnesses, args.dry_run)

    cargo_managed = False
    if shutil.which("cargo") or (home() / ".cargo").is_dir():
        c_action, c_path = wbclean.upsert_cargo_config(home(), dry=args.dry_run)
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
            print("Note: --systemd skipped (not Linux).")
        else:
            for fname in systemd_units:
                dst = p["systemd_user"] / fname
                _place(REPO / "systemd" / fname, dst, symlink=False, executable=False, dry=args.dry_run)
                systemd_installed.append(str(dst))
            if not args.dry_run and shutil.which("systemctl"):
                subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
                subprocess.run(
                    ["systemctl", "--user", "enable", "--now", "vault-backup.timer", "wb-clean.timer"],
                    check=False,
                )

    if not args.dry_run:
        _save_json(
            p["manifest"],
            {
                "files": installed_files,
                "skills": installed_skills,
                "harnesses": harnesses,
                "codex_dir": str(cd),
                "gemini_dir": str(gd),
                "antigravity_dir": str(antigravity_dir()),
                "systemd": systemd_installed,
                "cargo_config_managed": cargo_managed,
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

    for f in manifest.get("files", []):
        fp = Path(f)
        if fp.is_symlink() or fp.is_file():
            fp.unlink()

    for sdir in manifest.get("skills", []):
        sp = Path(sdir)
        if sp.is_symlink():
            sp.unlink()
        elif sp.is_dir():
            shutil.rmtree(sp)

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


def cmd_check(_args) -> int:
    p = install_paths()
    cfg = wbconf.load(str(p["config"]))
    problems = 0

    def line(ok: bool, label: str, detail: str, warn_only: bool = False):
        nonlocal problems
        tag = "OK  " if ok else ("WARN" if warn_only else "FAIL")
        if not ok and not warn_only:
            problems += 1
        print(f"[{tag}] {label:18} {detail}")

    line(sys.version_info >= (3, 9), "python3", platform.python_version())
    in_path = str(p["bin"]) in os.environ.get("PATH", "").split(os.pathsep)
    line(in_path, "PATH", f"{p['bin']} {'on PATH' if in_path else 'NOT on PATH'}", warn_only=True)
    line(p["manifest"].exists(), "installed", str(p["manifest"]))

    vault = Path(os.path.expanduser(cfg["vault_dir"]))
    line((vault / "Log").is_dir() and (vault / "Projects").is_dir(), "vault", str(vault))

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
            found, saw_non_ide = wbconf.find_orca_cli()
            orca_found = found
            if not found and saw_non_ide:
                line(False, tool, "found non-IDE 'orca' (GNOME screen reader?); run orca-install-ubuntu", warn_only=True)
                continue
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

    if "gemini" not in harnesses:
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

    return 1 if problems else 0


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description="Install, check, or uninstall factorio-travel-setup.")
    ap.add_argument("action", nargs="?", default="install", choices=("install", "check", "uninstall"))
    ap.add_argument("--symlink", action="store_true", help="Symlink files into repo instead of copying")
    ap.add_argument("--systemd", action="store_true", help="Enable systemd --user vault-backup.timer on Linux")
    ap.add_argument("--harnesses", default=None, help="Comma-separated harnesses to save in config.json (e.g. antigravity,codex)")
    ap.add_argument("--dry-run", action="store_true", help="Print actions without changing anything")
    args = ap.parse_args(argv)
    if args.action == "check":
        return cmd_check(args)
    if args.action == "uninstall":
        return cmd_uninstall(args)
    return cmd_install(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
