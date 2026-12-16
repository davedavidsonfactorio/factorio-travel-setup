"""End-to-end tests for factorio-travel-setup in isolated temp HOME directories."""
from __future__ import annotations

import json
import os
import stat
import subprocess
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
    ):
        env.pop(k, None)
    if extra:
        env.update(extra)
    return env


def test_install_check_uninstall_preserves_user_config(tmp_path: Path):
    env = _env(tmp_path)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "CLAUDE.md").write_text("# My personal notes" + NL, encoding="utf-8")
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps({
            "customKey": True,
            "hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "echo hi"}]}]},
        }),
        encoding="utf-8",
    )
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini" / "GEMINI.md").write_text("# Gemini user notes" + NL, encoding="utf-8")

    r = subprocess.run([str(REPO / "install.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr

    assert (tmp_path / ".local" / "bin" / "cross-review").is_file()
    assert (tmp_path / ".local" / "bin" / "vault-log").is_file()
    assert (tmp_path / ".local" / "bin" / "wt").is_file()
    assert (tmp_path / ".claude" / "skills" / "factorio-2-1-dev" / "SKILL.md").is_file()
    assert (tmp_path / ".agents" / "skills" / "cross-review" / "SKILL.md").is_file()
    assert (tmp_path / "vault" / "Open Threads.md").is_file()
    assert "# My personal notes" in (tmp_path / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
    assert "Factorio Workbench Rules" in (tmp_path / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
    assert "Factorio Workbench Rules" in (tmp_path / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")

    rc = subprocess.run([str(REPO / "install.sh"), "check"], env=env, capture_output=True, text=True)
    assert rc.returncode == 0, rc.stdout + rc.stderr
    assert "[OK  ] cross-review" in rc.stdout

    ru = subprocess.run([str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True)
    assert ru.returncode == 0, ru.stdout + ru.stderr
    assert not (tmp_path / ".local" / "bin" / "cross-review").exists()
    assert (tmp_path / ".claude" / "CLAUDE.md").read_text(encoding="utf-8").strip() == "# My personal notes"
    assert (tmp_path / ".gemini" / "GEMINI.md").read_text(encoding="utf-8").strip() == "# Gemini user notes"
    s = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert s["customKey"] is True
    assert len(s["hooks"]["PreToolUse"]) == 1
    assert (tmp_path / "vault" / "Open Threads.md").is_file()


def test_vault_log_and_recall(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)

    proj = tmp_path / "vault" / "Projects" / "First Bloom.md"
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
    (tmp_path / "vault" / "Open Threads.md").write_text(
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


def test_memory_inject_claude_and_gemini(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    (mem_dir / "feedback_blender_gpu.md").write_text(
        NL.join([
            "---",
            "name: Blender GPU fallback",
            "description: Never hardcode METAL on Ubuntu",
            "type: feedback",
            "metadata:",
            '  triggers: "blender\\s+-b"',
            "---",
            "Use OPTIX/CUDA/HIP with CPU fallback on Ubuntu.",
            "",
        ]),
        encoding="utf-8",
    )
    env["FACTORIO_WB_MEMORY_DIR"] = str(mem_dir)
    hook = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "memory-inject.py")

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


def test_wait_guard_and_helper_hint(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    wg = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "wait-guard.py")
    hh = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "helper-hint.py")

    r = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "sleep 30"}}),
        env=env, capture_output=True, text=True,
    )
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    rg = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "run_shell_command", "tool_input": {"command": "while true; do sleep 2; done"}}),
        env=dict(env, WB_HOOK_ADAPTER="gemini"), capture_output=True, text=True,
    )
    assert rg.returncode == 2
    assert "wait-for" in rg.stderr

    ok = subprocess.run(
        [wg],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "for i in {1..5}; do sleep 1; done"}}),
        env=env, capture_output=True, text=True,
    )
    assert ok.stdout == ""

    h1 = subprocess.run(
        [hh],
        input=json.dumps({"session_id": "hs1", "tool_name": "Bash", "tool_input": {"command": "factorio --test-scenario mod/s1"}}),
        env=env, capture_output=True, text=True,
    )
    assert "factorio-run" in json.loads(h1.stdout)["hookSpecificOutput"]["additionalContext"]
    h2 = subprocess.run(
        [hh],
        input=json.dumps({"session_id": "hs2", "tool_name": "Bash", "tool_input": {"command": "factorio-run factorio --test-scenario mod/s1"}}),
        env=env, capture_output=True, text=True,
    )
    assert h2.stdout == ""


def test_cross_review_routing_secrets_and_gate(tmp_path: Path):
    env = _env(tmp_path)
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)
    cr = str(tmp_path / ".local" / "bin" / "cross-review")
    rg = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "review-gate.py")

    sample = tmp_path / "design.md"
    sample.write_text("# Design" + NL + "Build headless runner." + NL, encoding="utf-8")

    blocked = subprocess.run(
        [rg],
        input=json.dumps({"session_id": "rev1", "tool_name": "Bash", "tool_input": {"command": "gh pr create --title test"}}),
        env=env, capture_output=True, text=True,
    )
    assert json.loads(blocked.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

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

    rd1 = subprocess.run([cr, "--kind", "plan", "--goal", "x", "--file", str(sample), "--dry-run"], env=env, capture_output=True, text=True)
    assert "reviewer=gemini" in rd1.stdout
    rd2 = subprocess.run([cr, "--kind", "plan", "--goal", "x", "--file", str(sample), "--dry-run"], env=dict(env, GEMINI_CLI="1"), capture_output=True, text=True)
    assert "reviewer=claude" in rd2.stdout

    stub = tmp_path / ".local" / "bin" / "gemini"
    stub.write_text("#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'Verdict: OK'" + NL, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

    rrun = subprocess.run(
        [cr, "--kind", "plan", "--goal", "check", "--file", str(sample)],
        env=dict(env, CLAUDE_SESSION_ID="rev1"), capture_output=True, text=True,
    )
    assert rrun.returncode == 0, rrun.stderr
    assert "Verdict: OK" in rrun.stdout

    unblocked = subprocess.run(
        [rg],
        input=json.dumps({"session_id": "rev1", "tool_name": "Bash", "tool_input": {"command": "gh pr create --title test"}}),
        env=env, capture_output=True, text=True,
    )
    assert unblocked.stdout == ""


def test_wt_worktree_lifecycle(tmp_path: Path):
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

    subprocess.run([wt, "set", "add-forge", "--comment", "tests green"], env=env, check=True, capture_output=True)
    ls = subprocess.run([wt, "list"], env=env, capture_output=True, text=True)
    assert "tests green" in ls.stdout

    rm = subprocess.run([wt, "rm", "add-forge"], env=env, capture_output=True, text=True)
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


def test_blender_gpu_backend_order(tmp_path: Path):
    import sys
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
    assert "sudo apt-get install -y -qq \\\n  git curl" in text
    assert "factorio-agent-lab.git" in text
