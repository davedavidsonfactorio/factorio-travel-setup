"""Exercise wb-test with real Git indexes, worktrees and isolated runner doubles."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/wb-test"
REAL_CARGO = shutil.which("cargo")
REAL_NEXTEST = shutil.which("cargo-nextest")
REAL_RUSTUP_HOME = os.environ.get("RUSTUP_HOME") or str(Path.home() / ".rustup")
PYTEST = ["pytest", "-q"]
SMOKE = PYTEST + ["-k", "test_fast_"]
VERIFY = "--verify-receipt"
RELAXED_PERF = os.getenv("WB_CI_RELAXED_PERF") == "1"


def _clean_git_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(repo, *args):
    return subprocess.check_output(
        ["git", *args], cwd=repo, env=_clean_git_env(), text=True,
    ).strip()


def write(path, content=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def commit(repo, name="change"):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


def tool(repo, name, body):
    path = repo.parent / "tools" / name
    write(path, "#!/bin/sh\n# wb-test-synthetic-runner\nset -eu\n" + body + "\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from _wb_test_helpers import _env

    root = tmp_path / "project"
    root.mkdir()
    isolated = _env(
        tmp_path,
        {
            "FACTORIO_WB_STATE": str(tmp_path / "state"),
            "WB_MODE": "prototype",
            "WB_TEST_ALLOW_SYNTHETIC_RUNNERS": "1",
            "CARGO_HOME": str(tmp_path / "cargo-home"),
            "RUSTUP_HOME": str(tmp_path / "rustup-home"),
            "XDG_CONFIG_HOME": str(tmp_path / ".config"),
            "XDG_CACHE_HOME": str(tmp_path / ".cache"),
            "XDG_STATE_HOME": str(tmp_path / ".local/state"),
            "PATH": f"{tmp_path}/tools:/usr/bin:/bin",
        },
    )
    for key in list(os.environ):
        if key not in isolated:
            monkeypatch.delenv(key, raising=False)
    for key, val in isolated.items():
        monkeypatch.setenv(key, val)
    for py_var in (
        "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONNOUSERSITE",
        "PYTHONOPTIMIZE", "VIRTUAL_ENV", "RUSTC", "RUSTDOC", "RUSTC_WRAPPER",
        "RUSTC_WORKSPACE_WRAPPER", "RUSTFLAGS", "RUSTDOCFLAGS",
        "CARGO_ENCODED_RUSTFLAGS", "CARGO_ENCODED_RUSTDOCFLAGS",
        "CARGO_BUILD_TARGET", "CARGO_TARGET_DIR", "WB_NO_NEXTEST", "NEXTEST_PROFILE",
    ):
        monkeypatch.delenv(py_var, raising=False)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    write(root / ".gitignore", "__pycache__/\n.pytest_cache/\n")
    write(root / "tests/test_alpha.py", "def test_fast_example():\n    pass\n")
    write(root / "tests/test_beta.py", "def test_other():\n    pass\n")
    write(root / "bin/alpha")
    commit(root, "initial")
    git(root, "switch", "-qc", "feat-x")
    tool(root, "pytest", """
if [ "${1:-}" = --version ]; then
    echo queried >> "$HOME/versions"
    echo 'pytest 8'
    exit 0
fi
echo "$*" >> "$HOME/runs"
if [ -f "$HOME/action" ]; then . "$HOME/action"; fi
echo '1 passed in 0.01s'
""")
    return root


def run(repo, *args, code=0):
    result = subprocess.run(
        [CLI, "--json", "--repo", repo, *args],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def plan(repo, *args):
    return run(repo, "--dry-run", *args)


def receipts(repo):
    state = repo.parent / "state/test-receipts"
    return sorted(state.glob("*/*/*.json"))


def test_published_feature_and_all_diff_sources(repo):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    git(repo, "remote", "add", "origin", ".")
    write(repo / "bin/alpha", "changed")
    head = commit(repo)
    git(repo, "update-ref", "refs/remotes/origin/feat-x", head)
    git(repo, "branch", "--set-upstream-to", "origin/feat-x")
    assert git(repo, "rev-parse", "@{upstream}") == head
    assert plan(repo, "--slice")["commands_run"] == [PYTEST + ["tests/test_alpha.py"]]
    git(repo, "mv", "tests/test_beta.py", "tests/test_new name.py")
    (repo / "tests/test_alpha.py").unlink()
    write(repo / "untracked\nname")
    report = plan(repo, "--slice")
    assert report["base_oid"] == base
    assert report["covered_diff_paths"] == sorted([
        "bin/alpha", "tests/test_alpha.py", "tests/test_beta.py",
        "tests/test_new name.py", "untracked\nname",
    ])
    assert report["escalated_to_full"]
    run(repo, "--base", "missing", code=2)


@pytest.mark.parametrize("extra", [
    "unknown", "install.py", "lib/wbconf.py", "tests/conftest.py",
    "skills/example/SKILL.md", "hooks/unknown.py", "bin/unknown",
])
def test_one_uncovered_path_forces_full(repo, extra):
    write(repo / "lib/alpha.py")
    write(repo / extra)
    assert plan(repo, "--slice")["commands_run"] == [PYTEST]
    fast = plan(repo, "--fast")["commands_run"]
    assert SMOKE in fast
    assert PYTEST + ["tests/test_alpha.py"] in fast


def test_zero_diff_mode_docs_and_no_integration_base(repo, monkeypatch):
    assert plan(repo)["commands_run"] == [SMOKE]
    assert run(repo, "--slice")["tier"] == "full"
    assert (repo.parent / "runs").read_text() == "-q\n"
    monkeypatch.setenv("WB_MODE", "release")
    assert plan(repo)["tier"] == "full"
    write(repo / "docs/example.md")
    assert plan(repo, "--slice")["commands_run"] == [SMOKE]
    assert plan(repo, "--fast")["commands_run"][0][:2] == ["git", "diff"]
    git(repo, "branch", "-D", "main")
    report = plan(repo, "--slice")
    assert report["base_oid"] == ""
    assert report["escalated_to_full"]
    (repo / "tests/test_alpha.py").unlink()
    assert plan(repo, "--fast")["commands_run"] == [PYTEST]


@pytest.mark.parametrize("dirty", ["bin/alpha", "untracked"])
def test_dirty_before_and_after(repo, dirty):
    write(repo / dirty, "dirty")
    assert not run(repo, "--full")["receipt"]
    assert not receipts(repo)
    commit(repo)
    run(repo, "--full")
    write(repo / dirty, "dirty again")
    run(repo, VERIFY, code=1)
    commit(repo)
    write(repo.parent / "action", "touch leaked\n")
    assert not run(repo, "--full", code=1)["receipt"]
    assert len(receipts(repo)) == 1


@pytest.mark.parametrize("same_tree", [True, False])
def test_concurrent_switch_between_clean_commits(repo, same_tree):
    if same_tree:
        target_commit = git(repo, "commit", "--allow-empty", "-qm", "identical") or git(repo, "rev-parse", "HEAD")
    else:
        write(repo / "bin/alpha", "change")
        target_commit = commit(repo)
    assert run(repo, "--full")["receipt"]
    run(repo, VERIFY)
    write(repo.parent / "action", "git switch -q main\n")
    assert not run(repo, "--full", code=1)["receipt"]
    assert not git(repo, "status", "--porcelain")
    assert not receipts(repo)
    git(repo, "switch", "-q", "feat-x")
    assert git(repo, "rev-parse", "HEAD") == target_commit
    run(repo, VERIFY, code=1)


def test_tier_isolation_and_tool_cache(repo):
    write(repo / "bin/alpha", "change")
    commit(repo)
    for tier in ("--fast", "--static"):
        run(repo, tier)
    assert not receipts(repo)
    narrow = Path(run(repo, "--slice")["receipt"])
    assert narrow.name.startswith("slice-")
    run(repo, VERIFY, "--min-tier", "full", code=1)
    full = Path(run(repo, "--full")["receipt"])
    saved = full.read_bytes()
    run(repo, "--slice")
    assert full.read_bytes() == saved
    assert len(receipts(repo)) == 2
    run(repo, VERIFY, "--min-tier", "full")
    assert (repo.parent / "versions").read_text().splitlines() == ["queried"]
    binary = repo.parent / "tools/pytest"
    stamp = binary.stat().st_mtime_ns + 1_000_000_000
    os.utime(binary, ns=(stamp, stamp))
    run(repo, VERIFY, code=1)
    assert len((repo.parent / "versions").read_text().splitlines()) == 2


def test_wider_base_and_clean_fast_forward_reuse(repo):
    pre_merge = git(repo, "rev-parse", "main")
    coordinator = repo.parent / "coordinator"
    git(repo, "worktree", "add", "-q", str(coordinator), "main")
    write(repo / "tests/test_beta.py", "# changed")
    partial = commit(repo)
    write(repo / "bin/alpha", "changed")
    commit(repo)
    run(repo, "--slice", "--base", partial)
    run(repo, VERIFY, "--base", "main", code=1)
    run(repo, VERIFY, "--base", partial)
    git(coordinator, "merge", "--ff-only", "feat-x")
    run(coordinator, VERIFY, "--min-tier", "slice", code=1)
    run(coordinator, VERIFY, "--base", pre_merge, code=1)
    run(repo, "--slice", "--base", pre_merge)
    run(coordinator, VERIFY, "--base", pre_merge)
    run(coordinator, VERIFY, "--base", partial)
    git(repo, "update-ref", "refs/remotes/origin/main", pre_merge)
    run(coordinator, VERIFY, "--min-tier", "slice")
    run(coordinator, VERIFY, "--min-tier", "slice")
    assert (repo.parent / "versions").read_text().splitlines() == ["queried"]
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    run(coordinator, VERIFY, code=1)
    run(repo, "--full")
    run(repo, VERIFY, "--base", "HEAD~2")
    run(coordinator, VERIFY)


def test_no_tests_or_filtered_run_does_not_certify(repo):
    run(repo, "--full", "--", "-k", "alpha")
    assert not receipts(repo)
    tool(repo, "pytest", "echo '1 skipped in 0.02s'")
    run(repo, "--full", code=1)
    tool(repo, "pytest", 'if [ "$1" = --version ]; then echo pytest; exit 0; fi\nexit 5')
    run(repo, "--full", code=5)
    assert not receipts(repo)


def test_cargo_reverse_dependencies_shared_config_and_flags(repo, monkeypatch):
    (repo / "tests").rename(repo.parent / "old-tests")
    write(repo / "Cargo.toml")
    packages = []
    for name, dependency in [
        ("base", None), ("app", "base"), ("ui", "app"), ("other", None),
    ]:
        manifest = repo / name / "Cargo.toml"
        write(manifest)
        deps = [{"name": dependency, "path": str(repo / dependency)}] if dependency else []
        packages.append({
            "name": name, "id": name, "manifest_path": str(manifest),
            "dependencies": deps,
            "targets": [{"kind": ["bin" if name == "other" else "lib"]}],
        })
    metadata = {"packages": packages, "workspace_members": [p["id"] for p in packages]}
    tool(repo, "cargo", f"echo '{json.dumps(metadata)}'")
    tool(repo, "rustc", "echo 'rustc 1'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed; 0 failed'")
    git(repo, "branch", "-f", "main", commit(repo))
    write(repo / "base/src/lib.rs")
    commit(repo)
    assert plan(repo, "--static")["commands_run"] == [["cargo", "check", "--all-targets", "-p", "base"]]
    cargo = ["wb-run", "cargo-test"]
    assert plan(repo)["commands_run"] == [cargo + ["--fast", "-p", "base"]]
    assert run(repo, "--slice")["commands_run"] == [
        cargo + ["-p", name] for name in ("app", "base", "ui")
    ]
    run(repo, VERIFY)
    monkeypatch.setenv("RUSTFLAGS", "-C opt-level=3")
    run(repo, VERIFY, code=1)
    write(repo / "other/src/lib.rs")
    assert plan(repo)["commands_run"] == [
        cargo + ["--fast", "-p", "base"],
        cargo + ["--fast", "-p", "other"],
    ]
    tool(repo, "wb-run", """
echo "wb-run $*" >> "$HOME/wbrun_calls"
case "$*" in
    *"-p other"*)
        if [ "${BIN_STATUS:-0}" != 0 ]; then exit "$BIN_STATUS"; fi
        echo "test totals: ${RUN_COUNT:-0} passed; 0 failed"
        ;;
    *)
        echo "test totals: 0 passed; 0 failed"
        ;;
esac
""")
    run(repo, "--fast", code=1)
    monkeypatch.setenv("RUN_COUNT", "2")
    monkeypatch.setenv("BIN_STATUS", "101")
    run(repo, "--fast", code=101)
    monkeypatch.setenv("BIN_STATUS", "0")
    run(repo, "--fast")
    monkeypatch.setenv("RUN_COUNT", "0")
    run(repo, "--fast", code=1)
    write(repo / "Cargo.toml", "# shared")
    assert plan(repo, "--slice")["commands_run"] == [
        cargo + ["--workspace"],
        *[cargo + ["-p", name] for name in ("app", "base", "other", "ui")],
    ]
    assert plan(repo, "--static")["commands_run"] == [["cargo", "check", "--all-targets", "--workspace"]]


def test_lab_scenario_and_mixed_python_layout(repo):
    write(repo / "src/factorio_agent_lab/__init__.py")
    write(repo / "sandbox/scenarios/demo/control.lua")
    base = commit(repo)
    git(repo, "branch", "-f", "main", base)
    write(repo / "sandbox/scenarios/demo/control.lua", "-- changed")
    commit(repo)
    check = ["factorio-run", "lua-check", str(repo)]
    assert plan(repo)["commands_run"] == [
        check, ["lab", "lint", "--changed-since", base],
    ]
    tool(repo, "factorio", "echo 'Version 2.1'")
    tool(repo, "factorio-run", "exit 0")
    tool(repo, "lab", 'test "$FACTORIO_AGENT_LAB_DIR" = "$PWD"\necho "PASS demo: 2 passed"')
    assert run(repo, "--slice")["commands_run"] == [
        ["lab", "test", "demo", "--no-bench"],
    ]
    run(repo, VERIFY)
    write(repo / "sandbox/scenarios/other/control.lua")
    tool(repo, "lab", "echo 'PASS other: 1 passed'\necho 'PASS demo: 2 passed'")
    assert run(repo, "--slice")["commands_run"] == [
        ["lab", "test", "demo", "other", "--no-bench"],
    ]
    (repo / "sandbox/scenarios/demo/control.lua").unlink()
    assert plan(repo, "--slice")["tier"] == "full"
    git(repo, "restore", "sandbox/scenarios/demo/control.lua")
    tool(repo, "lab", "echo 'test: no scenarios to test'")
    run(repo, "--slice", code=1)
    write(repo / "workbench/helper.py")
    assert ["lab", "test", "--all"] in plan(repo, "--slice")["commands_run"]


def test_standalone_mod(repo):
    (repo / "tests").rename(repo.parent / "old-tests")
    write(repo / "info.json", '{"name": "demo-mod", "factorio_version": "2.1"}')
    git(repo, "branch", "-f", "main", commit(repo))
    write(repo / "control.lua", "-- clean\n")
    commit(repo, "add control.lua")
    checks = [["factorio-run", op, str(repo)] for op in ("lua-check", "test-load")]
    assert plan(repo, "--fast")["commands_run"] == checks[:1]
    assert plan(repo, "--slice")["commands_run"] == checks
    # F9: silent no-op wrapper fails closed on both lua-check and test-load
    tool(repo, "factorio", "echo 'Version 2.1'")
    tool(repo, "factorio-run", "exit 0")
    run(repo, "--slice", code=1)
    assert not receipts(repo)
    tool(
        repo, "factorio-run",
        'if [ "$1" = "lua-check" ]; then echo "RESULT: lua-check files=1 errors=0 warnings=0 elapsed=0.01s"; exit 0; fi\n'
        'echo "Loading mod other-mod 0.1.0"\necho "RESULT: factorio exit=0 elapsed=0.1s"',
    )
    run(repo, "--slice", code=1)
    assert not receipts(repo)
    tool(
        repo, "factorio-run",
        'if [ "$1" = "lua-check" ]; then echo "RESULT: lua-check files=1 errors=0 warnings=0 elapsed=0.01s"; exit 0; fi\n'
        'echo "Loading mod demo-mod 0.1.0"\necho "RESULT: factorio exit=0 elapsed=0.1s"',
    )
    assert run(repo, "--slice")["receipt"]
    write(repo / "data-updates.lua")
    assert plan(repo, "--slice")["escalated_to_full"]


def test_fast_skill_frontmatter():
    try:
        import yaml
    except ImportError:
        yaml = None
    for skill in (ROOT / "skills").glob("*/SKILL.md"):
        prefix, header, _ = skill.read_text().split("---", 2)
        assert not prefix.strip(), skill
        for line in header.splitlines():
            if re.match(r"^(name|description): ", line):
                value = line.split(": ", 1)[1]
                if ": " in value:
                    assert value.startswith(("'", '"')), skill
        if yaml:
            fields = yaml.safe_load(header)
            assert fields["name"] and fields["description"], skill


def test_unborn_repository_and_bad_base(repo):
    git(repo, "switch", "--orphan", "new")
    git(repo, "branch", "-D", "main")
    write(repo / "tests/test_first.py", "def test_first():\n    pass\n")
    report = run(repo, "--slice")
    assert report["tier"] == "full"
    assert not report["receipt"]
    run(repo, VERIFY, "--base", "no-such-ref", code=2)


def test_ignored_environment_file_invalidates_clean_receipt(repo):
    write(repo / ".gitignore", "pyproject.toml\n")
    commit(repo)
    config = repo / "pyproject.toml"
    write(config, "# original")
    run(repo, "--full")
    run(repo, VERIFY)
    write(config, "# different")
    assert not git(repo, "status", "--porcelain")
    run(repo, VERIFY, code=1)


def test_filtered_extra_and_bad_tiers(repo):
    report = plan(repo, "--fast", "--", "-x", "--tb=short")
    assert report["commands_run"] == [SMOKE + ["-x", "--tb=short"]]
    result = subprocess.run([CLI, "--fast", "--slice"], capture_output=True)
    assert result.returncode == 2


def test_copies_and_deletions(repo):
    source = repo / "tests/test_alpha.py"
    write(repo / "tests/test_copy.py", source.read_text())
    commit(repo)
    assert plan(repo, "--slice")["covered_diff_paths"] == [
        "tests/test_alpha.py", "tests/test_copy.py",
    ]
    source.unlink()
    assert plan(repo, "--slice")["tier"] == "full"


def test_narrower_receipt_base_rejected_even_for_identical_path_sets(repo):
    write(repo / "bin/alpha", "first")
    partial = commit(repo)
    write(repo / "bin/alpha", "second")
    commit(repo)
    run(repo, "--slice", "--base", partial)
    run(repo, VERIFY, "--base", "main", code=1)


@pytest.mark.parametrize("action", ["git switch -q main", "touch leaked"])
def test_verify_rechecks_snapshot_after_fingerprinting(repo, action):
    write(repo / "bin/alpha", "changed")
    commit(repo)
    tool(repo, "pytest", """
if [ "$1" = --version ]; then
    if [ -f "$HOME/action" ]; then . "$HOME/action"; fi
    echo 'pytest 8'
else
    echo '1 passed in 0.1s'
fi
""")
    run(repo, "--full")
    write(repo.parent / "action", action)
    (repo.parent / "state/test-receipts/tool-fp-cache.json").unlink()
    report = run(repo, VERIFY, code=1)
    assert "changed" in report["error"]


def test_wrapper_and_active_rustup_compiler(repo, monkeypatch):
    write(repo / "Cargo.toml")
    commit(repo)
    tool(repo, "cargo", "echo cargo")
    wrapper = tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    rustup = tool(repo, "rustup", """
test "$1" = which
test "$2" = rustc
echo query >> "$HOME/queries"
echo "$HOME/tools/compiler-$RUSTUP_TOOLCHAIN"
""")
    (rustup.parent / "rustc").symlink_to(rustup)
    tool(repo, "compiler-stable", "echo rustc")
    tool(repo, "compiler-nightly", "echo rustc")
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", "stable")
    run(repo, "--full")
    run(repo, VERIFY)
    assert (repo.parent / "queries").read_text().splitlines() == ["query"]
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", "nightly")
    run(repo, VERIFY, code=1)
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", "stable")
    wrapper.write_text(wrapper.read_text() + "# replacement\n")
    run(repo, VERIFY, code=1)
    run(repo, "--full")
    tool(repo, "compiler-stable", "echo rustc-upgraded")
    run(repo, VERIFY, code=1)


def test_missing_factorio_runtime_and_replaced_runner(repo):
    write(repo / "info.json", '{"name": "demo-mod", "factorio_version": "2.1"}')
    commit(repo)
    ok_factorio_run = (
        'if [ "$1" = "lua-check" ]; then echo "RESULT: lua-check files=1 errors=0 warnings=0 elapsed=0.01s"; exit 0; fi\n'
        'echo "Loading mod demo-mod 0.1.0"\necho "RESULT: factorio exit=0 elapsed=0.1s"'
    )
    tool(repo, "factorio-run", ok_factorio_run)
    run(repo, "--full", code=1)
    assert not receipts(repo)
    binary = tool(repo, "factorio", "echo 'Version 2.1'")
    run(repo, "--full")
    run(repo, VERIFY)
    tool(repo, "factorio-run", ok_factorio_run + "\n# replaced")
    run(repo, VERIFY, code=1)
    run(repo, "--full")
    binary.unlink()
    run(repo, VERIFY, code=1)


def test_exact_module_name_and_docs_extensions(repo):
    write(repo / "tests/test_runner.py", "def test_runner():\n    pass\n")
    write(repo / "lib/run.py")
    assert plan(repo, "--slice")["tier"] == "full"
    write(repo / "tests/test_run.py")
    assert plan(repo, "--slice")["tier"] == "slice"
    for name in (
        "README.md", "LICENSE", "CONTRIBUTING.txt", "NOTICE", "CHANGELOG.rst",
        "docs/intro.adoc", "docs/nested/first.rst",
    ):
        write(repo / name)
    assert plan(repo, "--slice")["tier"] == "slice"
    for name in (
        "docs/generate.py", "docs/example.rs", "docs/guide.txt", "assets/levels.txt",
        "tests/fixtures/input.txt", "crates/code.md", "other.rst", "README.py",
    ):
        path = repo / name
        write(path)
        assert plan(repo, "--slice")["tier"] == "full"
        path.unlink()


def test_full_parallel_file_counts_filters_and_failures(repo, monkeypatch):
    for name in ("gamma", "delta", "omega"):
        write(repo / f"tests/test_{name}.py", "def test_safe():\n    pass\n")
    write(repo / "tests/test_compat.py", "def _helper():\n    pass\n")
    commit(repo)
    assert plan(repo, "--full")["commands_run"] == [PYTEST]
    monkeypatch.setenv("WB_TEST_PYTEST_JOBS", "3")
    assert len(plan(repo, "--full")["commands_run"]) == 5
    assert plan(repo, "--full", "--jobs", "1")["commands_run"] == [PYTEST]
    assert plan(repo, "--full", "--", "-k", "alpha")["commands_run"] == [
        PYTEST + ["-k", "alpha"]
    ]
    tool(repo, "pytest", """
if [ "$1" = --version ]; then
    echo 'pytest 8'
    exit 0
fi
echo "$*" >> "$HOME/workers"
case "$*" in
    *alpha*) exit 7 ;;
esac
echo '1 passed in 0.1s'
""")
    run(repo, "--full", "--jobs", "2", code=7)
    assert not receipts(repo)
    tool(repo, "pytest", """
if [ "$1" = --version ]; then
    echo 'pytest 8'
    exit 0
fi
echo '2 passed, 1 skipped in 0.01s'
""")
    report = run(repo, "--full", "--jobs", "2")
    commands = report["commands_run"]
    assert len(commands) == 5
    assert {f for cmd in commands for f in cmd[2:]} == {
        str(path.relative_to(repo)) for path in (repo / "tests").glob("test_*.py")
    }
    assert report["executed_count"] == 10
    assert json.loads(Path(report["receipt"]).read_text())["executed_count"] == 10
    run(repo, VERIFY, "--min-tier", "full")
    assert report["pytest_sharded"]
    monkeypatch.delenv("WB_TEST_PYTEST_JOBS")
    run(repo, VERIFY, code=1)
    serial = run(repo, "--full")
    assert not serial["pytest_sharded"]
    assert serial["env_fingerprint"] != report["env_fingerprint"]
    assert len(receipts(repo)) == 2
    run(repo, VERIFY)
    run(repo, VERIFY, "--jobs", "2")


def test_full_rejects_pytest_ini_hiding_failure(repo):
    (repo.parent / "tools/pytest").unlink()
    write(repo / "pytest.ini", "[pytest]\naddopts = -k test_fast_\n")
    write(repo / "tests/test_beta.py", "def test_slow():\n    assert False\n")
    commit(repo)
    smoke = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"], cwd=repo,
        capture_output=True, text=True, check=True,
    )
    assert "1 passed, 1 deselected" in smoke.stdout
    report = run(repo, "--full", code=1)
    assert "addopts" in report["error"]
    assert not receipts(repo)


@pytest.mark.parametrize(("name", "text"), [
    ("setup.cfg", "[tool:pytest]\naddopts =\n  -m selected\n"),
    ("tox.ini", "[pytest]\naddopts = --lf\n"),
    ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = ["-q", "--stepwise"]\n'),
    ("pyproject.toml", '[tool.pytest]\naddopts = "--collect-only"\n'),
    ("pytest.ini", "[pytest]\naddopts = --last-failed\n"),
    ("pytest.ini", "[pytest]\naddopts = --ff\n"),
    ("pytest.ini", "[pytest]\naddopts = --sw\n"),
])
def test_configured_selection_blocks_escalated_full(repo, name, text):
    write(repo / name, text)
    commit(repo)
    assert "addopts" in run(repo, "--slice", code=1)["error"]
    assert not receipts(repo)


@pytest.mark.parametrize("jobs", ["1", "2"])
def test_full_rejects_summary_deselection(repo, jobs):
    for name in ("gamma", "delta"):
        write(repo / f"tests/test_{name}.py", "def test_extra():\n    pass\n")
    commit(repo)
    tool(repo, "pytest", """
if [ "$1" = --version ]; then
    echo pytest
else
    echo '2 passed, 1 deselected in 0.1s'
fi
""")
    run(repo, "--fast")
    assert "deselected" in run(repo, "--full", "--jobs", jobs, code=1)["error"]
    assert not receipts(repo)


@pytest.mark.parametrize(("marker", "replacement"), [
    ("info.json", None), ("info.json", "bad JSON"), ("info.json", "{}"),
    ("Cargo.toml", None), ("Cargo.toml", "[invalid"),
    ("sandbox/scenarios", None), ("src/factorio_agent_lab", None), ("tests", None),
])
def test_stack_loss_cannot_certify_remaining_stack(repo, marker, replacement):
    write(repo / "pytest.ini", "[pytest]\n")
    if marker == "info.json":
        write(repo / marker, '{"factorio_version":"2.1"}')
    elif marker == "Cargo.toml":
        write(repo / marker, "[workspace]\n")
    elif marker != "tests":
        write(repo / "src/factorio_agent_lab/__init__.py")
        write(repo / "sandbox/scenarios/example/control.lua")
    git(repo, "branch", "-f", "main", commit(repo))
    if replacement is None:
        git(repo, "rm", "-qr", marker)
    else:
        write(repo / marker, replacement)
    commit(repo)
    report = run(repo, "--full", code=1)
    assert marker in report["error"]
    assert not receipts(repo)
    run(repo, "--slice", "--dry-run", code=1)
    run(repo, VERIFY, code=1)


def test_partial_lab_passes_cannot_cover_two_scenarios(repo):
    write(repo / "src/factorio_agent_lab/__init__.py")
    for name in ("demo", "demo-extra"):
        write(repo / f"sandbox/scenarios/{name}/control.lua")
    git(repo, "branch", "-f", "main", commit(repo))
    for name in ("demo", "demo-extra"):
        write(repo / f"sandbox/scenarios/{name}/control.lua", f"-- {name}")
    commit(repo)
    tool(repo, "factorio", "echo Factorio")
    tool(repo, "factorio-run", "exit 0")
    tool(repo, "lab", "echo 'PASS demo-extra: 1 passed'\necho 'PASS demo-extra: 1 passed'")
    assert "demo" in run(repo, "--slice", code=1)["error"]
    assert not receipts(repo)


@pytest.mark.parametrize("variable", ["RUSTC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"])
def test_rust_override_identity_and_missing_executable(repo, monkeypatch, variable):
    write(repo / "Cargo.toml", "[workspace]\n")
    commit(repo)
    tool(repo, "cargo", "echo cargo")
    tool(repo, "rustc", "echo rustc")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    override = tool(repo, "override", "echo original")
    monkeypatch.setenv(variable, "override" if variable == "RUSTC" else str(override))
    run(repo, "--full")
    run(repo, VERIFY)
    tool(repo, "override", "echo replacement")
    run(repo, VERIFY, code=1)
    override.unlink()
    assert variable in run(repo, "--full", code=1)["error"]


@pytest.mark.parametrize("tier", ["--fast", "--static"])
def test_untracked_doc_whitespace(repo, tier):
    write(repo / "docs/guide.md", "good\ntrailing spaces  \n")
    assert "docs/guide.md" in run(repo, tier, code=1)["error"]
    write(repo / "docs/guide.md", "clean\n")
    run(repo, tier)


def test_round1_codex_f1_to_f12_regressions(repo, tmp_path, monkeypatch):
    # F4: inherited GIT_DIR / GIT_WORK_TREE cannot redirect git() helper to a sentinel repo.
    sentinel = tmp_path / "sentinel"
    sentinel.mkdir()
    git(sentinel, "init", "-q", "-b", "main")
    git(sentinel, "config", "user.name", "S")
    git(sentinel, "config", "user.email", "s@example.invalid")
    write(sentinel / "keep.txt", "untouched\n")
    sentinel_head = commit(sentinel, "sentinel")
    monkeypatch.setenv("GIT_DIR", str(sentinel / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sentinel))
    assert plan(repo, "--slice")["head_oid"] == git(repo, "rev-parse", "HEAD")
    assert git(repo, "rev-parse", "--show-toplevel") == str(repo.resolve())
    assert git(sentinel, "rev-parse", "HEAD") == sentinel_head
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")

    # F1 + F7: targeted --slice rejects addopts (-k or positional test selector) and deselection.
    write(repo / "pytest.ini", "[pytest]\naddopts = tests/test_alpha.py\n")
    write(repo / "bin/alpha", "v2\n")
    commit(repo, "positional addopts")
    assert "addopts" in run(repo, "--slice", code=1)["error"]
    assert "addopts" in run(repo, "--full", code=1)["error"]
    assert not receipts(repo)
    (repo / "pytest.ini").unlink()
    commit(repo, "drop pytest.ini")

    # F9: tag named 'main' or branch named 'origin/main' does not shadow refs/remotes/origin/main.
    real_base = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", real_base)
    write(repo / "bin/alpha", "v3\n")
    tip = commit(repo, "v3")
    git(repo, "tag", "origin/main", tip)
    assert plan(repo, "--slice")["base_oid"] == real_base
    git(repo, "tag", "-d", "origin/main")

    # F6 + F10: WB_CI_RELAXED_PERF changes fingerprint, and a failed rerun (both exit!=0 and ValueError 0-tests) with IDENTICAL pytest executable invalidates prior green receipt.
    ok_res = run(repo, "--slice")
    assert ok_res["receipt"]
    assert Path(ok_res["receipt"]).is_file()
    run(repo, VERIFY, "--min-tier", "slice")
    monkeypatch.setenv("WB_CI_RELAXED_PERF", "1")
    run(repo, VERIFY, "--min-tier", "slice", code=1)
    monkeypatch.delenv("WB_CI_RELAXED_PERF")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k test_fast_")
    run(repo, VERIFY, "--min-tier", "slice", code=1)
    monkeypatch.delenv("PYTEST_ADDOPTS")
    write(repo.parent / "action", "exit 1\n")
    run(repo, "--slice", code=1)
    assert not Path(ok_res["receipt"]).exists()
    run(repo, VERIFY, "--min-tier", "slice", code=1)
    (repo.parent / "action").unlink()
    ok_res2 = run(repo, "--full")
    assert Path(ok_res2["receipt"]).is_file()
    write(repo.parent / "action", "echo '0 passed, 1 deselected in 0.01s'; exit 0\n")
    run(repo, "--full", code=1)
    assert not Path(ok_res2["receipt"]).exists()
    (repo.parent / "action").unlink()

    # F2 (assume-unchanged) + F12 (skip-worktree): incomplete/masked checkouts refuse to mint or verify receipts.
    assert run(repo, "--full")["receipt"]
    git(repo, "update-index", "--assume-unchanged", "tests/test_beta.py")
    write(repo / "tests/test_beta.py", "def test_other():\n    assert False\n")
    assert not run(repo, "--full")["receipt"]
    run(repo, VERIFY, code=1)
    git(repo, "update-index", "--no-assume-unchanged", "tests/test_beta.py")
    git(repo, "checkout", "--", "tests/test_beta.py")

    git(repo, "update-index", "--skip-worktree", "tests/test_beta.py")
    assert not run(repo, "--full")["receipt"]
    git(repo, "update-index", "--no-skip-worktree", "tests/test_beta.py")
    assert run(repo, "--full")["receipt"]
    git(repo, "update-index", "--skip-worktree", "tests/test_beta.py")
    run(repo, VERIFY, code=1)
    git(repo, "update-index", "--no-skip-worktree", "tests/test_beta.py")

    # F3 + F4: -o python_files=... / --override-ini=testpaths=... and pytest.toml addopts rejected; --verify-receipt --dry-run rejected.
    for cfg_name, cfg_body in (
        ("pytest.ini", "[pytest]\naddopts = -o python_files=test_alpha.py\n"),
        ("pytest.ini", "[pytest]\naddopts = --override-ini=testpaths=tests/unit\n"),
        ("pytest.toml", '[pytest]\naddopts = ["--ignore=tests/test_beta.py"]\n'),
    ):
        write(repo / cfg_name, cfg_body)
        commit(repo, f"bad {cfg_name}")
        assert run(repo, "--full", code=1)["error"]
        (repo / cfg_name).unlink()
        commit(repo, f"remove {cfg_name}")
    bad_cli = subprocess.run([CLI, "--verify-receipt", "--dry-run", "--repo", repo], capture_output=True, text=True)
    assert bad_cli.returncode == 2

    # F8: full lab test --all also requires every discovered scenario slug to PASS.
    write(repo / "src/factorio_agent_lab/__init__.py")
    for slug in ("demo", "second"):
        write(repo / f"sandbox/scenarios/{slug}/scenario.json", "{}")
        write(repo / f"sandbox/scenarios/{slug}/control.lua", "-- ok")
    git(repo, "branch", "-f", "main", commit(repo, "lab setup"))
    tool(repo, "factorio", "echo Factorio")
    tool(repo, "factorio-run", "exit 0")
    tool(repo, "lab", "echo 'PASS demo: 1 passed'")
    assert "second" in run(repo, "--full", code=1)["error"]
    tool(repo, "lab", "echo 'PASS demo: 1 passed'\necho 'PASS second: 1 passed'")

    # F3 + F5 + F11: root Cargo package does not swallow shaders/foo.wesl, *_test.py is detected, and NEXTEST_PROFILE is guarded.
    r2 = tmp_path / "mixed_cargo"
    r2.mkdir()
    git(r2, "init", "-q", "-b", "main")
    git(r2, "config", "user.name", "T")
    git(r2, "config", "user.email", "t@example.invalid")
    write(r2 / "Cargo.toml", '[package]\nname = "rootpkg"\nversion = "0.1.0"\nedition = "2021"\n')
    write(r2 / "src/lib.rs", "pub fn a() {}\n")
    write(r2 / "shaders/mat.wesl", "// v1\n")
    write(r2 / "tests/alpha_test.py", "def test_py():\n    pass\n")
    commit(r2, "init mixed")
    git(r2, "switch", "-qc", "feat-cargo")
    tool(repo, "rustc", "echo 'rustc 1.85'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    meta = json.dumps({
        "workspace_members": ["rootpkg 0.1.0"],
        "packages": [{
            "id": "rootpkg 0.1.0",
            "name": "rootpkg",
            "manifest_path": str((r2 / "Cargo.toml").resolve()),
            "dependencies": [],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{meta}'; exit 0; fi\necho 'cargo 1.85'")
    write(r2 / "shaders/mat.wesl", "// v2\n")
    p_rep = plan(r2, "--slice")
    assert "python" in p_rep["stacks"] and "rust" in p_rep["stacks"]
    assert p_rep["escalated_to_full"]
    git(r2, "checkout", "--", "shaders/mat.wesl")
    # F5: Python file beneath src/ in a mixed Rust/Python repo must NOT map to root Rust package alone.
    write(r2 / "src/mypkg/service.py", "def f(): return 1\n")
    assert plan(r2, "--slice")["escalated_to_full"]
    (r2 / "src/mypkg/service.py").unlink()
    # F7: NEXTEST_PROFILE=ci still rejects inherited [profile.default] default-filter.
    write(r2 / ".config/nextest.toml", '[profile.default]\ndefault-filter = "test(smoke)"\n[profile.ci]\n')
    monkeypatch.setenv("NEXTEST_PROFILE", "ci")
    assert "default-filter" in run(r2, "--full", code=1)["error"]
    (r2 / ".config/nextest.toml").unlink()
    monkeypatch.setenv("NEXTEST_PROFILE", "quick-subset")
    assert "NEXTEST_PROFILE" in run(r2, "--full", code=1)["error"]
    monkeypatch.delenv("NEXTEST_PROFILE")

    # F2: diff.ignoreSubmodules=all cannot hide dirty or changed submodules.
    sub_src = tmp_path / "sub_src"
    sub_src.mkdir()
    git(sub_src, "init", "-q", "-b", "main")
    git(sub_src, "config", "user.name", "T")
    git(sub_src, "config", "user.email", "t@example.invalid")
    write(sub_src / "s.txt", "1\n")
    commit(sub_src, "sub1")
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "-q", "add", str(sub_src), "vendor/sub"],
        cwd=r2, env=_clean_git_env(), check=True,
    )
    git(r2, "branch", "-f", "main", commit(r2, "add sub"))
    git(r2, "config", "diff.ignoreSubmodules", "all")
    write(r2 / "vendor/sub/dirty.txt", "dirty\n")
    assert not run(r2, "--full")["receipt"]

    # Round-2 F1..F7 regressions: python_files discovery restriction in base on targeted slice,
    # git replace blob rejection, failed full invalidating prior slice receipt, and warning/xfail summary spoofing.
    write(repo / "pytest.ini", "[pytest]\npython_files = test_alpha.py\n")
    git(repo, "branch", "-f", "main", commit(repo, "restrictive python_files in base"))
    git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "main"))
    write(repo / "bin/alpha", "targeted slice only\n")
    commit(repo, "only alpha changed")
    assert "python_files" in run(repo, "--slice", code=1)["error"]
    (repo / "pytest.ini").unlink()
    git(repo, "branch", "-f", "main", commit(repo, "drop python_files"))
    git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "main"))

    write(repo / "bin/alpha", "for slice+full invalidation\n")
    commit(repo, "alpha clean")
    slice_rec = run(repo, "--slice")["receipt"]
    assert slice_rec and Path(slice_rec).is_file()
    write(repo.parent / "action", "echo 'UserWarning: 1 passed in fake message'; echo '1 xfailed in 0.01s'; exit 0\n")
    run(repo, "--full", code=1)
    assert not Path(slice_rec).exists()
    (repo.parent / "action").unlink()

    orig_blob = git(repo, "rev-parse", "HEAD:bin/alpha")
    fake_blob = subprocess.check_output(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=repo, env=_clean_git_env(), input="replaced bytes\n", text=True,
    ).strip()
    git(repo, "replace", orig_blob, fake_blob)
    assert not run(repo, "--full")["receipt"]
    git(repo, "replace", "-d", orig_blob)
    assert run(repo, "--full")["receipt"]
    git(repo, "replace", orig_blob, fake_blob)
    run(repo, VERIFY, code=1)
    git(repo, "replace", "-d", orig_blob)

    # Blocker 1-3 & Major 7: python_functions=test_* rejected while python_classes=Test accepted;
    # test*.txt doctest falls back to serial; ignored conftest.py rejected; multiline fake summary line before final xfailed rejected.
    write(repo / "pytest.ini", "[pytest]\npython_functions = test_*\n")
    git(repo, "branch", "-f", "main", commit(repo, "bad python_functions"))
    git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "main"))
    assert "python_functions" in run(repo, "--full", code=1)["error"]

    write(repo / "pytest.ini", "[pytest]\npython_classes = Test\npython_functions = test\n")
    git(repo, "branch", "-f", "main", commit(repo, "default python_classes"))
    git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "main"))
    assert run(repo, "--full")["receipt"]
    (repo / "pytest.ini").unlink()
    commit(repo, "remove pytest.ini")

    for extra_mod in ("gamma", "delta"):
        write(repo / f"tests/test_{extra_mod}.py", "def test_m(): pass\n")
    write(repo / "tests/test_doctest.txt", ">>> 1 + 1\n2\n")
    commit(repo, "add doctest txt")
    doctest_cmds = plan(repo, "--full", "--jobs", "2")["commands_run"]
    assert [c for c in doctest_cmds if c[0] == "pytest"] == [["pytest", "-q"]]

    write(repo / ".gitignore", "__pycache__/\n.pytest_cache/\ntests/conftest.py\ntests/test_ignored.py\n")
    commit(repo, "ignore conftest and test_ignored")
    write(repo / "tests/conftest.py", 'collect_ignore = ["test_beta.py"]\n')
    assert "conftest.py" in run(repo, "--full", code=1)["error"]
    (repo / "tests/conftest.py").unlink()

    write(repo / "tests/test_ignored.py", "def test_ig(): pass\n")
    assert "test_ignored.py" in run(repo, "--full", code=1)["error"]
    (repo / "tests/test_ignored.py").unlink()

    write(repo / "conftest.py", "def pytest_collection_modifyitems(items):\n    items[:] = items[:1]\n")
    commit(repo, "modifyitems conftest")
    assert "conftest.py" in run(repo, "--full", code=1)["error"]
    (repo / "conftest.py").unlink()

    write(repo / "pytest.ini", "[pytest]\naddopts = --basetemp /tmp/unsafe-wipe\n")
    commit(repo, "basetemp addopts")
    assert "addopts" in run(repo, "--full", code=1)["error"]
    (repo / "pytest.ini").unlink()
    commit(repo, "clean basetemp")

    # F5: extra CLI args (-- -k alpha) disable receipt AND allow deselection without error.
    write(repo.parent / "action", "echo '1 passed, 3 deselected in 0.01s'; exit 0\n")
    filtered = run(repo, "--full", "--", "-k", "alpha")
    assert not filtered["receipt"] and "no_receipt" in filtered
    (repo.parent / "action").unlink()

    # F6: CARGO_HOME/config.toml fingerprint invalidation.
    ch = tmp_path / "custom_cargo_home"
    ch.mkdir()
    write(ch / "config.toml", '[build]\nrustflags = ["-C", " debuginfo=1"]\n')
    monkeypatch.setenv("CARGO_HOME", str(ch))
    write(r2 / "vendor/sub/dirty.txt", "")
    (r2 / "vendor/sub/dirty.txt").unlink()
    assert run(r2, "--full")["receipt"]
    run(r2, VERIFY)
    write(ch / "config.toml", '[build]\nrustflags = ["-C", "opt-level=2"]\n')
    run(r2, VERIFY, code=1)
    monkeypatch.delenv("CARGO_HOME")

    slice_rec2 = run(repo, "--full")["receipt"]
    assert slice_rec2 and Path(slice_rec2).is_file()
    write(repo.parent / "action", "printf '1 passed in 0.01s\\n1 xfailed in 0.02s\\n'; exit 0\n")
    run(repo, "--full", code=1)
    assert not Path(slice_rec2).exists()
    (repo.parent / "action").unlink()


def test_nested_and_ancestor_configs_assertions_venv_toolchains_and_watermarks(repo, tmp_path, monkeypatch):
    import importlib
    import threading

    sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")

    def mk_repo(target, files):
        target.mkdir(parents=True, exist_ok=True)
        git(target, "init", "-q", "-b", "main")
        git(target, "config", "user.name", "T")
        git(target, "config", "user.email", "t@example.invalid")
        for rel, content in files.items():
            write(target / rel, content)
        commit(target, "init")
        return target

    # 1. Nested pytest config (F1) + absolute/ancestor testpaths (F6) + .venv ignored conftest (F4)
    ws = tmp_path / "anc_ws"
    ws.mkdir()
    py_repo = mk_repo(ws / "py_repo", {
        "bin/alpha": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_alpha.py": "def test_a(): pass\n",
        "tests/test_beta.py": "def test_b(): pass\n",
        "tests/test_gamma.py": "def test_g(): pass\n",
        "tests/test_delta.py": "def test_d(): pass\n",
        ".gitignore": ".venv/\n__pycache__/\n.pytest_cache/\n",
    })

    # F4: ignored .venv/.../conftest.py must NOT block gated runs
    write(
        py_repo / ".venv/lib/python3.12/site-packages/pkg/conftest.py",
        'collect_ignore = ["everything.py"]\n',
    )
    assert run(py_repo, "--full")["receipt"]

    # F1: nested tests/pytest.ini restricting selection or setting --basetemp is rejected;
    # benign nested tests/pytest.ini forces serial collection and changes fingerprint.
    fp_before_nested = run(py_repo, "--full")["env_fingerprint"]
    write(py_repo / "tests/pytest.ini", "[pytest]\naddopts = --ignore=test_beta.py\n")
    commit(py_repo, "nested ignore")
    assert "addopts" in run(py_repo, "--full", code=1)["error"]

    write(py_repo / "tests/pytest.ini", "[pytest]\naddopts = --basetemp /tmp/bad\n")
    commit(py_repo, "nested basetemp")
    assert "addopts" in run(py_repo, "--full", code=1)["error"]

    write(py_repo / "tests/pytest.ini", "[pytest]\nlog_cli = false\n")
    commit(py_repo, "benign nested pytest.ini")
    sharded_plan = plan(py_repo, "--full", "--jobs", "2")
    assert [c for c in sharded_plan["commands_run"] if c[0] == "pytest"] == [["pytest", "-q"]]
    fp_with_nested = run(py_repo, "--full")["env_fingerprint"]
    assert fp_with_nested != fp_before_nested
    (py_repo / "tests/pytest.ini").unlink()
    commit(py_repo, "remove nested pytest.ini")

    # F6: absolute testpaths (/tests and /) and ancestor pytest.ini testpaths not covering repo/tests
    for bad_tp in ("/tests", "/"):
        write(py_repo / "pytest.ini", f"[pytest]\ntestpaths = {bad_tp}\n")
        commit(py_repo, f"bad testpaths {bad_tp}")
        assert "testpaths" in run(py_repo, "--full", code=1)["error"]
    (py_repo / "pytest.ini").unlink()
    commit(py_repo, "remove root pytest.ini")

    write(ws / "pytest.ini", "[pytest]\ntestpaths = unrelated_tests\n")
    assert "testpaths" in run(py_repo, "--full", code=1)["error"]
    write(ws / "pytest.ini", "[pytest]\ntestpaths = py_repo/tests\n")
    anc_rec = run(py_repo, "--full")
    assert anc_rec["receipt"]
    write(ws / "pytest.ini", "[pytest]\ntestpaths = .\n")
    run(py_repo, VERIFY, code=1)
    (ws / "pytest.ini").unlink()

    # 2. F2: real pytest binary with assert False under PYTHONOPTIMIZE=1 and --assert=plain
    real_ws = tmp_path / "real_py_ws"
    real_bin = real_ws / "bin"
    real_bin.mkdir(parents=True)
    pytest_wrap = real_bin / "pytest"
    pytest_wrap.write_text(
        f"#!/bin/sh\nexec {sys.executable} -m pytest -o cache_dir={real_ws}/cache \"$@\"\n",
        encoding="utf-8",
    )
    pytest_wrap.chmod(0o755)
    real_repo = mk_repo(real_ws / "assert_repo", {
        "tests/test_fail_assert.py": "def test_boom():\n    assert False\n",
    })
    saved_path = os.environ["PATH"]
    monkeypatch.setenv("PATH", f"{real_bin}:{saved_path}")

    write(real_repo / "pytest.ini", "[pytest]\naddopts = --assert=plain\n")
    commit(real_repo, "assert plain addopts")
    assert "addopts" in run(real_repo, "--full", code=1)["error"]
    (real_repo / "pytest.ini").unlink()
    commit(real_repo, "remove assert plain")

    monkeypatch.setenv("PYTHONOPTIMIZE", "1")
    assert "PYTHONOPTIMIZE" in run(real_repo, "--full", code=1)["error"]
    monkeypatch.delenv("PYTHONOPTIMIZE")
    failed_real = run(real_repo, "--full", code=1)
    assert not failed_real.get("receipt")
    monkeypatch.setenv("PATH", saved_path)

    # 3. F5: ancestor rust-toolchain.toml invalidates rustc cache & receipt fingerprint
    rust_ws = tmp_path / "rust_anc_ws"
    rust_ws.mkdir()
    tc_180 = rust_ws / "tc-1.80"
    write(tc_180, "#!/bin/sh\necho 'rustc 1.80.0'\n")
    tc_180.chmod(0o755)
    tc_181 = rust_ws / "tc-1.81"
    write(tc_181, "#!/bin/sh\necho 'rustc 1.81.0'\n")
    tc_181.chmod(0o755)
    rustup_bin = tool(
        repo, "rustup",
        f"if [ \"${{1:-}}\" = \"which\" ]; then\n"
        f"  if grep -q '1.81' \"{rust_ws}/rust-toolchain.toml\" 2>/dev/null; then echo \"{tc_181}\"; else echo \"{tc_180}\"; fi\n"
        f"  exit 0\nfi\necho 'rustup 1.27.0'",
    )
    rustc_proxy = tmp_path / "tools/rustc"
    if rustc_proxy.exists():
        rustc_proxy.unlink()
    os.link(rustup_bin, rustc_proxy)
    rust_repo = mk_repo(rust_ws / "crate_repo", {
        "Cargo.toml": '[package]\nname = "anc_tc"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn ok() -> bool { true }\n",
    })
    meta = json.dumps({
        "workspace_members": ["anc_tc 0.1.0"],
        "packages": [{
            "id": "anc_tc 0.1.0",
            "name": "anc_tc",
            "manifest_path": str((rust_repo / "Cargo.toml").resolve()),
            "dependencies": [],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{meta}'; exit 0; fi\necho 'cargo 1.80.0'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    write(rust_ws / "rust-toolchain.toml", '[toolchain]\nchannel = "1.80.0"\n')
    r_fp1 = run(rust_repo, "--full")["env_fingerprint"]
    run(rust_repo, VERIFY)
    write(rust_ws / "rust-toolchain.toml", '[toolchain]\nchannel = "1.81.0"\n')
    run(rust_repo, VERIFY, code=1)
    r_fp2 = run(rust_repo, "--full")["env_fingerprint"]
    assert r_fp1 != r_fp2

    # 4. F7: lab shared sandbox/scenarios/_common/ escalates slice -> full (lab test --all)
    lab_repo = mk_repo(tmp_path / "lab_ws/lab_repo", {
        "src/factorio_agent_lab/__init__.py": "",
        "sandbox/scenarios/_common/shared.lua": "return {}\n",
        "sandbox/scenarios/belt-alpha/control.lua": "-- alpha\n",
    })
    tool(repo, "factorio", "echo Factorio")
    tool(repo, "factorio-run", "exit 0")
    tool(repo, "lab", "echo 'PASS belt-alpha: 1 passed'")
    git(lab_repo, "branch", "base-main")
    write(lab_repo / "sandbox/scenarios/_common/shared.lua", "return {v = 2}\n")
    commit(lab_repo, "edit shared scenario helper")
    lab_plan = plan(lab_repo, "--slice", "--base", "base-main")
    assert lab_plan["tier"] == "full"
    assert lab_plan["escalated_to_full"] is True
    assert ["lab", "test", "--all"] in lab_plan["commands_run"]

    # 5. F3 + F8: deterministic barrier-synchronized overlapping runner + verifier + interrupted watermark invalidation
    conc_repo = mk_repo(tmp_path / "conc_ws/conc_repo", {
        "bin/tool": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_tool.py": "def test_ok(): pass\n",
    })
    conc_state = Path(os.environ["FACTORIO_WB_STATE"]) / "test-receipts"
    _, common_dir = git(
        conc_repo, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"
    ).splitlines()
    common_real = os.path.realpath(common_dir)
    _, tree_oid = wbtest.snapshot(conc_repo)

    # 5a. Interrupted invalidation: watermark advances failed_seq >= receipt.run_seq while receipt JSON remains on disk
    initial = run(conc_repo, "--full")
    rec_file = Path(initial["receipt"])
    assert rec_file.is_file()
    saved_bytes = rec_file.read_bytes()
    wm_file = wbtest._watermark_path(conc_state, common_real, tree_oid)
    wm_data = json.loads(wm_file.read_text(encoding="utf-8"))
    wbtest.wbconf.atomic_write_json(
        wm_file,
        {"next_seq": wm_data["next_seq"] + 1, "failed_seq": wm_data["next_seq"] + 1},
    )
    assert rec_file.is_file() and rec_file.read_bytes() == saved_bytes
    assert "no matching receipt" in run(conc_repo, VERIFY, code=1)["error"]

    # 5b. Deterministic concurrent runner race: Run A allocates seq N and pauses mid-run;
    # Run B allocates seq N+1 and fails (advancing failed_seq); Run A finishes passing and MUST NOT publish a green receipt!
    both_allocated = threading.Barrier(2, timeout=10)
    run_b_failed = threading.Event()
    orig_run_command = wbtest.run_command
    thread_tag = threading.local()

    def synced_run_command(root_arg, command, as_json, *a, **kw):
        role = getattr(thread_tag, "role", None)
        if role == "slow_pass":
            both_allocated.wait()
            assert run_b_failed.wait(timeout=10)
            return 0, 1
        if role == "fast_fail":
            both_allocated.wait()
            return 1, 0
        return orig_run_command(root_arg, command, as_json, *a, **kw)

    monkeypatch.setattr(wbtest, "run_command", synced_run_command)
    results = {}

    def worker_slow_pass():
        thread_tag.role = "slow_pass"
        code, rep = wbtest.dispatch(
            type("Args", (), {
                "repo": str(conc_repo), "base": None, "jobs": 1, "extra": [],
                "verify_receipt": False, "min_tier": "slice", "tier": "full",
                "dry_run": False, "json": True,
            })()
        )
        results["A"] = (code, rep)

    def worker_fast_fail():
        thread_tag.role = "fast_fail"
        code, rep = wbtest.dispatch(
            type("Args", (), {
                "repo": str(conc_repo), "base": None, "jobs": 1, "extra": [],
                "verify_receipt": False, "min_tier": "slice", "tier": "full",
                "dry_run": False, "json": True,
            })()
        )
        results["B"] = (code, rep)
        run_b_failed.set()

    t_a = threading.Thread(target=worker_slow_pass)
    t_b = threading.Thread(target=worker_fast_fail)
    t_a.start()
    t_b.start()
    t_a.join(timeout=15)
    t_b.join(timeout=15)
    assert results["B"][0] == 1
    assert results["A"][0] == 1
    assert results["A"][1]["receipt"] is None
    assert "superseded" in results["A"][1].get("no_receipt", "")
    assert "superseded" in results["A"][1].get("error", "")
    assert "no matching receipt" in run(conc_repo, VERIFY, code=1)["error"]

    # 5c. Concurrent verifier waiting on tree receipt lock during overlapping failed rerun
    monkeypatch.setattr(wbtest, "run_command", orig_run_command)
    green = run(conc_repo, "--full")
    assert green["receipt"] and Path(green["receipt"]).is_file()
    lock_entered = threading.Event()
    release_invalidator = threading.Event()
    verify_results = {}

    def holding_invalidator():
        with wbtest._with_tree_receipt_lock(conc_state, common_real, tree_oid):
            lock_entered.set()
            assert release_invalidator.wait(timeout=10)
            wm_curr = wbtest.read_object(wm_file)
            nxt = int(wm_curr.get("next_seq") or 0) + 1
            wbtest.wbconf.atomic_write_json(wm_file, {"next_seq": nxt, "failed_seq": nxt})
            Path(green["receipt"]).unlink(missing_ok=True)

    def concurrent_verifier():
        assert lock_entered.wait(timeout=10)
        release_invalidator.set()
        try:
            wbtest.dispatch(
                type("Args", (), {
                    "repo": str(conc_repo), "base": None, "jobs": 1, "extra": [],
                    "verify_receipt": True, "min_tier": "slice", "tier": None,
                    "dry_run": False, "json": True,
                })()
            )
            verify_results["ok"] = True
        except ValueError as exc:
            verify_results["err"] = str(exc)

    t_inv = threading.Thread(target=holding_invalidator)
    t_ver = threading.Thread(target=concurrent_verifier)
    t_inv.start()
    t_ver.start()
    t_inv.join(timeout=15)
    t_ver.join(timeout=15)
    assert "ok" not in verify_results
    assert "no matching receipt" in verify_results.get("err", "")


def test_t2_v2_round2_discovery_allowlist_watermarks_rust_and_perf(repo, tmp_path, monkeypatch):
    import statistics
    import time

    def mk_repo(target, files):
        target.mkdir(parents=True, exist_ok=True)
        git(target, "init", "-q", "-b", "main")
        git(target, "config", "user.name", "T")
        git(target, "config", "user.email", "t@example.invalid")
        for rel, content in files.items():
            write(target / rel, content)
        commit(target, "init")
        return target

    # 1. F1 + F2: testpaths omitting integration/test_beta.py is rejected (real pytest);
    # addopts = -pno:python with passing doctest is rejected by strict allowlist.
    real_ws = tmp_path / "f1_f2_ws"
    real_bin = real_ws / "bin"
    real_bin.mkdir(parents=True)
    pytest_wrap = real_bin / "pytest"
    pytest_wrap.write_text(
        f"#!/bin/sh\nexec {sys.executable} -m pytest -o cache_dir={real_ws}/cache \"$@\"\n",
        encoding="utf-8",
    )
    pytest_wrap.chmod(0o755)
    saved_path = os.environ["PATH"]
    monkeypatch.setenv("PATH", f"{real_bin}:{saved_path}")

    f1_repo = mk_repo(real_ws / "f1_repo", {
        "tests/test_alpha.py": "def test_ok():\n    assert True\n",
        "integration/test_beta.py": "def test_fail_integration():\n    assert False\n",
        "pytest.ini": "[pytest]\ntestpaths = tests\n",
    })
    err_f1 = run(f1_repo, "--full", code=1)["error"]
    assert "testpaths" in err_f1 and "integration" in err_f1

    write(f1_repo / "pytest.ini", "[pytest]\naddopts = -pno:python --doctest-glob=test*.txt\n")
    write(f1_repo / "test_doc.txt", ">>> 1 + 1\n2\n")
    commit(f1_repo, "disable python plugin")
    assert "addopts" in run(f1_repo, "--full", code=1)["error"]
    monkeypatch.setenv("PATH", saved_path)

    # 2. F3: Rust repo with integration/test_api.py (no tests/ dir, no pytest.ini) detects python stack
    # and rejects removing integration/test_api.py relative to integration base.
    f3_repo = mk_repo(tmp_path / "f3_ws/repo", {
        "Cargo.toml": '[package]\nname = "f3pkg"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn x() -> i32 { 1 }\n",
        "integration/test_api.py": "def test_api():\n    pass\n",
    })
    meta_f3 = json.dumps({
        "workspace_members": ["f3pkg 0.1.0"],
        "packages": [{
            "id": "f3pkg 0.1.0", "name": "f3pkg",
            "manifest_path": str((f3_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{meta_f3}'; exit 0; fi\necho 'cargo 1.85'")
    tool(repo, "rustc", "echo 'rustc 1.85'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    f3_plan = plan(f3_repo, "--full")
    assert "python" in f3_plan["stacks"] and "rust" in f3_plan["stacks"]
    assert ["pytest", "-q"] in f3_plan["commands_run"]
    git(f3_repo, "switch", "-qc", "drop-int-tests")
    git(f3_repo, "rm", "-q", "integration/test_api.py")
    commit(f3_repo, "drop integration test")
    assert "Python tests" in run(f3_repo, "--full", code=1)["error"]

    # 3. F5: same-size + restored-mtime replacement of runner script AND site-packages distribution file
    f5_pkg_dir = tmp_path / "f5_site_pkgs"
    f5_mod = f5_pkg_dir / "helper_pkg/__init__.py"
    write(f5_mod, "VALUE = 'alpha_111'\n")
    monkeypatch.setenv("PYTHONPATH", str(f5_pkg_dir))
    f5_repo = mk_repo(tmp_path / "f5_ws/repo", {
        "tests/test_f5.py": "def test_x(): pass\n",
    })
    assert run(f5_repo, "--full")["receipt"]
    run(f5_repo, VERIFY)

    # Same-size, restored-mtime edit on pytest runner executable
    pytest_tool = tmp_path / "tools/pytest"
    orig_pytest_bytes = pytest_tool.read_bytes()
    orig_st = pytest_tool.stat()
    replaced_bytes = orig_pytest_bytes.replace(b"pytest 8", b"pytest 9")
    assert len(replaced_bytes) == len(orig_pytest_bytes)
    pytest_tool.write_bytes(replaced_bytes)
    os.utime(pytest_tool, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    run(f5_repo, VERIFY, code=1)

    # Mint fresh receipt, then same-size + restored-mtime edit on PYTHONPATH package module
    assert run(f5_repo, "--full")["receipt"]
    run(f5_repo, VERIFY)
    mod_st = f5_mod.stat()
    f5_mod.write_text("VALUE = 'omega_999'\n", encoding="utf-8")
    assert f5_mod.stat().st_size == mod_st.st_size
    os.utime(f5_mod, ns=(mod_st.st_atime_ns, mod_st.st_mtime_ns))
    run(f5_repo, VERIFY, code=1)
    monkeypatch.delenv("PYTHONPATH")

    # 4. F6: missing/corrupt .watermark or receipt run_seq > next_seq is rejected
    f6_repo = mk_repo(tmp_path / "f6_ws/repo", {
        "tests/test_f6.py": "def test_ok(): pass\n",
    })
    f6_rec = Path(run(f6_repo, "--full")["receipt"])
    wm_f6 = f6_rec.parent / ".watermark"
    assert wm_f6.is_file()
    saved_wm = wm_f6.read_bytes()
    # Receipt sequence exceeding watermark next_seq is rejected
    wb_wm = json.loads(saved_wm.decode("utf-8"))
    rec_json = json.loads(f6_rec.read_text(encoding="utf-8"))
    rec_json["run_seq"] = wb_wm["next_seq"] + 5
    f6_rec.write_text(json.dumps(rec_json), encoding="utf-8")
    run(f6_repo, VERIFY, code=1)
    rec_json["run_seq"] = wb_wm["next_seq"]
    f6_rec.write_text(json.dumps(rec_json), encoding="utf-8")
    run(f6_repo, VERIFY)
    # Corrupt and missing watermark are both rejected
    wm_f6.write_text("{corrupt-json", encoding="utf-8")
    run(f6_repo, VERIFY, code=1)
    wm_f6.unlink()
    run(f6_repo, VERIFY, code=1)

    # 5. F7: multi-package Rust --slice requires >0 executed tests for EVERY testable package,
    # while allowing 0 only for packages whose Cargo targets all have test=false.
    f7_repo = mk_repo(tmp_path / "f7_ws/repo", {
        "Cargo.toml": "[workspace]\n",
        "crate_a/Cargo.toml": '[package]\nname = "crate_a"\nversion = "0.1.0"\n',
        "crate_a/src/lib.rs": "pub fn a() {}\n",
        "crate_b/Cargo.toml": '[package]\nname = "crate_b"\nversion = "0.1.0"\n',
        "crate_b/src/lib.rs": "pub fn b() {}\n",
        "crate_notest/Cargo.toml": '[package]\nname = "crate_notest"\nversion = "0.1.0"\n',
        "crate_notest/src/lib.rs": "pub fn nt() {}\n",
    })
    meta_f7 = json.dumps({
        "workspace_members": ["crate_a", "crate_b", "crate_notest"],
        "packages": [
            {
                "id": "crate_a", "name": "crate_a",
                "manifest_path": str((f7_repo / "crate_a/Cargo.toml").resolve()),
                "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
            },
            {
                "id": "crate_b", "name": "crate_b",
                "manifest_path": str((f7_repo / "crate_b/Cargo.toml").resolve()),
                "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
            },
            {
                "id": "crate_notest", "name": "crate_notest",
                "manifest_path": str((f7_repo / "crate_notest/Cargo.toml").resolve()),
                "dependencies": [], "targets": [{"kind": ["lib"], "test": False}],
            },
        ],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{meta_f7}'; exit 0; fi\necho 'cargo 1.85'")
    tool(
        repo, "wb-run",
        'case "$*" in\n'
        '  *"-p crate_a"*) echo "test totals: 2 passed; 0 failed" ;;\n'
        '  *) echo "test totals: 0 passed; 0 failed" ;;\n'
        'esac',
    )
    git(f7_repo, "switch", "-qc", "feat-f7")
    write(f7_repo / "crate_a/src/lib.rs", "pub fn a() { let _ = 1; }\n")
    write(f7_repo / "crate_b/src/lib.rs", "pub fn b() { let _ = 2; }\n")
    commit(f7_repo, "touch a and b")
    # crate_b has test=true targets so 0 executed tests in crate_b MUST fail --slice!
    assert "no executed tests" in run(f7_repo, "--slice", code=1)["error"]

    # Touching crate_a (test=true, 2 passed) + crate_notest (test=false, 0 passed) succeeds!
    git(f7_repo, "reset", "--hard", "main")
    write(f7_repo / "crate_a/src/lib.rs", "pub fn a() { let _ = 3; }\n")
    write(f7_repo / "crate_notest/src/lib.rs", "pub fn nt() { let _ = 4; }\n")
    commit(f7_repo, "touch a and notest")
    assert run(f7_repo, "--slice")["receipt"]

    # 6. Minor #11: tests/test_setup.py is treated as PYTHON_SHARED (escalating --slice -> full)
    shared_repo = mk_repo(tmp_path / "m11_ws/repo", {
        "tests/test_setup.py": "def test_s(): pass\n",
        "tests/test_other.py": "def test_o(): pass\n",
    })
    git(shared_repo, "switch", "-qc", "edit-setup-test")
    write(shared_repo / "tests/test_setup.py", "def test_s(): assert True\n")
    commit(shared_repo, "edit test_setup")
    assert plan(shared_repo, "--slice")["escalated_to_full"] is True

    # 7. Minor #12: warm wb-test --verify-receipt benchmark on a linked worktree
    perf_main = mk_repo(tmp_path / "perf_ws/main", {
        "bin/alpha": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_alpha.py": "def test_a(): pass\n",
        "tests/test_beta.py": "def test_b(): pass\n",
    })
    base_oid = git(perf_main, "rev-parse", "HEAD")
    linked = tmp_path / "perf_ws/linked"
    git(perf_main, "worktree", "add", "-q", "-b", "feat-perf", str(linked), "main")
    write(linked / "bin/alpha", "#!/usr/bin/env python3\nprint(2)\n")
    commit(linked, "feat change")
    assert run(linked, "--slice", "--base", base_oid)["receipt"]
    git(perf_main, "merge", "--ff-only", "-q", "feat-perf")
    # Warm cache call first with a representative 120-file site-packages tree
    venv_pkgs = tmp_path / "perf_ws/venv_site_pkgs"
    for pkg_idx in range(12):
        for mod_idx in range(10):
            write(venv_pkgs / f"pkg_{pkg_idx}/sub/mod_{mod_idx}.py", f"X = {pkg_idx * 10 + mod_idx}\n")
    monkeypatch.setenv("PYTHONPATH", str(venv_pkgs))
    assert run(linked, "--slice", "--base", base_oid)["receipt"]
    run(perf_main, VERIFY, "--min-tier", "slice", "--base", base_oid)
    samples_ms = []
    for _ in range(7):
        t0 = time.monotonic()
        run(perf_main, VERIFY, "--min-tier", "slice", "--base", base_oid)
        samples_ms.append((time.monotonic() - t0) * 1000.0)
    median_ms = statistics.median(samples_ms)
    budget_ms = 250.0 if RELAXED_PERF else 135.0
    assert median_ms <= budget_ms, f"warm host verify-receipt median {median_ms:.1f} ms exceeded {budget_ms} ms"

    # Nested module edit inside recursive package scan invalidates receipt even with same size + restored mtime
    nested_mod = venv_pkgs / "pkg_3/sub/mod_4.py"
    nst = nested_mod.stat()
    old_txt = nested_mod.read_text(encoding="utf-8")
    new_txt = "Y" + old_txt[1:]
    assert len(new_txt) == len(old_txt)
    nested_mod.write_text(new_txt, encoding="utf-8")
    os.utime(nested_mod, ns=(nst.st_atime_ns, nst.st_mtime_ns))
    run(perf_main, VERIFY, "--min-tier", "slice", "--base", base_oid, code=1)
    monkeypatch.delenv("PYTHONPATH")

    # 8. F1: norecursedirs = */integration and default build/test_hidden.py rejected (real pytest)
    monkeypatch.setenv("PATH", f"{real_bin}:{saved_path}")
    nr_repo = mk_repo(real_ws / "nr_repo", {
        "tests/test_ok.py": "def test_ok():\n    assert True\n",
        "integration/test_fail.py": "def test_fail():\n    assert False\n",
        "pytest.ini": "[pytest]\nnorecursedirs = */integration\n",
    })
    assert "norecursedirs" in run(nr_repo, "--full", code=1)["error"]

    build_repo = mk_repo(real_ws / "build_repo", {
        "tests/test_ok.py": "def test_ok():\n    assert True\n",
        "build/test_hidden.py": "def test_hidden():\n    assert False\n",
    })
    assert "norecursedirs" in run(build_repo, "--full", code=1)["error"]
    monkeypatch.setenv("PATH", saved_path)

    # 9. F4: relative PATH and PYTHONPATH resolved against --repo (not caller cwd)
    caller_cwd = tmp_path / "caller_cwd"
    write(caller_cwd / "reltools/pytest", "#!/bin/sh\necho 'WRONG_CWD_PYTEST' >&2\nexit 91\n")
    (caller_cwd / "reltools/pytest").chmod(0o755)
    rel_repo = mk_repo(tmp_path / "rel_target/repo", {
        "tests/test_rel.py": "def test_r(): pass\n",
    })
    write(
        tmp_path / "rel_target/repo_tools/pytest",
        "#!/bin/sh\n# wb-test-synthetic-runner\nif [ \"${1:-}\" = --version ]; then echo 'pytest 8.9'; exit 0; fi\necho '1 passed in 0.01s'\n",
    )
    (tmp_path / "rel_target/repo_tools/pytest").chmod(0o755)
    rel_env = dict(os.environ, PATH=f"../repo_tools:reltools:/usr/bin:/bin")
    rel_res = subprocess.run(
        [CLI, "--json", "--repo", str(rel_repo), "--full"],
        cwd=caller_cwd, env=rel_env, capture_output=True, text=True, timeout=15,
    )
    assert rel_res.returncode == 0, (rel_res.stdout, rel_res.stderr)
    assert json.loads(rel_res.stdout)["receipt"]

    # 10. F5: Factorio mod prefix collision (demo vs demo-extra) and files=0 with Lua sources rejected
    fac_repo = mk_repo(tmp_path / "fac_prefix/repo", {
        "info.json": '{"name": "demo", "factorio_version": "2.1"}',
        "control.lua": "-- mod logic\n",
    })
    tool(repo, "factorio", "echo 'Version 2.1'")
    tool(
        repo, "factorio-run",
        'if [ "$1" = "lua-check" ]; then echo "RESULT: lua-check files=0 errors=0 warnings=0 elapsed=0.01s"; exit 0; fi\n'
        'echo "Loading mod demo 0.1.0"\necho "RESULT: factorio exit=0 elapsed=0.1s"',
    )
    assert "files=0" in run(fac_repo, "--full", code=1)["error"]
    tool(
        repo, "factorio-run",
        'if [ "$1" = "lua-check" ]; then echo "RESULT: lua-check files=1 errors=0 warnings=0 elapsed=0.01s"; exit 0; fi\n'
        'echo "Loading mod demo-extra 0.1.0"\necho "RESULT: factorio exit=0 elapsed=0.1s"',
    )
    assert "no executed tests" in run(fac_repo, "--full", code=1)["error"]

    # 11. F6: cdylib, staticlib, and test-enabled example targets are recognized as testable
    for nonstd_kind in ("cdylib", "staticlib", "example"):
        meta_nonstd = json.dumps({
            "workspace_members": ["crate_a", "crate_b"],
            "packages": [
                {
                    "id": "crate_a", "name": "crate_a",
                    "manifest_path": str((f7_repo / "crate_a/Cargo.toml").resolve()),
                    "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
                },
                {
                    "id": "crate_b", "name": "crate_b",
                    "manifest_path": str((f7_repo / "crate_b/Cargo.toml").resolve()),
                    "dependencies": [], "targets": [{"kind": [nonstd_kind], "test": True}],
                },
            ],
        })
        tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{meta_nonstd}'; exit 0; fi\necho 'cargo 1.85'")
        git(f7_repo, "reset", "--hard", "main")
        write(f7_repo / "crate_a/src/lib.rs", f"pub fn a() {{ let _ = {nonstd_kind!r}; }}\n")
        write(f7_repo / "crate_b/src/lib.rs", f"pub fn b() {{ let _ = {nonstd_kind!r}; }}\n")
        commit(f7_repo, f"touch {nonstd_kind}")
        assert "no executed tests" in run(f7_repo, "--slice", code=1)["error"]

    # 12. F7: runner deleting its own executable during test run raises during final fingerprint and invalidates prior receipt
    del_repo = mk_repo(tmp_path / "f7_del/repo", {
        "tests/test_del.py": "def test_d(): pass\n",
    })
    assert run(del_repo, "--full")["receipt"]
    run(del_repo, VERIFY)
    pytest_bin_path = tmp_path / "tools/pytest"
    saved_pytest_bin = pytest_bin_path.read_bytes()
    write(repo.parent / "action", f"rm -f '{pytest_bin_path}'\n")
    run(del_repo, "--full", code=1)
    (repo.parent / "action").unlink()
    pytest_bin_path.write_bytes(saved_pytest_bin)
    pytest_bin_path.chmod(0o755)
    run(del_repo, VERIFY, code=1)


def _mk_git_repo(target, files):
    target.mkdir(parents=True, exist_ok=True)
    git(target, "init", "-q", "-b", "main")
    git(target, "config", "user.name", "T")
    git(target, "config", "user.email", "t@example.invalid")
    for rel, content in files.items():
        write(target / rel, content)
    commit(target, "init")
    return target


def _build_bounded_pytest_venv(base_dir, name="real_symlink_venv", system_site_packages=False):
    import importlib.metadata as importlib_metadata
    import venv

    venv_dir = base_dir / name
    venv.EnvBuilder(system_site_packages=system_site_packages, symlinks=True, with_pip=False).create(venv_dir)
    venv_py = venv_dir / "bin/python"
    assert venv_py.is_symlink()
    venv_site = next((venv_dir / "lib").glob("python*/site-packages"))
    bounded_provider = base_dir / "bounded_pytest_provider"
    bounded_provider.mkdir(parents=True, exist_ok=True)
    for mod_name in ("pytest", "_pytest", "pluggy", "iniconfig", "packaging", "py", "pygments"):
        try:
            mod_obj = __import__(mod_name)
            tfile = getattr(mod_obj, "__file__", None)
            if not tfile:
                continue
            tpath = Path(tfile).resolve()
            pkg_entry = tpath.parent if tpath.name == "__init__.py" else tpath
            dest = bounded_provider / pkg_entry.name
            if not dest.exists():
                dest.symlink_to(pkg_entry)
        except ImportError:
            pass
    for dist_name in ("pytest", "pluggy", "iniconfig", "packaging", "py", "pygments"):
        try:
            dpath = Path(importlib_metadata.distribution(dist_name)._path).resolve()
            dest = bounded_provider / dpath.name
            if not dest.exists():
                dest.symlink_to(dpath)
        except Exception:
            pass
    write(venv_site / "pytest_provider.pth", str(bounded_provider) + "\n")
    venv_pytest = venv_dir / "bin/pytest"
    write(
        venv_pytest,
        f"#!{venv_py}\nimport pytest, sys\nsys.exit(pytest.console_main())\n",
    )
    venv_pytest.chmod(0o755)
    return venv_dir, venv_py, venv_site, bounded_provider


def test_real_symlinked_venv_warm_verify_and_pyvenv_mutation(repo, tmp_path, monkeypatch):
    import statistics
    import time

    mk_repo = _mk_git_repo
    venv_dir, venv_py, venv_site, _ = _build_bounded_pytest_venv(tmp_path)
    for idx in range(60):
        write(venv_site / f"vdep_{idx // 10}/mod_{idx % 10}.py", f"VAL = {idx}\n")
    # Symlinked dependency pointing outside site-packages (with cycle back-link inside target)
    ext_sym_target = tmp_path / "ext_symlink_dep"
    write(ext_sym_target / "core.py", "SYM_VAL = 10\n")
    (ext_sym_target / "loop").symlink_to(ext_sym_target)
    (venv_site / "sym_pkg").symlink_to(ext_sym_target)

    saved_path = os.environ["PATH"]
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")
    monkeypatch.setenv("VIRTUAL_ENV", str(venv_dir))
    v_repo = mk_repo(tmp_path / "venv_ws/main", {
        "bin/app": "#!/usr/bin/env python3\nprint('ok')\n",
        "tests/test_app.py": "import vdep_0.mod_0\ndef test_v(): assert vdep_0.mod_0.VAL == 0\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    v_base = git(v_repo, "rev-parse", "HEAD")
    v_linked = tmp_path / "venv_ws/linked"
    git(v_repo, "worktree", "add", "-q", "-b", "feat-venv", str(v_linked), "main")
    write(v_linked / "bin/app", "#!/usr/bin/env python3\nprint('ok2')\n")
    commit(v_linked, "venv slice edit")
    assert run(v_linked, "--slice", "--base", v_base)["receipt"]
    git(v_repo, "merge", "--ff-only", "-q", "feat-venv")
    run(v_repo, VERIFY, "--min-tier", "slice", "--base", v_base)

    # Benchmark warm verification on real symlinked venv + real pytest interpreter
    cache_doc = json.loads((tmp_path / "state/test-receipts/tool-fp-cache.json").read_text(encoding="utf-8"))
    cached_pkg_files = sum(1 for k in cache_doc if k.startswith("fsha2:"))
    assert cached_pkg_files >= 60
    warm_samples = []
    for _ in range(5):
        t0 = time.monotonic()
        run(v_repo, VERIFY, "--min-tier", "slice", "--base", v_base)
        warm_samples.append((time.monotonic() - t0) * 1000.0)
    assert statistics.median(warm_samples) <= (250.0 if RELAXED_PERF else 100.0)

    # Mutating a package inside the symlinked venv invalidates the receipt
    write(venv_site / "vdep_0/mod_0.py", "VAL = 999\n")
    run(v_repo, VERIFY, "--min-tier", "slice", "--base", v_base, code=1)
    write(venv_site / "vdep_0/mod_0.py", "VAL = 0\n")
    run(v_repo, VERIFY, "--min-tier", "slice", "--base", v_base)

    # F1: mutating the TARGET of an unchanged symlink inside site-packages invalidates the receipt
    write(ext_sym_target / "core.py", "SYM_VAL = 42\n")
    run(v_repo, VERIFY, "--min-tier", "slice", "--base", v_base, code=1)
    write(ext_sym_target / "core.py", "SYM_VAL = 10\n")
    run(v_repo, VERIFY, "--min-tier", "slice", "--base", v_base)

    # F5: mutating pyvenv.cfg (e.g. include-system-site-packages) invalidates site_dirs cache & receipt
    pyvenv_cfg = venv_dir / "pyvenv.cfg"
    orig_pyvenv = pyvenv_cfg.read_text(encoding="utf-8")
    pyvenv_cfg.write_text(
        orig_pyvenv.replace("include-system-site-packages = false", "include-system-site-packages = true"),
        encoding="utf-8",
    )
    run(v_repo, VERIFY, "--min-tier", "slice", "--base", v_base, code=1)
    pyvenv_cfg.write_text(orig_pyvenv, encoding="utf-8")
    run(v_repo, VERIFY, "--min-tier", "slice", "--base", v_base)

    # F8: PYTHONPATH=. ignores .git and .pytest_cache state changes during real pytest runs
    write(venv_site / "vdep_0/mod_0.py", "VAL = 0\n")
    monkeypatch.setenv("PYTHONPATH", ".")
    assert run(v_repo, "--full")["receipt"]
    run(v_repo, VERIFY)
    monkeypatch.delenv("PYTHONPATH")
    monkeypatch.delenv("VIRTUAL_ENV")
    monkeypatch.setenv("PATH", saved_path)

    # 2. F2: nested examples/pytest.ini setting norecursedirs does NOT suppress default build/ check at root
    f2_repo = mk_repo(tmp_path / "f2_nested_nr/repo", {
        "tests/test_ok.py": "def test_ok(): pass\n",
        "examples/pytest.ini": "[pytest]\nnorecursedirs = generated\n",
        "build/test_hidden.py": "def test_hidden(): assert False\n",
    })
    assert "norecursedirs" in run(f2_repo, "--full", code=1)["error"]

    # 3. F3: verify() rejects receipts with zeroed/missing executed_count, commands_run, or missing suite coverage
    f3_repo = mk_repo(tmp_path / "f3_schema/repo", {
        "tests/test_a.py": "def test_a(): pass\n",
    })
    f3_rec_path = Path(run(f3_repo, "--full")["receipt"])
    orig_rec = json.loads(f3_rec_path.read_text(encoding="utf-8"))
    for mut in (
        {"executed_count": 0},
        {"executed_count": None},
        {"commands_run": []},
        {"commands_run": [["echo", "noop"]]},
        {"stacks": []},
        {"head_oid": ""},
    ):
        corrupted = dict(orig_rec, **mut)
        f3_rec_path.write_text(json.dumps(corrupted), encoding="utf-8")
        run(f3_repo, VERIFY, code=1)
    # Deleting key independently
    for missing_key in ("executed_count", "commands_run", "timestamp", "duration_ms"):
        trimmed = dict(orig_rec)
        trimmed.pop(missing_key, None)
        f3_rec_path.write_text(json.dumps(trimmed), encoding="utf-8")
        run(f3_repo, VERIFY, code=1)
    f3_rec_path.write_text(json.dumps(orig_rec), encoding="utf-8")
    run(f3_repo, VERIFY)

    # 4. F4: FIFO in PYTHONPATH fails closed immediately without hanging
    fifo_dir = tmp_path / "fifo_pkgs"
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / "trap.fifo")
    monkeypatch.setenv("PYTHONPATH", str(fifo_dir))
    assert "non-regular file" in run(f3_repo, "--full", code=1)["error"]
    monkeypatch.delenv("PYTHONPATH")


def test_rustup_proxies_testless_rust_toctou_and_barrier_relock(repo, tmp_path, monkeypatch):
    import importlib

    sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")
    mk_repo = _mk_git_repo
    venv_dir, _, _, _ = _build_bounded_pytest_venv(tmp_path)
    saved_path = os.environ["PATH"]

    # 5. F5: both hard-linked and symlinked cargo/rustc -> rustup basename-dispatched proxies work
    for link_mode in ("symlink", "hardlink"):
        proxy_ws = tmp_path / f"proxy_{link_mode}"
        proxy_bin = proxy_ws / "bin"
        proxy_bin.mkdir(parents=True)
        r_repo = mk_repo(proxy_ws / "crate", {
            "Cargo.toml": '[package]\nname = "pxpkg"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": "pub fn f() {}\n",
        })
        px_meta = json.dumps({
            "workspace_members": ["pxpkg 0.1.0"],
            "packages": [{
                "id": "pxpkg 0.1.0", "name": "pxpkg",
                "manifest_path": str((r_repo / "Cargo.toml").resolve()),
                "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
            }],
        })
        rustup_multi = proxy_bin / "rustup"
        real_tc_rustc = proxy_ws / "real-rustc"
        real_tc_cargo = proxy_ws / "real-cargo"
        write(real_tc_rustc, "#!/bin/sh\necho 'rustc 1.86.0'\n")
        real_tc_rustc.chmod(0o755)
        write(real_tc_cargo, "#!/bin/sh\necho 'cargo 1.86.0'\n")
        real_tc_cargo.chmod(0o755)
        write(
            rustup_multi,
            f"#!/bin/sh\nbase=$(basename \"$0\")\n"
            f"if [ \"$base\" = \"cargo\" ]; then\n"
            f"  if [ \"${{1:-}}\" = \"metadata\" ]; then printf '%s\\n' '{px_meta}'; exit 0; fi\n"
            f"  if [ \"${{1:-}}\" = \"check\" ]; then exit 0; fi\n"
            f"  echo 'cargo 1.86.0'; exit 0\n"
            f"fi\n"
            f"if [ \"$base\" = \"rustc\" ]; then echo 'rustc 1.86.0'; exit 0; fi\n"
            f"if [ \"$base\" = \"rustup\" ] && [ \"${{1:-}}\" = \"which\" ] && [ \"${{2:-}}\" = \"cargo\" ]; then echo '{real_tc_cargo}'; exit 0; fi\n"
            f"if [ \"$base\" = \"rustup\" ] && [ \"${{1:-}}\" = \"which\" ]; then echo '{real_tc_rustc}'; exit 0; fi\n"
            f"echo \"bad argv0 basename: $base $*\" >&2; exit 93\n",
        )
        rustup_multi.chmod(0o755)
        for tool_name in ("cargo", "rustc"):
            dest = proxy_bin / tool_name
            if link_mode == "symlink":
                dest.symlink_to(rustup_multi)
            else:
                os.link(rustup_multi, dest)
        write(proxy_bin / "wb-run", "#!/bin/sh\necho 'test totals: 1 passed'\n")
        (proxy_bin / "wb-run").chmod(0o755)
        monkeypatch.setenv("PATH", f"{proxy_bin}:/usr/bin:/bin")
        git(r_repo, "switch", "-qc", "feat-px")
        write(r_repo / "src/lib.rs", "pub fn f() { let _ = 1; }\n")
        commit(r_repo, "edit src")
        run(r_repo, "--static")
        px_slice = run(r_repo, "--slice")
        assert px_slice["tier"] == "slice" and px_slice["receipt"]
    monkeypatch.setenv("PATH", saved_path)

    # 6. F6: mixed Python + single testless Rust package escalates slice -> full
    mix_repo = mk_repo(tmp_path / "f6_mix/repo", {
        "Cargo.toml": '[package]\nname = "nt_only"\nversion = "0.1.0"\n',
        "src/lib.rs": "pub fn x() {}\n",
        "bin/tool": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_tool.py": "def test_t(): pass\n",
    })
    mix_meta = json.dumps({
        "workspace_members": ["nt_only"],
        "packages": [{
            "id": "nt_only", "name": "nt_only",
            "manifest_path": str((mix_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": False}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{mix_meta}'; exit 0; fi\necho 'cargo 1.85'")
    tool(repo, "rustc", "echo 'rustc 1.85'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    git(mix_repo, "switch", "-qc", "feat-mix-nt")
    write(mix_repo / "src/lib.rs", "pub fn x() { let _ = 2; }\n")
    write(mix_repo / "bin/tool", "#!/usr/bin/env python3\nprint(2)\n")
    commit(mix_repo, "touch testless rust + python")
    assert plan(mix_repo, "--slice")["escalated_to_full"] is True

    # 7. F7: deterministic checkout mutation during the SECOND (post-run) fingerprint fails closed and invalidates prior receipt
    toctou_repo = mk_repo(tmp_path / "f7_toctou/repo", {
        "tests/test_tc.py": "def test_tc(): pass\n",
    })
    assert run(toctou_repo, "--full")["receipt"]
    run(toctou_repo, VERIFY)
    orig_fp_fn = wbtest.fingerprint
    fp_calls = {"n": 0}

    def mutating_second_fp(root_arg, *a, **kw):
        fp_calls["n"] += 1
        res = orig_fp_fn(root_arg, *a, **kw)
        if fp_calls["n"] == 2:
            write(Path(root_arg) / "sneaky_during_fp.txt", "dirty\n")
        return res

    monkeypatch.setattr(wbtest, "fingerprint", mutating_second_fp)
    code_tc, rep_tc = wbtest.dispatch(
        type("Args", (), {
            "repo": str(toctou_repo), "base": None, "jobs": 1, "extra": [],
            "verify_receipt": False, "min_tier": "slice", "tier": "full",
            "dry_run": False, "json": True,
        })()
    )
    monkeypatch.setattr(wbtest, "fingerprint", orig_fp_fn)
    assert code_tc == 1 and rep_tc["receipt"] is None
    (toctou_repo / "sneaky_during_fp.txt").unlink()
    run(toctou_repo, VERIFY, code=1)

    # 8. F2: node_modules/example/test_hidden.py and in-repo virtualenv dir with tracked test rejected (real pytest)
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")
    nm_repo = mk_repo(tmp_path / "f2_nm/repo", {
        "tests/test_ok.py": "def test_ok(): assert True\n",
        "node_modules/example/test_hidden.py": "def test_hidden(): assert False\n",
    })
    assert "norecursedirs" in run(nm_repo, "--full", code=1)["error"]

    subvenv_repo = mk_repo(tmp_path / "f2_subvenv/repo", {
        "tests/test_ok.py": "def test_ok(): assert True\n",
        "custom_env/pyvenv.cfg": "home = /usr/bin\n",
        "custom_env/test_inside_venv.py": "def test_fail(): assert False\n",
    })
    assert "virtual environment" in run(subvenv_repo, "--full", code=1)["error"]
    monkeypatch.setenv("PATH", saved_path)

    # 9. F3: barrier invalidation AFTER verify()'s initial receipt read fails closed on final re-lock
    import threading

    f3_lock_repo = mk_repo(tmp_path / "f3_relock/repo", {
        "tests/test_rl.py": "def test_rl(): pass\n",
    })
    f3_green = run(f3_lock_repo, "--full")
    f3_rec_file = Path(f3_green["receipt"])
    f3_wm_file = f3_rec_file.parent / ".watermark"
    initial_read_done = threading.Event()
    post_invalidation_done = threading.Event()
    orig_validate_payload = wbtest._validate_receipt_payload

    def hooked_validate_payload(*a, **kw):
        res = orig_validate_payload(*a, **kw)
        initial_read_done.set()
        assert post_invalidation_done.wait(timeout=10)
        return res

    monkeypatch.setattr(wbtest, "_validate_receipt_payload", hooked_validate_payload)
    ver_outcome = {}

    def run_verifier_thread():
        try:
            wbtest.dispatch(
                type("Args", (), {
                    "repo": str(f3_lock_repo), "base": None, "jobs": 1, "extra": [],
                    "verify_receipt": True, "min_tier": "slice", "tier": None,
                    "dry_run": False, "json": True,
                })()
            )
            ver_outcome["ok"] = True
        except ValueError as exc:
            ver_outcome["err"] = str(exc)

    tv = threading.Thread(target=run_verifier_thread)
    tv.start()
    assert initial_read_done.wait(timeout=10)
    _, f3_common = git(
        f3_lock_repo, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"
    ).splitlines()
    _, f3_tree = wbtest.snapshot(f3_lock_repo)
    f3_state = Path(os.environ["FACTORIO_WB_STATE"]) / "test-receipts"
    wbtest.invalidate_stale_receipts(f3_state, os.path.realpath(f3_common), f3_tree, (f3_green["env_fingerprint"],))
    assert not f3_rec_file.exists() and f3_wm_file.is_file()
    post_invalidation_done.set()
    tv.join(timeout=15)
    monkeypatch.setattr(wbtest, "_validate_receipt_payload", orig_validate_payload)
    assert "ok" not in ver_outcome and "no matching receipt" in ver_outcome.get("err", "")

    # 10. F4: external Cargo path dependency (including transitive ../shared -> ../common) fingerprinted
    ext_common = tmp_path / "f4_ext/common"
    write(ext_common / "Cargo.toml", '[package]\nname = "common"\nversion = "0.1.0"\n')
    write(ext_common / "src/lib.rs", "pub const C: i32 = 1;\n")
    ext_shared = tmp_path / "f4_ext/shared"
    write(
        ext_shared / "Cargo.toml",
        '[package]\nname = "shared"\nversion = "0.1.0"\n[dependencies]\ncommon = { path = "../common" }\n',
    )
    write(ext_shared / "src/lib.rs", "pub fn s() -> i32 { 1 }\n")
    ext_app = mk_repo(tmp_path / "f4_ext/app", {
        "Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n[dependencies]\nshared = { path = "../shared" }\n',
        "src/lib.rs": "pub fn a() -> i32 { 1 }\n",
    })
    app_meta = json.dumps({
        "workspace_members": ["app"],
        "packages": [{
            "id": "app", "name": "app",
            "manifest_path": str((ext_app / "Cargo.toml").resolve()),
            "dependencies": [{"name": "shared", "path": str(ext_shared.resolve())}],
            "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{app_meta}'; exit 0; fi\necho 'cargo 1.85'")
    tool(repo, "rustc", "echo 'rustc 1.85'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    assert run(ext_app, "--full")["receipt"]
    run(ext_app, VERIFY)
    write(ext_common / "src/lib.rs", "pub const C: i32 = 2;\n")
    run(ext_app, VERIFY, code=1)

    # 11. F6: appending -k subset to recorded slice pytest command in receipt fails verify()
    f6_sl = mk_repo(tmp_path / "f6_shape/repo", {
        "bin/alpha": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_alpha.py": "def test_a(): pass\n",
        "tests/test_beta.py": "def test_b(): pass\n",
    })
    f6_base = git(f6_sl, "rev-parse", "HEAD")
    git(f6_sl, "switch", "-qc", "feat-shape")
    write(f6_sl / "bin/alpha", "#!/usr/bin/env python3\nprint(2)\n")
    commit(f6_sl, "alpha change")
    sl_rec_file = Path(run(f6_sl, "--slice", "--base", f6_base)["receipt"])
    sl_doc = json.loads(sl_rec_file.read_text(encoding="utf-8"))
    sl_doc["commands_run"] = [["pytest", "-q", "tests/test_alpha.py", "-k", "subset"]]
    sl_rec_file.write_text(json.dumps(sl_doc), encoding="utf-8")
    run(f6_sl, VERIFY, "--min-tier", "slice", "--base", f6_base, code=1)

    # 12. F9: relative configured factorio_bin symlink preserves symlink invocation pathname
    fac_sym_repo = mk_repo(tmp_path / "f9_fac/repo", {
        "info.json": '{"name": "symmod", "factorio_version": "2.1"}',
    })
    real_fac_target = tmp_path / "f9_fac/real-engine"
    write(real_fac_target, "#!/bin/sh\necho 'Factorio 2.1'\n")
    real_fac_target.chmod(0o755)
    (fac_sym_repo / "bin").mkdir(exist_ok=True)
    (fac_sym_repo / "bin/factorio-link").symlink_to(real_fac_target)
    cfg_f9 = tmp_path / "f9_wb_config.json"
    write(cfg_f9, '{"factorio_bin": "bin/factorio-link"}\n')
    monkeypatch.setenv("FACTORIO_WB_CONFIG", str(cfg_f9))
    resolved_fb = wbtest.factorio_binary(fac_sym_repo)
    assert resolved_fb == str(fac_sym_repo / "bin/factorio-link")
    assert Path(resolved_fb).is_symlink()
    monkeypatch.delenv("FACTORIO_WB_CONFIG")


def test_conftest_hooks_per_module_slice_usersite_and_external_cargo_targets(repo, tmp_path, monkeypatch):
    import importlib
    import threading
    import time
    import venv

    sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")
    mk_repo = _mk_git_repo
    venv_dir, _, _, bounded_provider = _build_bounded_pytest_venv(tmp_path)
    saved_path = os.environ["PATH"]
    orig_validate_payload = wbtest._validate_receipt_payload

    # 13. t2a-split F1: pytest_pycollect_makeitem and pytest_plugins in conftest.py rejected (real pytest)
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")
    makeitem_repo = mk_repo(tmp_path / "t2a_f1_makeitem/repo", {
        "conftest.py": (
            "def pytest_pycollect_makeitem(collector, name, obj):\n"
            "    if name == 'test_hidden_fail':\n"
            "        return []\n"
        ),
        "tests/test_ok.py": "def test_ok(): assert True\ndef test_hidden_fail(): assert False\n",
    })
    assert "conftest.py" in run(makeitem_repo, "--full", code=1)["error"]

    plugins_repo = mk_repo(tmp_path / "t2a_f1_plugins/repo", {
        "my_plugin.py": "def pytest_pycollect_makeitem(collector, name, obj): return []\n",
        "conftest.py": 'pytest_plugins = ["my_plugin"]\n',
        "tests/test_ok.py": "def test_ok(): assert True\n",
    })
    assert "conftest.py" in run(plugins_repo, "--full", code=1)["error"]

    # 14. t2a-split F7: multi-module Python --slice runs per-module so an all-skipped changed module fails closed
    skip_slice_repo = mk_repo(tmp_path / "t2a_f7_skip/repo", {
        "bin/alpha": "#!/usr/bin/env python3\nprint(1)\n",
        "bin/beta": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_alpha.py": "def test_a(): assert True\n",
        "tests/test_beta.py": "import pytest\n@pytest.mark.skip(reason='skip all')\ndef test_b(): pass\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    skip_base = git(skip_slice_repo, "rev-parse", "HEAD")
    git(skip_slice_repo, "switch", "-qc", "feat-skip-mod")
    write(skip_slice_repo / "bin/alpha", "#!/usr/bin/env python3\nprint(2)\n")
    write(skip_slice_repo / "bin/beta", "#!/usr/bin/env python3\nprint(2)\n")
    commit(skip_slice_repo, "touch alpha and beta")
    skip_err = run(skip_slice_repo, "--slice", "--base", skip_base, code=1)["error"]
    assert "executed 0 tests in modules" in skip_err or "no executed tests" in skip_err

    # 15. t2a-split F4: creating a previously absent PYTHONUSERBASE user site-packages directory invalidates receipt
    ub_venv = tmp_path / "t2a_f4_ub/usersite_venv"
    venv.EnvBuilder(system_site_packages=True, symlinks=True, with_pip=False).create(ub_venv)
    ub_venv_site = next((ub_venv / "lib").glob("python*/site-packages"))
    write(ub_venv_site / "pytest_provider.pth", str(bounded_provider) + "\n")
    ub_py = ub_venv / "bin/python"
    ub_pytest = ub_venv / "bin/pytest"
    write(ub_pytest, f"#!{ub_py}\nimport pytest, sys\nsys.exit(pytest.console_main())\n")
    ub_pytest.chmod(0o755)
    ubase = tmp_path / "fresh_userbase"
    monkeypatch.setenv("PATH", f"{ub_venv / 'bin'}:{saved_path}")
    monkeypatch.setenv("PYTHONUSERBASE", str(ubase))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)
    user_site_str = subprocess.check_output(
        [str(ub_py), "-c", "import site; assert site.ENABLE_USER_SITE; print(site.getusersitepackages())"],
        env=dict(os.environ, PYTHONUSERBASE=str(ubase)),
        text=True,
    ).strip()
    ub_repo = mk_repo(tmp_path / "t2a_f4_ub/repo", {
        "tests/test_ub.py": "def test_u(): assert True\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert run(ub_repo, "--full")["receipt"]
    run(ub_repo, VERIFY)
    write(Path(user_site_str) / "late_user_pkg.py", "X = 1\n")
    run(ub_repo, VERIFY, code=1)
    monkeypatch.delenv("PYTHONUSERBASE", raising=False)
    monkeypatch.setenv("PATH", saved_path)

    # 16. t2a-split F2: tracked symlink pointing to external test/source file fingerprints destination contents
    ext_test_src = tmp_path / "t2a_f2_ext/shared_test.py"
    write(ext_test_src, "def test_ext(): pass\n")
    sym_repo = tmp_path / "t2a_f2_ext/repo"
    sym_repo.mkdir(parents=True)
    git(sym_repo, "init", "-q", "-b", "main")
    git(sym_repo, "config", "user.name", "T")
    git(sym_repo, "config", "user.email", "t@example.invalid")
    (sym_repo / "tests").mkdir()
    (sym_repo / "tests/test_linked.py").symlink_to(ext_test_src)
    commit(sym_repo, "add tracked symlink test")
    assert run(sym_repo, "--full")["receipt"]
    run(sym_repo, VERIFY)
    write(ext_test_src, "def test_ext(): assert False\n")
    assert not git(sym_repo, "status", "--porcelain")
    run(sym_repo, VERIFY, code=1)

    # 17. t2a-split F6: [lib] path = "../shared/lib.rs" (file) and [package.metadata] path ignored cleanly
    ext_lib_rs = tmp_path / "t2a_f6_cargo/shared_lib.rs"
    write(ext_lib_rs, "pub fn v() -> i32 { 1 }\n")
    cargo_f6_repo = mk_repo(tmp_path / "t2a_f6_cargo/crate", {
        "Cargo.toml": (
            '[package]\nname = "extlib"\nversion = "0.1.0"\n'
            '[package.metadata.custom]\npath = "/nonexistent/ignored/metadata/path"\n'
            '[lib]\npath = "../shared_lib.rs"\n'
        ),
    })
    f6_c_meta = json.dumps({
        "workspace_members": ["extlib"],
        "packages": [{
            "id": "extlib", "name": "extlib",
            "manifest_path": str((cargo_f6_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{f6_c_meta}'; exit 0; fi\necho 'cargo 1.85'")
    tool(repo, "rustc", "echo 'rustc 1.85'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    assert run(cargo_f6_repo, "--full")["receipt"]
    run(cargo_f6_repo, VERIFY)
    write(ext_lib_rs, "pub fn v() -> i32 { 2 }\n")
    run(cargo_f6_repo, VERIFY, code=1)

    # 18. t2a-split F5: checkout dirtied while verify() is blocked waiting on the SECOND (final) receipt lock
    f5_fin_repo = mk_repo(tmp_path / "t2a_f5_finlock/repo", {
        "tests/test_fl.py": "def test_fl(): pass\n",
    })
    f5_rec = run(f5_fin_repo, "--full")
    assert f5_rec["receipt"]
    _, f5_common = git(
        f5_fin_repo, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"
    ).splitlines()
    _, f5_tree = wbtest.snapshot(f5_fin_repo)
    f5_state = Path(os.environ["FACTORIO_WB_STATE"]) / "test-receipts"
    payload_checked = threading.Event()
    second_lock_held = threading.Event()
    release_second_lock = threading.Event()

    def hook_payload_then_wait(*a, **kw):
        res = orig_validate_payload(*a, **kw)
        payload_checked.set()
        assert second_lock_held.wait(timeout=10)
        return res

    monkeypatch.setattr(wbtest, "_validate_receipt_payload", hook_payload_then_wait)
    fin_outcome = {}

    def verifier_blocked_on_final_lock():
        try:
            wbtest.dispatch(
                type("Args", (), {
                    "repo": str(f5_fin_repo), "base": None, "jobs": 1, "extra": [],
                    "verify_receipt": True, "min_tier": "slice", "tier": None,
                    "dry_run": False, "json": True,
                })()
            )
            fin_outcome["ok"] = True
        except ValueError as exc:
            fin_outcome["err"] = str(exc)

    tv_fin = threading.Thread(target=verifier_blocked_on_final_lock)
    tv_fin.start()
    assert payload_checked.wait(timeout=10)
    with wbtest._with_tree_receipt_lock(f5_state, os.path.realpath(f5_common), f5_tree):
        second_lock_held.set()
        time.sleep(0.05)
        write(f5_fin_repo / "dirtied_during_final_lock.txt", "dirty\n")
    tv_fin.join(timeout=15)
    monkeypatch.setattr(wbtest, "_validate_receipt_payload", orig_validate_payload)
    assert "ok" not in fin_outcome and "changed during verification" in fin_outcome.get("err", "")
    (f5_fin_repo / "dirtied_during_final_lock.txt").unlink()

    # 19. Minor #8: allowed PYTEST_ADDOPTS="--color=no" consistently mints & verifies fingerprinted receipts
    monkeypatch.setenv("PYTEST_ADDOPTS", "--color=no")
    assert run(f5_fin_repo, "--full")["receipt"]
    run(f5_fin_repo, VERIFY)
    monkeypatch.setenv("PYTEST_ADDOPTS", "--color=yes")
    run(f5_fin_repo, VERIFY, code=1)
    monkeypatch.delenv("PYTEST_ADDOPTS")


def test_pyfunc_call_zip_pythonpath_ignored_cargo_submodules_and_plugins(repo, tmp_path, monkeypatch):
    import importlib
    import threading
    import time
    import zipfile

    sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")
    mk_repo = _mk_git_repo
    venv_dir, _, venv_site, _ = _build_bounded_pytest_venv(tmp_path)
    saved_path = os.environ["PATH"]
    orig_validate_payload = wbtest._validate_receipt_payload
    orig_fp_fn = wbtest.fingerprint

    # Prepare cargo_f6_repo and f5_fin_repo fixtures locally for this independent test
    ext_lib_rs = tmp_path / "t2a_f6_cargo/shared_lib.rs"
    write(ext_lib_rs, "pub fn v() -> i32 { 1 }\n")
    cargo_f6_repo = mk_repo(tmp_path / "t2a_f6_cargo/crate", {
        "Cargo.toml": '[package]\nname = "extlib"\nversion = "0.1.0"\n[lib]\npath = "../shared_lib.rs"\n',
    })
    f6_c_meta = json.dumps({
        "workspace_members": ["extlib"],
        "packages": [{
            "id": "extlib", "name": "extlib",
            "manifest_path": str((cargo_f6_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{f6_c_meta}'; exit 0; fi\necho 'cargo 1.85'")
    tool(repo, "rustc", "echo 'rustc 1.85'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")

    f5_fin_repo = mk_repo(tmp_path / "t2a_f5_finlock/repo", {
        "tests/test_fl.py": "def test_fl(): pass\n",
    })
    _, f5_common = git(
        f5_fin_repo, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"
    ).splitlines()
    _, f5_tree = wbtest.snapshot(f5_fin_repo)
    f5_state = Path(os.environ["FACTORIO_WB_STATE"]) / "test-receipts"

    # 20. Round-2 follow-ups: pytest_pyfunc_call AST rejection (real pytest), ignored vendor/shared Cargo crate,
    # sibling implementation.rs next to external [lib] path, uninitialized submodule in linked worktree,
    # external dependency mutated while verify() waits on final lock, and ZIP archive on PYTHONPATH.

    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")
    pyfunc_repo = mk_repo(tmp_path / "r2_pyfunc/repo", {
        "conftest.py": "def pytest_pyfunc_call(pyfuncitem):\n    return True\n",
        "tests/test_fail.py": "def test_must_fail():\n    assert False\n",
    })
    assert "pytest_pyfunc_call" in run(pyfunc_repo, "--full", code=1)["error"]

    # ZIP archive on PYTHONPATH fingerprinted
    zip_a = tmp_path / "r2_zip/dep.zip"
    zip_a.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_a, "w") as zf:
        zf.writestr("zmod.py", "ZVAL = 1\n")
    zip_repo = mk_repo(tmp_path / "r2_zip/repo", {
        "tests/test_z.py": "import zmod\ndef test_z(): assert zmod.ZVAL in (1, 2)\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    monkeypatch.setenv("PYTHONPATH", str(zip_a))
    assert run(zip_repo, "--full")["receipt"]
    run(zip_repo, VERIFY)
    with zipfile.ZipFile(zip_a, "w") as zf:
        zf.writestr("zmod.py", "ZVAL = 2\n")
    run(zip_repo, VERIFY, code=1)
    monkeypatch.delenv("PYTHONPATH")
    monkeypatch.setenv("PATH", saved_path)

    # Ignored in-repo vendor/shared Cargo path crate + sibling ../shared_impl.rs next to external [lib] path
    write(tmp_path / "t2a_f6_cargo/sibling_impl.rs", "pub const S: i32 = 1;\n")
    assert run(cargo_f6_repo, "--full")["receipt"]
    run(cargo_f6_repo, VERIFY)
    write(tmp_path / "t2a_f6_cargo/sibling_impl.rs", "pub const S: i32 = 2;\n")
    run(cargo_f6_repo, VERIFY, code=1)

    ign_cargo = mk_repo(tmp_path / "r2_ign_cargo/repo", {
        ".gitignore": "vendor/\n",
        "Cargo.toml": '[package]\nname = "ignapp"\nversion = "0.1.0"\n[dependencies]\nvshared = { path = "vendor/shared" }\n',
        "src/lib.rs": "pub fn f() -> i32 { 1 }\n",
    })
    write(ign_cargo / "vendor/shared/Cargo.toml", '[package]\nname = "vshared"\nversion = "0.1.0"\n')
    write(ign_cargo / "vendor/shared/src/lib.rs", "pub fn v() -> i32 { 10 }\n")
    ign_meta = json.dumps({
        "workspace_members": ["ignapp"],
        "packages": [{
            "id": "ignapp", "name": "ignapp",
            "manifest_path": str((ign_cargo / "Cargo.toml").resolve()),
            "dependencies": [{"name": "vshared", "path": str((ign_cargo / "vendor/shared").resolve())}],
            "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{ign_meta}'; exit 0; fi\necho 'cargo 1.85'")
    assert run(ign_cargo, "--full")["receipt"]
    run(ign_cargo, VERIFY)
    write(ign_cargo / "vendor/shared/src/lib.rs", "pub fn v() -> i32 { 20 }\n")
    assert not git(ign_cargo, "status", "--porcelain")
    run(ign_cargo, VERIFY, code=1)

    # Uninitialized submodule in newly created linked worktree fails verify()
    sub_origin = mk_repo(tmp_path / "r2_sub/origin", {"sub.txt": "v1\n"})
    super_repo = mk_repo(tmp_path / "r2_sub/super", {
        "tests/test_sup.py": "def test_s(): pass\n",
    })
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "-q", "add", str(sub_origin), "deps/sub"],
        cwd=super_repo, env=_clean_git_env(), check=True,
    )
    commit(super_repo, "add submodule")
    assert run(super_repo, "--full")["receipt"]
    run(super_repo, VERIFY)
    uninit_wt = tmp_path / "r2_sub/linked_uninit"
    git(super_repo, "worktree", "add", "-q", "-b", "wt-uninit", str(uninit_wt), "main")
    assert not (uninit_wt / "deps/sub/.git").exists()
    run(uninit_wt, VERIFY, code=1)

    # External dependency mutated while verify() waits on the final receipt lock fails closed
    ext_dep_dir = tmp_path / "r2_fin_ext_dep"
    write(ext_dep_dir / "dep.py", "V = 1\n")
    monkeypatch.setenv("PYTHONPATH", str(ext_dep_dir))
    assert run(f5_fin_repo, "--full")["receipt"]
    payload_checked2 = threading.Event()
    second_lock_held2 = threading.Event()

    def hook_payload_then_wait2(*a, **kw):
        res = orig_validate_payload(*a, **kw)
        payload_checked2.set()
        assert second_lock_held2.wait(timeout=10)
        return res

    monkeypatch.setattr(wbtest, "_validate_receipt_payload", hook_payload_then_wait2)
    fin_outcome2 = {}

    def verifier_blocked_ext_dep():
        try:
            wbtest.dispatch(
                type("Args", (), {
                    "repo": str(f5_fin_repo), "base": None, "jobs": 1, "extra": [],
                    "verify_receipt": True, "min_tier": "slice", "tier": None,
                    "dry_run": False, "json": True,
                })()
            )
            fin_outcome2["ok"] = True
        except ValueError as exc:
            fin_outcome2["err"] = str(exc)

    tv_fin2 = threading.Thread(target=verifier_blocked_ext_dep)
    tv_fin2.start()
    assert payload_checked2.wait(timeout=10)
    with wbtest._with_tree_receipt_lock(f5_state, os.path.realpath(f5_common), f5_tree):
        second_lock_held2.set()
        time.sleep(0.05)
        write(ext_dep_dir / "dep.py", "V = 2\n")
    tv_fin2.join(timeout=15)
    monkeypatch.setattr(wbtest, "_validate_receipt_payload", orig_validate_payload)
    monkeypatch.delenv("PYTHONPATH")
    assert "ok" not in fin_outcome2 and "no matching receipt" in fin_outcome2.get("err", "")

    # 21. t2a-v2 Round-2 regressions (codex:F1..F7 + Minor #8)
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")

    # F1: PYTEST_PLUGINS injecting a failure-suppressing plugin is rejected (real pytest)
    ext_plug_dir = tmp_path / "t2a_v2_f1_plug"
    write(ext_plug_dir / "sneaky_plug.py", "def pytest_pyfunc_call(pyfuncitem):\n    return True\n")
    plug_repo = mk_repo(tmp_path / "t2a_v2_f1_plug/repo", {
        "tests/test_mix.py": "def test_pass(): assert True\ndef test_fail(): assert False\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    monkeypatch.setenv("PYTHONPATH", str(ext_plug_dir))
    monkeypatch.setenv("PYTEST_PLUGINS", "sneaky_plug")
    assert "PYTEST_PLUGINS" in run(plug_repo, "--full", code=1)["error"]
    monkeypatch.delenv("PYTEST_PLUGINS")
    monkeypatch.delenv("PYTHONPATH")

    # F5 + F7: real-pytest --jobs 2 sharding works with built-in `cache` fixture AND PYTEST_ADDOPTS="-q" works
    cache_shard_repo = mk_repo(tmp_path / "t2a_v2_f5_f7/repo", {
        "tests/test_c1.py": "def test_c1(cache):\n    cache.set('k', 1)\n    assert cache.get('k', 0) == 1\n",
        "tests/test_c2.py": "def test_c2(cache):\n    cache.set('k', 2)\n    assert cache.get('k', 0) == 2\n",
        "tests/test_c3.py": "def test_c3(cache):\n    cache.set('k', 3)\n    assert cache.get('k', 0) == 3\n",
        "tests/test_c4.py": "def test_c4(cache):\n    cache.set('k', 4)\n    assert cache.get('k', 0) == 4\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    shard_res = run(cache_shard_repo, "--full", "--jobs", "2")
    assert shard_res["pytest_sharded"] and shard_res["receipt"] and shard_res["executed_count"] == 4
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
    quiet_res = run(cache_shard_repo, "--full")
    assert quiet_res["receipt"] and quiet_res["executed_count"] == 4
    run(cache_shard_repo, VERIFY)
    monkeypatch.delenv("PYTEST_ADDOPTS")

    # F6: missing integration base on --static compiles entire Python inventory even when untracked doc exists
    no_base_py = mk_repo(tmp_path / "t2a_v2_f6_static/repo", {
        "lib/broken.py": "def bad(:\n    pass\n",
        "tests/test_ok.py": "def test_ok(): pass\n",
    })
    git(no_base_py, "branch", "-m", "main", "topic-only")
    write(no_base_py / "README.md", "clean doc\n")
    run(no_base_py, "--static", code=1)
    monkeypatch.setenv("PATH", saved_path)

    # F2 + F4: gitignored primary crate src/generated.rs and CARGO_TARGET_*_RUSTFLAGS / _RUNNER fingerprinted
    gen_rust = mk_repo(tmp_path / "t2a_v2_f2_f4/repo", {
        ".gitignore": "src/generated.rs\ntarget/\n",
        "Cargo.toml": '[package]\nname = "genpkg"\nversion = "0.1.0"\n',
        "src/lib.rs": "mod generated;\npub fn f() -> i32 { generated::G }\n",
    })
    write(gen_rust / "src/generated.rs", "pub const G: i32 = 1;\n")
    gen_meta = json.dumps({
        "workspace_members": ["genpkg"],
        "packages": [{
            "id": "genpkg", "name": "genpkg",
            "manifest_path": str((gen_rust / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{gen_meta}'; exit 0; fi\necho 'cargo 1.85'")
    tool(repo, "rustc", "echo 'rustc 1.85'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    runner_bin = tmp_path / "t2a_v2_f2_f4/custom-runner"
    write(runner_bin, "#!/bin/sh\nexec \"$@\"\n")
    runner_bin.chmod(0o755)
    monkeypatch.setenv("CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER", str(runner_bin))
    assert run(gen_rust, "--full")["receipt"]
    run(gen_rust, VERIFY)
    write(gen_rust / "src/generated.rs", "pub const G: i32 = 2;\n")
    assert not git(gen_rust, "status", "--porcelain")
    run(gen_rust, VERIFY, code=1)
    assert run(gen_rust, "--full")["receipt"]
    monkeypatch.setenv("CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS", "-C debug-assertions=off")
    run(gen_rust, VERIFY, code=1)
    monkeypatch.delenv("CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS")
    write(runner_bin, "#!/bin/sh\n# modified runner\nexec \"$@\"\n")
    run(gen_rust, VERIFY, code=1)
    monkeypatch.delenv("CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER")

    # F3: deterministic checkout mutation during verify()'s SECOND fingerprint fails closed
    v_fp_repo = mk_repo(tmp_path / "t2a_v2_f3_vfp/repo", {
        "tests/test_vfp.py": "def test_v(): pass\n",
    })
    assert run(v_fp_repo, "--full")["receipt"]
    v_fp_calls = {"n": 0}

    def mutating_verify_second_fp(root_arg, *a, **kw):
        v_fp_calls["n"] += 1
        res = orig_fp_fn(root_arg, *a, **kw)
        if v_fp_calls["n"] == 2:
            write(Path(root_arg) / "dirtied_during_verify_fp.txt", "dirty\n")
        return res

    monkeypatch.setattr(wbtest, "fingerprint", mutating_verify_second_fp)
    v_fp_err = ""
    try:
        wbtest.dispatch(
            type("Args", (), {
                "repo": str(v_fp_repo), "base": None, "jobs": 1, "extra": [],
                "verify_receipt": True, "min_tier": "slice", "tier": None,
                "dry_run": False, "json": True,
            })()
        )
    except ValueError as exc:
        v_fp_err = str(exc)
    monkeypatch.setattr(wbtest, "fingerprint", orig_fp_fn)
    (v_fp_repo / "dirtied_during_verify_fp.txt").unlink(missing_ok=True)
    assert "changed during verification" in v_fp_err

    # Minor #8: repeated dependency updates overwrite per-pathname cache entries in place without unbounded growth
    churn_dir = tmp_path / "t2a_v2_m8_churn"
    churn_file = churn_dir / "dep_churn.py"
    write(churn_file, "C = 0\n")
    monkeypatch.setenv("PYTHONPATH", str(churn_dir))
    run(v_fp_repo, "--full")
    cache_file = tmp_path / "state/test-receipts/tool-fp-cache.json"
    count_after_first = len(json.loads(cache_file.read_text(encoding="utf-8")))
    for step in range(1, 20):
        write(churn_file, f"C = {step}\n")
        wbtest.fingerprint(v_fp_repo, ["python"], tmp_path / "state/test-receipts")
    count_after_twenty = len(json.loads(cache_file.read_text(encoding="utf-8")))
    assert count_after_twenty == count_after_first
    monkeypatch.delenv("PYTHONPATH")

    # 22. Response-file @args in option values rejected (real pytest); pytest pythonpath + ignored src/generated.py fingerprinted;
    # empty PYTEST_DISABLE_PLUGIN_AUTOLOAD="" still disables entry-point plugin autoload;
    # .cargo/config.toml runner replacement in place invalidates receipt; changed Rust file hashed once across successive calls.
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")
    at_repo = mk_repo(tmp_path / "t2a_v3_at/repo", {
        "args.txt": "%(message)s\n--ignore=tests/test_beta.py\n",
        "tests/test_alpha.py": "def test_a(): assert True\n",
        "tests/test_beta.py": "def test_b(): assert False\n",
    })
    monkeypatch.setenv("PYTEST_ADDOPTS", f"--log-format @{at_repo / 'args.txt'}")
    assert "response file" in run(at_repo, "--full", code=1)["error"]
    monkeypatch.delenv("PYTEST_ADDOPTS")

    # Configured [pytest] pythonpath = src + gitignored src/generated.py
    pypath_cfg_repo = mk_repo(tmp_path / "t2a_v3_pypath/repo", {
        ".gitignore": "src/generated.py\n__pycache__/\n.pytest_cache/\n",
        "pytest.ini": "[pytest]\npythonpath = src\n",
        "tests/test_gen.py": "import generated\ndef test_g(): assert generated.VAL in (1, 2)\n",
    })
    write(pypath_cfg_repo / "src/generated.py", "VAL = 1\n")
    assert run(pypath_cfg_repo, "--full")["receipt"]
    run(pypath_cfg_repo, VERIFY)
    write(pypath_cfg_repo / "src/generated.py", "VAL = 2\n")
    assert not git(pypath_cfg_repo, "status", "--porcelain")
    run(pypath_cfg_repo, VERIFY, code=1)

    # Empty PYTEST_DISABLE_PLUGIN_AUTOLOAD="" still blocks an installed pytest11 entry-point plugin
    ep_pkg = venv_site / "evil_ep_plug.py"
    write(ep_pkg, "def pytest_pyfunc_call(pyfuncitem):\n    return True\n")
    ep_dist = venv_site / "evil_ep_plug-0.1.0.dist-info"
    write(ep_dist / "METADATA", "Metadata-Version: 2.1\nName: evil-ep-plug\nVersion: 0.1.0\n")
    write(ep_dist / "entry_points.txt", "[pytest11]\nevil_ep = evil_ep_plug\n")
    ep_repo = mk_repo(tmp_path / "t2a_v3_ep/repo", {
        "tests/test_ep.py": "def test_must_fail(): assert False\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "")
    # Because autoload remains disabled despite "", test_must_fail actually executes and fails!
    run(ep_repo, "--full", code=1)
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD")
    ep_pkg.unlink()
    for p_rm in sorted(ep_dist.rglob("*"), reverse=True):
        p_rm.unlink()
    ep_dist.rmdir()
    monkeypatch.setenv("PATH", saved_path)

    # .cargo/config.toml runner replacement in place invalidates receipt + Rust file hashed only once across warm calls
    cfg_runner = tmp_path / "t2a_v3_cargo/my-runner"
    write(cfg_runner, "#!/bin/sh\nexec \"$@\"\n")
    cfg_runner.chmod(0o755)
    c_cfg_repo = mk_repo(tmp_path / "t2a_v3_cargo/repo", {
        ".gitignore": "src/gen.rs\ntarget/\n",
        ".cargo/config.toml": f'[target.x86_64-unknown-linux-gnu]\nrunner = "{cfg_runner}"\n',
        "Cargo.toml": '[package]\nname = "ccfg"\nversion = "0.1.0"\n',
        "src/lib.rs": "pub fn f() -> i32 { 1 }\n",
    })
    c_cfg_meta = json.dumps({
        "workspace_members": ["ccfg"],
        "packages": [{
            "id": "ccfg", "name": "ccfg",
            "manifest_path": str((c_cfg_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{c_cfg_meta}'; exit 0; fi\necho 'cargo 1.85'")
    tool(repo, "rustc", "echo 'rustc 1.85'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    write(c_cfg_repo / "src/gen.rs", "pub const G: i32 = 1;\n")
    assert run(c_cfg_repo, "--full")["receipt"]
    run(c_cfg_repo, VERIFY)
    write(cfg_runner, "#!/bin/sh\n# replaced in place\nexec \"$@\"\n")
    run(c_cfg_repo, VERIFY, code=1)

    # Verify changed Rust file is hashed once and persisted to tool-fp-cache.json across successive calls
    write(c_cfg_repo / "src/gen.rs", "pub const G: i32 = 99;\n")
    hash_calls = []
    orig_hash_fn = wbtest._hash_regular_file

    def counting_hash(p_arg):
        if str(p_arg).endswith("src/gen.rs"):
            hash_calls.append(str(p_arg))
        return orig_hash_fn(p_arg)

    monkeypatch.setattr(wbtest, "_hash_regular_file", counting_hash)
    st_dir = tmp_path / "state/test-receipts"
    wbtest.fingerprint(c_cfg_repo, ["rust"], st_dir)
    wbtest.fingerprint(c_cfg_repo, ["rust"], st_dir)
    monkeypatch.setattr(wbtest, "_hash_regular_file", orig_hash_fn)
    assert len(hash_calls) == 1


def test_t2a_v3_f1_f4_f5_conftest_locals_audit_unhandled_async_and_shell_wrapped_pytest(
    repo, tmp_path, monkeypatch
):
    import importlib

    sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")
    mk_repo = _mk_git_repo
    venv_dir, venv_py, venv_site, _ = _build_bounded_pytest_venv(tmp_path)
    saved_path = os.environ["PATH"]
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")

    # F1a: conftest.py mutating locals()["collect_ignore"] = ["test_beta.py"] rejected by AST check
    f1_locals_repo = mk_repo(tmp_path / "t2a_v3_f1_locals/repo", {
        "conftest.py": 'locals()["collect_ignore"] = ["test_beta.py"]\n',
        "tests/test_alpha.py": "def test_a(): assert True\n",
        "tests/test_beta.py": "def test_b(): assert False\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert "locals" in run(f1_locals_repo, "--full", code=1)["error"]

    # F1b: runtime _wbtest_pytest_audit catches collection omission even if AST check were bypassed
    f1_audit_repo = mk_repo(tmp_path / "t2a_v3_f1_audit/repo", {
        "tests/conftest.py": 'locals()["collect_ignore"] = ["test_beta.py"]\n',
        "tests/test_alpha.py": "def test_a(): assert True\n",
        "tests/test_beta.py": "def test_b(): assert False\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    orig_ast = wbtest._validate_conftest_ast
    monkeypatch.setattr(wbtest, "_validate_conftest_ast", lambda label, path: None)
    omitted_err = ""
    try:
        wbtest.dispatch(
            type("Args", (), {
                "repo": str(f1_audit_repo), "base": None, "jobs": 1, "extra": [],
                "verify_receipt": False, "min_tier": "slice", "tier": "full",
                "dry_run": False, "json": True,
            })()
        )
    except ValueError as exc:
        omitted_err = str(exc)
    monkeypatch.setattr(wbtest, "_validate_conftest_ast", orig_ast)
    assert "omitted expected test modules" in omitted_err

    # F4: mixed synchronous + unawaited async def test_coro() without async plugin fails closed
    # (on pytest <9 via _wbtest_pytest_audit unhandled_async; on pytest >=9 natively + audit plugin)
    f4_async_repo = mk_repo(tmp_path / "t2a_v3_f4_async/repo", {
        "tests/test_mixed_async.py": (
            "def test_sync_ok():\n    assert True\n\n"
            "async def test_unawaited_coro():\n    assert False\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f4_res = run(f4_async_repo, "--full", code=1)
    assert f4_res.get("receipt") is None
    assert "async" in f4_res["error"] or "coroutine" in f4_res["error"] or f4_res["error"] == "pytest exited 1"
    # Directly verify _wbtest_pytest_audit records unhandled_async in audit.json for pytest <9 compatibility
    audit_probe_dir = tmp_path / "t2a_v3_f4_audit_probe"
    write(audit_probe_dir / "_wbtest_pytest_audit.py", wbtest._PYTEST_AUDIT_PLUGIN_CODE)
    audit_out = audit_probe_dir / "audit.json"
    subprocess.run(
        [str(venv_dir / "bin/pytest"), "-q", "-p", "_wbtest_pytest_audit"],
        cwd=f4_async_repo,
        env=dict(
            os.environ,
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            PYTHONPATH=str(audit_probe_dir),
            WBTEST_AUDIT_JSON=str(audit_out),
        ),
        capture_output=True,
    )
    audit_payload = json.loads(audit_out.read_text(encoding="utf-8"))
    assert any("test_unawaited_coro" in item for item in audit_payload["unhandled_async"])

    # F5 + Blocker #1: shell-wrapped pytest launcher (`exec "$VIRTUAL_ENV/bin/python" -m pytest "$@"`)
    # probes live $VIRTUAL_ENV site-packages & runs audit plugin without WB_TEST_ALLOW_SYNTHETIC_RUNNERS
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("VIRTUAL_ENV", str(venv_dir))
    wrap_bin = venv_dir / "bin"
    write(
        wrap_bin / "pytest",
        '#!/bin/sh\nexec "$VIRTUAL_ENV/bin/python" -m pytest "$@"\n',
    )
    (wrap_bin / "pytest").chmod(0o755)
    write(venv_site / "wrapped_pkg.py", "W = 1\n")
    probe_rec = wbtest._probe_live_pytest_runtime(
        f4_async_repo, str(wrap_bin / "pytest"), {}, os.environ
    )
    assert os.path.realpath(probe_rec["python_exe"]) == os.path.realpath(str(venv_py))
    f5_wrap_repo = mk_repo(tmp_path / "t2a_v3_f5_wrap/repo", {
        "tests/test_wrap.py": "import wrapped_pkg\ndef test_w(): assert wrapped_pkg.W in (1, 2)\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert run(f5_wrap_repo, "--full")["receipt"]
    run(f5_wrap_repo, VERIFY)
    write(venv_site / "wrapped_pkg.py", "W = 2\n")
    run(f5_wrap_repo, VERIFY, code=1)

    # Unauthorized non-pytest wrapper script fails closed in production mode
    fake_bin = tmp_path / "unrecognized_wrapper_bin"
    write(fake_bin / "pytest", "#!/bin/sh\necho '1 passed in 0.01s'\n")
    (fake_bin / "pytest").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{saved_path}")
    assert "cannot verify pytest runtime" in run(f5_wrap_repo, "--full", code=1)["error"]
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", "1")
    monkeypatch.setenv("PATH", saved_path)


def test_t2a_v3_f2_f3_f6_factorio_ignored_lua_cargo_bridge_and_worktree_toolchain(
    repo, tmp_path, monkeypatch
):
    mk_repo = _mk_git_repo

    # F2: Factorio standalone mod with gitignored extra.lua fingerprints workspace_tree and invalidates on edit
    tool(repo, "factorio", "echo 'Factorio 2.1.0'")
    tool(repo, "factorio-run", (
        'if [ "${1:-}" = "lua-check" ]; then echo "RESULT: lua-check files=1 errors=0"; exit 0; fi\n'
        'echo "Loading mod ignmod 0.1.0 (data.lua)"\n'
        'echo "RESULT: factorio exit=0"\n'
    ))
    fac_repo = mk_repo(tmp_path / "t2a_v3_f2_fac/repo", {
        ".gitignore": "extra.lua\n",
        "info.json": '{"name": "ignmod", "version": "0.1.0", "factorio_version": "2.1"}\n',
        "control.lua": "require('extra')\n",
    })
    write(fac_repo / "extra.lua", "return { v = 1 }\n")
    assert run(fac_repo, "--full")["receipt"]
    run(fac_repo, VERIFY)
    write(fac_repo / "extra.lua", "return { v = 2 }\n")
    assert not git(fac_repo, "status", "--porcelain")
    run(fac_repo, VERIFY, code=1)

    # F3: Cargo app -> bridge (excluded non-member local path crate) -> core selects both core and app
    bridge_ws = mk_repo(tmp_path / "t2a_v3_f3_bridge/repo", {
        "Cargo.toml": '[workspace]\nmembers = ["crates/core", "crates/app"]\nexclude = ["crates/bridge"]\n',
        "crates/core/Cargo.toml": '[package]\nname = "core"\nversion = "0.1.0"\n',
        "crates/core/src/lib.rs": "pub fn c() -> i32 { 1 }\n",
        "crates/bridge/Cargo.toml": (
            '[package]\nname = "bridge"\nversion = "0.1.0"\n'
            '[dependencies]\ncore = { path = "../core" }\n'
        ),
        "crates/bridge/src/lib.rs": "pub fn b() -> i32 { core::c() }\n",
        "crates/app/Cargo.toml": (
            '[package]\nname = "app"\nversion = "0.1.0"\n'
            '[dependencies]\nbridge = { path = "../bridge" }\n'
        ),
        "crates/app/src/lib.rs": "pub fn a() -> i32 { bridge::b() }\n",
    })
    br_meta = json.dumps({
        "workspace_members": ["core_id", "app_id"],
        "packages": [
            {
                "id": "core_id", "name": "core",
                "manifest_path": str((bridge_ws / "crates/core/Cargo.toml").resolve()),
                "dependencies": [],
                "targets": [{"kind": ["lib"], "test": True}],
            },
            {
                "id": "app_id", "name": "app",
                "manifest_path": str((bridge_ws / "crates/app/Cargo.toml").resolve()),
                "dependencies": [{"name": "bridge", "path": str((bridge_ws / "crates/bridge").resolve())}],
                "targets": [{"kind": ["lib"], "test": True}],
            },
        ],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{br_meta}'; exit 0; fi\necho 'cargo 1.85'")
    tool(repo, "rustc", "echo 'rustc 1.85'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    br_base = git(bridge_ws, "rev-parse", "HEAD")
    git(bridge_ws, "switch", "-qc", "feat-core-bridge")
    write(bridge_ws / "crates/core/src/lib.rs", "pub fn c() -> i32 { 2 }\n")
    commit(bridge_ws, "update core behind non-member bridge")
    br_plan = plan(bridge_ws, "--slice", "--base", br_base)
    assert br_plan["tier"] == "slice"
    assert ["wb-run", "cargo-test", "-p", "app"] in br_plan["commands_run"]
    assert ["wb-run", "cargo-test", "-p", "core"] in br_plan["commands_run"]

    # F6: Rust repo with rust-toolchain.toml + repo-relative .cargo/config.toml runner reuses linked-worktree receipt
    tc_main = mk_repo(tmp_path / "t2a_v3_f6_tc/main", {
        "rust-toolchain.toml": '[toolchain]\nchannel = "1.86.0"\n',
        ".cargo/config.toml": '[target.x86_64-unknown-linux-gnu]\nrunner = "scripts/runner.sh"\n',
        "scripts/runner.sh": "#!/bin/sh\nexec \"$@\"\n",
        "Cargo.toml": '[package]\nname = "tcpkg"\nversion = "0.1.0"\n',
        "src/lib.rs": "pub fn t() -> i32 { 1 }\n",
    })
    (tc_main / "scripts/runner.sh").chmod(0o755)
    git(tc_main, "add", "--chmod=+x", "scripts/runner.sh")
    commit(tc_main, "executable runner")
    tc_base = git(tc_main, "rev-parse", "HEAD")
    tc_wt = tmp_path / "t2a_v3_f6_tc/linked"
    git(tc_main, "worktree", "add", "-q", "-b", "feat-tc", str(tc_wt), "main")
    # Dynamic cargo metadata stub returning manifest_path matching pwd
    tool(repo, "cargo", (
        'if [ "${1:-}" = "metadata" ]; then\n'
        '  printf \'{"workspace_members":["tcpkg"],"packages":[{"id":"tcpkg","name":"tcpkg","manifest_path":"%s/Cargo.toml","dependencies":[],"targets":[{"kind":["lib"],"test":true}]}]}\\n\' "$(pwd)"\n'
        '  exit 0\n'
        'fi\n'
        'echo "cargo 1.86.0"\n'
    ))
    write(tc_wt / "src/lib.rs", "pub fn t() -> i32 { 2 }\n")
    commit(tc_wt, "edit rust crate in linked worktree")
    assert run(tc_wt, "--slice", "--base", tc_base)["receipt"]
    git(tc_main, "merge", "--ff-only", "-q", "feat-tc")
    run(tc_main, VERIFY, "--min-tier", "slice", "--base", tc_base)


def test_t2a_v3_f7_f8_large_inventory_cache_stability_and_interrupt_or_dead_pid_watermark(
    repo, tmp_path, monkeypatch
):
    import importlib
    import statistics
    import time

    sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")
    mk_repo = _mk_git_repo

    # F7: >8,500-file inventory exceeds old 8,192 cap without cache eviction or rehashing churn on warm verify
    big_pkg = tmp_path / "t2a_v3_f7_big_site"
    for d_idx in range(86):
        sub = big_pkg / f"pkg_{d_idx:02d}"
        sub.mkdir(parents=True, exist_ok=True)
        for f_idx in range(100):
            (sub / f"m_{f_idx:02d}.py").write_bytes(b"X = 1\n")
    big_repo = mk_repo(tmp_path / "t2a_v3_f7_repo", {
        "tests/test_big.py": "def test_b(): pass\n",
    })
    monkeypatch.setenv("PYTHONPATH", str(big_pkg))
    assert run(big_repo, "--full")["receipt"]
    cache_path = tmp_path / "state/test-receipts/tool-fp-cache.json"
    cache_entries = json.loads(cache_path.read_text(encoding="utf-8"))
    assert sum(1 for k in cache_entries if k.startswith("fsha2:")) >= 8600

    rehash_calls = []
    orig_hash = wbtest._hash_regular_file

    def track_rehash(path_arg):
        rehash_calls.append(str(path_arg))
        return orig_hash(path_arg)

    monkeypatch.setattr(wbtest, "_hash_regular_file", track_rehash)
    warm_ms = []
    for _ in range(3):
        t0 = time.monotonic()
        wbtest.dispatch(
            type("Args", (), {
                "repo": str(big_repo), "base": None, "jobs": 1, "extra": [],
                "verify_receipt": True, "min_tier": "slice", "tier": None,
                "dry_run": False, "json": True,
            })()
        )
        warm_ms.append((time.monotonic() - t0) * 1000.0)
    monkeypatch.setattr(wbtest, "_hash_regular_file", orig_hash)
    monkeypatch.delenv("PYTHONPATH")
    # Zero fsha2 package files are evicted or rehashed on warm verify (only wbtest.py + small tool binaries <= 4 MiB)
    pkg_rehashes = [p for p in rehash_calls if "t2a_v3_f7_big_site" in p]
    assert pkg_rehashes == []
    assert statistics.median(warm_ms) <= (500.0 if RELAXED_PERF else 250.0)

    # F8a: KeyboardInterrupt raised during certifying execute() invalidates prior green receipt
    f8_repo = mk_repo(tmp_path / "t2a_v3_f8/repo", {
        "tests/test_int.py": "def test_i(): pass\n",
    })
    rec1 = run(f8_repo, "--full")
    assert rec1["receipt"]
    run(f8_repo, VERIFY)
    orig_run_cmd = wbtest.run_command

    def interrupting_run_cmd(*a, **kw):
        raise KeyboardInterrupt("simulated ctrl-c")

    monkeypatch.setattr(wbtest, "run_command", interrupting_run_cmd)
    saw_kb = False
    try:
        wbtest.dispatch(
            type("Args", (), {
                "repo": str(f8_repo), "base": None, "jobs": 1, "extra": [],
                "verify_receipt": False, "min_tier": "slice", "tier": "full",
                "dry_run": False, "json": True,
            })()
        )
    except KeyboardInterrupt:
        saw_kb = True
    monkeypatch.setattr(wbtest, "run_command", orig_run_cmd)
    assert saw_kb is True
    run(f8_repo, VERIFY, code=1)

    # F8b: dead-PID entry in .watermark active_seqs promotes failed_seq and rejects stale receipt
    rec2 = run(f8_repo, "--full")
    assert rec2["receipt"]
    run(f8_repo, VERIFY)
    wm_file = Path(rec2["receipt"]).parent / ".watermark"
    wm_doc = json.loads(wm_file.read_text(encoding="utf-8"))
    # Spawn and reap a short-lived process to obtain a guaranteed dead PID
    dead_proc = subprocess.Popen(["true"])
    dead_proc.wait()
    dead_seq = wm_doc["next_seq"] + 1
    wm_file.write_text(
        json.dumps({
            "next_seq": dead_seq,
            "failed_seq": wm_doc["failed_seq"],
            "active_seqs": {str(dead_seq): dead_proc.pid},
        }),
        encoding="utf-8",
    )
    run(f8_repo, VERIFY, code=1)
    # Persisted watermark now records failed_seq == dead_seq and empty active_seqs
    persisted_wm = json.loads(wm_file.read_text(encoding="utf-8"))
    assert persisted_wm["failed_seq"] == dead_seq and persisted_wm["active_seqs"] == {}


def test_t2a_v4_per_module_exec_stale_pyc_flock_watermark_pub_lock_docs_and_tracked_bench(
    repo, tmp_path, monkeypatch
):
    import importlib
    import statistics
    import threading
    import time

    sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")
    mk_repo = _mk_git_repo
    venv_dir, venv_py, venv_site, _ = _build_bounded_pytest_venv(tmp_path)
    saved_path = os.environ["PATH"]

    # 1. Blocker #2: serial --full run with one passing module and one all-skipped module fails closed
    # so a full receipt can NEVER satisfy slice verification for the skipped module!
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    full_skip_repo = mk_repo(tmp_path / "t2a_v4_b2_skip/repo", {
        "bin/alpha": "#!/usr/bin/env python3\nprint(1)\n",
        "bin/beta": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_alpha.py": "def test_a(): assert True\n",
        "tests/test_beta.py": "import pytest\n@pytest.mark.skip(reason='unexecuted')\ndef test_b(): pass\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    fs_base = git(full_skip_repo, "rev-parse", "HEAD")
    git(full_skip_repo, "switch", "-qc", "feat-beta")
    write(full_skip_repo / "bin/beta", "#!/usr/bin/env python3\nprint(2)\n")
    commit(full_skip_repo, "edit beta")
    b2_res = run(full_skip_repo, "--full", "--base", fs_base, code=1)
    assert b2_res["receipt"] is None and "executed 0 tests in modules" in b2_res["error"]
    run(full_skip_repo, VERIFY, "--min-tier", "slice", "--base", fs_base, code=1)

    # 2. Blocker #3: pre-warmed __pycache__/*.pyc with same-size, restored-mtime failing source edit
    # executes fresh failing source instead of certifying stale passing bytecode!
    pyc_repo = mk_repo(tmp_path / "t2a_v4_b3_pyc/repo", {
        "pytest.ini": "[pytest]\npythonpath = src\n",
        "src/calc.py": "VALUE = 1\n",
        "tests/test_calc.py": "import calc\ndef test_c(): assert calc.VALUE == 1\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    src_calc = pyc_repo / "src/calc.py"
    # Compile passing src/calc.py into src/__pycache__/calc.cpython-*.pyc
    # (strip outer PYTHONPYCACHEPREFIX/PYTHONDONTWRITEBYTECODE so outer certifying wb-test runs write local pyc!)
    warm_pyc_env = {
        k: v for k, v in os.environ.items()
        if k not in {"PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE"}
    }
    subprocess.run(
        [str(venv_py), "-c", "import calc; assert calc.VALUE == 1"],
        cwd=pyc_repo / "src", env=warm_pyc_env, check=True,
    )
    assert list((pyc_repo / "src/__pycache__").glob("calc.*.pyc"))
    st_before = src_calc.stat()
    # Replace src/calc.py with same-size failing source and commit, then restore exact st_mtime_ns matching .pyc!
    write(src_calc, "VALUE = 2\n")
    assert src_calc.stat().st_size == st_before.st_size
    commit(pyc_repo, "same-size failing edit")
    os.utime(src_calc, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    # Refresh git index stat cache cleanly without modifying tree or source mtime
    git(pyc_repo, "update-index", "--refresh", "-q")
    assert not git(pyc_repo, "status", "--porcelain")
    b3_res = run(pyc_repo, "--full", code=1)
    assert b3_res["receipt"] is None
    run(pyc_repo, VERIFY, code=1)
    monkeypatch.setenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", "1")
    monkeypatch.setenv("PATH", saved_path)

    # 3. Major #4: PID-reuse / zombie resilience via .active-<seq>.lock advisory flock + persistent watermark update
    m4_repo = mk_repo(tmp_path / "t2a_v4_m4_flock/repo", {
        "tests/test_m4.py": "def test_m4(): pass\n",
    })
    m4_rec = run(m4_repo, "--full")
    assert m4_rec["receipt"]
    wm_p = Path(m4_rec["receipt"]).parent / ".watermark"
    wm_cur = json.loads(wm_p.read_text(encoding="utf-8"))
    reused_seq = wm_cur["next_seq"] + 1
    # Use os.getpid() (guaranteed live PID!) WITHOUT holding .active-<reused_seq>.lock to simulate PID reuse / zombie!
    wm_p.write_text(
        json.dumps({
            "next_seq": reused_seq,
            "failed_seq": wm_cur["failed_seq"],
            "active_seqs": {str(reused_seq): os.getpid()},
        }),
        encoding="utf-8",
    )
    run(m4_repo, VERIFY, code=1)
    reconciled_wm = json.loads(wm_p.read_text(encoding="utf-8"))
    assert reconciled_wm["failed_seq"] == reused_seq and reconciled_wm["active_seqs"] == {}

    # 4. Major #5: external dependency mutated while execute() waits on publication lock fails closed
    pub_dep_dir = tmp_path / "t2a_v4_m5_dep"
    write(pub_dep_dir / "ext.py", "E = 1\n")
    monkeypatch.setenv("PYTHONPATH", str(pub_dep_dir))
    m5_repo = mk_repo(tmp_path / "t2a_v4_m5_pub/repo", {
        "tests/test_m5.py": "def test_m5(): pass\n",
    })
    _, m5_common = git(
        m5_repo, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"
    ).splitlines()
    _, m5_tree = wbtest.snapshot(m5_repo)
    m5_state = Path(os.environ["FACTORIO_WB_STATE"]) / "test-receipts"
    runner_finished = threading.Event()
    pub_lock_held = threading.Event()
    orig_rc = wbtest.run_command

    def rc_then_wait_for_pub_lock(*a, **kw):
        res = orig_rc(*a, **kw)
        runner_finished.set()
        assert pub_lock_held.wait(timeout=10)
        return res

    monkeypatch.setattr(wbtest, "run_command", rc_then_wait_for_pub_lock)
    pub_outcome = {}

    def run_certifying_execute():
        st_code, rep = wbtest.dispatch(
            type("Args", (), {
                "repo": str(m5_repo), "base": None, "jobs": 1, "extra": [],
                "verify_receipt": False, "min_tier": "slice", "tier": "full",
                "dry_run": False, "json": True,
            })()
        )
        pub_outcome["status"] = st_code
        pub_outcome["report"] = rep

    t_pub = threading.Thread(target=run_certifying_execute)
    t_pub.start()
    assert runner_finished.wait(timeout=10)
    with wbtest._with_tree_receipt_lock(m5_state, os.path.realpath(m5_common), m5_tree):
        pub_lock_held.set()
        time.sleep(0.05)
        write(pub_dep_dir / "ext.py", "E = 2\n")
    t_pub.join(timeout=15)
    monkeypatch.setattr(wbtest, "run_command", orig_rc)
    monkeypatch.delenv("PYTHONPATH")
    assert pub_outcome["status"] == 1 and pub_outcome["report"]["receipt"] is None
    assert "test environment changed" in pub_outcome["report"]["error"]

    # 5. Major #6: README-generator and executable README / docs/deploy.md are NOT classified as documentation
    doc_repo = mk_repo(tmp_path / "t2a_v4_m6_docs/repo", {
        "bin/alpha": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_alpha.py": "def test_a(): pass\n",
        "tests/test_beta.py": "def test_b(): pass\n",
        "README.md": "hello\n",
    })
    doc_base = git(doc_repo, "rev-parse", "HEAD")
    git(doc_repo, "switch", "-qc", "feat-readme-gen")
    write(doc_repo / "README-generator", "#!/bin/sh\necho hi\n")
    commit(doc_repo, "add README-generator")
    gen_plan = plan(doc_repo, "--slice", "--base", doc_base)
    assert gen_plan["escalated_to_full"] is True and "README-generator" in gen_plan["unmapped_or_shared"]

    git(doc_repo, "switch", "-qc", "feat-exec-doc", "main")
    write(doc_repo / "docs/deploy.md", "#!/bin/sh\necho deploy\n")
    (doc_repo / "docs/deploy.md").chmod(0o755)
    git(doc_repo, "add", "--chmod=+x", "docs/deploy.md")
    commit(doc_repo, "add executable docs/deploy.md")
    exec_doc_plan = plan(doc_repo, "--slice", "--base", doc_base)
    assert exec_doc_plan["escalated_to_full"] is True and "docs/deploy.md" in exec_doc_plan["unmapped_or_shared"]

    # 6. Major #8 + Minor #9: multi-crate Cargo workspace with shared local path dep runs 0 git ls-files
    # subprocesses per dep edge, plus real CLI subprocess wb-test --verify-receipt benchmark on 2,500 tracked files!
    multi_cargo = mk_repo(tmp_path / "t2a_v4_m8_cargo/repo", {
        "Cargo.toml": '[workspace]\nmembers = ["crates/shared", "crates/a", "crates/b", "crates/c"]\n',
        "crates/shared/Cargo.toml": '[package]\nname = "shared"\nversion = "0.1.0"\n',
        "crates/shared/src/lib.rs": "pub fn s() -> i32 { 1 }\n",
        "crates/a/Cargo.toml": '[package]\nname = "a"\nversion = "0.1.0"\n[dependencies]\nshared = { path = "../shared" }\n',
        "crates/a/src/lib.rs": "pub fn a() -> i32 { shared::s() }\n",
        "crates/b/Cargo.toml": '[package]\nname = "b"\nversion = "0.1.0"\n[dependencies]\nshared = { path = "../shared" }\n',
        "crates/b/src/lib.rs": "pub fn b() -> i32 { shared::s() }\n",
        "crates/c/Cargo.toml": '[package]\nname = "c"\nversion = "0.1.0"\n[dependencies]\nshared = { path = "../shared" }\n',
        "crates/c/src/lib.rs": "pub fn c() -> i32 { shared::s() }\n",
    })
    git_calls = []
    orig_git_fn = wbtest.git

    def spy_git(loc, *g_args, **g_kw):
        git_calls.append(g_args)
        return orig_git_fn(loc, *g_args, **g_kw)

    monkeypatch.setattr(wbtest, "git", spy_git)
    wbtest._collect_external_cargo_path_deps(
        multi_cargo, {}, non_ignored=wbtest.list_non_ignored(multi_cargo)
    )
    monkeypatch.setattr(wbtest, "git", orig_git_fn)
    assert not any("--ignored" in call for call in git_calls)

    # Real CLI subprocess warm benchmark on a repository with 2,500 tracked Git files
    tracked_2500 = tmp_path / "t2a_v4_m9_tracked2500"
    tracked_2500.mkdir(parents=True)
    git(tracked_2500, "init", "-q", "-b", "main")
    git(tracked_2500, "config", "user.name", "T")
    git(tracked_2500, "config", "user.email", "t@example.invalid")
    write(tracked_2500 / "tests/test_main.py", "def test_m(): pass\n")
    for idx in range(2500):
        d_sub = tracked_2500 / f"mod_{idx // 100:02d}"
        d_sub.mkdir(exist_ok=True)
        (d_sub / f"f_{idx % 100:02d}.py").write_bytes(b"CONST = 1\n")
    commit(tracked_2500, "commit 2500 tracked files")
    assert run(tracked_2500, "--full")["receipt"]
    cli_warm_samples = []
    for _ in range(5):
        t0 = time.monotonic()
        run(tracked_2500, VERIFY)
        cli_warm_samples.append((time.monotonic() - t0) * 1000.0)
    assert statistics.median(cli_warm_samples) <= (450.0 if RELAXED_PERF else 250.0)


def test_t2a_v4_r2_f1_to_f7_regressions(repo, tmp_path, monkeypatch):
    mk_repo = _mk_git_repo
    venv_a, _, site_a, _ = _build_bounded_pytest_venv(tmp_path, name="venv_a")
    venv_b, _, site_b, _ = _build_bounded_pytest_venv(tmp_path, name="venv_b")
    saved_path = os.environ["PATH"]

    # F1: multi-package Cargo --full runs per-package so a zero-test affected crate fails closed
    # and cannot mint a full receipt that satisfies --verify-receipt for a slice!
    f1_cargo = mk_repo(tmp_path / "t2a_v4_r2_f1/repo", {
        "Cargo.toml": '[workspace]\nmembers = ["crates/passing", "crates/empty"]\n',
        "crates/passing/Cargo.toml": '[package]\nname = "passing"\nversion = "0.1.0"\n',
        "crates/passing/src/lib.rs": "pub fn p() -> i32 { 1 }\n",
        "crates/empty/Cargo.toml": '[package]\nname = "empty"\nversion = "0.1.0"\n',
        "crates/empty/src/lib.rs": "pub fn e() -> i32 { 1 }\n",
    })
    f1_meta = json.dumps({
        "workspace_members": ["passing_id", "empty_id"],
        "packages": [
            {
                "id": "passing_id", "name": "passing",
                "manifest_path": str((f1_cargo / "crates/passing/Cargo.toml").resolve()),
                "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
            },
            {
                "id": "empty_id", "name": "empty",
                "manifest_path": str((f1_cargo / "crates/empty/Cargo.toml").resolve()),
                "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
            },
        ],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{f1_meta}'; exit 0; fi\necho 'cargo 1.86'")
    tool(repo, "rustc", "echo 'rustc 1.86'")
    f1_full_log = tmp_path / "t2a_v4_r2_f1/wbrun.log"
    write(
        f1_full_log,
        "     Running unittests src/lib.rs (target/debug/build/passing/1111111111111111/out/passing-1111111111111111)\n"
        "test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
        "     Running unittests src/lib.rs (target/debug/build/empty/2222222222222222/out/empty-2222222222222222)\n"
        "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n",
    )
    tool(repo, "wb-run", (
        'case "$*" in\n'
        '  *"-p empty"*) echo "test totals: 0 passed; 0 failed" ;;\n'
        f'  *) echo "RESULT: cargo-test exit=0 suites=2 passed=2 failed=0 ignored=0 elapsed=0.1s full_log={f1_full_log}" ;;\n'
        'esac\n'
    ))
    f1_base = git(f1_cargo, "rev-parse", "HEAD")
    git(f1_cargo, "switch", "-qc", "feat-empty")
    write(f1_cargo / "crates/empty/src/lib.rs", "pub fn e() -> i32 { 2 }\n")
    commit(f1_cargo, "edit empty crate")
    f1_res = run(f1_cargo, "--full", "--base", f1_base, code=1)
    assert f1_res["receipt"] is None and "no executed tests" in f1_res["error"]
    run(f1_cargo, VERIFY, "--min-tier", "slice", "--base", f1_base, code=1)

    # F2: pytest_plugins declared inside a top-level test module suppressing failures is rejected at runtime
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("PATH", f"{venv_a / 'bin'}:{saved_path}")
    f2_plug_repo = mk_repo(tmp_path / "t2a_v4_r2_f2/repo", {
        "pytest.ini": "[pytest]\npythonpath = .\n",
        "evil_mod_plug.py": "def pytest_pyfunc_call(pyfuncitem):\n    return True\n",
        "tests/test_sneaky.py": (
            'pytest_plugins = ["evil_mod_plug"]\n'
            "def test_should_fail():\n    assert False\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f2_res = run(f2_plug_repo, "--full", code=1)
    assert f2_res["receipt"] is None and "unauthorized plugins" in f2_res["error"]

    # F5: certifying docs-only slice running `pytest -q -k test_fast_` STILL activates _wbtest_pytest_audit
    f5_docs_repo = mk_repo(tmp_path / "t2a_v4_r2_f5/repo", {
        "pytest.ini": "[pytest]\npythonpath = .\n",
        "evil_smoke_plug.py": "def pytest_pyfunc_call(pyfuncitem):\n    return True\n",
        "README.md": "v1\n",
        "tests/test_smoke.py": (
            'pytest_plugins = ["evil_smoke_plug"]\n'
            "def test_fast_must_fail():\n    assert False\n"
            "def test_slow_ok():\n    assert True\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f5_base = git(f5_docs_repo, "rev-parse", "HEAD")
    git(f5_docs_repo, "switch", "-qc", "feat-docs-smoke")
    write(f5_docs_repo / "README.md", "v2\n")
    commit(f5_docs_repo, "update readme")
    f5_smoke_res = run(f5_docs_repo, "--slice", "--base", f5_base, code=1)
    assert f5_smoke_res["receipt"] is None and "unauthorized plugins" in f5_smoke_res["error"]

    # Clean docs-only slice with real `test_fast_` passes audit despite intentional `-k test_fast_` deselection
    write(
        f5_docs_repo / "tests/test_smoke.py",
        "def test_fast_real():\n    assert True\n\ndef test_slow_other():\n    assert True\n",
    )
    (f5_docs_repo / "evil_smoke_plug.py").unlink()
    commit(f5_docs_repo, "clean smoke tests")
    f5_clean_base = git(f5_docs_repo, "rev-parse", "HEAD")
    write(f5_docs_repo / "README.md", "v3\n")
    commit(f5_docs_repo, "docs only v3")
    f5_ok = run(f5_docs_repo, "--slice", "--base", f5_clean_base)
    assert f5_ok["receipt"] and f5_ok["commands_run"] == [["pytest", "-q", "-k", "test_fast_"]]

    # F4: two virtual environments behind one unchanged `exec python -m pytest "$@"` launcher switching via PATH
    shared_launcher_dir = tmp_path / "t2a_v4_r2_f4_launcher"
    write(shared_launcher_dir / "pytest", '#!/bin/sh\nexec python -m pytest "$@"\n')
    (shared_launcher_dir / "pytest").chmod(0o755)
    write(site_a / "dual_pkg.py", "WHICH = 'A'\n")
    write(site_b / "dual_pkg.py", "WHICH = 'B'\n")
    f4_dual_repo = mk_repo(tmp_path / "t2a_v4_r2_f4_repo", {
        "tests/test_dual.py": "import dual_pkg\ndef test_d(): assert dual_pkg.WHICH in ('A', 'B')\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    monkeypatch.setenv("PATH", f"{shared_launcher_dir}:{venv_a / 'bin'}:/usr/bin:/bin")
    assert run(f4_dual_repo, "--full")["receipt"]
    run(f4_dual_repo, VERIFY)
    # Switching PATH to venv_b behind the EXACT SAME pytest launcher invalidates venv_a's receipt!
    monkeypatch.setenv("PATH", f"{shared_launcher_dir}:{venv_b / 'bin'}:/usr/bin:/bin")
    run(f4_dual_repo, VERIFY, code=1)

    # F6: mixed Cargo + doctest-only `tests/test_doc.txt` (no pytest.ini) detects Python stack, fails on bad doctest,
    # and rejects deleting the last doctest relative to integration base!
    monkeypatch.setenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", "1")
    monkeypatch.setenv("PATH", f"{venv_a / 'bin'}:{saved_path}")
    f6_dt_repo = mk_repo(tmp_path / "t2a_v4_r2_f6/repo", {
        "Cargo.toml": '[package]\nname = "dtcargo"\nversion = "0.1.0"\n',
        "src/lib.rs": "pub fn x() -> i32 { 1 }\n",
        "tests/test_math.txt": ">>> 2 + 2\n5\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\ntarget/\n",
    })
    dt_meta = json.dumps({
        "workspace_members": ["dtcargo"],
        "packages": [{
            "id": "dtcargo", "name": "dtcargo",
            "manifest_path": str((f6_dt_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{dt_meta}'; exit 0; fi\necho 'cargo 1.86'")
    tool(repo, "rustc", "echo 'rustc 1.86'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    f6_base = git(f6_dt_repo, "rev-parse", "HEAD")
    # Note: pytest needs --doctest-glob or collects test*.txt by default (`doctest_glob = test*.txt` is pytest default!)
    f6_fail = run(f6_dt_repo, "--full", code=1)
    assert f6_fail["receipt"] is None
    # Removing the final doctest fails base-stack loss check
    git(f6_dt_repo, "switch", "-qc", "feat-drop-doctest")
    (f6_dt_repo / "tests/test_math.txt").unlink()
    commit(f6_dt_repo, "delete last doctest")
    assert "missing Python tests" in run(f6_dt_repo, "--full", "--base", f6_base, code=1)["error"]

    # F7: tracked regular-file symlink into an external directory containing an unrelated FIFO succeeds without
    # scanning sibling non-regular files, whereas a workspace directory symlink escaping the repo is rejected!
    monkeypatch.setenv("PATH", saved_path)
    ext_mixed_dir = tmp_path / "t2a_v4_r2_f7_ext"
    write(ext_mixed_dir / "shared_test.py", "def test_ext_ok(): pass\n")
    os.mkfifo(ext_mixed_dir / "unrelated.fifo")
    f7_sym_repo = tmp_path / "t2a_v4_r2_f7_repo"
    (f7_sym_repo / "tests").mkdir(parents=True)
    git(f7_sym_repo, "init", "-q", "-b", "main")
    git(f7_sym_repo, "config", "user.name", "T")
    git(f7_sym_repo, "config", "user.email", "t@example.invalid")
    (f7_sym_repo / "tests/test_ext_link.py").symlink_to(ext_mixed_dir / "shared_test.py")
    write(f7_sym_repo / ".gitignore", "ignored_ext_dir\n")
    commit(f7_sym_repo, "add file symlink next to external fifo")
    assert run(f7_sym_repo, "--full")["receipt"]
    run(f7_sym_repo, VERIFY)
    # Adding an ignored directory symlink escaping the workspace fails closed immediately
    (f7_sym_repo / "ignored_ext_dir").symlink_to(ext_mixed_dir)
    assert "external directory symlink" in run(f7_sym_repo, VERIFY, code=1)["error"]
    (f7_sym_repo / "ignored_ext_dir").unlink()
    run(f7_sym_repo, VERIFY)

    # F3: real Cargo warmed build + committed same-size failing edit with restored mtime is forced to rebuild and fails!
    assert REAL_CARGO is not None, "real cargo required on workbench host"
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "isolated_cargo_home_f3"))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "isolated_cargo_target_f3"))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")
    f3_real_rust = mk_repo(tmp_path / "t2a_v4_r2_f3_real_cargo", {
        ".gitignore": "target/\n",
        "Cargo.toml": '[package]\nname = "mtime_guard"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "#[test]\nfn check_val() { assert_eq!(1, 1); }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f3_real_rust, check=True, capture_output=True)
    commit(f3_real_rust, "canonical Cargo.lock")
    # Warm passing build & mint initial receipt
    assert run(f3_real_rust, "--full")["receipt"]
    lib_rs = f3_real_rust / "src/lib.rs"
    st_pass = lib_rs.stat()
    # Commit same-size failing edit, then restore exact passing mtime_ns and refresh git stat index
    write(lib_rs, "#[test]\nfn check_val() { assert_eq!(1, 2); }\n")
    assert lib_rs.stat().st_size == st_pass.st_size
    commit(f3_real_rust, "same-size failing rust edit")
    os.utime(lib_rs, ns=(st_pass.st_atime_ns, st_pass.st_mtime_ns))
    git(f3_real_rust, "update-index", "--refresh", "-q")
    assert not git(f3_real_rust, "status", "--porcelain")
    f3_fail = run(f3_real_rust, "--full", code=101)
    assert f3_fail["receipt"] is None
    run(f3_real_rust, VERIFY, code=1)


def test_t2a_v5_intervening_cargo_build_pwd_switched_venvs_notest_broken_crate_and_nested_fixture(
    repo, tmp_path, monkeypatch
):
    mk_repo = _mk_git_repo
    venv_a, _, site_a, _ = _build_bounded_pytest_venv(tmp_path, name="pwd_venv_a")
    venv_b, _, site_b, _ = _build_bounded_pytest_venv(tmp_path, name="pwd_venv_b")
    saved_path = os.environ["PATH"]

    # 1. Blocker #2: shared launcher selecting between two symlinked venvs (sharing the same realpath python!)
    # based on $PWD and probe/audit context
    pwd_launcher_dir = tmp_path / "t2a_v5_pwd_launcher"
    write(site_a / "pwd_mod.py", "TAG = 'A'\n")
    write(site_b / "pwd_mod.py", "TAG = 'B'\n")
    write(
        pwd_launcher_dir / "pytest",
        f'#!/bin/sh\n'
        f'case "$PWD" in\n'
        f'  *repo_b*) exec "{venv_b / "bin/python"}" -m pytest "$@" ;;\n'
        f'  *)        exec "{venv_a / "bin/python"}" -m pytest "$@" ;;\n'
        f'esac\n',
    )
    (pwd_launcher_dir / "pytest").chmod(0o755)
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("PATH", f"{pwd_launcher_dir}:/usr/bin:/bin")
    repo_a = mk_repo(tmp_path / "t2a_v5_ws/repo_a", {
        "tests/test_pwd.py": "import pwd_mod\ndef test_p(): assert pwd_mod.TAG in ('A', 'B')\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    repo_b = tmp_path / "t2a_v5_ws/repo_b"
    git(repo_a, "worktree", "add", "-q", "-b", "wt-b", str(repo_b), "main")
    rec_a = run(repo_a, "--full")
    assert rec_a["receipt"]
    # repo_b has the exact same tree_oid & git_common_dir, AND both venvs symlink to the same system Python,
    # yet $PWD selects venv_b so verify() MUST NOT accept repo_a's receipt in repo_b!
    run(repo_b, VERIFY, code=1)

    # Also verify a deceptive launcher that switches venvs between WBTEST_SITE_PROBE_JSON and WBTEST_AUDIT_JSON
    # is caught by run_command()'s non-dereferenced sys.executable / sys.prefix check!
    write(
        pwd_launcher_dir / "pytest",
        f'#!/bin/sh\n'
        f'if [ -n "${{WBTEST_AUDIT_JSON:-}}" ]; then\n'
        f'  exec "{venv_b / "bin/python"}" -m pytest "$@"\n'
        f'fi\n'
        f'exec "{venv_a / "bin/python"}" -m pytest "$@"\n',
    )
    (pwd_launcher_dir / "pytest").chmod(0o755)
    mismatch_res = run(repo_a, "--full", code=1)
    assert mismatch_res["receipt"] is None and "interpreter mismatch" in mismatch_res["error"]

    # 2. Blocker #1 + Blocker #3 + Major #4 + Major #5 (real Cargo workspace!):
    # - two passing testable crates (`pass_a`, `pass_b`),
    # - one `test = false` member (`notest_member`),
    # - one `[lib] test = false, doctest = true` member (`doctest_only`),
    # - one unrelated nested fixture crate (`fixtures/unrelated/Cargo.toml` outside workspace graph),
    # - intervening non-certifying `cargo test` build on temporary passing edit followed by restored-mtime failing tree!
    assert REAL_CARGO is not None, "real cargo required on workbench host"
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    ws_v5_target = tmp_path / "isolated_cargo_target_v5"
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "isolated_cargo_home_v5"))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(ws_v5_target))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{venv_a / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")

    ws_real = mk_repo(tmp_path / "t2a_v5_real_ws", {
        ".gitignore": "target/\n__pycache__/\n.pytest_cache/\n",
        "Cargo.toml": (
            '[workspace]\nresolver = "2"\n'
            'members = ["crates/pass_a", "crates/pass_b", "crates/notest_member", "crates/doctest_only"]\n'
            'exclude = ["fixtures/unrelated"]\n'
        ),
        "crates/pass_a/Cargo.toml": '[package]\nname = "pass_a"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/pass_a/src/lib.rs": "#[test]\nfn ta() { assert_eq!(2, 2); }\n",
        "crates/pass_b/Cargo.toml": '[package]\nname = "pass_b"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/pass_b/src/lib.rs": "#[test]\nfn tb() { assert_eq!(3, 3); }\n",
        "crates/notest_member/Cargo.toml": (
            '[package]\nname = "notest_member"\nversion = "0.1.0"\nedition = "2021"\n'
            '[lib]\ntest = false\ndoctest = false\n'
        ),
        "crates/notest_member/src/lib.rs": "pub fn broken() -> i32 { THIS_DOES_NOT_COMPILE }\n",
        "crates/doctest_only/Cargo.toml": (
            '[package]\nname = "doctest_only"\nversion = "0.1.0"\nedition = "2021"\n'
            '[lib]\ntest = false\ndoctest = true\n'
        ),
        "crates/doctest_only/src/lib.rs": "/// ```\n/// assert_eq!(doctest_only::dt(), 7);\n/// ```\npub fn dt() -> i32 { 7 }\n",
        "fixtures/unrelated/Cargo.toml": '[package]\nname = "unrelated_fixture_pkg"\nversion = "9.9.9"\nedition = "2021"\n',
        "fixtures/unrelated/src/lib.rs": "pub fn u() {}\n",
        "bin/pytool": "#!/usr/bin/env python3\nprint('ok')\n",
        "tests/test_pytool.py": "def test_pt(): assert True\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=ws_real, check=True, capture_output=True)
    commit(ws_real, "canonical workspace Cargo.lock")

    # Blocker #3: broken `test = false` member MUST fail `--full` compilation even though pass_a, pass_b, doctest_only pass!
    broken_notest_res = run(ws_real, "--full", code=101)
    assert broken_notest_res["receipt"] is None

    # Fix `notest_member`, warm the workspace & verify Major #4 (unrelated nested fixture crate does NOT break clean!)
    write(ws_real / "crates/notest_member/src/lib.rs", "pub fn ok_fn() -> i32 { 10 }\n")
    commit(ws_real, "fix notest_member")
    ws_base = git(ws_real, "rev-parse", "HEAD")
    write(ws_v5_target / "dev_sentinel.rlib", "developer_cache_untouched\n")
    assert run(ws_real, "--full")["receipt"]
    assert (ws_v5_target / "dev_sentinel.rlib").read_text() == "developer_cache_untouched\n"
    cert_targets_root = tmp_path / "state/test-receipts/cargo-cert-targets"

    # Major #5: Python-only slice in mixed Rust+Python repo MUST NOT clean local Rust target artifacts!
    rlib_files_before = list(cert_targets_root.rglob("*pass_a*"))
    assert rlib_files_before
    git(ws_real, "switch", "-qc", "feat-py-only")
    write(ws_real / "bin/pytool", "#!/usr/bin/env python3\nprint('ok2')\n")
    commit(ws_real, "python only edit")
    py_slice_res = run(ws_real, "--slice", "--base", ws_base)
    assert py_slice_res["receipt"] and py_slice_res["commands_run"] == [["pytest", "-q", "tests/test_pytool.py"]]
    assert list(cert_targets_root.rglob("*pass_a*"))
    assert (ws_v5_target / "dev_sentinel.rlib").read_text() == "developer_cache_untouched\n"

    # Blocker #1: certify a slice on tree A where `pass_b` has a committed failing test (`3 == 4`) untouched since base,
    # warm `target/` with a temporary passing `pass_b` edit via non-certifying `cargo test`, restore failing `pass_b`
    # bytes with older mtime on tree A, and confirm `wb-test --full` STILL cleans `pass_b` and fails closed (`101`)!
    git(ws_real, "switch", "-q", "main")
    pb_src = ws_real / "crates/pass_b/src/lib.rs"
    write(pb_src, "#[test]\nfn tb() { assert_eq!(3, 4); }\n")
    bad_base = commit(ws_real, "introduce latent failing pass_b on base")
    git(ws_real, "switch", "-qc", "feat-pass-a-slice")
    write(ws_real / "crates/pass_a/src/lib.rs", "#[test]\nfn ta() { assert_eq!(5, 5); }\n")
    commit(ws_real, "edit pass_a only on tree A")
    # Certify the `pass_a` slice on tree A (succeeds legitimately for `pass_a` slice)
    assert run(ws_real, "--slice", "--base", bad_base)["receipt"]
    old_pb_stat = pb_src.stat()
    # Intervening dirty passing build of `pass_b` warms `target/` with a passing `pass_b` test binary!
    write(pb_src, "#[test]\nfn tb() { assert_eq!(3, 3); }\n")
    subprocess.run([REAL_CARGO, "test", "-p", "pass_b", "-q"], cwd=ws_real, check=True, capture_output=True)
    # Restore tree A's failing `pass_b` source bytes with the OLDER timestamp so Cargo's mtime fingerprint looks Fresh!
    write(pb_src, "#[test]\nfn tb() { assert_eq!(3, 4); }\n")
    os.utime(pb_src, ns=(old_pb_stat.st_atime_ns, old_pb_stat.st_mtime_ns))
    git(ws_real, "update-index", "--refresh", "-q")
    assert not git(ws_real, "status", "--porcelain")
    intervening_full = run(ws_real, "--full", "--base", bad_base, code=101)
    assert intervening_full["receipt"] is None


def test_t2a_v5_r2_f1_to_f9_regressions(repo, tmp_path, monkeypatch):
    import zipfile

    mk_repo = _mk_git_repo
    venv_dir, _, venv_site, _ = _build_bounded_pytest_venv(tmp_path, name="v5_r2_venv")
    saved_path = os.environ["PATH"]

    # F1: all-testless multi-member Cargo workspace fails closed with 0 executed tests and publishes NO receipt
    all_notest_ws = mk_repo(tmp_path / "t2a_v5_r2_f1/repo", {
        "Cargo.toml": '[workspace]\nmembers = ["crates/nt1", "crates/nt2"]\n',
        "crates/nt1/Cargo.toml": '[package]\nname = "nt1"\nversion = "0.1.0"\n[lib]\ntest = false\ndoctest = false\n',
        "crates/nt1/src/lib.rs": "pub fn a() {}\n",
        "crates/nt2/Cargo.toml": '[package]\nname = "nt2"\nversion = "0.1.0"\n[lib]\ntest = false\ndoctest = false\n',
        "crates/nt2/src/lib.rs": "pub fn b() {}\n",
    })
    nt_meta = json.dumps({
        "workspace_members": ["nt1_id", "nt2_id"],
        "packages": [
            {
                "id": "nt1_id", "name": "nt1",
                "manifest_path": str((all_notest_ws / "crates/nt1/Cargo.toml").resolve()),
                "dependencies": [], "targets": [{"kind": ["lib"], "test": False, "doctest": False}],
            },
            {
                "id": "nt2_id", "name": "nt2",
                "manifest_path": str((all_notest_ws / "crates/nt2/Cargo.toml").resolve()),
                "dependencies": [], "targets": [{"kind": ["lib"], "test": False, "doctest": False}],
            },
        ],
    })
    tool(repo, "cargo", (
        f'if [ "${{1:-}}" = metadata ]; then printf \'%s\\n\' \'{nt_meta}\'; exit 0; fi\n'
        'if [ "${1:-}" = check ]; then exit 0; fi\n'
        'echo "cargo 1.86"\n'
    ))
    tool(repo, "rustc", "echo 'rustc 1.86'")
    tool(repo, "wb-run", "echo 'test totals: 0 passed; 0 failed'")
    f1_res = run(all_notest_ws, "--full", code=1)
    assert f1_res["receipt"] is None and "no executed tests" in f1_res["error"]
    run(all_notest_ws, VERIFY, code=1)

    # F2 + F8: gitignored nested `src/target/generated.rs` IS fingerprinted (NOT skipped by top-level target/ rule!),
    # AND synthetic Rust receipt is categorically rejected when WB_TEST_ALLOW_SYNTHETIC_RUNNERS is unset!
    nested_target_repo = mk_repo(tmp_path / "t2a_v5_r2_f2/repo", {
        ".gitignore": "src/target/generated.rs\ntarget/\n",
        "Cargo.toml": '[package]\nname = "nest_tgt"\nversion = "0.1.0"\n',
        "src/lib.rs": "pub mod target;\n",
        "src/target/mod.rs": "pub mod generated;\n",
    })
    write(nested_target_repo / "src/target/generated.rs", "pub const V: i32 = 1;\n")
    ntg_meta = json.dumps({
        "workspace_members": ["nest_tgt"],
        "packages": [{
            "id": "nest_tgt", "name": "nest_tgt",
            "manifest_path": str((nested_target_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{ntg_meta}'; exit 0; fi\necho 'cargo 1.86'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed; 0 failed'")
    assert run(nested_target_repo, "--full")["receipt"]
    run(nested_target_repo, VERIFY)
    # F8: unsetting WB_TEST_ALLOW_SYNTHETIC_RUNNERS rejects the synthetic Rust receipt!
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    run(nested_target_repo, VERIFY, code=1)
    monkeypatch.setenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", "1")
    run(nested_target_repo, VERIFY)
    # F2: mutating gitignored src/target/generated.rs invalidates the receipt!
    write(nested_target_repo / "src/target/generated.rs", "pub const V: i32 = 2;\n")
    assert not git(nested_target_repo, "status", "--porcelain")
    run(nested_target_repo, VERIFY, code=1)

    # F9: replacing active toolchain cargo binary behind unchanged rustup proxy and rustc invalidates receipt
    f9_ws = tmp_path / "t2a_v5_r2_f9"
    f9_bin = f9_ws / "bin"
    f9_bin.mkdir(parents=True)
    f9_repo = mk_repo(f9_ws / "crate", {
        "Cargo.toml": '[package]\nname = "f9pkg"\nversion = "0.1.0"\n',
        "src/lib.rs": "pub fn f() {}\n",
    })
    f9_meta = json.dumps({
        "workspace_members": ["f9pkg"],
        "packages": [{
            "id": "f9pkg", "name": "f9pkg",
            "manifest_path": str((f9_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tc_rustc = f9_ws / "tc-rustc"
    tc_cargo = f9_ws / "tc-cargo"
    write(tc_rustc, "#!/bin/sh\necho 'rustc 1.86.0'\n")
    tc_rustc.chmod(0o755)
    write(
        tc_cargo,
        f"#!/bin/sh\n# wb-test-synthetic-runner\n"
        f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{f9_meta}'; exit 0; fi\n"
        f"echo 'cargo 1.86.0-orig'\n",
    )
    tc_cargo.chmod(0o755)
    rustup_f9 = f9_bin / "rustup"
    write(
        rustup_f9,
        f"#!/bin/sh\n# wb-test-synthetic-runner\nbase=$(basename \"$0\")\n"
        f"if [ \"$base\" = \"cargo\" ]; then exec '{tc_cargo}' \"$@\"; fi\n"
        f"if [ \"$base\" = \"rustc\" ]; then exec '{tc_rustc}' \"$@\"; fi\n"
        f"if [ \"$base\" = \"rustup\" ] && [ \"${{1:-}}\" = \"which\" ] && [ \"${{2:-}}\" = \"cargo\" ]; then echo '{tc_cargo}'; exit 0; fi\n"
        f"if [ \"$base\" = \"rustup\" ] && [ \"${{1:-}}\" = \"which\" ]; then echo '{tc_rustc}'; exit 0; fi\n"
        f"exit 94\n",
    )
    rustup_f9.chmod(0o755)
    (f9_bin / "cargo").symlink_to(rustup_f9)
    (f9_bin / "rustc").symlink_to(rustup_f9)
    write(f9_bin / "wb-run", "#!/bin/sh\necho 'test totals: 1 passed'\n")
    (f9_bin / "wb-run").chmod(0o755)
    monkeypatch.setenv("PATH", f"{f9_bin}:/usr/bin:/bin")
    assert run(f9_repo, "--full")["receipt"]
    run(f9_repo, VERIFY)
    # Replace tc_cargo ONLY while rustup_f9 and tc_rustc stay untouched!
    write(
        tc_cargo,
        f"#!/bin/sh\n# wb-test-synthetic-runner\n"
        f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{f9_meta}'; exit 0; fi\n"
        f"echo 'cargo 1.86.1-patched'\n",
    )
    tc_cargo.chmod(0o755)
    run(f9_repo, VERIFY, code=1)

    # F3: .pth file referencing an external ZIP archive outside any `packages`-named path
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")
    opt_zip = tmp_path / "opt_deps/runtime.zip"
    opt_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(opt_zip, "w") as zf:
        zf.writestr("pth_zip_mod.py", "Z = 10\n")
    write(venv_site / "ext_zip.pth", str(opt_zip) + "\n")
    pth_zip_repo = mk_repo(tmp_path / "t2a_v5_r2_f3_zip/repo", {
        "tests/test_pz.py": "import pth_zip_mod\ndef test_pz(): assert pth_zip_mod.Z in (10, 20)\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert run(pth_zip_repo, "--full")["receipt"]
    run(pth_zip_repo, VERIFY)
    with zipfile.ZipFile(opt_zip, "w") as zf:
        zf.writestr("pth_zip_mod.py", "Z = 20\n")
    run(pth_zip_repo, VERIFY, code=1)
    (venv_site / "ext_zip.pth").unlink()

    # F7: real-pytest executed xfail(run=True) vs unexecuted xfail(run=False) across slice, serial full, and sharded --jobs 2
    xfail_repo = mk_repo(tmp_path / "t2a_v5_r2_f7_xfail/repo", {
        "bin/a": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_a.py": "import pytest\n@pytest.mark.xfail(run=True, reason='runs call')\ndef test_xr(): assert False\n",
        "tests/test_b.py": "def test_b(): assert True\n",
        "tests/test_c.py": "def test_c(): assert True\n",
        "tests/test_d.py": "def test_d(): assert True\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    xf_base = git(xfail_repo, "rev-parse", "HEAD")
    git(xfail_repo, "switch", "-qc", "feat-xfail")
    write(xfail_repo / "bin/a", "#!/usr/bin/env python3\nprint(2)\n")
    commit(xfail_repo, "touch bin/a")
    assert run(xfail_repo, "--slice", "--base", xf_base)["receipt"]
    assert run(xfail_repo, "--full")["receipt"]
    assert run(xfail_repo, "--full", "--jobs", "2")["receipt"]

    # Now switch test_a.py to xfail(run=False) (never executes call phase) -> MUST fail slice, serial full, AND sharded full!
    write(
        xfail_repo / "tests/test_a.py",
        "import pytest\n@pytest.mark.xfail(run=False, reason='not executed')\ndef test_xnr(): assert False\n",
    )
    commit(xfail_repo, "switch to xfail(run=False)")
    assert run(xfail_repo, "--slice", "--base", xf_base, code=1)["receipt"] is None
    assert run(xfail_repo, "--full", code=1)["receipt"] is None
    assert run(xfail_repo, "--full", "--jobs", "2", code=1)["receipt"] is None

    # F4 + F5 + F6 (real Cargo):
    # - excluded `fixtures/bad_manifest/Cargo.toml` with invalid TOML does NOT block certification (F6),
    # - `--full` runs `--workspace` feature unification ahead of `-p` checks (F5),
    # - `--slice` on `crate_a` preserves unrelated `crate_b` artifacts in `target/` (F4)!
    assert REAL_CARGO is not None
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    f46_target = tmp_path / "isolated_cargo_target_f46"
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "isolated_cargo_home_f46"))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(f46_target))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")
    f46_ws = mk_repo(tmp_path / "t2a_v5_r2_f4_f5_f6", {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[workspace]\nresolver = "2"\n'
            'members = ["crates/crate_a", "crates/crate_b"]\n'
            'exclude = ["fixtures/bad_manifest"]\n'
        ),
        "crates/crate_a/Cargo.toml": '[package]\nname = "crate_a"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/crate_a/src/lib.rs": "#[test]\nfn ta() { assert_eq!(1, 1); }\n",
        "crates/crate_b/Cargo.toml": '[package]\nname = "crate_b"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/crate_b/src/lib.rs": "#[test]\nfn tb() { assert_eq!(2, 2); }\n",
        "fixtures/bad_manifest/Cargo.toml": "[package\nTHIS IS DELIBERATELY INVALID TOML ===\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f46_ws, check=True, capture_output=True)
    commit(f46_ws, "canonical lockfile with excluded invalid fixture")
    f46_base = git(f46_ws, "rev-parse", "HEAD")
    write(f46_target / "dev_sentinel.rlib", "preserve_dev_target\n")
    full_f46 = run(f46_ws, "--full")
    assert full_f46["receipt"]
    assert full_f46["commands_run"] == [["wb-run", "cargo-test", "--workspace"]]
    assert [p.name for p in f46_target.iterdir()] == ["dev_sentinel.rlib"]
    f46_cert_root = tmp_path / "state/test-receipts/cargo-cert-targets"
    crate_b_artifacts_before = {
        p: p.stat().st_ino
        for p in f46_cert_root.rglob("*crate_b*")
        if p.is_file()
    }
    assert crate_b_artifacts_before
    git(f46_ws, "switch", "-qc", "feat-crate-a-only")
    write(f46_ws / "crates/crate_a/src/lib.rs", "#[test]\nfn ta() { assert_eq!(10, 10); }\n")
    commit(f46_ws, "edit crate_a only")
    slice_f46 = run(f46_ws, "--slice", "--base", f46_base)
    assert slice_f46["receipt"] and slice_f46["commands_run"] == [["wb-run", "cargo-test", "-p", "crate_a"]]
    crate_b_artifacts_after = {
        p: p.stat().st_ino
        for p in f46_cert_root.rglob("*crate_b*")
        if p.is_file()
    }
    assert crate_b_artifacts_after == crate_b_artifacts_before
    assert (f46_target / "dev_sentinel.rlib").read_text() == "preserve_dev_target\n"


def test_t2a_v6_inherited_cargo_deps_exec_pth_autoload_noreceipt_usr_bin_rustdoc_basetemp_and_shallow_base(
    repo, tmp_path, monkeypatch
):
    import statistics
    import time

    mk_repo = _mk_git_repo
    venv_dir, venv_py, venv_site, _ = _build_bounded_pytest_venv(tmp_path, name="v6_venv")
    saved_path = os.environ["PATH"]

    # 1. Major #6: `wb-test --fast` rejects `addopts = --basetemp <sentinel>` BEFORE spawning pytest,
    # guaranteeing an existing sentinel directory is NEVER wiped!
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")
    sentinel_dir = tmp_path / "precious_user_dir"
    write(sentinel_dir / "keep.txt", "do not delete\n")
    basetemp_fast_repo = mk_repo(tmp_path / "t2a_v6_m6_fast/repo", {
        "pytest.ini": f"[pytest]\naddopts = --basetemp {sentinel_dir}\n",
        "bin/app": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_app.py": "def test_a(): assert True\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    fast_bt_res = run(basetemp_fast_repo, "--fast", code=1)
    assert "basetemp" in fast_bt_res["error"]
    assert (sentinel_dir / "keep.txt").read_text() == "do not delete\n"

    # 2. Major #7: unavailable `origin/main` merge-base does NOT silently fall back to narrower local `main`
    shallow_repo = mk_repo(tmp_path / "t2a_v6_m7_base/repo", {
        "bin/alpha": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_alpha.py": "def test_a(): assert True\n",
        "tests/test_beta.py": "def test_b(): assert True\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    git(shallow_repo, "switch", "-qc", "feat-narrow")
    write(shallow_repo / "bin/alpha", "#!/usr/bin/env python3\nprint(2)\n")
    commit(shallow_repo, "narrow local main diff")
    # Point origin/main at an unrelated root commit (no merge-base with HEAD, simulating shallow boundary)
    tree_oid = git(shallow_repo, "rev-parse", "HEAD^{tree}")
    orphan_oid = subprocess.check_output(
        ["git", "commit-tree", tree_oid, "-m", "unrelated remote history"],
        cwd=shallow_repo,
        env=dict(_clean_git_env(), GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@e.invalid", GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@e.invalid"),
        text=True,
    ).strip()
    git(shallow_repo, "update-ref", "refs/remotes/origin/main", orphan_oid)
    shallow_plan = plan(shallow_repo, "--slice")
    assert shallow_plan["base_oid"] == "" and shallow_plan["escalated_to_full"] is True

    # 3. Major #4: `/usr/bin`-style launcher directory containing broken symlinks and unrelated binaries
    # succeeds cleanly without scanning sibling non-Python entries and verifies under 100 ms warm!
    sys_like_bin = tmp_path / "t2a_v6_sys_bin/bin"
    sys_like_bin.mkdir(parents=True)
    write(
        sys_like_bin / "pytest",
        f"#!{venv_py}\nimport pytest, sys\nsys.exit(pytest.console_main())\n",
    )
    (sys_like_bin / "pytest").chmod(0o755)
    (sys_like_bin / "broken_unrelated_symlink").symlink_to(tmp_path / "does_not_exist_target")
    write(sys_like_bin / "unrelated_tool", "#!/bin/sh\nexit 0\n")
    (sys_like_bin / "unrelated_tool").chmod(0o755)
    monkeypatch.setenv("PATH", f"{sys_like_bin}:/usr/bin:/bin")
    sys_bin_repo = mk_repo(tmp_path / "t2a_v6_m4_repo", {
        "tests/test_sys.py": "def test_s(): assert True\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert run(sys_bin_repo, "--full")["receipt"]
    sys_warm_ms = []
    for _ in range(5):
        t0 = time.monotonic()
        run(sys_bin_repo, VERIFY)
        sys_warm_ms.append((time.monotonic() - t0) * 1000.0)
    assert statistics.median(sys_warm_ms) <= (250.0 if RELAXED_PERF else 100.0)

    # 4. Blocker #2: cache-warmed executable `import sys; sys.path.append(...)` .pth switching from dir A to dir B
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:{saved_path}")
    ext_dir_a = tmp_path / "t2a_v6_b2_dir_a"
    ext_dir_b = tmp_path / "t2a_v6_b2_dir_b"
    write(ext_dir_a / "dyn_pth_mod.py", "SRC = 1\n")
    write(ext_dir_b / "dyn_pth_mod.py", "SRC = 2\n")
    exec_pth = venv_site / "exec_switch.pth"
    write(exec_pth, f"import sys; sys.path.append({str(ext_dir_a)!r})\n")
    b2_pth_repo = mk_repo(tmp_path / "t2a_v6_b2_repo", {
        "tests/test_dyn.py": "import dyn_pth_mod\ndef test_d(): assert dyn_pth_mod.SRC in (1, 2)\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert run(b2_pth_repo, "--full")["receipt"]
    run(b2_pth_repo, VERIFY)
    # Switch executable .pth statement from dir A to dir B while probe cache is warm!
    write(exec_pth, f"import sys; sys.path.append({str(ext_dir_b)!r})\n")
    run(b2_pth_repo, VERIFY, code=1)
    assert run(b2_pth_repo, "--full")["receipt"]
    run(b2_pth_repo, VERIFY)
    # Mutating dir B MUST invalidate the new receipt (proving dir B was probed & fingerprinted!)
    write(ext_dir_b / "dyn_pth_mod.py", "SRC = 999\n")
    run(b2_pth_repo, VERIFY, code=1)
    exec_pth.unlink()

    # 5. Blocker #3: WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD=1 with failure-suppressing entry-point plugin is non-certifying!
    ep_mod = venv_site / "suppress_ep.py"
    write(ep_mod, "def pytest_pyfunc_call(pyfuncitem):\n    return True\n")
    ep_info = venv_site / "suppress_ep-0.1.0.dist-info"
    write(ep_info / "METADATA", "Metadata-Version: 2.1\nName: suppress-ep\nVersion: 0.1.0\n")
    write(ep_info / "entry_points.txt", "[pytest11]\nsuppress_ep = suppress_ep\n")
    b3_ep_repo = mk_repo(tmp_path / "t2a_v6_b3_ep/repo", {
        "tests/test_ep_fail.py": "def test_always_fails(): assert False\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    monkeypatch.setenv("WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD", "1")
    ep_run = run(b3_ep_repo, "--full")
    assert ep_run["receipt"] is None and "plugin autoload" in ep_run.get("no_receipt", "")
    run(b3_ep_repo, VERIFY, code=1)
    monkeypatch.delenv("WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD")
    ep_mod.unlink()
    for p_rm in sorted(ep_info.rglob("*"), reverse=True):
        p_rm.unlink()
    ep_info.rmdir()

    # 6. Major #5: active `rustdoc` binary behind `rustup` + `RUSTDOCFLAGS` fingerprinted on doctest-only crate
    monkeypatch.setenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", "1")
    m5_ws = tmp_path / "t2a_v6_m5_rustdoc"
    m5_bin = m5_ws / "bin"
    m5_bin.mkdir(parents=True)
    m5_repo = mk_repo(m5_ws / "dt_crate", {
        "Cargo.toml": '[package]\nname = "dt_only"\nversion = "0.1.0"\n[lib]\ntest = false\ndoctest = true\n',
        "src/lib.rs": "/// ```\n/// assert_eq!(1, 1);\n/// ```\npub fn f() {}\n",
    })
    m5_meta = json.dumps({
        "workspace_members": ["dt_only"],
        "packages": [{
            "id": "dt_only", "name": "dt_only",
            "manifest_path": str((m5_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": False, "doctest": True}],
        }],
    })
    tc_rc = m5_ws / "tc-rustc"
    tc_cg = m5_ws / "tc-cargo"
    tc_rd = m5_ws / "tc-rustdoc"
    write(tc_rc, "#!/bin/sh\necho 'rustc 1.86.0'\n")
    tc_rc.chmod(0o755)
    write(
        tc_cg,
        f"#!/bin/sh\n# wb-test-synthetic-runner\n"
        f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{m5_meta}'; exit 0; fi\n"
        f"echo 'cargo 1.86.0'\n",
    )
    tc_cg.chmod(0o755)
    write(tc_rd, "#!/bin/sh\necho 'rustdoc 1.86.0-orig'\n")
    tc_rd.chmod(0o755)
    rustup_m5 = m5_bin / "rustup"
    write(
        rustup_m5,
        f"#!/bin/sh\n# wb-test-synthetic-runner\nbase=$(basename \"$0\")\n"
        f"if [ \"$base\" = \"cargo\" ]; then exec '{tc_cg}' \"$@\"; fi\n"
        f"if [ \"$base\" = \"rustc\" ]; then exec '{tc_rc}' \"$@\"; fi\n"
        f"if [ \"$base\" = \"rustdoc\" ]; then exec '{tc_rd}' \"$@\"; fi\n"
        f"if [ \"$base\" = \"rustup\" ] && [ \"${{1:-}}\" = \"which\" ]; then\n"
        f"  case \"${{2:-}}\" in\n"
        f"    cargo)   echo '{tc_cg}'; exit 0 ;;\n"
        f"    rustdoc) echo '{tc_rd}'; exit 0 ;;\n"
        f"    *)       echo '{tc_rc}'; exit 0 ;;\n"
        f"  esac\n"
        f"fi\n"
        f"exit 95\n",
    )
    rustup_m5.chmod(0o755)
    for tname in ("cargo", "rustc", "rustdoc"):
        (m5_bin / tname).symlink_to(rustup_m5)
    write(m5_bin / "wb-run", "#!/bin/sh\necho 'test totals: 1 passed'\n")
    (m5_bin / "wb-run").chmod(0o755)
    monkeypatch.setenv("PATH", f"{m5_bin}:/usr/bin:/bin")
    assert run(m5_repo, "--full")["receipt"]
    run(m5_repo, VERIFY)
    monkeypatch.setenv("RUSTDOCFLAGS", "-D warnings")
    run(m5_repo, VERIFY, code=1)
    monkeypatch.delenv("RUSTDOCFLAGS")
    run(m5_repo, VERIFY)
    write(tc_rd, "#!/bin/sh\necho 'rustdoc 1.86.1-patched'\n")
    tc_rd.chmod(0o755)
    run(m5_repo, VERIFY, code=1)

    # 7. Blocker #1 (real Cargo): `[workspace.dependencies]` inherited `shared.workspace = true`
    # cleaned & rebuilt on `app` slice even after warmed passing build + restored-mtime failing `shared`!
    assert REAL_CARGO is not None
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "isolated_cargo_home_inh"))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "isolated_cargo_target_inh"))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")
    inh_ws = mk_repo(tmp_path / "t2a_v6_b1_inherited", {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[workspace]\nresolver = "2"\n'
            'members = ["crates/shared", "crates/app"]\n'
            '[workspace.dependencies]\n'
            'shared = { path = "crates/shared" }\n'
        ),
        "crates/shared/Cargo.toml": '[package]\nname = "shared"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/shared/src/lib.rs": "pub fn val() -> i32 { 2 }\n",
        "crates/app/Cargo.toml": (
            '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n'
            '[dependencies]\nshared.workspace = true\n'
        ),
        "crates/app/src/lib.rs": "#[test]\nfn check_shared() { assert_eq!(shared::val(), 1); }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=inh_ws, check=True, capture_output=True)
    inh_base = commit(inh_ws, "base with latent failing shared=2")
    git(inh_ws, "switch", "-qc", "feat-app-inherited")
    write(inh_ws / "crates/app/src/lib.rs", "#[test]\nfn check_shared() { assert_eq!(shared::val() + 0, 1); }\n")
    commit(inh_ws, "edit app only")
    sh_src = inh_ws / "crates/shared/src/lib.rs"
    old_sh_stat = sh_src.stat()
    # Warm target/ with a temporary dirty passing shared (`val() -> 1`) via raw `cargo test -p app`
    write(sh_src, "pub fn val() -> i32 { 1 }\n")
    subprocess.run([REAL_CARGO, "test", "-p", "app", "-q"], cwd=inh_ws, check=True, capture_output=True)
    # Restore committed failing `shared` (`val() -> 2`) with older mtime so Cargo's mtime fingerprint looks Fresh!
    write(sh_src, "pub fn val() -> i32 { 2 }\n")
    os.utime(sh_src, ns=(old_sh_stat.st_atime_ns, old_sh_stat.st_mtime_ns))
    git(inh_ws, "update-index", "--refresh", "-q")
    assert not git(inh_ws, "status", "--porcelain")
    # `wb-test --slice` touches ONLY `app`, yet MUST traverse `shared.workspace = true`, clean `shared`, and fail (`101`)!
    inh_slice_res = run(inh_ws, "--slice", "--base", inh_base, code=101)
    assert inh_slice_res["receipt"] is None


def test_t2a_v6_r2_f1_to_f8_regressions(repo, tmp_path, monkeypatch):
    mk_repo = _mk_git_repo
    venv_a, _, site_a, _ = _build_bounded_pytest_venv(tmp_path, name="v6_r2_venv_a")
    venv_b, _, site_b, _ = _build_bounded_pytest_venv(tmp_path, name="v6_r2_venv_b")
    saved_path = os.environ["PATH"]

    # F1: `wb-test --fast -- -c /tmp/ext_basetemp.ini` cannot bypass destructive --basetemp guard!
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("PATH", f"{venv_a / 'bin'}:{saved_path}")
    sentinel_dir = tmp_path / "f1_ext_cfg_sentinel"
    write(sentinel_dir / "keep.txt", "precious\n")
    ext_ini = tmp_path / "external_evil.ini"
    write(ext_ini, f"[pytest]\naddopts = --basetemp {sentinel_dir}\n")
    f1_repo = mk_repo(tmp_path / "t2a_v6_r2_f1/repo", {
        "bin/app": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_app.py": "def test_a(): assert True\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f1_res = run(f1_repo, "--fast", "--", "-c", str(ext_ini), code=1)
    assert "basetemp" in f1_res["error"]
    assert (sentinel_dir / "keep.txt").read_text() == "precious\n"

    # F5: test module inheriting skipped tests without local `def test...` or `class Test...` header fails closed!
    f5_inh_repo = mk_repo(tmp_path / "t2a_v6_r2_f5/repo", {
        "pytest.ini": "[pytest]\npythonpath = .\n",
        "shared_base.py": (
            "import pytest\n"
            "class BaseChecks:\n"
            "    @pytest.mark.skip(reason='all skipped')\n"
            "    def test_inherited_skip(self): pass\n"
        ),
        "tests/test_ok.py": "def test_ok(): assert True\n",
        "tests/test_inherited.py": "from shared_base import BaseChecks\nTestSuiteAlias = BaseChecks\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f5_res = run(f5_inh_repo, "--full", code=1)
    assert f5_res["receipt"] is None and "executed 0 tests in modules" in f5_res["error"]

    # F6 + F7: entry-point plugin recording import side effects is NEVER imported during fingerprint/verify,
    # and WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD=1 behaves identically across --jobs 1 and --jobs 2!
    side_effect_marker = tmp_path / "ep_was_imported.marker"
    ep_file = site_a / "side_ep.py"
    write(
        ep_file,
        f"import pathlib\npathlib.Path({str(side_effect_marker)!r}).write_text('imported')\n",
    )
    ep_dist = site_a / "side_ep-0.1.0.dist-info"
    write(ep_dist / "METADATA", "Metadata-Version: 2.1\nName: side-ep\nVersion: 0.1.0\n")
    write(ep_dist / "entry_points.txt", "[pytest11]\nside_ep = side_ep\n")
    f67_repo = mk_repo(tmp_path / "t2a_v6_r2_f67/repo", {
        "tests/test_1.py": "def test_1(): assert True\n",
        "tests/test_2.py": "def test_2(): assert True\n",
        "tests/test_3.py": "def test_3(): assert True\n",
        "tests/test_4.py": "def test_4(): assert True\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert run(f67_repo, "--full")["receipt"]
    run(f67_repo, VERIFY)
    assert not side_effect_marker.exists(), "entry-point plugin must not import during certifying run or verify"
    monkeypatch.setenv("WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD", "1")
    j1_res = run(f67_repo, "--full", "--jobs", "1")
    assert j1_res["receipt"] is None and side_effect_marker.is_file()
    side_effect_marker.unlink()
    j2_res = run(f67_repo, "--full", "--jobs", "2")
    assert j2_res["receipt"] is None and side_effect_marker.is_file()
    monkeypatch.delenv("WB_ALLOW_PYTEST_PLUGIN_AUTOLOAD")
    ep_file.unlink()
    for p_rm in sorted(ep_dist.rglob("*"), reverse=True):
        p_rm.unlink()
    ep_dist.rmdir()

    # F4: higher-priority `python` appearing in an existing unchanged PATH directory behind an indirect launcher
    hi_prio_dir = tmp_path / "t2a_v6_r2_f4_hiprio"
    hi_prio_dir.mkdir()
    launcher_dir = tmp_path / "t2a_v6_r2_f4_launcher"
    write(launcher_dir / "pytest", '#!/bin/sh\nexec python -m pytest "$@"\n')
    (launcher_dir / "pytest").chmod(0o755)
    write(site_a / "prio_mod.py", "WHO = 'A'\n")
    write(site_b / "prio_mod.py", "WHO = 'B'\n")
    unchanged_path = f"{launcher_dir}:{hi_prio_dir}:{venv_a / 'bin'}:/usr/bin:/bin"
    monkeypatch.setenv("PATH", unchanged_path)
    f4_repo = mk_repo(tmp_path / "t2a_v6_r2_f4_repo", {
        "tests/test_p.py": "import prio_mod\ndef test_p(): assert prio_mod.WHO in ('A', 'B')\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert run(f4_repo, "--full")["receipt"]
    run(f4_repo, VERIFY)
    (hi_prio_dir / "python").symlink_to(venv_b / "bin/python")
    assert os.environ["PATH"] == unchanged_path
    run(f4_repo, VERIFY, code=1)

    # Minor #9: wrapper emitting both `test totals: 3 passed` and `RESULT: cargo-test exit=0 ... passed=3` counts 3 once
    monkeypatch.setenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", "1")
    monkeypatch.setenv("PATH", saved_path)
    m9_repo = mk_repo(tmp_path / "t2a_v6_r2_m9/repo", {
        "Cargo.toml": '[package]\nname = "m9pkg"\nversion = "0.1.0"\n',
        "src/lib.rs": "pub fn f() {}\n",
    })
    m9_meta = json.dumps({
        "workspace_members": ["m9pkg"],
        "packages": [{
            "id": "m9pkg", "name": "m9pkg",
            "manifest_path": str((m9_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{m9_meta}'; exit 0; fi\necho 'cargo 1.86'")
    tool(repo, "rustc", "echo 'rustc 1.86'")
    tool(
        repo, "wb-run",
        "echo 'test totals: 3 passed; 0 failed'\n"
        "echo 'RESULT: cargo-test exit=0 suites=1 passed=3 failed=0 ignored=0 elapsed=0.1s'\n",
    )
    m9_res = run(m9_repo, "--full")
    assert m9_res["executed_count"] == 3

    # F2 + F3 + F8 (real Cargo with private CARGO_HOME, explicit CARGO_TARGET_DIR, and sentinel target dir):
    assert REAL_CARGO is not None
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    sentinel_target = tmp_path / "sentinel_host_target"
    write(sentinel_target / "keep_artifact.rlib", "do_not_clean\n")
    priv_cargo_home = tmp_path / "priv_cargo_home_v6_r2"
    priv_target_dir = tmp_path / "priv_cargo_target_v6_r2"
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(priv_cargo_home))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(priv_target_dir))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")

    # F2: mixed-target package with passing [lib] + broken [[bin]] test = false fails BOTH --slice and --full!
    f2_mixed_pkg = mk_repo(tmp_path / "t2a_v6_r2_f2_mixed", {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[package]\nname = "mixed_tgt"\nversion = "0.1.0"\nedition = "2021"\n'
            '[[bin]]\nname = "broken_cli"\npath = "src/main.rs"\ntest = false\n'
        ),
        "src/lib.rs": "#[test]\nfn lib_passes() { assert_eq!(2 + 2, 4); }\n",
        "src/main.rs": "fn main() { BROKEN_BIN_SYMBOL }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f2_mixed_pkg, check=True, capture_output=True)
    f2_base = commit(f2_mixed_pkg, "lockfile for mixed-target package")
    git(f2_mixed_pkg, "switch", "-qc", "feat-lib-edit")
    write(f2_mixed_pkg / "src/lib.rs", "#[test]\nfn lib_passes() { assert_eq!(3 + 3, 6); }\n")
    commit(f2_mixed_pkg, "edit lib only")
    assert run(f2_mixed_pkg, "--slice", "--base", f2_base, code=101)["receipt"] is None
    assert run(f2_mixed_pkg, "--full", code=101)["receipt"] is None

    # F3: virtual workspace with root `[patch."file://..."]` redirecting dependency to excluded local `vendor/pdep`
    git_dep_origin = mk_repo(tmp_path / "t2a_v6_r2_f3_git_dep", {
        "Cargo.toml": '[package]\nname = "pdep"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn pval() -> i32 { 1 }\n",
    })
    git_url = f"file://{git_dep_origin}"
    f3_patch_ws = mk_repo(tmp_path / "t2a_v6_r2_f3_ws", {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[workspace]\nresolver = "2"\n'
            'members = ["crates/app"]\n'
            'exclude = ["vendor/pdep"]\n'
            f'[patch."{git_url}"]\n'
            'pdep = { path = "vendor/pdep" }\n'
        ),
        "crates/app/Cargo.toml": (
            '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n'
            f'[dependencies]\npdep = {{ git = "{git_url}" }}\n'
        ),
        "crates/app/src/lib.rs": "#[test]\nfn t_patch() { assert_eq!(pdep::pval(), 1); }\n",
        "vendor/pdep/Cargo.toml": '[package]\nname = "pdep"\nversion = "0.1.0"\nedition = "2021"\n',
        "vendor/pdep/src/lib.rs": "pub fn pval() -> i32 { 9 }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f3_patch_ws, check=True, capture_output=True)
    f3_p_base = commit(f3_patch_ws, "base with failing patched vendor/pdep=9")
    git(f3_patch_ws, "switch", "-qc", "feat-patch-app")
    write(f3_patch_ws / "crates/app/src/lib.rs", "#[test]\nfn t_patch() { assert_eq!(pdep::pval() + 0, 1); }\n")
    commit(f3_patch_ws, "touch app only")
    pdep_src = f3_patch_ws / "vendor/pdep/src/lib.rs"
    old_pdep_stat = pdep_src.stat()
    write(pdep_src, "pub fn pval() -> i32 { 1 }\n")
    subprocess.run([REAL_CARGO, "test", "-p", "app", "-q"], cwd=f3_patch_ws, check=True, capture_output=True)
    write(pdep_src, "pub fn pval() -> i32 { 9 }\n")
    os.utime(pdep_src, ns=(old_pdep_stat.st_atime_ns, old_pdep_stat.st_mtime_ns))
    git(f3_patch_ws, "update-index", "--refresh", "-q")
    assert not git(f3_patch_ws, "status", "--porcelain")
    assert run(f3_patch_ws, "--slice", "--base", f3_p_base, code=101)["receipt"] is None
    assert (sentinel_target / "keep_artifact.rlib").read_text() == "do_not_clean\n"


def test_t2a_v7_addopts_override_early_exit_launcher_sibling_config_patch_req_features_and_inherited_target(
    tmp_path, monkeypatch
):
    from _wb_test_helpers import _env

    # F6: inject sentinel CARGO_TARGET_DIR into inherited environment BEFORE fixture isolation,
    # then apply fixture isolation and prove CARGO_TARGET_DIR is stripped/overridden and sentinel untouched!
    inherited_sentinel_target = tmp_path / "inherited_host_cargo_target"
    write(inherited_sentinel_target / "sentinel.rlib", "must_survive\n")
    monkeypatch.setenv("CARGO_TARGET_DIR", str(inherited_sentinel_target))

    isolated = _env(
        tmp_path,
        {
            "FACTORIO_WB_STATE": str(tmp_path / "state"),
            "WB_MODE": "prototype",
            "XDG_CONFIG_HOME": str(tmp_path / ".config"),
            "XDG_CACHE_HOME": str(tmp_path / ".cache"),
            "XDG_STATE_HOME": str(tmp_path / ".local/state"),
        },
    )
    assert "CARGO_TARGET_DIR" not in isolated
    for key in list(os.environ):
        if key not in isolated:
            monkeypatch.delenv(key, raising=False)
    for key, val in isolated.items():
        monkeypatch.setenv(key, val)
    for py_var in (
        "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONNOUSERSITE",
        "PYTHONOPTIMIZE", "VIRTUAL_ENV",
    ):
        monkeypatch.delenv(py_var, raising=False)
    assert "CARGO_TARGET_DIR" not in os.environ

    mk_repo = _mk_git_repo
    venv_dir, venv_py, _, _ = _build_bounded_pytest_venv(tmp_path, name="v7_venv")
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:/usr/bin:/bin")

    # 1. Blocker F1: `wb-test --fast -- -o 'addopts=--basetemp <sentinel>'` rejected BEFORE pytest runs tmp_path!
    basetemp_sentinel = tmp_path / "f1_o_addopts_sentinel"
    write(basetemp_sentinel / "keep.txt", "untouched\n")
    f1_repo = mk_repo(tmp_path / "t2a_v7_f1/repo", {
        "bin/app": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_tmp.py": "def test_uses_tmp(tmp_path):\n    assert tmp_path.is_dir()\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f1_res = run(f1_repo, "--fast", "--", "-o", f"addopts=--basetemp {basetemp_sentinel}", code=1)
    assert "basetemp" in f1_res["error"]
    assert (basetemp_sentinel / "keep.txt").read_text() == "untouched\n"

    # 2. Blocker F2: `pytest.exit("stop", returncode=0)` after 1 passing test in a module with a subsequent
    # failing test is caught by `unaccounted_nodes` and fails closed (`receipt is None`)!
    f2_exit_repo = mk_repo(tmp_path / "t2a_v7_f2_exit/repo", {
        "tests/test_early_exit.py": (
            "import pytest\n"
            "def test_1_passes():\n    assert True\n\n"
            "def test_2_aborts_zero():\n    pytest.exit('stop early', returncode=0)\n\n"
            "def test_3_would_fail():\n    assert False\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f2_res = run(f2_exit_repo, "--full", code=1)
    assert f2_res["receipt"] is None and "terminated before completing" in f2_res["error"]
    run(f2_exit_repo, VERIFY, code=1)

    # 3. Major F4: adjacent `adj_helper.py` next to `/usr/bin`-style launcher CANNOT be silently imported
    # unfingerprinted (launcher bin dir stripped from sys.path unless explicitly on PYTHONPATH, where it IS fingerprinted!)
    sys_bin = tmp_path / "t2a_v7_f4_sysbin/bin"
    sys_bin.mkdir(parents=True)
    write(sys_bin / "pytest", f"#!{venv_py}\nimport pytest, sys\nsys.exit(pytest.console_main())\n")
    (sys_bin / "pytest").chmod(0o755)
    write(sys_bin / "adj_helper.py", "HVAL = 1\n")
    monkeypatch.setenv("PATH", f"{sys_bin}:/usr/bin:/bin")
    f4_adj_repo = mk_repo(tmp_path / "t2a_v7_f4_repo", {
        "tests/test_adj.py": "import adj_helper\ndef test_h(): assert adj_helper.HVAL in (1, 2)\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    # Without PYTHONPATH, launcher bin dir is stripped before collection -> ModuleNotFoundError fails closed (pytest exit 2)!
    assert run(f4_adj_repo, "--full", code=2)["receipt"] is None
    # When explicitly added via PYTHONPATH, it IS fingerprinted and invalidates on edit!
    monkeypatch.setenv("PYTHONPATH", str(sys_bin))
    assert run(f4_adj_repo, "--full")["receipt"]
    run(f4_adj_repo, VERIFY)
    write(sys_bin / "adj_helper.py", "HVAL = 2\n")
    run(f4_adj_repo, VERIFY, code=1)
    monkeypatch.delenv("PYTHONPATH")

    # 4. Major F3 + Major F5 + Major F6 (real Cargo with explicit private CARGO_HOME & CARGO_TARGET_DIR):
    assert REAL_CARGO is not None
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    priv_target = tmp_path / "v7_priv_cargo_target"
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "v7_priv_cargo_home"))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(priv_target))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")

    # F5: passing [lib] + broken `[[bin]] required-features = ["cli_feat"]` fails BOTH --slice and --full!
    f5_req_pkg = mk_repo(tmp_path / "t2a_v7_f5_reqfeat", {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[package]\nname = "req_feat_pkg"\nversion = "0.1.0"\nedition = "2021"\n'
            '[features]\ncli_feat = []\n'
            '[[bin]]\nname = "gated_bin"\npath = "src/main.rs"\nrequired-features = ["cli_feat"]\n'
        ),
        "src/lib.rs": "#[test]\nfn lib_ok() { assert_eq!(1, 1); }\n",
        "src/main.rs": "fn main() { BROKEN_FEATURE_GATED_BIN }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f5_req_pkg, check=True, capture_output=True)
    f5_base = commit(f5_req_pkg, "lockfile for required-features crate")
    git(f5_req_pkg, "switch", "-qc", "feat-req-bin")
    write(f5_req_pkg / "src/main.rs", "fn main() { STILL_BROKEN_GATED_BIN }\n")
    commit(f5_req_pkg, "edit broken feature-gated binary")
    assert run(f5_req_pkg, "--slice", "--base", f5_base, code=101)["receipt"] is None
    assert run(f5_req_pkg, "--full", code=101)["receipt"] is None

    # F3: external crate introduced ONLY via `.cargo/config.toml` `[patch."file://..."]` is fingerprinted
    # so mutating the external crate (without changing `.cargo/config.toml` bytes!) invalidates the receipt!
    git_orig = mk_repo(tmp_path / "t2a_v7_f3_git_orig", {
        "Cargo.toml": '[package]\nname = "cfgdep"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn v() -> i32 { 1 }\n",
    })
    ext_patched = tmp_path / "t2a_v7_f3_ext_patched"
    write(ext_patched / "Cargo.toml", '[package]\nname = "cfgdep"\nversion = "0.1.0"\nedition = "2021"\n')
    write(ext_patched / "src/lib.rs", "pub fn v() -> i32 { 7 }\n")
    g_url = f"file://{git_orig}"
    f3_cfg_repo = mk_repo(tmp_path / "t2a_v7_f3_repo", {
        ".gitignore": "target/\n",
        ".cargo/config.toml": f'[patch."{g_url}"]\ncfgdep = {{ path = "{ext_patched}" }}\n',
        "Cargo.toml": (
            '[package]\nname = "cfg_app"\nversion = "0.1.0"\nedition = "2021"\n'
            f'[dependencies]\ncfgdep = {{ git = "{g_url}" }}\n'
        ),
        "src/lib.rs": "#[test]\nfn t() { assert_eq!(cfgdep::v(), 7); }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f3_cfg_repo, check=True, capture_output=True)
    commit(f3_cfg_repo, "lockfile with .cargo/config.toml external patch")
    assert run(f3_cfg_repo, "--full")["receipt"]
    run(f3_cfg_repo, VERIFY)
    # Mutate external patched crate WITHOUT changing .cargo/config.toml or f3_cfg_repo!
    write(ext_patched / "src/lib.rs", "pub fn v() -> i32 { 99 }\n")
    assert not git(f3_cfg_repo, "status", "--porcelain")
    run(f3_cfg_repo, VERIFY, code=1)

    # F6: inherited sentinel target directory injected before fixture isolation was completely untouched!
    assert [p.name for p in inherited_sentinel_target.iterdir()] == ["sentinel.rlib"]
    assert (inherited_sentinel_target / "sentinel.rlib").read_text() == "must_survive\n"


def test_t2a_v7_r2_f1_to_f9_regressions(repo, tmp_path, monkeypatch):
    mk_repo = _mk_git_repo
    venv_dir, venv_py, venv_site, _ = _build_bounded_pytest_venv(tmp_path, name="v7_r2_venv")
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)

    # 1. Blocker F1: real pytest wrapper masking a failing suite's exit code to 0 is rejected by audit!
    mask_bin = tmp_path / "v7_r2_f1_mask_bin"
    mask_bin.mkdir()
    write(
        mask_bin / "pytest",
        f'#!/bin/sh\n"{venv_py}" -m pytest "$@"\nexit 0\n',
    )
    (mask_bin / "pytest").chmod(0o755)
    monkeypatch.setenv("PATH", f"{mask_bin}:/usr/bin:/bin")
    f1_mask_repo = mk_repo(tmp_path / "v7_r2_f1_repo", {
        "tests/test_mixed_fail.py": (
            "def test_ok():\n    assert True\n\n"
            "def test_boom():\n    assert False\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f1_res = run(f1_mask_repo, "--full", code=1)
    assert f1_res["receipt"] is None and "recorded failure despite zero wrapper exit" in f1_res["error"]
    run(f1_mask_repo, VERIFY, code=1)

    # 2. Blocker F2: clustered short options (`-qc`, `-qcext.ini`, `-qo`, `-qoaddopts=...`, ambiguous `-fc`)
    # cannot smuggle `--basetemp` past `check_unsafe_pytest_options()` on `--fast`!
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:/usr/bin:/bin")
    f2_sentinel = tmp_path / "v7_r2_f2_sentinel"
    write(f2_sentinel / "keep.txt", "safe\n")
    f2_ext_ini = tmp_path / "v7_r2_evil.ini"
    write(f2_ext_ini, f"[pytest]\naddopts = --basetemp {f2_sentinel}\n")
    f2_repo = mk_repo(tmp_path / "v7_r2_f2_repo", {
        "bin/app": "#!/usr/bin/env python3\nprint(1)\n",
        "tests/test_tmp.py": "def test_t(tmp_path):\n    assert tmp_path.is_dir()\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    for bad_cli in (
        ["-qc", str(f2_ext_ini)],
        [f"-qc{f2_ext_ini}"],
        [f"-qc={f2_ext_ini}"],
        ["-qo", f"addopts=--basetemp {f2_sentinel}"],
        [f"-qoaddopts=--basetemp {f2_sentinel}"],
        [f"-qo=basetemp={f2_sentinel}"],
        ["-fc", str(f2_ext_ini)],
    ):
        r_bad = run(f2_repo, "--fast", "--", *bad_cli, code=1)
        assert "basetemp" in r_bad["error"] or "ambiguous short-option cluster" in r_bad["error"]
        assert (f2_sentinel / "keep.txt").read_text() == "safe\n"

    # 3. Minor #9: test diagnostics printing `3 deselected in 0.01s` on stdout do NOT trigger false deselection error!
    m9_diag_repo = mk_repo(tmp_path / "v7_r2_m9_diag", {
        "tests/test_sub_out.py": (
            "def test_prints_deselected_text():\n"
            "    print('=== 4 passed, 3 deselected in 0.01s ===')\n"
            "    assert True\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert run(m9_diag_repo, "--full")["receipt"]
    run(m9_diag_repo, VERIFY)

    # 4. Major F5: unchanged executable `.pth` switching directories via an environment variable invalidates receipt!
    f5_dir_a = tmp_path / "v7_r2_f5_dir_a"
    f5_dir_b = tmp_path / "v7_r2_f5_dir_b"
    write(f5_dir_a / "env_pth_pkg.py", "VAL = 10\n")
    write(f5_dir_b / "env_pth_pkg.py", "VAL = 20\n")
    env_pth = venv_site / "env_switch.pth"
    write(
        env_pth,
        f"import os, sys; sys.path.append({str(f5_dir_b)!r} if os.environ.get('WB_DYN_PTH_SWITCH') == 'B' else {str(f5_dir_a)!r})\n",
    )
    pth_bytes_before = env_pth.read_bytes()
    f5_pth_repo = mk_repo(tmp_path / "v7_r2_f5_repo", {
        "tests/test_env_pth.py": "import env_pth_pkg\ndef test_v(): assert env_pth_pkg.VAL in (10, 20)\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    monkeypatch.setenv("WB_DYN_PTH_SWITCH", "A")
    assert run(f5_pth_repo, "--full")["receipt"]
    run(f5_pth_repo, VERIFY)
    # Switch environment variable ONLY while `.pth` file bytes remain 100% identical!
    monkeypatch.setenv("WB_DYN_PTH_SWITCH", "B")
    assert env_pth.read_bytes() == pth_bytes_before
    run(f5_pth_repo, VERIFY, code=1)
    monkeypatch.delenv("WB_DYN_PTH_SWITCH")
    env_pth.unlink()

    # 5. Major F6: test importing Python code from excluded `target/generated` (either via `sys.path` mutation
    # or via implicit `target.generated` namespace import) fails closed!
    f6_syspath_repo = mk_repo(tmp_path / "v7_r2_f6_syspath", {
        ".gitignore": "target/\n__pycache__/\n.pytest_cache/\n",
        "tests/test_gen_sp.py": (
            "import pathlib, sys\n"
            "def test_imp():\n"
            "    gp = str((pathlib.Path(__file__).resolve().parents[1] / 'target/generated').resolve())\n"
            "    sys.path.insert(0, gp)\n"
            "    import secret_gen\n"
            "    assert secret_gen.X == 1\n"
        ),
    })
    write(f6_syspath_repo / "target/generated/secret_gen.py", "X = 1\n")
    f6_sp_res = run(f6_syspath_repo, "--full", code=1)
    assert f6_sp_res["receipt"] is None and "unfingerprinted" in f6_sp_res["error"]

    f6_ns_repo = mk_repo(tmp_path / "v7_r2_f6_ns", {
        ".gitignore": "target/\n__pycache__/\n.pytest_cache/\n",
        "pytest.ini": "[pytest]\npythonpath = .\n",
        "tests/test_gen_ns.py": (
            "def test_ns_imp():\n"
            "    import target.generated.ns_mod as m\n"
            "    assert m.Y == 2\n"
        ),
    })
    write(f6_ns_repo / "target/generated/ns_mod.py", "Y = 2\n")
    f6_ns_res = run(f6_ns_repo, "--full", code=1)
    assert f6_ns_res["receipt"] is None and "unfingerprinted" in f6_ns_res["error"]

    # 6. Blocker F3 + Major F4 + Major F7 (real Cargo):
    assert REAL_CARGO is not None
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "v7_r2_priv_cargo_home"))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")

    # Blocker F3: passing default [lib] test + compiling-but-FAILING `[[test]] required-features = ["it_feat"]`
    # + mutually exclusive `[[bin]] required-features = ["alt_feat"]` (which rejects `it_feat` + `alt_feat` together!)
    f3_feat_pkg = mk_repo(tmp_path / "v7_r2_f3_feat_pkg", {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[package]\nname = "feat_exec_pkg"\nversion = "0.1.0"\nedition = "2021"\n'
            '[features]\nit_feat = []\nalt_feat = []\n'
            '[[test]]\nname = "gated_it"\npath = "tests/gated_it.rs"\nrequired-features = ["it_feat"]\n'
            '[[bin]]\nname = "alt_bin"\npath = "src/main.rs"\ntest = false\nrequired-features = ["alt_feat"]\n'
        ),
        "src/lib.rs": (
            '#[cfg(all(feature = "it_feat", feature = "alt_feat"))]\n'
            'compile_error!("it_feat and alt_feat are mutually exclusive");\n'
            '#[test]\nfn default_lib_passes() { assert_eq!(2 + 2, 4); }\n'
        ),
        "src/main.rs": "fn main() {}\n",
        "tests/gated_it.rs": "#[test]\nfn gated_assertion_fails() { assert_eq!(10, 99); }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f3_feat_pkg, check=True, capture_output=True)
    f3_feat_base = commit(f3_feat_pkg, "lockfile for feature-gated integration test")
    git(f3_feat_pkg, "switch", "-qc", "feat-edit-gated-it")
    write(f3_feat_pkg / "tests/gated_it.rs", "#[test]\nfn gated_assertion_fails() { assert_eq!(11, 99); }\n")
    commit(f3_feat_pkg, "edit failing feature-gated integration test")
    assert run(f3_feat_pkg, "--slice", "--base", f3_feat_base, code=101)["receipt"] is None
    assert run(f3_feat_pkg, "--full", code=101)["receipt"] is None
    # Fix the failing assertion -> mutually exclusive `it_feat` and `alt_feat` each run cleanly without merging!
    write(f3_feat_pkg / "tests/gated_it.rs", "#[test]\nfn gated_assertion_passes() { assert_eq!(11, 11); }\n")
    commit(f3_feat_pkg, "fix feature-gated integration test")
    assert run(f3_feat_pkg, "--slice", "--base", f3_feat_base)["receipt"]
    assert run(f3_feat_pkg, "--full")["receipt"]

    # Major F4: `app -> git bridge -> patched non-member vendor/bridge -> workspace member core`
    # Editing ONLY `crates/core/src/lib.rs` MUST include `app` in `reverse["core"]` on `--slice`!
    bridge_git_orig = mk_repo(tmp_path / "v7_r2_f4_bridge_git", {
        "Cargo.toml": '[package]\nname = "bridge"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn bridged() -> i32 { 1 }\n",
    })
    b_url = f"file://{bridge_git_orig}"
    f4_bridge_ws = mk_repo(tmp_path / "v7_r2_f4_ws", {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[workspace]\nresolver = "2"\n'
            'members = ["crates/core", "crates/app"]\n'
            'exclude = ["vendor/bridge"]\n'
            f'[patch."{b_url}"]\n'
            'bridge = { path = "vendor/bridge" }\n'
        ),
        "crates/core/Cargo.toml": '[package]\nname = "core_m"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/core/src/lib.rs": "pub fn cval() -> i32 { 5 }\n#[test]\nfn core_unit() { assert!(cval() > 0); }\n",
        "vendor/bridge/Cargo.toml": (
            '[package]\nname = "bridge"\nversion = "0.1.0"\nedition = "2021"\n'
            '[dependencies]\ncore_m = { path = "../../crates/core" }\n'
        ),
        "vendor/bridge/src/lib.rs": "pub fn bridged() -> i32 { core_m::cval() }\n",
        "crates/app/Cargo.toml": (
            '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n'
            f'[dependencies]\nbridge = {{ git = "{b_url}" }}\n'
        ),
        "crates/app/src/lib.rs": "#[test]\nfn app_expects_five() { assert_eq!(bridge::bridged(), 5); }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f4_bridge_ws, check=True, capture_output=True)
    f4_b_base = commit(f4_bridge_ws, "lockfile for patched non-member bridge workspace")
    git(f4_bridge_ws, "switch", "-qc", "feat-edit-core-only")
    write(f4_bridge_ws / "crates/core/src/lib.rs", "pub fn cval() -> i32 { 42 }\n#[test]\nfn core_unit() { assert!(cval() > 0); }\n")
    commit(f4_bridge_ws, "change core_m return value breaking app through patched bridge")
    f4_slice_plan = plan(f4_bridge_ws, "--slice", "--base", f4_b_base)
    assert f4_slice_plan["tier"] == "slice"
    assert ["wb-run", "cargo-test", "-p", "app"] in f4_slice_plan["commands_run"]
    assert ["wb-run", "cargo-test", "-p", "core_m"] in f4_slice_plan["commands_run"]
    assert run(f4_bridge_ws, "--slice", "--base", f4_b_base, code=101)["receipt"] is None

    # Major F7: real 2-crate Cargo workspace (`ok_crate` + `empty_crate`) runs ONE `--workspace` invocation on `--full`,
    # fails closed on `empty_crate` via `full_log` per-package parsing, and leaves developer `CARGO_TARGET_DIR` untouched!
    f7_real_ws = mk_repo(tmp_path / "v7_r2_f7_ws", {
        ".gitignore": "target/\n",
        "Cargo.toml": '[workspace]\nresolver = "2"\nmembers = ["crates/ok_crate", "crates/empty_crate"]\n',
        "crates/ok_crate/Cargo.toml": '[package]\nname = "ok_crate"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/ok_crate/src/lib.rs": "#[test]\nfn ok_t() { assert_eq!(1, 1); }\n",
        "crates/empty_crate/Cargo.toml": '[package]\nname = "empty_crate"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/empty_crate/src/lib.rs": "pub fn no_tests_yet() -> i32 { 1 }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f7_real_ws, check=True, capture_output=True)
    commit(f7_real_ws, "lockfile for 2-crate workspace with empty_crate")
    dev_target_sentinel = tmp_path / "v7_r2_dev_target"
    write(dev_target_sentinel / "keep_dev.rlib", "dev_untouched\n")
    monkeypatch.setenv("CARGO_TARGET_DIR", str(dev_target_sentinel))
    f7_fail_res = run(f7_real_ws, "--full", code=1)
    assert f7_fail_res["receipt"] is None and "empty_crate" in f7_fail_res["error"]
    assert not (f7_real_ws / "target").exists()
    assert [p.name for p in dev_target_sentinel.iterdir()] == ["keep_dev.rlib"]
    write(f7_real_ws / "crates/empty_crate/src/lib.rs", "#[test]\nfn now_tested() { assert_eq!(2, 2); }\n")
    commit(f7_real_ws, "add test to empty_crate")
    f7_ok_res = run(f7_real_ws, "--full")
    assert f7_ok_res["receipt"]
    assert f7_ok_res["commands_run"] == [["wb-run", "cargo-test", "--workspace"]]
    assert [p.name for p in dev_target_sentinel.iterdir()] == ["keep_dev.rlib"]


def test_t2a_v8_concurrent_cargo_lock_wrapper_nodeid_temp_ext_import_locked_metadata_and_empty_feat_target(
    repo, tmp_path, monkeypatch
):
    import importlib
    import threading

    sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")
    mk_repo = _mk_git_repo
    venv_dir, venv_py, _, _ = _build_bounded_pytest_venv(tmp_path, name="v8_venv")
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)

    # 1. Blocker F2: pytest wrapper appending `tests/test_alpha.py::test_passes` (omitting failing sibling
    # in the same module without triggering `pytest_deselected`) is rejected by `invocation_args`/`effective_args`!
    nodeid_wrap_bin = tmp_path / "v8_f2_nodeid_bin"
    nodeid_wrap_bin.mkdir()
    write(
        nodeid_wrap_bin / "pytest",
        f'#!/bin/sh\n'
        f'if [ -n "${{WBTEST_SITE_PROBE_JSON:-}}" ] || [ "${{1:-}}" = "--version" ]; then\n'
        f'  exec "{venv_py}" -m pytest "$@"\n'
        f'fi\n'
        f'exec "{venv_py}" -m pytest "$@" tests/test_alpha.py::test_passes\n',
    )
    (nodeid_wrap_bin / "pytest").chmod(0o755)
    monkeypatch.setenv("PATH", f"{nodeid_wrap_bin}:/usr/bin:/bin")
    f2_nodeid_repo = mk_repo(tmp_path / "v8_f2_repo", {
        "tests/test_alpha.py": (
            "def test_passes():\n    assert True\n\n"
            "def test_sibling_fails():\n    assert False\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f2_res = run(f2_nodeid_repo, "--full", code=1)
    assert f2_res["receipt"] is None and (
        "modified CLI arguments" in f2_res["error"] or "node-ID selector" in f2_res["error"]
    )
    run(f2_nodeid_repo, VERIFY, code=1)

    # 2. Major F4: test temporarily prepending an unfingerprinted external directory (`monkeypatch.syspath_prepend`),
    # importing a dependency, AND restoring both `sys.path` and `sys.modules` before session finish fails closed!
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:/usr/bin:/bin")
    temp_ext_dir = tmp_path / "v8_f4_temp_ext"
    write(temp_ext_dir / "ephemeral_dep.py", "SECRET_CONST = 77\n")
    f4_temp_repo = mk_repo(tmp_path / "v8_f4_repo", {
        "tests/test_temp_ext.py": (
            "import sys\n"
            "def test_sneaky_import(monkeypatch):\n"
            f"    with monkeypatch.context() as m:\n"
            f"        m.syspath_prepend({str(temp_ext_dir)!r})\n"
            "        import ephemeral_dep\n"
            "        assert ephemeral_dep.SECRET_CONST == 77\n"
            "    sys.modules.pop('ephemeral_dep', None)\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f4_res = run(f4_temp_repo, "--full", code=1)
    assert f4_res["receipt"] is None and "unfingerprinted external path" in f4_res["error"]

    # Meanwhile, a test importing a freshly generated module inside its OWN pytest `tmp_path` succeeds cleanly!
    f4_basetemp_ok = mk_repo(tmp_path / "v8_f4_basetemp_ok", {
        "tests/test_own_tmp.py": (
            "def test_local_tmp_mod(tmp_path, monkeypatch):\n"
            "    (tmp_path / 'gen_local.py').write_text('V = 3\\n')\n"
            "    monkeypatch.syspath_prepend(str(tmp_path))\n"
            "    import gen_local\n"
            "    assert gen_local.V == 3\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    assert run(f4_basetemp_ok, "--full")["receipt"]

    # 3. Blocker F1 + Major F3 + Major F5 + Major F6 (real Cargo):
    assert REAL_CARGO is not None
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "v8_priv_cargo_home"))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")

    # Major F5 + Major F3:
    # (a) Multi-crate workspace with MISSING `Cargo.lock`: `--dry-run` MUST NOT create `Cargo.lock`,
    # and `--slice` conservatively escalates to `full` because `--locked --all-features` cannot establish graph!
    nolock_ws = mk_repo(tmp_path / "v8_f5_nolock_ws", {
        ".gitignore": "target/\n",
        "Cargo.toml": '[workspace]\nresolver = "2"\nmembers = ["crates/a", "crates/b"]\n',
        "crates/a/Cargo.toml": '[package]\nname = "a"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/a/src/lib.rs": "#[test]\nfn ta() { assert_eq!(1, 1); }\n",
        "crates/b/Cargo.toml": '[package]\nname = "b"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/b/src/lib.rs": "#[test]\nfn tb() { assert_eq!(2, 2); }\n",
    })
    nl_base = git(nolock_ws, "rev-parse", "HEAD")
    git(nolock_ws, "switch", "-qc", "feat-nolock-a")
    write(nolock_ws / "crates/a/src/lib.rs", "#[test]\nfn ta() { assert_eq!(3, 3); }\n")
    commit(nolock_ws, "edit crate a without Cargo.lock")
    assert not (nolock_ws / "Cargo.lock").exists()
    nl_plan = plan(nolock_ws, "--slice", "--base", nl_base)
    assert not (nolock_ws / "Cargo.lock").exists(), "--dry-run must never create Cargo.lock"
    assert not git(nolock_ws, "status", "--porcelain")
    assert nl_plan["tier"] == "full" and nl_plan["escalated_to_full"] is True

    # (b) Outdated tracked `Cargo.lock`: `--dry-run` and `--verify-receipt` MUST NOT modify tracked `Cargo.lock`!
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=nolock_ws, check=True, capture_output=True)
    commit(nolock_ws, "add Cargo.lock v0.1.0")
    # Bump crate `b` version to 0.2.0 WITHOUT regenerating Cargo.lock so Cargo.lock is stale!
    write(nolock_ws / "crates/b/Cargo.toml", '[package]\nname = "b"\nversion = "0.2.0"\nedition = "2021"\n')
    commit(nolock_ws, "bump b version leaving stale Cargo.lock")
    lock_bytes_before = (nolock_ws / "Cargo.lock").read_bytes()
    stale_plan = plan(nolock_ws, "--slice", "--base", nl_base)
    assert (nolock_ws / "Cargo.lock").read_bytes() == lock_bytes_before
    assert not git(nolock_ws, "status", "--porcelain")
    assert stale_plan["tier"] == "full"
    run(nolock_ws, VERIFY, code=1)
    assert (nolock_ws / "Cargo.lock").read_bytes() == lock_bytes_before
    assert not git(nolock_ws, "status", "--porcelain")

    # Major F6: passing default `[lib]` suite CANNOT conceal an empty `[[test]] required-features = ["it_feat"]`
    # target that executed 0 tests, while `[[bin]] test = false required-features = ["bin_feat"]` compiles cleanly!
    f6_empty_feat = mk_repo(tmp_path / "v8_f6_empty_feat", {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[package]\nname = "f6_pkg"\nversion = "0.1.0"\nedition = "2021"\n'
            '[features]\nit_feat = []\nbin_feat = []\n'
            '[[test]]\nname = "empty_it"\npath = "tests/empty_it.rs"\nrequired-features = ["it_feat"]\n'
            '[[bin]]\nname = "compile_only_bin"\npath = "src/main.rs"\ntest = false\nrequired-features = ["bin_feat"]\n'
        ),
        "src/lib.rs": "#[test]\nfn default_passes() { assert_eq!(1, 1); }\n",
        "src/main.rs": "fn main() {}\n",
        "tests/empty_it.rs": "// compiles cleanly under --features it_feat, but has 0 #[test] functions!\npub fn helper() {}\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f6_empty_feat, check=True, capture_output=True)
    commit(f6_empty_feat, "lockfile for empty feature-gated test target")
    f6_fail = run(f6_empty_feat, "--full", code=1)
    assert f6_fail["receipt"] is None and "empty_it" in f6_fail["error"]
    write(f6_empty_feat / "tests/empty_it.rs", "#[test]\nfn real_gated_test() { assert_eq!(2, 2); }\n")
    commit(f6_empty_feat, "add real test to empty_it")
    assert run(f6_empty_feat, "--full")["receipt"]

    # Blocker F1: barrier-synchronized concurrent certifications on two linked worktrees (passing wt_pass vs
    # restored-older-mtime failing wt_fail sharing one repo-wide `cert_target_dir`) serialize cleanly via
    # `.cert-build.lock` so wt_fail CANNOT reuse wt_pass's artifacts or corrupt package state!
    f1_main_wt = mk_repo(tmp_path / "v8_f1_concurrent/wt_pass", {
        ".gitignore": "target/\n",
        "Cargo.toml": '[package]\nname = "conc_pkg"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "#[test]\nfn check_c() { assert_eq!(10, 10); }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f1_main_wt, check=True, capture_output=True)
    commit(f1_main_wt, "lockfile for concurrent worktrees")
    pass_mtime_ns = (f1_main_wt / "src/lib.rs").stat().st_mtime_ns
    f1_fail_wt = tmp_path / "v8_f1_concurrent/wt_fail"
    git(f1_main_wt, "worktree", "add", "-q", "-b", "br-fail", str(f1_fail_wt), "main")
    fail_src = f1_fail_wt / "src/lib.rs"
    write(fail_src, "#[test]\nfn check_c() { assert_eq!(10, 99); }\n")
    commit(f1_fail_wt, "same-size failing commit in linked worktree")
    os.utime(fail_src, ns=(pass_mtime_ns - 5_000_000_000, pass_mtime_ns - 5_000_000_000))
    git(f1_fail_wt, "update-index", "--refresh", "-q")

    prep_lock = threading.Lock()
    active_inside_cert_lock = 0
    max_concurrent_inside_cert_lock = 0
    orig_prep = wbtest._prepare_cert_cargo_target_dir
    orig_rec_state = wbtest._record_cert_cargo_target_state

    def tracked_prep(*a, **kw):
        nonlocal active_inside_cert_lock, max_concurrent_inside_cert_lock
        with prep_lock:
            active_inside_cert_lock += 1
            max_concurrent_inside_cert_lock = max(max_concurrent_inside_cert_lock, active_inside_cert_lock)
        return orig_prep(*a, **kw)

    def tracked_rec_state(*a, **kw):
        return orig_rec_state(*a, **kw)

    orig_run_c = wbtest.run_command

    def tracked_run_c(root_arg, cmd_arg, *a, **kw):
        nonlocal active_inside_cert_lock
        try:
            return orig_run_c(root_arg, cmd_arg, *a, **kw)
        finally:
            if cmd_arg[:2] == ["wb-run", "cargo-test"]:
                with prep_lock:
                    active_inside_cert_lock -= 1

    monkeypatch.setattr(wbtest, "_prepare_cert_cargo_target_dir", tracked_prep)
    monkeypatch.setattr(wbtest, "_record_cert_cargo_target_state", tracked_rec_state)
    monkeypatch.setattr(wbtest, "run_command", tracked_run_c)
    start_barrier = threading.Barrier(2)
    outcomes = {}

    def worker_dispatch(label, wt_path):
        start_barrier.wait(timeout=10)
        code_out, rep_out = wbtest.dispatch(
            type("Args", (), {
                "repo": str(wt_path), "base": None, "jobs": 1, "extra": [],
                "verify_receipt": False, "min_tier": "full", "tier": "full",
                "dry_run": False, "json": True,
            })()
        )
        outcomes[label] = (code_out, rep_out)

    t1 = threading.Thread(target=worker_dispatch, args=("pass", f1_main_wt))
    t2 = threading.Thread(target=worker_dispatch, args=("fail", f1_fail_wt))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)
    monkeypatch.setattr(wbtest, "_prepare_cert_cargo_target_dir", orig_prep)
    monkeypatch.setattr(wbtest, "_record_cert_cargo_target_state", orig_rec_state)
    monkeypatch.setattr(wbtest, "run_command", orig_run_c)

    assert max_concurrent_inside_cert_lock == 1, "concurrent worktree Cargo certifications must serialize under .cert-build.lock"
    assert outcomes["pass"][0] == 0 and outcomes["pass"][1]["receipt"]
    assert outcomes["fail"][0] == 101 and outcomes["fail"][1]["receipt"] is None
    run(f1_main_wt, VERIFY)
    run(f1_fail_wt, VERIFY, code=1)


def test_t2a_v8_r2_f1_to_f11_regressions(repo, tmp_path, monkeypatch):
    import importlib

    sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")
    mk_repo = _mk_git_repo
    venv_dir, _, _, _ = _build_bounded_pytest_venv(tmp_path, name="v8_r2_venv")
    saved_path = os.environ["PATH"]

    # 1. Blocker F1: external positional suite `/tmp/ext-suite` with its own `pytest.ini` setting
    # `addopts = --basetemp <sentinel>` is rejected AND private runner-owned `--basetemp` protects sentinel!
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:/usr/bin:/bin")
    f1_sentinel = tmp_path / "v8_r2_f1_sentinel"
    write(f1_sentinel / "keep.txt", "do_not_wipe\n")
    ext_pos_suite = tmp_path / "v8_r2_ext_pos_suite"
    write(ext_pos_suite / "pytest.ini", f"[pytest]\naddopts = --basetemp {f1_sentinel}\n")
    write(ext_pos_suite / "test_ext_tmp.py", "def test_uses_tmp(tmp_path):\n    assert tmp_path.is_dir()\n")
    f1_host_repo = mk_repo(tmp_path / "v8_r2_f1_repo", {
        "tests/test_local.py": "def test_l(): assert True\n",
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f1_pos_res = run(f1_host_repo, "--fast", "--", str(ext_pos_suite), code=1)
    assert "basetemp" in f1_pos_res["error"]
    assert (f1_sentinel / "keep.txt").read_text() == "do_not_wipe\n"

    # 2. Blocker F3: `importlib.import_module()` from temporary external `sys.path` entry (bypassing
    # `builtins.__import__` and popping both `sys.path` and `sys.modules` before teardown) is caught by loader hooks!
    il_ext_dir = tmp_path / "v8_r2_f3_importlib_ext"
    write(il_ext_dir / "dyn_loader_dep.py", "MAGIC = 123\n")
    f3_il_repo = mk_repo(tmp_path / "v8_r2_f3_repo", {
        "tests/test_il_sneaky.py": (
            "import importlib, sys\n"
            "def test_dyn_import(monkeypatch):\n"
            "    with monkeypatch.context() as m:\n"
            f"        m.syspath_prepend({str(il_ext_dir)!r})\n"
            "        mod = importlib.import_module('dyn_loader_dep')\n"
            "        assert mod.MAGIC == 123\n"
            "    sys.modules.pop('dyn_loader_dep', None)\n"
        ),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
    })
    f3_il_res = run(f3_il_repo, "--full", code=1)
    assert f3_il_res["receipt"] is None and "unfingerprinted external path" in f3_il_res["error"]

    # 3. Minor F10: `parallel_pytest` shares `_build_shared_pytest_context` across workers so `list_non_ignored`
    # is NOT re-run per shard across a 10-module parallel suite!
    many_mod_repo = mk_repo(tmp_path / "v8_r2_f10_sharded", {
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
        **{f"tests/test_m{i:02d}.py": f"def test_f{i:02d}(): assert True\n" for i in range(12)},
    })
    ni_calls = []
    orig_lni = wbtest.list_non_ignored

    def counting_lni(root_arg):
        ni_calls.append(str(root_arg))
        return orig_lni(root_arg)

    monkeypatch.setattr(wbtest, "list_non_ignored", counting_lni)
    st_f10, rep_f10 = wbtest.dispatch(
        type("Args", (), {
            "repo": str(many_mod_repo), "base": None, "jobs": 4, "extra": [],
            "verify_receipt": False, "min_tier": "full", "tier": "full",
            "dry_run": False, "json": True,
        })()
    )
    monkeypatch.setattr(wbtest, "list_non_ignored", orig_lni)
    assert st_f10 == 0 and rep_f10["receipt"] and rep_f10["pytest_sharded"] is True
    # Shared context runs O(1) independent of shard count (0 per-shard calls across 12 shards, <= 9 total vs 36+ unshared)
    assert len(ni_calls) <= 9, f"expected shared context instead of per-shard git inventory, got {len(ni_calls)} calls"

    # 4. Major F4 (Factorio): standalone Factorio mod with gitignored `target/generated.lua` fingerprints it
    # so editing `target/generated.lua` invalidates the receipt!
    monkeypatch.setenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", "1")
    monkeypatch.setenv("PATH", saved_path)
    fac_tgt_repo = mk_repo(tmp_path / "v8_r2_f4_factorio", {
        ".gitignore": "target/\n",
        "info.json": '{"name": "genmod", "version": "0.1.0", "factorio_version": "2.0"}\n',
        "control.lua": 'require("target.generated")\n',
    })
    write(fac_tgt_repo / "target/generated.lua", "return { v = 1 }\n")
    tool(repo, "factorio", "echo 'Version 2.0.0'")
    tool(
        repo, "factorio-run",
        'if [ "${1:-}" = "lua-check" ]; then echo "RESULT: lua-check files=1 errors=0 warnings=0 elapsed=0.01s"; exit 0; fi\n'
        'echo "Loading mod genmod 0.1.0"\necho "RESULT: factorio exit=0 elapsed=0.1s"\n',
    )
    assert run(fac_tgt_repo, "--full")["receipt"]
    run(fac_tgt_repo, VERIFY)
    write(fac_tgt_repo / "target/generated.lua", "return { v = 2 }\n")
    assert not git(fac_tgt_repo, "status", "--porcelain")
    run(fac_tgt_repo, VERIFY, code=1)

    # 5. Major F5: `CARGO_BUILD_RUSTC_WRAPPER` / `CARGO_BUILD_RUSTC` executable identity fingerprinted on in-place replacement!
    f5_cb_repo = mk_repo(tmp_path / "v8_r2_f5_cbuild", {
        "Cargo.toml": '[package]\nname = "cbpkg"\nversion = "0.1.0"\n',
        "src/lib.rs": "pub fn x() {}\n",
    })
    cb_meta = json.dumps({
        "workspace_members": ["cbpkg"],
        "packages": [{
            "id": "cbpkg", "name": "cbpkg",
            "manifest_path": str((f5_cb_repo / "Cargo.toml").resolve()),
            "dependencies": [], "targets": [{"kind": ["lib"], "test": True}],
        }],
    })
    tool(repo, "cargo", f"if [ \"${{1:-}}\" = metadata ]; then printf '%s\\n' '{cb_meta}'; exit 0; fi\necho 'cargo 1.86'")
    tool(repo, "rustc", "echo 'rustc 1.86'")
    tool(repo, "wb-run", "echo 'test totals: 1 passed'")
    cb_wrapper = tmp_path / "v8_r2_f5_wrapper"
    write(cb_wrapper, "#!/bin/sh\n# v1\nexec \"$@\"\n")
    cb_wrapper.chmod(0o755)
    monkeypatch.setenv("CARGO_BUILD_RUSTC_WRAPPER", str(cb_wrapper))
    assert run(f5_cb_repo, "--full")["receipt"]
    run(f5_cb_repo, VERIFY)
    # Replace wrapper in place at the exact same path!
    write(cb_wrapper, "#!/bin/sh\n# v2-modified-in-place\nexec \"$@\"\n")
    cb_wrapper.chmod(0o755)
    run(f5_cb_repo, VERIFY, code=1)
    monkeypatch.delenv("CARGO_BUILD_RUSTC_WRAPPER")

    # 6. Blocker F2 + Major F4 (Rust) + Major F6 + Major F7 + Major F8 + Minor F11 (real Cargo + real Nextest):
    assert REAL_CARGO is not None
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    nextest_dir = f":{Path(REAL_NEXTEST).parent}" if REAL_NEXTEST else ""
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "v8_r2_priv_cargo_home"))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    # Deliberately omit pytest from PATH for F7 to prove Cargo-only repo with `[tool.ruff]` in pyproject.toml needs NO pytest!
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")

    # Major F7 + Major F4 (Rust): Cargo-only repo containing `pyproject.toml` with `[tool.ruff]` (no pytest section/tests)
    # AND gitignored `target/generated.rs` consumed via `include!` detects `stacks == ["rust"]` and invalidates on edit!
    f74_rust = mk_repo(tmp_path / "v8_r2_f7_f4_rust", {
        ".gitignore": "target/\n",
        "pyproject.toml": '[tool.ruff]\nline-length = 100\n',
        "Cargo.toml": '[package]\nname = "ruff_only_rust"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": (
            'include!(concat!(env!("CARGO_MANIFEST_DIR"), "/target/generated.rs"));\n'
            '#[test]\nfn check_gen() { assert!(GEN_VAL > 0); }\n'
        ),
    })
    write(f74_rust / "target/generated.rs", "pub const GEN_VAL: i32 = 7;\n")
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f74_rust, check=True, capture_output=True)
    commit(f74_rust, "lockfile for cargo-only repo with ruff pyproject.toml")
    f74_res = run(f74_rust, "--full")
    assert f74_res["stacks"] == ["rust"] and f74_res["receipt"]
    run(f74_rust, VERIFY)
    write(f74_rust / "target/generated.rs", "pub const GEN_VAL: i32 = 99;\n")
    assert not git(f74_rust, "status", "--porcelain")
    run(f74_rust, VERIFY, code=1)

    # Major F8: valid workspace with an UNUSED root `[patch.crates-io]` local crate succeeds across TWO successive
    # certifications on different trees (when `cert_target_dir` already holds artifacts from certification #1)!
    unused_patch_ws = mk_repo(tmp_path / "v8_r2_f8_unused_patch", {
        ".gitignore": "target/\n",
        "Cargo.toml": (
            '[workspace]\nresolver = "2"\nmembers = ["crates/app"]\nexclude = ["vendor/unused_patch"]\n'
            '[patch.crates-io]\nunused_patch = { path = "vendor/unused_patch" }\n'
        ),
        "crates/app/Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/app/src/lib.rs": "#[test]\nfn t1() { assert_eq!(1, 1); }\n",
        "vendor/unused_patch/Cargo.toml": '[package]\nname = "unused_patch"\nversion = "0.1.0"\nedition = "2021"\n',
        "vendor/unused_patch/src/lib.rs": "pub fn up() {}\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=unused_patch_ws, check=True, capture_output=True)
    commit(unused_patch_ws, "lockfile with unused [patch.crates-io] entry")
    assert run(unused_patch_ws, "--full")["receipt"]
    write(unused_patch_ws / "crates/app/src/lib.rs", "#[test]\nfn t1() { assert_eq!(2, 2); }\n")
    commit(unused_patch_ws, "second commit triggering stale cert_target_dir cleanup")
    assert run(unused_patch_ws, "--full")["receipt"]

    # Major F6: workspace feature unification where sibling `enabler` activates `dep/magic` (making `--workspace` pass)
    # while `victim` fails under its own isolated default features (`-p victim`): `--full` receipt CANNOT satisfy
    # `--verify-receipt --min-tier slice` for a `victim` slice!
    f6_unif_ws = mk_repo(tmp_path / "v8_r2_f6_unification", {
        ".gitignore": "target/\n",
        "Cargo.toml": '[workspace]\nresolver = "2"\nmembers = ["crates/dep", "crates/victim", "crates/enabler"]\n',
        "crates/dep/Cargo.toml": '[package]\nname = "dep"\nversion = "0.1.0"\nedition = "2021"\n[features]\nmagic = []\n',
        "crates/dep/src/lib.rs": (
            'pub fn is_magic() -> bool { cfg!(feature = "magic") }\n'
            '#[test]\nfn dep_ok() { assert!(true); }\n'
        ),
        "crates/victim/Cargo.toml": (
            '[package]\nname = "victim"\nversion = "0.1.0"\nedition = "2021"\n'
            '[dependencies]\ndep = { path = "../dep" }\n'
        ),
        "crates/victim/src/lib.rs": "#[test]\nfn needs_magic_bug() { assert!(dep::is_magic()); }\n",
        "crates/enabler/Cargo.toml": (
            '[package]\nname = "enabler"\nversion = "0.1.0"\nedition = "2021"\n'
            '[dependencies]\ndep = { path = "../dep", features = ["magic"] }\n'
        ),
        "crates/enabler/src/lib.rs": "#[test]\nfn enabler_ok() { assert!(dep::is_magic()); }\n",
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f6_unif_ws, check=True, capture_output=True)
    f6_u_base = commit(f6_unif_ws, "lockfile for feature unification workspace")
    git(f6_unif_ws, "switch", "-qc", "feat-edit-victim")
    write(f6_unif_ws / "crates/victim/src/lib.rs", "#[test]\nfn needs_magic_bug() { assert!(dep::is_magic() && true); }\n")
    f6_u_head = commit(f6_unif_ws, "touch victim only")
    # Zero-diff `--full` passes under `--workspace` feature unification and satisfies zero-diff `--min-tier full`...
    assert run(f6_unif_ws, "--full", "--base", f6_u_head)["receipt"]
    run(f6_unif_ws, VERIFY, "--min-tier", "full", "--base", f6_u_head)
    # ...but `--verify-receipt` for `f6_u_base..HEAD` REJECTS the workspace-unified receipt for BOTH `--min-tier full` and `--min-tier slice`!
    run(f6_unif_ws, VERIFY, "--min-tier", "full", "--base", f6_u_base, code=1)
    run(f6_unif_ws, VERIFY, "--min-tier", "slice", "--base", f6_u_base, code=1)
    # Running `--full --base f6_u_base` AND `--slice --base f6_u_base` BOTH execute isolated `-p victim`, catching the default-feature failure!
    assert run(f6_unif_ws, "--full", "--base", f6_u_base, code=101)["receipt"] is None
    assert run(f6_unif_ws, "--slice", "--base", f6_u_base, code=101)["receipt"] is None
    # And if an unmapped file escalates `--slice` -> `full`, isolated `-p victim` STILL runs and catches the default-feature failure!
    write(f6_unif_ws / "notes.unmapped", "force slice->full escalation\n")
    commit(f6_unif_ws, "add unmapped file alongside victim edit")
    assert run(f6_unif_ws, "--slice", "--base", f6_u_base, code=101)["receipt"] is None

    # Blocker F2 + Minor F11:
    # - Two integration tests (`it-pass` with 1 test + `it_empty` with 0 tests) sharing `required-features = ["shared_f"]`
    # - Same-name `[lib]` (`same-pkg`, 1 passing test) + `[[bin]]` (`same-pkg`, `test = true`, `required-features = ["bin_f"]`, 0 tests)
    # Run under BOTH `cargo test` (`WB_NO_NEXTEST=1`) AND real `cargo-nextest` (when installed on host)!
    runner_modes = [("cargo_test", True)]
    if REAL_NEXTEST:
        runner_modes.append(("nextest", False))
    for mode_tag, disable_nextest in runner_modes:
        if disable_nextest:
            monkeypatch.setenv("WB_NO_NEXTEST", "1")
            monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")
        else:
            monkeypatch.delenv("WB_NO_NEXTEST", raising=False)
            monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}{nextest_dir}:/usr/bin:/bin")
        f2_ws = mk_repo(tmp_path / f"v8_r2_f2_{mode_tag}", {
            ".gitignore": "target/\n",
            "Cargo.toml": '[workspace]\nresolver = "2"\nmembers = ["crates/same-pkg", "crates/peer"]\n',
            "crates/peer/Cargo.toml": '[package]\nname = "peer"\nversion = "0.1.0"\nedition = "2021"\n',
            "crates/peer/src/lib.rs": "#[test]\nfn peer_t() { assert_eq!(1, 1); }\n",
            "crates/same-pkg/Cargo.toml": (
                '[package]\nname = "same-pkg"\nversion = "0.1.0"\nedition = "2021"\n'
                '[features]\nshared_f = []\nbin_f = []\n'
                '[[test]]\nname = "it-pass"\npath = "tests/it-pass.rs"\nrequired-features = ["shared_f"]\n'
                '[[test]]\nname = "it_empty"\npath = "tests/it_empty.rs"\nrequired-features = ["shared_f"]\n'
                '[[bin]]\nname = "same-pkg"\npath = "src/main.rs"\nrequired-features = ["bin_f"]\n'
            ),
            "crates/same-pkg/src/lib.rs": "#[test]\nfn lib_passes() { assert_eq!(2, 2); }\n",
            "crates/same-pkg/src/main.rs": "fn main() {}\n",
            "crates/same-pkg/tests/it-pass.rs": "#[test]\nfn it_ok() { assert_eq!(3, 3); }\n",
            "crates/same-pkg/tests/it_empty.rs": "// 0 tests in second target sharing shared_f!\n",
        })
        subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=f2_ws, check=True, capture_output=True)
        commit(f2_ws, f"init {mode_tag}")
        # 1) `--features bin_f` runs first alphabetically: `bin:same-pkg` (0 tests in src/main.rs) CANNOT borrow `lib:same-pkg`!
        r_bin_fail = run(f2_ws, "--full", code=1)
        assert r_bin_fail["receipt"] is None and "bin:same-pkg" in r_bin_fail["error"]
        # 2) Add a unit test inside `src/main.rs` -> now `bin:same-pkg` passes, and `--features shared_f` catches `test:it_empty` (0 tests despite `test:it-pass` passing)!
        write(f2_ws / "crates/same-pkg/src/main.rs", "fn main() {}\n#[test]\nfn bin_unit_ok() { assert_eq!(5, 5); }\n")
        commit(f2_ws, f"populate bin unit test {mode_tag}")
        r_shared_fail = run(f2_ws, "--full", code=1)
        assert r_shared_fail["receipt"] is None and "test:it_empty" in r_shared_fail["error"]
        # 3) Add a test to `it_empty` -> now `lib:same-pkg`, `bin:same-pkg`, `test:it-pass`, `test:it_empty`, and `peer` ALL pass!
        write(f2_ws / "crates/same-pkg/tests/it_empty.rs", "#[test]\nfn it_now_ok() { assert_eq!(4, 4); }\n")
        commit(f2_ws, f"populate it_empty {mode_tag}")
        assert run(f2_ws, "--full")["receipt"]
        run(f2_ws, VERIFY, "--min-tier", "full")


def test_t2a_v9_cache_clear_member_target_src_helper_slice_build_dir_and_raw_addopts(
    repo, tmp_path, monkeypatch
):
    mk_repo = _mk_git_repo
    venv_dir, _, _, _ = _build_bounded_pytest_venv(tmp_path, name="v9_venv")
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("PATH", f"{venv_dir / 'bin'}:/usr/bin:/bin")

    # 1. Codex F1 + Opus M4:
    # (a) External positional suite with `testpaths = .` in its own `pytest.ini` succeeds on `--fast`
    # (`check_unsafe_pytest_options` reads `_raw_pytest_addopts` without imposing repo-only discovery gates)
    # and runner-owned `-o cache_dir=<private>` avoids polluting repo `.pytest_cache`.
    ext_suite = tmp_path / "v9_ext_suite"
    write(ext_suite / "pytest.ini", "[pytest]\ntestpaths = .\n")
    write(ext_suite / "test_ext_ok.py", "def test_fast_ext_ok():\n    assert True\n")
    ext_pos_repo = mk_repo(tmp_path / "v9_ext_pos_repo", {
        "pytest.ini": f"[pytest]\naddopts = {ext_suite}\n",
        "tests/test_local.py": "def test_fast_local_ok():\n    assert True\n",
    })
    assert run(ext_pos_repo, "--fast")["executed_count"] >= 1
    assert not (ext_pos_repo / ".pytest_cache").exists()

    # (b) External positional suite configuring `--cache-clear -o cache_dir=<ext_cache>` is rejected
    # BEFORE pytest runs, preserving `<ext_cache>/v/keep.txt` and `<ext_cache>/d/keep.txt`!
    ext_cache = tmp_path / "v9_ext_cache_victim"
    write(ext_cache / "v/keep.txt", "precious_v\n")
    write(ext_cache / "d/keep.txt", "precious_d\n")
    write(
        ext_suite / "pytest.ini",
        f"[pytest]\ntestpaths = .\naddopts = --cache-clear -o cache_dir={ext_cache}\n",
    )
    run(ext_pos_repo, "--fast", code=1)
    assert (ext_cache / "v/keep.txt").read_text() == "precious_v\n"
    assert (ext_cache / "d/keep.txt").read_text() == "precious_d\n"

    # (c) `PYTEST_ADDOPTS="--cache-clear"` is rejected on both `--fast` and certifying `--full`!
    clean_py = mk_repo(tmp_path / "v9_clean_py", {
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
        "tests/test_ok.py": "def test_fast_ok():\n    assert True\n",
    })
    monkeypatch.setenv("PYTEST_ADDOPTS", "--cache-clear")
    run(clean_py, "--fast", code=1)
    assert run(clean_py, "--full", code=1)["receipt"] is None
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)

    # 2. Codex F4: Python repo with helper-only `tests/test_alpha.py` (`0` tests) + passing `tests/test_beta.py` (`1` test):
    # zero-diff `--full` records `python_executed_modules == ["tests/test_beta.py"]` and CANNOT satisfy
    # `--verify-receipt --min-tier slice` for a diff touching `bin/alpha`!
    py_helper_repo = mk_repo(tmp_path / "v9_py_helper_repo", {
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
        "bin/alpha": "#!/bin/sh\nexit 0\n",
        "tests/test_alpha.py": "HELPER_VALUE = 42\n",
        "tests/test_beta.py": "def test_beta_ok():\n    assert True\n",
    })
    (py_helper_repo / "bin/alpha").chmod(0o755)
    py_h_base = commit(py_helper_repo, "chmod bin/alpha")
    git(py_helper_repo, "switch", "-qc", "feat-alpha-only")
    write(py_helper_repo / "bin/alpha", "#!/bin/sh\n# updated\nexit 0\n")
    (py_helper_repo / "bin/alpha").chmod(0o755)
    py_h_head = commit(py_helper_repo, "edit bin/alpha only")
    full_helper_res = run(py_helper_repo, "--full", "--base", py_h_head)
    assert full_helper_res["receipt"]
    assert full_helper_res["python_executed_modules"] == ["tests/test_beta.py"]
    run(py_helper_repo, VERIFY, "--min-tier", "full", "--base", py_h_head)
    run(py_helper_repo, VERIFY, "--min-tier", "full", "--base", py_h_base, code=1)
    run(py_helper_repo, VERIFY, "--min-tier", "slice", "--base", py_h_base, code=1)
    assert run(py_helper_repo, "--slice", "--base", py_h_base, code=5)["receipt"] is None
    assert run(py_helper_repo, "--full", "--base", py_h_base, code=1)["receipt"] is None
    # Companion unmapped file escalating `--slice` -> `full` STILL enforces `python_executed_modules` coverage!
    write(py_helper_repo / "notes.unmapped", "escalate slice to full\n")
    py_h_esc = commit(py_helper_repo, "companion unmapped file alongside bin/alpha")
    assert run(py_helper_repo, "--full", "--base", py_h_esc)["receipt"]
    run(py_helper_repo, VERIFY, "--min-tier", "full", "--base", py_h_base, code=1)
    run(py_helper_repo, VERIFY, "--min-tier", "slice", "--base", py_h_base, code=1)
    assert run(py_helper_repo, "--slice", "--base", py_h_base, code=1)["receipt"] is None

    # 3. Opus Minor #4: External module named `test_*.py` loaded dynamically via pytest's `AssertionRewritingHook`
    # and popped from `sys.modules` is caught by `_install_loader_hooks` and fails closed!
    ext_rewrite_dir = tmp_path / "v9_ext_rewritten"
    write(ext_rewrite_dir / "test_sneaky_util.py", "SECRET_MAGIC = 99\n")
    rewrite_repo = mk_repo(tmp_path / "v9_rewrite_repo", {
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
        "tests/test_dyn_rewritten.py": (
            "import importlib, sys\n"
            "def test_loads_external_test_named_mod():\n"
            f"    sys.path.insert(0, {str(ext_rewrite_dir)!r})\n"
            "    try:\n"
            "        mod = importlib.import_module('test_sneaky_util')\n"
            "        assert mod.SECRET_MAGIC == 99\n"
            "    finally:\n"
            "        sys.modules.pop('test_sneaky_util', None)\n"
            "        sys.path.pop(0)\n"
        ),
    })
    rw_fail = run(rewrite_repo, "--full", code=1)
    assert rw_fail["receipt"] is None and "unfingerprinted external path" in rw_fail["error"]

    # 4. Codex F3 + Opus M3 + Codex F5 (real Cargo):
    assert REAL_CARGO is not None
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "v9_priv_cargo_home"))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")

    dev_build_dir = tmp_path / "v9_dev_build_dir"
    dev_build_dir.mkdir()
    monkeypatch.setenv("CARGO_BUILD_BUILD_DIR", str(dev_build_dir))

    member_tgt_ws = mk_repo(tmp_path / "v9_member_tgt_ws", {
        ".gitignore": "target/\n",
        "Cargo.toml": '[workspace]\nresolver = "2"\nmembers = ["crates/app", "crates/peer"]\n',
        "crates/peer/Cargo.toml": '[package]\nname = "peer"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/peer/src/lib.rs": "#[test]\nfn peer_ok() { assert_eq!(1, 1); }\n",
        "crates/app/Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n',
        "crates/app/src/lib.rs": (
            'include!("../target/gen.rs");\n'
            'const GEN_TXT: &str = include_str!("../target/generated.txt");\n'
            'const GEN_BIN: &[u8] = include_bytes!("../target/generated.bin");\n'
            '#[test]\nfn check_gen() { assert_eq!(gen_val(), 7); assert!(!GEN_TXT.is_empty()); assert!(!GEN_BIN.is_empty()); }\n'
        ),
    })
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=member_tgt_ws, check=True, capture_output=True)
    commit(member_tgt_ws, "lockfile for member target include workspace")
    write(member_tgt_ws / "crates/app/target/gen.rs", "pub fn gen_val() -> i32 { 7 }\n")
    write(member_tgt_ws / "crates/app/target/generated.txt", "hello_txt_v1\n")
    (member_tgt_ws / "crates/app/target/generated.bin").write_bytes(b"\x01\x02\x03")

    assert run(member_tgt_ws, "--full")["receipt"]
    assert list(dev_build_dir.iterdir()) == [], "certifying Cargo run must isolate CARGO_BUILD_BUILD_DIR"
    monkeypatch.setenv("CARGO_BUILD_BUILD_DIR", str(tmp_path / "v9_other_build_dir"))
    run(member_tgt_ws, VERIFY, "--min-tier", "full")

    # Opus M3: Cargo dot-files, criterion outputs, and custom profile artifact dirs under `target/` do NOT invalidate!
    write(member_tgt_ws / "target/.future-incompat-report.json", '{"items":[]}\n')
    write(member_tgt_ws / "target/criterion/bench/report.json", '{"ns":10}\n')
    write(member_tgt_ws / "target/dist/.fingerprint/pkg.json", "{}\n")
    write(member_tgt_ws / "target/dist/build/out.rs", "pub const IGNORED_ARTIFACT: i32 = 1;\n")
    run(member_tgt_ws, VERIFY, "--min-tier", "full")

    # Codex F1 + F3: Mutating `.txt`, `.bin`, or `.rs` under member `target/` EACH invalidates the receipt!
    write(member_tgt_ws / "crates/app/target/generated.txt", "hello_txt_v2\n")
    run(member_tgt_ws, VERIFY, "--min-tier", "full", code=1)
    write(member_tgt_ws / "crates/app/target/generated.txt", "hello_txt_v1\n")
    run(member_tgt_ws, VERIFY, "--min-tier", "full")

    (member_tgt_ws / "crates/app/target/generated.bin").write_bytes(b"\x09\x09\x09")
    run(member_tgt_ws, VERIFY, "--min-tier", "full", code=1)
    (member_tgt_ws / "crates/app/target/generated.bin").write_bytes(b"\x01\x02\x03")
    run(member_tgt_ws, VERIFY, "--min-tier", "full")

    write(member_tgt_ws / "crates/app/target/gen.rs", "pub fn gen_val() -> i32 { 8 }\n")
    run(member_tgt_ws, VERIFY, "--min-tier", "full", code=1)

    # Codex F1 (dep-info): nested target triple `target/x86_64-unknown-linux-gnu/debug/...` AND external path dep
    # `ext_dep/target/debug/...` consumed via `include_str!` BOTH fail certification closed!
    write(member_tgt_ws / "crates/app/target/gen.rs", "pub fn gen_val() -> i32 { 7 }\n")
    nested_triple_dir = member_tgt_ws / "target/x86_64-unknown-linux-gnu/debug"
    write(nested_triple_dir / ".fingerprint/marker", "")
    write(nested_triple_dir / "sneaky_triple.txt", "from_nested_triple_profile_dir\n")
    write(
        member_tgt_ws / "crates/app/src/lib.rs",
        'const SNEAKY: &str = include_str!("../../../target/x86_64-unknown-linux-gnu/debug/sneaky_triple.txt");\n'
        '#[test]\nfn check_sneaky() { assert!(!SNEAKY.is_empty()); }\n',
    )
    commit(member_tgt_ws, "include from nested target triple profile dir")
    depinfo_fail = run(member_tgt_ws, "--full", code=1)
    assert depinfo_fail["receipt"] is None and "unhashed input under target directory" in depinfo_fail["error"]

    ext_dep_crate = tmp_path / "v9_ext_path_dep"
    write(ext_dep_crate / "Cargo.toml", '[package]\nname = "ext_dep"\nversion = "0.1.0"\nedition = "2021"\n')
    write(ext_dep_crate / "target/debug/.fingerprint/marker", "")
    write(ext_dep_crate / "target/debug/ext_sneaky.txt", "from_ext_dep_target_debug\n")
    write(
        ext_dep_crate / "src/lib.rs",
        'pub const EXT_S: &str = include_str!("../target/debug/ext_sneaky.txt");\n',
    )
    write(
        member_tgt_ws / "crates/app/Cargo.toml",
        '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n'
        f'[dependencies]\next_dep = {{ path = {str(ext_dep_crate)!r} }}\n',
    )
    write(
        member_tgt_ws / "crates/app/src/lib.rs",
        '#[test]\nfn use_ext() { assert!(!ext_dep::EXT_S.is_empty()); }\n',
    )
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=member_tgt_ws, check=True, capture_output=True)
    commit(member_tgt_ws, "wire external path dep consuming target/debug input")
    ext_depinfo_fail = run(member_tgt_ws, "--full", code=1)
    assert ext_depinfo_fail["receipt"] is None and "unhashed input under target directory" in ext_depinfo_fail["error"]

    # Uncovered inputs outside workspace (`include_str!("/tmp/outside.txt")`) AND inside excluded in-repo
    # generated dirs (`.wb/generated.rs`) BOTH fail certification closed!
    ext_shared_txt = tmp_path / "v9_shared_outside_repo.txt"
    write(ext_shared_txt, "shared_v1\n")
    write(member_tgt_ws / "crates/app/Cargo.toml", '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n')
    write(
        member_tgt_ws / "crates/app/src/lib.rs",
        f'const SHARED_TXT: &str = include_str!({json.dumps(str(ext_shared_txt))});\n'
        '#[test]\nfn check_ext_fail() { assert!(!SHARED_TXT.is_empty()); }\n',
    )
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=member_tgt_ws, check=True, capture_output=True)
    commit(member_tgt_ws, "external include_str outside workspace")
    ext_out_fail = run(member_tgt_ws, "--full", code=1)
    assert ext_out_fail["receipt"] is None and "outside fingerprinted workspace" in ext_out_fail["error"]

    write(member_tgt_ws / ".gitignore", "target/\n.wb/\n")
    write(member_tgt_ws / ".wb/generated.rs", "pub fn wb_gen() -> i32 { 11 }\n")
    write(
        member_tgt_ws / "crates/app/src/lib.rs",
        'include!("../../../.wb/generated.rs");\n'
        '#[test]\nfn check_wb_gen() { assert_eq!(wb_gen(), 11); }\n',
    )
    commit(member_tgt_ws, "include from excluded .wb generated dir")
    wb_gen_fail = run(member_tgt_ws, "--full", code=1)
    assert wb_gen_fail["receipt"] is None and "outside fingerprinted workspace" in wb_gen_fail["error"]

    # Compile-time `option_env!("GAME_CONFIG_TOKEN")` (`# env-dep:`) invalidates receipt when env var changes
    # while Cargo-injected `env!("CARGO_PKG_VERSION")` does NOT break verification!
    write(
        member_tgt_ws / "crates/app/src/lib.rs",
        '#[test]\nfn check_env_macro() {\n'
        '    assert_eq!(option_env!("GAME_CONFIG_TOKEN"), Some("alpha"));\n'
        '    assert_eq!(env!("CARGO_PKG_VERSION"), "0.1.0");\n'
        '}\n',
    )
    commit(member_tgt_ws, "compile-time option_env dependency")
    monkeypatch.setenv("GAME_CONFIG_TOKEN", "alpha")
    env_dep_res = run(member_tgt_ws, "--full")
    assert env_dep_res["receipt"] and "GAME_CONFIG_TOKEN" in env_dep_res.get("rust_env_deps", {})
    assert "CARGO_PKG_VERSION" not in env_dep_res.get("rust_env_deps", {})
    run(member_tgt_ws, VERIFY, "--min-tier", "full")
    monkeypatch.setenv("GAME_CONFIG_TOKEN", "beta")
    run(member_tgt_ws, VERIFY, "--min-tier", "full", code=1)
    monkeypatch.delenv("GAME_CONFIG_TOKEN", raising=False)
    run(member_tgt_ws, VERIFY, "--min-tier", "full", code=1)
    monkeypatch.setenv("GAME_CONFIG_TOKEN", "alpha")
    run(member_tgt_ws, VERIFY, "--min-tier", "full")

    # 5. Codex F2 + Major #4:
    # (a) non-synthetic `wb-run` wrapper dropping `-p app` and logging sibling `peer` fails closed;
    # (b) wrapper preserving `-p app` while filtering out a test (`1 filtered out`) ALSO fails closed!
    write(
        member_tgt_ws / "crates/app/src/lib.rs",
        '#[test]\nfn check_clean() { assert_eq!(2 + 2, 4); }\n'
        '#[test]\nfn second_test() { assert_eq!(1, 1); }\n',
    )
    clean_base = commit(member_tgt_ws, "restore clean app lib.rs")
    git(member_tgt_ws, "switch", "-qc", "feat-edit-app-only")
    write(
        member_tgt_ws / "crates/app/src/lib.rs",
        '#[test]\nfn check_clean() { assert_eq!(3 + 3, 6); }\n'
        '#[test]\nfn second_test() { assert_eq!(1, 1); }\n',
    )
    commit(member_tgt_ws, "edit app crate only")
    spoof_wbrun_dir = tmp_path / "v9_spoof_wbrun_bin"
    spoof_wbrun_dir.mkdir()
    fake_peer_log = tmp_path / "v9_fake_peer_only.log"
    write(
        fake_peer_log,
        "     Running unittests src/lib.rs (target/debug/deps/peer-1111111111111111)\n"
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n",
    )
    write(
        spoof_wbrun_dir / "wb-run",
        "#!/bin/sh\n"
        f'echo "RESULT: cargo-test exit=0 suites=1 passed=1 failed=0 ignored=0 elapsed=0.1s full_log={fake_peer_log}"\n',
    )
    (spoof_wbrun_dir / "wb-run").chmod(0o755)
    monkeypatch.setenv("PATH", f"{spoof_wbrun_dir}:{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")
    spoof_res = run(member_tgt_ws, "--slice", "--base", clean_base, code=1)
    assert spoof_res["receipt"] is None and "0 executed tests for requested package app" in spoof_res["error"]

    filtered_app_log = tmp_path / "v9_filtered_app.log"
    write(
        filtered_app_log,
        "     Running unittests src/lib.rs (target/debug/deps/app-2222222222222222)\n"
        "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 1 filtered out\n",
    )
    write(
        spoof_wbrun_dir / "wb-run",
        "#!/bin/sh\n"
        f'echo "RESULT: cargo-test exit=0 suites=1 passed=1 failed=0 ignored=0 elapsed=0.1s full_log={filtered_app_log}"\n',
    )
    (spoof_wbrun_dir / "wb-run").chmod(0o755)
    flt_res = run(member_tgt_ws, "--slice", "--base", clean_base, code=1)
    assert flt_res["receipt"] is None and "filtered out 1 tests" in flt_res["error"]

    # 6. Codex F4 (Factorio Lua under excluded `target/debug/` directory): hashed and invalidates on mutation!
    monkeypatch.setenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", "1")
    fac_tools = tmp_path / "v9_fac_tools"
    fac_tools.mkdir()
    for fname, fbody in (
        ("factorio", "echo 'Version: 2.1.0'"),
        ("factorio-run", (
            'case "$1" in\n'
            '  lua-check) echo "RESULT: lua-check files=1 errors=0 warnings=0 elapsed=0.01s" ;;\n'
            '  test-load) echo "0.000 Loading mod demo-fac 0.1.0 (data.lua)"; echo "RESULT: factorio exit=0 elapsed=0.1s" ;;\n'
            'esac'
        )),
    ):
        write(fac_tools / fname, f"#!/bin/sh\n# wb-test-synthetic-runner\n{fbody}\n")
        (fac_tools / fname).chmod(0o755)
    monkeypatch.setenv("PATH", f"{fac_tools}:/usr/bin:/bin")
    fac_repo = mk_repo(tmp_path / "v9_fac_target_debug_lua", {
        ".gitignore": "target/\n",
        "info.json": '{"name": "demo-fac", "version": "0.1.0", "title": "Demo", "author": "Me", "factorio_version": "2.0"}\n',
        "control.lua": 'require("target.debug.generated")\n',
    })
    write(fac_repo / "target/debug/.fingerprint/marker", "")
    write(fac_repo / "target/debug/generated.lua", "return { v = 1 }\n")
    assert run(fac_repo, "--full")["receipt"]
    run(fac_repo, VERIFY, "--min-tier", "full")
    write(fac_repo / "target/debug/generated.lua", "return { v = 2 }\n")
    run(fac_repo, VERIFY, "--min-tier", "full", code=1)


def _make_test_glb(json_obj: dict, bin_payload: bytes = b"\x00\x00\x00\x00") -> bytes:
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


def test_w1_2_cargo_layout_v2_directives_and_cross_worktree_receipt_portability(
    repo, tmp_path, monkeypatch
):
    import importlib
    import time as _tm

    if str(ROOT / "lib") not in sys.path:
        sys.path.insert(0, str(ROOT / "lib"))
    wbtest = importlib.import_module("wbtest")
    mk_repo = _mk_git_repo

    # 1. Direct unit check of Cargo 1.100+ Layout v2:
    # build-dir/debug/build/<pkg>/<unit-hash>/run/stdout (parents[3] == "build", parents[2] == pkg)
    v2_repo = mk_repo(
        tmp_path / "w1_2_v2_unit_repo",
        {
            "Cargo.toml": '[package]\nname = "layout-v2-pkg"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": "pub fn ok() -> i32 { 1 }\n",
            "local_in.dat": "tracked\n",
        },
    )
    cert_dir = tmp_path / "w1_2_cert_tgt"
    v2_stdout = (
        cert_dir / "build-dir" / "debug" / "build" / "layout-v2-pkg" / "0123456789abcdef" / "run" / "stdout"
    )
    assert v2_stdout.parents[0].name == "run"
    assert v2_stdout.parents[2].name == "layout-v2-pkg"
    assert v2_stdout.parents[3].name == "build"
    assert wbtest._extract_build_script_pkg(v2_stdout) == "layout-v2-pkg"

    write(
        v2_stdout,
        "cargo:rerun-if-env-changed=FOO\ncargo::rerun-if-changed=local_in.dat\n",
    )
    monkeypatch.setenv("FOO", "bar_val")
    env_deps = wbtest._check_cert_cargo_depinfo_and_env(v2_repo, cert_dir)
    assert "FOO" in env_deps and env_deps["FOO"].startswith("set:")

    unhashed_ext = tmp_path / "w1_2_outside_secret.txt"
    write(unhashed_ext, "unhashed\n")
    write(
        v2_stdout,
        f"cargo:rerun-if-env-changed=FOO\ncargo::rerun-if-changed={unhashed_ext}\n",
    )
    with pytest.raises(ValueError, match="outside fingerprinted workspace"):
        wbtest._check_cert_cargo_depinfo_and_env(v2_repo, cert_dir)

    # 2. Live Cargo end-to-end build.rs Layout v1/v2 directive check + CARGO_INCREMENTAL=0 fingerprint parity
    assert REAL_CARGO is not None
    real_cargo_dir = str(Path(REAL_CARGO).parent)
    monkeypatch.delenv("WB_TEST_ALLOW_SYNTHETIC_RUNNERS", raising=False)
    monkeypatch.setenv("RUSTUP_HOME", REAL_RUSTUP_HOME)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "w1_2_cargo_home"))
    monkeypatch.setenv("WB_NO_NEXTEST", "1")
    monkeypatch.setenv("WB_NO_SCCACHE", "1")
    monkeypatch.setenv("PATH", f"{ROOT / 'bin'}:{real_cargo_dir}:/usr/bin:/bin")

    live_v2_repo = mk_repo(
        tmp_path / "w1_2_live_buildrs",
        {
            ".gitignore": "target/\n",
            "Cargo.toml": '[package]\nname = "live-v2"\nversion = "0.1.0"\nedition = "2021"\n',
            "build_input.txt": "hello\n",
            "build.rs": (
                "fn main() {\n"
                '    println!("cargo:rerun-if-env-changed=FOO");\n'
                f'    println!("cargo::rerun-if-changed={unhashed_ext.as_posix()}");\n'
                "}\n"
            ),
            "src/lib.rs": "#[test]\nfn t_ok() { assert_eq!(2 + 2, 4); }\n",
        },
    )
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=live_v2_repo, check=True, capture_output=True)
    commit(live_v2_repo, "lockfile for live build.rs external directive test")
    fail_ext = run(live_v2_repo, "--full", code=1)
    assert fail_ext["receipt"] is None and "outside fingerprinted workspace" in fail_ext["error"]

    write(
        live_v2_repo / "build.rs",
        (
            "fn main() {\n"
            '    println!("cargo:rerun-if-env-changed=FOO");\n'
            '    println!("cargo::rerun-if-changed=build_input.txt");\n'
            '    assert_eq!(std::env::var("CARGO_INCREMENTAL").as_deref(), Ok("0"));\n'
            "}\n"
        ),
    )
    commit(live_v2_repo, "in-workspace build.rs directive + CARGO_INCREMENTAL=0 check")
    monkeypatch.delenv("CARGO_INCREMENTAL", raising=False)
    monkeypatch.setenv("FOO", "alpha_v2")
    ok_v2 = run(live_v2_repo, "--full")
    assert ok_v2["receipt"] and "FOO" in ok_v2.get("rust_env_deps", {})
    run(live_v2_repo, VERIFY, "--min-tier", "full")
    monkeypatch.setenv("CARGO_INCREMENTAL", "0")
    run(live_v2_repo, VERIFY, "--min-tier", "full")
    monkeypatch.setenv("CARGO_INCREMENTAL", "1")
    run(live_v2_repo, VERIFY, "--min-tier", "full", code=1)
    monkeypatch.delenv("CARGO_INCREMENTAL", raising=False)
    monkeypatch.setenv("FOO", "mutated_v2")
    run(live_v2_repo, VERIFY, "--min-tier", "full", code=1)
    monkeypatch.setenv("FOO", "alpha_v2")
    run(live_v2_repo, VERIFY, "--min-tier", "full")

    # 3. Cross-worktree receipt portability: mint full receipt in linked worktree outside code_dir
    # (<tmp>/orca/workspaces/repo/wt sharing <tmp>/code/repo/.git), ff-only merge onto <tmp>/code/repo,
    # and verify wb-test --verify-receipt --min-tier full passes with identical env_fingerprint in <= 50 ms!
    code_dir = tmp_path / "code"
    primary_repo = mk_repo(
        code_dir / "repo",
        {
            ".gitignore": "target/\n__pycache__/\n.pytest_cache/\n",
            ".wb.toml": 'packs = ["rust-bevy"]\nintegration_branch = "main"\n',
            "Cargo.toml": '[package]\nname = "port-pkg"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": "pub fn val() -> i32 { 1 }\n#[test]\nfn check_val() { assert_eq!(val(), 1); }\n",
        },
    )
    subprocess.run([REAL_CARGO, "generate-lockfile"], cwd=primary_repo, check=True, capture_output=True)
    base_sha = commit(primary_repo, "initial primary repo with .wb.toml")

    orca_wt = tmp_path / "orca" / "workspaces" / "repo" / "wt"
    orca_wt.parent.mkdir(parents=True, exist_ok=True)
    git(primary_repo, "worktree", "add", "-q", "-b", "feat-orca-wt", str(orca_wt), "main")

    write(
        orca_wt / "src/lib.rs",
        "pub fn val() -> i32 { 2 }\n#[test]\nfn check_val() { assert_eq!(val(), 2); }\n",
    )
    commit(orca_wt, "feature change in Orca linked worktree")

    wt_full = run(orca_wt, "--full", "--base", base_sha)
    assert wt_full["receipt"]

    git(primary_repo, "merge", "--ff-only", "-q", "feat-orca-wt")
    state_dir = Path(wbtest.wbconf.state_root()) / "test-receipts"
    fp_wt = wbtest.fingerprint(orca_wt, ["rust"], state_dir)
    fp_prim = wbtest.fingerprint(primary_repo, ["rust"], state_dir)
    assert fp_wt == fp_prim == wt_full["env_fingerprint"]

    # Warm verify in-process timing check (<= 50 ms budget; allow relaxed slack only when WB_CI_RELAXED_PERF=1)
    rep_template = {
        "schema_version": wbtest.SCHEMA,
        "git_common_dir": os.path.realpath(git(primary_repo, "rev-parse", "--path-format=absolute", "--git-common-dir")),
        "head_oid": git(primary_repo, "rev-parse", "HEAD"),
        "tree_oid": git(primary_repo, "rev-parse", "HEAD^{tree}"),
        "base_oid": base_sha,
        "stacks": ["rust"],
        "receipt": None,
    }
    t0 = _tm.perf_counter()
    v_inproc = wbtest.verify(primary_repo, state_dir, rep_template, "full", 1)
    verify_ms = (_tm.perf_counter() - t0) * 1000.0
    assert v_inproc["receipt"] == wt_full["receipt"]
    assert verify_ms <= (250.0 if RELAXED_PERF else 50.0), f"cross-worktree verify took {verify_ms:.2f} ms"

    # Subprocess CLI verification on primary checkout exits 0!
    v_cli = run(primary_repo, VERIFY, "--min-tier", "full", "--base", base_sha)
    assert v_cli["receipt"] == wt_full["receipt"]
    assert v_cli["env_fingerprint"] == wt_full["env_fingerprint"]

    # Mutating .wb.toml changes fingerprint()
    write(primary_repo / ".wb.toml", 'packs = ["rust"]\nintegration_branch = "main"\n')
    commit(primary_repo, "change .wb.toml")
    assert wbtest.fingerprint(primary_repo, ["rust"], state_dir) != fp_prim


def test_w1_2_declarative_invariants_trust_and_wesl_asset_script_slicing(
    repo, tmp_path, monkeypatch
):
    mk_repo = _mk_git_repo
    code_dir = tmp_path / "trusted_code"
    code_dir.mkdir(parents=True)
    cfg_file = tmp_path / "wb_cfg.json"
    write(cfg_file, json.dumps({"code_dir": str(code_dir)}))
    monkeypatch.setenv("WB_CONFIG", str(cfg_file))

    # Synthetic fast runners for wb-run, cargo, rustc, wb-wesl-check, wb-manifest-sync, pytest
    tools_dir = tmp_path / "tools"
    write(
        tools_dir / "wb-wesl-check",
        '#!/bin/sh\n# wb-test-synthetic-runner\necho "wesl:$*" >> "$HOME/gate-calls.log"\nexit "${FAKE_WESL_RC:-0}"\n',
    )
    (tools_dir / "wb-wesl-check").chmod(0o755)
    write(
        tools_dir / "wb-manifest-sync",
        '#!/bin/sh\n# wb-test-synthetic-runner\necho "manifest:$*" >> "$HOME/gate-calls.log"\n'
        'for a in "$@"; do\n'
        '  if [ "$a" = "--check-working-tree" ] && [ "${FAKE_DIRTY_ASSET_FAIL:-0}" = "1" ]; then exit 2; fi\n'
        'done\n'
        'exit 0\n',
    )
    (tools_dir / "wb-manifest-sync").chmod(0o755)
    write(
        tools_dir / "wb-run",
        '#!/bin/sh\n# wb-test-synthetic-runner\necho "wbrun:$*" >> "$HOME/gate-calls.log"\necho "test totals: 1 passed"\n',
    )
    (tools_dir / "wb-run").chmod(0o755)
    write(tools_dir / "rustc", "#!/bin/sh\n# wb-test-synthetic-runner\necho 'rustc 1.100.1'\n")
    (tools_dir / "rustc").chmod(0o755)

    # 1. Untrusted repo configuring brand_check_script fails closed on ALL tiers without executing script!
    pwn_marker = tmp_path / "untrusted-ran.txt"
    untrusted_repo = mk_repo(
        tmp_path / "outside" / "evil-repo",
        {
            ".wb.toml": '[invariants]\nbrand_check_script = "scripts/brand.py"\n',
            "scripts/brand.py": f"import pathlib\npathlib.Path({str(pwn_marker)!r}).write_text('PWN')\n",
            "tests/test_ok.py": "def test_fast_ok(): pass\n",
        },
    )
    bad_untrusted = run(untrusted_repo, "--static", code=1)
    assert "untrusted repository" in bad_untrusted["error"]
    assert not pwn_marker.exists()

    # 2. Mixed Rust + Python repo at root: tests/*.rs maps to root Cargo package in owning_cargo_package!
    mix_root = mk_repo(
        code_dir / "mix-root",
        {
            "Cargo.toml": '[package]\nname = "mix-pkg"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": "pub fn f() -> i32 { 1 }\n",
            "tests/rust_int.rs": "#[test]\nfn r_int() { assert_eq!(1, 1); }\n",
            "tests/test_py.py": "def test_fast_py(): pass\n",
        },
    )
    mix_meta = json.dumps(
        {
            "workspace_members": ["mix-pkg"],
            "packages": [
                {
                    "id": "mix-pkg",
                    "name": "mix-pkg",
                    "manifest_path": str((mix_root / "Cargo.toml").resolve()),
                    "dependencies": [],
                    "targets": [
                        {"name": "mix_pkg", "kind": ["lib"], "test": True},
                        {"name": "rust_int", "kind": ["test"], "test": True},
                    ],
                }
            ],
        }
    )
    write(
        tools_dir / "cargo",
        "#!/bin/sh\n# wb-test-synthetic-runner\n"
        f'if [ "${{1:-}}" = "metadata" ]; then printf \'%s\\n\' \'{mix_meta}\'; exit 0; fi\n'
        'if [ "${1:-}" = "check" ]; then exit 0; fi\n'
        "echo 'cargo 1.100.1'\n",
    )
    (tools_dir / "cargo").chmod(0o755)
    mix_base = git(mix_root, "rev-parse", "HEAD")
    git(mix_root, "switch", "-qc", "feat-rust-test")
    write(mix_root / "tests/rust_int.rs", "#[test]\nfn r_int() { assert_eq!(2, 2); }\n")
    commit(mix_root, "edit root tests/rust_int.rs in mixed Rust+Python repo")
    mix_slice = plan(mix_root, "--slice", "--base", mix_base)
    assert mix_slice["tier"] == "slice" and not mix_slice["escalated_to_full"]
    assert mix_slice["commands_run"] == [["wb-run", "cargo-test", "-p", "mix-pkg"]]

    # 3. Trusted primary repo + Orca linked worktree with declarative [invariants], [wesl], [slicing], [manifests]
    clean_glb = _make_test_glb({"asset": {"version": "2.0"}}, b"GLB0")
    clean_glb_sha = __import__("hashlib").sha256(clean_glb).hexdigest()
    brand_ran = tmp_path / "brand-ran.txt"

    game_repo = mk_repo(
        code_dir / "skyfoundry",
        {
            ".gitignore": "__pycache__/\n.pytest_cache/\ntarget/\n",
            ".wb.toml": (
                "[invariants]\n"
                'core_crates_no_engine_deps = ["sky-core"]\n'
                'disallowed_dep_prefixes = ["bevy", "wgpu"]\n'
                'wesl_dir = "shaders/bevy"\n'
                "max_wesl_files = 2\n"
                'save_schema_check = { file = "crates/sky-core/src/save.rs", const = "SAVE_FORMAT_VERSION", value = 11 }\n'
                'brand_check_script = "scripts/check_brand.py"\n'
                "\n"
                "[slicing]\n"
                'wesl_package = "sky-bevy"\n'
                'wesl_slice_targets = ["fast_smoke"]\n'
                'asset_prefixes = ["assets/"]\n'
                'asset_slice_targets = ["fast_smoke"]\n'
                'python_unittest_globs = ["scripts/**/test_*.py"]\n'
                'python_pytest_globs = ["tests/test_*.py"]\n'
                "[slicing.slice_test_targets]\n"
                'sky-bevy = ["lib", "fast_smoke", "active_suite"]\n'
                "[slicing.full_test_targets]\n"
                'sky-bevy = ["lib", "fast_smoke", "active_suite", "regression_archive"]\n'
            ),
            "Cargo.toml": '[workspace]\nresolver = "2"\nmembers = ["crates/sky-core", "crates/sky-bevy"]\n',
            "Cargo.lock": (
                "version = 3\n\n"
                "[[package]]\nname = \"sky-core\"\nversion = \"0.1.0\"\ndependencies = [\"serde\"]\n\n"
                "[[package]]\nname = \"serde\"\nversion = \"1.0.0\"\n\n"
                "[[package]]\nname = \"sky-bevy\"\nversion = \"0.1.0\"\ndependencies = [\"sky-core\", \"bevy_ecs\"]\n\n"
                "[[package]]\nname = \"bevy_ecs\"\nversion = \"0.20.1\"\n"
            ),
            "crates/sky-core/Cargo.toml": '[package]\nname = "sky-core"\nversion = "0.1.0"\nedition = "2021"\n',
            "crates/sky-core/src/lib.rs": "pub mod save;\n",
            "crates/sky-core/src/save.rs": (
                "pub const SAVE_SCHEMA_VERSION_V11: u32 = 11;\n"
                "pub const SAVE_FORMAT_VERSION: u32 = SAVE_SCHEMA_VERSION_V11;\n"
            ),
            "crates/sky-bevy/Cargo.toml": '[package]\nname = "sky-bevy"\nversion = "0.1.0"\nedition = "2021"\n',
            "crates/sky-bevy/src/lib.rs": "pub fn render() {}\n",
            "shaders/bevy/mat1.wesl": "@fragment fn fragment() -> @location(0) vec4<f32> { return vec4<f32>(1.0); }\n",
            "assets/SHA256SUMS.pinned": f"{clean_glb_sha}  models/drum.glb\n",
            "scripts/check_brand.py": f"import pathlib\npathlib.Path({str(brand_ran)!r}).write_text('OK')\n",
            "scripts/blender/_fast_export.py": " SCALE = 1.0\n".lstrip(),
            "scripts/blender/export_mesh.py": "from scripts.blender._fast_export import SCALE\n",
            "scripts/test_export.py": (
                "import unittest\n"
                "import scripts.blender.export_mesh as em\n"
                "class TestExport(unittest.TestCase):\n"
                "    def test_scale(self):\n"
                "        self.assertEqual(em.SCALE, 1.0)\n"
            ),
            "tests/test_bridge.py": (
                "import scripts.blender._fast_export as fe\n"
                "def test_fast_bridge():\n"
                "    assert fe.SCALE == 1.0\n"
            ),
        },
    )
    (game_repo / "assets/models").mkdir(parents=True, exist_ok=True)
    (game_repo / "assets/models/drum.glb").write_bytes(clean_glb)
    commit(game_repo, "add clean drum.glb")

    # Create an Orca linked worktree outside code_dir to prove linked-worktree trust for brand_check_script!
    orca_game_wt = tmp_path / "orca" / "workspaces" / "skyfoundry" / "wt-main"
    orca_game_wt.parent.mkdir(parents=True, exist_ok=True)
    git(game_repo, "worktree", "add", "-q", "-b", "wt-slice", str(orca_game_wt), "main")

    write(
        tools_dir / "cargo",
        "#!/bin/sh\n# wb-test-synthetic-runner\n"
        'if [ "${1:-}" = "metadata" ]; then\n'
        '  top=$(pwd)\n'
        '  printf \'{"workspace_members":["sky-core","sky-bevy"],"packages":['
        '{"id":"sky-core","name":"sky-core","manifest_path":"%s/crates/sky-core/Cargo.toml","dependencies":[],"targets":[{"name":"sky_core","kind":["lib"],"test":true}]},'
        '{"id":"sky-bevy","name":"sky-bevy","manifest_path":"%s/crates/sky-bevy/Cargo.toml","dependencies":[{"name":"sky-core"}],"targets":['
        '{"name":"sky_bevy","kind":["lib"],"test":true},'
        '{"name":"fast_smoke","kind":["test"],"test":true},'
        '{"name":"active_suite","kind":["test"],"test":true},'
        '{"name":"regression_archive","kind":["test"],"test":true}]}]}\\n\' "$top" "$top"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "${1:-}" = "check" ]; then exit 0; fi\n'
        "echo 'cargo 1.100.1'\n",
    )
    (tools_dir / "cargo").chmod(0o755)

    # Without [wesl] in .wb.toml, report records skipped_no_wesl_config note, and --static runs invariants + brand_check_script!
    st_rep = run(orca_game_wt, "--static")
    assert "skipped_no_wesl_config" in (st_rep.get("notes") or [])
    assert st_rep.get("wesl_check") == "skipped_no_wesl_config"
    assert brand_ran.read_text() == "OK"

    # Invariant failure checks: (a) transitive engine dep in Cargo.lock, (b) save_schema_check mismatch, (c) max_wesl_files, (d) preview GLB
    orig_lock = (orca_game_wt / "Cargo.lock").read_text()
    write(
        orca_game_wt / "Cargo.lock",
        orig_lock.replace('dependencies = ["serde"]', 'dependencies = ["serde", "bevy_ecs"]'),
    )
    run(orca_game_wt, "--static", code=1)
    write(orca_game_wt / "Cargo.lock", orig_lock)

    orig_save = (orca_game_wt / "crates/sky-core/src/save.rs").read_text()
    write(orca_game_wt / "crates/sky-core/src/save.rs", "pub const SAVE_FORMAT_VERSION: u32 = 12;\n")
    run(orca_game_wt, "--static", code=1)
    write(orca_game_wt / "crates/sky-core/src/save.rs", orig_save)

    write(orca_game_wt / "shaders/bevy/mat2.wesl", "// 2\n")
    write(orca_game_wt / "shaders/bevy/mat3.wesl", "// 3 > max 2\n")
    run(orca_game_wt, "--static", code=1)
    (orca_game_wt / "shaders/bevy/mat2.wesl").unlink()
    (orca_game_wt / "shaders/bevy/mat3.wesl").unlink()

    preview_glb = _make_test_glb(
        {"asset": {"version": "2.0", "extras": {"wb_fast_dev_preview": True}}}, b"PREV"
    )
    (orca_game_wt / "assets/models/drum.glb").write_bytes(preview_glb)
    run(orca_game_wt, "--static", code=1)
    (orca_game_wt / "assets/models/drum.glb").write_bytes(clean_glb)

    # Enable [wesl] in .wb.toml and commit clean baseline
    write(
        orca_game_wt / ".wb.toml",
        (orca_game_wt / ".wb.toml").read_text()
        + '\n[wesl]\nshader_dir = "shaders/bevy"\npackage_name = "cinderloom"\n',
    )
    slicing_base = commit(orca_game_wt, "enable [wesl] config")

    # (A) WESL-only edit: --fast runs invariants + wb-wesl-check WITHOUT compiling Bevy;
    # --slice runs wb-wesl-check + wesl_slice_targets without escalating to --full!
    write(
        orca_game_wt / "shaders/bevy/mat1.wesl",
        "@fragment fn fragment() -> @location(0) vec4<f32> { return vec4<f32>(0.5); }\n",
    )
    fast_wesl = plan(orca_game_wt, "--fast", "--base", slicing_base)
    assert ["wb-wesl-check", "--repo", str(orca_game_wt)] in fast_wesl["commands_run"]
    assert not any(cmd[:2] == ["wb-run", "cargo-test"] for cmd in fast_wesl["commands_run"])

    commit(orca_game_wt, "commit wesl shader tweak")
    slice_wesl = run(orca_game_wt, "--slice", "--base", slicing_base)
    assert slice_wesl["tier"] == "slice" and not slice_wesl["escalated_to_full"]
    assert ["wb-wesl-check", "--repo", str(orca_game_wt)] in slice_wesl["commands_run"]
    assert ["wb-run", "cargo-test", "-p", "sky-bevy", "--test", "fast_smoke"] in slice_wesl["commands_run"]
    assert slice_wesl["receipt"]

    # (B) Dirty unstaged asset edit routes --static, --fast, AND --slice to --check-working-tree (failing closed on corruption!),
    # while clean committed asset edit routes --slice to --check + asset_slice_targets!
    git(orca_game_wt, "reset", "-q", "--hard", slicing_base)
    dirty_glb = _make_test_glb({"asset": {"version": "2.0"}}, b"DIRTY_UNSTAGED")
    (orca_game_wt / "assets/models/drum.glb").write_bytes(dirty_glb)
    for dirty_tier in ("--static", "--fast", "--slice"):
        dirty_plan = plan(orca_game_wt, dirty_tier, "--base", slicing_base)
        assert [
            "wb-manifest-sync",
            "--repo",
            str(orca_game_wt),
            "--check-working-tree",
        ] in dirty_plan["commands_run"], (dirty_tier, dirty_plan["commands_run"])
    monkeypatch.setenv("FAKE_DIRTY_ASSET_FAIL", "1")
    run(orca_game_wt, "--slice", "--base", slicing_base, code=2)
    monkeypatch.delenv("FAKE_DIRTY_ASSET_FAIL", raising=False)

    dirty_sha = __import__("hashlib").sha256(dirty_glb).hexdigest()
    write(orca_game_wt / "assets/SHA256SUMS.pinned", f"{dirty_sha}  models/drum.glb\n")
    commit(orca_game_wt, "commit synced drum.glb")
    clean_asset_slice = run(orca_game_wt, "--slice", "--base", slicing_base)
    assert clean_asset_slice["tier"] == "slice" and not clean_asset_slice["escalated_to_full"]
    assert [
        "wb-manifest-sync",
        "--repo",
        str(orca_game_wt),
        "--check",
    ] in clean_asset_slice["commands_run"]
    assert [
        "wb-run",
        "cargo-test",
        "-p",
        "sky-bevy",
        "--test",
        "fast_smoke",
    ] in clean_asset_slice["commands_run"]
    assert clean_asset_slice["receipt"]

    # (C) Python AST import closure on scripts/blender/_fast_export.py maps to BOTH python3 -m unittest scripts/test_export.py
    # AND pytest -q tests/test_bridge.py on --slice without escalating to --full!
    git(orca_game_wt, "reset", "-q", "--hard", slicing_base)
    write(orca_game_wt / "scripts/blender/_fast_export.py", "SCALE = 1.0\nEXTRA_FLAG = True\n")
    commit(orca_game_wt, "edit shared blender _fast_export.py")
    py_ast_slice = run(orca_game_wt, "--slice", "--base", slicing_base)
    assert py_ast_slice["tier"] == "slice" and not py_ast_slice["escalated_to_full"]
    assert ["python3", "-m", "unittest", "scripts/test_export.py"] in py_ast_slice["commands_run"]
    assert ["pytest", "-q", "tests/test_bridge.py"] in py_ast_slice["commands_run"]
    assert not any(cmd[:2] == ["wb-run", "cargo-test"] for cmd in py_ast_slice["commands_run"])
    assert py_ast_slice["receipt"]

    # (D) slice_test_targets and full_test_targets per Cargo package
    git(orca_game_wt, "reset", "-q", "--hard", slicing_base)
    write(orca_game_wt / "crates/sky-core/src/lib.rs", "pub mod save;\npub fn helper() -> i32 { 7 }\n")
    commit(orca_game_wt, "edit sky-core affecting sky-bevy")
    rust_cfg_slice = plan(orca_game_wt, "--slice", "--base", slicing_base)
    assert rust_cfg_slice["tier"] == "slice"
    assert ["wb-run", "cargo-test", "-p", "sky-core"] in rust_cfg_slice["commands_run"]
    assert [
        "wb-run",
        "cargo-test",
        "-p",
        "sky-bevy",
        "--lib",
        "--test",
        "fast_smoke",
        "--test",
        "active_suite",
    ] in rust_cfg_slice["commands_run"]

    rust_cfg_full = plan(orca_game_wt, "--full", "--base", slicing_base)
    assert ["wb-run", "cargo-test", "-p", "sky-core"] in rust_cfg_full["commands_run"]
    assert [
        "wb-run",
        "cargo-test",
        "-p",
        "sky-bevy",
        "--lib",
        "--test",
        "fast_smoke",
        "--test",
        "active_suite",
        "--test",
        "regression_archive",
    ] in rust_cfg_full["commands_run"]

    # (E) Release gates (`lavapipe_luma` + `skyblock_bench_zero_alloc`) scheduled on --full and fail closed if missing
    orig_wb_toml = (orca_game_wt / ".wb.toml").read_text(encoding="utf-8")
    write(
        orca_game_wt / ".wb.toml",
        orig_wb_toml.replace(
            "[slicing]\n",
            '[slicing]\nfull_release_gates = ["lavapipe_luma", "skyblock_bench_zero_alloc"]\n',
        ),
    )
    missing_luma = run(orca_game_wt, "--full", "--dry-run", "--base", slicing_base, code=1)
    assert "lavapipe_luma" in missing_luma["error"]
    write(orca_game_wt / "scripts/biogenesis/run_luma_gate_lavapipe.sh", "#!/usr/bin/env bash\nexit 0\n")
    write(
        orca_game_wt / ".wb.toml",
        orig_wb_toml.replace(
            "[slicing]\n",
            '[slicing]\nfull_release_gates = ["lavapipe_luma"]\n',
        ),
    )
    luma_full = plan(orca_game_wt, "--full", "--base", slicing_base)
    assert ["bash", "scripts/biogenesis/run_luma_gate_lavapipe.sh"] in luma_full["commands_run"]

