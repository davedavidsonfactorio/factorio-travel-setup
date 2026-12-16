"""End-to-end tests for factorio-travel-setup in isolated temp HOME directories."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

NL = chr(10)
EM_DASH = chr(0x2014)
REPO = Path(__file__).resolve().parent.parent


def _env(tmp_path: Path, extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["PATH"] = f"{tmp_path / '.local' / 'bin'}:{env.get('PATH', '')}"
    for k in (
        "FACTORIO_WB_CONFIG", "FACTORIO_WB_STATE", "FACTORIO_WB_MEMORY_DIR",
        "GEMINI_CLI", "GEMINI_CLI_HOME", "VAULT_DIR",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "GEMINI_CLI_DISABLE_AUTO_MEMORY",
        "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
    ):
        env.pop(k, None)
    if extra:
        env.update(extra)
    return env


def _load_script(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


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
        assert not ln.strip().endswith("apt-get install -y -qq"), f"empty apt-get install line: {ln}"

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
        if p.suffix == ".py" or (p.parent.name in ("bin", "hooks") and p.read_bytes().startswith(b"#!/usr/bin/env python3")):
            py_compile.compile(str(p), doraise=True)


def test_install_check_uninstall_preserves_user_config_and_upgrades_hooks(tmp_path: Path):
    env = _env(tmp_path)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "CLAUDE.md").write_text("# My personal notes" + NL, encoding="utf-8")
    hooks_dir = tmp_path / ".local" / "share" / "factorio-workbench" / "hooks"
    # Simulate a legacy install with .py hook entries alongside user's own hook
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({
            "customKey": True,
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Edit", "hooks": [{"type": "command", "command": "echo hi"}]},
                    {"matcher": "Bash", "hooks": [{"type": "command", "command": str(hooks_dir / "review-gate.py")}]},
                ]
            },
        }),
        encoding="utf-8",
    )
    iso_gemini = tmp_path / "iso-gemini"
    (iso_gemini / ".gemini").mkdir(parents=True)
    (iso_gemini / ".gemini" / "GEMINI.md").write_text("# Gemini user notes" + NL, encoding="utf-8")
    env["GEMINI_CLI_HOME"] = str(iso_gemini)

    r = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr

    assert (tmp_path / ".local" / "bin" / "cross-review").is_file()
    assert (tmp_path / ".local" / "bin" / "vault-log").is_file()
    assert (tmp_path / ".local" / "bin" / "vault-sync").is_file()
    assert (tmp_path / ".local" / "bin" / "wb-status").is_file()
    assert (tmp_path / ".local" / "bin" / "orca-install-ubuntu").is_file()
    assert (tmp_path / ".local" / "bin" / "wt").is_file()
    assert (tmp_path / ".claude" / "skills" / "factorio-2-1-dev" / "SKILL.md").is_file()
    assert (tmp_path / ".claude" / "skills" / "voice-refresh" / "SKILL.md").is_file()
    assert (tmp_path / ".agents" / "skills" / "cross-review" / "SKILL.md").is_file()
    assert (tmp_path / ".agents" / "skills" / "voice-refresh" / "SKILL.md").is_file()
    # Isolated gemini_home gets skills in <gemini_home>/.gemini/skills too
    assert (iso_gemini / ".gemini" / "skills" / "factorio-2-1-dev" / "SKILL.md").is_file()
    assert (iso_gemini / ".gemini" / "skills" / "voice-refresh" / "SKILL.md").is_file()
    assert (tmp_path / "vault" / "Open Threads.md").is_file()
    assert (tmp_path / "vault" / "Projects" / "Voice Profile.md").is_file()

    # Legacy .py hook replaced with fast-path .sh wrapper
    s_inst = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    pre_cmds = [h["command"] for g in s_inst["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert str(hooks_dir / "review-gate.sh") in pre_cmds
    assert str(hooks_dir / "review-gate.py") not in pre_cmds
    assert str(hooks_dir / "wait-guard.sh") in pre_cmds
    assert str(hooks_dir / "helper-hint.sh") in pre_cmds

    rc = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc.returncode == 0, rc.stdout + rc.stderr
    assert "[OK  ] cross-review" in rc.stdout

    ru = subprocess.run([str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True)
    assert ru.returncode == 0, ru.stdout + ru.stderr
    assert not (tmp_path / ".local" / "bin" / "cross-review").exists()
    assert not (iso_gemini / ".gemini" / "skills" / "factorio-2-1-dev").exists()
    assert not (iso_gemini / ".gemini" / "skills" / "voice-refresh").exists()
    assert (tmp_path / "vault" / "Projects" / "Voice Profile.md").is_file()
    assert (tmp_path / ".claude" / "CLAUDE.md").read_text(encoding="utf-8").strip() == "# My personal notes"
    assert (iso_gemini / ".gemini" / "GEMINI.md").read_text(encoding="utf-8").strip() == "# Gemini user notes"
    s = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert s["customKey"] is True
    assert len(s["hooks"]["PreToolUse"]) == 1
    assert (tmp_path / "vault" / "Open Threads.md").is_file()


def test_vault_log_recall_and_offline_sync(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)

    vault = tmp_path / "vault"
    bare = tmp_path / "vault-remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "-C", str(vault), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(vault), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(vault), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(vault), "commit", "-q", "-m", "seed"], check=True)
    subprocess.run(["git", "-C", str(vault), "push", "-q", "-u", "origin", "main"], check=True)

    proj = vault / "Projects" / "First Bloom.md"
    proj.write_text(
        NL.join([
            "# First Bloom",
            "",
            "**Status (2026-12-10):** Act 1 spike green.",
            "",
            "## Next session (start here) (2026-12-10)",
            "",
            "- Build reef growth tests",
            "",
        ]),
        encoding="utf-8",
    )
    (vault / "Open Threads.md").write_text(
        NL.join([
            "# Open Threads",
            "",
            "## factorio",
            "- [ ] Calibrate First Bloom shadow alpha ([[2026-12-15]])",
            "",
        ]),
        encoding="utf-8",
    )

    bad = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "vault-log"), "First Bloom", "factorio"],
        input=f"- bad {EM_DASH} dash" + NL, env=env, capture_output=True, text=True,
    )
    assert bad.returncode == 2

    ok = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "vault-log"), "First Bloom", "factorio [[First Bloom]]"],
        input="- Added reef growth unit test" + NL, env=env, capture_output=True, text=True,
    )
    assert ok.returncode == 0, ok.stderr

    rec = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "vault-recall"), "First Bloom"],
        env=env, capture_output=True, text=True,
    )
    assert rec.returncode == 0, rec.stderr
    assert "Act 1 spike green" in rec.stdout
    assert "Added reef growth unit test" in rec.stdout
    assert "Calibrate First Bloom shadow alpha" in rec.stdout

    # Offline commit (--no-push), then later sync pushes even though working tree is now clean
    vs = str(tmp_path / ".local" / "bin" / "vault-sync")
    r_off = subprocess.run([vs, "--no-push"], env=env, capture_output=True, text=True)
    assert r_off.returncode == 0, r_off.stderr
    assert "committed" in r_off.stdout

    r_on = subprocess.run([vs], env=env, capture_output=True, text=True)
    assert r_on.returncode == 0, r_on.stderr
    assert "pushed" in r_on.stdout

    # Remote now has the commit
    rem_log = subprocess.run(["git", "-C", str(bare), "log", "--oneline"], capture_output=True, text=True)
    assert "vault backup" in rem_log.stdout


def test_memory_inject_claude_and_gemini(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    env["FACTORIO_WB_MEMORY_DIR"] = str(mem_dir)
    hook = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "memory-inject.py")

    # Empty memory dir should fast-exit without creating sqlite cache
    p0 = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s0", "prompt": "configure blender gpu"})
    r0 = subprocess.run([hook], input=p0, env=env, capture_output=True, text=True)
    assert r0.returncode == 0 and r0.stdout == ""
    assert not (tmp_path / ".local" / "share" / "factorio-workbench" / "state" / "memory-inject" / "fts-cache.sqlite").exists()

    (mem_dir / "feedback_blender_gpu.md").write_text(
        NL.join([
            "---",
            "name: Blender GPU fallback",
            "description: Never hardcode METAL on Ubuntu",
            "type: feedback",
            "metadata:",
            r'  triggers: "blender\s+-b"',
            "---",
            "Use OPTIX/CUDA/HIP with CPU fallback on Ubuntu.",
            "",
        ]),
        encoding="utf-8",
    )

    p1 = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "configure blender gpu cycles on ubuntu"})
    r1 = subprocess.run([hook], input=p1, env=env, capture_output=True, text=True)
    assert r1.returncode == 0
    out1 = json.loads(r1.stdout)
    assert "OPTIX/CUDA/HIP" in out1["hookSpecificOutput"]["additionalContext"]

    r2 = subprocess.run([hook], input=p1, env=env, capture_output=True, text=True)
    assert r2.stdout == ""

    g_env = dict(env, WB_HOOK_ADAPTER="gemini")
    p3 = json.dumps({
        "hook_event_name": "AfterTool",
        "session_id": "s2",
        "tool_name": "run_shell_command",
        "tool_input": {"command": "blender -b -P sprite.py"},
    })
    r3 = subprocess.run([hook], input=p3, env=g_env, capture_output=True, text=True)
    assert r3.returncode == 0
    assert "OPTIX/CUDA/HIP" in json.loads(r3.stdout)["hookSpecificOutput"]["additionalContext"]


def test_wait_guard_heredocs_and_fastpath_wrappers(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    hooks = tmp_path / ".local" / "share" / "factorio-workbench" / "hooks"
    wg = str(hooks / "wait-guard.sh")
    hh = str(hooks / "helper-hint.sh")

    # Fast-path bypass on plain command
    fast = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}}),
        env=env, capture_output=True, text=True,
    )
    assert fast.returncode == 0 and fast.stdout == ""

    # Blocks foreground sleep >= 20s
    r = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "sleep 30"}}),
        env=env, capture_output=True, text=True,
    )
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Allows sleep/while inside data-only heredoc (writing a script file, even with .sh/.lua extension)
    heredoc_cmd = "cat <<'EOF' > script.sh" + NL + "while true; do sleep 30; done" + NL + "EOF"
    hd = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": heredoc_cmd}}),
        env=env, capture_output=True, text=True,
    )
    assert hd.returncode == 0 and hd.stdout == ""

    # Still DENIES executed heredocs (`bash <<EOF`, `ssh host <<EOF`, and `cat <<EOF | sh`)
    for exec_cmd in (
        "bash <<'EOF'" + NL + "while true; do sleep 30; done" + NL + "EOF",
        "ssh box <<'EOF'" + NL + "while true; do sleep 30; done" + NL + "EOF",
        "cat <<'EOF' | sh" + NL + "while true; do sleep 30; done" + NL + "EOF",
        "tee >(bash) <<'EOF'" + NL + "while true; do sleep 30; done" + NL + "EOF",
        "cat > >(sh) <<'EOF'" + NL + "while true; do sleep 30; done" + NL + "EOF",
    ):
        hx = subprocess.run(
            [wg],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": exec_cmd}}),
            env=env, capture_output=True, text=True,
        )
        assert json.loads(hx.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", exec_cmd

    # Allows `while read` over finite input
    wread = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "while IFS= read -r line; do echo $line; done < file.txt"}}),
        env=env, capture_output=True, text=True,
    )
    assert wread.returncode == 0 and wread.stdout == ""

    # Gemini exit 2 block
    rg = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "run_shell_command", "tool_input": {"command": "while true; do sleep 2; done"}}),
        env=dict(env, WB_HOOK_ADAPTER="gemini"), capture_output=True, text=True,
    )
    assert rg.returncode == 2
    assert "wait-for" in rg.stderr

    # Helper hint fast-path + expanded factorio flags
    h1 = subprocess.run(
        [hh],
        input=json.dumps({"session_id": "hs1", "tool_name": "Bash", "tool_input": {"command": "factorio --scenario2map mod/s1"}}),
        env=env, capture_output=True, text=True,
    )
    assert "factorio-run" in json.loads(h1.stdout)["hookSpecificOutput"]["additionalContext"]
    h2 = subprocess.run(
        [hh],
        input=json.dumps({"session_id": "hs2", "tool_name": "Bash", "tool_input": {"command": "factorio-run factorio --test-scenario mod/s1"}}),
        env=env, capture_output=True, text=True,
    )
    assert h2.stdout == ""


def test_cross_review_routing_secrets_auto_diff_and_gate(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    cr = str(tmp_path / ".local" / "bin" / "cross-review")
    rg = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "review-gate.sh")

    sample = tmp_path / "design.md"
    sample.write_text("# Design" + NL + "Build headless runner." + NL, encoding="utf-8")

    # Fast-path allows plain git command
    plain = subprocess.run(
        [rg],
        input=json.dumps({"session_id": "rev1", "tool_name": "Bash", "tool_input": {"command": "git status"}}),
        env=env, capture_output=True, text=True,
    )
    assert plain.returncode == 0 and plain.stdout == ""

    # Blocks gh pr create (including unicode-escaped payload)
    blocked = subprocess.run(
        [rg],
        input=json.dumps({"session_id": "rev1", "tool_name": "Bash", "tool_input": {"command": "gh pr create --title test"}}),
        env=env, capture_output=True, text=True,
    )
    assert json.loads(blocked.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    escaped_payload = r'{"session_id":"rev1","tool_name":"Bash","tool_input":{"command":"\u0067h pr create --title x"}}'
    assert "\\u0067" in escaped_payload
    blocked_esc = subprocess.run([rg], input=escaped_payload, env=env, capture_output=True, text=True)
    assert json.loads(blocked_esc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    skipped = subprocess.run(
        [rg],
        input=json.dumps({"session_id": "rev1", "tool_name": "Bash", "tool_input": {"command": 'REVIEW_SKIP="one-line fix" gh pr create --title test'}}),
        env=env, capture_output=True, text=True,
    )
    assert skipped.stdout == ""

    sec = tmp_path / "bad.txt"
    sec.write_text("token = ghp_" + "A" * 30 + NL, encoding="utf-8")
    rsec = subprocess.run([cr, "--kind", "doc", "--goal", "x", "--file", str(sec), "--dry-run"], env=env, capture_output=True, text=True)
    assert rsec.returncode == 3

    # Test --diff auto + Factorio binary exclusion
    repo = tmp_path / "code" / "mod"
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "control.lua").write_text("local x = 1" + NL, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    (repo / "control.lua").write_text("local x = 2" + NL, encoding="utf-8")
    (repo / "sprite.blend").write_bytes(b"BLENDER_BINARY_DATA")
    rd_auto = subprocess.run(
        [cr, "--kind", "code", "--goal", "test auto", "--repo", str(repo), "--diff", "auto", "--dry-run"],
        env=env, capture_output=True, text=True,
    )
    assert rd_auto.returncode == 0, rd_auto.stderr
    assert "reviewer=gemini" in rd_auto.stdout

    # Test CLAUDECODE stripping in reviewer_command
    cr_mod = _load_script("cross_review_mod", REPO / "bin" / "cross-review")
    stub_g = tmp_path / ".local" / "bin" / "gemini"
    stub_g.write_text("#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'Verdict: OK'" + NL, encoding="utf-8")
    stub_g.chmod(stub_g.stat().st_mode | stat.S_IXUSR)
    stub_c = tmp_path / ".local" / "bin" / "claude"
    stub_c.write_text("#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'Verdict: OK'" + NL, encoding="utf-8")
    stub_c.chmod(stub_c.stat().st_mode | stat.S_IXUSR)

    os.environ["CLAUDECODE"] = "1"
    try:
        old_path = os.environ["PATH"]
        os.environ["PATH"] = env["PATH"]
        try:
            cmd_c, env_c = cr_mod.reviewer_command("claude", None)
            assert "CLAUDECODE" not in env_c
            assert "--disable-slash-commands" in cmd_c
            assert "--strict-mcp-config" in cmd_c
            assert cmd_c[cmd_c.index("--setting-sources") + 1] == ""
            cmd_g, _ = cr_mod.reviewer_command("gemini", None)
            assert cmd_g[cmd_g.index("--approval-mode") + 1] == "plan"
            assert cmd_g[cmd_g.index("-e") + 1] == "none" and "--skip-trust" in cmd_g
        finally:
            os.environ["PATH"] = old_path
    finally:
        os.environ.pop("CLAUDECODE", None)

    rrun = subprocess.run(
        [cr, "--kind", "plan", "--goal", "check", "--file", str(sample)],
        env=dict(env, CLAUDE_SESSION_ID="rev1"), capture_output=True, text=True,
    )
    assert rrun.returncode == 0, rrun.stderr
    assert "Verdict: OK" in rrun.stdout
    last_md = tmp_path / ".local" / "share" / "factorio-workbench" / "state" / "cross-review" / "last-review.md"
    assert last_md.is_file() and "Verdict: OK" in last_md.read_text(encoding="utf-8")

    unblocked = subprocess.run(
        [rg],
        input=json.dumps({"session_id": "rev1", "tool_name": "Bash", "tool_input": {"command": "gh pr create --title test"}}),
        env=env, capture_output=True, text=True,
    )
    assert unblocked.stdout == ""


def test_factorio_run_lua_check_traceback_and_timeout(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    frun = tmp_path / ".local" / "bin" / "factorio-run"

    mod_dir = tmp_path / "my-mod"
    mod_dir.mkdir()
    (mod_dir / "control.lua").write_text(
        NL.join([
            "-- comment mentioning global.foo and os.time should be ignored",
            "--[[ multiline comment with os.time() and io.open() ]]",
            "local msg = \"string mentioning os.time() and \\\"escaped\\\" -- global.bar\"",
            "local long_str = [[os.clock() inside long string]]",
            "local function on_tick()",
            "  global.count = (global.count or 0) + 1",
            "  local r = math.random()",
            "  return r",
            "end",
            "",
        ]),
        encoding="utf-8",
    )
    r_chk = subprocess.run([str(frun), "lua-check", str(mod_dir)], env=env, capture_output=True, text=True)
    assert r_chk.returncode == 0, r_chk.stdout + r_chk.stderr
    assert "2.x-storage" in r_chk.stdout
    assert "sandbox" not in r_chk.stdout
    assert "comment mentioning" not in r_chk.stdout

    # Bare `global` (1.x init idiom, pairs(global)) is flagged; fields and table keys are not
    fr_chk = _load_script("factorio_run_chk", REPO / "bin" / "factorio-run")
    for code in ("global = global or {}", "if not global then", "for k, v in pairs(global) do", "local g = global"):
        assert fr_chk._uses_global(code), code
    for code in ("local t = { global = true }", "x.global = 1", "obj:global()", "local globals = 1", "t = {a=1, global = 2}"):
        assert not fr_chk._uses_global(code), code

    # Sandbox-forbidden os.time / math.randomseed must fail with exit 1
    (mod_dir / "bad.lua").write_text("local t = os.time()" + NL + "math.randomseed(1)" + NL, encoding="utf-8")
    r_bad = subprocess.run([str(frun), "lua-check", str(mod_dir / "bad.lua")], env=env, capture_output=True, text=True)
    assert r_bad.returncode == 1
    assert "ERROR [sandbox]" in r_bad.stdout

    # Test filter_lines preserves Lua stack tracebacks after Error line
    fr_mod = _load_script("factorio_run_mod", REPO / "bin" / "factorio-run")
    sample_log = [
        "   0.123 Info ModManager.cpp:100: Loading mod foo",
        "   1.234 Error MainLoop.cpp:1429: Exception at tick 12: The mod First Bloom caused a non-recoverable error.",
        "Error while running event first-bloom::on_tick (ID 0)",
        "__first-bloom__/control.lua:42: attempt to index field 'reef' (a nil value)",
        "stack traceback:",
        "    __first-bloom__/control.lua:42: in function 'tick_reef'",
        "    __first-bloom__/control.lua:88: in function <__first-bloom__/control.lua:80>",
        "   1.500 Info ServerMultiplayerManager.cpp:900: Goodbye",
    ]
    kept = fr_mod.filter_lines(sample_log, fr_mod.KEEP_FACTORIO, fr_mod.ERROR_START_FACTORIO, is_factorio=True)
    joined = NL.join(kept)
    assert "__first-bloom__/control.lua:42" in joined
    assert "tick_reef" in joined
    assert "Loading mod foo" not in joined
    assert "Goodbye" not in joined

    # Test timeout kills hung process cleanly
    fake_fac = tmp_path / ".local" / "bin" / "factorio"
    fake_fac.write_text("#!/bin/sh" + NL + "sleep 30" + NL, encoding="utf-8")
    fake_fac.chmod(fake_fac.stat().st_mode | stat.S_IXUSR)
    rt = subprocess.run(
        [str(frun), "factorio", "--timeout", "1"],
        env=dict(env, FACTORIO_BIN=str(fake_fac)),
        capture_output=True, text=True,
    )
    assert rt.returncode == 124
    assert "timeout=true" in rt.stdout


def test_wt_worktree_lifecycle_and_wb_status(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    wt = str(tmp_path / ".local" / "bin" / "wt")

    repo = tmp_path / "code" / "demo-mod"
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "README.md").write_text("hi" + NL, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    c = subprocess.run([wt, "create", str(repo), "add-forge"], env=env, capture_output=True, text=True)
    assert c.returncode == 0, c.stderr
    wt_dir = Path(c.stdout.strip())
    assert wt_dir.is_dir()

    p = subprocess.run([wt, "path", "add-forge"], env=env, capture_output=True, text=True)
    assert p.stdout.strip() == str(wt_dir)

    (wt_dir / "dirty.txt").write_text("wip" + NL, encoding="utf-8")
    subprocess.run([wt, "set", "add-forge", "--comment", "tests green"], env=env, check=True, capture_output=True)
    ls = subprocess.run([wt, "list"], env=env, capture_output=True, text=True)
    assert "tests green" in ls.stdout and "1 dirty" in ls.stdout

    # wb-status runs cleanly and shows worktree + vault
    st = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert st.returncode == 0, st.stderr
    assert "add-forge" in st.stdout
    assert "## Vault" in st.stdout

    rm = subprocess.run([wt, "rm", "add-forge", "--force", "-d"], env=env, capture_output=True, text=True)
    assert rm.returncode == 0, rm.stderr
    assert not wt_dir.exists()


def test_daily_log_stop_hook(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    hook = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "daily-log-stop.sh")

    t_triv = tmp_path / "triv.jsonl"
    t_triv.write_text(json.dumps({"message": {"content": [{"type": "tool_use", "name": "Read", "input": {}}]}}) + NL)
    r0 = subprocess.run(
        [hook],
        input=json.dumps({"session_id": "d1", "transcript_path": str(t_triv)}),
        env=env, capture_output=True, text=True,
    )
    assert r0.returncode == 0 and r0.stdout == ""

    t_real = tmp_path / "real.jsonl"
    t_real.write_text(json.dumps({"message": {"content": [{"type": "tool_use", "name": "Edit", "input": {}}]}}) + NL)
    r1 = subprocess.run(
        [hook],
        input=json.dumps({"session_id": "d1", "transcript_path": str(t_real)}),
        env=env, capture_output=True, text=True,
    )
    assert json.loads(r1.stdout)["decision"] == "block"
    r2 = subprocess.run(
        [hook],
        input=json.dumps({"session_id": "d1", "transcript_path": str(t_real)}),
        env=env, capture_output=True, text=True,
    )
    assert r2.stdout == ""


def test_blender_gpu_backend_order():
    sys.path.insert(0, str(REPO / "lib"))
    import blender_gpu

    assert blender_gpu.preferred_backends("Linux")[:2] == ("OPTIX", "CUDA")
    assert blender_gpu.preferred_backends("Darwin") == ("METAL",)
    assert (REPO / "bin" / "blender-gpu-check").is_file()


def test_lab_skills_and_shim(tmp_path: Path):
    lab = tmp_path / "code" / "factorio-agent-lab"
    (lab / "skills" / "headless-testing").mkdir(parents=True)
    (lab / "skills" / "headless-testing" / "SKILL.md").write_text("---\nname: headless-testing\n---\n", encoding="utf-8")
    (lab / "skills" / "factorio-2-1-dev").mkdir(parents=True)  # name clash: travel skill wins
    (lab / "skills" / "factorio-2-1-dev" / "SKILL.md").write_text("lab copy", encoding="utf-8")
    (lab / "workbench").mkdir()
    (lab / "workbench" / "lab.py").write_text("import sys; print('LAB', sys.argv[1:])", encoding="utf-8")
    env = _env(tmp_path)

    r = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    for root in (".claude", ".agents"):
        linked = tmp_path / root / "skills" / "headless-testing"
        assert linked.is_symlink() and (linked / "SKILL.md").is_file()
        assert "lab copy" not in (tmp_path / root / "skills" / "factorio-2-1-dev" / "SKILL.md").read_text(encoding="utf-8")

    out = subprocess.run([str(tmp_path / ".local" / "bin" / "lab"), "test", "--all"], env=env, capture_output=True, text=True)
    assert out.returncode == 0 and "LAB ['test', '--all']" in out.stdout, out.stdout + out.stderr

    rc = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert "[OK  ] factorio-agent-lab" in rc.stdout, rc.stdout

    ru = subprocess.run([str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True)
    assert ru.returncode == 0
    assert not (tmp_path / ".claude" / "skills" / "headless-testing").exists()
    assert (lab / "skills" / "headless-testing" / "SKILL.md").is_file(), "uninstall must not touch the lab checkout"


def test_bootstrap_apt_line_continues():
    text = (REPO / "bootstrap-ubuntu.sh").read_text(encoding="utf-8")
    assert "BASE_PKGS=(" in text and '"${APT[@]}" install -y -qq "${BASE_PKGS[@]}"' in text
    # Every apt-get call waits for the dpkg lock (unattended-upgrades on a fresh install)
    assert "DPkg::Lock::Timeout" in text
    for line in text.splitlines():
        if "apt-get" in line and not line.lstrip().startswith(("#", "echo")):
            assert "DPkg::Lock::Timeout" in line, line
    assert "factorio-agent-lab.git" in text


def test_factorio_run_split_timeout_and_cross_review_gemini_fallback(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)

    fr_mod = _load_script("factorio_run_mod2", REPO / "bin" / "factorio-run")
    t1, rest1 = fr_mod._split_timeout(["-b", "-P", "sprite.py", "--", "--timeout", "10"], default_timeout=0)
    assert t1 == 0 and rest1 == ["-b", "-P", "sprite.py", "--", "--timeout", "10"]
    t2, rest2 = fr_mod._split_timeout(["--timeout", "60", "-b", "-P", "sprite.py", "--", "--timeout", "10"], default_timeout=0)
    assert t2 == 60 and rest2 == ["-b", "-P", "sprite.py", "--", "--timeout", "10"]

    # Stub gemini that rejects --approval-mode (old CLI): cross-review must refuse, never rerun without it.
    marker = tmp_path / "gemini-ran-unsandboxed"
    stub_g = tmp_path / ".local" / "bin" / "gemini"
    stub_g.write_text(
        NL.join([
            "#!/bin/sh",
            "case \"$*\" in",
            "  *--approval-mode*) echo \"Invalid values: approval-mode\" >&2; exit 1 ;;",
            "esac",
            f"touch {marker}",
            "cat >/dev/null",
            "echo \"Verdict: OK\"",
            "",
        ]),
        encoding="utf-8",
    )
    stub_g.chmod(stub_g.stat().st_mode | stat.S_IXUSR)
    sample = tmp_path / "doc.md"
    sample.write_text("# Doc" + NL + "Hello" + NL, encoding="utf-8")
    r = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "cross-review"), "--kind", "doc", "--goal", "test", "--file", str(sample)],
        env=env, capture_output=True, text=True,
    )
    assert r.returncode == 4, r.stderr
    assert "rejected a sandbox flag" in r.stderr
    assert not marker.exists()


def test_vault_sync_sets_upstream_on_first_push(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    vault = tmp_path / "vault"
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "-C", str(vault), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(vault), "remote", "add", "origin", str(bare)], check=True)
    r = subprocess.run([str(tmp_path / ".local" / "bin" / "vault-sync")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "pushed" in r.stdout
    up = subprocess.run(["git", "-C", str(vault), "rev-parse", "--abbrev-ref", "@{u}"], capture_output=True, text=True)
    assert up.returncode == 0 and up.stdout.strip() == "origin/main"


def test_blender_gpu_explicit_cpu_and_glass_safe_bounces(monkeypatch):
    from types import SimpleNamespace

    sys.path.insert(0, str(REPO / "lib"))
    import blender_gpu

    dev_gpu = SimpleNamespace(type="OPTIX", name="RTX", use=False)
    dev_cpu = SimpleNamespace(type="CPU", name="CPU", use=True)
    prefs = SimpleNamespace(compute_device_type="", devices=[dev_gpu, dev_cpu], get_devices=lambda: None)
    fake_bpy = SimpleNamespace(
        context=SimpleNamespace(preferences=SimpleNamespace(addons={"cycles": SimpleNamespace(preferences=prefs)}))
    )
    monkeypatch.setitem(sys.modules, "bpy", fake_bpy)

    def make_scene():
        return SimpleNamespace(
            render=SimpleNamespace(engine="", film_transparent=False, use_persistent_data=False),
            cycles=SimpleNamespace(
                samples=0, use_adaptive_sampling=False, adaptive_threshold=0.0,
                use_denoising=False, denoising_input_passes="", device="", denoiser="",
                max_bounces=12, diffuse_bounces=4, glossy_bounces=4,
                transmission_bounces=12, transparent_max_bounces=8, volume_bounces=0,
            ),
        )

    sc_cpu = make_scene()
    assert blender_gpu.configure_cycles(sc_cpu, prefer=(), sprite_bounces=True) == "CPU"
    assert sc_cpu.cycles.device == "CPU" and dev_gpu.use is False
    assert sc_cpu.cycles.max_bounces == 8 and sc_cpu.cycles.transmission_bounces == 8
    assert sc_cpu.cycles.diffuse_bounces == 2 and sc_cpu.cycles.glossy_bounces == 2

    sc_gpu = make_scene()
    assert blender_gpu.configure_cycles(sc_gpu, prefer=("OPTIX",), sprite_bounces=True) == "OPTIX"
    assert sc_gpu.cycles.device == "GPU" and dev_gpu.use is True and dev_cpu.use is False


def test_factorio_run_read_data_resolves_headless_tarball(tmp_path: Path):
    fr_mod = _load_script("factorio_run_rd", REPO / "bin" / "factorio-run")
    root = tmp_path / "opt" / "factorio"
    exe = root / "bin" / "x64" / "factorio"
    data = root / "data"
    exe.parent.mkdir(parents=True)
    data.mkdir(parents=True)
    exe.write_text("#!/bin/sh" + chr(10), encoding="utf-8")
    # Empty unrelated data/ dir must NOT be mistaken for Factorio's read-data
    assert fr_mod._factorio_read_data(str(exe)) == "__PATH__system-read-data__"
    (data / "base").mkdir()
    (data / "core").mkdir()
    (data / "base" / "info.json").write_text('{"name":"base"}', encoding="utf-8")
    assert fr_mod._factorio_read_data(str(exe)) == str(data.resolve())
    assert fr_mod._factorio_read_data(None) == "__PATH__system-read-data__"


def test_orca_check_rejects_gnome_screen_reader_and_accepts_orca_ide(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)

    # Stub GNOME screen reader as `orca` in PATH
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    orca_bin = fake_bin / "orca"
    orca_bin.write_text("#!/bin/sh\necho 'Usage: orca [OPTION...] GNOME screen reader'\n", encoding="utf-8")
    orca_bin.chmod(0o755)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"

    rc = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert "[WARN] orca" in rc.stdout and "screen reader" in rc.stdout, rc.stdout
    ws = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert "orca:-" in ws.stdout, ws.stdout

    # Replace with stub Orca IDE CLI (`--help` lists `worktree`)
    orca_bin.write_text("#!/bin/sh\necho 'Usage: orca <command>\n  worktree list'\n", encoding="utf-8")
    rc2 = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert "[OK  ] orca" in rc2.stdout, rc2.stdout
    ws2 = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert "orca:ok" in ws2.stdout, ws2.stdout

def test_voice_profile_config_recall_and_preservation(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)

    vp = tmp_path / "vault" / "Projects" / "Voice Profile.md"
    assert vp.is_file()

    # wbconf get voice_profile resolves to <vault_dir>/Projects/Voice Profile.md
    r_cfg = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wbconf"), "get", "voice_profile"],
        env=env, capture_output=True, text=True,
    )
    assert r_cfg.returncode == 0, r_cfg.stderr
    assert Path(r_cfg.stdout.strip()) == vp

    # User edits to Voice Profile.md survive re-install
    custom = "# Voice Profile" + NL + NL + "Last refreshed: 2026-12-16 manual seed" + NL + NL + "Unique token: xylophone_voice_marker" + NL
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
    st = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert st.returncode == 0, st.stderr
    assert "0 projects" in st.stdout
    assert "voice    : present (2026-12-16 manual seed)" in st.stdout

    # VAULT_DIR override stays consistent between wbconf get voice_profile and wb-status
    alt_vault = tmp_path / "alt-vault"
    (alt_vault / "Projects").mkdir(parents=True)
    alt_vp = alt_vault / "Projects" / "Voice Profile.md"
    alt_vp.write_text("# Voice Profile" + NL + "Last refreshed: 2026-12-17 alt vault" + NL, encoding="utf-8")
    env_alt = dict(env, VAULT_DIR=str(alt_vault))
    r_alt_cfg = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wbconf"), "get", "voice_profile"],
        env=env_alt, capture_output=True, text=True,
    )
    assert Path(r_alt_cfg.stdout.strip()) == alt_vp
    st_alt = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env_alt, capture_output=True, text=True)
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
        env=env, capture_output=True, text=True,
    )
    assert Path(r_cust.stdout.strip()) == custom_vp
    st_cust = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert "voice    : present (never" in st_cust.stdout


def test_vault_sync_fails_loudly_on_rejected_push_but_not_offline(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    vault = tmp_path / "vault"
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    hook = bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh" + NL + "echo 'denied by policy' >&2" + NL + "exit 1" + NL, encoding="utf-8")
    hook.chmod(0o755)
    subprocess.run(["git", "-C", str(vault), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(vault), "remote", "add", "origin", str(bare)], check=True)
    r = subprocess.run([str(tmp_path / ".local" / "bin" / "vault-sync")], env=env, capture_output=True, text=True)
    assert r.returncode == 1, r.stdout
    assert "failed" in r.stderr and "denied by policy" in r.stderr

    vs_mod = _load_script("vault_sync_mod", REPO / "bin" / "vault-sync")
    assert vs_mod._looks_offline(128, "ssh: Could not resolve hostname github.com: nodename nor servname")
    assert vs_mod._looks_offline(124, "timed out after 20s")
    assert not vs_mod._looks_offline(128, "remote: Permission to x/y.git denied to z. fatal: unable to access")
    assert not vs_mod._looks_offline(1, "! [rejected] main -> main (non-fast-forward)")


def test_vault_seed_ships_gitignore_and_respects_skip(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    gi = tmp_path / "vault" / ".gitignore"
    assert gi.is_file() and ".obsidian/workspace.json" in gi.read_text(encoding="utf-8")

    env2 = _env(tmp_path / "h2")
    env2["WB_SKIP_VAULT_SEED"] = "1"
    (tmp_path / "h2").mkdir()
    subprocess.run([str(REPO / "install.sh")], env=env2, check=True, capture_output=True)
    assert not (tmp_path / "h2" / "vault").exists()
