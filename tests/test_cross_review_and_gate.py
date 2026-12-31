"""Workbench integration tests for cross review and gate."""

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
    _g,
    _gac,
    _init_bare,
    _inproc_env,
    _lbin,
    _load_script,
    _run_ok,
    _run_t,
    _setup_repo_cfg,
    _stub,
)

pytestmark = pytest.mark.usefixtures("_isolate_in_process_tools")


def test_cross_review_routing_secrets_auto_diff_and_gate(tmp_path: Path, clone_installed_home):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)
    cr = str(tmp_path / ".local" / "bin" / "cross-review")
    rg = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "review-gate.sh")

    sample = tmp_path / "design.md"
    sample.write_text("# Design" + NL + "Build headless runner." + NL, encoding="utf-8")

    # Fast-path allows plain git command
    plain = subprocess.run(
        [rg],
        input=json.dumps(
            {"session_id": "rev1", "tool_name": "Bash", "tool_input": {"command": "git status"}}
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert plain.returncode == 0 and plain.stdout == ""

    # Blocks gh pr create (including unicode-escaped payload)
    blocked = subprocess.run(
        [rg],
        input=json.dumps(
            {
                "session_id": "rev1",
                "tool_name": "Bash",
                "tool_input": {"command": "gh pr create --title test"},
            }
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert json.loads(blocked.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    escaped_payload = r'{"session_id":"rev1","tool_name":"Bash","tool_input":{"command":"\u0067h pr create --title x"}}'
    assert "\\u0067" in escaped_payload
    blocked_esc = subprocess.run(
        [rg], input=escaped_payload, env=env, capture_output=True, text=True
    )
    assert json.loads(blocked_esc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    skipped = subprocess.run(
        [rg],
        input=json.dumps(
            {
                "session_id": "rev1",
                "tool_name": "Bash",
                "tool_input": {"command": 'REVIEW_SKIP="one-line fix" gh pr create --title test'},
            }
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert skipped.stdout == ""

    sec = tmp_path / "bad.txt"
    sec.write_text("token = ghp_" + "A" * 30 + NL, encoding="utf-8")
    rsec = subprocess.run(
        [cr, "--kind", "doc", "--goal", "x", "--file", str(sec), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert rsec.returncode == 3

    # Test --diff auto + Factorio binary exclusion
    repo = tmp_path / "code" / "mod"
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], env=env, check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], env=env, check=True)
    (repo / "control.lua").write_text("local x = 1" + NL, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], env=env, check=True)
    (repo / "control.lua").write_text("local x = 2" + NL, encoding="utf-8")
    (repo / "sprite.blend").write_bytes(b"BLENDER_BINARY_DATA")
    rd_auto = subprocess.run(
        [
            cr,
            "--kind",
            "code",
            "--goal",
            "test auto",
            "--repo",
            str(repo),
            "--diff",
            "auto",
            "--dry-run",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert rd_auto.returncode == 0, rd_auto.stderr
    assert "reviewer=codex" in rd_auto.stdout

    # Default pairing antigravity + codex: Codex sessions get Antigravity, everything else gets Codex
    rd_from_codex = subprocess.run(
        [cr, "--kind", "doc", "--goal", "test", "--file", str(sample), "--dry-run"],
        env=dict(env, CODEX_THREAD_ID="thread-1"),
        capture_output=True,
        text=True,
    )
    assert rd_from_codex.returncode == 0 and "reviewer=antigravity" in rd_from_codex.stdout
    rd_from_gemini = subprocess.run(
        [cr, "--kind", "doc", "--goal", "test", "--file", str(sample), "--dry-run"],
        env=dict(env, GEMINI_CLI="1"),
        capture_output=True,
        text=True,
    )
    assert rd_from_gemini.returncode == 0 and "reviewer=codex" in rd_from_gemini.stdout
    # pick_reviewer falls back across configured harnesses
    cr_pick = _load_script("cross_review_pick", REPO / "bin" / "cross-review")
    assert (
        cr_pick.pick_reviewer(None, {"CODEX_THREAD_ID": "t"}, {"harnesses": ["claude", "codex"]})
        == "claude"
    )
    assert cr_pick.pick_reviewer(None, {}, {"harnesses": ["antigravity", "codex"]}) == "codex"
    assert (
        cr_pick.pick_reviewer(None, {"CLAUDECODE": "1"}, {"harnesses": ["claude", "codex"]})
        == "codex"
    )
    assert cr_pick.pick_reviewer("gemini", {}, {"harnesses": ["antigravity", "codex"]}) == "gemini"

    # Test nesting/session env stripping and sandbox flags in reviewer_command
    cr_mod = _load_script("cross_review_mod", REPO / "bin" / "cross-review")
    stub_x = tmp_path / ".local" / "bin" / "codex"
    stub_x.write_text(
        "#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'Verdict: OK'" + NL, encoding="utf-8"
    )
    stub_x.chmod(stub_x.stat().st_mode | stat.S_IXUSR)
    stub_g = tmp_path / ".local" / "bin" / "gemini"
    stub_g.write_text(
        "#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'Verdict: OK'" + NL, encoding="utf-8"
    )
    stub_g.chmod(stub_g.stat().st_mode | stat.S_IXUSR)
    stub_c = tmp_path / ".local" / "bin" / "claude"
    stub_c.write_text(
        "#!/bin/sh" + NL + "cat >/dev/null" + NL + "echo 'Verdict: OK'" + NL, encoding="utf-8"
    )
    stub_c.chmod(stub_c.stat().st_mode | stat.S_IXUSR)
    _stub(tmp_path / ".local" / "bin" / "agy", AGY_STUB)

    with _inproc_env(env, {"CLAUDECODE": "1", "CODEX_THREAD_ID": "thread-nested"}):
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

    rrun = subprocess.run(
        [cr, "--kind", "plan", "--goal", "check", "--file", str(sample)],
        env=dict(env, CLAUDE_SESSION_ID="rev1"),
        capture_output=True,
        text=True,
    )
    assert rrun.returncode == 0, rrun.stderr
    assert "Verdict: OK" in rrun.stdout
    last_md = (
        tmp_path
        / ".local"
        / "share"
        / "factorio-workbench"
        / "state"
        / "cross-review"
        / "last-review.md"
    )
    assert last_md.is_file() and "Verdict: OK" in last_md.read_text(encoding="utf-8")

    unblocked = subprocess.run(
        [rg],
        input=json.dumps(
            {
                "session_id": "rev1",
                "tool_name": "Bash",
                "tool_input": {"command": "gh issue create --title test"},
            }
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert unblocked.stdout == ""
    other = subprocess.run(
        [rg],
        input=json.dumps(
            {
                "session_id": "rev2",
                "tool_name": "Bash",
                "tool_input": {"command": "gh " + "issue create"},
            }
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert other.returncode == 0 and other.stdout == ""

    pane_env = dict(
        env, GEMINI_SESSION_ID="inherited", ORCA_PANE_KEY="pane-A", WB_HOOK_ADAPTER="antigravity"
    )
    subprocess.run(
        [cr, "--kind", "plan", "--goal", "check", "--file", str(sample)],
        env=pane_env,
        capture_output=True,
        check=True,
    )
    payload = json.dumps(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "conv",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh " + "issue create"}},
        }
    )
    import hashlib

    for pane in ("pane-A", "pane-B"):
        digest = hashlib.sha256(pane.encode()).hexdigest()[:48]
        marker = last_md.parent / f"pane-{digest}.json"
        assert marker.exists() == (pane == "pane-A")
        gate = subprocess.run(
            [rg],
            input=payload,
            env=dict(pane_env, ORCA_PANE_KEY=pane),
            capture_output=True,
            text=True,
            check=True,
        )
        assert gate.stdout == ""


def test_review_gate_sh_fallback_denies_as_json_for_antigravity(tmp_path: Path):
    # No python3 on PATH: the shell fallback must still refuse gh pr create, as JSON + exit 0 for Antigravity
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("sh", "cat", "dirname", "grep", "printf"):
        found = subprocess.run(
            ["sh", "-c", f"command -v {tool}"], capture_output=True, text=True
        ).stdout.strip()
        if found.startswith("/"):
            (bin_dir / tool).symlink_to(found)
    payload = json.dumps(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "gh pr create"}},
        }
    )
    env = {"PATH": str(bin_dir), "WB_HOOK_ADAPTER": "antigravity"}
    r = subprocess.run(
        ["/bin/sh", str(REPO / "hooks" / "review-gate.sh")],
        input=payload,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["decision"] == "deny"
    r2 = subprocess.run(
        ["/bin/sh", str(REPO / "hooks" / "review-gate.sh")],
        input=payload,
        env={"PATH": str(bin_dir)},
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 2 and r2.stdout == ""


def test_cross_review_parallel_codex_opus_quota_skip_and_fail_closed(
    tmp_path: Path, clone_installed_home
):
    import time

    env = _env(tmp_path)
    clone_installed_home(tmp_path)
    cr = str(tmp_path / ".local" / "bin" / "cross-review")
    rg = str(tmp_path / ".local" / "share" / "factorio-workbench" / "hooks" / "review-gate.sh")
    cr_state = tmp_path / ".local" / "share" / "factorio-workbench" / "state" / "cross-review"

    plan = tmp_path / "plan.md"
    plan.write_text(
        NL.join(
            [
                "# Plan mentioning quota traps",
                "ERROR: You\u2019ve hit your usage limit. Upgrade to Pro or try again at 8:46 PM.",
                "quota exceeded, rate limit, status 429, RESOURCE_EXHAUSTED, capacity",
                "",
            ]
        ),
        encoding="utf-8",
    )

    # Routing checks (--dry-run): default codex+opus, Codex session antigravity+opus, Claude author codex+antigravity,
    # single-harness antigravity -> opus (including GEMINI_CLI=1), and --model claude-* -> opus.
    d_def = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert d_def.returncode == 0 and "reviewer=codex+opus" in d_def.stdout, (
        d_def.stdout + d_def.stderr
    )

    d_cdx = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"],
        env=dict(env, CODEX_THREAD_ID="t1"),
        capture_output=True,
        text=True,
    )
    assert d_cdx.returncode == 0 and "reviewer=antigravity+opus" in d_cdx.stdout, d_cdx.stdout

    d_cl_env = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"],
        env=dict(env, WB_AUTHOR_FAMILY="claude"),
        capture_output=True,
        text=True,
    )
    assert d_cl_env.returncode == 0 and "reviewer=codex+antigravity" in d_cl_env.stdout, (
        d_cl_env.stdout
    )

    d_cl_flag = subprocess.run(
        [
            cr,
            "--kind",
            "plan",
            "--goal",
            "g",
            "--file",
            str(plan),
            "--author-family",
            "claude",
            "--dry-run",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert d_cl_flag.returncode == 0 and "reviewer=codex+antigravity" in d_cl_flag.stdout, (
        d_cl_flag.stdout
    )

    # --author-family gemini strictly overrides leaked CODEX_THREAD_ID and CLAUDECODE env vars
    d_override = subprocess.run(
        [
            cr,
            "--kind",
            "plan",
            "--goal",
            "g",
            "--file",
            str(plan),
            "--author-family",
            "gemini",
            "--dry-run",
        ],
        env=dict(env, CODEX_THREAD_ID="leaked", CLAUDECODE="1"),
        capture_output=True,
        text=True,
    )
    assert d_override.returncode == 0 and "reviewer=codex+opus" in d_override.stdout, (
        d_override.stdout
    )

    # Auto-detects active Claude model in ~/.gemini/antigravity-cli/settings.json without flags
    agy_cfg_dir = tmp_path / ".gemini" / "antigravity-cli"
    agy_cfg_dir.mkdir(parents=True, exist_ok=True)
    agy_settings_f = agy_cfg_dir / "settings.json"
    agy_settings_f.write_text(json.dumps({"model": "Claude Opus 5.5 (High)"}), encoding="utf-8")
    d_agy_claude = subprocess.run(
        [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert d_agy_claude.returncode == 0 and "reviewer=codex+antigravity" in d_agy_claude.stdout, (
        d_agy_claude.stdout
    )
    agy_settings_f.unlink()

    d_cl_model = subprocess.run(
        [
            cr,
            "--kind",
            "plan",
            "--goal",
            "g",
            "--file",
            str(plan),
            "--model",
            "claude-opus-5-5-medium",
            "--dry-run",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert d_cl_model.returncode == 0 and "reviewer=opus" in d_cl_model.stdout, d_cl_model.stdout

    only_agy_cfg = tmp_path / "only-agy.json"
    only_agy_cfg.write_text(json.dumps({"harnesses": ["antigravity"]}), encoding="utf-8")
    for extra_e in ({}, {"GEMINI_CLI": "1"}):
        d_oa = subprocess.run(
            [cr, "--kind", "plan", "--goal", "g", "--file", str(plan), "--dry-run"],
            env=dict(env, FACTORIO_WB_CONFIG=str(only_agy_cfg), **extra_e),
            capture_output=True,
            text=True,
        )
        assert d_oa.returncode == 0 and "reviewer=opus" in d_oa.stdout, d_oa.stdout

    # Configurable codex & agy stubs controlled via env vars for clean multi-scenario assertions
    codex_stub = NL.join(
        [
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
        ]
    )
    agy_stub = NL.join(
        [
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
        ]
    )
    _stub(tmp_path / ".local" / "bin" / "codex", codex_stub)
    _stub(tmp_path / ".local" / "bin" / "agy", agy_stub)

    # 1. Both codex (OK) + opus (ISSUES) succeed -> synthesized Verdict: ISSUES, both blocks, strict deny settings
    agy_args_f = tmp_path / "agy-opus-args.json"
    r1 = subprocess.run(
        [cr, "--kind", "plan", "--goal", "parallel check", "--file", str(plan)],
        env=dict(
            env,
            CLAUDE_SESSION_ID="s-both",
            STUB_CODEX_MODE="ok",
            STUB_AGY_MODE="issues",
            STUB_AGY_ARGS_FILE=str(agy_args_f),
        ),
        capture_output=True,
        text=True,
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
        capture_output=True,
        text=True,
    )
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "reviewer=opus" in r2.stdout and "skipped=codex(quota)" in r2.stdout
    assert "fix x at a.py:10" in (cr_state / "last-review.md").read_text(encoding="utf-8")
    gate_ok = subprocess.run(
        [rg],
        input=json.dumps(
            {
                "session_id": "s-cdx-q",
                "tool_name": "Bash",
                "tool_input": {"command": "gh issue create --title x"},
            }
        ),
        env=env,
        capture_output=True,
        text=True,
    )
    assert gate_ok.stdout == ""

    # 3. Anti-spoofing (B1): prompt contains "ERROR: You've hit your usage limit" & "quota" & "429",
    #    Codex echoes prompt then fails with 401 OR generic crash -> MUST fail closed (exit 4), NO marker!
    for bad_mode, sess in (("auth", "s-spoof-auth"), ("crash", "s-spoof-crash")):
        r_bad = subprocess.run(
            [cr, "--probe-quota", "--kind", "plan", "--goal", "spoof test", "--file", str(plan)],
            env=dict(env, CLAUDE_SESSION_ID=sess, STUB_CODEX_MODE=bad_mode, STUB_AGY_MODE="ok"),
            capture_output=True,
            text=True,
        )
        assert r_bad.returncode == 4, (bad_mode, r_bad.stdout, r_bad.stderr)
        assert not (cr_state / f"{sess}.json").exists()

    # 4. Opus hits Antigravity quota, Codex succeeds -> exit 0, Verdict: OK
    r4 = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "opus quota", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-opus-q", STUB_CODEX_MODE="ok", STUB_AGY_MODE="quota"),
        capture_output=True,
        text=True,
    )
    assert r4.returncode == 0, r4.stdout + r4.stderr
    assert r4.stdout.startswith("Verdict: OK")
    assert "reviewer=codex" in r4.stdout and "skipped=opus(quota)" in r4.stdout

    # 5a. Empty agy response once -> 1x retry recovers cleanly when Codex is quota-limited
    cnt_f = tmp_path / "agy-cnt.txt"
    r5a = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "retry empty", "--file", str(plan)],
        env=dict(
            env,
            CLAUDE_SESSION_ID="s-retry-ok",
            STUB_CODEX_MODE="quota",
            STUB_AGY_MODE="empty_once",
            STUB_AGY_COUNT_FILE=str(cnt_f),
        ),
        capture_output=True,
        text=True,
    )
    assert r5a.returncode == 0 and "Recovered on retry." in r5a.stdout, r5a.stdout + r5a.stderr
    assert cnt_f.read_text(encoding="utf-8") == "2"

    # 5b. Empty agy response on retry too -> fails closed (exit 4), writes NO marker
    cnt_f.unlink()
    r5b = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "always empty", "--file", str(plan)],
        env=dict(
            env,
            CLAUDE_SESSION_ID="s-empty-fail",
            STUB_CODEX_MODE="quota",
            STUB_AGY_MODE="empty_always",
            STUB_AGY_COUNT_FILE=str(cnt_f),
        ),
        capture_output=True,
        text=True,
    )
    assert r5b.returncode == 4
    assert not (cr_state / "s-empty-fail.json").exists()

    # 6. Both Codex and Opus hit quota -> exit 4, no marker
    r6 = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "both quota", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-both-q", STUB_CODEX_MODE="quota", STUB_AGY_MODE="quota"),
        capture_output=True,
        text=True,
    )
    assert r6.returncode == 4
    assert not (cr_state / "s-both-q.json").exists()

    # 7. Codex leaks secret while Opus returns OK -> exit 3, withheld, no marker
    r7 = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "secret leak", "--file", str(plan)],
        env=dict(env, CLAUDE_SESSION_ID="s-leak", STUB_CODEX_MODE="secret", STUB_AGY_MODE="ok"),
        capture_output=True,
        text=True,
    )
    assert r7.returncode == 3
    assert "ghp_" not in r7.stdout
    assert not (cr_state / "s-leak.json").exists()

    # 8. Fast abort + process-group kill (M4): Codex fails bad_flag immediately while Opus sleeps 30s with grandchild
    sleep_pid_f = tmp_path / "sleep.pids"
    t0 = time.monotonic()
    r8 = subprocess.run(
        [cr, "--probe-quota", "--kind", "plan", "--goal", "fast abort", "--file", str(plan)],
        env=dict(
            env,
            CLAUDE_SESSION_ID="s-abort",
            STUB_CODEX_MODE="bad_flag",
            STUB_AGY_MODE="sleep",
            STUB_AGY_SLEEP_PID=str(sleep_pid_f),
        ),
        capture_output=True,
        text=True,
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
            is_zombie = stat_p.exists() and ") Z " in stat_p.read_text(
                encoding="utf-8", errors="replace"
            )
            if not is_zombie:
                raise AssertionError(f"sibling process {pid_s} was not killed on early abort")
        except ProcessLookupError:
            pass

    # 9. Explicit --reviewer opus and --reviewer antigravity pin explicit claude-* and gemini-* models
    r9 = subprocess.run(
        [
            cr,
            "--probe-quota",
            "--reviewer",
            "opus",
            "--kind",
            "plan",
            "--goal",
            "single opus",
            "--file",
            str(plan),
        ],
        env=dict(
            env,
            CLAUDE_SESSION_ID="s-single-opus",
            STUB_AGY_MODE="ok",
            STUB_AGY_ARGS_FILE=str(agy_args_f),
        ),
        capture_output=True,
        text=True,
    )
    assert r9.returncode == 0 and r9.stdout.startswith("Verdict: OK")
    assert "reviewer=opus " in r9.stdout and "## Reviewer:" not in r9.stdout
    assert (
        json.loads(agy_args_f.read_text(encoding="utf-8"))[
            json.loads(agy_args_f.read_text(encoding="utf-8")).index("--model") + 1
        ]
        == "claude-opus-5-5-high"
    )

    r10 = subprocess.run(
        [
            cr,
            "--probe-quota",
            "--reviewer",
            "antigravity",
            "--kind",
            "plan",
            "--goal",
            "single gemini",
            "--file",
            str(plan),
        ],
        env=dict(
            env,
            CLAUDE_SESSION_ID="s-single-gem",
            STUB_AGY_MODE="ok",
            STUB_AGY_ARGS_FILE=str(agy_args_f),
        ),
        capture_output=True,
        text=True,
    )
    assert r10.returncode == 0 and r10.stdout.startswith("Verdict: OK")
    gem_args = json.loads(agy_args_f.read_text(encoding="utf-8"))
    assert gem_args[gem_args.index("--model") + 1] == "gemini-4-carbon-high"


def test_w1_visual_cross_review_markers_cooldowns_and_agents_budget(
    tmp_path: Path, clone_installed_home
):
    tp = tmp_path
    import time

    s = REPO / "AGENTS.md"
    c = s.read_text()
    p = c.splitlines()
    q = len(c.encode("utf-8"))
    assert len(p) <= 32
    assert q <= 2600
    assert "Codex" in c and "Carbon" in c
    assert "--kind visual" in c
    i = _env(tp)
    clone_installed_home(tmp_path)
    cr = _lbin(tp, "cross-review")
    T = _lbin(tp, "wb-status")
    import struct
    import zlib

    def _png_chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    k = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(b"\x00\x13\x4b\xa7"))
        + _png_chunk(b"IEND", b"")
    )
    u = tp / "northstar_ash.png"
    e = tp / "bevy_bay_slice.png"
    u.write_bytes(k)
    e.write_bytes(k)
    v = tp / "not_an_image.png"
    v.write_text("plain text disguised as png")
    w = tp / "sym_cand.png"
    w.symlink_to(e)
    l = tp / "codex-invocations.jsonl"
    f = tp / "agy-invocations.jsonl"
    x = NL.join(
        [
            "#!/usr/bin/env python3",
            "import json, os, sys",
            "args = sys.argv[1:]",
            "prompt = sys.stdin.read()",
            "cwd_files = sorted(os.listdir('.'))",
            "is_reg = {f: (os.path.isfile(f) and not os.path.islink(f)) for f in cwd_files}",
            "log = os.environ.get('W1_CODEX_LOG')",
            "if log:",
            "    with open(log, 'a', encoding='utf-8') as f:",
            "        f.write(json.dumps({'args': args, 'cwd_files': cwd_files, 'is_reg': is_reg, 'prompt': prompt}) + '\\n')",
            "mode = os.environ.get('W1_CODEX_MODE', 'ok')",
            "if mode == 'ok':",
            "    print('Verdict: OK\\nVisual & code parity verified.')",
            "    sys.exit(0)",
            "if mode == 'issues_major':",
            "    print('Verdict: ISSUES\\n### Major\\n- Fix roughness at shader.wgsl:12')",
            "    sys.exit(0)",
            "if mode == 'issues_blocker':",
            "    print('Verdict: ISSUES\\n### Blocker\\n- Unbound uniform at shader.wgsl:44')",
            "    sys.exit(0)",
            "if mode == 'quota_clock':",
            "    sys.stderr.write('ERROR: You hit your usage limit. Try again at 8:46 PM.\\n')",
            "    sys.exit(1)",
            "sys.exit(1)",
            "",
        ]
    )
    D = NL.join(
        [
            "#!/usr/bin/env python3",
            "import json, os, sys",
            "args = sys.argv[1:]",
            "evt = json.loads(sys.stdin.readline())",
            "model = args[args.index('--model') + 1] if '--model' in args else ''",
            "log = os.environ.get('W1_AGY_LOG')",
            "if log:",
            "    with open(log, 'a', encoding='utf-8') as f:",
            "        f.write(json.dumps({'args': args, 'model': model}) + '\\n')",
            "is_opus = 'claude' in model or 'opus' in model",
            "mode = os.environ.get('W1_OPUS_MODE' if is_opus else 'W1_GEMINI_MODE', 'ok')",
            "if mode == 'ok':",
            "    resp, st, err = 'Verdict: OK\\nClean.', 'SUCCESS', ''",
            "elif mode == 'quota_95h':",
            "    resp, st, err = '', 'ERROR', 'Third-party quota reached. Please switch to Gemini models or upgrade your subscription to increase your limits. Resets in 95h14m12s.'",
            "    print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': st, 'response': resp, 'error': err}}))",
            "    sys.exit(3)",
            "else:",
            "    resp, st, err = 'Verdict: ISSUES\\n### Blocker\\n- Broken invariant', 'SUCCESS', ''",
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', 'status': st, 'response': resp, 'error': err}}))",
            "",
        ]
    )
    _stub(tp / ".local/bin" / "codex", x)
    _stub(tp / ".local/bin" / "agy", D)
    a = dict(i, W1_CODEX_LOG=str(l), W1_AGY_LOG=str(f))
    E = _run_t([cr, "--kind", "visual", "--goal", "check look"], a)
    assert E.returncode == 2
    r = _run_t([cr, "--kind", "plan", "--goal", "g", "--image", str(e)], a)
    assert r.returncode == 2
    F = _run_t([cr, "--kind", "visual", "--goal", "g", "--image", str(w)], a)
    assert F.returncode == 2 and "symlink" in F.stderr.lower()
    t = _run_t([cr, "--kind", "visual", "--goal", "g", "--image", str(v)], a)
    assert t.returncode == 2
    for G in ("opus", "antigravity", "claude", "gemini"):
        N = _run_t([cr, "--kind", "visual", "--goal", "g", "--image", str(e), "--reviewer", G], a)
        assert N.returncode == 2
    y = _run_t(
        [cr, "--kind", "visual", "--goal", "g", "--image", str(e)], dict(a, CODEX_THREAD_ID="t1")
    )
    assert y.returncode == 2
    M = _run_t(
        [
            cr,
            "--kind",
            "visual",
            "--goal",
            "Verify Ash Break parity",
            "--ref",
            str(u),
            "--image",
            str(e),
        ],
        a,
    )
    assert M.returncode == 0
    assert not f.exists()
    m = [json.loads(ln) for ln in l.read_text().splitlines() if ln.strip()]
    assert len(m) == 1
    vc = m[0]
    assert "01_REFERENCE.png" in vc["cwd_files"]
    assert "02_CANDIDATE.png" in vc["cwd_files"]
    assert vc["is_reg"]["01_REFERENCE.png"] is True
    assert vc["is_reg"]["02_CANDIDATE.png"] is True
    A = vc["args"]
    z = [O for O, U in enumerate(A) if U == "-i"]
    assert [A[O + 1] for O in z] == [
        "01_REFERENCE.png",
        "02_CANDIDATE.png",
    ]
    for n in ("REFERENCE", "CANDIDATE", "value distribution", "silhouette", "HUD"):
        assert n.lower() in vc["prompt"].lower()
    primary = tp / "code" / "skygame"
    primary.mkdir(parents=True)
    _g("git", str(primary), i, "init", "-q", "-b", "main")
    _g("git", str(primary), i, "config", "user.email", "t@e.c")
    _g("git", str(primary), i, "config", "user.name", "T")
    (primary / "src.rs").write_text("fn main() {}\n")
    _g("git", str(primary), i, "add", ".")
    _g("git", str(primary), i, "commit", "-q", "-m", "init")
    b = tp / "orca-wt" / "feat-a"
    b.parent.mkdir(parents=True)
    _g("git", str(primary), i, "worktree", "add", "-q", "-b", "feat/a", str(b), "main")
    (b / "src.rs").write_text('fn main() { println!("ok"); }\n')
    _g("git", str(b), i, "add", "src.rs")
    _g("git", str(b), i, "commit", "-q", "-m", "feat a")
    tree_oid = _run_ok(
        ["git", "-C", str(b), "rev-parse", "HEAD^{tree}"], i, capture_output=True, text=True
    ).stdout.strip()
    sys.path.insert(0, str(REPO / "lib"))
    import importlib
    import wbconf as repo_wbconf

    importlib.reload(repo_wbconf)

    def _check_auth() -> bool:
        a = os.environ.get("FACTORIO_WB_STATE")
        os.environ["FACTORIO_WB_STATE"] = str(tp / ".local/share/factorio-workbench/state")
        try:
            return repo_wbconf.has_authorizing_code_review(str(primary), tree_oid, ttl_minutes=45.0)
        finally:
            if a is None:
                os.environ.pop("FACTORIO_WB_STATE", None)
            else:
                os.environ["FACTORIO_WB_STATE"] = a

    _run_ok(
        [cr, "--kind", "visual", "--goal", "v", "--image", str(e), "--repo", str(b)],
        a,
        capture_output=True,
    )
    assert not _check_auth()
    _run_ok(
        [cr, "--kind", "plan", "--goal", "p", "--repo", str(b), "--diff", "main...HEAD"],
        a,
        capture_output=True,
    )
    assert not _check_auth()
    _run_ok(
        [cr, "--kind", "code", "--goal", "partial", "--repo", str(b), "--file", str(b / "src.rs")],
        a,
        capture_output=True,
    )
    assert not _check_auth()
    (b / "src.rs").write_text("fn main() { /* dirty */ }\n")
    _run_ok(
        [cr, "--kind", "code", "--goal", "dirty wt", "--repo", str(b), "--diff", "main...HEAD"],
        a,
        capture_output=True,
    )
    _g("git", str(b), i, "checkout", "--", "src.rs")
    assert not _check_auth()
    _run_ok(
        [cr, "--kind", "code", "--goal", "r1 issues", "--repo", str(b), "--diff", "main...HEAD"],
        dict(a, W1_CODEX_MODE="issues_major"),
        capture_output=True,
    )
    assert not _check_auth()
    d = tp / "r1-notes.md"
    d.write_text("codex:F1: Rejected minor item with evidence.\n")
    _run_ok(
        [
            cr,
            "--kind",
            "code",
            "--goal",
            "r2 blocker",
            "--repo",
            str(b),
            "--diff",
            "main...HEAD",
            "--round",
            "2",
            "--notes",
            str(d),
        ],
        dict(a, W1_CODEX_MODE="issues_blocker"),
        capture_output=True,
    )
    assert not _check_auth()
    _run_ok(
        [
            cr,
            "--kind",
            "code",
            "--goal",
            "r2 without fresh r1",
            "--repo",
            str(b),
            "--diff",
            "main...HEAD",
            "--round",
            "2",
            "--notes",
            str(d),
        ],
        dict(a, W1_CODEX_MODE="issues_major", W1_OPUS_MODE="ok"),
        capture_output=True,
    )
    assert not _check_auth()
    _run_ok(
        [cr, "--kind", "code", "--goal", "r1 fresh", "--repo", str(b), "--diff", "main...HEAD"],
        dict(a, W1_CODEX_MODE="issues_major"),
        capture_output=True,
    )
    _run_ok(
        [
            cr,
            "--kind",
            "code",
            "--goal",
            "same fam",
            "--repo",
            str(b),
            "--diff",
            "main...HEAD",
            "--author-family",
            "gemini",
            "--reviewer",
            "antigravity",
        ],
        a,
        capture_output=True,
    )
    assert not _check_auth()
    _run_ok(
        [
            cr,
            "--kind",
            "code",
            "--goal",
            "r1 fresh",
            "--repo",
            str(b),
            "--diff",
            "main...HEAD",
            "--round",
            "2",
            "--notes",
            str(d),
        ],
        dict(a, W1_CODEX_MODE="issues_major", W1_OPUS_MODE="ok"),
        capture_output=True,
    )
    _g("git", str(primary), i, "merge", "--ff-only", "-q", "feat/a")
    assert _check_auth() is True
    if f.exists():
        f.unlink()
    P = _run_t(
        [cr, "--kind", "doc", "--goal", "trigger opus 95h cap", "--file", str(d)],
        dict(a, W1_CODEX_MODE="ok", W1_OPUS_MODE="quota_95h"),
    )
    assert P.returncode == 0
    j = tp / ".local/share/factorio-workbench/state"
    h = j / "quota-cooldowns.json"
    H = j / "quota-cooldowns.json.lock"
    assert h.is_file() and H.is_file()
    B = json.loads(h.read_text())
    I = B.get("pools", B)
    assert "agy:claude_gpt" in I
    J = float(I["agy:claude_gpt"]["expires_at"])
    assert (95 * 3600) < (J - time.time()) <= (96 * 3600)
    f.unlink()
    Q = _run_t(
        [cr, "--kind", "doc", "--goal", "cached skip opus", "--file", str(d)],
        dict(a, W1_CODEX_MODE="ok", W1_OPUS_MODE="quota_95h"),
    )
    assert Q.returncode == 0
    assert not f.exists()
    R = _run_t(
        [cr, "--kind", "doc", "--goal", "codex author uses agy gemini", "--file", str(d)],
        dict(a, CODEX_THREAD_ID="t-cdx", W1_GEMINI_MODE="ok", W1_OPUS_MODE="quota_95h"),
    )
    assert R.returncode == 0
    o = [json.loads(ln) for ln in f.read_text().splitlines() if ln.strip()]
    assert len(o) == 1 and "gemini" in o[0]["model"]
    S = _run_t(
        [cr, "--kind", "doc", "--goal", "codex clock cap", "--file", str(d), "--reviewer", "codex"],
        dict(a, W1_CODEX_MODE="quota_clock"),
    )
    assert S.returncode == 4
    C = json.loads(h.read_text()).get("pools", {})
    assert "codex:chatgpt" in C
    assert 60 < (float(C["codex:chatgpt"]["expires_at"]) - time.time()) <= 905
    K = _run_t([T], a)
    assert K.returncode == 0
    assert "agy:claude_gpt" in K.stdout and "codex:chatgpt" in K.stdout
    L = _run_t(
        [cr, "--probe-quota", "--kind", "doc", "--goal", "clear pools", "--file", str(d)],
        dict(a, W1_CODEX_MODE="ok", W1_OPUS_MODE="ok"),
    )
    assert L.returncode == 0
    g = json.loads(h.read_text()).get("pools", {})
    assert "agy:claude_gpt" not in g and "codex:chatgpt" not in g


def test_fast_w2_r43_review_gate_relevant_remotes_deadline(tmp_path: Path):
    c = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbconf as _wbc

    h = _load_script("rg_r43", REPO / "hooks" / "review-gate.py")
    b = REAL_GIT
    e = _ec(c)
    f = c / "orig43.git"
    _init_bare(f, e)
    a = c / "pr43"
    _g(b, c, e, "init", "-q", "-b", "main", str(a))
    _setup_repo_cfg(a, f, e)
    (a / "a.rs").write_text("fn a(){}\n")
    _gac(a, e, "c1", ".")
    _g(b, a, e, "push", "-q", "-u", "origin", "main")
    _g(b, a, e, "checkout", "-q", "-b", "feat43", "main")
    (a / "a.rs").write_text("fn a2(){}\n")
    _gac(a, e, "c2", "a.rs")
    _g(b, a, e, "push", "-q", "-u", "origin", "feat43")
    _g(b, a, e, "remote", "add", "offline-backup", "/nonexistent/unreachable/backup43.git")
    _g(b, a, e, "config", "remote.origin.gh-resolved", "base")
    i = _wbc.git_common_dir(str(a))
    j = _run_t([b, "-C", str(a), "rev-parse", "main"], e).stdout.strip()
    k = _run_t([b, "-C", str(a), "rev-parse", "HEAD"], e).stdout.strip()
    l = _run_t([b, "-C", str(a), "rev-parse", "HEAD^{tree}"], e).stdout.strip()
    g = os.environ.get("FACTORIO_WB_STATE")
    os.environ["FACTORIO_WB_STATE"] = str(c / "st-rg43")
    try:
        _wbc.write_code_review_marker(
            i,
            l,
            target_commit_oid=k,
            base_oid=j,
            kind="code",
            verdict="ok",
            authorizes_push=True,
            has_blockers=False,
            reviewer="codex",
            round_num=1,
        )
        d = h.handle(
            {
                "tool": "shell",
                "cwd": str(a),
                "session_id": "s43",
                "command": 'gh pr create --title "ok" --body "ok"',
            }
        )
        assert d is None
    finally:
        if g is None:
            os.environ.pop("FACTORIO_WB_STATE", None)
        else:
            os.environ["FACTORIO_WB_STATE"] = g


def test_fast_w1_r44_visual_png_validation_and_ztxt_secret(tmp_path):
    tp = tmp_path
    import struct, zlib

    _a = _load_script("cr_r44", REPO / "bin" / "cross-review")

    def _ch(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 4294967295)

    _g = _ch(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    _h = _ch(b"IDAT", zlib.compress(b'\x00\x11"3'))
    _i = _ch(b"IEND", b"")
    _b = tp / "trunc.png"
    _b.write_bytes(b"\x89PNG\r\n\x1a\n" + _g[:14])
    _e = False
    try:
        _a.prepare_visual_attachments([], [str(_b)])
    except ValueError:
        _e = True
    assert _e
    a = "ghp_" + "Z" * 34
    _l = _ch(b"zTXt", b"Comment\x00\x00" + zlib.compress(f"leak={a}".encode("ascii")))
    _f = tp / "zsec.png"
    _f.write_bytes(b"\x89PNG\r\n\x1a\n" + _g + _l + _h + _i)
    _c = False
    try:
        _a.prepare_visual_attachments([], [str(_f)])
    except _a._SecretDetectedError:
        _c = True
    assert _c
    _d = _ch(b"tEXt", b"Author\x00Alice")
    _j = tp / "ok.png"
    _j.write_bytes(b"\x89PNG\r\n\x1a\n" + _g + _d + _h + _i)
    _k, _ = _a.prepare_visual_attachments([], [str(_j)])
    assert len(_k) == 1 and b"Alice" not in _k[0][1]


def test_fast_w2_r44_review_gate_get_url_shared_deadline(tmp_path: Path):
    c = tmp_path
    import time as _tm

    f = _load_script("rg_r44", REPO / "hooks" / "review-gate.py")
    h = REAL_GIT
    e = _ec(c)
    b = c / "b44.git"
    _init_bare(b, e)
    a = c / "pr44"
    _g(h, c, e, "init", "-q", "-b", "main", str(a))
    _setup_repo_cfg(a, b, e)
    (a / "a").write_text("1")
    _gac(a, e, "c1", ".")
    _g(h, a, e, "push", "-q", "-u", "origin", "main")
    _g(h, a, e, "checkout", "-q", "-b", "feat44", "main")
    (a / "a").write_text("2")
    _gac(a, e, "c2", "a")
    _g(h, a, e, "push", "-q", "-u", "origin", "feat44")
    for i in range(4):
        _g(h, a, e, "remote", "add", f"f{i}", str(b))
        _g(h, a, e, "config", f"remote.f{i}.gh-resolved", f"u/r{i}")
    _g(h, a, e, "config", "remote.origin.gh-resolved", "base")
    f._PR_GATE_BUDGET_S = 0.25
    j = c / "sgit"
    j.mkdir()
    _stub(
        j / "git",
        f'#!/bin/sh\ncase "$*" in *"symbolic-ref"*|*"config"*|*"remote get-url"*) sleep 0.12;; esac\nexec {h!r} "$@"\n',
    )
    k = os.environ.get("PATH")
    os.environ["PATH"] = f"{j}:{k}"
    g = _tm.monotonic()
    try:
        d = f.handle(
            {
                "tool": "shell",
                "cwd": str(a),
                "session_id": "s44",
                "command": 'gh pr create --title "t" --body "b"',
            }
        )
    finally:
        os.environ["PATH"] = k or ""
    assert d is not None and d.get("decision") == "deny" and (_tm.monotonic() - g) < 0.85


def test_fast_w1_visual_static_png_only_and_raster_check(tmp_path: Path):
    tp = tmp_path
    import struct, zlib

    cr = _load_script("cr_r45", REPO / "bin" / "cross-review")
    g = tp / "p.jpg"
    g.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x02\x00\x00\x01\x00\x01\x00\x00\xff\xd9")
    h = tp / "ok.gif"
    h.write_bytes(
        b"GIF89a"
        + struct.pack("<HHBBB", 1, 1, 0, 0, 0)
        + b"\x2c"
        + struct.pack("<HHHHB", 0, 0, 1, 1, 0)
        + b"\x02\x02\x44\x01\x00\x3b"
    )
    b = b"WEBP" + b'VP8L\x0f\x00\x00\x00/\x01@\x00\x00\x07\x10\xf5\x8f\xfe\x07"\xa2\xff\x01\x00'
    c = tp / "ok.webp"
    c.write_bytes(b"RIFF" + struct.pack("<I", len(b)) + b)
    for i in (g, h, c):
        e = False
        try:
            cr.prepare_visual_attachments([], [str(i)])
        except ValueError as exc:
            e = "png" in str(exc).lower()
        assert e

    def _pch(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    a = tp / "bad_raster.png"
    a.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _pch(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
        + _pch(b"IDAT", zlib.compress(b"\x00\x11\x22\x33"))
        + _pch(b"IEND", b"")
    )
    f = False
    try:
        cr.prepare_visual_attachments([], [str(a)])
    except ValueError:
        f = True
    assert f


def test_fast_w1_r2_blocker_consumes_r1_receipt(tmp_path):
    b = tmp_path
    a = _load_script("cr_r46w1", REPO / "bin" / "cross-review")
    f = b / "plan.md"
    f.write_text("# Plan\n")
    c = b / "n.md"
    c.write_text("codex:F1: Fixed x.\n")
    e = b / "st"
    d = os.environ.get("FACTORIO_WB_STATE")
    os.environ["FACTORIO_WB_STATE"] = str(e)
    try:
        a.write_marker(
            [str(f)],
            "codex",
            "plan",
            "Verdict: ISSUES\n### Major\n- fix x\n",
            round_num=1,
            verdict="issues",
            has_blockers=False,
            opposite_family_ok=True,
        )
        assert a._has_prior_round1_evidence("plan", "", "", [str(f)], str(c)) is True
        a.write_marker(
            [str(f)],
            "codex",
            "plan",
            "Verdict: ISSUES\n### Blocker\n- broken y\n",
            round_num=2,
            verdict="issues",
            has_blockers=True,
            opposite_family_ok=True,
        )
        assert a._has_prior_round1_evidence("plan", "", "", [str(f)], str(c)) is False
    finally:
        if d is None:
            os.environ.pop("FACTORIO_WB_STATE", None)
        else:
            os.environ["FACTORIO_WB_STATE"] = d


def test_fast_r47_apng_multiframe_gif_and_clean_blob_cache(tmp_path):
    tp = tmp_path
    import struct, zlib

    cr = _load_script("cr_r47", REPO / "bin" / "cross-review")

    def _ch(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 4294967295)

    _c = tp / "a.png"
    _c.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _ch(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + _ch(b"acTL", struct.pack(">II", 2, 0))
        + _ch(b"IDAT", zlib.compress(b'\x00\x11"3'))
        + _ch(b"IEND", b"")
    )
    _a = False
    try:
        cr.prepare_visual_attachments([], [str(_c)])
    except ValueError:
        _a = True
    assert _a
    h = b"," + struct.pack("<HHHHB", 0, 0, 1, 1, 0) + b"\x02\x02D\x01\x00"
    _d = tp / "a.gif"
    _d.write_bytes(b"GIF89a" + struct.pack("<HHBBB", 1, 1, 0, 0, 0) + h + h + b";")
    _b = False
    try:
        cr.prepare_visual_attachments([], [str(_d)])
    except ValueError:
        _b = True
    assert _b
    rg = REAL_GIT
    e = _ec(tp)
    r = tp / "bcr"
    _g(rg, tp, e, "init", "-q", "-b", "main", str(r))
    _g(rg, r, e, "config", "user.email", "t@e.c")
    _g(rg, r, e, "config", "user.name", "T")
    (r / "a").write_text("1")
    _gac(r, e, "c0", "a")
    b0 = _run_t([rg, "-C", str(r), "rev-parse", "HEAD"], e).stdout.strip()
    (r / "clean.bin").write_bytes(b"\x00\x01CLEAN_BIN\x00")
    _gac(r, e, "c1", "clean.bin")
    b1 = _run_t([rg, "-C", str(r), "rev-parse", "HEAD"], e).stdout.strip()
    c = _run_t([rg, "-C", str(r), "rev-parse", "HEAD:clean.bin"], e).stdout.strip()
    j = "ghp_" + ("Q" * 34)
    (r / "sec.bin").write_bytes(b"\x00\x02" + j.encode() + b"\x00")
    _gac(r, e, "c2", "sec.bin")
    b2 = _run_t([rg, "-C", str(r), "rev-parse", "HEAD"], e).stdout.strip()
    f = _run_t([rg, "-C", str(r), "rev-parse", "HEAD:sec.bin"], e).stdout.strip()
    b = os.environ.get("FACTORIO_WB_STATE")
    os.environ["FACTORIO_WB_STATE"] = str(tp / "cbs")
    try:
        assert cr.scan_commit_range_secrets(str(r), b0, b1) is None
        cp, cv, i = cr._clean_blob_cache_state()
        assert c in i
        assert cr.scan_commit_range_secrets(str(r), b0, b1) is None
        assert cr.scan_commit_range_secrets(str(r), b1, b2) is not None
        _, _, g = cr._clean_blob_cache_state()
        assert f not in g
        a = cr.SECRET_PATTERNS
        cr.SECRET_PATTERNS = list(a) + [("test_extra", "NEVER_MATCH_999")]
        try:
            assert cr._clean_blob_cache_state()[2] == set()
        finally:
            cr.SECRET_PATTERNS = a
    finally:
        if b is None:
            os.environ.pop("FACTORIO_WB_STATE", None)
        else:
            os.environ["FACTORIO_WB_STATE"] = b


def test_fast_w1_slice(tmp_path):
    tp = tmp_path
    import sys as _sys

    for sp in (str(REPO), str(REPO / "lib")):
        if sp not in _sys.path:
            _sys.path.insert(0, sp)
    import wbconf as _wbcf

    cr = _load_script("cr_w1s", REPO / "bin" / "cross-review")
    with _inproc_env(_ec(tp)):
        _wbcf.update_quota_cooldowns(
            {"agy:claude_gpt": {"expires_at": 9999999999.0, "reason": "q"}}
        )
        assert (
            "agy:claude_gpt" in _wbcf.load_active_quota_cooldowns()
            and "agy:gemini" not in _wbcf.load_active_quota_cooldowns()
        )
        assert (
            cr.reviewer_pool_key("opus", "antigravity", "claude-opus-5-5-high")[2]
            == "agy:claude_gpt"
        )
        assert cr.reviewer_pool_key("antigravity", "antigravity", "gemini-3-pro")[2] == "agy:gemini"


def test_fast_w1_r53_r54_single_annotate_heading_and_png_srgb_whitelist(tmp_path):
    tp = tmp_path
    import struct, sys as _sys, zlib

    for sp in (str(REPO), str(REPO / "lib")):
        if sp not in _sys.path:
            _sys.path.insert(0, sp)
    cr = _load_script("cr_r54", REPO / "bin" / "cross-review")
    pf = tp / "p53.md"
    pf.write_text("# Plan\n")
    n_neg = tp / "nneg.md"
    n_neg.write_text("codex:F1: Not fixed. Still unresolved.\ncodex:F2: Fixed.\nopus:F1: Fixed.\n")
    n_good = tp / "ngood.md"
    n_good.write_text(
        "codex:F1: Fixed.\ncodex:F2: Rejected with evidence.\nopus:F1: Accepted and resolved.\n"
    )
    comb = (
        "Verdict: ISSUES\n\n## Reviewer: codex (1.0s)\nVerdict: ISSUES\n### Major\n- First bullet finding\n\nUnbulleted prose major after bullet.\n\n"
        "## Reviewer: opus [antigravity: claude-opus-5-5-high] (1.2s)\nVerdict: ISSUES\n### Blocker\n- Opus blocker item\n"
    )
    with _inproc_env(_ec(tp), {"FACTORIO_WB_STATE": str(tp / "crs53")}):
        cr.write_marker(
            [str(pf)],
            "codex+opus",
            "plan",
            comb,
            round_num=1,
            verdict="issues",
            has_blockers=True,
            opposite_family_ok=True,
            goal="g53",
            series_id="s53",
        )
        saved_md = (tp / "crs53/cross-review/last-review.md").read_text()
        assert "[codex:F1]" in saved_md and "[codex:F2]" in saved_md and "[opus:F1]" in saved_md
        assert (
            cr._has_prior_round1_evidence(
                "plan", "", "", [str(pf)], str(n_neg), goal="g53", series_id="s53"
            )
            is False
        )
        assert (
            cr._has_prior_round1_evidence(
                "plan",
                "",
                "",
                [str(pf)],
                str(n_good),
                goal="g53",
                series_id="s53",
                notes_text="codex:F1: Not fixed.\ncodex:F2: Fixed.\nopus:F1: Fixed.\n",
            )
            is False
        )
        assert (
            cr._has_prior_round1_evidence(
                "plan",
                "",
                "",
                [str(pf)],
                str(n_good),
                goal="g53",
                series_id="s53",
                notes_text=n_good.read_text(),
            )
            is True
        )
    h_e2e = tp / "he2e"
    e_e2e = _ec(h_e2e)
    _stub(
        h_e2e / ".local/bin/codex",
        '#!/bin/sh\ncat >/dev/null\nprintf "Verdict: ISSUES\\n### Major: inline heading check\\n- second bullet finding\\n"\n',
    )
    n_only1 = tp / "nonly1.md"
    n_only1.write_text("codex:F1: Fixed inline heading only.\n")
    n_both = tp / "nboth.md"
    n_both.write_text("codex:F1: Fixed inline heading.\ncodex:F2: Fixed second bullet.\n")
    with _inproc_env(e_e2e, {"FACTORIO_WB_STATE": str(tp / "crs_e2e")}):
        assert (
            cr.main(
                [
                    "--reviewer",
                    "codex",
                    "--kind",
                    "plan",
                    "--goal",
                    "g-e2e",
                    "--file",
                    str(pf),
                    "--round",
                    "1",
                ]
            )
            == 0
        )
        lat_doc = json.loads((tp / "crs_e2e/cross-review/latest.json").read_text())
        assert lat_doc["finding_ids"] == ["codex:F1", "codex:F2"]
        assert (
            cr.main(
                [
                    "--reviewer",
                    "codex",
                    "--kind",
                    "plan",
                    "--goal",
                    "g-e2e",
                    "--file",
                    str(pf),
                    "--round",
                    "2",
                    "--notes",
                    str(n_only1),
                ]
            )
            == 0
        )
        assert (
            json.loads((tp / "crs_e2e/cross-review/latest.json").read_text())["verdict"] == "issues"
        )
        assert (
            cr.main(
                [
                    "--reviewer",
                    "codex",
                    "--kind",
                    "plan",
                    "--goal",
                    "g-e2e",
                    "--file",
                    str(pf),
                    "--round",
                    "1",
                ]
            )
            == 0
        )
        assert (
            cr.main(
                [
                    "--reviewer",
                    "codex",
                    "--kind",
                    "plan",
                    "--goal",
                    "g-e2e",
                    "--file",
                    str(pf),
                    "--round",
                    "2",
                    "--notes",
                    str(n_both),
                ]
            )
            == 0
        )
        assert (
            json.loads((tp / "crs_e2e/cross-review/latest.json").read_text())["verdict"]
            == "adjudicated_ok"
        )

    def _ch(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    ih = _ch(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    id_ok = _ch(b"IDAT", zlib.compress(b"\x00\x01\x02\x03"))
    ie = _ch(b"IEND", b"")
    hit_tr = False
    try:
        cr._zlib_Bounded(zlib.compress(b"hello") + b"TRAILING_GARBAGE")
    except ValueError:
        hit_tr = True
    assert hit_tr
    p_iccp = tp / "iccp.png"
    p_iccp.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + ih
        + _ch(b"iCCP", b"P3\x00\x00" + zlib.compress(b"fake-icc-profile"))
        + id_ok
        + ie
    )
    p_gama = tp / "gama.png"
    p_gama.write_bytes(
        b"\x89PNG\r\n\x1a\n" + ih + _ch(b"gAMA", struct.pack(">I", 100000)) + id_ok + ie
    )
    p_chrm = tp / "chrm.png"
    p_chrm.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + ih
        + _ch(b"cHRM", struct.pack(">8I", 1, 2, 3, 4, 5, 6, 7, 8))
        + id_ok
        + ie
    )
    for bad_p in (p_iccp, p_gama, p_chrm):
        hit_bp = False
        try:
            cr.prepare_visual_attachments([], [str(bad_p)])
        except ValueError:
            hit_bp = True
        assert hit_bp
    p_anc = tp / "anc.png"
    p_anc.write_bytes(
        b"\x89PNG\r\n\x1a\n" + ih + _ch(b"ruSt", b"CUSTOM_UNKNOWN_PAYLOAD") + id_ok + ie
    )
    att_anc, _ = cr.prepare_visual_attachments([], [str(p_anc)])
    assert b"CUSTOM_UNKNOWN_PAYLOAD" not in att_anc[0][1]


def _install_multishard_reviewer_stubs(home_dir: Path) -> None:
    codex_script = NL.join(
        [
            "#!/usr/bin/env python3",
            "import json, os, re, sys",
            "prompt = sys.stdin.read()",
            "m = re.search(r'Active shard: `shard (\\d+)/(\\d+) \\(([^)]+)\\)`', prompt)",
            "slug = m.group(3) if m else 'single'",
            "has_notes = '## Round-2 Adjudication Notes' in prompt",
            "log_path = os.environ.get('MS_CODEX_LOG')",
            "if log_path:",
            "    with open(log_path, 'a', encoding='utf-8') as lf:",
            "        lf.write(json.dumps({'slug': slug, 'has_notes': has_notes, 'chars': len(prompt)}) + '\\n')",
            "fail_once_slug = os.environ.get('MS_FAIL_ONCE_SLUG', '')",
            "fail_marker = os.environ.get('MS_FAIL_ONCE_FILE', '')",
            "if fail_once_slug and slug == fail_once_slug and fail_marker and not os.path.exists(fail_marker):",
            "    open(fail_marker, 'w', encoding='utf-8').write('1')",
            "    sys.stderr.write('ERROR: transient TLS transport timeout\\n')",
            "    sys.exit(1)",
            "blocker_slug = os.environ.get('MS_BLOCKER_SLUG', '')",
            "if blocker_slug and slug == blocker_slug:",
            "    print('Verdict: ISSUES\\n### Blocker\\n- Unhandled race condition in ' + slug + ' at line 12')",
            "    sys.exit(0)",
            "major_slug = os.environ.get('MS_MAJOR_SLUG', '')",
            "if major_slug and slug == major_slug:",
            "    print('Verdict: ISSUES\\n### Major\\n- Guard zero divisor in ' + slug + ' at src/engine.rs:4')",
            "    sys.exit(0)",
            "print('Verdict: OK\\nClean.')",
            "",
        ]
    )
    agy_script = NL.join(
        [
            "#!/usr/bin/env python3",
            "import json, os, re, sys",
            "evt = json.loads(sys.stdin.readline())",
            "prompt = evt['message']['content']",
            "m = re.search(r'Active shard: `shard (\\d+)/(\\d+) \\(([^)]+)\\)`', prompt)",
            "slug = m.group(3) if m else 'single'",
            "log_path = os.environ.get('MS_AGY_LOG')",
            "if log_path:",
            "    with open(log_path, 'a', encoding='utf-8') as lf:",
            "        lf.write(json.dumps({'slug': slug}) + '\\n')",
            "resp = {'event': 'result', 'result': {'conversation_id': 'c1', 'status': 'SUCCESS', 'response': 'Verdict: OK\\nClean.', 'error': ''}}",
            "print(json.dumps(resp))",
            "",
        ]
    )
    _stub(home_dir / ".local" / "bin" / "codex", codex_script)
    _stub(home_dir / ".local" / "bin" / "agy", agy_script)


def test_w1_1b_multishard_dry_run_round1_ok_and_blocker_refusal(tmp_path: Path):
    if str(REPO / "lib") not in sys.path:
        sys.path.insert(0, str(REPO / "lib"))
    import wbconf as _wbc
    import wbreview_shard as _ws
    import wbverify as _wbv

    cr = _load_script("cr_w1_1b_r1", REPO / "bin" / "cross-review")
    home_dir = tmp_path / "home_r1"
    env = _ec(home_dir)
    _install_multishard_reviewer_stubs(home_dir)

    bare = tmp_path / "origin_r1.git"
    repo = home_dir / "code" / "skyfoundry"
    repo.parent.mkdir(parents=True, exist_ok=True)
    _init_bare(bare, env)
    _g(REAL_GIT, tmp_path, env, "init", "-q", "-b", "main", str(repo))
    _setup_repo_cfg(repo, bare, env)

    (repo / "crates" / "render" / "src").mkdir(parents=True)
    (repo / "crates" / "core" / "src").mkdir(parents=True)
    (repo / "crates" / "render" / "Cargo.toml").write_text(
        '[package]\nname = "render"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (repo / "crates" / "render" / "src" / "lib.rs").write_text(
        "pub fn boot() -> u32 { 1 }\n", encoding="utf-8"
    )
    (repo / "crates" / "core" / "src" / "lib.rs").write_text(
        "pub fn tick() -> u64 { 1 }\n", encoding="utf-8"
    )
    _gac(repo, env, "seed base")
    base_oid = _run_t([REAL_GIT, "-C", str(repo), "rev-parse", "HEAD"], env).stdout.strip()
    _g(REAL_GIT, repo, dict(env, REVIEW_SKIP="seed"), "push", "-q", "-u", "origin", "main")

    # Add > 1.1M-char single-hunk Rust file plus > 300k-char sibling crate diff.
    monolith_lines = [
        f"pub fn kernel_pass_{idx:05d}(a: u64, b: u64) -> u64 {{ (a ^ b).wrapping_add({idx}) }}\n"
        for idx in range(14_600)
    ]
    monolith_body = "".join(monolith_lines)
    assert len(monolith_body) > 1_100_000
    (repo / "crates" / "render" / "src" / "monolith.rs").write_text(
        monolith_body, encoding="utf-8"
    )
    core_step = "    let v = acc.wrapping_mul(0x9e37_79b9).wrapping_add(1);\n"
    core_body = "pub struct SimCore { pub step: u64 }\n" + (core_step * 5_600)
    assert len(core_body) > 300_000
    (repo / "crates" / "core" / "src" / "lib.rs").write_text(core_body, encoding="utf-8")
    _gac(repo, env, "add 1.1M single-hunk monolith and 300k core")
    target_oid = _run_t([REAL_GIT, "-C", str(repo), "rev-parse", "HEAD"], env).stdout.strip()
    tree_oid = _run_t(
        [REAL_GIT, "-C", str(repo), "rev-parse", "HEAD^{tree}"], env
    ).stdout.strip()

    state_root = tmp_path / "state_r1"
    cr_state_dir = state_root / "cross-review"

    # 1. --dry-run must report multi-shard metrics and write 0 files under state/cross-review/.
    import contextlib
    import io

    dry_out = io.StringIO()
    with _inproc_env(env, {"FACTORIO_WB_STATE": str(state_root)}):
        with contextlib.redirect_stdout(dry_out):
            rc_dry = cr.main(
                [
                    "--kind",
                    "code",
                    "--goal",
                    "Verify multi-shard dry run",
                    "--repo",
                    str(repo),
                    "--diff",
                    "origin/main...HEAD",
                    "--dry-run",
                ]
            )
    assert rc_dry == 0
    dry_line = dry_out.getvalue().strip()
    assert "DRY-RUN reviewer=codex+opus" in dry_line
    assert "synthesis_shard=True" in dry_line
    assert "ledger_coverage=100%" in dry_line
    assert "truncated=False" in dry_line
    assert "files=0 diff=True" in dry_line
    shards_field = [tok for tok in dry_line.split() if tok.startswith("shards=")][0]
    shard_total = int(shards_field.split("=", 1)[1])
    assert shard_total >= 8
    assert not cr_state_dir.exists() or list(cr_state_dir.rglob("*")) == []

    # 2. 1 shard returning a Blocker sets has_blockers=True, authorizes_push=False, and blocks push.
    codex_log = tmp_path / "codex_r1.jsonl"
    with _inproc_env(
        env,
        {
            "FACTORIO_WB_STATE": str(state_root),
            "MS_CODEX_LOG": str(codex_log),
            "MS_BLOCKER_SLUG": "core#1",
            "WB_SHARD_RETRY_DELAY_S": "0",
        },
    ):
        rc_blk = cr.main(
            [
                "--kind",
                "code",
                "--goal",
                "Multi-shard blocker check",
                "--repo",
                str(repo),
                "--diff",
                "origin/main...HEAD",
            ]
        )
        assert rc_blk == 0
        latest_blk = json.loads((cr_state_dir / "latest.json").read_text(encoding="utf-8"))
        assert latest_blk["has_blockers"] is True
        assert latest_blk["authorizes_push"] is False
        assert latest_blk["verdict"] == "issues"
        assert latest_blk["policy_version"] == 2
        push_stdin = f"refs/heads/main {target_oid} refs/heads/main {base_oid}\n".encode("ascii")
        rc_push_blk, msgs_blk = _wbv.evaluate_workbench_pre_push(str(repo), push_stdin, env=os.environ)
        assert rc_push_blk == 1
        assert any("BLOCKED push" in msg for msg in msgs_blk)

    # 3. Round-1 Verdict: OK across all shards + synth#1 (with 1 transient retry on synth#1)
    #    mints policy_version=2 marker with live range_inventory_sha256 and authorizes pre-push!
    codex_log.unlink(missing_ok=True)
    fail_once_file = tmp_path / "synth_failed_once.flag"
    _, expected_inv_sha = _ws.compute_range_inventory(str(repo), base_oid, target_oid)
    with _inproc_env(
        env,
        {
            "FACTORIO_WB_STATE": str(state_root),
            "MS_CODEX_LOG": str(codex_log),
            "MS_FAIL_ONCE_SLUG": "synth#1",
            "MS_FAIL_ONCE_FILE": str(fail_once_file),
            "WB_SHARD_RETRY_DELAY_S": "0",
        },
    ):
        rc_ok = cr.main(
            [
                "--kind",
                "code",
                "--goal",
                "Multi-shard clean pass",
                "--repo",
                str(repo),
                "--diff",
                "origin/main...HEAD",
            ]
        )
        assert rc_ok == 0
        assert fail_once_file.is_file()
        common_dir = _wbc.git_common_dir(str(repo))
        assert common_dir is not None
        marker = _wbc.load_authorizing_code_review(
            common_dir,
            tree_oid,
            base_oid=base_oid,
            target_commit_oid=target_oid,
            min_policy_version=2,
            range_inventory_sha256=expected_inv_sha,
        )
        assert marker is not None
        assert marker["policy_version"] == 2
        assert marker["range_inventory_sha256"] == expected_inv_sha
        assert marker["authorizes_push"] is True
        assert marker["has_blockers"] is False
        assert marker["verdict"] == "ok"

        push_stdin = f"refs/heads/main {target_oid} refs/heads/main {base_oid}\n".encode("ascii")
        rc_push_ok, _ = _wbv.evaluate_workbench_pre_push(str(repo), push_stdin, env=os.environ)
        assert rc_push_ok == 0

    # 4. Context-overflow / truncation fails closed: any_truncated=True clears target_tree_oid
    #    and refuses push authorization.
    state_trunc = tmp_path / "state_trunc"
    orig_max_chars = cr.MAX_CHARS
    cr.MAX_CHARS = 32_000
    try:
        with _inproc_env(env, {"FACTORIO_WB_STATE": str(state_trunc)}):
            rc_tr = cr.main(
                [
                    "--reviewer",
                    "codex",
                    "--kind",
                    "code",
                    "--goal",
                    "Overflow check",
                    "--repo",
                    str(repo),
                    "--diff",
                    "origin/main...HEAD",
                ]
            )
            assert rc_tr == 0
            latest_tr = json.loads(
                (state_trunc / "cross-review" / "latest.json").read_text(encoding="utf-8")
            )
            assert latest_tr["was_truncated"] is True
            assert latest_tr["target_tree_oid"] == ""
            assert latest_tr["authorizes_push"] is False
            push_stdin = f"refs/heads/main {target_oid} refs/heads/main {base_oid}\n".encode(
                "ascii"
            )
            rc_push_tr, _ = _wbv.evaluate_workbench_pre_push(
                str(repo), push_stdin, env=os.environ
            )
            assert rc_push_tr == 1
    finally:
        cr.MAX_CHARS = orig_max_chars


def test_w1_1b_multishard_round2_cache_adjudication_and_pre_push_tamper_guards(tmp_path: Path):
    if str(REPO / "lib") not in sys.path:
        sys.path.insert(0, str(REPO / "lib"))
    import wbconf as _wbc
    import wbreview_shard as _ws
    import wbverify as _wbv

    cr = _load_script("cr_w1_1b_r2", REPO / "bin" / "cross-review")
    home_dir = tmp_path / "home_r2"
    env = _ec(home_dir)
    _install_multishard_reviewer_stubs(home_dir)

    bare = tmp_path / "origin_r2.git"
    repo = home_dir / "code" / "engine_repo"
    repo.parent.mkdir(parents=True, exist_ok=True)
    _init_bare(bare, env)
    _g(REAL_GIT, tmp_path, env, "init", "-q", "-b", "main", str(repo))
    _setup_repo_cfg(repo, bare, env)

    (repo / "crates" / "core" / "src").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "crates" / "core" / "src" / "lib.rs").write_text(
        "pub fn init_core() -> u64 { 0 }\n", encoding="utf-8"
    )
    (repo / "src" / "engine.rs").write_text(
        "pub fn divide(a: u64, b: u64) -> u64 { a / b }\n", encoding="utf-8"
    )
    _gac(repo, env, "initial commit")
    base_oid = _run_t([REAL_GIT, "-C", str(repo), "rev-parse", "HEAD"], env).stdout.strip()
    _g(REAL_GIT, repo, dict(env, REVIEW_SKIP="seed"), "push", "-q", "-u", "origin", "main")

    # Exceed single-shard 240k diff budget across two distinct subsystems: crates-core#1 and src#1.
    core_payload = "pub fn core_kernel() -> u64 {\n" + (
        "    let x = 0x1234_5678u64.wrapping_add(9);\n" * 4_500
    ) + "    0\n}\n"
    src_payload = "pub fn divide(a: u64, b: u64) -> u64 {\n" + (
        "    let pad = a.wrapping_add(17);\n" * 3_500
    ) + "    a / b\n}\n"
    assert len(core_payload) + len(src_payload) > 290_000
    (repo / "crates" / "core" / "src" / "lib.rs").write_text(core_payload, encoding="utf-8")
    (repo / "src" / "engine.rs").write_text(src_payload, encoding="utf-8")
    _gac(repo, env, "expand core and src")

    state_root = tmp_path / "state_r2"
    cr_state_dir = state_root / "cross-review"
    codex_log = tmp_path / "codex_r2.jsonl"

    # Round 1: src#1 emits a Major finding -> annotated as [codex:src#1.F1]
    with _inproc_env(
        env,
        {
            "FACTORIO_WB_STATE": str(state_root),
            "MS_CODEX_LOG": str(codex_log),
            "MS_MAJOR_SLUG": "src#1",
        },
    ):
        rc_r1 = cr.main(
            [
                "--reviewer",
                "codex",
                "--kind",
                "code",
                "--goal",
                "Harden division pipeline",
                "--series",
                "w1-1b-r2",
                "--repo",
                str(repo),
                "--diff",
                "origin/main...HEAD",
                "--round",
                "1",
            ]
        )
        assert rc_r1 == 0

    r1_calls = [
        json.loads(ln)
        for ln in codex_log.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert [c["slug"] for c in r1_calls] == ["core#1", "core#2", "src#1", "synth#1"]
    last_md_r1 = (cr_state_dir / "last-review.md").read_text(encoding="utf-8")
    assert "[codex:src#1.F1]" in last_md_r1

    r1_receipts = list((cr_state_dir / "rounds-r1").glob("*.json"))
    assert len(r1_receipts) == 1
    r1_doc = json.loads(r1_receipts[0].read_text(encoding="utf-8"))
    assert r1_doc["finding_ids"] == ["codex:src#1.F1"]
    assert r1_doc["finding_records"][0]["id"] == "codex:src#1.F1"
    assert r1_doc["finding_records"][0]["reviewer"] == "codex"
    assert r1_doc["finding_records"][0]["shard_slug"] == "src#1"
    assert r1_doc["finding_records"][0]["paths"] == ["src/engine.rs"]
    assert len(r1_doc["range_inventory_sha256"]) == 64

    # Fix src/engine.rs in a follow-up commit while leaving crates/core/src/lib.rs untouched!
    fixed_src_payload = src_payload.replace("    a / b\n", "    if b == 0 { 0 } else { a / b }\n")
    (repo / "src" / "engine.rs").write_text(fixed_src_payload, encoding="utf-8")
    _gac(repo, env, "guard zero divisor in src/engine.rs")
    r2_target_oid = _run_t([REAL_GIT, "-C", str(repo), "rev-parse", "HEAD"], env).stdout.strip()
    r2_tree_oid = _run_t(
        [REAL_GIT, "-C", str(repo), "rev-parse", "HEAD^{tree}"], env
    ).stdout.strip()

    bad_notes = tmp_path / "bad_notes.md"
    bad_notes.write_text("codex:src#1.F1: Still investigating.\n", encoding="utf-8")
    good_notes = tmp_path / "good_notes.md"
    good_notes.write_text(
        "- [codex:src#1.F1]: Fixed zero-divisor check in src/engine.rs.\n", encoding="utf-8"
    )

    # Negative Round-2 guard: non-affirmative disposition fails closed without authorizing push.
    with _inproc_env(env, {"FACTORIO_WB_STATE": str(state_root)}):
        rc_bad_r2 = cr.main(
            [
                "--reviewer",
                "codex",
                "--kind",
                "code",
                "--goal",
                "Harden division pipeline",
                "--series",
                "w1-1b-r2",
                "--repo",
                str(repo),
                "--diff",
                "origin/main...HEAD",
                "--round",
                "2",
                "--notes",
                str(bad_notes),
            ]
        )
        assert rc_bad_r2 == 0
        latest_bad = json.loads((cr_state_dir / "latest.json").read_text(encoding="utf-8"))
        assert latest_bad["verdict"] == "issues"
        assert latest_bad["authorizes_push"] is False

    # Round 2 with affirmative adjudication notes:
    # - crates-core#1 hits shard-cache (0 live CLI invocations!)
    # - src#1 and synth#1 re-run live with Round-2 notes
    # - mints adjudicated_ok policy_version=2 push authorization!
    codex_log.unlink(missing_ok=True)
    with _inproc_env(
        env,
        {
            "FACTORIO_WB_STATE": str(state_root),
            "MS_CODEX_LOG": str(codex_log),
        },
    ):
        rc_r2 = cr.main(
            [
                "--reviewer",
                "codex",
                "--kind",
                "code",
                "--goal",
                "Harden division pipeline",
                "--series",
                "w1-1b-r2",
                "--repo",
                str(repo),
                "--diff",
                "origin/main...HEAD",
                "--round",
                "2",
                "--notes",
                str(good_notes),
            ]
        )
        assert rc_r2 == 0

        r2_calls = [
            json.loads(ln)
            for ln in codex_log.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert [c["slug"] for c in r2_calls] == ["src#1", "synth#1"]
        assert all(c["has_notes"] is True for c in r2_calls)

        common_dir = _wbc.git_common_dir(str(repo))
        assert common_dir is not None
        _, live_r2_inv = _ws.compute_range_inventory(str(repo), base_oid, r2_target_oid)
        marker_r2 = _wbc.load_authorizing_code_review(
            common_dir,
            r2_tree_oid,
            base_oid=base_oid,
            target_commit_oid=r2_target_oid,
            min_policy_version=2,
            range_inventory_sha256=live_r2_inv,
        )
        assert marker_r2 is not None
        assert marker_r2["verdict"] == "adjudicated_ok"
        assert marker_r2["authorizes_push"] is True
        assert marker_r2["policy_version"] == 2
        assert marker_r2["range_inventory_sha256"] == live_r2_inv

        push_stdin = f"refs/heads/main {r2_target_oid} refs/heads/main {base_oid}\n".encode(
            "ascii"
        )
        rc_push_r2, _ = _wbv.evaluate_workbench_pre_push(
            str(repo), push_stdin, env=os.environ
        )
        assert rc_push_r2 == 0

        # Tamper 1: Mismatched remote base_oid with identical target_tree_oid MUST be blocked!
        fake_remote_base = _run_t(
            [REAL_GIT, "-C", str(repo), "rev-parse", "HEAD~1"], env
        ).stdout.strip()
        assert fake_remote_base != base_oid
        mismatch_base_stdin = (
            f"refs/heads/main {r2_target_oid} refs/heads/main {fake_remote_base}\n".encode(
                "ascii"
            )
        )
        rc_mismatch_base, _ = _wbv.evaluate_workbench_pre_push(
            str(repo), mismatch_base_stdin, env=os.environ
        )
        assert rc_mismatch_base == 1

        # Tamper 2: Tampered range_inventory_sha256 on identical target_tree_oid & base_oid MUST be blocked!
        marker_path = Path(_wbc.code_review_marker_path(common_dir, r2_tree_oid, kind="code"))
        orig_marker_doc = json.loads(marker_path.read_text(encoding="utf-8"))
        tampered_inv_doc = dict(orig_marker_doc, range_inventory_sha256="f" * 64)
        marker_path.write_text(json.dumps(tampered_inv_doc), encoding="utf-8")
        rc_tamper_inv, _ = _wbv.evaluate_workbench_pre_push(
            str(repo), push_stdin, env=os.environ
        )
        assert rc_tamper_inv == 1

        # Tamper 3: Downgraded policy_version=1 marker MUST be blocked unless WB_ALLOW_LEGACY_V1_MARKER=1!
        v1_doc = dict(orig_marker_doc, policy_version=1, range_inventory_sha256="")
        marker_path.write_text(json.dumps(v1_doc), encoding="utf-8")
        rc_v1_blocked, _ = _wbv.evaluate_workbench_pre_push(
            str(repo), push_stdin, env=os.environ
        )
        assert rc_v1_blocked == 1
        rc_v1_opt_in, _ = _wbv.evaluate_workbench_pre_push(
            str(repo),
            push_stdin,
            env=dict(os.environ, WB_ALLOW_LEGACY_V1_MARKER="1"),
        )
        assert rc_v1_opt_in == 0

    shard_cache_files = list((cr_state_dir / "shard-cache").glob("*.json"))
    assert len(shard_cache_files) >= 4

    # Synthesis-only Blocker (all content shards OK, synth#1 Blocker) MUST also refuse push.
    state_synth_blk = tmp_path / "state_synth_blk"
    with _inproc_env(
        env,
        {
            "FACTORIO_WB_STATE": str(state_synth_blk),
            "MS_BLOCKER_SLUG": "synth#1",
        },
    ):
        rc_sb = cr.main(
            [
                "--reviewer",
                "codex",
                "--kind",
                "code",
                "--goal",
                "Synthesis blocker check",
                "--repo",
                str(repo),
                "--diff",
                "origin/main...HEAD",
            ]
        )
        assert rc_sb == 0
        sb_doc = json.loads(
            (state_synth_blk / "cross-review" / "latest.json").read_text(encoding="utf-8")
        )
        assert sb_doc["has_blockers"] is True
        assert sb_doc["authorizes_push"] is False
        rc_sb_push, _ = _wbv.evaluate_workbench_pre_push(
            str(repo), push_stdin, env=os.environ
        )
        assert rc_sb_push == 1

    # Full-range secret scan BEFORE compaction/sharding catches intermediate secret deleted later.
    sec_tok = "ghp_" + ("W" * 34)
    (repo / "src" / "temp_secret.rs").write_text(
        f'pub const LEAK: &str = "{sec_tok}";\n', encoding="utf-8"
    )
    _gac(repo, env, "intermediate secret")
    _g(REAL_GIT, repo, env, "rm", "-q", "src/temp_secret.rs")
    _g(REAL_GIT, repo, env, "commit", "-q", "-m", "remove secret file")
    codex_log.unlink(missing_ok=True)
    with _inproc_env(
        env,
        {
            "FACTORIO_WB_STATE": str(tmp_path / "state_sec"),
            "MS_CODEX_LOG": str(codex_log),
        },
    ):
        rc_sec = cr.main(
            [
                "--reviewer",
                "codex",
                "--kind",
                "code",
                "--goal",
                "Secret history check",
                "--repo",
                str(repo),
                "--diff",
                "origin/main...HEAD",
            ]
        )
        assert rc_sec == 3
    assert not codex_log.exists()


def test_shard_cache_ttl_expiry_and_finding_provenance_resolution(tmp_path: Path) -> None:
    import time

    cr = _load_script("cr_ttl_test_mod", REPO / "bin" / "cross-review")
    cache_key = "a" * 64
    targets = [("codex", "codex", None)]
    with _inproc_env(_env(tmp_path), {"FACTORIO_WB_STATE": str(tmp_path / "st_ttl")}):
        outcomes = [cr.ReviewerOutcome("codex", "codex", None, "ok", "Verdict: OK\n", "", 0.1)]
        saved_ts = cr._save_cached_shard_outcomes(cache_key, "lib#1", targets, outcomes, ttl_minutes=10.0)
        hit = cr._load_cached_shard_outcomes(cache_key, targets, "gemini", ttl_minutes=10.0)
        assert hit is not None and abs(hit[1] - saved_ts) < 1.0

        # Age the cached shard beyond TTL -> must return None and evict expired cache file.
        cpath = cr._shard_cache_file_path(cache_key)
        doc = json.loads(Path(cpath).read_text(encoding="utf-8"))
        doc["ts"] = time.time() - 7200.0
        Path(cpath).write_text(json.dumps(doc), encoding="utf-8")
        expired = cr._load_cached_shard_outcomes(cache_key, targets, "gemini", ttl_minutes=10.0)
        assert expired is None
        assert not os.path.exists(cpath)

    # Multi-file shard finding provenance resolves second file rather than defaulting to paths[0].
    import wbreview_shard as _ws

    fake_shard = _ws.ReviewShard(
        slug="lib#1",
        index=1,
        total=2,
        is_synthesis=False,
        paths=["lib/alpha.py", "lib/beta.py"],
        body="...",
        char_count=10,
        est_tokens=5,
        shard_sha256="f" * 64,
        hunk_anchors=[
            {"path": "lib/alpha.py", "new_range": "1..20", "hunk_context_digest": "111111111111"},
            {"path": "lib/beta.py", "new_range": "40..60", "hunk_context_digest": "222222222222"},
        ],
    )
    ann_txt = "- [codex:lib#1.F1] Bug in `lib/beta.py:48` during rollback.\n"
    f_path, h_dig = cr._resolve_finding_provenance_in_shard("codex:lib#1.F1", ann_txt, fake_shard)
    assert f_path == "lib/beta.py" and h_dig == "222222222222"
    u_path, u_dig = cr._resolve_finding_provenance_in_shard(
        "codex:lib#1.F1", "- [codex:lib#1.F1] General architectural concern.\n", fake_shard
    )
    assert u_path == "" and u_dig == ""


def test_mixed_text_to_nul_source_refuses_push_authorization(tmp_path: Path) -> None:
    cr = _load_script("cr_nul_src_mod", REPO / "bin" / "cross-review")
    import wbreview_shard as _ws
    env = _env(
        tmp_path,
        {
            "GIT_AUTHOR_NAME": "T",
            "GIT_AUTHOR_EMAIL": "t@e",
            "GIT_COMMITTER_NAME": "T",
            "GIT_COMMITTER_EMAIL": "t@e",
        },
    )
    repo = tmp_path / "code" / "nul-src"
    repo.mkdir(parents=True)
    subprocess.run([REAL_GIT, "init", "-q", "-b", "main", str(repo)], env=env, check=True)
    (repo / ".gitattributes").write_text("*.rs -diff\n*.py -diff\n", encoding="utf-8")
    (repo / "lib.rs").write_text("pub fn clean() -> i32 { 1 }\n", encoding="utf-8")
    (repo / "tool.py").write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
    _gac(repo, env, "init")
    base_oid = _run_t([REAL_GIT, "-C", str(repo), "rev-parse", "HEAD"], env).stdout.strip()
    common_dir = str((repo / ".git").resolve())

    # Pure text edit under -diff still resolves target tree OID cleanly.
    (repo / "lib.rs").write_text("pub fn clean() -> i32 { 2 }\n", encoding="utf-8")
    _gac(repo, env, "pure text edit")
    clean_oid = _run_t([REAL_GIT, "-C", str(repo), "rev-parse", "HEAD"], env).stdout.strip()
    clean_plan = _ws.plan_review_shards(str(repo), base_oid, clean_oid)
    assert cr._resolve_clean_target_tree_oid(str(repo), common_dir, base_oid, clean_oid, clean_plan.ledger) != ""

    # Mixed text -> NUL edit (even beyond 64 KiB or with #! prefix) must refuse tree OID binding.
    (repo / "lib.rs").write_bytes(b"//" + (b"a" * 70000) + b"\n\x00pub fn hidden() {}\n")
    (repo / "tool.py").write_bytes(b"#!/usr/bin/env python3\nprint('hidden')\x00\n")
    _gac(repo, env, "nul transition")
    nul_oid = _run_t([REAL_GIT, "-C", str(repo), "rev-parse", "HEAD"], env).stdout.strip()
    nul_plan = _ws.plan_review_shards(str(repo), base_oid, nul_oid)
    assert cr._resolve_clean_target_tree_oid(str(repo), common_dir, base_oid, nul_oid, nul_plan.ledger) == ""


