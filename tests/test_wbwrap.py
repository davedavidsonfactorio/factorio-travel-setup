"""Integration checks with real Git, isolated vault and shell hook processes."""

import json
import statistics
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from _wb_test_helpers import REPO, _env


@pytest.fixture
def env(tmp_path):
    return _env(
        tmp_path,
        {
            "VAULT_DIR": str(tmp_path / "vault"),
            "FACTORIO_WB_STATE": str(tmp_path / "state"),
            "WB_HOOK_ADAPTER": "codex",
            "PATH": f"{tmp_path}/tools:/usr/bin:/bin",
        },
    )


def run(repo, env, *args, check=True):
    return subprocess.run(
        args,
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        check=check,
        timeout=15,
    )


@pytest.fixture
def repo(tmp_path, env):
    root = tmp_path / "demo repo"
    root.mkdir()
    run(root, env, "git", "init", "-qb", "main")
    run(root, env, "git", "config", "user.email", "test@example.invalid")
    run(root, env, "git", "config", "user.name", "Test")
    (root / "test_demo.py").write_text("def test_demo():\n    pass\n")
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    run(root, env, "git", "add", ".")
    run(root, env, "git", "commit", "-qm", "seed")
    return root


def wrap(repo, env, summary, *args):
    return json.loads(
        run(
            repo,
            env,
            REPO / "bin/wb-wrap",
            "Demo",
            "--summary",
            summary,
            "--json",
            *args,
        ).stdout
    )


def resume(repo, env, *args):
    return run(repo, env, REPO / "bin/wb-resume", *args).stdout


def test_parallel_packets_and_serialized_vault(repo, env, tmp_path):
    project = tmp_path / "vault/Projects/Demo.md"
    project.parent.mkdir(parents=True)
    prefix = "# Demo\n\n```\n## Next session (start here)\n```\n\n"
    suffix = "## Decisions\nKeep this.\n"
    project.write_text(prefix + "## Next session (start here)\n- prior\n\n" + suffix)

    def publish(name):
        return wrap(
            repo,
            env,
            name + " — finished " + "🧪" * 3000,
            "--accomplished",
            "é" * 7000,
            "--constraint",
            "keep green",
            "--rejected",
            "dead end",
            "--next",
            name + " — next",
            "--verify-cmd",
            "wb-test --slice",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, ["alpha", "beta"]))
    paths = [Path(result["path"]) for result in results]
    assert paths[0] != paths[1]
    folder = paths[0].parent
    assert (folder / "main-latest.md").read_bytes() == (folder / "latest.md").read_bytes()
    for name, path in zip(("alpha", "beta"), paths):
        packet = path.read_text()
        assert len(packet.encode()) <= 4096
        assert name in packet and "..." in packet and "keep green" in packet
        assert "Rejected Approaches (Do Not Repeat)" in packet
        assert "dead end" in packet and "wb-test --slice" in packet
        assert "STATUS: VERIFIED CLEAN" in resume(repo, env, "--file", path)
    assert (paths[0].parent / "main-latest.md").read_bytes() in {p.read_bytes() for p in paths}
    page = project.read_text()
    assert page.startswith(prefix) and page.endswith(suffix)
    assert page.count("## Next session (start here), dated ") == 1
    (log,) = (tmp_path / "vault/Log").glob("*.md")
    for text in (log.read_text(), page):
        assert "—" not in text
        for name in ("alpha", "beta"):
            assert text.count(name + " - finished") == 1
    assert "alpha - next" in page and "beta - next" in page


def test_linked_branch_publication_and_fallback(repo, tmp_path, env):
    main = wrap(repo, env, "primary", "--no-vault-log")
    latest = Path(main["path"]).parent / "latest.md"
    assert not (tmp_path / "vault/Log").exists()
    assert "primary" in latest.read_text()
    linked = tmp_path / "worker"
    run(repo, env, "git", "worktree", "add", "-qb", "feat/one", linked)
    assert "primary" in resume(linked, env)
    side = wrap(linked, env, "private")
    assert Path(side["path"]).parent == latest.parent
    assert "private" in resume(linked, env)
    assert "private" in resume(linked, env, "--file", tmp_path / "missing.md")
    result = json.loads(resume(linked, env, "--json"))
    assert result["status"] == "VERIFIED CLEAN" and not result["drift"]
    assert "primary" in latest.read_text()
    assert "private" in resume(repo, env, "--branch", "feat/one")
    assert "primary" in resume(linked, env, "--file", main["path"])
    wrap(linked, env, "promoted", "--publish-latest")
    assert "promoted" in latest.read_text()
    for branch in ("team-integration", "master"):
        run(linked, env, "git", "switch", "-qc", branch)
        wrap(linked, env, branch + " packet")
        assert branch + " packet" in latest.read_text()


def test_resume_drift_and_missing(repo, env):
    missing = run(repo, env, REPO / "bin/wb-resume", check=False)
    assert missing.returncode == 1 and "no handoff" in missing.stderr.lower()
    result = wrap(repo, env, "saved")
    assert "wb-resume --repo " in result["resume"]
    assert "STATUS: VERIFIED CLEAN" in resume(repo, env)
    (repo / "new.txt").touch()
    assert "DRIFT: working tree is dirty/has untracked files" in resume(repo, env)
    run(repo, env, "git", "add", ".")
    run(repo, env, "git", "commit", "-qm", "advanced")
    output = resume(repo, env)
    assert "STATUS: DRIFT DETECTED" in output
    assert "DRIFT: HEAD moved from" in output and "DRIFT: tree" in output


def test_receipt_revalidated(repo, env, tmp_path):
    env["WB_TEST_ALLOW_SYNTHETIC_RUNNERS"] = "1"
    tool = tmp_path / "tools/pytest"
    tool.parent.mkdir()
    tool.write_text(
        "#!/bin/sh\n# wb-test-synthetic-runner\n"
        "if [ \"$1\" = --version ]; then echo 'pytest 8'; else echo '1 passed in 0.01s'; fi\n"
    )
    tool.chmod(0o755)
    receipt = json.loads(
        run(
            repo,
            env,
            REPO / "bin/wb-test",
            "--full",
            "--json",
        ).stdout
    )["receipt"]
    assert receipt
    result = wrap(repo, env, "tested")
    assert result["receipt_tiers"] == ["full"]
    assert "STATUS: VERIFIED CLEAN" in resume(repo, env)
    warning = "DRIFT: recorded test receipt no longer valid for current tree/env"
    assert warning in resume(repo, dict(env, WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD="1"))
    Path(receipt).unlink()
    assert warning in resume(repo, env)


def test_refuse_symlink_and_invalid_topic(repo, env, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / "Handoffs").symlink_to(outside)
    for topic in ("Demo", "../outside"):
        if topic == "../outside":
            (vault / "Handoffs").unlink()
        result = run(repo, env, REPO / "bin/wb-wrap", topic, "--summary", "no", check=False)
        assert result.returncode == 1 and "Traceback" not in result.stderr
    assert not list(outside.iterdir())


def test_installed_clis(repo, env, tmp_path, clone_installed_home):
    home = clone_installed_home(tmp_path / "installed")
    installed = dict(env, HOME=str(home), PATH="/usr/bin:/bin")
    binaries = home / ".local/bin"
    output = run(repo, installed, binaries / "wb-wrap", "Demo", "--summary", "installed")
    assert "wb-resume --repo" in output.stdout
    assert "installed" in run(repo, installed, binaries / "wb-resume").stdout


def hook(env, sid="session-1", transcript=None, command="git status"):
    payload = {
        "session_id": sid,
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "transcript_path": str(transcript or ""),
    }
    if env.get("WB_HOOK_ADAPTER") == "antigravity":
        payload = {
            "conversationId": sid,
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
            "transcriptPath": str(transcript or ""),
        }
    return subprocess.run(
        ["/bin/dash", REPO / "hooks/helper-hint.sh"],
        env=env,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=3,
        check=True,
    ).stdout


def test_helper_hint_once_per_threshold(env):
    for count in range(1, 81):
        output = hook(env, command="cargo test" if count == 40 else "ls")
        if count in (40, 70):
            assert "wb-wrap" in output and str(count) in output
            assert "deny" not in output
            assert ("Helper hint" in output) == (count == 40)
        else:
            assert "wb-wrap" not in output


@pytest.mark.parametrize("adapter", ["codex", "antigravity"])
def test_active_tokens_and_rollout_fallback(env, tmp_path, adapter):
    env.update(WB_HOOK_ADAPTER=adapter, WB_STATE=str(tmp_path / "override"))
    transcript = tmp_path / "rollout.jsonl"

    def usage(tokens):
        return (
            json.dumps(
                {
                    "payload": {
                        "info": {
                            "total_token_usage": {"input_tokens": 200000},
                            "last_token_usage": {"input_tokens": tokens},
                        }
                    }
                }
            )
            + "\n"
        )

    def sample(sid):
        for _ in range(9):
            assert not hook(env, sid, transcript)
        return hook(env, sid, transcript)

    transcript.write_text(usage(135000))
    assert "wb-wrap" in sample("active")
    assert not sample("active")
    transcript.write_text(usage(135000) + usage(30000))
    assert not sample("low")
    with transcript.open("wb") as stream:
        stream.seek(25 * 1024 * 1024)
        stream.write(("\n" + usage(30000)).encode())
    assert not sample("native")
    with transcript.open("ab") as stream:
        stream.write(b"x" * 8192)
    assert "wb-wrap" in sample("fallback")
    assert not sample("fallback")


def test_helper_hint_untrusted_ids_and_headless(env, tmp_path):
    meter = tmp_path / "state/session-meter"
    meter.mkdir(parents=True)
    hook(env, "../escape")
    assert not (tmp_path / "state/escape.cnt").exists()
    sentinel = tmp_path / "sentinel"
    sentinel.write_text("unchanged")
    (meter / "unsafe.cnt").symlink_to(sentinel)
    hook(env, "unsafe")
    assert sentinel.read_text() == "unchanged"
    for flag in ("WB_HEADLESS", "WB_REVIEW_SANDBOX"):
        (meter / "safe.cnt").write_text("39\n")
        assert not hook(dict(env, **{flag: "1"}), "safe")


def test_hook_fast_path_with_counter(env, tmp_path):
    meter = tmp_path / "state/session-meter"
    meter.mkdir(parents=True)
    samples = []
    # Measure 50 counter updates across sessions before their periodic Python check.
    for index in range(50):
        start = time.perf_counter()
        assert not hook(env, f"bench-{index % 6}")
        samples.append((time.perf_counter() - start) * 1000)
    assert sum(int(p.read_text()) for p in meter.glob("*.cnt")) == 50
    median = statistics.median(samples)
    p95 = sorted(samples)[47]
    print(f"dash fast path p50 {median:.3f} ms, p95 {p95:.3f} ms")
    assert median <= 2.5 and p95 <= 5.0


def test_detached_dirty_snapshot_and_review(repo, env, tmp_path):
    run(repo, env, "git", "worktree", "add", "-qb", "merged", tmp_path / "linked")
    run(repo, env, "git", "switch", "--detach")
    (repo / "test_demo.py").write_text("pending\n")
    first = wrap(repo, env, "pending")
    assert first["branch"] == "detached" and not first["clean_at_wrap"]
    text = Path(first["path"]).read_text()
    assert "Linked worktrees merged into HEAD or main: 1" in text
    assert "WARNING: dirty" in text and "no current push authorization" in text
    run(repo, env, "git", "restore", "test_demo.py")
    assert "DRIFT: checkout was dirty at wrap" in resume(repo, env)
    run(
        repo,
        env,
        "python3",
        "-c",
        "import sys\nsys.path.insert(0, sys.argv[1])\nimport wbconf\n"
        "wbconf.write_code_review_marker(sys.argv[2], sys.argv[3], sys.argv[4], "
        "'', 'code', 'ok', True, False, 'example', 1)",
        REPO / "lib",
        first["git_common_dir"],
        first["tree_oid"],
        first["head_oid"],
    )
    second = wrap(repo, env, "reviewed")
    assert "cross-review: push authorized" in Path(second["path"]).read_text()


def test_helper_hint_compact_json_and_broken_state(env, tmp_path):
    meter = tmp_path / "state/session-meter"
    meter.mkdir(parents=True)
    transcript = tmp_path / "rollout"
    transcript.write_text('broken line\n{"context_tokens":120000}\n')
    counter = meter / "valid.cnt"
    counter.write_text("09\n")
    assert not hook(env, "valid")
    assert counter.read_text() == "1\n"
    counter.write_text("9\n")
    payload = json.dumps(
        {
            "session_id": "valid",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "transcript_path": str(transcript),
        },
        separators=(",", ":"),
    )
    result = subprocess.run(
        ["/bin/dash", REPO / "hooks/helper-hint.sh"],
        env=env,
        input=payload,
        capture_output=True,
        text=True,
        timeout=3,
        check=True,
    )
    assert "wb-wrap" in result.stdout and "deny" not in result.stdout
    null_payload = json.dumps(
        {
            "session_id": None,
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
        }
    )
    subprocess.run(
        ["/bin/dash", REPO / "hooks/helper-hint.sh"],
        env=env,
        input=null_payload,
        capture_output=True,
        text=True,
        timeout=3,
        check=True,
    )
    assert not (meter / "tool_name.cnt").exists() and not (meter / "Bash.cnt").exists()
    assert "Helper hint" in hook(dict(env, WB_STATE="/dev/null"), command="cargo test")
