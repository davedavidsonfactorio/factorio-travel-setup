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
