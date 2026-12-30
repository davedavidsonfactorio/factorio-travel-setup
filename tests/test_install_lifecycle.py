"""Workbench integration tests for install lifecycle."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from _wb_test_helpers import (
    AGY_STUB,
    NL,
    REAL_GIT,
    REPO,
    _ec,
    _env,
    _fast_no_orca,
    _g,
    _gac,
    _init_bare,
    _inproc_env,
    _inst_ok,
    _lbin,
    _load_script,
    _rc0,
    _run_c,
    _run_t,
    _setup_repo_cfg,
    _stub,
)
from test_setup import _assert_reviewer_leak_withheld

pytestmark = pytest.mark.usefixtures("_isolate_in_process_tools")


def test_shell_scripts_syntax():
    bash_scripts = [
        REPO / "bootstrap-ubuntu.sh",
        REPO / "install.sh",
        REPO / "bin" / "factorio-fetch-headless",
        REPO / "bin" / "blender-gpu-check",
        REPO / "bin" / "orca-install-ubuntu",
        REPO / "bin" / "lab",
        REPO / "hooks" / "daily-log-stop.sh",
    ]
    for s in bash_scripts:
        r = subprocess.run(["bash", "-n", str(s)], capture_output=True, text=True)
        assert r.returncode == 0, f"bash -n failed for {s}: {r.stderr}"

    # Guard against accidental stripped line-continuation backslashes on apt-get install
    bs = (REPO / "bootstrap-ubuntu.sh").read_text(encoding="utf-8")
    for ln in bs.splitlines():
        assert not ln.strip().endswith("apt-get install -y -qq"), (
            f"empty apt-get install line: {ln}"
        )

    sh_scripts = [
        REPO / "hooks" / "review-gate.sh",
        REPO / "hooks" / "wait-guard.sh",
        REPO / "hooks" / "helper-hint.sh",
    ]
    for s in sh_scripts:
        r = subprocess.run(["sh", "-n", str(s)], capture_output=True, text=True)
        assert r.returncode == 0, f"sh -n failed for {s}: {r.stderr}"


def test_all_python_files_compile():
    import py_compile

    for p in sorted(REPO.rglob("*")):
        if not p.is_file() or any(x in p.parts for x in (".git", "__pycache__", ".pytest_cache")):
            continue
        if p.suffix == ".py" or (
            p.parent.name in ("bin", "hooks")
            and p.read_bytes().startswith(b"#!/usr/bin/env python3")
        ):
            py_compile.compile(str(p), doraise=True)


def test_install_check_uninstall_preserves_user_config_and_upgrades_hooks(tmp_path: Path):
    env = _env(tmp_path)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "CLAUDE.md").write_text("# My personal notes" + NL, encoding="utf-8")
    hooks_dir = tmp_path / ".local" / "share" / "factorio-workbench" / "hooks"
    # Simulate a legacy install with .py hook entries alongside user's own hook
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "customKey": True,
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Edit", "hooks": [{"type": "command", "command": "echo hi"}]},
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {"type": "command", "command": str(hooks_dir / "review-gate.py")}
                            ],
                        },
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    iso_codex = tmp_path / "iso-codex"
    iso_codex.mkdir(parents=True)
    (iso_codex / "AGENTS.md").write_text("# Codex user notes" + NL, encoding="utf-8")
    (iso_codex / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "apply_patch",
                            "hooks": [{"type": "command", "command": "echo user-codex"}],
                        },
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    env["CODEX_HOME"] = str(iso_codex)
    agy_cfg = tmp_path / ".gemini" / "config"
    agy_cfg.mkdir(parents=True)
    (agy_cfg / "hooks.json").write_text(
        json.dumps(
            {
                "my-lint": {
                    "PostToolUse": [{"matcher": "write_file", "hooks": [{"command": "echo lint"}]}]
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".gemini" / "GEMINI.md").write_text("# Agy user notes" + NL, encoding="utf-8")

    r = subprocess.run(
        [str(REPO / "install.sh"), "--harnesses", "antigravity,codex,claude"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "/hooks" in r.stdout

    # Antigravity: rules block in ~/.gemini/GEMINI.md, named hooks in ~/.gemini/config/hooks.json, user hook kept
    assert "<!-- factorio-workbench: begin -->" in (tmp_path / ".gemini" / "GEMINI.md").read_text(
        encoding="utf-8"
    )
    a_inst = json.loads((agy_cfg / "hooks.json").read_text(encoding="utf-8"))
    assert "my-lint" in a_inst
    rg = a_inst["factorio-workbench-review-gate"]["PreToolUse"][0]
    assert rg["matcher"] == "run_command"
    assert (
        rg["hooks"][0]["command"] == f"WB_HOOK_ADAPTER=antigravity {hooks_dir / 'review-gate.sh'}"
    )
    assert a_inst["factorio-workbench-daily-log"]["Stop"][0]["command"].endswith(
        "daily-log-stop.sh"
    )
    assert a_inst["factorio-workbench-memory-prompt"]["PreInvocation"][0]["type"] == "command"

    assert (tmp_path / ".local" / "bin" / "cross-review").is_file()
    assert (tmp_path / ".local" / "bin" / "vault-log").is_file()
    assert (tmp_path / ".local" / "bin" / "vault-sync").is_file()
    assert (tmp_path / ".local" / "bin" / "wb-status").is_file()
    assert (tmp_path / ".local" / "bin" / "orca-install-ubuntu").is_file()
    assert (tmp_path / ".local" / "bin" / "wt").is_file()
    assert not (tmp_path / ".claude" / "skills" / "factorio-2-1-dev").exists()
    assert (tmp_path / ".claude" / "skills" / "voice-refresh" / "SKILL.md").is_file()
    assert (tmp_path / ".agents" / "skills" / "cross-review" / "SKILL.md").is_file()
    assert (tmp_path / ".agents" / "skills" / "voice-refresh" / "SKILL.md").is_file()
    assert (tmp_path / "vault" / "Open Threads.md").is_file()
    assert (tmp_path / "vault" / "Projects" / "Voice Profile.md").is_file()

    # Legacy .py hook replaced with fast-path .sh wrapper in Claude
    s_inst = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    pre_cmds = [h["command"] for g in s_inst["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert str(hooks_dir / "review-gate.sh") in pre_cmds
    assert str(hooks_dir / "review-gate.py") not in pre_cmds
    assert str(hooks_dir / "wait-guard.sh") in pre_cmds
    assert str(hooks_dir / "helper-hint.sh") in pre_cmds

    # Codex AGENTS.md block and hooks.json entries installed alongside user's hook
    assert "<!-- factorio-workbench: begin -->" in (iso_codex / "AGENTS.md").read_text(
        encoding="utf-8"
    )
    c_inst = json.loads((iso_codex / "hooks.json").read_text(encoding="utf-8"))
    c_pre = [h["command"] for g in c_inst["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert f"WB_HOOK_ADAPTER=codex {hooks_dir / 'review-gate.sh'}" in c_pre
    assert f"WB_HOOK_ADAPTER=codex {hooks_dir / 'wait-guard.sh'}" in c_pre
    assert f"WB_HOOK_ADAPTER=codex {hooks_dir / 'helper-hint.sh'}" in c_pre
    assert "echo user-codex" in c_pre
    assert any(
        h["command"] == str(hooks_dir / "daily-log-stop.sh")
        for g in c_inst["hooks"]["Stop"]
        for h in g["hooks"]
    )

    rc = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert rc.returncode == 0, rc.stdout + rc.stderr
    assert "[OK  ] codex-config" in rc.stdout
    assert "[OK  ] antigravity-config" in rc.stdout
    assert "[OK  ] cross-review" in rc.stdout

    # AGENTS.override.md produces a warning in check
    (iso_codex / "AGENTS.override.md").write_text("# override" + NL, encoding="utf-8")
    rc_ov = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert "[WARN] codex-override" in rc_ov.stdout
    (iso_codex / "AGENTS.override.md").unlink()

    ru = subprocess.run(
        [str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True
    )
    assert ru.returncode == 0, ru.stdout + ru.stderr
    assert not (tmp_path / ".local" / "bin" / "cross-review").exists()
    assert (tmp_path / "vault" / "Projects" / "Voice Profile.md").is_file()
    assert (tmp_path / ".claude" / "CLAUDE.md").read_text(
        encoding="utf-8"
    ).strip() == "# My personal notes"
    assert (iso_codex / "AGENTS.md").read_text(encoding="utf-8").strip() == "# Codex user notes"
    assert (tmp_path / ".gemini" / "GEMINI.md").read_text(
        encoding="utf-8"
    ).strip() == "# Agy user notes"
    assert list(json.loads((agy_cfg / "hooks.json").read_text(encoding="utf-8"))) == ["my-lint"]
    s = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert s["customKey"] is True
    assert len(s["hooks"]["PreToolUse"]) == 1
    cs = json.loads((iso_codex / "hooks.json").read_text(encoding="utf-8"))
    assert len(cs["hooks"]["PreToolUse"]) == 1
    assert cs["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "echo user-codex"
    assert "Stop" not in cs["hooks"]
    assert (tmp_path / "vault" / "Open Threads.md").is_file()


def test_lab_skills_and_shim(tmp_path: Path):
    lab = tmp_path / "code" / "factorio-agent-lab"
    (lab / "skills" / "headless-testing").mkdir(parents=True)
    (lab / "skills" / "headless-testing" / "SKILL.md").write_text(
        "---\nname: headless-testing\n---\n", encoding="utf-8"
    )
    (lab / "skills" / "factorio-2-1-dev").mkdir(parents=True)  # name clash: travel skill wins
    (lab / "skills" / "factorio-2-1-dev" / "SKILL.md").write_text("lab copy", encoding="utf-8")
    (lab / "workbench").mkdir()
    (lab / "workbench" / "lab.py").write_text(
        "import sys; print('LAB', sys.argv[1:])", encoding="utf-8"
    )
    env = _env(tmp_path)

    r = subprocess.run(
        [str(REPO / "install.sh"), "--harnesses", "antigravity,codex,claude"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    for root in (".claude", ".agents"):
        linked = tmp_path / root / "skills" / "headless-testing"
        assert not linked.exists() and not linked.is_symlink()
        assert not (tmp_path / root / "skills" / "factorio-2-1-dev").exists()

    out = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "lab"), "test", "--all"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0 and "LAB ['test', '--all']" in out.stdout, out.stdout + out.stderr

    rc = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert "[OK  ] factorio-agent-lab" in rc.stdout, rc.stdout

    ru = subprocess.run(
        [str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True
    )
    assert ru.returncode == 0
    assert not (tmp_path / ".claude" / "skills" / "headless-testing").exists()
    assert (lab / "skills" / "headless-testing" / "SKILL.md").is_file(), (
        "uninstall must not touch the lab checkout"
    )


def test_bootstrap_apt_line_continues():
    text = (REPO / "bootstrap-ubuntu.sh").read_text(encoding="utf-8")
    assert "BASE_PKGS=(" in text and '"${APT[@]}" install -y -qq "${BASE_PKGS[@]}"' in text
    # Every apt-get call waits for the dpkg lock (unattended-upgrades on a fresh install)
    assert "DPkg::Lock::Timeout" in text
    for line in text.splitlines():
        if "apt-get" in line and not line.lstrip().startswith(("#", "echo")):
            assert "DPkg::Lock::Timeout" in line, line
    assert "factorio-agent-lab.git" in text
    assert "antigravity.google/cli/install.sh" in text
    # Re-running updates in place: agy update + codex@latest instead of skipping existing installs
    assert "agy update" in text
    assert "npm install -g @openai/codex@latest" in text
    assert "@anthropic-ai/claude-code" not in text
    # git identity is seeded from a signed-in gh before the warning
    assert text.index("gh auth status") < text.index('FAILED_STEPS+=("git-identity")')


def test_orca_check_rejects_gnome_screen_reader_and_accepts_orca_ide(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)

    # Stub GNOME screen reader as `orca` in PATH
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    orca_bin = fake_bin / "orca"
    orca_bin.write_text(
        "#!/bin/sh\necho 'Usage: orca [OPTION...] GNOME screen reader'\n", encoding="utf-8"
    )
    orca_bin.chmod(0o755)
    # Mask any fallback CLI inherited from the host.
    (fake_bin / "orca-ide").symlink_to(orca_bin)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"

    rc = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert "[WARN] orca" in rc.stdout and "screen reader" in rc.stdout, rc.stdout
    ws = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert "orca:-" in ws.stdout, ws.stdout

    # Replace with stub Orca IDE CLI (`--help` lists `worktree`)
    checkout = tmp_path / "detached"
    checkout.mkdir()
    (checkout / ".git").touch()
    response = json.dumps(
        {
            "result": {
                "worktrees": [{"hostId": "local", "path": str(checkout) + "/", "branch": None}]
            }
        }
    )
    orca_bin.write_text(
        "#!/bin/sh\nif [ \"$1\" = --help ]; then echo 'worktree list'; "
        f"else echo '{response}'; fi\n",
        encoding="utf-8",
    )
    rc2 = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert "[OK  ] orca" in rc2.stdout, rc2.stdout
    ws2 = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert "orca:ok" in ws2.stdout, ws2.stdout
    assert "Orca detached" in ws2.stdout


def test_voice_profile_config_recall_and_preservation(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)

    vp = tmp_path / "vault" / "Projects" / "Voice Profile.md"
    assert vp.is_file()

    # wbconf get voice_profile resolves to <vault_dir>/Projects/Voice Profile.md
    r_cfg = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wbconf"), "get", "voice_profile"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_cfg.returncode == 0, r_cfg.stderr
    assert Path(r_cfg.stdout.strip()) == vp

    # User edits to Voice Profile.md survive re-install
    custom = (
        "# Voice Profile"
        + NL
        + NL
        + "Last refreshed: 2026-12-16 manual seed"
        + NL
        + NL
        + "Unique token: xylophone_voice_marker"
        + NL
    )
    vp.write_text(custom, encoding="utf-8")
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    assert vp.read_text(encoding="utf-8") == custom

    # vault-recall skips Voice Profile on indirect token queries, returns it when named directly
    vr = str(tmp_path / ".local" / "bin" / "vault-recall")
    r_skip = subprocess.run([vr, "xylophone_voice_marker"], env=env, capture_output=True, text=True)
    assert r_skip.returncode == 0
    assert "Projects/Voice Profile.md" not in r_skip.stdout
    r_exact = subprocess.run([vr, "Voice Profile"], env=env, capture_output=True, text=True)
    assert r_exact.returncode == 0
    assert "Projects/Voice Profile.md" in r_exact.stdout

    # wb-status reports voice status and does not count Voice Profile as a project page
    st = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert st.returncode == 0, st.stderr
    assert "0 projects" in st.stdout
    assert "voice    : present (2026-12-16 manual seed)" in st.stdout

    # VAULT_DIR override stays consistent between wbconf get voice_profile and wb-status
    alt_vault = tmp_path / "alt-vault"
    (alt_vault / "Projects").mkdir(parents=True)
    alt_vp = alt_vault / "Projects" / "Voice Profile.md"
    alt_vp.write_text(
        "# Voice Profile" + NL + "Last refreshed: 2026-12-17 alt vault" + NL, encoding="utf-8"
    )
    env_alt = dict(env, VAULT_DIR=str(alt_vault))
    r_alt_cfg = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wbconf"), "get", "voice_profile"],
        env=env_alt,
        capture_output=True,
        text=True,
    )
    assert Path(r_alt_cfg.stdout.strip()) == alt_vp
    st_alt = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")],
        env=env_alt,
        capture_output=True,
        text=True,
    )
    assert "voice    : present (2026-12-17 alt vault)" in st_alt.stdout

    # Custom configured voice_profile path is seeded by install.sh and reported by wb-status
    custom_vp = tmp_path / "nested" / "dir" / "custom-voice.md"
    cfg_path = tmp_path / ".config" / "factorio-workbench" / "config.json"
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg_data["voice_profile"] = str(custom_vp)
    cfg_path.write_text(json.dumps(cfg_data, indent=2) + NL, encoding="utf-8")
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    assert custom_vp.is_file()
    r_cust = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wbconf"), "get", "voice_profile"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert Path(r_cust.stdout.strip()) == custom_vp
    st_cust = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert "voice    : present (never" in st_cust.stdout


def test_vault_seed_ships_gitignore_and_respects_skip(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    gi = tmp_path / "vault" / ".gitignore"
    assert gi.is_file() and ".obsidian/workspace.json" in gi.read_text(encoding="utf-8")

    env2 = _env(tmp_path / "h2")
    env2["WB_SKIP_VAULT_SEED"] = "1"
    subprocess.run([str(REPO / "install.sh")], env=env2, check=True, capture_output=True)
    assert not (tmp_path / "h2" / "vault").exists()


def test_codex_hooks_adapter_and_rollout_stop_hook(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    hooks = tmp_path / ".local" / "share" / "factorio-workbench" / "hooks"
    c_env = dict(env, WB_HOOK_ADAPTER="codex")

    # memory-inject on UserPromptSubmit under the Codex adapter
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    c_env["FACTORIO_WB_MEMORY_DIR"] = str(mem_dir)
    (mem_dir / "feedback_codex.md").write_text(
        NL.join(
            [
                "---",
                "name: Codex factorio tip",
                "description: Always run lua-check first",
                "type: feedback",
                "scope: global",
                "metadata:",
                r'  triggers: "factorio\s+--test"',
                "---",
                "Run factorio-run lua-check before factorio --test.",
                "",
            ]
        ),
        encoding="utf-8",
    )
    r_mem = subprocess.run(
        [str(hooks / "memory-inject.py")],
        input=json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "cs1",
                "prompt": "factorio --test-scenario mod/s1",
            }
        ),
        env=c_env,
        capture_output=True,
        text=True,
    )
    assert r_mem.returncode == 0
    out_mem = json.loads(r_mem.stdout)
    assert out_mem["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "lua-check" in out_mem["hookSpecificOutput"]["additionalContext"]

    # wait-guard denies foreground sleep >= 20s using Codex PreToolUse schema
    r_wg = subprocess.run(
        [str(hooks / "wait-guard.sh")],
        input=json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "sleep 30"},
            }
        ),
        env=c_env,
        capture_output=True,
        text=True,
    )
    assert r_wg.returncode == 0
    assert json.loads(r_wg.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Issue creation remains available before and after a review.
    r_rg1 = subprocess.run(
        [str(hooks / "review-gate.sh")],
        input=json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "codex-sess-1",
                "tool_name": "Bash",
                "tool_input": {"command": "gh issue create --title x"},
            }
        ),
        env=c_env,
        capture_output=True,
        text=True,
    )
    assert r_rg1.returncode == 0 and r_rg1.stdout == ""

    _stub(tmp_path / ".local" / "bin" / "agy", AGY_STUB)
    agy_log = tmp_path / "agy-args.json"
    doc = tmp_path / "plan.md"
    doc.write_text("# Plan" + NL + "Ship feature." + NL, encoding="utf-8")
    # When both CODEX_SESSION_ID and CODEX_THREAD_ID are set and differ, markers are written for BOTH
    # so Codex hooks (which send ThreadId as session_id) unblock cleanly.
    r_cr = subprocess.run(
        [
            str(tmp_path / ".local" / "bin" / "cross-review"),
            "--kind",
            "plan",
            "--goal",
            "ship",
            "--file",
            str(doc),
        ],
        env=dict(
            env,
            CODEX_SESSION_ID="codex-sess-other",
            CODEX_THREAD_ID="codex-sess-1",
            AGY_STUB_LOG=str(agy_log),
        ),
        capture_output=True,
        text=True,
    )
    assert r_cr.returncode == 0 and "reviewer=antigravity" in r_cr.stdout, r_cr.stderr
    assert r_cr.stdout.startswith("Verdict: OK"), r_cr.stdout
    agy_args = json.loads(agy_log.read_text(encoding="utf-8"))
    for flag in (
        "--input-format",
        "--output-format",
        "--mode",
        "--sandbox",
        "--disable-slash-commands",
        "--settings",
    ):
        assert flag in agy_args, agy_args
    assert agy_args[agy_args.index("--mode") + 1] == "plan"
    assert json.loads(agy_args[agy_args.index("--settings") + 1])["toolPermission"] == "strict"
    # A non-SUCCESS agy result is reported as unavailable, never as a review
    r_cr_fail = subprocess.run(
        [
            str(tmp_path / ".local" / "bin" / "cross-review"),
            "--kind",
            "plan",
            "--goal",
            "ship",
            "--file",
            str(doc),
            "--reviewer",
            "antigravity",
        ],
        env=dict(env, AGY_STUB_STATUS="ERROR"),
        capture_output=True,
        text=True,
    )
    assert r_cr_fail.returncode == 4 and "quota" in r_cr_fail.stderr, (
        r_cr_fail.stdout + r_cr_fail.stderr
    )
    cr_state = tmp_path / ".local" / "share" / "factorio-workbench" / "state" / "cross-review"
    assert (cr_state / "codex-sess-1.json").is_file()
    assert (cr_state / "codex-sess-other.json").is_file()

    r_rg2 = subprocess.run(
        [str(hooks / "review-gate.sh")],
        input=json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "codex-sess-1",
                "tool_name": "Bash",
                "tool_input": {"command": "gh issue create --title x"},
            }
        ),
        env=c_env,
        capture_output=True,
        text=True,
    )
    assert r_rg2.returncode == 0 and r_rg2.stdout == ""

    _assert_reviewer_leak_withheld(tmp_path, env, doc, cr_state)

    # Non-writable state dir makes write_marker warn cleanly without crashing
    ro_state = tmp_path / "ro-state"
    ro_state.write_text("not a dir", encoding="utf-8")
    r_ro = subprocess.run(
        [
            str(tmp_path / ".local" / "bin" / "cross-review"),
            "--reviewer",
            "antigravity",
            "--kind",
            "plan",
            "--goal",
            "ship",
            "--file",
            str(doc),
        ],
        env=dict(env, FACTORIO_WB_STATE=str(ro_state)),
        capture_output=True,
        text=True,
    )
    assert r_ro.returncode == 0 and "Verdict: OK" in r_ro.stdout
    assert "could not write review marker" in r_ro.stderr

    # Codex adapter must fail closed on "ask" via deny + confirm prompt (never unsupported permissionDecision="ask")
    sys.path.insert(0, str(REPO / "lib"))
    from adapters import codex as codex_adapter

    ev_ask = codex_adapter.hook_event(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "x"}},
        "pre_tool",
    )
    out_ask, err_ask, rc_ask = codex_adapter.hook_output(
        ev_ask, {"decision": "ask", "reason": "check first"}
    )
    parsed_ask = json.loads(out_ask)
    assert rc_ask == 0 and err_ask == ""
    assert parsed_ask["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Confirm with the user" in parsed_ask["hookSpecificOutput"]["permissionDecisionReason"]

    # daily-log-stop.sh understands Codex rollout JSONL transcripts
    stop_hook = str(hooks / "daily-log-stop.sh")
    t_codex_triv = tmp_path / "codex-triv.jsonl"
    t_codex_triv.write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": '{"cmd":"ls"}',
                },
            }
        )
        + NL,
        encoding="utf-8",
    )
    rs0 = subprocess.run(
        [stop_hook],
        input=json.dumps(
            {"hook_event_name": "Stop", "session_id": "cdx1", "transcript_path": str(t_codex_triv)}
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert rs0.returncode == 0 and rs0.stdout == ""

    t_codex_write = tmp_path / "codex-write.jsonl"
    t_codex_write.write_text(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "apply_patch",
                    "input": "*** Begin Patch",
                },
            }
        )
        + NL,
        encoding="utf-8",
    )
    rs1 = subprocess.run(
        [stop_hook],
        input=json.dumps(
            {"hook_event_name": "Stop", "session_id": "cdx1", "transcript_path": str(t_codex_write)}
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert rs1.returncode == 0 and "vault-log" in json.loads(rs1.stdout)["systemMessage"]

    # Headless env skips stop nudge
    rs_hl = subprocess.run(
        [stop_hook],
        input=json.dumps(
            {"hook_event_name": "Stop", "session_id": "cdx2", "transcript_path": str(t_codex_write)}
        ),
        env=dict(env, CODEX_DISABLE_AUTO_MEMORY="1"),
        capture_output=True,
        text=True,
    )
    assert rs_hl.returncode == 0 and rs_hl.stdout == ""

    # wb-status lists codex CLI
    st = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert st.returncode == 0 and "codex:" in st.stdout

    # Clean uninstall removes hooks.json entirely when it has no user hooks
    ru = subprocess.run(
        [str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True
    )
    assert ru.returncode == 0
    assert not (tmp_path / ".codex" / "hooks.json").exists()


def test_optional_gemini_harness_still_supported(tmp_path: Path):
    env = _env(tmp_path)
    cfg_dir = tmp_path / ".config" / "factorio-workbench"
    cfg_dir.mkdir(parents=True)
    iso_gemini = tmp_path / "iso-gemini"
    (iso_gemini / ".gemini").mkdir(parents=True)
    (iso_gemini / ".gemini" / "GEMINI.md").write_text("# Gemini user notes" + NL, encoding="utf-8")
    (cfg_dir / "config.json").write_text(
        json.dumps({"gemini_home": str(iso_gemini)}),
        encoding="utf-8",
    )

    r = subprocess.run(
        [str(REPO / "install.sh"), "--harnesses", "claude,gemini"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (iso_gemini / ".gemini" / "skills" / "factorio-2-1-dev").exists()
    assert (iso_gemini / ".gemini" / "skills" / "cross-review" / "SKILL.md").is_file()
    assert "<!-- factorio-workbench: begin -->" in (iso_gemini / ".gemini" / "GEMINI.md").read_text(
        encoding="utf-8"
    )

    # From Claude Code, cross-review auto-picks gemini when configured as the non-claude harness
    doc = tmp_path / "d.md"
    doc.write_text("# D" + NL + "text" + NL, encoding="utf-8")
    rd = subprocess.run(
        [
            str(tmp_path / ".local" / "bin" / "cross-review"),
            "--kind",
            "doc",
            "--goal",
            "g",
            "--file",
            str(doc),
            "--dry-run",
        ],
        env=dict(env, CLAUDECODE="1"),
        capture_output=True,
        text=True,
    )
    assert rd.returncode == 0 and "reviewer=gemini" in rd.stdout

    ru = subprocess.run(
        [str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True
    )
    assert ru.returncode == 0
    assert not (iso_gemini / ".gemini" / "skills" / "factorio-2-1-dev").exists()
    assert (iso_gemini / ".gemini" / "GEMINI.md").read_text(
        encoding="utf-8"
    ).strip() == "# Gemini user notes"


def test_codex_check_validates_hook_entries_and_harness_upgrade(tmp_path: Path):
    env = _env(tmp_path)
    cfg_dir = tmp_path / ".config" / "factorio-workbench"
    cfg_dir.mkdir(parents=True)
    # Simulate an existing travel bench still configured for claude + gemini, with codex on PATH
    (cfg_dir / "config.json").write_text(
        json.dumps({"harnesses": ["claude", "gemini"]}), encoding="utf-8"
    )
    stub_x = tmp_path / ".local" / "bin" / "codex"
    stub_x.parent.mkdir(parents=True, exist_ok=True)
    stub_x.write_text("#!/bin/sh" + NL + "exit 0" + NL, encoding="utf-8")
    stub_x.chmod(stub_x.stat().st_mode | stat.S_IXUSR)

    # Re-running install on an old default pairing updates it to antigravity + codex
    r_old = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r_old.returncode == 0, r_old.stdout + r_old.stderr
    assert "updating harnesses" in r_old.stdout
    assert json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))["harnesses"] == [
        "antigravity",
        "codex",
    ]
    assert (tmp_path / ".gemini" / "config" / "hooks.json").is_file()
    # A second re-run is a no-op for config
    r_again = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r_again.returncode == 0 and "updating harnesses" not in r_again.stdout
    # agy SUCCESS with an empty response is not a review
    cr_mod2 = _load_script("cross_review_empty", REPO / "bin" / "cross-review")
    ok, msg = cr_mod2.parse_stream_result(
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": " "}})
    )
    assert not ok and "empty" in msg

    # Upgrade in place with --harnesses claude,codex
    r_up = subprocess.run(
        [str(REPO / "install.sh"), "--harnesses", "claude,codex"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_up.returncode == 0, r_up.stdout + r_up.stderr
    assert json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))["harnesses"] == [
        "claude",
        "codex",
    ]
    assert (tmp_path / ".codex" / "hooks.json").is_file()
    # An explicit choice survives a later plain re-run
    r_keep = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r_keep.returncode == 0 and "updating harnesses" not in r_keep.stdout
    assert json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))["harnesses"] == [
        "claude",
        "codex",
    ]

    # Overwriting hooks.json with an unrelated user hook must make `install.sh check` fail codex-config
    (tmp_path / ".codex" / "hooks.json").write_text(
        json.dumps({"hooks": {"Stop": []}}), encoding="utf-8"
    )
    rc_bad = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert rc_bad.returncode == 1
    assert "[FAIL] codex-config" in rc_bad.stdout


def test_orca_install_finds_deb_orca_ide_shim():
    text = (REPO / "bin" / "orca-install-ubuntu").read_text(encoding="utf-8")
    # The 1.4.x .deb ships its CLI shim at /opt/Orca/resources/bin/orca-ide and links /usr/bin/orca-ide to it
    import re

    m = re.search(r"grep -E '([^']+)' \| grep -v '\^/usr/bin/orca\$'", text)
    assert m, "dpkg -L candidate filter not found"
    rx = re.compile(m.group(1))
    assert rx.search("/opt/Orca/resources/bin/orca-ide")
    assert not rx.search("/opt/Orca/resources/bin/orca-terminal-host")
    assert "/usr/bin/orca-ide" in text
    assert "skills install --skill orca-cli --skill orchestration" in text


def test_install_configures_orca_skills_and_checks_post_install_config(tmp_path: Path):
    env = _env(tmp_path)
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    orca_log = tmp_path / "orca-args.json"
    orca_bin = fake_bin / "orca"
    # Present an excluded harness CLI on PATH to confirm install.sh honors configured harnesses only
    _stub(fake_bin / "claude", "#!/bin/sh\nexit 0\n")
    _stub(
        orca_bin,
        NL.join(
            [
                "#!/usr/bin/env python3",
                "import json, os, sys",
                "from pathlib import Path",
                "args = sys.argv[1:]",
                "if args == ['--help']:",
                "    print('worktree list')",
                "    sys.exit(0)",
                "if args == ['--version']:",
                "    print('1.4.999')",
                "    sys.exit(0)",
                "if args[:3] == ['worktree', 'list', '--json']:",
                "    print(json.dumps({'result': {'worktrees': []}}))",
                "    sys.exit(0)",
                "if args[:2] == ['skills', 'install']:",
                "    fail_mode = os.environ.get('ORCA_SKILLS_FAIL')",
                "    if fail_mode == 'whitespace':",
                "        print('   \\n  ', file=sys.stderr)",
                "        sys.exit(1)",
                "    if fail_mode:",
                "        print('simulated skill error', file=sys.stderr)",
                "        sys.exit(1)",
                "    log = os.environ.get('ORCA_STUB_LOG')",
                "    if log:",
                "        Path(log).write_text(json.dumps(args), encoding='utf-8')",
                "    home = Path(os.environ['HOME'])",
                "    skills = [args[i + 1] for i in range(len(args) - 1) if args[i] == '--skill']",
                "    agents = set(args[args.index('--agent') + 1].split(',')) if '--agent' in args else {'codex', 'antigravity', 'claude'}",
                "    roots = [home / '.agents' / 'skills']",
                "    if 'antigravity' in agents:",
                "        roots.append(home / '.gemini' / 'config' / 'skills')",
                "    if 'claude' in agents:",
                "        roots.append(home / '.claude' / 'skills')",
                "    ver = os.environ.get('ORCA_SKILL_VER', 'v2')",
                "    for sk in skills:",
                "        for root in roots:",
                "            d = root / sk",
                "            d.mkdir(parents=True, exist_ok=True)",
                "            (d / 'SKILL.md').write_text(f'---\\nname: {sk}\\nversion: {ver}\\n---\\n', encoding='utf-8')",
                "    sys.exit(0)",
                "sys.exit(0)",
                "",
            ]
        ),
    )
    (fake_bin / "orca-ide").symlink_to(orca_bin)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["ORCA_STUB_LOG"] = str(orca_log)

    # Seed an outdated skill in both a configured target and an excluded claude target
    for old_root in (tmp_path / ".agents" / "skills", tmp_path / ".claude" / "skills"):
        old_dir = old_root / "orchestration"
        old_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "SKILL.md").write_text(
            "---\nname: orchestration\nversion: old\n---\n", encoding="utf-8"
        )

    # --dry-run reports planned Orca skills install without executing it
    r_dry = subprocess.run(
        [str(REPO / "install.sh"), "--dry-run"], env=env, capture_output=True, text=True
    )
    assert r_dry.returncode == 0, r_dry.stdout + r_dry.stderr
    assert "skills install" in r_dry.stdout
    assert not orca_log.exists()
    assert "version: old" in (
        tmp_path / ".agents" / "skills" / "orchestration" / "SKILL.md"
    ).read_text(encoding="utf-8")

    # Real install invokes orca skills install scoped to configured harnesses only (antigravity,codex),
    # updates outdated selected destinations, and leaves excluded claude untouched.
    r = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    recorded = json.loads(orca_log.read_text(encoding="utf-8"))
    assert recorded[:2] == ["skills", "install"]
    assert "orca-cli" in recorded and "orchestration" in recorded
    assert "--agent" in recorded
    agents_arg = recorded[recorded.index("--agent") + 1].split(",")
    assert agents_arg == ["antigravity", "codex"], agents_arg
    assert "version: v2" in (
        tmp_path / ".agents" / "skills" / "orchestration" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "version: v2" in (
        tmp_path / ".gemini" / "config" / "skills" / "orchestration" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "version: old" in (
        tmp_path / ".claude" / "skills" / "orchestration" / "SKILL.md"
    ).read_text(encoding="utf-8")

    # install.sh check and wb-status surface orca-skills, git-identity, and codex-hooks-trust warnings
    rc = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert rc.returncode == 0, rc.stdout + rc.stderr
    assert "[OK  ] orca-skills" in rc.stdout, rc.stdout
    assert "[WARN] git-identity" in rc.stdout, rc.stdout
    assert "[WARN] codex-hooks-trust" in rc.stdout and "0/5" in rc.stdout, rc.stdout

    ws = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert ws.returncode == 0, ws.stderr
    assert "orca     : 1.4.999" in ws.stdout and "skills: orca-cli, orchestration" in ws.stdout, (
        ws.stdout
    )
    assert "git-identity:MISSING" in ws.stdout and "codex-hooks:0/5 trust entries" in ws.stdout, (
        ws.stdout
    )

    # Removing an Antigravity-linked Orca skill triggers warnings in check and wb-status
    (tmp_path / ".gemini" / "config" / "skills" / "orchestration" / "SKILL.md").unlink()
    rc_miss = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert rc_miss.returncode == 0
    assert (
        "[WARN] orca-skills" in rc_miss.stdout
        and "orchestration" in rc_miss.stdout
        and "--agent antigravity,codex" in rc_miss.stdout
    ), rc_miss.stdout
    ws_miss = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert "skills missing: orchestration" in ws_miss.stdout, ws_miss.stdout

    # Unrelated or partial Codex hook trust entries must NOT pass as trusted (no false positive)
    codex_hooks = tmp_path / ".codex" / "hooks.json"
    (tmp_path / ".codex" / "config.toml").write_text(
        NL.join(
            [
                f'[hooks.state."{codex_hooks}:session_start:0:0"]',
                'trusted_hash = "sha256:unrelated"',
                f'[hooks.state."{codex_hooks}:pre_tool_use:0:0"]',
                'trusted_hash = "sha256:partial"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    rc_part = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert "[WARN] codex-hooks-trust" in rc_part.stdout and "1/5" in rc_part.stdout, rc_part.stdout

    # Setting git identity and trust entries for all 5 workbench hook slots clears warnings in both tools
    subprocess.run(["git", "config", "--global", "user.name", "Test User"], env=env, check=True)
    subprocess.run(
        ["git", "config", "--global", "user.email", "test@example.com"], env=env, check=True
    )
    slots = [
        "user_prompt_submit:0:0",
        "pre_tool_use:0:0",
        "pre_tool_use:1:0",
        "pre_tool_use:2:0",
        "stop:0:0",
    ]
    (tmp_path / ".codex" / "config.toml").write_text(
        NL.join(f'[hooks.state."{codex_hooks}:{sl}"]{NL}trusted_hash = "sha256:ok"' for sl in slots)
        + NL,
        encoding="utf-8",
    )
    rc_ok = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert rc_ok.returncode == 0, rc_ok.stdout + rc_ok.stderr
    assert "[OK  ] git-identity" in rc_ok.stdout, rc_ok.stdout
    assert "[OK  ] codex-hooks-trust" in rc_ok.stdout and "5/5" in rc_ok.stdout, rc_ok.stdout
    ws_ok = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert "git-identity:ok" in ws_ok.stdout and "codex-hooks:5/5 trust entries" in ws_ok.stdout, (
        ws_ok.stdout
    )

    # Explicitly disabling one workbench hook in config.toml drops trust back to 4/5 (WARN)
    (tmp_path / ".codex" / "config.toml").write_text(
        NL.join(
            f'[hooks.state."{codex_hooks}:{sl}"]{NL}trusted_hash = "sha256:ok"'
            + (f"{NL}enabled = false" if sl == "stop:0:0" else "")
            for sl in slots
        )
        + NL,
        encoding="utf-8",
    )
    rc_dis = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert "[WARN] codex-hooks-trust" in rc_dis.stdout and "4/5" in rc_dis.stdout, rc_dis.stdout

    # Fallback TOML parser handles inline comments conservatively (Python 3.9-3.10 path)
    sys.path.insert(0, str(REPO / "lib"))
    import wbconf as wbconf_mod

    parsed = wbconf_mod._parse_codex_hook_states_fallback(
        NL.join(
            [
                '[hooks.state."/x/hooks.json:stop:0:0"] # header comment',
                'trusted_hash = "sha256:ok" # hash comment',
                "enabled = false # temporarily disabled",
                '[hooks.state."/x/hooks.json:pre_tool_use:0:0"]',
                'trusted_hash = "" # empty hash must stay empty',
                "enabled = true # ok",
                "",
            ]
        )
    )
    assert parsed["/x/hooks.json:stop:0:0"] == {"trusted_hash": "sha256:ok", "enabled": False}
    assert parsed["/x/hooks.json:pre_tool_use:0:0"] == {"trusted_hash": "", "enabled": True}

    # A failing `orca skills install` (including whitespace-only stderr) warns cleanly with scoped retry command
    for mode in ("error", "whitespace"):
        r_fail = subprocess.run(
            [str(REPO / "install.sh")],
            env=dict(env, ORCA_SKILLS_FAIL=mode),
            capture_output=True,
            text=True,
        )
        assert r_fail.returncode == 0, r_fail.stdout + r_fail.stderr
        assert "WARN:" in r_fail.stderr and "--agent antigravity,codex" in r_fail.stderr, (
            r_fail.stderr
        )


def test_legacy_gemini_hooks_pruned_and_agents_md_updated(tmp_path: Path):
    agents_md = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    for stale in ("Sonnet", "Haiku", "Claude Code's"):
        assert stale not in agents_md, f"stale wording {stale!r} still in AGENTS.md"
    tokenmax_sec = agents_md.split("## Cross-family review rounds", 1)[0]
    assert "Opus" not in tokenmax_sec, "stale Opus subagent wording in Tokenmaxxing section"
    assert "claude-opus-5-5-high" in agents_md

    env = _env(tmp_path)
    hooks_dir = tmp_path / ".local" / "share" / "factorio-workbench" / "hooks"
    gemini_settings = tmp_path / ".gemini" / "settings.json"
    gemini_settings.parent.mkdir(parents=True)
    seed = {
        "hooks": {
            "BeforeAgent": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'memory-inject.py'}",
                        }
                    ]
                },
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "/bin/sh /home/user/.orca/agent-hooks/gemini-hook.sh",
                        }
                    ]
                },
            ],
            "BeforeTool": [
                {
                    "matcher": "run_shell_command",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'wait-guard.sh'}",
                        },
                        {"type": "command", "command": "echo keep-shared-group-user-hook"},
                    ],
                },
                {
                    "matcher": "run_shell_command",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'review-gate.py'}",
                        }
                    ],
                },
            ],
            "AfterAgent": [
                {"hooks": [{"type": "command", "command": str(hooks_dir / "daily-log-stop.sh")}]},
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "/bin/sh /home/user/.orca/agent-hooks/gemini-hook.sh",
                        }
                    ]
                },
            ],
        },
        "security": {"auth": {"selectedType": "oauth-personal"}},
    }
    gemini_settings.write_text(json.dumps(seed, indent=2) + NL, encoding="utf-8")

    # --dry-run reports pruning without modifying settings.json byte-for-byte
    before_dry = gemini_settings.read_bytes()
    r_dry = subprocess.run(
        [str(REPO / "install.sh"), "--dry-run"], env=env, capture_output=True, text=True
    )
    assert r_dry.returncode == 0, r_dry.stdout + r_dry.stderr
    assert f"prune legacy workbench hooks from {gemini_settings}" in r_dry.stdout
    assert gemini_settings.read_bytes() == before_dry

    # Real install (default antigravity,codex) prunes legacy workbench hooks while preserving Orca/user config
    r = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    cleaned = json.loads(gemini_settings.read_text(encoding="utf-8"))
    assert cleaned == {
        "hooks": {
            "BeforeAgent": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "/bin/sh /home/user/.orca/agent-hooks/gemini-hook.sh",
                        }
                    ]
                },
            ],
            "BeforeTool": [
                {
                    "matcher": "run_shell_command",
                    "hooks": [{"type": "command", "command": "echo keep-shared-group-user-hook"}],
                },
            ],
            "AfterAgent": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "/bin/sh /home/user/.orca/agent-hooks/gemini-hook.sh",
                        }
                    ]
                },
            ],
        },
        "security": {"auth": {"selectedType": "oauth-personal"}},
    }

    # install.sh check is clean when pruned, and warns if stale workbench hooks reappear in settings.json
    rc_ok = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert rc_ok.returncode == 0
    assert "legacy-gemini-hooks" not in rc_ok.stdout

    gemini_settings.write_text(json.dumps(seed, indent=2) + NL, encoding="utf-8")
    rc_warn = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert rc_warn.returncode == 0
    assert "[WARN] legacy-gemini-hooks" in rc_warn.stdout, rc_warn.stdout

    # Malformed inactive Gemini settings (whole hooks or mixed valid + malformed event) stay untouched byte-for-byte
    for malformed in (
        {"hooks": True, "security": {"ok": 1}},
        {
            "hooks": {
                "BeforeAgent": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'memory-inject.py'}",
                            }
                        ]
                    },
                ],
                "BeforeTool": True,
            },
            "security": {"ok": 2},
        },
    ):
        raw_mal = (json.dumps(malformed, indent=2) + NL).encode("utf-8")
        gemini_settings.write_bytes(raw_mal)
        r_mal = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
        assert r_mal.returncode == 0, r_mal.stdout + r_mal.stderr
        assert gemini_settings.read_bytes() == raw_mal
        rc_mal = subprocess.run(
            [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
        )
        assert rc_mal.returncode == 0, rc_mal.stdout + rc_mal.stderr


def test_cargo_config_managed_block_install_check_uninstall(tmp_path: Path):
    sys.path.insert(0, str(REPO / "lib"))
    import wbclean

    # Explicit global opt-in -> install creates managed config.toml, uninstall removes it cleanly
    env = _env(tmp_path)
    (tmp_path / ".cargo").mkdir()
    r_dry = subprocess.run(
        [str(REPO / "install.sh"), "--global-cargo-slim", "--dry-run"], env=env, capture_output=True, text=True
    )
    assert r_dry.returncode == 0, r_dry.stdout + r_dry.stderr
    assert not (tmp_path / ".cargo" / "config.toml").exists()

    r_inst = subprocess.run([str(REPO / "install.sh"), "--global-cargo-slim"], env=env, capture_output=True, text=True)
    assert r_inst.returncode == 0, r_inst.stdout + r_inst.stderr
    cfg_toml = tmp_path / ".cargo" / "config.toml"
    assert cfg_toml.is_file()
    txt = cfg_toml.read_text(encoding="utf-8")
    assert (
        wbclean.CARGO_BLOCK_BEGIN in txt
        and 'debug = "line-tables-only"' in txt
        and "debug = 0" in txt
    )
    ok, detail = wbclean.cargo_config_status(tmp_path)
    assert ok, detail

    rc = subprocess.run(
        [str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True
    )
    assert rc.returncode == 0, rc.stdout + rc.stderr
    assert "[OK  ] cargo-debug" in rc.stdout and (
        "[OK  ] disk" in rc.stdout or "[WARN] disk" in rc.stdout
    )

    # User custom entries outside our block are preserved on reinstall & uninstall
    cfg_toml.write_text("[net]\noffline = true\n\n" + txt, encoding="utf-8")
    r_un = subprocess.run(
        [str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True
    )
    assert r_un.returncode == 0, r_un.stdout + r_un.stderr
    assert cfg_toml.is_file()
    rem = cfg_toml.read_text(encoding="utf-8")
    assert "[net]" in rem and wbclean.CARGO_BLOCK_BEGIN not in rem

    # Regression: debug = true must NOT pass slim check (Python True == 1 trap)
    # and spaced/dotted user [profile . dev] or invalid TOML must NOT be clobbered
    for user_toml, expect_action in (
        ("[profile.dev]\ndebug = true\n", "skipped-user-profile"),
        ("[profile . dev]\ndebug = 2\n", "skipped-user-profile"),
        ("profile.dev.debug = 2\n", "skipped-user-profile"),
        ("[broken toml ===", "skipped-invalid-toml"),
    ):
        cfg_toml.write_text(user_toml, encoding="utf-8")
        action, _ = wbclean.upsert_cargo_config(tmp_path, dry=False)
        assert action == expect_action, (user_toml, action)
        assert cfg_toml.read_text(encoding="utf-8") == user_toml
        ok, detail = wbclean.cargo_config_status(tmp_path)
        if expect_action == "skipped-invalid-toml":
            assert not ok
        else:
            assert ok and detail == "wb-run scoped"


def test_hook_fastpath_latency_budgets_and_full_inventory_install_rollback(tmp_path):
    tp = tmp_path
    import statistics
    import time

    g = "/bin/dash" if os.path.isfile("/bin/dash") else "/bin/sh"
    b = [
        json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "git status --short && ls -la src"}}
        ),
        json.dumps({"tool_name": "Bash", "tool_input": {"command": "pytest -q tests/test_sim.py"}}),
        json.dumps(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "rg -n 'AdapterInfo' crates/ && git diff --stat"},
            }
        ),
        json.dumps(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "python3 -m unittest && echo ok"},
                },
            }
        ),
    ]
    for f in ("wait-guard.sh", "review-gate.sh", "helper-hint.sh"):
        e = str(REPO / "hooks" / f)
        subprocess.run([g, e], input=b[0], capture_output=True, text=True, check=True)
        d = []
        for i in range(25):
            pl = b[i % len(b)]
            t0 = time.perf_counter()
            r = subprocess.run([g, e], input=pl, capture_output=True, text=True)
            d.append((time.perf_counter() - t0) * 1000.0)
            assert r.returncode == 0 and r.stdout == ""
        a = sorted(d)
        n = statistics.median(a)
        o = a[min(len(a) - 1, int(0.95 * len(a)))]
        j = 15.0 if os.environ.get("WB_CI_RELAXED_PERF") == "1" else 2.5
        k = 30.0 if os.environ.get("WB_CI_RELAXED_PERF") == "1" else 5.0
        assert n <= j
        assert o <= k
    l = _env(tp)
    iso_codex = tp / ".codex"
    l["CODEX_HOME"] = str(iso_codex)
    (tp / ".local/bin").mkdir(parents=True)
    old_cr = tp / ".local/bin" / "cross-review"
    old_cr.write_text("#!/bin/sh\necho 'OLD_V0_CROSS_REVIEW'\n")
    old_cr.chmod(493)
    absent_before = tp / ".local/bin" / "wb-run"
    assert not absent_before.exists()
    ext_skill_target = tp / "external-skill-src"
    ext_skill_target.mkdir()
    (ext_skill_target / "SKILL.md").write_text("# Custom user symlinked cross-review skill\n")
    (tp / ".agents/skills").mkdir(parents=True)
    skill_link = tp / ".agents/skills" / "cross-review"
    skill_link.symlink_to(ext_skill_target)
    (tp / ".gemini/config").mkdir(parents=True)
    (tp / ".gemini" / "GEMINI.md").write_text("# Pre-existing Gemini notes\n")
    (tp / ".gemini/config" / "hooks.json").write_text(
        '{"user-hook":{"Stop":[{"command":"echo keep"}]}}\n'
    )
    iso_codex.mkdir(parents=True)
    (iso_codex / "AGENTS.md").write_text("# Pre-existing Codex notes\n")

    def _assert_pre_install_state_intact():
        assert old_cr.read_text() == "#!/bin/sh\necho 'OLD_V0_CROSS_REVIEW'\n"
        assert not absent_before.exists()
        assert skill_link.is_symlink() and os.readlink(skill_link) == str(ext_skill_target)
        assert (tp / ".gemini" / "GEMINI.md").read_text() == "# Pre-existing Gemini notes\n"
        assert json.loads((tp / ".gemini/config" / "hooks.json").read_text()) == {
            "user-hook": {"Stop": [{"command": "echo keep"}]}
        }
        assert (iso_codex / "AGENTS.md").read_text() == "# Pre-existing Codex notes\n"
        assert not (iso_codex / "hooks.json").exists()

    q = _run_t([str(REPO / "install.sh"), "--check-after"], l)
    assert q.returncode != 0 and "refusing to overwrite skill" in q.stderr
    _assert_pre_install_state_intact()
    p = tp / ".local/share/factorio-workbench/install-state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "files": [str(old_cr)],
                "file_digests": {
                    str(old_cr): __import__("hashlib").sha256(old_cr.read_bytes()).hexdigest()
                },
                "skills": [str(skill_link)],
                "skill_links": {str(skill_link): str(ext_skill_target)},
            }
        )
    )
    h = _run_t([str(REPO / "install.sh"), "--check-after"], dict(l, WB_SIMULATE_INSTALL_FAIL="mid"))
    assert h.returncode != 0 and "rolling back" in h.stderr.lower()
    _assert_pre_install_state_intact()
    c = _run_t([str(REPO / "install.sh"), "--check-after"], dict(l, WB_SIMULATE_CHECK_FAIL="1"))
    assert c.returncode != 0 and "rolling back" in c.stderr.lower()
    _assert_pre_install_state_intact()
    m = _run_t([str(REPO / "install.sh"), "--check-after"], l)
    assert m.returncode == 0
    assert absent_before.is_file()


def test_fast_r43_install_strict_snapshot_and_systemd_bus(tmp_path):
    import sys as _sys

    for b in (str(REPO), str(REPO / "lib")):
        if b not in _sys.path:
            _sys.path.insert(0, b)
    import install as _inst

    c = False
    try:
        _inst._decode_snap_json({"kind": "corrupt_unknown_kind"})
    except ValueError:
        c = True
    assert c
    a = tmp_path / "keep_user_file.txt"
    a.write_text("KEEP\n")
    f = {
        "managed": [(a, {"kind": "bogus_kind"})],
        "absent_seed_files": [],
        "absent_dirs": [],
        "systemd_timers": {},
    }
    d = False
    try:
        _inst.restore_managed_inventory(f)
    except ValueError:
        d = True
    assert d and a.read_text() == "KEEP\n"
    e = tmp_path / "h-bus43"
    eb = _ec(e)
    g = tmp_path / "sc-bus43"
    g.mkdir()
    _stub(
        g / "systemctl", '#!/bin/sh\necho "Failed to connect to bus: No medium found" >&2\nexit 1\n'
    )
    assert (
        _run_t(
            [str(REPO / "install.sh"), "--systemd"], dict(eb, PATH=f"{g}:{eb['PATH']}")
        ).returncode
        != 0
    )
    assert not (e / ".cache/factorio-workbench/install-tx/pending.json").exists()


def test_fast_r44_systemd_activation_fail_and_cargo_conc(tmp_path: Path):
    tp = tmp_path
    import sys as _sys

    for sp in (str(REPO), str(REPO / "lib")):
        if sp not in _sys.path:
            _sys.path.insert(0, sp)
    import install as _inst

    h1 = tp / "h1-44"
    _fast_no_orca(h1)
    e1 = _ec(h1)
    sc = tp / "sc44"
    sc.mkdir()
    _stub(sc / "systemctl", '#!/bin/sh\ncase "$*" in *enable*) exit 1;; *) exit 0;; esac\n')
    assert (
        _run_t(
            [str(REPO / "install.sh"), "--systemd"], dict(e1, PATH=f"{sc}:{e1['PATH']}")
        ).returncode
        != 0
    )
    assert not (h1 / ".local/share/factorio-workbench/install-state.json").exists()
    h2 = tp / "h2-44"
    _fast_no_orca(h2)
    e2 = _ec(h2)
    (h2 / ".cargo").mkdir(parents=True)
    a = h2 / ".cargo/config.toml"
    a.write_text("[net]\nretry = 2\n")

    def _conc_cargo(p: Path):
        if p.name == "config.toml":
            p.write_text("[net]\nretry = 99\n# USER_CARGO_EDIT\n")

    import argparse as _ap

    with _inproc_env(e2, {"FACTORIO_WB_STATE": str(h2 / ".local/share/factorio-workbench/state")}):
        c = _inst.run_install_with_rollback(
            _ap.Namespace(
                action="install",
                global_cargo_slim=True,
                symlink=False,
                systemd=False,
                harnesses=None,
                dry_run=False,
                check_after=False,
                tx_id="",
                read_only=False,
            ),
            _before_replace_hook=_conc_cargo,
        )
    assert c != 0 and "USER_CARGO_EDIT" in a.read_text()


def test_r45_install_unmanaged_dir_and_systemd_states(tmp_path: Path):
    b = tmp_path
    import sys as _sys

    for e in (str(REPO), str(REPO / "lib")):
        if e not in _sys.path:
            _sys.path.insert(0, e)
    c = b / "h1"
    _fast_no_orca(c)
    i = _ec(c)
    a = c / ".agents/skills/cross-review"
    a.mkdir(parents=True)
    (a / "SKILL.md").write_text("# old\n")
    (a / "custom_user.md").write_text("KEEP_ME\n")
    assert _run_t([str(REPO / "install.sh")], i).returncode != 0
    assert (a / "custom_user.md").read_text() == "KEEP_ME\n"
    j = b / "h2"
    k = _ec(j)
    d = b / "emptyb"
    d.mkdir()
    for f in ("python3", "git", "sh"):
        g = __import__("shutil").which(f)
        if g:
            (d / f).symlink_to(g)
    assert _run_t([str(REPO / "install.sh"), "--systemd"], dict(k, PATH=str(d))).returncode != 0
    h = b / "h3"
    _fast_no_orca(h)
    e3 = _ec(h)
    sc = b / "sc"
    sc.mkdir()
    st = b / "st"
    st.mkdir()
    (st / "vault-backup.timer.state").write_text("enabled-runtime")
    _stub(
        sc / "systemctl",
        f"#!/usr/bin/env python3\nimport pathlib,sys\nst=pathlib.Path({str(st)!r});a=[x for x in sys.argv[1:]if x!='--user'];cmd=a[0]if a else '';rt='--runtime' in a;us=[x for x in a[1:]if not x.startswith('-')]\nif cmd=='is-enabled':\n sf=st/f'{{us[0]}}.state'\n v=sf.read_text().strip()if sf.exists()else 'disabled'\n print(v);sys.exit(0 if v.startswith('enabled')else 1)\nif cmd=='is-active':sys.exit(0 if(st/f'{{us[0]}}.act').exists()else 1)\nif cmd=='enable':\n for u in us:(st/f'{{u}}.state').write_text('enabled-runtime' if rt else 'enabled');('--now' in a)and(st/f'{{u}}.act').write_text('1')\nif cmd=='disable':\n for u in us:(st/f'{{u}}.state').unlink(missing_ok=True)\nif cmd=='stop':\n for u in us:(st/f'{{u}}.act').unlink(missing_ok=True)\nsys.exit(0)\n",
    )
    assert (
        _run_t(
            [str(REPO / "install.sh"), "--systemd", "--check-after"],
            dict(
                e3, PATH=f"{sc}:{e3['PATH']}", WB_SIMULATE_CHECK_FAIL="1", FACTORIO_BIN="/bin/true"
            ),
        ).returncode
        != 0
    )
    assert (st / "vault-backup.timer.state").read_text() == "enabled-runtime"


def test_fast_w2_r45_nested_and_bare_repo_hook_preservation(tmp_path):
    d = tmp_path
    h = d / "h"
    _fast_no_orca(h)
    e = _ec(h)
    c = REAL_GIT
    a = h / "code/projects/org/app"
    b = h / "code/git/srv.git"
    a.parent.mkdir(parents=True)
    b.parent.mkdir(parents=True)
    _g(c, d, e, "init", "-q", "-b", "main", str(a))
    _stub(a / ".git/hooks/push-to-checkout", "#!/bin/sh\nexit 0\n")
    _g(c, d, e, "init", "-q", "--bare", "-b", "main", str(b))
    _stub(b / "hooks/proc-receive", "#!/bin/sh\nexit 0\n")
    _inst_ok(e)
    assert _run_t(
        [c, "-C", str(a), "config", "--local", "--get", "core.hooksPath"], e
    ).stdout.strip() == str((a / ".git/hooks").resolve())
    assert _run_t(
        [c, "--git-dir", str(b), "config", "--local", "--get", "core.hooksPath"], e
    ).stdout.strip() == str((b / "hooks").resolve())


def test_fast_r46_uninstall_skill_symlink_and_missing_repo_skill(tmp_path):
    f = tmp_path
    h = f / "h"
    _fast_no_orca(h)
    e = _ec(h)
    _inst_ok(e)
    d = f / "outside"
    d.mkdir()
    g = d / "SKILL.md"
    g.write_text("OUTSIDE_SAFE\n")
    b = h / ".agents/skills/cross-review"
    (b / "SKILL.md").unlink()
    b.rmdir()
    b.mkdir()
    (b / "sub").symlink_to(d)
    a = h / ".agents/skills/retired-old-skill"
    a.mkdir(parents=True)
    (a / "SKILL.md").write_text("# retired\n")
    (a / "custom.md").write_text("KEEP_RETIRED_CUSTOM\n")
    i = h / ".local/share/factorio-workbench/install-state.json"
    c = json.loads(i.read_text())
    c["skills"].append(str(a))
    c.setdefault("skill_files", {})[str(b)] = {"sub/SKILL.md": "a" * 64}
    c["skill_files"][str(a)] = {
        "SKILL.md": __import__("hashlib").sha256(b"# retired\n").hexdigest()
    }
    i.write_text(json.dumps(c))
    assert _rc0([str(REPO / "install.sh"), "uninstall"], e)
    assert (
        g.read_text() == "OUTSIDE_SAFE\n"
        and (a / "custom.md").read_text() == "KEEP_RETIRED_CUSTOM\n"
        and (not (a / "SKILL.md").exists())
    )


def test_fast_w2_w7_r46_vault_manifest_enforced_and_deep_nested_repo(tmp_path: Path):
    c = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbverify as _wbv

    h = c / "h"
    _fast_no_orca(h)
    e = _ec(h)
    a = REAL_GIT
    b = h / "code/company/product/team/group/service/sub/repo"
    b.parent.mkdir(parents=True)
    _g(a, c, e, "init", "-q", "-b", "main", str(b))
    _stub(b / ".git/hooks/push-to-checkout", "#!/bin/sh\nexit 0\n")
    _inst_ok(e)
    assert _run_t(
        [a, "-C", str(b), "config", "--local", "--get", "core.hooksPath"], e
    ).stdout.strip() == str((b / ".git/hooks").resolve())
    v = h / "vault"
    d = c / "vb.git"
    _init_bare(d, e)
    _g(a, c, e, "init", "-q", "-b", "main", str(v))
    _setup_repo_cfg(v, d, e)
    (v / "Note.md").write_text("# ok\n")
    _gac(v, e, "n", "Note.md")
    ho = _run_t([a, "-C", str(v), "rev-parse", "HEAD"], e).stdout.strip()
    f = {"vault_dir": str(v)}
    assert (
        _wbv.evaluate_workbench_pre_push(
            str(v), f"refs/heads/main {ho} refs/heads/main {'0' * 40}\n".encode(), env=e, cfg=f
        )[0]
        == 0
    )
    (v / "ARCHIVE_MANIFEST.json").write_text(
        json.dumps(
            {
                "files": ["gone.png"],
                "assets": [
                    {"path": "gone.png", "sha256": "b" * 64, "bytes": 10, "executable": False}
                ],
            }
        )
    )
    _gac(v, e, "bad", "ARCHIVE_MANIFEST.json")
    g = _run_t([a, "-C", str(v), "rev-parse", "HEAD"], e).stdout.strip()
    assert (
        _wbv.evaluate_workbench_pre_push(
            str(v), f"refs/heads/main {g} refs/heads/main {ho}\n".encode(), env=e, cfg=f
        )[0]
        != 0
    )


def test_fast_r47_install_modified_skill_preserved_on_install_and_uninstall(tmp_path):
    f = tmp_path
    c = f / "h1"
    _fast_no_orca(c)
    g = _ec(c)
    a = c / ".agents/skills/cross-review"
    a.mkdir(parents=True)
    (a / "SKILL.md").write_text("# Pre-existing custom skill\n")
    assert (
        _run_t([str(REPO / "install.sh")], g).returncode != 0
        and (a / "SKILL.md").read_text() == "# Pre-existing custom skill\n"
    )
    d = f / "h2"
    _fast_no_orca(d)
    e = _ec(d)
    _inst_ok(e)
    b = d / ".agents/skills/cross-review"
    (b / "SKILL.md").write_text("# User customized after install\n")
    assert (
        _run_t([str(REPO / "install.sh")], e).returncode != 0
        and (b / "SKILL.md").read_text() == "# User customized after install\n"
    )
    h = _run_t([str(REPO / "install.sh"), "uninstall"], e)
    assert h.returncode == 0 and (b / "SKILL.md").read_text() == "# User customized after install\n"


def test_fast_r48_legacy_frontmatter_edit_and_lab_skill_ownership(tmp_path):
    tp = tmp_path
    h = tp / "h"
    _fast_no_orca(h)
    e = _ec(h)
    sk = h / ".agents/skills/cross-review"
    sk.mkdir(parents=True)
    b = "---\nname: cross-review\n---\n# User customized legacy skill\n"
    (sk / "SKILL.md").write_text(b)
    c = h / ".local/share/factorio-workbench/install-state.json"
    c.parent.mkdir(parents=True)
    c.write_text(json.dumps({"skills": [str(sk)]}))
    assert (
        _run_t([str(REPO / "install.sh")], e).returncode != 0 and (sk / "SKILL.md").read_text() == b
    )
    h2 = tp / "h2"
    _fast_no_orca(h2)
    e2 = _ec(h2)
    d = h2 / "code/factorio-agent-lab/skills/headless-testing"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: headless-testing\n---\n")
    a = h2 / ".agents/skills/headless-testing"
    a.mkdir(parents=True)
    (a / "SKILL.md").write_text("# User custom headless-testing\n")
    assert (
        _run_t([str(REPO / "install.sh")], e2).returncode == 0
        and not a.is_symlink()
        and (a / "SKILL.md").read_text() == "# User custom headless-testing\n"
    )


def test_r51_repo_migration_wrapped_global_and_ext_local_hooks(tmp_path):
    tp = tmp_path
    import sys as _sys

    for sp in (str(REPO), str(REPO / "lib")):
        if sp not in _sys.path:
            _sys.path.insert(0, sp)
    import install as _inst, wbverify as _wbv

    rg = REAL_GIT
    h = tp / "hm"
    _fast_no_orca(h)
    e = dict(_ec(h), FACTORIO_BIN="/bin/true", WB_SKIP_VAULT_SEED="1")
    ug = tp / "ug"
    ug.mkdir()
    _stub(ug / "pre-push", "#!/bin/sh\necho USER_GLOB_51\n")
    h.mkdir(parents=True, exist_ok=True)
    _g(rg, tp, e, "config", "--file", str(h / ".gitconfig"), "core.hooksPath", str(ug))
    a = tp / "shared_loc"
    a.mkdir()
    _stub(a / "pre-push", "#!/bin/sh\necho SHARED_LOC_51\n")
    r1 = h / "code/r1"
    r1.parent.mkdir(parents=True, exist_ok=True)
    _g(rg, tp, e, "init", "-q", "-b", "main", str(r1))
    _g(rg, r1, e, "config", "--local", "core.hooksPath", str(a))
    b = tp / "unrel_outside"
    _g(rg, tp, e, "init", "-q", "-b", "main", str(b))
    _g(rg, b, e, "config", "--local", "core.hooksPath", str(a))
    d = tp / "sk_u"
    d.mkdir()
    (d / "SKILL.md").write_text("# Custom\n")
    with _inproc_env(e):
        assert _inst.main(["--symlink"]) == 0
    assert (
        _wbv._is_active_managed_pre_push(ug / "pre-push") and (ug / "pre-push.wb-chained").is_file()
    )
    with _inproc_env(e, {"WB_SIMULATE_CHECK_FAIL": "1"}):
        assert _inst.main(["--symlink", "--git-hooks", "repo", "--check-after"]) != 0
    assert (
        _wbv._is_active_managed_pre_push(ug / "pre-push") and (ug / "pre-push.wb-chained").is_file()
    )
    with _inproc_env(e):
        assert _inst.main(["--symlink", "--git-hooks", "repo"]) == 0
    assert (
        not _wbv._is_our_managed_hook(a / "pre-push")
        and "SHARED_LOC_51" in (a / "pre-push").read_text()
    )
    assert _wbv._is_active_managed_pre_push(_wbv.resolve_effective_hooks_dir(r1) / "pre-push")
    c = h / ".agents/skills/cross-review"
    c.unlink()
    c.symlink_to(d)
    with _inproc_env(e):
        assert _inst.main(["--symlink"]) != 0 and os.readlink(c) == str(d)
        assert _inst.main(["uninstall"]) == 0 and c.is_symlink() and os.readlink(c) == str(d)


def test_r52_uninstall_global_crash_and_preserved_to_repo_migration(tmp_path):
    tp = tmp_path
    import sys as _sys

    for sp in (str(REPO), str(REPO / "lib")):
        if sp not in _sys.path:
            _sys.path.insert(0, sp)
    import install as _inst, wbverify as _wbv

    rg = REAL_GIT
    h = tp / "hc52"
    _fast_no_orca(h)
    e = dict(_ec(h), FACTORIO_BIN="/bin/true", WB_SKIP_VAULT_SEED="1")
    ug = tp / "ug52"
    ug.mkdir()
    _stub(ug / "pre-push", "#!/bin/sh\necho USER_GLOB_52 >&2\nexit 1\n")
    h.mkdir(parents=True, exist_ok=True)
    _g(rg, tp, e, "config", "--file", str(h / ".gitconfig"), "core.hooksPath", str(ug))
    c = tp / "b52.git"
    _init_bare(c, e)
    r1 = h / "code/r52"
    r1.parent.mkdir(parents=True, exist_ok=True)
    _g(rg, tp, e, "init", "-q", "-b", "main", str(r1))
    _setup_repo_cfg(r1, c, e)
    (r1 / "f.txt").write_text("1\n")
    _gac(r1, e, "c1", "f.txt")
    _stub(r1 / ".git/hooks/pre-push", "#!/bin/sh\necho PRESERVED_LOCAL_ENFORCED_52 >&2\nexit 1\n")
    with _inproc_env(e):
        assert _inst.main(["--symlink"]) == 0
    assert _rc0(
        [_lbin(h, "wb-git-pre-push"), "install", "--repo", str(r1), "--preserve-local-hooks"], e
    )
    assert (
        _wbv._is_active_managed_pre_push(ug / "pre-push") and (ug / "pre-push.wb-chained").is_file()
    )
    a = (
        f"import os,sys;sys.path.insert(0,{str(REPO)!r});sys.path.insert(0,{str(REPO / 'lib')!r});import install,wbverify;orig=wbverify.uninstall_pre_push_hook_at\n"
        "def _cr(*a,**kw):\n r=orig(*a,**kw)\n if str(a[0]).endswith('ug52'): os._exit(96)\n return r\n"
        "wbverify.uninstall_pre_push_hook_at=_cr\n"
        "install.main(['--symlink','--git-hooks','repo'])\n"
    )
    d = _run_c(["python3", "-c", a], e)
    assert d.returncode == 96
    assert not _wbv._is_our_managed_hook(ug / "pre-push")
    with _inproc_env(e):
        assert _inst.main(["check"]) != 0
    assert (
        _wbv._is_active_managed_pre_push(ug / "pre-push")
        and (ug / "pre-push.wb-chained").is_file()
        and "USER_GLOB_52" in (ug / "pre-push.wb-chained").read_text()
    )
    with _inproc_env(e):
        assert _inst.main(["--symlink", "--git-hooks", "repo"]) == 0
    assert (
        not _wbv._is_our_managed_hook(ug / "pre-push")
        and "USER_GLOB_52" in (ug / "pre-push").read_text()
    )
    b = _run_t([rg, "-C", str(r1), "push", "origin", "main"], dict(e, REVIEW_SKIP="t52"))
    assert b.returncode != 0 and "PRESERVED_LOCAL_ENFORCED_52" in b.stderr
    with _inproc_env(e):
        assert _inst.main(["uninstall"]) == 0
    assert (
        not _wbv._is_our_managed_hook(r1 / ".git/hooks/pre-push")
        and "PRESERVED_LOCAL_ENFORCED_52" in (r1 / ".git/hooks/pre-push").read_text()
    )


def test_r53_repo_scope_documents_vault_and_python_chained_file(tmp_path):
    tp = tmp_path
    import sys as _sys, time as _tm

    for sp in (str(REPO), str(REPO / "lib")):
        if sp not in _sys.path:
            _sys.path.insert(0, sp)
    import install as _inst, wbverify as _wbv

    rg = REAL_GIT
    h = tp / "h53"
    _fast_no_orca(h)
    e = dict(_ec(h), FACTORIO_BIN="/bin/true")
    docs_r = h / "Documents/personal-notes"
    bare_r = h / "code/mirror.git"
    app_r = h / "code/org/sub/app"
    v_r = h / "vault"
    v_bare = tp / "vbare53.git"
    app_bare = tp / "abare53.git"
    _init_bare(v_bare, e)
    _init_bare(app_bare, e)
    _init_bare(bare_r, e)
    _g(rg, tp, e, "init", "-q", "-b", "main", str(docs_r))
    _stub(docs_r / ".git/hooks/pre-push", "#!/bin/sh\necho DOCS_UNTOUCHED\n")
    _g(rg, tp, e, "init", "-q", "-b", "main", str(app_r))
    _setup_repo_cfg(app_r, app_bare, e)
    (app_r / "x.rs").write_text("1\n")
    _gac(app_r, e, "c1", "x.rs")
    (app_r / ".git/hooks/config.json").write_text('{"ok": 54}\n')
    py_stamp = tp / "py_chained_mp.ok"
    _stub(
        app_r / ".git/hooks/pre-push",
        f'#!/usr/bin/env python3\nimport json, multiprocessing as mp, os, pathlib, sys\ndef _w(x): return x + 1\nif __name__ == "__main__":\n hp = pathlib.Path(__file__)\n assert hp.name == "pre-push" and os.path.basename(sys.argv[0]) == "pre-push"\n assert json.loads((hp.parent / "config.json").read_text())["ok"] == 54\n ctx = mp.get_context("spawn")\n with ctx.Pool(1) as pool:\n  assert pool.map(_w, [41]) == [42]\n pathlib.Path({str(py_stamp)!r}).write_text("ok")\n',
    )
    assert _rc0(
        [
            str(REPO / "bin/wb-git-pre-push"),
            "install",
            "--repo",
            str(app_r),
            "--preserve-local-hooks",
        ],
        e,
    )
    v_r.mkdir(parents=True, exist_ok=True)
    _g(rg, tp, e, "init", "-q", "-b", "main", str(v_r))
    _setup_repo_cfg(v_r, v_bare, e)
    with _inproc_env(e):
        assert _inst.main(["--symlink", "--git-hooks", "repo"]) == 0
    assert (
        not _wbv._is_our_managed_hook(docs_r / ".git/hooks/pre-push")
        and _run_t(
            [rg, "-C", str(docs_r), "config", "--local", "--get", "core.hooksPath"], e
        ).returncode
        != 0
    )
    assert not (bare_r / "wb-hooks").exists()
    assert (
        _rc0([rg, "-C", str(app_r), "push", "origin", "main"], dict(e, REVIEW_SKIP="t53"))
        and py_stamp.is_file()
    )
    (v_r / "Note.md").write_text("# Clean note\n")
    _gac(v_r, e, "vn1", "-A")
    assert _rc0([rg, "-C", str(v_r), "push", "origin", "main"], e)
    (v_r / "SHA256SUMS").write_text("0" * 64 + "  missing_vault_asset.bin\n")
    _gac(v_r, e, "vn2", "SHA256SUMS")
    assert _run_t([rg, "-C", str(v_r), "push", "origin", "main"], e).returncode != 0
    wbs_bin = _lbin(h, "wb-status")
    _run_t([wbs_bin], e)
    samples = []
    for _ in range(5):
        t0 = _tm.perf_counter()
        rw = _run_t([wbs_bin], e)
        samples.append((_tm.perf_counter() - t0) * 1000.0)
        assert rw.returncode == 0
    samples.sort()
    lim = 600.0 if os.environ.get("WB_CI_RELAXED_PERF") == "1" else 150.0
    assert samples[2] <= lim
    reg_f = h / ".local/share/factorio-workbench/state" / "git-hooks/repo-installs.json"
    if reg_f.exists():
        reg_f.unlink()
    with _inproc_env(e):
        assert _inst.main(["uninstall"]) == 0
    assert (
        not _wbv._is_our_managed_hook(app_r / ".git/hooks/pre-push")
        and _run_t(
            [rg, "-C", str(app_r), "config", "--local", "--get", "core.hooksPath"], e
        ).returncode
        != 0
    )
    assert (
        not (v_r / ".git/wb-hooks").exists()
        and _run_t(
            [rg, "-C", str(v_r), "config", "--local", "--get", "core.hooksPath"], e
        ).returncode
        != 0
    )
