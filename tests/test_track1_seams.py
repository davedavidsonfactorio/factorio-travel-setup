"""Integration tests for workbench ownership and the hooks installed on upgrade."""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml
from test_setup import _REAL_HOME, REPO, _ec, _env, _stub


@pytest.mark.parametrize("make_env", [_env, _ec])
def test_host_isolation(tmp_path, monkeypatch, make_env):
    leaked = (
        "DBUS_SESSION_BUS_ADDRESS",
        "ORCA_CLI_COMMAND",
        "ORCA_PANE_KEY",
        "ORCA_AGENT_PANE",
        "ORCA_TERMINAL_HANDLE",
        "ORCA_TASK_ID",
        "ORCA_DISPATCH_ID",
    )
    for name in leaked:
        monkeypatch.setenv(name, "host")
    host_bin = str(_REAL_HOME / ".local/bin")
    monkeypatch.setenv("PATH", f"{host_bin}:/linux-orca-cli-shim:/usr/bin")
    env = make_env(tmp_path)
    assert not set(leaked).intersection(env)
    runtime = Path(env["XDG_RUNTIME_DIR"])
    assert runtime.is_relative_to(tmp_path)
    assert stat.S_IMODE(runtime.stat().st_mode) == 0o700
    assert host_bin not in env["PATH"].split(os.pathsep)
    assert "linux-orca-cli-shim" not in env["PATH"]
    for tool in ("orca", "orca-ide", "systemctl"):
        assert Path(shutil.which(tool, path=env["PATH"])).parent.name == ".wb-fast-host-stubs"
    override = tmp_path / ".local/bin/systemctl"
    _stub(override, "#!/bin/sh\nexit 1\n")
    assert shutil.which("systemctl", path=env["PATH"]) == str(override)


def run(env, *args, payload=None):
    result = subprocess.run(
        args,
        check=False,
        env=env,
        input=json.dumps(payload) if payload else None,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


INSTALL = REPO / "install.sh"
SHARE = Path(".local/share/factorio-workbench")


def test_reconcile_and_recheck_units(tmp_path):
    log = tmp_path / "systemctl.log"
    env = _env(tmp_path, {"WB_TEST_SYSTEMCTL_LOG": str(log)})
    manifest = tmp_path / SHARE / "install-state.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"systemd": []}')
    units = tmp_path / ".config/systemd/user"
    shutil.copytree(REPO / "systemd", units)
    edited = units / "vault-backup.service"
    edited.write_text(edited.read_text() + "Environment=KEEP=1\n")
    owned = set(units.iterdir()) - {edited}
    for _ in range(2):
        run(env, INSTALL)
        recorded = json.loads(manifest.read_text())["systemd"]
        assert sorted(recorded) == sorted(map(str, owned))
    assert not log.exists()
    timer = units / "wb-clean.timer"
    timer.write_text(timer.read_text() + "# user change\n")
    run(env, INSTALL, "uninstall")
    assert set(units.iterdir()) == {edited, timer}
    assert "KEEP=1" in edited.read_text() and "# user change" in timer.read_text()
    assert log.read_text().splitlines() == [
        "--user disable --now vault-backup.timer",
        "--user daemon-reload",
    ]


@pytest.mark.parametrize("failure", ["disable", "daemon-reload"])
def test_failed_timer_cleanup_keeps_ownership_for_retry(tmp_path, failure):
    env = _env(tmp_path)
    run(env, INSTALL, "--systemd")
    manifest = tmp_path / SHARE / "install-state.json"
    original = manifest.read_bytes()
    units = [Path(name) for name in json.loads(original)["systemd"]]
    assert len(units) == 4
    override = tmp_path / ".local/bin/systemctl"
    _stub(
        override,
        f"""#!/bin/sh
if [ "$2" = "{failure}" ]; then
    exit 1
fi
exit 0
""",
    )
    failed = subprocess.run(
        [INSTALL, "uninstall"], check=False, env=env, capture_output=True, text=True
    )
    assert failed.returncode != 0 and failure in failed.stderr
    assert manifest.read_bytes() == original
    assert (tmp_path / ".local/bin/wb-clean").is_file()
    for path in units:
        assert path.read_bytes() == (REPO / "systemd" / path.name).read_bytes()
    override.unlink()
    run(env, INSTALL, "uninstall")
    assert not manifest.exists()
    assert not any(path.exists() for path in units)


def test_unit_symlinks_are_never_adopted(tmp_path):
    env = _env(tmp_path)
    units = tmp_path / ".config/systemd/user"
    units.mkdir(parents=True)
    link = units / "wb-clean.timer"
    outside = tmp_path / "external"
    shutil.copyfile(REPO / "systemd" / link.name, outside)
    link.symlink_to(outside)
    run(env, INSTALL)
    manifest = tmp_path / SHARE / "install-state.json"
    assert not json.loads(manifest.read_text())["systemd"]
    run(env, INSTALL, "uninstall")
    assert link.is_symlink() and outside.is_file()


def test_prune_only_unselected_managed_content(tmp_path):
    env = _env(tmp_path)
    claude = tmp_path / ".claude"
    lab = tmp_path / "code/factorio-agent-lab/skills/lab-test"
    lab.mkdir(parents=True)
    (lab / "SKILL.md").write_text("lab")
    run(env, INSTALL)
    assert not (claude / "skills").exists()
    run(env, INSTALL, "--harnesses", "claude,gemini,codex")
    rules = claude / "CLAUDE.md"
    rules.write_text("My notes\n" + rules.read_text() + "My footer\n")
    settings = claude / "settings.json"
    doc = json.loads(settings.read_text())
    user_hook = {"type": "command", "command": "echo factorio-workbench"}
    doc["hooks"]["PreToolUse"][0]["hooks"].append(user_hook)
    settings.write_text(json.dumps(doc))
    skills = claude / "skills"
    custom = skills / "cross-review/SKILL.md"
    custom.write_text("custom")
    (skills / "mine").symlink_to(tmp_path / "user-owned")
    # Simulate the legacy installer linking the lab into a global harness.
    assert not (skills / "lab-test").is_symlink()
    (skills / "lab-test").symlink_to(lab)
    args = (INSTALL, "--harnesses", "antigravity,codex", "--prune-unselected-harnesses")
    originals = {
        path: path.read_bytes() for path in (settings, rules, skills / "voice-refresh/SKILL.md")
    }
    run(env, *args, "--dry-run")
    assert all(path.read_bytes() == data for path, data in originals.items())
    failed = subprocess.run(
        args,
        check=False,
        env=dict(env, WB_SIMULATE_INSTALL_FAIL="mid"),
        capture_output=True,
        text=True,
    )
    assert failed.returncode != 0 and "Simulated mid-install failure" in failed.stderr
    assert all(path.read_bytes() == data for path, data in originals.items())
    assert (skills / "lab-test").is_symlink()
    run(env, *args)
    assert rules.read_text().split() == ["My", "notes", "My", "footer"]
    hooks = json.loads(settings.read_text())["hooks"]
    assert hooks == {"PreToolUse": [{"hooks": [user_hook], "matcher": "Bash"}]}
    assert custom.read_text() == "custom"
    assert (skills / "mine").is_symlink()
    assert not (skills / "lab-test").is_symlink()
    assert not (skills / "voice-refresh").exists()
    assert (lab / "SKILL.md").read_text() == "lab"
    assert "factorio-workbench: begin" in (tmp_path / ".gemini/GEMINI.md").read_text()
    assert "hooks" not in json.loads((tmp_path / ".gemini/settings.json").read_text())


def test_prune_copied_skill_files_individually(tmp_path):
    env = _env(tmp_path)
    checkout = tmp_path / "source"
    shutil.copytree(
        REPO, checkout, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache")
    )
    install = checkout / "install.sh"
    source = checkout / "skills/voice-refresh"
    (source / "scripts/tools").mkdir(parents=True)
    (source / "scripts/tools/tool.py").write_text("original")
    (source / "references").mkdir()
    (source / "references/edited.md").write_text("original")
    (source / "references/default.md").write_text("original")
    run(env, install, "--harnesses", "claude,codex")
    skill = tmp_path / ".claude/skills/voice-refresh"
    (source / "scripts/tools/tool.py").write_text("new version")
    (skill / "references/edited.md").write_text("my edits")
    (skill / "notes.md").write_text("personal")
    (skill / "notes-link").symlink_to(tmp_path / "user-file")
    # A template file copied outside the last manifest is also managed.
    (source / "extra.md").write_text("default")
    shutil.copyfile(source / "extra.md", skill / "extra.md")
    run(env, install, "--harnesses", "codex", "--prune-unselected-harnesses")
    assert not (skill / "scripts").exists()
    assert not (skill / "SKILL.md").exists()
    assert not (skill / "extra.md").exists()
    assert not (skill / "references/default.md").exists()
    assert (skill / "references/edited.md").read_text() == "my edits"
    assert (skill / "notes.md").read_text() == "personal"
    assert (skill / "notes-link").is_symlink()


def test_prune_protects_shared_active_skill_roots(tmp_path):
    env = _env(tmp_path, {"CODEX_HOME": str(tmp_path / ".claude")})
    run(env, INSTALL, "--harnesses", "claude", "--prune-unselected-harnesses")
    skill = tmp_path / ".claude/skills/voice-refresh/SKILL.md"
    assert skill.read_bytes() == (REPO / "skills/voice-refresh/SKILL.md").read_bytes()


def test_clean_capabilities_does_not_acquire_lock(tmp_path):
    env = _env(tmp_path, {"WB_CLEAN_LOCK_FD": "invalid"})
    output = run(env, REPO / "bin/wb-clean", "--capabilities")
    assert output == "lock-fd=1 skip-user-caches=1 disjoint-user-caches=1\n"
    assert not (tmp_path / SHARE / "state/wb-clean").exists()


def test_clean_opt_ins_are_independent(tmp_path):
    env = _env(tmp_path, {"WB_CLEAN_TMP_DIR": str(tmp_path / "logs")})
    local = tmp_path / ".local/bin"
    (tmp_path / ".cache/uv").mkdir(parents=True)
    log = tmp_path / "uv.log"
    _stub(local / "uv", f'#!/bin/sh\necho "$@" >> "{log}"\n')
    old = local / "agy.1600000000.old"
    rollback = local / "agy.1700000000.old"
    for path in (local / "agy", old, rollback):
        _stub(path, "#!/bin/sh\nexit 0\n")
    clean = REPO / "bin/wb-clean"
    run(env, clean)
    assert not log.exists() and old.exists()
    run(
        dict(env, WB_CLEAN_SKIP_USER_CACHES="1"),
        clean,
        "--prune-user-caches",
        "--prune-cli-backups",
    )
    assert not log.exists() and old.exists()
    run(env, clean, "--prune-user-caches")
    assert log.read_text().splitlines() == ["cache prune"] and old.exists()
    run(env, clean, "--prune-cli-backups")
    assert log.read_text().splitlines() == ["cache prune"]
    assert not old.exists() and rollback.exists()


def test_upgrade_memory_prompt_only(tmp_path):
    env = _env(tmp_path)
    run(env, INSTALL, "--harnesses", "claude,codex,antigravity,gemini")
    paths = [
        (tmp_path / ".claude/settings.json", "UserPromptSubmit", "PreToolUse", "Bash"),
        (tmp_path / ".codex/hooks.json", "UserPromptSubmit", "PreToolUse", "Bash"),
        (tmp_path / ".gemini/settings.json", "BeforeAgent", "AfterTool", "run_shell_command"),
    ]
    for path, prompt, event, matcher in paths:
        doc = json.loads(path.read_text())
        handler = doc["hooks"][prompt][0]["hooks"][0]
        doc["hooks"][event].append({"matcher": matcher, "hooks": [handler]})
        path.write_text(json.dumps(doc))
    agy = tmp_path / ".gemini/config/hooks.json"
    doc = json.loads(agy.read_text())
    handler = doc["factorio-workbench-memory-prompt"]["PreInvocation"][0]
    doc["factorio-workbench-memory-shell"] = {
        "PreToolUse": [{"matcher": "run_command", "hooks": [handler]}]
    }
    agy.write_text(json.dumps(doc))
    check = subprocess.run([INSTALL, "check"], check=False, env=env, capture_output=True, text=True)
    assert check.returncode == 1
    for harness in ("codex", "claude", "antigravity", "gemini"):
        assert f"[FAIL] {harness}-memory" in check.stdout
    run(env, INSTALL)
    run(env, INSTALL, "check")
    for path, prompt, event, _ in paths:
        hooks = json.loads(path.read_text())["hooks"]
        assert "memory-inject.py" in str(hooks[prompt])
        assert "memory-inject.py" not in str(hooks[event])
    doc = json.loads(agy.read_text())
    assert "factorio-workbench-memory-shell" not in doc
    assert "memory-inject.py" in str(doc["factorio-workbench-memory-prompt"]["PreInvocation"])


def test_stop_only_nudges_writes_in_tail(tmp_path):
    env = _env(tmp_path)
    stop = REPO / "hooks/daily-log-stop.sh"
    transcript = tmp_path / "rollout.jsonl"
    event = {"session_id": "test", "transcript_path": str(transcript)}
    read = '{"type":"function_call","name":"exec_command","arguments":{"cmd":"ls"}}\n'
    write = '{"type":"custom_tool_call","name":"apply_patch"}\n'
    transcript.write_text(read * 25)
    assert run(env, stop, payload=event) == ""
    with transcript.open("wb") as stream:
        stream.write(write.encode())
        stream.seek(200 * 1024 * 1024)
        stream.write(b"\n")
    assert run(env, stop, payload=event) == ""
    with transcript.open("a") as stream:
        stream.write(write)
    for key in ("ORCA_DISPATCH_ID", "ORCA_TASK_ID"):
        assert run({**env, key: "worker"}, stop, payload=event) == ""
    notice = json.loads(run(env, stop, payload=event))
    assert "vault-log" in notice["systemMessage"] and "decision" not in notice
    for extra in ({"hook_event_name": "AfterAgent"}, {"hookEventName": "Stop"}):
        harness_event = dict(event, **extra, session_id=next(iter(extra)))
        assert "block" not in run(env, stop, payload=harness_event)


def test_stop_keeps_record_on_exact_tail_boundary(tmp_path):
    transcript = tmp_path / "rollout.jsonl"
    record = b'{"type":"custom_tool_call","name":"apply_patch"}\n'
    transcript.write_bytes(b"{}\n" + record.ljust(512 * 1024, b" "))
    event = {"session_id": "boundary", "transcript_path": str(transcript)}
    output = run(_env(tmp_path), REPO / "hooks/daily-log-stop.sh", payload=event)
    assert "vault-log" in json.loads(output)["systemMessage"]


def test_gate_requires_review_for_possible_pr_only(tmp_path):
    env = _env(tmp_path)
    gate = REPO / "hooks/review-gate.sh"

    def check(command):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}}
        return run(env, gate, payload=payload)

    assert check('gh issue create --title "bug"') == ""
    assert check('gh -R "$REPO" issue create --title bug') == ""
    assert check('gh --repo="$REPO" issue create --title bug') == ""
    for cmd in (
        'gh -R "$REPO" pr create',
        'gh -R "$REPO" "$TOPIC" create',
        'gh -R "$REPO" pr "$ACTION"',
        "gh -R $REPO issue create",
        'gh -R "$@" issue create',
        "gh pr create",
        "gh $topic create",
        "gh pr $act",
        "env gh pr create",
        "bash -c 'gh pr create'",
        "gh issue create && gh pr create",
    ):
        assert "deny" in check(cmd), cmd


def test_skill_frontmatter():
    for path in (REPO / "skills").glob("*/SKILL.md"):
        frontmatter = path.read_text().split("---", 2)[1]
        assert yaml.safe_load(frontmatter)["description"], path
