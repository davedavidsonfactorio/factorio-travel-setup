"""Workbench integration tests for runners and vault."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from _wb_test_helpers import (
    _REAL_HOME,
    AGY_STUB,
    EM_DASH,
    NL,
    REAL_GIT,
    REPO,
    _ec,
    _env,
    _g,
    _gac,
    _inproc_env,
    _lbin,
    _load_script,
    _run_t,
    _stub,
)

pytestmark = pytest.mark.usefixtures("_isolate_in_process_tools")


def test_vault_log_recall_and_offline_sync(tmp_path: Path, clone_installed_home):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)

    vault = tmp_path / "vault"
    bare = tmp_path / "vault-remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "init", "-q", "-b", "main"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(vault), "config", "user.email", "t@example.com"], env=env, check=True
    )
    subprocess.run(["git", "-C", str(vault), "config", "user.name", "T"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(vault), "remote", "add", "origin", str(bare)], env=env, check=True
    )
    subprocess.run(["git", "-C", str(vault), "add", "-A"], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "commit", "-q", "-m", "seed"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(vault), "push", "-q", "-u", "origin", "main"], env=env, check=True
    )

    proj = vault / "Projects" / "First Bloom.md"
    proj.write_text(
        NL.join(
            [
                "# First Bloom",
                "",
                "**Status (2026-12-10):** Act 1 spike green.",
                "",
                "## Next session (start here) (2026-12-10)",
                "",
                "- Build reef growth tests",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (vault / "Open Threads.md").write_text(
        NL.join(
            [
                "# Open Threads",
                "",
                "## factorio",
                "- [ ] Calibrate First Bloom shadow alpha ([[2026-12-15]])",
                "",
            ]
        ),
        encoding="utf-8",
    )

    bad = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "vault-log"), "First Bloom", "factorio"],
        input=f"- bad {EM_DASH} dash" + NL,
        env=env,
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 2

    ok = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "vault-log"), "First Bloom", "factorio [[First Bloom]]"],
        input="- Added reef growth unit test" + NL,
        env=env,
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stderr

    rec = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "vault-recall"), "First Bloom"],
        env=env,
        capture_output=True,
        text=True,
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
    rem_log = subprocess.run(
        ["git", "-C", str(bare), "log", "--oneline"], env=env, capture_output=True, text=True
    )
    assert "vault backup" in rem_log.stdout


def test_memory_inject_claude_and_gemini(tmp_path: Path, clone_installed_home):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    env["FACTORIO_WB_MEMORY_DIR"] = str(mem_dir)
    env["WB_ALLOW_UNTAGGED_MEMORIES"] = "1"
    hook = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "memory-inject.py")

    # Empty memory dir should fast-exit without creating sqlite cache
    p0 = json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s0",
            "prompt": "configure blender gpu",
        }
    )
    r0 = subprocess.run([hook], input=p0, env=env, capture_output=True, text=True)
    assert r0.returncode == 0 and r0.stdout == ""
    assert not (
        tmp_path
        / ".local"
        / "share"
        / "factorio-workbench"
        / "state"
        / "memory-inject"
        / "fts-cache.sqlite"
    ).exists()

    (mem_dir / "feedback_blender_gpu.md").write_text(
        NL.join(
            [
                "---",
                "name: Blender GPU fallback",
                "description: Never hardcode METAL on Ubuntu",
                "type: feedback",
                "metadata:",
                r'  triggers: "blender\s+-b"',
                "---",
                "Use OPTIX/CUDA/HIP with CPU fallback on Ubuntu.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    p1 = json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s1",
            "prompt": "configure blender gpu cycles on ubuntu",
        }
    )
    r1 = subprocess.run([hook], input=p1, env=env, capture_output=True, text=True)
    assert r1.returncode == 0
    out1 = json.loads(r1.stdout)
    assert "OPTIX/CUDA/HIP" in out1["hookSpecificOutput"]["additionalContext"]

    r2 = subprocess.run([hook], input=p1, env=env, capture_output=True, text=True)
    assert r2.stdout == ""

    g_env = dict(env, WB_HOOK_ADAPTER="gemini")
    p3 = json.dumps(
        {
            "hook_event_name": "AfterTool",
            "session_id": "s2",
            "tool_name": "run_shell_command",
            "tool_input": {"command": "blender -b -P sprite.py"},
        }
    )
    r3 = subprocess.run([hook], input=p3, env=g_env, capture_output=True, text=True)
    assert r3.returncode == 0
    assert "OPTIX/CUDA/HIP" in json.loads(r3.stdout)["hookSpecificOutput"]["additionalContext"]


def test_wait_guard_heredocs_and_fastpath_wrappers(tmp_path: Path, clone_installed_home):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)
    hooks = tmp_path / ".local" / "share" / "factorio-workbench" / "hooks"
    wg = str(hooks / "wait-guard.sh")
    hh = str(hooks / "helper-hint.sh")

    # Fast-path bypass on plain command
    fast = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}}),
        env=env,
        capture_output=True,
        text=True,
    )
    assert fast.returncode == 0 and fast.stdout == ""

    # Blocks foreground sleep >= 20s
    r = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "sleep 30"}}),
        env=env,
        capture_output=True,
        text=True,
    )
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    # Allows sleep/while inside data-only heredoc (writing a script file, even with .sh/.lua extension)
    heredoc_cmd = "cat <<'EOF' > script.sh" + NL + "while true; do sleep 30; done" + NL + "EOF"
    hd = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": heredoc_cmd}}),
        env=env,
        capture_output=True,
        text=True,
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
            env=env,
            capture_output=True,
            text=True,
        )
        assert json.loads(hx.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", exec_cmd

    # Allows `while read` over finite input
    wread = subprocess.run(
        [wg],
        input=json.dumps(
            {
                "tool_name": "Bash",
                "tool_input": {
                    "command": "while IFS= read -r line; do echo $line; done < file.txt"
                },
            }
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert wread.returncode == 0 and wread.stdout == ""

    # Gemini exit 2 block
    rg = subprocess.run(
        [wg],
        input=json.dumps(
            {
                "tool_name": "run_shell_command",
                "tool_input": {"command": "while true; do sleep 2; done"},
            }
        ),
        env=dict(env, WB_HOOK_ADAPTER="gemini"),
        capture_output=True,
        text=True,
    )
    assert rg.returncode == 2
    assert "wait-for" in rg.stderr

    # Helper hint fast-path + expanded factorio flags
    h1 = subprocess.run(
        [hh],
        input=json.dumps(
            {
                "session_id": "hs1",
                "tool_name": "Bash",
                "tool_input": {"command": "factorio --scenario2map mod/s1"},
            }
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert "factorio-run" in json.loads(h1.stdout)["hookSpecificOutput"]["additionalContext"]
    h2 = subprocess.run(
        [hh],
        input=json.dumps(
            {
                "session_id": "hs2",
                "tool_name": "Bash",
                "tool_input": {"command": "factorio-run factorio --test-scenario mod/s1"},
            }
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert h2.stdout == ""


def test_factorio_run_lua_check_traceback_and_timeout(tmp_path: Path, clone_installed_home):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)
    frun = tmp_path / ".local" / "bin" / "factorio-run"

    mod_dir = tmp_path / "my-mod"
    mod_dir.mkdir()
    (mod_dir / "control.lua").write_text(
        NL.join(
            [
                "-- comment mentioning global.foo and os.time should be ignored",
                "--[[ multiline comment with os.time() and io.open() ]]",
                'local msg = "string mentioning os.time() and \\"escaped\\" -- global.bar"',
                "local long_str = [[os.clock() inside long string]]",
                "local function on_tick()",
                "  global.count = (global.count or 0) + 1",
                "  local r = math.random()",
                "  return r",
                "end",
                "",
            ]
        ),
        encoding="utf-8",
    )
    r_chk = subprocess.run(
        [str(frun), "lua-check", str(mod_dir)], env=env, capture_output=True, text=True
    )
    assert r_chk.returncode == 0, r_chk.stdout + r_chk.stderr
    assert "2.x-storage" in r_chk.stdout
    assert "sandbox" not in r_chk.stdout
    assert "comment mentioning" not in r_chk.stdout

    # Bare `global` (1.x init idiom, pairs(global)) is flagged; fields and table keys are not
    fr_chk = _load_script("factorio_run_chk", REPO / "bin" / "factorio-run")
    for code in (
        "global = global or {}",
        "if not global then",
        "for k, v in pairs(global) do",
        "local g = global",
    ):
        assert fr_chk._uses_global(code), code
    for code in (
        "local t = { global = true }",
        "x.global = 1",
        "obj:global()",
        "local globals = 1",
        "t = {a=1, global = 2}",
    ):
        assert not fr_chk._uses_global(code), code

    # Sandbox-forbidden os.time / math.randomseed must fail with exit 1
    (mod_dir / "bad.lua").write_text(
        "local t = os.time()" + NL + "math.randomseed(1)" + NL, encoding="utf-8"
    )
    r_bad = subprocess.run(
        [str(frun), "lua-check", str(mod_dir / "bad.lua")], env=env, capture_output=True, text=True
    )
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
    kept = fr_mod.filter_lines(
        sample_log, fr_mod.KEEP_FACTORIO, fr_mod.ERROR_START_FACTORIO, is_factorio=True
    )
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
        capture_output=True,
        text=True,
    )
    assert rt.returncode == 124
    assert "timeout=true" in rt.stdout


def test_daily_log_stop_hook(tmp_path: Path, clone_installed_home):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)
    hook = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "daily-log-stop.sh")

    t_triv = tmp_path / "triv.jsonl"
    t_triv.write_text(
        json.dumps({"message": {"content": [{"type": "tool_use", "name": "Read", "input": {}}]}})
        + NL
    )
    r0 = subprocess.run(
        [hook],
        input=json.dumps({"session_id": "d1", "transcript_path": str(t_triv)}),
        env=env,
        capture_output=True,
        text=True,
    )
    assert r0.returncode == 0 and r0.stdout == ""

    t_real = tmp_path / "real.jsonl"
    t_real.write_text(
        json.dumps({"message": {"content": [{"type": "tool_use", "name": "Edit", "input": {}}]}})
        + NL
    )
    r1 = subprocess.run(
        [hook],
        input=json.dumps({"session_id": "d1", "transcript_path": str(t_real)}),
        env=env,
        capture_output=True,
        text=True,
    )
    assert r1.returncode == 0 and "vault-log" in json.loads(r1.stdout)["systemMessage"]
    r2 = subprocess.run(
        [hook],
        input=json.dumps({"session_id": "d1", "transcript_path": str(t_real)}),
        env=env,
        capture_output=True,
        text=True,
    )
    assert r2.stdout == ""


def test_blender_gpu_backend_order():
    sys.path.insert(0, str(REPO / "lib"))
    import blender_gpu

    assert blender_gpu.preferred_backends("Linux")[:2] == ("OPTIX", "CUDA")
    assert blender_gpu.preferred_backends("Darwin") == ("METAL",)
    assert (REPO / "bin" / "blender-gpu-check").is_file()


def test_factorio_run_split_timeout_and_cross_review_gemini_fallback(
    tmp_path: Path, clone_installed_home
):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)

    fr_mod = _load_script("factorio_run_mod2", REPO / "bin" / "factorio-run")
    t1, rest1 = fr_mod._split_timeout(
        ["-b", "-P", "sprite.py", "--", "--timeout", "10"], default_timeout=0
    )
    assert t1 == 0 and rest1 == ["-b", "-P", "sprite.py", "--", "--timeout", "10"]
    t2, rest2 = fr_mod._split_timeout(
        ["--timeout", "60", "-b", "-P", "sprite.py", "--", "--timeout", "10"], default_timeout=0
    )
    assert t2 == 60 and rest2 == ["-b", "-P", "sprite.py", "--", "--timeout", "10"]

    # Stub gemini that rejects --approval-mode (old CLI): cross-review must refuse, never rerun without it.
    marker = tmp_path / "gemini-ran-unsandboxed"
    stub_g = tmp_path / ".local" / "bin" / "gemini"
    stub_g.write_text(
        NL.join(
            [
                "#!/bin/sh",
                'case "$*" in',
                '  *--approval-mode*) echo "Invalid values: approval-mode" >&2; exit 1 ;;',
                "esac",
                f"touch {marker}",
                "cat >/dev/null",
                'echo "Verdict: OK"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    stub_g.chmod(stub_g.stat().st_mode | stat.S_IXUSR)
    sample = tmp_path / "doc.md"
    sample.write_text("# Doc" + NL + "Hello" + NL, encoding="utf-8")
    r = subprocess.run(
        [
            str(tmp_path / ".local" / "bin" / "cross-review"),
            "--reviewer",
            "gemini",
            "--kind",
            "doc",
            "--goal",
            "test",
            "--file",
            str(sample),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 4, r.stderr
    assert "rejected a sandbox flag" in r.stderr
    assert not marker.exists()

    # Stub codex that rejects --ignore-user-config (clap's "unexpected argument"): must refuse, never rerun unsandboxed.
    _stub(tmp_path / ".local" / "bin" / "agy", AGY_STUB)
    c_marker = tmp_path / "codex-ran-unsandboxed"
    stub_x = tmp_path / ".local" / "bin" / "codex"
    stub_x.write_text(
        NL.join(
            [
                "#!/bin/sh",
                'case "$*" in',
                "  *--ignore-user-config*) echo \"error: unexpected argument '--ignore-user-config' found\" >&2; exit 2 ;;",
                "esac",
                f"touch {c_marker}",
                "cat >/dev/null",
                'echo "Verdict: OK"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    stub_x.chmod(stub_x.stat().st_mode | stat.S_IXUSR)
    rx = subprocess.run(
        [
            str(tmp_path / ".local" / "bin" / "cross-review"),
            "--kind",
            "doc",
            "--goal",
            "test",
            "--file",
            str(sample),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert rx.returncode == 4, rx.stderr
    assert "rejected a sandbox flag" in rx.stderr and "@openai/codex" in rx.stderr
    assert not c_marker.exists()


def test_vault_sync_sets_upstream_on_first_push(tmp_path: Path, clone_installed_home):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)
    vault = tmp_path / "vault"
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=env, check=True)
    subprocess.run(["git", "-C", str(vault), "init", "-q", "-b", "main"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(vault), "config", "user.email", "t@example.com"], env=env, check=True
    )
    subprocess.run(["git", "-C", str(vault), "config", "user.name", "T"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(vault), "remote", "add", "origin", str(bare)], env=env, check=True
    )
    r = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "vault-sync")], env=env, capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr
    assert "pushed" in r.stdout
    up = subprocess.run(
        ["git", "-C", str(vault), "rev-parse", "--abbrev-ref", "@{u}"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert up.returncode == 0 and up.stdout.strip() == "origin/main"


def test_blender_gpu_explicit_cpu_and_glass_safe_bounces(monkeypatch):
    from types import SimpleNamespace

    sys.path.insert(0, str(REPO / "lib"))
    import blender_gpu

    dev_gpu = SimpleNamespace(type="OPTIX", name="RTX", use=False)
    dev_cpu = SimpleNamespace(type="CPU", name="CPU", use=True)
    prefs = SimpleNamespace(
        compute_device_type="", devices=[dev_gpu, dev_cpu], get_devices=lambda: None
    )
    fake_bpy = SimpleNamespace(
        context=SimpleNamespace(
            preferences=SimpleNamespace(addons={"cycles": SimpleNamespace(preferences=prefs)})
        )
    )
    monkeypatch.setitem(sys.modules, "bpy", fake_bpy)

    def make_scene():
        return SimpleNamespace(
            render=SimpleNamespace(engine="", film_transparent=False, use_persistent_data=False),
            cycles=SimpleNamespace(
                samples=0,
                use_adaptive_sampling=False,
                adaptive_threshold=0.0,
                use_denoising=False,
                denoising_input_passes="",
                device="",
                denoiser="",
                max_bounces=12,
                diffuse_bounces=4,
                glossy_bounces=4,
                transmission_bounces=12,
                transparent_max_bounces=8,
                volume_bounces=0,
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


def test_vault_sync_fails_loudly_on_rejected_push_but_not_offline(
    tmp_path: Path, clone_installed_home
):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)
    vault = tmp_path / "vault"
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=env, check=True)
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh" + NL + "echo 'denied by policy' >&2" + NL + "exit 1" + NL, encoding="utf-8"
    )
    hook.chmod(0o755)
    subprocess.run(["git", "-C", str(vault), "init", "-q", "-b", "main"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(vault), "config", "user.email", "t@example.com"], env=env, check=True
    )
    subprocess.run(["git", "-C", str(vault), "config", "user.name", "T"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(vault), "remote", "add", "origin", str(bare)], env=env, check=True
    )
    r = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "vault-sync")], env=env, capture_output=True, text=True
    )
    assert r.returncode == 1, r.stdout
    assert "failed" in r.stderr and "denied by policy" in r.stderr

    vs_mod = _load_script("vault_sync_mod", REPO / "bin" / "vault-sync")
    assert vs_mod._looks_offline(
        128, "ssh: Could not resolve hostname github.com: nodename nor servname"
    )
    assert vs_mod._looks_offline(124, "timed out after 20s")
    assert not vs_mod._looks_offline(
        128, "remote: Permission to x/y.git denied to z. fatal: unable to access"
    )
    assert not vs_mod._looks_offline(1, "! [rejected] main -> main (non-fast-forward)")


def test_antigravity_hook_adapter_outputs(tmp_path: Path):
    sys.path.insert(0, str(REPO / "lib"))
    import wbhook
    from adapters import antigravity as agy

    pre = {
        "hookEventName": "PreToolUse",
        "conversationId": "conv-1",
        "toolCall": {
            "id": "t1",
            "name": "run_command",
            "args": {"CommandLine": "gh pr create", "IsDaemon": True},
        },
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

    out, err, code = wbhook.respond(
        "antigravity", boom, "pre_tool", json.dumps(pre), {}, fail_open=False
    )
    assert (
        code == 0 and json.loads(out)["decision"] == "deny" and "kaput" in json.loads(out)["reason"]
    )
    out, err, code = wbhook.respond(
        "codex", boom, "pre_tool", json.dumps({"tool_name": "Bash"}), {}, fail_open=False
    )
    assert code == 2 and "kaput" in err

    # add_hook writes the documented shapes: matcher groups for tool events, flat handler lists otherwise
    doc = {}
    agy.add_hook(doc, "a", "PreToolUse", "run_command", "x")
    agy.add_hook(doc, "b", "Stop", "", "y")
    assert doc == {
        "a": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": "x"}], "matcher": "run_command"}
            ]
        },
        "b": {"Stop": [{"type": "command", "command": "y"}]},
    }
    agy.remove_hook(doc, "a")
    assert list(doc) == ["b"]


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
        payload_agy = json.dumps(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": blocked_cmd}},
            }
        )
        r_agy = subprocess.run(
            [str(hook)], input=payload_agy, env=agy_env, capture_output=True, text=True
        )
        assert r_agy.returncode == 0, r_agy.stderr
        agy_out = json.loads(r_agy.stdout)
        assert agy_out["decision"] == "deny" and "Disk critically low" in agy_out["reason"], (
            blocked_cmd,
            agy_out,
        )

    codex_env = dict(env, WB_HOOK_ADAPTER="codex", WB_DISK_GUARD_MIN_FREE_GB="999999")
    payload_codex = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "cargo build --release"},
        }
    )
    r_codex = subprocess.run(
        [str(hook)], input=payload_codex, env=codex_env, capture_output=True, text=True
    )
    assert r_codex.returncode == 2 or '"deny"' in r_codex.stdout or '"block"' in r_codex.stdout, (
        r_codex.returncode,
        r_codex.stdout,
        r_codex.stderr,
    )
    assert "Disk critically low" in (r_codex.stdout + r_codex.stderr)

    # cargo clean and WB_SKIP_DISK_GUARD=1 must NEVER be blocked
    for ok_cmd in ("cargo clean", "WB_SKIP_DISK_GUARD=1 cargo test", "wb-clean --prune-worktrees"):
        pl = json.dumps(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": ok_cmd}},
            }
        )
        r_ok = subprocess.run([str(hook)], input=pl, env=agy_env, capture_output=True, text=True)
        assert r_ok.returncode == 0 and not r_ok.stdout.strip(), (
            f"unexpected block for {ok_cmd}: {r_ok.stdout} {r_ok.stderr}"
        )


def test_w3_wb_run_cargo_clippy_and_verified_bevy_adapters(tmp_path: Path, clone_installed_home):
    c = tmp_path
    import time

    a = _env(c)
    i = c / "wb-logs"
    a["WB_LOG_DIR"] = str(i)
    clone_installed_home(tmp_path)
    b = _lbin(c, "wb-run")
    m = str(c / ".local/share/factorio-workbench/hooks" / "helper-hint.sh")
    assert Path(b).is_file()
    u = NL.join(
        [
            "#!/usr/bin/env python3",
            "import os, sys",
            "sub = sys.argv[1] if len(sys.argv) > 1 else ''",
            "mode = os.environ.get('W3_CARGO_MODE', 'fail_one')",
            "for i in range(120):",
            "    print(f'   Compiling crate_{i} v0.1.0')",
            "if sub == 'clippy':",
            "    print('warning: needless borrow\\n  --> crates/sim/src/lib.rs:42:9\\n   |\\n42 |     foo(&x);\\n   |         ^^')",
            "    sys.exit(0)",
            "for i in range(80):",
            "    print(f'test sim::case_{i} ... ok')",
            "if mode == 'green':",
            "    print('\\ntest result: ok. 80 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.12s\\n')",
            "    sys.exit(0)",
            "print('test sim::panics ... FAILED')",
            "print('\\nfailures:\\n\\n---- sim::panics stdout ----')",
            "print(\"thread 'sim::panics' panicked at crates/sim/src/lib.rs:99:5:\\nassertion `left == right` failed: 7 != 8\")",
            "print('\\nfailures:\\n    sim::panics\\n')",
            "print('test result: FAILED. 80 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.15s')",
            "sys.exit(101)",
            "",
        ]
    )
    _stub(c / ".local/bin" / "cargo", u)
    f = _run_t([b, "cargo-test", "--workspace"], a)
    assert f.returncode == 101
    assert "Compiling crate_10" not in f.stdout
    assert "test sim::case_10 ... ok" not in f.stdout
    assert "assertion `left == right` failed: 7 != 8" in f.stdout
    assert "test result: FAILED. 80 passed; 1 failed" in f.stdout
    n = list(i.glob("*.log"))
    assert len(n) >= 1 and "Compiling crate_50" in n[0].read_text()
    j = _run_t([b, "cargo-test", "--workspace"], dict(a, W3_CARGO_MODE="green"))
    assert j.returncode == 0
    assert "Compiling crate_" not in j.stdout
    assert "80 passed" in j.stdout
    g = _run_t([b, "clippy", "--workspace"], a)
    assert g.returncode == 0
    assert "needless borrow" in g.stdout and "crates/sim/src/lib.rs:42:9" in g.stdout
    assert "Compiling crate_" not in g.stdout
    o = c / "sleeper.py"
    A = c / "grandchild.pid"
    _stub(
        o,
        NL.join(
            [
                "#!/usr/bin/env python3",
                "import subprocess, sys, time",
                "p = subprocess.Popen(['python3', '-c', 'import time; time.sleep(30)'])",
                f"open({str(A)!r}, 'w').write(str(p.pid))",
                "sys.stdout.flush()",
                "time.sleep(30)",
                "",
            ]
        ),
    )
    v = _run_t([b, "bevy-lavapipe", "--timeout", "1", "--", str(o)], a)
    assert v.returncode == 124
    time.sleep(0.2)
    B = int(A.read_text().strip())
    try:
        os.kill(B, 0)
        p = Path(f"/proc/{B}/stat")
        if not (p.exists() and ") Z " in p.read_text(encoding="utf-8", errors="replace")):
            raise AssertionError(f"grandchild {B} leaked after wb-run timeout")
    except ProcessLookupError:
        pass
    d = c / "fake-bevy"
    r = c / "bevy-env.json"
    _stub(
        d,
        NL.join(
            [
                "#!/usr/bin/env python3",
                "import json, os, sys",
                "ALLOW = ('LP_NUM_THREADS', 'RUST_LOG', 'VK_ICD_FILENAMES', 'VK_DRIVER_FILES', 'LIBGL_ALWAYS_SOFTWARE', 'MESA_LOADER_DRIVER_OVERRIDE', 'WGPU_ADAPTER_NAME', 'WGPU_BACKEND', 'WGPU_POWER_PREFERENCE')",
                "doc = {k: os.environ[k] for k in ALLOW if k in os.environ}",
                "doc['has_synthetic_ci_secret'] = ('SYNTHETIC_CI_SECRET' in os.environ)",
                f"open({str(r)!r}, 'w').write(json.dumps(doc))",
                "mode = os.environ.get('W3_BEVY_ADAPTER', 'lavapipe')",
                "if mode == 'lavapipe':",
                '    print(\'\\x1b[32m INFO\\x1b[0m bevy_render::renderer: AdapterInfo { name: "llvmpipe (LLVM 19.1.1, 256 bits)", vendor: 65541, device: 0, device_type: Cpu, driver: "llvmpipe", driver_info: "Mesa 24.2", backend: Vulkan }\')',
                "    print('SMOKE_READY 60/60 pipelines')",
                "elif mode == 'hw_nvidia':",
                '    print(\'\\x1b[32m INFO\\x1b[0m bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX 2000 Ada Generation Laptop GPU", vendor: 4318, device: 10424, device_type: DiscreteGpu, driver: "NVIDIA", driver_info: "595.112.07", backend: Vulkan }\')',
                "    print('FRAME_P95_MS=3.42')",
                "elif mode == 'multi_enum_fallback':",
                '    print(\'DEBUG wgpu_hal::vulkan: Enumerated candidate AdapterInfo { name: "NVIDIA RTX 2000 Ada", vendor: 4318, device: 10424, device_type: DiscreteGpu, driver: "NVIDIA", driver_info: "595", backend: Vulkan }\')',
                '    print(\'INFO bevy_render::renderer: AdapterInfo { name: "llvmpipe (LLVM 19.1.1, 256 bits)", vendor: 65541, device: 0, device_type: Cpu, driver: "llvmpipe", driver_info: "Mesa", backend: Vulkan }\')',
                "elif mode == 'silent':",
                "    print('App exited without logging any adapter')",
                "sys.exit(0)",
                "",
            ]
        ),
    )
    e = dict(
        a,
        VK_ICD_FILENAMES="/poison/icd.json",
        VK_DRIVER_FILES="/poison/driver.json",
        LIBGL_ALWAYS_SOFTWARE="1",
        MESA_LOADER_DRIVER_OVERRIDE="zink",
        LP_NUM_THREADS="2",
        SYNTHETIC_CI_SECRET="ghp" + "_synthetic_never_serialize_to_tmp_99",
    )
    w = _run_t([b, "cargo-test", "--workspace"], dict(e, W3_CARGO_MODE="green"))
    assert w.returncode == 0
    q = _run_t([b, "bevy-lavapipe", "--", str(d)], dict(e, W3_BEVY_ADAPTER="lavapipe"))
    assert q.returncode == 0
    assert "[CPU-LAVAPIPE: VERIFIED - functional/CI only, invalid for GPU ms budgets]" in q.stdout
    x = r.read_text()
    h = json.loads(x)
    assert h["has_synthetic_ci_secret"] is True
    y = str(
        len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    )
    assert h["LP_NUM_THREADS"] == y
    assert "MESA_LOADER_DRIVER_OVERRIDE" not in h
    assert "/poison/icd.json" not in h.get("VK_ICD_FILENAMES", "")
    z = _run_t([b, "bevy-lavapipe", "--", str(d)], dict(e, W3_BEVY_ADAPTER="hw_nvidia"))
    assert z.returncode == 2
    s = _run_t([b, "bevy-vulkan", "--", str(d)], dict(e, W3_BEVY_ADAPTER="hw_nvidia"))
    assert s.returncode == 0
    assert "[HW-VULKAN: VERIFIED NVIDIA RTX 2000 Ada Generation Laptop GPU]" in s.stdout
    _l = json.loads(r.read_text())
    for _p in (
        "VK_ICD_FILENAMES",
        "VK_DRIVER_FILES",
        "LIBGL_ALWAYS_SOFTWARE",
        "MESA_LOADER_DRIVER_OVERRIDE",
    ):
        assert _p not in _l
    for _y in list(i.glob("*.log")):
        t = _y.read_text()
        assert "SYNTHETIC_CI_SECRET" not in t and ("ghp" + "_synthetic_never_serialize") not in t
    k = _run_t([b, "bevy-vulkan", "--", str(d)], dict(e, W3_BEVY_ADAPTER="multi_enum_fallback"))
    assert k.returncode == 2
    assert "[UNVERIFIED-ADAPTER]" in (k.stdout + k.stderr)
    l = _run_t([b, "bevy-vulkan", "--", str(d)], dict(e, W3_BEVY_ADAPTER="silent"))
    assert l.returncode == 2
    assert "[UNVERIFIED-ADAPTER]" in (l.stdout + l.stderr)
    _z = _run_t(
        [m],
        a,
        input=json.dumps(
            {
                "session_id": "w3-h1",
                "tool_name": "Bash",
                "tool_input": {"command": "cargo test --workspace"},
            }
        ),
    )
    assert "wb-run" in json.loads(_z.stdout)["hookSpecificOutput"]["additionalContext"]
    _q = _run_t(
        [m],
        a,
        input=json.dumps(
            {
                "session_id": "w3-h2",
                "tool_name": "Bash",
                "tool_input": {"command": "wb-run cargo-test --workspace"},
            }
        ),
    )
    assert _q.stdout == ""


def test_w5_canonical_project_scoped_memory_import_and_dual_harness_hooks(
    tmp_path: Path, clone_installed_home
):
    import datetime
    import statistics
    import time

    tp = tmp_path
    l = _ec(tp)
    clone_installed_home(tmp_path)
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
        for group in hooks["UserPromptSubmit"]
        for hook in group["hooks"]
    )
    assert all(
        "memory-inject.py" not in hook["command"]
        for group in hooks["PreToolUse"]
        for hook in group["hooks"]
    )

    i = tp / "code/skyfoundry"
    m = tp / "code/factorio-mod"
    a = tp / "unrecognized-scratch"
    a.mkdir(parents=True)
    for rp in (i, m):
        rp.mkdir(parents=True)
        _g("git", str(rp), l, "init", "-q", "-b", "main")
        _g("git", str(rp), l, "config", "user.email", "t@e.c")
        _g("git", str(rp), l, "config", "user.name", "T")
        (rp / "README.md").write_text("# p\n")
        _g("git", str(rp), l, "add", ".")
        _g("git", str(rp), l, "commit", "-q", "-m", "init")
    P = tp / "orca-wt" / "skyfoundry-slice"
    P.parent.mkdir(parents=True)
    _g("git", str(i), l, "worktree", "add", "-q", "-b", "feat/slice", str(P), "main")
    V = _run_t([c, "add", "Orphan note", "--tags", "shader,pipeline"], l, cwd=str(a))
    assert V.returncode != 0
    ab = _run_t(
        [
            c,
            "add",
            "Skyfoundry shader pipeline rule",
            "--tags",
            "shader,pipeline,ash",
            "--triggers",
            r"cargo\s+run.*--smoke",
            "--body",
            "SKYFOUNDRY_SECRET_RULE_ALPHA: clamp pre-AgX match.wgsl luma.",
        ],
        l,
        cwd=str(i),
    )
    assert ab.returncode == 0
    ac = _run_t(
        [
            c,
            "add",
            "Factorio shader pipeline rule",
            "--tags",
            "shader,pipeline,ash",
            "--triggers",
            r"factorio-run\s+blender",
            "--body",
            "FACTORIO_SECRET_RULE_BETA: use 45-deg ortho sprite bounces.",
        ],
        l,
        cwd=str(m),
    )
    assert ac.returncode == 0
    ad = _run_t(
        [
            c,
            "add",
            "Global Linux shader pipeline rule",
            "--tags",
            "shader,pipeline",
            "--global",
            "--body",
            "GLOBAL_RULE_GAMMA: never commit API keys.",
        ],
        l,
        cwd=str(a),
    )
    assert ad.returncode == 0
    assert not list((tp / "vault").rglob("*.sqlite"))
    Q = _run_t([U], l)
    assert Q.returncode == 0 and "unlinked memory file" not in Q.stdout
    R = dict(l, WB_HOOK_ADAPTER="antigravity")
    x = json.dumps(
        {
            "hookEventName": "PreInvocation",
            "conversationId": "agy-conv-1",
            "cwd": str(P),
            "lastUserInput": "tune shader pipeline ash luma in engine",
        }
    )
    y = _run_t([f], R, input=x)
    assert y.returncode == 0 and y.stdout.strip()
    W = json.loads(y.stdout)
    z = W["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "SKYFOUNDRY_SECRET_RULE_ALPHA" in z
    assert "GLOBAL_RULE_GAMMA" in z
    assert "FACTORIO_SECRET_RULE_BETA" not in z
    K = json.dumps(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "agy-conv-2",
            "cwd": str(P),
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "cargo run --release -- --smoke"},
            },
        }
    )
    A = _run_t([f], R, input=K)
    assert A.returncode == 0 and A.stdout.strip()
    q = json.loads(A.stdout)
    assert q["decision"] == "allow"
    assert "SKYFOUNDRY_SECRET_RULE_ALPHA" in q["reason"]
    assert "FACTORIO_SECRET_RULE_BETA" not in q["reason"]
    s = dict(l, WB_HOOK_ADAPTER="codex")
    B = json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "cdx-sess-1",
            "cwd": str(m),
            "prompt": "tune shader pipeline ash luma in sprites",
        }
    )
    C = _run_t([f], s, input=B)
    assert C.returncode == 0 and C.stdout.strip()
    D = json.loads(C.stdout)
    E = D["hookSpecificOutput"]["additionalContext"]
    assert D["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "FACTORIO_SECRET_RULE_BETA" in E
    assert "GLOBAL_RULE_GAMMA" in E
    assert "SKYFOUNDRY_SECRET_RULE_ALPHA" not in E
    L = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "cdx-sess-2",
            "cwd": str(m),
            "tool_name": "Bash",
            "tool_input": {"command": "factorio-run blender -b -P render.py"},
        }
    )
    F = _run_t([f], s, input=L)
    assert F.returncode == 0 and F.stdout.strip()
    r = json.loads(F.stdout)
    assert r["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert "FACTORIO_SECRET_RULE_BETA" in r["hookSpecificOutput"]["additionalContext"]
    assert "SKYFOUNDRY_SECRET_RULE_ALPHA" not in r["hookSpecificOutput"]["additionalContext"]
    Y = json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "cdx-unrec",
            "cwd": str(a),
            "prompt": "tune shader pipeline ash luma",
        }
    )
    S = _run_t([f], s, input=Y)
    assert S.returncode == 0 and S.stdout == ""
    T = json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "cdx-sbx",
            "cwd": str(i),
            "prompt": "tune shader pipeline ash luma",
        }
    )
    ae = _run_t([f], dict(s, WB_REVIEW_SANDBOX="1"), input=T)
    assert ae.returncode == 0 and ae.stdout == ""

    def _claude_slug(p: Path) -> str:
        import re as _re

        return _re.sub("[^A-Za-z0-9]", "-", str(p.resolve()))

    e = tp / ".claude/projects"
    M = e / _claude_slug(i) / "memory"
    N = e / _claude_slug(m) / "memory"
    j = e / _claude_slug(tp / "private-taxes") / "memory"
    for ld in (M, N, j):
        ld.mkdir(parents=True)
    (M.parent / "s.jsonl").write_text(json.dumps({"cwd": str(i.resolve())}) + "\n")
    (N.parent / "s.jsonl").write_text(json.dumps({"cwd": str(m.resolve())}) + "\n")
    (j.parent / "s.jsonl").write_text(
        json.dumps({"cwd": str((tp / "private-taxes").resolve())}) + "\n"
    )
    (M / "feedback_collision.md").write_text(
        "---\nname: Legacy A note\ndescription: A legacy\ntype: feedback\n---\nLEGACY_FROM_SKYFOUNDRY\n",
    )
    (N / "feedback_collision.md").write_text(
        "---\nname: Legacy B note\ndescription: B legacy\ntype: feedback\n---\nLEGACY_FROM_FACTORIO_MOD\n",
    )
    (j / "secret_tax.md").write_text(
        "---\nname: Private taxes\ntype: user\n---\nNEVER_IMPORT_OUTSIDE_CODE_DIR\n",
    )
    H = sorted(p.name for p in b.glob("*.md"))
    O = _run_t([c, "import", "--preview"], l)
    assert O.returncode == 0
    assert "feedback_collision" in O.stdout
    assert "secret_tax" not in O.stdout
    assert sorted(p.name for p in b.glob("*.md")) == H
    ag = _run_t([c, "import", "--apply"], l)
    assert ag.returncode == 0
    assert (M / "feedback_collision.md").is_file()
    assert (N / "feedback_collision.md").is_file()
    d = "\n".join(p.read_text() for p in b.glob("*.md"))
    assert "LEGACY_FROM_SKYFOUNDRY" in d
    assert "LEGACY_FROM_FACTORIO_MOD" in d
    assert "NEVER_IMPORT_OUTSIDE_CODE_DIR" not in d
    sys.path.insert(0, str(REPO / "lib"))
    import importlib
    import wbconf as repo_wbconf
    import wbmemory as repo_wbmemory

    importlib.reload(repo_wbconf)
    importlib.reload(repo_wbmemory)
    n = _load_script("mem_inject_bench", REPO / "hooks" / "memory-inject.py")
    k = tp / "bench-mem-state"
    k.mkdir()
    G = dict(repo_wbconf.DEFAULTS, name="User")
    t = os.environ.get("FACTORIO_WB_MEMORY_DIR")
    os.environ["FACTORIO_WB_MEMORY_DIR"] = str(b)
    try:
        X = datetime.datetime(2026, 12, 26, 20, 0, 0)
        af = time.perf_counter()
        I = n.decide(
            {
                "event": "prompt",
                "session_id": "cold-0",
                "cwd": str(i),
                "prompt": "tune shader pipeline ash luma",
            },
            G,
            str(k),
            X,
        )
        ah = (time.perf_counter() - af) * 1000.0
        assert I is not None and "SKYFOUNDRY_SECRET_RULE_ALPHA" in I["context"]
        o = []
        for idx in range(15):
            t0 = time.perf_counter()
            ai = n.decide(
                {
                    "event": "prompt",
                    "session_id": f"warm-{idx}",
                    "cwd": str(P),
                    "prompt": "tune shader pipeline ash luma",
                },
                G,
                str(k),
                X,
            )
            o.append((time.perf_counter() - t0) * 1000.0)
            assert ai is not None
        Z = statistics.median(o)
        assert Z <= 10.0
    finally:
        if t is None:
            os.environ.pop("FACTORIO_WB_MEMORY_DIR", None)
        else:
            os.environ["FACTORIO_WB_MEMORY_DIR"] = t


def test_w6_vault_compact_fences_ambiguity_crash_safety_and_bloat_warnings(
    tmp_path: Path, clone_installed_home
):
    tp = tmp_path
    q = _env(tp)
    clone_installed_home(tmp_path)
    f = _lbin(tp, "vault-compact")
    y = _lbin(tp, "vault-recall")
    w = _lbin(tp, "wb-status")
    assert Path(f).is_file()
    a = tp / "vault/Projects"
    a.mkdir(parents=True, exist_ok=True)
    l = NL.join(
        [
            "- **2026-12-26 | START HERE - ROUND 33 ASH BREAK SLICE:**",
            "  - Verify one-bay parity gate.",
            "  ```markdown",
            "  ## Fake Heading Inside Backtick Fence",
            "  - **2020-01-01 | Fake older bullet inside fence**",
            "  ```",
        ]
    )
    m = NL.join(
        [
            "- **2026-12-26 | PLAYTEST #6 CHECKPOINTS:**",
            "  - Exported cp1..cp5 checkpoints.",
            "  ~~~md",
            "  ## Next session (start here)",
            "  ### 2019-05-05 Fake subheading inside tilde fence",
            "  ~~~",
        ]
    )
    g = []
    for u in ("2026-12-25", "2026-12-24", "2026-12-23", "2026-12-22", "2026-12-21", "2026-12-20"):
        s = [f"  - Round detail line {i} for {u}: " + ("x" * 180) for i in range(95)]
        g.append(f"- **{u} | Archived Round Summary ({u}):**" + NL + NL.join(s))
    k = NL.join(
        [
            "## Concept Summary",
            "",
            "3-story vertical contraption factory over volcanic cloud sea.",
            "",
            "## Unrecognized Custom Studio Notes",
            "",
            "```rust",
            "## Not a markdown heading inside rust fence",
            "fn keep_exact() {}",
            "```",
            "- Every single byte of this custom section must survive compaction untouched.",
            "",
        ]
    )
    n = NL.join(
        [
            "# Skygame",
            "",
            "**Status (2026-12-26):** Round 32 certified green.",
            "",
            "## Next session (start here)",
            "",
            l,
            "",
            m,
            "",
            (NL + NL).join(g),
            "",
            k,
        ]
    )
    c = a / "Skygame.md"
    e = a / "Skygame - History.md"
    c.write_text(n)
    assert c.stat().st_size > 110_000
    h = _run_t([w], q)
    assert h.returncode == 0 and "vault-compact" in h.stdout and "Skygame" in h.stdout
    o = _run_t([y, "Skygame", "--today", "2026-12-26"], q)
    assert o.returncode == 0 and "vault-compact" in o.stdout
    B = _run_t([f, "Skygame", "--dry-run"], q)
    assert B.returncode == 0
    assert c.read_text() == n
    assert not e.exists()
    C = _run_t([f, "Skygame"], q)
    assert C.returncode == 0
    assert (a / ".vault-compact.lock").is_file()
    b = c.read_text()
    assert len(b.encode("utf-8")) < 15_000
    assert l in b
    assert m in b
    assert k.strip() in b
    for u in ("2026-12-25", "2026-12-20"):
        assert f"Archived Round Summary ({u})" not in b
        assert f"Archived Round Summary ({u})" in e.read_text()
    r = e.read_text()
    z = _run_t([f, "Skygame"], q)
    assert z.returncode == 0
    assert c.read_text() == b
    assert e.read_text() == r
    j = a / "SubheadProj.md"
    j.write_text(
        NL.join(
            [
                "# SubheadProj",
                "",
                "## Next session (start here)",
                "",
                "### 2026-12-26 Latest milestone",
                "- Active item.",
                "",
                "### 2026-12-20 Older milestone",
                "- Archived subheading item.",
                "",
                "## Architecture",
                "Preserved tail.",
                "",
            ]
        ),
    )
    D = _run_t([f, "SubheadProj"], q)
    assert D.returncode == 0
    assert "2026-12-26 Latest milestone" in j.read_text()
    assert "2026-12-20 Older milestone" not in j.read_text()
    assert "2026-12-20 Older milestone" in (a / "SubheadProj - History.md").read_text()
    p = [
        NL.join(
            [
                "# Dup",
                "## Next session (start here)",
                "- **2026-12-26 | A**",
                "## Concept",
                "Text",
                "## Next session (start here) (2026-12-22)",
                "- **2026-12-22 | B**",
                "",
            ]
        ),
        NL.join(
            [
                "# BadOrder",
                "## Next session (start here)",
                "- **2026-12-20 | Older first**",
                "- **2026-12-26 | Newer second**",
                "",
            ]
        ),
        NL.join(
            [
                "# UndatedMix",
                "## Next session (start here)",
                "- **2026-12-26 | Dated**",
                "- **Round 27 Visual Proof Suite (no leading ISO date)**",
                "",
            ]
        ),
        NL.join(
            [
                "# UnclosedFence",
                "## Next session (start here)",
                "- **2026-12-26 | Latest**",
                "  ```python",
                "  x = 1",
                "- **2026-12-20 | Older**",
                "",
            ]
        ),
    ]
    for E, t in enumerate(p):
        af = a / f"Ambig{E}.md"
        af.write_text(t)
        ra = _run_t([f, f"Ambig{E}"], q)
        assert ra.returncode != 0
        assert af.read_text() == t
        assert not (a / f"Ambig{E} - History.md").exists()
    sys.path.insert(0, str(REPO / "lib"))
    import importlib
    import wbvault

    importlib.reload(wbvault)
    crash_topic = a / "CrashTest.md"
    d = a / "CrashTest - History.md"
    crash_orig = NL.join(
        [
            "# CrashTest",
            "## Next session (start here)",
            "- **2026-12-26 | Keep me**",
            "- **2026-12-21 | Archive me once**",
            "## Notes",
            "Keep notes.",
            "",
        ]
    )
    crash_topic.write_text(crash_orig)

    def _concurrent_mutator():
        crash_topic.write_text(crash_orig + "\nConcurrent user line!\n")

    x, v = wbvault.compact_project(
        str(tp / "vault"),
        "CrashTest",
        dry_run=False,
        _before_write_hook=_concurrent_mutator,
    )
    assert x != 0 and "changed" in v.lower()
    assert "Concurrent user line!" in crash_topic.read_text()
    assert not d.exists()
    crash_topic.write_text(crash_orig)

    def _boom_after_history():
        raise RuntimeError("simulated power loss after History.md replace")

    try:
        wbvault.compact_project(
            str(tp / "vault"),
            "CrashTest",
            dry_run=False,
            _after_history_write_hook=_boom_after_history,
        )
        raise AssertionError("expected RuntimeError from crash hook")
    except RuntimeError:
        pass
    assert d.is_file() and "Archive me once" in d.read_text()
    assert crash_topic.read_text() == crash_orig
    A, _ = wbvault.compact_project(str(tp / "vault"), "CrashTest", dry_run=False)
    assert A == 0
    assert d.read_text().count("Archive me once") == 1
    assert "Archive me once" not in crash_topic.read_text()
    assert "Keep me" in crash_topic.read_text()


def test_fast_w3_slice(tmp_path: Path):
    a = _load_script("wbr_fw3", REPO / "bin" / "wb-run")
    h = a.extract_selected_adapter_records(
        'INFO bevy_render::renderer: AdapterInfo { name: "llvmpipe", device_type: Cpu, driver: "llvmpipe", backend: Vulkan }'
    )
    assert (
        a.verify_adapter_records("bevy-lavapipe", h)[0] is True
        and a.verify_adapter_records("bevy-vulkan", h)[0] is False
    )


def test_fast_w5_slice(tmp_path: Path):
    f = tmp_path
    g = f / "mem"
    g.mkdir(mode=0o700)
    (g / "m1.md").write_text(
        "---\nname: Subagent slicing\ntype: feedback\nscope: global\ntags: subagent, worker\n---\nSplit subagent tracks touching >5 files.\n"
    )
    i = _load_script("mi_fw5", REPO / "hooks" / "memory-inject.py")
    with _inproc_env(
        _ec(f),
        {
            "FACTORIO_WB_MEMORY_DIR": str(g),
            "FACTORIO_WB_STATE": str(f / "mst"),
            "WB_REVIEW_SANDBOX": "1",
        },
    ):
        assert i.handle({"event": "prompt", "prompt": "spawn subagent", "session_id": "s1"}) is None
        os.environ.pop("WB_REVIEW_SANDBOX", None)
        assert (
            i.handle({"event": "prompt", "prompt": "spawn subagent", "session_id": "s1"})
            is not None
        )


def test_fast_w6_slice(tmp_path: Path):
    f = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbvault as _wbv

    b = f / "vault"
    (b / "Projects").mkdir(parents=True)
    (b / "Projects/T.md").write_text(
        "# T\n## Next session (start here)\n- **2026-12-27 | Keep**\n  ```md\n  - **2026-12-01 | InsideFence**\n  ```\n- **2026-12-10 | ArchiveMe**\n"
    )
    n, _ = _wbv.compact_project(str(b), "T")
    assert (
        n == 0
        and "InsideFence" in (b / "Projects/T.md").read_text()
        and "ArchiveMe" in (b / "Projects/T - History.md").read_text()
    )


def test_fast_w3_adapter_device_loss_without_second_struct(tmp_path):
    b = _load_script("wbr_r53w3", REPO / "bin" / "wb-run")
    for a in (
        "WARN bevy_render::renderer: Device lost; falling back to software",
        "ERROR wgpu_core::device: Device lost",
        "WARN wgpu_hal::vulkan: Device lost; falling back",
    ):
        c = b.extract_selected_adapter_records(
            'INFO bevy_render::renderer: Selected adapter AdapterInfo { name: "RTX 4080", device_type: DiscreteGpu, backend: Vulkan }\n'
            + a
            + "\n"
        )
        assert b.verify_adapter_records("bevy-vulkan", c)[0] is False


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
    assert len(agents_bytes) <= 2600, f"AGENTS.md exceeds 2600 bytes ({len(agents_bytes)})"
    assert len(agents_text.splitlines()) <= 32, (
        f"AGENTS.md exceeds 32 lines ({len(agents_text.splitlines())})"
    )
    for required_tok in (
        "prototype",
        "release",
        "wb-mode",
        "wb-test",
        "--slice",
        "--verify-receipt",
        "--full",
        "--fast",
        "wb-rm-worktree",
        "wb-worktree-setup",
        "cross-review",
        "wait-for",
        "vault-log",
        "wb-wrap",
        "wb-memory",
        "Voice Profile.md",
    ):
        assert required_tok in agents_text, (
            f"missing required rule token {required_tok!r} in AGENTS.md"
        )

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
        return subprocess.run(
            [str(wb_mode), "get", "--repo", str(rp)], env=e, capture_output=True, text=True
        )

    # Default is prototype everywhere
    for co in (primary, wt_a, wt_b):
        r0 = _mode_get(co)
        assert r0.returncode == 0 and r0.stdout.strip() == "prototype", r0.stdout + r0.stderr

    # Set repo-default to release -> primary, wt_a, and wt_b all inherit release
    r_def = subprocess.run(
        [str(wb_mode), "release", "--repo-default", "--repo", str(primary)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_def.returncode == 0, r_def.stdout + r_def.stderr
    for co in (primary, wt_a, wt_b):
        assert _mode_get(co).stdout.strip() == "release"

    # Setting primary worktree locally to prototype MUST NOT mutate wb-mode-default for wt_a / wt_b
    r_prim_loc = subprocess.run(
        [str(wb_mode), "prototype", "--repo", str(primary)], env=env, capture_output=True, text=True
    )
    assert r_prim_loc.returncode == 0, r_prim_loc.stdout + r_prim_loc.stderr
    assert _mode_get(primary).stdout.strip() == "prototype"
    # Nonexistent child path under primary MUST fail closed without mutating primary's mode (Minor 11)
    r_typo = subprocess.run(
        [str(wb_mode), "release", "--repo", str(primary / "nonexistent-typo")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_typo.returncode == 2 and _mode_get(primary).stdout.strip() == "prototype"
    assert _mode_get(wt_a).stdout.strip() == "release"
    assert _mode_get(wt_b).stdout.strip() == "release"

    # Setting wt_a locally to prototype leaves wt_b on release
    assert (
        subprocess.run(
            [str(wb_mode), "prototype", "--repo", str(wt_a)],
            env=env,
            capture_output=True,
            text=True,
        ).returncode
        == 0
    )
    assert _mode_get(wt_a).stdout.strip() == "prototype"
    assert _mode_get(wt_b).stdout.strip() == "release"

    # Clear wt_a local override -> falls back to repo-default (release)
    assert (
        subprocess.run(
            [str(wb_mode), "clear", "--repo", str(wt_a)], env=env, capture_output=True, text=True
        ).returncode
        == 0
    )
    assert _mode_get(wt_a).stdout.strip() == "release"

    # Env override WB_MODE wins, invalid values & symlinked mode file fail closed (exit 2)
    assert _mode_get(primary, {"WB_MODE": "release"}).stdout.strip() == "release"
    assert _mode_get(primary, {"WB_MODE": "turbo"}).returncode == 2
    assert (
        subprocess.run(
            [str(wb_mode), "turbo", "--repo", str(primary)], env=env, capture_output=True, text=True
        ).returncode
        == 2
    )
    prim_local_file = primary / ".git" / "wb-mode-local"
    prim_local_file.unlink()
    prim_local_file.symlink_to(tmp_path / "outside-target")
    assert _mode_get(primary).returncode == 2
    assert (
        subprocess.run(
            [str(wb_mode), "prototype", "--repo", str(primary)],
            env=env,
            capture_output=True,
            text=True,
        ).returncode
        == 2
    )
    prim_local_file.unlink()

    # 3. wb-status surfaces mode badge on release worktrees and keeps warm latency within budget
    r_st1 = subprocess.run(
        [str(REPO / "bin" / "wb-status")], cwd=str(primary), env=env, capture_output=True, text=True
    )
    assert r_st1.returncode == 0, r_st1.stdout + r_st1.stderr
    assert "mode:release" in r_st1.stdout, r_st1.stdout
    t0 = time.perf_counter()
    r_st2 = subprocess.run(
        [str(REPO / "bin" / "wb-status")], cwd=str(primary), env=env, capture_output=True, text=True
    )
    el_ms = (time.perf_counter() - t0) * 1000.0
    assert r_st2.returncode == 0 and el_ms <= 220.0, (
        f"wb-status warm took {el_ms:.1f}ms: {r_st2.stdout}"
    )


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
    assert hasattr(wbrun, "prepare_cargo_sccache_env"), (
        "prepare_cargo_sccache_env missing in wb-run"
    )

    # Stub rustc that counts invocations and fails on syntax_err.rs
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    rustc_log = tmp_path / "rustc-calls.log"
    fake_rustc = bin_dir / "fake-rustc"
    _stub(
        fake_rustc,
        f'#!/bin/sh\necho "$*" >> {str(rustc_log)!r}\nfor a in "$@"; do [ "$a" = "syntax_err.rs" ] && exit 1; done\nexit 0\n',
    )

    # Stub sccache supporting --show-stats, --start-server (creating real UDS socket), and compiler delegation
    scc_log = tmp_path / "sccache-calls.log"
    fake_sccache = bin_dir / "sccache"
    _stub(
        fake_sccache,
        NL.join(
            [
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
            ]
        ),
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
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert len(results) == 2
    for env_out in results:
        assert env_out.get("RUSTC_WRAPPER") == str(wrapper)
        assert env_out.get("SCCACHE_SERVER_UDS", "").endswith("sccache.sock")

    # Warm probe: already-running server -> must NOT call --start-server again
    before_lines = scc_log.read_text(encoding="utf-8").splitlines()
    env_warm = wbrun.prepare_cargo_sccache_env(dict(base_env))
    after_lines = scc_log.read_text(encoding="utf-8").splitlines()[len(before_lines) :]
    assert env_warm.get("RUSTC_WRAPPER") == str(wrapper)
    assert not any(ln.startswith("--start-server|") for ln in after_lines), after_lines

    # Case B: Genuine compile error delegates through sccache with expected UDS (Minor 10) AND executes fake-rustc ONCE!
    rustc_log.write_text("", encoding="utf-8")
    before_scc_err = len(scc_log.read_text(encoding="utf-8").splitlines())
    r_err = subprocess.run([str(wrapper), str(fake_rustc), "syntax_err.rs"], env=env_warm)
    assert r_err.returncode == 1
    assert len(rustc_log.read_text(encoding="utf-8").splitlines()) == 1
    err_scc_lines = scc_log.read_text(encoding="utf-8").splitlines()[before_scc_err:]
    assert (
        len(err_scc_lines) == 1
        and err_scc_lines[0] == f"{fake_rustc}|{env_warm['SCCACHE_SERVER_UDS']}"
    ), err_scc_lines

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
    env_blk = wbrun.prepare_cargo_sccache_env(
        dict(base_env, FAKE_SCCACHE_MODE="blocked", WB_SCCACHE_RUNTIME_DIR=str(tmp_path / "rt-blk"))
    )
    assert "RUSTC_WRAPPER" not in env_blk

    # Case G (F6): A live listening UDS socket whose --show-stats fails/times out MUST NOT be unlinked!
    live_rt = tmp_path / "rt-live-busy"
    live_rt.mkdir(mode=0o700)
    live_sock_p = live_rt / "sccache.sock"
    busy_srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    busy_srv.bind(str(live_sock_p))
    busy_srv.listen(2)
    try:
        env_busy = wbrun.prepare_cargo_sccache_env(
            dict(base_env, FAKE_SCCACHE_MODE="blocked", WB_SCCACHE_RUNTIME_DIR=str(live_rt))
        )
        assert "RUSTC_WRAPPER" not in env_busy
        assert live_sock_p.exists(), (
            "live listening socket must NEVER be unlinked on --show-stats failure"
        )
    finally:
        busy_srv.close()
        if live_sock_p.exists():
            live_sock_p.unlink()
    rustc_log.write_text("", encoding="utf-8")
    r_direct = subprocess.run(
        [str(wrapper), str(fake_rustc), "ok.rs"],
        env=dict(base_env, SCCACHE_SERVER_UDS=str(tmp_path / "missing.sock")),
    )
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
        + _st.pack("<I", len(jb))
        + b"JSON"
        + jb
        + _st.pack("<I", len(bin_payload))
        + b"BIN\x00"
        + bin_payload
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
        NL.join(
            [
                "[workspace]",
                'resolver = "2"',
                'members = ["crates/core-lib", "crates/game-bevy", "crates/game-viewer"]',
                'default-members = ["crates/core-lib", "crates/game-bevy"]',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (ws / "crates" / "core-lib" / "Cargo.toml").write_text(
        '[package]\nname = "core-lib"\nversion = "0.1.0"\nedition = "2021"\n[features]\nextra_doc_feat = []\n',
        encoding="utf-8",
    )
    (ws / "crates" / "core-lib" / "src" / "lib.rs").write_text(
        NL.join(
            [
                "/// Adds one.",
                "/// ```",
                "/// assert_eq!(core_lib::add_one(2), 3);",
                "/// ```",
                "pub fn add_one(x: i32) -> i32 { x + 1 }",
                "#[cfg(test)] mod t { #[test] fn unit_ok() { assert_eq!(super::add_one(1), 2); } }",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (ws / "crates" / "game-bevy" / "Cargo.toml").write_text(
        NL.join(
            [
                "[package]",
                'name = "game-bevy"',
                'version = "0.1.0"',
                'edition = "2021"',
                "[dependencies]",
                'core-lib = { path = "../core-lib" }',
                "[features]",
                "fast_dev = []",
                "",
            ]
        ),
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
        NL.join(
            [
                "fn main() {}",
                "#[test] fn viewer_unit() {",
                '    if let Ok(p) = std::env::var("VIEWER_RAN_MARKER") { let _ = std::fs::write(p, "ran"); }',
                "    assert_eq!(2 + 2, 4);",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
    )

    real_home = _REAL_HOME
    # Keep nextest coverage without reintroducing the host CLI directory.
    nextest = real_home / ".local/bin/cargo-nextest"
    if nextest.is_file() and os.access(nextest, os.X_OK):
        (h / ".local/bin").mkdir(parents=True, exist_ok=True)
        (h / ".local/bin/cargo-nextest").symlink_to(nextest)
    isolated_cargo_home = tmp_path / "isolated-cargo-home"
    isolated_cargo_home.mkdir(parents=True, exist_ok=True)
    cargo_env = dict(
        env,
        PATH=f"{env['PATH']}:{real_home / '.cargo' / 'bin'}",
        RUSTUP_HOME=str(real_home / ".rustup"),
        CARGO_HOME=str(isolated_cargo_home),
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
    r_fast_pkg = subprocess.run(
        [str(wbrun_bin), "cargo-test", "--fast", "-p", "core-lib"],
        cwd=str(ws),
        env=cargo_env,
        capture_output=True,
        text=True,
    )
    assert r_fast_pkg.returncode == 0, r_fast_pkg.stdout + r_fast_pkg.stderr
    built_execs_pkg = _built_test_execs(tmp_path / "ws-target")
    assert len(built_execs_pkg) == 1 and built_execs_pkg[0].startswith("core_lib-"), built_execs_pkg

    # 1b. --fast workspace default omits fast_dev by default (matching static Bevy cache),
    # and enables fast_dev strictly when WB_CARGO_FAST_DEV=1 is opted in!
    r_fast_ws = subprocess.run(
        [str(wbrun_bin), "cargo-test", "--fast"],
        cwd=str(ws),
        env=dict(cargo_env, EXPECT_FAST_DEV="0"),
        capture_output=True,
        text=True,
    )
    assert r_fast_ws.returncode == 0, r_fast_ws.stdout + r_fast_ws.stderr
    built_execs_ws = _built_test_execs(tmp_path / "ws-target")
    assert any(n.startswith("fast_smoke-") for n in built_execs_ws), built_execs_ws
    assert not any(n.startswith("heavy_extra-") for n in built_execs_ws), built_execs_ws
    assert not any(n.startswith("game_viewer-") for n in built_execs_ws), built_execs_ws
    r_fast_optin = subprocess.run(
        [str(wbrun_bin), "cargo-test", "--fast"],
        cwd=str(ws),
        env=dict(cargo_env, WB_CARGO_FAST_DEV="1", EXPECT_FAST_DEV="1"),
        capture_output=True,
        text=True,
    )
    assert r_fast_optin.returncode == 0, r_fast_optin.stdout + r_fast_optin.stderr

    # 1c. clippy --fast on binary-only package (-p game-viewer) and mixed (-p core-lib -p game-viewer) (F10)
    r_clip_bin = subprocess.run(
        [str(wbrun_bin), "clippy", "--fast", "-p", "game-viewer"],
        cwd=str(ws),
        env=cargo_env,
        capture_output=True,
        text=True,
    )
    assert r_clip_bin.returncode == 0, r_clip_bin.stdout + r_clip_bin.stderr
    r_clip_mix = subprocess.run(
        [str(wbrun_bin), "clippy", "--fast", "-p", "core-lib", "-p", "game-viewer"],
        cwd=str(ws),
        env=cargo_env,
        capture_output=True,
        text=True,
    )
    assert r_clip_mix.returncode == 0, r_clip_mix.stdout + r_clip_mix.stderr

    # 1d. Full wb-run cargo-test verifies actual nextest selection, non-default game-viewer execution, WB_NO_NEXTEST fallback, AND -p/--features doctests (F3 + Minor 2)!
    viewer_marker = tmp_path / "viewer-ran.txt"
    r_full_ok = subprocess.run(
        [str(wbrun_bin), "cargo-test"],
        cwd=str(ws),
        env=dict(cargo_env, VIEWER_RAN_MARKER=str(viewer_marker)),
        capture_output=True,
        text=True,
    )
    assert r_full_ok.returncode == 0, r_full_ok.stdout + r_full_ok.stderr
    assert viewer_marker.is_file() and viewer_marker.read_text(encoding="utf-8") == "ran", (
        "non-default game-viewer must execute in full run"
    )
    full_log_m = [
        tok.split("=", 1)[1] for tok in r_full_ok.stdout.split() if tok.startswith("full_log=")
    ]
    if shutil.which("cargo-nextest", path=cargo_env["PATH"]):
        assert full_log_m and "Nextest run ID" in Path(full_log_m[0]).read_text(encoding="utf-8"), (
            "nextest must actually be used"
        )

    # Exercise WB_NO_NEXTEST=1 fallback independently
    viewer_marker.unlink()
    r_fb_ok = subprocess.run(
        [str(wbrun_bin), "cargo-test"],
        cwd=str(ws),
        env=dict(cargo_env, WB_NO_NEXTEST="1", VIEWER_RAN_MARKER=str(viewer_marker)),
        capture_output=True,
        text=True,
    )
    assert r_fb_ok.returncode == 0 and viewer_marker.is_file(), r_fb_ok.stdout + r_fb_ok.stderr

    # Feature-gated broken doctest with -p core-lib --features extra_doc_feat AND version-qualified -p core-lib@0.1.0 MUST fail!
    (ws / "crates" / "core-lib" / "src" / "lib.rs").write_text(
        NL.join(
            [
                "/// Feature-gated doctest.",
                '#[cfg_attr(feature = "extra_doc_feat", doc = "```\\nassert_eq!(core_lib::add_one(2), 999);\\n```")]',
                "pub fn add_one(x: i32) -> i32 { x + 1 }",
                "#[cfg(test)] mod t { #[test] fn unit_ok() { assert_eq!(super::add_one(1), 2); } }",
                "",
            ]
        ),
        encoding="utf-8",
    )
    assert (
        subprocess.run(
            [str(wbrun_bin), "cargo-test", "-p", "core-lib"],
            cwd=str(ws),
            env=cargo_env,
            capture_output=True,
            text=True,
        ).returncode
        == 0
    )
    # Explicit --lib target MUST NOT append cargo test --doc even when doctest is broken under extra_doc_feat (F3)!
    assert (
        subprocess.run(
            [
                str(wbrun_bin),
                "cargo-test",
                "-p",
                "core-lib",
                "--lib",
                "--features",
                "extra_doc_feat",
            ],
            cwd=str(ws),
            env=cargo_env,
            capture_output=True,
            text=True,
        ).returncode
        == 0
    )
    r_feat_doc_fail = subprocess.run(
        [str(wbrun_bin), "cargo-test", "-p", "core-lib", "--features", "extra_doc_feat"],
        cwd=str(ws),
        env=cargo_env,
        capture_output=True,
        text=True,
    )
    assert r_feat_doc_fail.returncode != 0, (
        "doctest failure under -p core-lib --features extra_doc_feat must propagate!"
    )
    r_ver_doc_fail = subprocess.run(
        [str(wbrun_bin), "cargo-test", "-p", "core-lib@0.1.0", "--features", "extra_doc_feat"],
        cwd=str(ws),
        env=cargo_env,
        capture_output=True,
        text=True,
    )
    assert r_ver_doc_fail.returncode != 0, (
        "doctest failure under version-qualified -p core-lib@0.1.0 must propagate!"
    )

    # Proc-macro crate doctest failure MUST also propagate (F4)!
    (ws / "crates" / "pm-lib" / "src").mkdir(parents=True)
    (ws / "Cargo.toml").write_text(
        NL.join(
            [
                "[workspace]",
                'resolver = "2"',
                'members = ["crates/core-lib", "crates/game-bevy", "crates/game-viewer", "crates/pm-lib"]',
                'default-members = ["crates/core-lib", "crates/game-bevy"]',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (ws / "crates" / "pm-lib" / "Cargo.toml").write_text(
        '[package]\nname = "pm-lib"\nversion = "0.1.0"\nedition = "2021"\n[lib]\nproc-macro = true\n',
        encoding="utf-8",
    )
    (ws / "crates" / "pm-lib" / "src" / "lib.rs").write_text(
        NL.join(
            [
                "extern crate proc_macro;",
                "use proc_macro::TokenStream;",
                "/// ```",
                "/// assert_eq!(1, 2);",
                "/// ```",
                "#[proc_macro] pub fn my_pm(input: TokenStream) -> TokenStream { input }",
                "",
            ]
        ),
        encoding="utf-8",
    )
    assert (
        subprocess.run(
            [str(wbrun_bin), "clippy", "--fast", "-p", "pm-lib"],
            cwd=str(ws),
            env=cargo_env,
            capture_output=True,
            text=True,
        ).returncode
        == 0
    )
    assert (
        subprocess.run(
            [str(wbrun_bin), "cargo-test", "-p", "pm-lib"],
            cwd=str(ws),
            env=cargo_env,
            capture_output=True,
            text=True,
        ).returncode
        != 0
    )

    # Round-2 regressions:
    # (a) Member --manifest-path crates/core-lib/Cargo.toml in full mode MUST NOT inject --workspace (sibling pm-lib has broken doctest!)
    r_member_mp = subprocess.run(
        [
            str(wbrun_bin),
            "cargo-test",
            "--manifest-path",
            str(ws / "crates" / "core-lib" / "Cargo.toml"),
        ],
        cwd=str(ws),
        env=cargo_env,
        capture_output=True,
        text=True,
    )
    assert r_member_mp.returncode == 0, r_member_mp.stdout + r_member_mp.stderr

    # (b) --fast --workspace --exclude game-bevy strips workspace/exclude selectors and skips excluded game-bevy in both clippy & cargo-test!
    orig_bevy_lib = (ws / "crates" / "game-bevy" / "src" / "lib.rs").read_text(encoding="utf-8")
    (ws / "crates" / "game-bevy" / "src" / "lib.rs").write_text(
        'compile_error!("excluded game-bevy must not compile");\n', encoding="utf-8"
    )
    try:
        r_excl_clip = subprocess.run(
            [str(wbrun_bin), "clippy", "--fast", "--workspace", "--exclude", "game-bevy"],
            cwd=str(ws),
            env=cargo_env,
            capture_output=True,
            text=True,
        )
        assert r_excl_clip.returncode == 0, r_excl_clip.stdout + r_excl_clip.stderr
        r_excl_test = subprocess.run(
            [str(wbrun_bin), "cargo-test", "--fast", "--workspace", "--exclude", "game-bevy"],
            cwd=str(ws),
            env=cargo_env,
            capture_output=True,
            text=True,
        )
        assert r_excl_test.returncode == 0, r_excl_test.stdout + r_excl_test.stderr
        # Wildcard --exclude "game-*" and version-qualified -p core-lib@0.1.0 in --fast (F3), custom --profile (F2), and 0-unit-test pm-lib under nextest --no-tests=pass (F4)!
        r_glob_clip = subprocess.run(
            [str(wbrun_bin), "clippy", "--fast", "--workspace", "--exclude", "game-*"],
            cwd=str(ws),
            env=cargo_env,
            capture_output=True,
            text=True,
        )
        assert r_glob_clip.returncode == 0, r_glob_clip.stdout + r_glob_clip.stderr
        r_glob_test = subprocess.run(
            [str(wbrun_bin), "cargo-test", "--fast", "--workspace", "--exclude", "game-*"],
            cwd=str(ws),
            env=cargo_env,
            capture_output=True,
            text=True,
        )
        assert r_glob_test.returncode == 0, r_glob_test.stdout + r_glob_test.stderr
    finally:
        (ws / "crates" / "game-bevy" / "src" / "lib.rs").write_text(orig_bevy_lib, encoding="utf-8")
    r_ver_fast = subprocess.run(
        [str(wbrun_bin), "cargo-test", "--fast", "-p", "core-lib@0.1.0"],
        cwd=str(ws),
        env=cargo_env,
        capture_output=True,
        text=True,
    )
    assert r_ver_fast.returncode == 0, r_ver_fast.stdout + r_ver_fast.stderr
    r_zero_nx = subprocess.run(
        [str(wbrun_bin), "cargo-test", "--fast", "-p", "pm-lib"],
        cwd=str(ws),
        env=cargo_env,
        capture_output=True,
        text=True,
    )
    assert r_zero_nx.returncode == 0, r_zero_nx.stdout + r_zero_nx.stderr
    (ws / "Cargo.toml").write_text(
        (ws / "Cargo.toml").read_text(encoding="utf-8")
        + '\n[profile.quicktest]\ninherits = "test"\n',
        encoding="utf-8",
    )
    r_prof = subprocess.run(
        [str(wbrun_bin), "cargo-test", "-p", "core-lib", "--profile", "quicktest"],
        cwd=str(ws),
        env=cargo_env,
        capture_output=True,
        text=True,
    )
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
    assert (
        subprocess.run(
            [str(pinsync_bin), "--repo", str(prepo)], env=env, capture_output=True
        ).returncode
        == 2
    )
    assert (
        subprocess.run(
            [str(pinsync_bin), "--repo", str(prepo), "--check"], env=env, capture_output=True
        ).returncode
        == 0
    )

    # Unapproved drift on b.glb blocks --paths glb/a.glb!
    glb_a_v2 = _make_glb_bytes({"asset": {"version": "2.0"}}, b"AAAA_V2!")
    glb_b_drift = _make_glb_bytes({"asset": {"version": "2.0"}}, b"UNAPPROVED_DRIFT")
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_a_v2)
    (prepo / "assets" / "glb" / "b.glb").write_bytes(glb_b_drift)
    r_drift = subprocess.run(
        [str(pinsync_bin), "--repo", str(prepo), "--paths", "assets/glb/a.glb"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_drift.returncode == 2 and "b.glb" in r_drift.stderr, r_drift.stderr

    # Restore b.glb -> --paths assets/glb/a.glb succeeds cleanly
    (prepo / "assets" / "glb" / "b.glb").write_bytes(glb_b)
    r_sync_ok = subprocess.run(
        [str(pinsync_bin), "--repo", str(prepo), "--paths", "assets/glb/a.glb"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_sync_ok.returncode == 0, r_sync_ok.stderr
    assert _hl.sha256(glb_a_v2).hexdigest() in pin_file.read_text(encoding="utf-8")

    # Preview-marked GLB (including > 8 MiB oversized JSON chunk! F2) is hard-rejected by BOTH wb-pin-sync AND wbverify!
    glb_preview_big = _make_glb_bytes(
        {
            "asset": {
                "version": "2.0",
                "extras": {"wb_fast_dev_preview": True, "pad": "P" * (9 * 1024 * 1024)},
            }
        },
        b"PREV",
    )
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_preview_big)
    r_prev = subprocess.run(
        [str(pinsync_bin), "--repo", str(prepo), "--paths", "assets/glb/a.glb"],
        env=env,
        capture_output=True,
        text=True,
    )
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
    assert (
        subprocess.run(
            [str(pinsync_bin), "--repo", str(prepo), "--paths", "assets/glb/a.glb"],
            env=env,
            capture_output=True,
        ).returncode
        == 2
    )
    pin_file.write_text(
        f"{_hl.sha256(corrupt_glb).hexdigest()}  glb/a.glb\n{_hl.sha256(glb_b).hexdigest()}  glb/b.glb\n",
        encoding="utf-8",
    )
    _gac(prepo, env, "sneak corrupt glb", ".")
    vres_corrupt = _wbv.verify_committed_tree_manifests(str(prepo), rev="HEAD", verify_hashes=True)
    assert not vres_corrupt["ok"] and any(
        "failed preview-marker inspection" in err for err in vres_corrupt["errors"]
    ), vres_corrupt

    # --staged hashes staged index blob cleanly, rejects unstaged drift, rejects staged deletion (F7), and handles wildcard pathspecs literally (F8)
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_a_v2)
    _g(rg, prepo, env, "add", "assets/glb/a.glb")
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_a)  # unstaged drift vs index!
    assert (
        subprocess.run(
            [str(pinsync_bin), "--repo", str(prepo), "--staged"], env=env, capture_output=True
        ).returncode
        == 2
    )
    (prepo / "assets" / "glb" / "a.glb").write_bytes(glb_a_v2)
    assert (
        subprocess.run(
            [str(pinsync_bin), "--repo", str(prepo), "--staged"], env=env, capture_output=True
        ).returncode
        == 0
    )
    _gac(prepo, env, "clean v2", ".")
    assert _wbv.verify_committed_tree_manifests(str(prepo), rev="HEAD", verify_hashes=True)["ok"]

    # Staged deletion of pinned b.glb fails closed even if working-tree manifest was edited unstaged (F5 + F7)
    _g(rg, prepo, env, "rm", "-q", "assets/glb/b.glb")
    r_del = subprocess.run(
        [str(pinsync_bin), "--repo", str(prepo), "--staged"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_del.returncode == 2 and "b.glb" in r_del.stderr, r_del.stderr
    pin_file.write_text(f"{_hl.sha256(glb_a_v2).hexdigest()}  glb/a.glb\n", encoding="utf-8")
    r_del_unstaged_m = subprocess.run(
        [str(pinsync_bin), "--repo", str(prepo), "--staged"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_del_unstaged_m.returncode == 2 and "unstaged" in r_del_unstaged_m.stderr.lower(), (
        r_del_unstaged_m.stderr
    )
    _g(rg, prepo, env, "reset", "-q", "--hard", "HEAD")

    # Unrelated partially-staged file outside pinned set MUST NOT block --staged (Minor 9)
    (prepo / "README.md").write_text("v1\n", encoding="utf-8")
    _g(rg, prepo, env, "add", "README.md")
    (prepo / "README.md").write_text("v2-unstaged\n", encoding="utf-8")
    assert (
        subprocess.run(
            [str(pinsync_bin), "--repo", str(prepo), "--staged"], env=env, capture_output=True
        ).returncode
        == 0
    )
    _g(rg, prepo, env, "reset", "-q", "HEAD", "README.md")
    (prepo / "README.md").unlink()

    # Wildcard filename `[a].glb` with --staged --add-new does NOT expand to `a.glb` (F8)
    glb_wild = _make_glb_bytes({"asset": {"version": "2.0"}}, b"WILD")
    (prepo / "assets" / "glb" / "[a].glb").write_bytes(glb_wild)
    _g(rg, prepo, env, "add", ":(literal)assets/glb/[a].glb")
    assert (
        subprocess.run(
            [str(pinsync_bin), "--repo", str(prepo), "--staged", "--add-new"],
            env=env,
            capture_output=True,
        ).returncode
        == 0
    )
    _g(rg, prepo, env, "add", "assets/SHA256SUMS.pinned")
    _g(rg, prepo, env, "commit", "-q", "-m", "add literal [a].glb")
    assert "[a].glb" in pin_file.read_text(encoding="utf-8")
    assert _wbv.verify_committed_tree_manifests(str(prepo), rev="HEAD", verify_hashes=True)["ok"]

    # Self-pinning the manifest itself MUST be rejected in --paths --add-new AND manifest parsing!
    pin_before_self = pin_file.read_text(encoding="utf-8")
    r_self_pin = subprocess.run(
        [
            str(pinsync_bin),
            "--repo",
            str(prepo),
            "--paths",
            "assets/SHA256SUMS.pinned",
            "--add-new",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_self_pin.returncode == 2 and pin_file.read_text(encoding="utf-8") == pin_before_self, (
        r_self_pin.stderr
    )

    # Staged deletion of the manifest itself (`git rm --cached assets/SHA256SUMS.pinned` while file remains on disk) MUST fail closed!
    _g(rg, prepo, env, "rm", "-q", "--cached", "assets/SHA256SUMS.pinned")
    assert pin_file.is_file()
    r_rm_cached_m = subprocess.run(
        [str(pinsync_bin), "--repo", str(prepo), "--staged"],
        env=env,
        capture_output=True,
        text=True,
    )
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
        NL.join(
            [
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
                '    sys.stderr.write(\'bevy_render::renderer: AdapterInfo { name: "llvmpipe (LLVM 19)", vendor: 0, device: 0, device_type: Cpu, driver: "llvmpipe", driver_info: "Mesa", backend: Vulkan }\\n\')',
                "else:",
                '    sys.stderr.write(\'bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX 2000 Ada", vendor: 4318, device: 1, device_type: DiscreteGpu, driver: "NVIDIA", driver_info: "595", backend: Vulkan }\\n\')',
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
            ]
        ),
    )
    venv = dict(
        env,
        WB_VIEWER_RUNTIME_DIR=str(v_rt),
        WB_PREVIEW_OVERLAY_ROOT=str(v_ov),
        WB_VIEWER_BIN=str(fake_daemon),
    )
    try:
        ov1 = subprocess.run(
            [str(viewer_bin), "overlay-dir", "--repo", str(prepo)],
            env=venv,
            capture_output=True,
            text=True,
        )
        ov2 = subprocess.run(
            [str(viewer_bin), "overlay-dir", "--repo", str(wt2)],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert ov1.returncode == 0 and ov2.returncode == 0
        ov1_p, ov2_p = Path(ov1.stdout.strip()), Path(ov2.stdout.strip())
        assert ov1_p != ov2_p and (ov1_p.stat().st_mode & 0o077) == 0
        (ov1_p / "iron_ingot.glb").write_bytes(b"preview1")
        assert (
            subprocess.run(
                [str(viewer_bin), "clear-overlay", "--repo", str(prepo)],
                env=venv,
                capture_output=True,
            ).returncode
            == 0
        )
        assert not (ov1_p / "iron_ingot.glb").exists()

        # Software adapter daemon MUST be rejected fail-closed (F4)!
        r_sw = subprocess.run(
            [str(viewer_bin), "start", "--repo", str(wt2)],
            env=dict(venv, FAKE_VIEWER_ADAPTER="software"),
            capture_output=True,
            text=True,
        )
        assert r_sw.returncode == 2 and "UNVERIFIED-ADAPTER" in r_sw.stderr, r_sw.stderr

        out_png = tmp_path / "shot08.png"
        # Symlink --out destination MUST be rejected without overwriting symlink target (F9)!
        precious = tmp_path / "precious.txt"
        precious.write_text("KEEP_ME\n", encoding="utf-8")
        sym_out = tmp_path / "sym_shot.png"
        sym_out.symlink_to(precious)
        r_sym_out = subprocess.run(
            [str(viewer_bin), "shot", "08", "--out", str(sym_out), "--repo", str(prepo)],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert r_sym_out.returncode == 2 and precious.read_text(encoding="utf-8") == "KEEP_ME\n"

        r_shot1 = subprocess.run(
            [
                str(viewer_bin),
                "shot",
                "08",
                "--res",
                "800p",
                "--out",
                str(out_png),
                "--repo",
                str(prepo),
            ],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert r_shot1.returncode == 0 and out_png.is_file(), r_shot1.stdout + r_shot1.stderr
        st1 = json.loads(
            subprocess.check_output(
                [str(viewer_bin), "status", "--json", "--repo", str(prepo)], env=venv, text=True
            )
        )
        pid1 = st1["pid"]

        # Daemon returning ok:True without writing new bytes OR writing corrupt-IDAT PNG MUST fail even when old out_png exists (F9 + Minor 8)!
        r_noop = subprocess.run(
            [str(viewer_bin), "shot", "noop_write", "--out", str(out_png), "--repo", str(prepo)],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert r_noop.returncode != 0
        r_corrupt_png = subprocess.run(
            [str(viewer_bin), "shot", "corrupt_idat", "--out", str(out_png), "--repo", str(prepo)],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert r_corrupt_png.returncode != 0
        good_png_bytes = out_png.read_bytes()
        r_empty_idat = subprocess.run(
            [
                str(viewer_bin),
                "shot",
                "empty_zlib_idat",
                "--out",
                str(out_png),
                "--repo",
                str(prepo),
            ],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert r_empty_idat.returncode != 0 and out_png.read_bytes() == good_png_bytes

        # Direct unit test of forged _peer_pid when SO_PEERCRED verification fails (F1)!
        wbv_cli_mod = _load_script("wbviewer_f1", viewer_bin)
        innocent_proc = subprocess.Popen(["/bin/sleep", "30"])
        forged_sock_dir = tmp_path / "forged-rt"
        forged_sock_dir.mkdir(mode=0o700)
        forged_sock = forged_sock_dir / "f.sock"
        fsrv = subprocess.Popen(
            [
                _sys.executable,
                "-c",
                NL.join(
                    [
                        "import json, socket, sys",
                        f"sp = {str(forged_sock)!r}",
                        "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)",
                        "s.bind(sp); s.listen(2)",
                        "c, _ = s.accept()",
                        "c.recv(1024)",
                        f"c.sendall((json.dumps({{'ok': True, 'pid': {innocent_proc.pid}, '_peer_pid': {innocent_proc.pid}}}) + '\\n').encode())",
                        "c.close(); s.close()",
                    ]
                ),
            ]
        )
        try:
            deadline_fs = _tm.monotonic() + 3.0
            while not forged_sock.exists() and _tm.monotonic() < deadline_fs:
                _tm.sleep(0.02)
            # Simulate SO_PEERCRED reporting different UID -> _uds_rpc_detailed must reject before trusting forged _peer_pid!
            orig_getuid = wbv_cli_mod.os.getuid
            wbv_cli_mod.os.getuid = lambda: orig_getuid() + 1
            try:
                st_f, doc_f, kpid_f = wbv_cli_mod._uds_rpc_detailed(
                    str(forged_sock), {"op": "ping"}, timeout_s=1.0
                )
            finally:
                wbv_cli_mod.os.getuid = orig_getuid
            assert st_f == "busy" and doc_f is None and kpid_f is None
            assert innocent_proc.poll() is None, "forged PID must never be signaled"
        finally:
            innocent_proc.kill()
            innocent_proc.wait()
            fsrv.kill()
            fsrv.wait()

        # Round-2 regressions on wb-viewer:
        # (a) Daemon unlinking socket on shutdown while staying alive + failed pidfd acquisition (EMFILE) MUST fail closed!
        linger_sock = forged_sock_dir / "linger.sock"
        lsrv = subprocess.Popen(
            [
                _sys.executable,
                "-c",
                NL.join(
                    [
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
                    ]
                ),
            ]
        )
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
            assert not confirmed_ok and not pidfd_called[0] and lsrv.poll() is None, (
                "must never fall back to PID-based pidfd_open and must fail closed"
            )
        finally:
            lsrv.kill()
            lsrv.wait()

        # (b) Drip-feeding or >1 MiB oversized RPC responses MUST abort via monotonic deadline / size cap!
        big_sock = forged_sock_dir / "big.sock"
        bsrv = subprocess.Popen(
            [
                _sys.executable,
                "-c",
                NL.join(
                    [
                        "import socket",
                        f"sp = {str(big_sock)!r}",
                        "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)",
                        "s.bind(sp); s.listen(2)",
                        "c, _ = s.accept()",
                        "c.recv(1024)",
                        "c.sendall(b'A' * (1200 * 1024))",
                        "c.close(); s.close()",
                    ]
                ),
            ]
        )
        try:
            dl_bs = _tm.monotonic() + 3.0
            while not big_sock.exists() and _tm.monotonic() < dl_bs:
                _tm.sleep(0.02)
            st_big, doc_big, _ = wbv_cli_mod._uds_rpc_detailed(
                str(big_sock), {"op": "ping"}, timeout_s=1.0
            )
            assert st_big == "busy" and doc_big is None
        finally:
            bsrv.kill()
            bsrv.wait()

        # Error propagation from rolled-back WESL error without killing daemon
        r_bad = subprocess.run(
            [
                str(viewer_bin),
                "shot",
                "bad_shader",
                "--out",
                str(tmp_path / "bad.png"),
                "--repo",
                str(prepo),
            ],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert r_bad.returncode != 0 and "rolled back" in r_bad.stderr.lower()

        # Pre-existing OR mid-run concurrently created unowned shot08_board directory MUST NOT be deleted (F1 + F7)!
        unowned_board = tmp_path / "shot08_board"
        unowned_board.mkdir()
        (unowned_board / "user_notes.md").write_text("DO_NOT_DELETE\n", encoding="utf-8")
        r_unowned = subprocess.run(
            [
                str(viewer_bin),
                "shot",
                "08",
                "--res",
                "1080p",
                "--board",
                "--out",
                str(out_png),
                "--repo",
                str(prepo),
            ],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert (
            r_unowned.returncode != 0
            and (unowned_board / "user_notes.md").read_text(encoding="utf-8") == "DO_NOT_DELETE\n"
        )
        shutil.rmtree(unowned_board)

        race_board_gen = tmp_path / "race-art-board"
        _stub(
            race_board_gen,
            NL.join(
                [
                    "#!/usr/bin/env python3",
                    "import os, sys",
                    "out_idx = sys.argv.index('--out') + 1",
                    "stage_out = sys.argv[out_idx]",
                    "os.makedirs(stage_out, exist_ok=True)",
                    "open(os.path.join(stage_out, 'contact.png'), 'wb').write(b'ok')",
                    f"ub = {str(unowned_board)!r}",
                    "os.makedirs(ub, exist_ok=True)",
                    "open(os.path.join(ub, 'midrun.txt'), 'w').write('KEEP_RACE\\n')",
                ]
            ),
        )
        try:
            wbv_cli_mod._generate_owned_board(str(race_board_gen), str(out_png), str(unowned_board))
            raise AssertionError(
                "expected ValueError when unowned board_out appears mid-generation"
            )
        except ValueError:
            pass
        assert (unowned_board / "midrun.txt").read_text(encoding="utf-8") == "KEEP_RACE\n"
        shutil.rmtree(unowned_board)

        # Touch binary mtime -> wb-viewer automatically restarts stale daemon, and --board generates owned wb-art-board contact.png (and replaces owned board on second call)!
        now_ns = _tm.time_ns() + 5_000_000_000
        os.utime(fake_daemon, ns=(now_ns, now_ns))
        r_shot2 = subprocess.run(
            [
                str(viewer_bin),
                "shot",
                "08",
                "--res",
                "1080p",
                "--board",
                "--out",
                str(out_png),
                "--repo",
                str(prepo),
            ],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert r_shot2.returncode == 0, r_shot2.stdout + r_shot2.stderr
        assert (tmp_path / "shot08_board" / "contact.png").is_file()
        assert (tmp_path / "shot08_board" / ".wb-viewer-board-owned").is_file()
        r_shot3 = subprocess.run(
            [
                str(viewer_bin),
                "shot",
                "08",
                "--res",
                "1080p",
                "--json",
                "--board",
                "--out",
                str(out_png),
                "--repo",
                str(prepo),
            ],
            env=venv,
            capture_output=True,
            text=True,
        )
        assert r_shot3.returncode == 0
        shot3_doc = json.loads(r_shot3.stdout)
        assert shot3_doc["path"] == str(out_png) and Path(shot3_doc["path"]).is_file()
        st2 = json.loads(
            subprocess.check_output(
                [str(viewer_bin), "status", "--json", "--repo", str(prepo)], env=venv, text=True
            )
        )
        assert st2["pid"] != pid1, "daemon must restart when binary mtime changes"
    finally:
        subprocess.run(
            [str(viewer_bin), "stop", "--repo", str(prepo)], env=venv, capture_output=True
        )
        subprocess.run([str(viewer_bin), "stop", "--repo", str(wt2)], env=venv, capture_output=True)


def test_w1_2_sccache_basedirs_bevy_gpu_lock_cargo_debug_and_wbconf_markers(
    tmp_path: Path, monkeypatch
):
    import fcntl as _fcntl
    import sys as _sys
    import threading as _th
    import time as _tm

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbconf as _wbc

    wbrun_path = REPO / "bin" / "wb-run"
    wbrun = _load_script("wbrun_w1_2", wbrun_path)
    wrapper = REPO / "bin" / "wb-rustc-wrapper"

    # 1. prepare_cargo_sccache_env sets SCCACHE_BASEDIRS_GIT_ROOT=1 + SCCACHE_CACHE_SIZE=20G
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    scc_env_dump = tmp_path / "sccache-start-env.json"
    fake_sccache = bin_dir / "sccache"
    _stub(
        fake_sccache,
        NL.join(
            [
                "#!/usr/bin/env python3",
                "import json, os, socket, sys",
                "uds = os.environ.get('SCCACHE_SERVER_UDS', '')",
                "cmd = sys.argv[1] if len(sys.argv) > 1 else ''",
                "if cmd == '--show-stats':",
                "    sys.exit(0 if (uds and os.path.exists(uds + '.live')) else 1)",
                "if cmd == '--start-server':",
                f"    open({str(scc_env_dump)!r}, 'w').write(json.dumps({{'basedirs': os.environ.get('SCCACHE_BASEDIRS_GIT_ROOT'), 'size': os.environ.get('SCCACHE_CACHE_SIZE')}}))",
                "    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)",
                "    s.bind(uds); s.close()",
                "    open(uds + '.live', 'w').close()",
                "    sys.exit(0)",
                "os.execvp(sys.argv[1], sys.argv[1:])",
                "",
            ]
        ),
    )
    rt_dir = tmp_path / "scc-rt"
    rt_dir.mkdir(mode=0o700)
    base_env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "XDG_RUNTIME_DIR": str(rt_dir),
        "SCCACHE_DIR": str(tmp_path / "scc-cache"),
        "WB_RUSTC_WRAPPER": str(wrapper),
        "HOME": str(tmp_path / "home"),
    }
    (tmp_path / "home").mkdir()
    out_env = wbrun.prepare_cargo_sccache_env(dict(base_env))
    assert out_env.get("RUSTC_WRAPPER") == str(wrapper)
    assert out_env.get("SCCACHE_BASEDIRS_GIT_ROOT") == "1"
    assert out_env.get("SCCACHE_CACHE_SIZE") == "20G"
    started_doc = json.loads(scc_env_dump.read_text(encoding="utf-8"))
    assert started_doc == {"basedirs": "1", "size": "20G"}
    out_override = wbrun.prepare_cargo_sccache_env(dict(base_env, SCCACHE_BASEDIRS_GIT_ROOT="0"))
    assert out_override.get("SCCACHE_BASEDIRS_GIT_ROOT") == "0"

    # 2. _scope_cargo_debug checks default ~/.cargo/config.toml and drops CARGO_PROFILE_DEV_PACKAGE_WILDCARD_DEBUG
    empty_ws = tmp_path / "empty-cargo-ws"
    empty_ws.mkdir()
    monkeypatch.chdir(empty_ws)
    scoped_default: dict = {"HOME": str(tmp_path / "home")}
    wbrun._scope_cargo_debug(scoped_default)
    assert scoped_default.get("CARGO_PROFILE_DEV_DEBUG") == "line-tables-only"
    assert "CARGO_PROFILE_DEV_PACKAGE_WILDCARD_DEBUG" not in scoped_default

    home_cargo_cfg = tmp_path / "home" / ".cargo" / "config.toml"
    home_cargo_cfg.parent.mkdir(parents=True, exist_ok=True)
    home_cargo_cfg.write_text("[profile.dev]\ndebug = 2\n", encoding="utf-8")
    scoped_home_override: dict = {"HOME": str(tmp_path / "home")}
    wbrun._scope_cargo_debug(scoped_home_override)
    assert "CARGO_PROFILE_DEV_DEBUG" not in scoped_home_override
    assert "CARGO_PROFILE_DEV_PACKAGE_WILDCARD_DEBUG" not in scoped_home_override
    home_cargo_cfg.unlink()

    # 3. cmd_bevy with cargo invokes BOTH prepare_cargo_sccache_env AND _scope_cargo_debug,
    # and bevy-vulkan serializes concurrent hardware runs via 0700 vulkan.lock flock!
    cargo_capture = tmp_path / "bevy-cargo-env.json"
    gpu_trace = tmp_path / "gpu-trace.jsonl"
    fake_cargo = bin_dir / "cargo"
    _stub(
        fake_cargo,
        NL.join(
            [
                "#!/usr/bin/env python3",
                "import json, os, sys, time",
                "t_enter = time.monotonic()",
                "sleep_s = float(os.environ.get('FAKE_GPU_SLEEP', '0'))",
                "if sleep_s > 0: time.sleep(sleep_s)",
                "t_exit = time.monotonic()",
                f"open({str(cargo_capture)!r}, 'w').write(json.dumps({{",
                "    'RUSTC_WRAPPER': os.environ.get('RUSTC_WRAPPER'),",
                "    'SCCACHE_BASEDIRS_GIT_ROOT': os.environ.get('SCCACHE_BASEDIRS_GIT_ROOT'),",
                "    'CARGO_PROFILE_DEV_DEBUG': os.environ.get('CARGO_PROFILE_DEV_DEBUG'),",
                "    'HAS_WILDCARD_KEY': ('CARGO_PROFILE_DEV_PACKAGE_WILDCARD_DEBUG' in os.environ),",
                "}))",
                f"with open({str(gpu_trace)!r}, 'a', encoding='utf-8') as tf:",
                "    tf.write(json.dumps({'pid': os.getpid(), 'enter': t_enter, 'exit': t_exit}) + '\\n')",
                "if os.environ.get('FAKE_BEVY_MODE') == 'vulkan':",
                '    print(\'INFO bevy_render::renderer: AdapterInfo { name: "NVIDIA RTX 2000 Ada", vendor: 4318, device: 1, device_type: DiscreteGpu, driver: "NVIDIA", driver_info: "595", backend: Vulkan }\')',
                "else:",
                '    print(\'INFO bevy_render::renderer: AdapterInfo { name: "llvmpipe (LLVM 19)", vendor: 0, device: 0, device_type: Cpu, driver: "llvmpipe", driver_info: "Mesa", backend: Vulkan }\')',
                "sys.exit(0)",
                "",
            ]
        ),
    )
    gpu_lock_dir = tmp_path / "gpu-lock-rt"
    log_d = tmp_path / "wb-logs"
    log_d.mkdir(mode=0o700)
    bevy_env = dict(
        base_env,
        WB_LOG_DIR=str(log_d),
        WB_GPU_LOCK_DIR=str(gpu_lock_dir),
        FAKE_BEVY_MODE="lavapipe",
    )
    r_lp = subprocess.run(
        [str(wbrun_path), "bevy-lavapipe", "--", str(fake_cargo), "run"],
        cwd=str(empty_ws),
        env=bevy_env,
        capture_output=True,
        text=True,
    )
    assert r_lp.returncode == 0, r_lp.stdout + r_lp.stderr
    cap_doc = json.loads(cargo_capture.read_text(encoding="utf-8"))
    assert cap_doc == {
        "RUSTC_WRAPPER": str(wrapper),
        "SCCACHE_BASEDIRS_GIT_ROOT": "1",
        "CARGO_PROFILE_DEV_DEBUG": "line-tables-only",
        "HAS_WILDCARD_KEY": False,
    }

    # Concurrent bevy-vulkan runs serialize strictly without overlap and enforce 0700 lock dir
    gpu_trace.write_text("", encoding="utf-8")
    vk_env = dict(bevy_env, FAKE_BEVY_MODE="vulkan", FAKE_GPU_SLEEP="0.22")
    rc_pair: list[int] = []

    def _run_vk():
        p = subprocess.run(
            [str(wbrun_path), "bevy-vulkan", "--", str(fake_cargo), "run"],
            cwd=str(empty_ws),
            env=vk_env,
            capture_output=True,
            text=True,
        )
        rc_pair.append(p.returncode)

    th1, th2 = _th.Thread(target=_run_vk), _th.Thread(target=_run_vk)
    th1.start()
    th2.start()
    th1.join()
    th2.join()
    assert rc_pair == [0, 0]
    assert (gpu_lock_dir.stat().st_mode & 0o077) == 0
    assert (gpu_lock_dir / "vulkan.lock").is_file()
    spans = [json.loads(ln) for ln in gpu_trace.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(spans) == 2
    spans.sort(key=lambda d: d["enter"])
    assert spans[1]["enter"] >= spans[0]["exit"] - 0.005, spans

    # Holding vulkan.lock externally honors --timeout (exit 124), while WB_NO_GPU_LOCK=1 bypasses lock
    with open(gpu_lock_dir / "vulkan.lock", "r+b") as lfh:
        _fcntl.flock(lfh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        try:
            r_to = subprocess.run(
                [str(wbrun_path), "bevy-vulkan", "--timeout", "0.18", "--", str(fake_cargo), "run"],
                cwd=str(empty_ws),
                env=dict(bevy_env, FAKE_BEVY_MODE="vulkan"),
                capture_output=True,
                text=True,
            )
            assert r_to.returncode == 124 and "TIMEOUT" in r_to.stdout, r_to.stdout + r_to.stderr
            r_nolock = subprocess.run(
                [str(wbrun_path), "bevy-vulkan", "--timeout", "2", "--", str(fake_cargo), "run"],
                cwd=str(empty_ws),
                env=dict(bevy_env, FAKE_BEVY_MODE="vulkan", WB_NO_GPU_LOCK="1"),
                capture_output=True,
                text=True,
            )
            assert r_nolock.returncode == 0, r_nolock.stdout + r_nolock.stderr
        finally:
            _fcntl.flock(lfh.fileno(), _fcntl.LOCK_UN)

    # 4. wbconf: v2 range-bound review marker, Orca linked-worktree trust, and declarative .wb.toml validation
    rg = REAL_GIT
    t_home = tmp_path / "wbconf-home"
    code_root = t_home / "code"
    code_root.mkdir(parents=True)
    cfg_p = t_home / "config.json"
    cfg_p.write_text(json.dumps({"code_dir": str(code_root)}), encoding="utf-8")
    state_p = t_home / "state"
    monkeypatch.setenv("WB_CONFIG", str(cfg_p))
    monkeypatch.setenv("WB_STATE", str(state_p))

    prim_repo = code_root / "skyrepo"
    prim_repo.mkdir()
    g_env = _ec(t_home)
    _g(rg, prim_repo, g_env, "init", "-q", "-b", "main")
    _g(rg, prim_repo, g_env, "config", "user.email", "t@example.invalid")
    _g(rg, prim_repo, g_env, "config", "user.name", "T")
    (prim_repo / ".wb.toml").write_text('integration_branch = "main"\n', encoding="utf-8")
    _gac(prim_repo, g_env, "init primary", ".")

    orca_wt = tmp_path / "orca" / "workspaces" / "skyrepo" / "wt-feat"
    orca_wt.parent.mkdir(parents=True)
    _g(rg, prim_repo, g_env, "worktree", "add", "-q", "-b", "wt-feat", str(orca_wt), "main")

    ext_untrusted = tmp_path / "external" / "untrusted"
    ext_untrusted.mkdir(parents=True)
    _g(rg, ext_untrusted, g_env, "init", "-q", "-b", "main")
    (ext_untrusted / ".wb.toml").write_text('integration_branch = "main"\n', encoding="utf-8")

    spoof_repo = tmp_path / "external" / "spoofed"
    spoof_repo.mkdir(parents=True)
    (spoof_repo / ".git").write_text(f"gitdir: {prim_repo / '.git'}\n", encoding="utf-8")
    (spoof_repo / ".wb.toml").write_text('integration_branch = "main"\n', encoding="utf-8")

    spoof_wt_repo = tmp_path / "external" / "spoofed-wt"
    spoof_wt_repo.mkdir(parents=True)
    (spoof_wt_repo / ".git").write_text(
        f"gitdir: {prim_repo / '.git' / 'worktrees' / 'wt-feat'}\n", encoding="utf-8"
    )

    assert _wbc.is_trusted_repo(prim_repo) is True
    assert _wbc.is_trusted_repo(orca_wt) is True
    assert _wbc.trusted_integration_branch(orca_wt) == "main"
    assert _wbc.is_trusted_repo(ext_untrusted) is False
    assert _wbc.trusted_integration_branch(ext_untrusted) is None
    assert _wbc.is_trusted_repo(spoof_repo) is False
    assert _wbc.is_trusted_repo(spoof_wt_repo) is False

    cdir = _wbc.git_common_dir(orca_wt)
    assert cdir is not None
    now_ts = _tm.time()
    t_oid = "a" * 40
    c_oid = "b" * 40
    b_oid = "c" * 40
    inv_sha = "d" * 64
    _wbc.write_code_review_marker(
        cdir, t_oid, c_oid, b_oid, "code", "ok", True, False, "codex+opus", 1, now=now_ts
    )
    assert _wbc.has_authorizing_code_review(orca_wt, t_oid, now=now_ts, min_policy_version=1) is True
    assert _wbc.has_authorizing_code_review(orca_wt, t_oid, now=now_ts, min_policy_version=2) is False
    assert (
        _wbc.has_authorizing_code_review(orca_wt, t_oid, now=now_ts, range_inventory_sha256=inv_sha)
        is False
    )

    _wbc.write_code_review_marker(
        cdir,
        t_oid,
        c_oid,
        b_oid,
        "code",
        "ok",
        True,
        False,
        "codex+opus",
        2,
        now=now_ts,
        range_inventory_sha256=inv_sha,
        policy_version=2,
    )
    loaded_v2 = _wbc.load_authorizing_code_review(
        prim_repo,
        t_oid,
        now=now_ts,
        base_oid=b_oid,
        target_commit_oid=c_oid,
        min_policy_version=2,
        range_inventory_sha256=inv_sha,
    )
    assert loaded_v2 is not None and loaded_v2["policy_version"] == 2
    assert loaded_v2["range_inventory_sha256"] == inv_sha
    assert (
        _wbc.has_authorizing_code_review(
            prim_repo, t_oid, now=now_ts, min_policy_version=2, range_inventory_sha256="e" * 64
        )
        is False
    )

    # Declarative .wb.toml full table acceptance + strict rejection of shell metacharacters / traversal / unknown keys
    decl_repo = tmp_path / "decl-toml"
    decl_repo.mkdir()
    (decl_repo / ".wb.toml").write_text(
        NL.join(
            [
                'packs = ["rust-bevy", "blender-3d"]',
                'viewer_bin = "skyfoundry-viewer"',
                'integration_branch = "main"',
                "",
                "[invariants]",
                'core_crates_no_engine_deps = ["skyblock-core"]',
                'disallowed_dep_prefixes = ["bevy", "wgpu"]',
                'wesl_dir = "shaders/bevy"',
                "max_wesl_files = 8",
                'save_schema_check = { file = "crates/skyblock-core/src/save.rs", const = "SAVE_FORMAT_VERSION", value = 11 }',
                'brand_check_script = "scripts/check_legacy_branding.py"',
                "",
                "[wesl]",
                'shader_dir = "shaders/bevy"',
                'package_name = "cinderloom"',
                '[wesl.entry_points]',
                '"shaders/bevy/mat1.wesl" = ["vertex", "fragment"]',
                '[wesl.specializations]',
                '"shaders/bevy/mat1.wesl" = [{ HAS_COLOR = true, QUALITY = 2, MODE = "high" }]',
                "",
                "[slicing]",
                'wesl_package = "skyblock-bevy"',
                'wesl_slice_targets = ["fast_smoke"]',
                'asset_prefixes = ["assets/"]',
                'asset_slice_targets = ["fast_smoke"]',
                'python_unittest_globs = ["scripts/**/test_*.py"]',
                'python_pytest_globs = ["tests/test_*.py"]',
                'full_release_gates = ["lavapipe_luma", "wesl_check", "manifest_sync"]',
                "[slicing.slice_test_targets]",
                'skyblock-bevy = ["lib", "fast_smoke", "active_suite"]',
                "[slicing.full_test_targets]",
                'skyblock-bevy = ["lib", "fast_smoke", "active_suite", "regression_archive"]',
                "",
                "[manifests]",
                'precedence = ["assets/r34_monumental_glb_manifest.json", "assets/r33_phase1_glb_manifest.json"]',
                "default_max_triangles = 30000",
                "[manifests.pin_only_budgets]",
                '"assets/models/citadel.glb" = { max_triangles = 20000, require_trim_streams = true }',
                "",
                "[shots]",
                'canonical_stems = ["r34_01_crossing_hero", "r34_02_cliff_section"]',
                "[[shots.rules]]",
                'globs = ["shaders/bevy/*.wesl"]',
                'shots = [{ stem = "r34_01_crossing_hero", res = "both", view = "z0" }]',
                'requires_export_globs = ["scripts/blender/*.py"]',
                "uncovered = false",
                "",
            ]
        ),
        encoding="utf-8",
    )
    parsed_decl = _wbc.load_repo_config(decl_repo)
    assert parsed_decl["invariants"]["max_wesl_files"] == 8
    assert parsed_decl["slicing"]["wesl_package"] == "skyblock-bevy"
    assert parsed_decl["manifests"]["default_max_triangles"] == 30000
    assert parsed_decl["shots"]["rules"][0]["shots"][0]["view"] == "z0"

    for bad_toml in (
        '[invariants]\nbrand_check_script = "../escape.py"\n',
        '[invariants]\nbrand_check_script = "/etc/passwd.py"\n',
        '[invariants]\nbrand_check_script = "scripts/bad;rm.py"\n',
        "[invariants]\nmax_wesl_files = true\n",
        "[invariants]\nmax_wesl_files = 65\n",
        '[invariants]\nunknown_key = "x"\n',
        '[slicing]\nfull_release_gates = ["arbitrary_shell_cmd"]\n',
        '[manifests.pin_only_budgets]\n"assets/bad.txt" = { max_triangles = 10 }\n',
        '[shots]\n[[shots.rules]]\nglobs = ["shaders/*.wesl"]\nshots = [{ stem = "s1", res = "4k", view = "z0" }]\n',
        '[shots]\n[[shots.rules]]\nglobs = ["shaders/*.wesl"]\nshots = [{ stem = "s1", res = "800p", view = "badview" }]\n',
    ):
        (decl_repo / ".wb.toml").write_text(bad_toml, encoding="utf-8")
        try:
            _wbc.load_repo_config(decl_repo)
            raise AssertionError(f"expected ValueError for invalid .wb.toml:\n{bad_toml}")
        except ValueError:
            pass
