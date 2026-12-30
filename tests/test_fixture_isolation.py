"""Integration checks for isolated copies of a default workbench installation."""

import hashlib
import json
import shlex
import os
import stat
import subprocess
from pathlib import Path

import pytest
from _wb_test_helpers import REPO, _env, _ensure_fast_host_stubs, _isolated_paths


def _install(home: Path, *args: str):
    env = _env(home, {"PYTHONDONTWRITEBYTECODE": "1"})
    return subprocess.run(
        [str(REPO / "install.sh"), *args],
        env=env,
        check=True,
        text=True,
        capture_output=True,
    )


def _snapshot(home: Path):
    """Compare modes, targets and contents independently of the HOME prefix."""
    result = {}
    hooks = home / ".local/share/factorio-workbench/git-hooks"
    lock = hashlib.sha256(bytes(hooks.resolve())).hexdigest()[:32] + ".lock"
    for path in home.rglob("*"):
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            contents = os.readlink(path).encode()
        elif stat.S_ISREG(mode):
            contents = path.read_bytes()
        else:
            assert stat.S_ISDIR(mode)
            contents = b""
        result[str(path.relative_to(home)).replace(lock, "$HOOK_LOCK")] = (
            mode,
            contents.replace(bytes(home), b"$HOME"),
        )
    return result


def test_installed_home_clones_are_independent(
    tmp_path,
    _installed_home_template,
    clone_installed_home,
):
    template = _installed_home_template.path
    original = _snapshot(template)
    a = clone_installed_home(tmp_path / "a")
    b = clone_installed_home(tmp_path / "b")
    for home in (a, b):
        check = _install(home, "check")
        assert "git-pre-push" in check.stdout
        assert str(template) not in check.stdout + check.stderr

    sibling = _snapshot(b)
    assert _snapshot(a) == sibling
    assert all(not mode & 0o222 for mode, _ in original.values())
    seen = set()
    for root in (template, a, b):
        inodes = {p.lstat().st_ino for p in root.rglob("*")}
        assert seen.isdisjoint(inodes)
        seen.update(inodes)
    for path in b.rglob("*"):
        if path.is_file():
            assert bytes(template) not in path.read_bytes()

    binary = a / ".local/bin/wb-status"
    binary.chmod(0o600)
    with binary.open("r+b") as stream:
        stream.write(b"changed")
    (a / ".codex/hooks.json").write_bytes(b"")
    assert _snapshot(template) == original
    assert _snapshot(b) == sibling


def test_cloned_home_matches_fresh_install_through_upgrade_and_uninstall(
    tmp_path,
    clone_installed_home,
):
    fresh = tmp_path / "fresh home"
    _install(fresh)
    clone = clone_installed_home(tmp_path / "clone home")
    assert _snapshot(clone) == _snapshot(fresh)
    for args in ((), ("uninstall",)):
        for home in (clone, fresh):
            _install(home, *args)
        assert _snapshot(clone) == _snapshot(fresh)


def test_clone_escapes_quoted_home(tmp_path, clone_installed_home):
    home = clone_installed_home(tmp_path / 'home "quoted" # ; \\ path')
    share = home / ".local/share/factorio-workbench"
    state = json.loads((share / "install-state.json").read_text())
    assert state["git_hooks"]["hooks_dir"] == str(share / "git-hooks")
    assert str(home / ".local/bin/wb-status") in state["file_digests"]
    for relative in (".codex/hooks.json", ".gemini/config/hooks.json"):
        hooks = json.loads((home / relative).read_text())
        assert json.dumps(str(share / "hooks"))[1:-1] in json.dumps(hooks)
    hooks_path = subprocess.check_output(
        ["git", "config", "--global", "--get", "core.hooksPath"], env=_env(home), text=True
    )
    assert hooks_path.rstrip("\n") == str(share / "git-hooks")
    command = (share / "git-hooks/pre-push").read_text().splitlines()[-1]
    assert shlex.split(command)[1] == str(home / ".local/bin/wb-git-pre-push")
    _install(home, "check")


def test_env_removes_host_overrides_before_applying_test_values(tmp_path, monkeypatch):
    keys = (
        "WB_MODE",
        "WB_AUTHOR_FAMILY",
        "WB_REVIEW_SANDBOX",
        "REVIEW_SKIP",
        "FACTORIO_AGENT_LAB_DIR",
        "FACTORIO_BIN",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "XDG_STATE_HOME",
        "AGY_STUB_LOG",
        "AGY_STUB_STATUS",
        "WB_CONFIG",
        "WB_STATE",
        "WB_MEMORY_DIR",
        "FACTORIO_WB_CONFIG",
        "FACTORIO_WB_STATE",
        "FACTORIO_WB_MEMORY_DIR",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_CONFIG_GLOBAL",
    )
    for key in keys:
        monkeypatch.setenv(key, "inherited")
    assert not set(keys).intersection(_env(tmp_path))
    overrides = dict.fromkeys(keys, "explicit")
    assert overrides.items() <= _env(tmp_path, overrides).items()


def test_in_process_fixture_clears_inherited_xdg_and_harness_paths(monkeypatch, request):
    for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "VAULT_DIR", "CODEX_HOME", "REVIEW_SKIP"):
        monkeypatch.setenv(key, "/tmp/host-leak")
    request.getfixturevalue("_isolate_in_process_tools")
    for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "VAULT_DIR", "CODEX_HOME", "REVIEW_SKIP"):
        assert key not in os.environ


def test_symlinked_home_and_helper_dirs_rejected_before_chmod(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    outside.chmod(0o755)
    (outside / "sentinel.txt").write_text("intact\n", encoding="utf-8")

    sym_home = tmp_path / "sym-home"
    sym_home.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        _isolated_paths(sym_home)
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755

    real_home = tmp_path / "real-home"
    real_home.mkdir()
    (real_home / ".runtime").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        _isolated_paths(real_home)
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755

    real_home2 = tmp_path / "real-home2"
    real_home2.mkdir()
    (real_home2 / ".wb-fast-host-stubs").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        _ensure_fast_host_stubs(real_home2)
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755
    assert (outside / "sentinel.txt").read_text(encoding="utf-8") == "intact\n"


def test_reviewer_host_clis_are_fail_closed_stubs_and_per_test_overridable(tmp_path):
    import shutil

    env = _env(tmp_path)
    for cli in ("codex", "agy", "gemini", "claude"):
        resolved = shutil.which(cli, path=env["PATH"])
        assert resolved and ".wb-fast-host-stubs" in resolved
        ver = subprocess.run([resolved, "--version"], env=env, capture_output=True, text=True)
        assert ver.returncode == 0
        blocked = subprocess.run([resolved, "exec", "review"], env=env, capture_output=True, text=True)
        assert blocked.returncode == 97
        assert "unexpected unstubbed" in blocked.stderr

    override_dir = tmp_path / ".local" / "bin"
    override_dir.mkdir(parents=True, exist_ok=True)
    custom_agy = override_dir / "agy"
    custom_agy.write_text("#!/bin/sh\necho 'Verdict: OK'\n", encoding="utf-8")
    custom_agy.chmod(0o755)
    resolved_override = shutil.which("agy", path=env["PATH"])
    assert resolved_override == str(custom_agy)
    ok = subprocess.run([resolved_override, "review"], env=env, capture_output=True, text=True)
    assert ok.returncode == 0 and "Verdict: OK" in ok.stdout


def test_incomplete_stub_dirs_fail_closed_orca_systemctl_and_stub_env_vars(tmp_path, monkeypatch):
    import shutil
    from _wb_test_helpers import _fast_no_orca

    # F1: sentinel host directory later on PATH cannot be reached through incomplete/non-exec stubs
    sentinel_dir = tmp_path / "host_sentinel_bin"
    sentinel_dir.mkdir()
    sentinel_marker = tmp_path / "host_sentinel_ran"
    sentinel_codex = sentinel_dir / "codex"
    sentinel_codex.write_text(
        f"#!/bin/sh\necho ran > '{sentinel_marker}'\nexit 0\n",
        encoding="utf-8",
    )
    sentinel_codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{sentinel_dir}:{os.environ.get('PATH', '')}")

    empty_home = tmp_path / "empty_stubs_home"
    (empty_home / ".wb-fast-host-stubs").mkdir(parents=True)
    with pytest.raises(ValueError, match="Missing required host stub"):
        _env(empty_home)

    good_home = tmp_path / "good_stubs_home"
    env_good = _env(good_home)
    codex_stub = good_home / ".wb-fast-host-stubs/codex"
    codex_stub.chmod(0o644)
    with pytest.raises(ValueError, match="Non-regular or non-executable"):
        _env(good_home)
    codex_stub.unlink()
    codex_stub.symlink_to(sentinel_codex)
    with pytest.raises(ValueError, match="symlinked stub"):
        _env(good_home)
    assert not sentinel_marker.exists()

    # F2: orca, orca-ide, systemctl allowlist expected probes and reject unexpected ops with 97;
    # _fast_no_orca does NOT shadow codex with exit 0.
    fresh_home = tmp_path / "f2_home"
    env_f2 = _env(fresh_home)
    orca_bin = shutil.which("orca", path=env_f2["PATH"])
    sc_bin = shutil.which("systemctl", path=env_f2["PATH"])
    assert subprocess.run([orca_bin, "worktree", "list"], env=env_f2, capture_output=True).returncode == 0
    assert subprocess.run([orca_bin, "worktree", "rm", "victim"], env=env_f2, capture_output=True).returncode == 97
    assert subprocess.run([orca_bin, "open"], env=env_f2, capture_output=True).returncode == 97
    assert subprocess.run([sc_bin, "--user", "daemon-reload"], env=env_f2, capture_output=True).returncode == 0
    assert subprocess.run([sc_bin, "reboot"], env=env_f2, capture_output=True).returncode == 97
    assert subprocess.run([sc_bin, "--user", "mask", "foo"], env=env_f2, capture_output=True).returncode == 97

    no_orca_home = tmp_path / "no_orca_home"
    _fast_no_orca(no_orca_home)
    env_no = _env(no_orca_home)
    codex_no = shutil.which("codex", path=env_no["PATH"])
    assert ".wb-fast-host-stubs" in codex_no
    assert subprocess.run([codex_no, "exec", "x"], env=env_no, capture_output=True).returncode == 97
    orca_no = shutil.which("orca", path=env_no["PATH"])
    assert subprocess.run([orca_no, "--help"], env=env_no, capture_output=True).returncode == 1
    assert subprocess.run([orca_no, "worktree", "rm", "x"], env=env_no, capture_output=True).returncode == 97

    # F3: inherited STUB_AGY_*, STUB_CODEX_*, FAKE_*, and ORCA_* control variables are stripped before extra
    ext_sentinel = tmp_path / "external_agy_args.json"
    ext_sentinel.write_text("UNTOUCHED\n", encoding="utf-8")
    for k in (
        "STUB_AGY_ARGS_FILE", "STUB_AGY_COUNT_FILE", "STUB_AGY_MODE",
        "STUB_CODEX_MODE", "STUB_CODEX_ECHO", "FAKE_SCCACHE_MODE", "ORCA_ENVIRONMENT",
    ):
        monkeypatch.setenv(k, str(ext_sentinel))
    scrubbed = _env(tmp_path / "f3_home")
    for k in (
        "STUB_AGY_ARGS_FILE", "STUB_AGY_COUNT_FILE", "STUB_AGY_MODE",
        "STUB_CODEX_MODE", "STUB_CODEX_ECHO", "FAKE_SCCACHE_MODE", "ORCA_ENVIRONMENT",
    ):
        assert k not in scrubbed
    explicit = _env(tmp_path / "f3_home", {"STUB_AGY_MODE": "ok"})
    assert explicit["STUB_AGY_MODE"] == "ok"
    assert ext_sentinel.read_text(encoding="utf-8") == "UNTOUCHED\n"

    # Colon in root path is rejected before constructing PATH; extra fixture markers stripped; orca/orca-ide skills restricted
    colon_home = tmp_path / "bad:colon"
    colon_home.mkdir()
    with pytest.raises(ValueError, match="PATH separator"):
        _env(colon_home)
    for extra_k in ("VIEWER_RAN_MARKER", "EXPECT_FAST_DEV", "W1_CODEX_MODE", "W3_CARGO_MODE"):
        monkeypatch.setenv(extra_k, str(ext_sentinel))
    scrubbed2 = _env(tmp_path / "f3_home2")
    for extra_k in ("VIEWER_RAN_MARKER", "EXPECT_FAST_DEV", "W1_CODEX_MODE", "W3_CARGO_MODE"):
        assert extra_k not in scrubbed2
    for orca_name in ("orca", "orca-ide"):
        obin = shutil.which(orca_name, path=env_f2["PATH"])
        assert subprocess.run([obin, "skills", "install"], env=env_f2, capture_output=True).returncode == 0
        assert subprocess.run([obin, "skills", "rm"], env=env_f2, capture_output=True).returncode == 97
