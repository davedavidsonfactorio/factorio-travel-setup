"""Track 4 integration tests use real Git and isolated homes."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from _wb_test_helpers import REPO, _env, _stub

sys.path.insert(0, str(REPO / "lib"))
import wbconf
import wbpacks

BIN = REPO / "bin"


def run(env, *args, cwd=None, expected=0, payload=None):
    result = subprocess.run(
        args,
        check=False,
        env=env,
        cwd=cwd,
        input=payload,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    return result


@pytest.fixture
def env(tmp_path):
    return _env(tmp_path, {"WB_STATE": str(tmp_path / "state")})


@pytest.fixture
def repo(env, tmp_path):
    root = tmp_path / "game"
    run(env, "git", "init", "-q", "-b", "main", root)
    run(env, "git", "config", "user.email", "test@example.invalid", cwd=root)
    run(env, "git", "config", "user.name", "Test", cwd=root)
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    (root / "tests").mkdir()
    (root / "tests/test_alpha.py").write_text(
        "def test_fast_example():\n    assert True\n"
    )
    run(env, "git", "add", ".", cwd=root)
    run(env, "git", "commit", "-qm", "base", cwd=root)
    return root


def test_new_paths_prefer_short_names_once(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(wbconf, "_warned_paths", set())
    for key, getter in (
        ("CONFIG", wbconf.config_path),
        ("STATE", wbconf.state_root),
        ("MEMORY_DIR", wbconf.memory_dir),
    ):
        name = f"WB_{key}"
        old = f"FACTORIO_{name}"
        monkeypatch.setenv(old, str(tmp_path / "old"))
        monkeypatch.setenv(name, "")
        assert getter() == str(tmp_path / "old")
        monkeypatch.setenv(name, str(tmp_path / "new"))
        assert getter() == getter() == str(tmp_path / "new")
        err = capsys.readouterr().err
        assert (
            err.count("warning") == 1
            and old in err
            and err.startswith(f"warning: {name}")
        )


def test_hook_state_precedence(env, tmp_path):
    transcript = tmp_path / "session"
    transcript.write_text('{"type":"custom_tool_call","name":"apply_patch"}\n')
    env["FACTORIO_WB_STATE"] = str(tmp_path / "wrong")
    for hook in ("daily-log-stop", "helper-hint"):
        result = run(
            env,
            REPO / f"hooks/{hook}.sh",
            payload=json.dumps(
                {
                    "session_id": "sample",
                    "transcript_path": str(transcript),
                    "tool_name": "Bash",
                    "tool_input": {"command": "git status"},
                }
            ),
        )
        assert result.stderr.count("overrides conflicting") == 1
    assert (tmp_path / "state/session-meter/sample.cnt").exists()
    assert list((tmp_path / "state/vault-log-nudge").glob("sample.*"))
    assert not (tmp_path / "wrong").exists()


@pytest.mark.parametrize(
    "line",
    [
        'script = "rm -rf /"',
        'commands = ["echo"]',
        "skip_review = true",
        'viewer_bin = "../evil"',
        'viewer_bin = "foo bar"',
        'viewer_bin = "bin/evil"',
        'viewer_bin = "bad\\\\name"',
        'test_adapter = "bash"',
        'packs = ["node"]',
        "pytest_jobs = true",
        "pytest_jobs = 17",
        "pytest_jobs = 0",
        'integration_branch = "bad..ref"',
        'integration_branch = "-bad"',
        '[hooks]\nrun = "bash"',
    ],
)
def test_config_rejects_untrusted_values(tmp_path, line):
    (tmp_path / ".wb.toml").write_text(line)
    with pytest.raises(ValueError):
        wbconf.load_repo_config(tmp_path)


def test_config_trust_and_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "repo"
    root.mkdir()
    path = root / ".wb.toml"
    path.write_text(
        'packs = ["rust-bevy", "blender-3d"]\nviewer_bin = "test_viewer-2"\n'
        'test_adapter = "pytest"\npytest_jobs = 4\nintegration_branch = "integration/one"\n'
    )
    hints = wbconf.load_repo_config(root)
    assert hints["pytest_jobs"] == 4 and hints["viewer_bin"] == "test_viewer-2"
    assert hints["packs"] == ["rust-bevy", "blender-3d"]
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    config = Path(wbconf.CONFIG_PATH).expanduser()
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"code_dir": str(trusted)}))
    alias = trusted / "alias"
    alias.symlink_to(root)
    assert wbconf.trusted_integration_branch(alias) is None
    root = root.rename(trusted / "repo")
    assert wbconf.trusted_integration_branch(root) == "integration/one"
    path = root / path.name
    path.write_bytes(b"#" * 65537)
    with pytest.raises(ValueError):
        wbconf.load_repo_config(root)
    path.unlink()
    path.symlink_to(config)
    with pytest.raises(ValueError):
        wbconf.load_repo_config(root)


def test_detect_only_strong_signals(tmp_path):
    info = tmp_path / "info.json"
    for content in ('{"name":"node"}', '["factorio_version"]', "{"):
        info.write_text(content)
        assert wbpacks.detect_repo_packs(tmp_path) == {"core"}
    info.write_text('{"factorio_version":"2.1"}')
    assert wbpacks.detect_repo_packs(tmp_path) == {"core", "factorio"}
    info.unlink()
    cargo = tmp_path / "Cargo.toml"
    cargo.write_text('[package]\nname = "bevy"\n')
    assert wbpacks.detect_repo_packs(tmp_path) == {"core", "rust"}
    cargo.write_text('[workspace.dependencies]\nbevy = "1"\n')
    assert "rust-bevy" in wbpacks.detect_repo_packs(tmp_path)
    cargo.write_text("")
    (tmp_path / "Cargo.lock").write_text('[[package]]\nname = "bevy"\n')
    (tmp_path / "art").mkdir()
    (tmp_path / "art/build.py").write_text("import bpy\n")
    assert wbpacks.detect_repo_packs(tmp_path) == {"core", "rust-bevy", "blender-3d"}


@pytest.mark.parametrize(
    "name,limit", [("rust-bevy-wesl", 95), ("blender-lookdev", 115)]
)
def test_game_skill_frontmatter(name, limit):
    lines = (REPO / "skills" / name / "SKILL.md").read_text().splitlines()
    assert len(lines) <= limit
    assert lines[0] == "---"
    end = lines.index("---", 1)
    header = "\n".join(lines[1:end])
    fields = yaml.safe_load(header)
    assert set(fields) == {"name", "description"}
    # PyYAML silently overwrites duplicate mapping keys when constructing a dict.
    assert len(yaml.compose(header, Loader=yaml.SafeLoader).value) == len(fields)
    assert fields["name"] == name
    assert isinstance(fields["description"], str) and fields["description"].strip()
    assert any(line.strip() for line in lines[end + 1 :])


@pytest.mark.parametrize(
    "cargo,packs",
    [
        (None, ["core"]),
        ('[package]\nname = "cli"\n', ["core", "rust"]),
        ('[dependencies]\nbevy = "0.20"\n', ["core", "rust-bevy"]),
    ],
)
def test_sync_bevy_skill_only_for_bevy(env, repo, cargo, packs):
    if cargo is not None:
        (repo / "Cargo.toml").write_text(cargo)
        run(env, "git", "add", "Cargo.toml", cwd=repo)
        run(env, "git", "commit", "-qm", "cargo", cwd=repo)
    result = run(env, BIN / "wb-pack", "sync", "--json", cwd=repo)
    assert json.loads(result.stdout)["packs"] == packs
    link = repo / ".agents/skills/rust-bevy-wesl"
    if "rust-bevy" in packs:
        assert link.is_symlink() and link.samefile(REPO / "skills/rust-bevy-wesl")
    else:
        assert not os.path.lexists(link)
    assert not run(env, "git", "status", "--porcelain", cwd=repo).stdout


def seed_lab(tmp_path):
    lab = tmp_path / "code/factorio-agent-lab/skills"
    for name in wbpacks.LAB_SKILLS:
        (lab / name).mkdir(parents=True)
        (lab / name / "SKILL.md").write_text(name)
    return lab


def test_global_skills_upgrade(env, tmp_path):
    lab = seed_lab(tmp_path)
    installer = REPO / "install.sh"
    assert "Installed agent-workbench." in run(env, installer).stdout
    root = tmp_path / ".agents/skills"
    assert {p.name for p in root.iterdir()} - set(wbconf.ORCA_SKILLS) == set(
        wbpacks.CORE_SKILLS
    )
    for name in wbpacks.LAB_SKILLS:
        (root / name).symlink_to(lab / name)
    for name in wbpacks.BUNDLED.values():
        shutil.copytree(REPO / "skills" / name, root / name)
    custom = tmp_path / ".codex/skills/blender-lookdev"
    custom.mkdir(parents=True)
    (custom / "SKILL.md").write_text("private skill")
    run(env, installer)
    assert not ({p.name for p in root.iterdir()} & wbpacks.DOMAIN_SKILLS)
    assert (custom / "SKILL.md").read_text() == "private skill"
    for doc in (".codex/AGENTS.md", ".gemini/GEMINI.md"):
        assert (tmp_path / doc).read_text().count(
            "<!-- factorio-workbench: begin -->"
        ) == 1
    assert run(env, BIN / "wb-status").stdout.startswith("# agent-workbench status")


def test_installed_worktree_lifecycle_mints_receipt(env, repo, tmp_path):
    seed_lab(tmp_path)
    run(env, REPO / "install.sh")
    tools = tmp_path / ".local/bin"
    pack = tools / "wb-pack"
    exclude = repo / ".git/info/exclude"
    original = exclude.read_bytes()
    run(env, pack, "enable", "factorio", "blender-3d", "--repo", repo)
    before_bevy = exclude.read_bytes()
    run(env, pack, "enable", "rust-bevy", "--repo", repo)
    assert "rust-bevy-wesl" in wbpacks.DOMAIN_SKILLS
    assert "/.agents/skills/rust-bevy-wesl" in exclude.read_text().splitlines()
    linked = tmp_path / "linked"
    run(env, "git", "worktree", "add", "-qb", "feature", linked, cwd=repo)
    run(env, tools / "wb-worktree-setup", "--repo", linked)
    assert wbconf.resolve_wb_mode(linked, env={}) == ("prototype", "worktree")
    wbconf.write_wb_mode(linked, "release")
    run(env, tools / "wb-worktree-setup", "--repo", linked)
    assert wbconf.resolve_wb_mode(linked, env={}) == ("release", "worktree")
    assert exclude.read_text().count(wbpacks.BEGIN) == 1
    for root in (linked, repo):
        for name in wbpacks.DOMAIN_SKILLS:
            path = root / ".agents/skills" / name
            assert path.is_symlink() and (path / "SKILL.md").is_file()
        assert not run(
            env, "git", "status", "--porcelain", "--untracked-files=all", cwd=root
        ).stdout
    result = run(env, tools / "wb-test", "--slice", "--json", cwd=linked)
    receipt = json.loads(result.stdout)
    assert receipt["receipt"], receipt
    run(env, pack, "disable", "rust-bevy", "--repo", linked)
    assert exclude.read_bytes() == before_bevy
    for root in (linked, repo):
        assert not os.path.lexists(root / ".agents/skills/rust-bevy-wesl")
        assert (root / ".agents/skills/blender-lookdev").is_symlink()
        assert not run(env, "git", "status", "--porcelain", cwd=root).stdout
    run(env, pack, "disable", "--all", "--repo", linked)
    assert exclude.read_bytes() == original
    assert not (repo / ".agents").exists() and not (linked / ".agents").exists()
    status = run(env, pack, "status", "--json", "--repo", repo)
    assert json.loads(status.stdout)["packs"] == ["core"]


def test_tracked_skills_and_symlink_escape(env, repo, tmp_path):
    (repo / ".wb.toml").write_text('packs = ["blender-3d"]')
    folder = repo / ".agents/skills"
    folder.mkdir(parents=True)
    (folder / "custom").write_text("mine")
    run(env, "git", "add", ".agents", cwd=repo)
    run(env, BIN / "wb-worktree-setup", cwd=repo)
    assert "/.agents/skills/\n" not in (repo / ".git/info/exclude").read_text()
    link = folder / "blender-lookdev"
    assert link.is_symlink()
    link.unlink()
    link.symlink_to(tmp_path)
    run(env, BIN / "wb-pack", "disable", "blender-3d", cwd=repo)
    assert link.resolve() == tmp_path
    folder.rename(repo / "backup")
    folder.symlink_to(tmp_path)
    run(env, BIN / "wb-pack", "enable", "factorio", cwd=repo, expected=2)
    assert not (tmp_path / "factorio-2-1-dev").exists()


def test_archive_guard_and_preview_cleanup(env, repo, tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    env["XDG_RUNTIME_DIR"] = str(runtime)
    env["WB_VIEWER_RUNTIME_DIR"] = str(tmp_path / "viewer")
    slug = hashlib.sha256(str(repo).encode()).hexdigest()[:16]
    overlay = runtime / f"wb-preview-{os.getuid()}" / slug
    overlay.mkdir(parents=True)
    (overlay / "asset.glb").write_bytes(b"preview")
    (repo / "dist").mkdir()
    (repo / "dist/unique").write_bytes(b"unique")
    archive = BIN / "wb-worktree-archive"
    assert "unique" in run(env, archive, "--repo", repo, expected=2).stderr
    run(env, archive, "--repo", repo, "--allow-unique-dist")
    assert not overlay.exists()
    assert (repo / "dist/unique").exists()


def test_cargo_scoped_and_migration(env, tmp_path, repo):
    installer = REPO / "install.sh"
    config = tmp_path / ".cargo/config.toml"
    run(env, installer)
    assert not config.exists()
    assert "wb-run scoped" in run(env, installer, "check").stdout
    run(env, installer, "--global-cargo-slim")
    assert "line-tables-only" in config.read_text()
    config.write_text("[net]\nretry = 2\n\n" + config.read_text())
    run(env, installer, "--remove-global-cargo-slim")
    assert config.read_text() == "[net]\nretry = 2\n"
    (repo / "Cargo.toml").touch()
    tools = tmp_path / ".local/bin"
    _stub(
        tools / "cargo",
        """#!/bin/sh
echo "${CARGO_PROFILE_DEV_DEBUG-unset} ${CARGO_PROFILE_DEV_PACKAGE_WILDCARD_DEBUG-unset}" > "$HOME/debug"
""",
    )
    env.update(WB_NO_SCCACHE="1", WB_NO_NEXTEST="1", PATH=f"{tools}:/usr/bin:/bin")
    for key in ("CARGO_PROFILE_DEV_DEBUG", "CARGO_PROFILE_DEV_PACKAGE_WILDCARD_DEBUG"):
        env.pop(key, None)
    run(env, tools / "wb-run", "clippy", cwd=repo)
    assert (tmp_path / "debug").read_text().strip() == "line-tables-only unset"
    (repo / ".cargo").mkdir()
    (repo / ".cargo/config.toml").write_text("[profile.dev]\ndebug = 2\n")
    env["CARGO_PROFILE_DEV_PACKAGE_WILDCARD_DEBUG"] = "1"
    run(env, tools / "wb-run", "clippy", cwd=repo)
    assert (tmp_path / "debug").read_text().strip() == "unset 1"


def test_skip_factorio_bootstrap(env, tmp_path):
    script = tmp_path / "bootstrap-ubuntu.sh"
    shutil.copy2(REPO / script.name, script)
    _stub(tmp_path / "install.sh", "#!/bin/sh\nexit 0\n")
    tools = tmp_path / ".local/bin"
    tools.mkdir(parents=True, exist_ok=True)
    for name in ("sudo", "git", "gh", "agy", "wb-status", "curl"):
        _stub(tools / name, '#!/bin/sh\necho "$0 $*" >> "$HOME/actions"\necho stub\n')
    env.update(PATH=f"{tools}:/usr/bin:/bin", WB_KEEP_SYSTEM_RUST_TOOLS="1")
    run(
        env,
        script,
        "--skip-factorio",
        "--skip-systemd",
        "--skip-node",
        "--skip-orca",
        "--skip-blender",
    )
    log = (tmp_path / "actions").read_text()
    assert "apt-get" in log
    for name in (
        "lua5.2",
        "liblua5.2-dev",
        "luarocks",
        "luacheck",
        "factorio-agent-lab",
    ):
        assert name not in log


def test_helper_hints_require_tool_and_repo(env, repo):
    def hint(command):
        payload = json.dumps(
            {
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_input": {"command": command},
            }
        )
        return run(env, REPO / "hooks/helper-hint.sh", payload=payload).stdout

    assert not hint("cargo test")
    assert not hint("factorio --benchmark save.zip")
    assert not hint("blender -b")
    (repo / "Cargo.toml").touch()
    assert not hint("echo 'example && cargo test'")
    assert "wb-run" in hint("cargo test")


def test_viewer_selection(repo, monkeypatch, tmp_path):
    from _wb_test_helpers import _load_script

    monkeypatch.setenv("HOME", str(tmp_path))
    viewer = _load_script("test_viewer_selection", BIN / "wb-viewer")
    runner = viewer._load_wbrun()
    tools = tmp_path / "fake-tools"
    _stub(
        tools / "cargo",
        """#!/bin/sh
if [ "$1" = metadata ]; then
    cat metadata.json
else
    echo "$*" > built
fi
""",
    )
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setenv("WB_NO_SCCACHE", "1")
    monkeypatch.delenv("WB_VIEWER_BIN", raising=False)
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    (repo / "Cargo.toml").touch()
    target = repo / "target/debug"
    for name in ("skyblock-viewer", "custom", "scene-viewer"):
        _stub(target / name, "#!/bin/sh\nexit 0\n")
    package = {"name": "app", "targets": [{"name": "custom", "kind": ["bin"]}]}
    metadata = repo / "metadata.json"
    metadata.write_text(json.dumps({"packages": [package]}))
    with pytest.raises(ValueError, match="WB_VIEWER_BIN"):
        viewer._resolve_viewer_binary(str(repo), runner)
    assert not (repo / "built").exists()
    package["targets"].append({"name": "scene-viewer", "kind": ["bin"]})
    metadata.write_text(json.dumps({"packages": [package]}))
    assert viewer._resolve_viewer_binary(str(repo), runner) == str(
        target / "scene-viewer"
    )
    assert (repo / "built").read_text().strip() == "build -p app --bin scene-viewer"
    (repo / ".wb.toml").write_text('viewer_bin = "custom"')
    assert viewer._resolve_viewer_binary(str(repo), runner) == str(target / "custom")
    monkeypatch.setenv("WB_VIEWER_BIN", str(target / "skyblock-viewer"))
    assert viewer._resolve_viewer_binary(str(repo), runner) == str(
        target / "skyblock-viewer"
    )


def test_job_count_precedence(repo, env):
    for index in range(4):
        (repo / f"tests/test_more{index}.py").write_text("def test_ok():\n    pass\n")
    (repo / ".wb.toml").write_text("pytest_jobs = 3")
    run(env, "git", "add", ".", cwd=repo)
    run(env, "git", "commit", "-qm", "opt in", cwd=repo)

    def plan(*extra):
        result = run(
            env, BIN / "wb-test", "--full", "--dry-run", "--json", *extra, cwd=repo
        )
        return json.loads(result.stdout)["commands_run"]

    assert len(plan()) == 5
    assert len(plan("--jobs", "1")) == 1
    env["WB_TEST_PYTEST_JOBS"] = "1"
    assert len(plan()) == 1
    assert len(plan("--jobs", "2")) == 5


def test_receipt_rejects_replaced_skill_and_hashes_the_source(env, repo, tmp_path):
    import wbtest

    lab = seed_lab(tmp_path)
    run(env, BIN / "wb-pack", "enable", "factorio", cwd=repo)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(tmp_path))
        patch.setenv("FACTORIO_AGENT_LAB_DIR", str(lab.parent))
        initial = wbtest._walk_package_dir_signature(repo, {}, in_repo=True)
        (lab / "mod-audit/SKILL.md").write_text("changed")
        assert wbtest._walk_package_dir_signature(repo, {}, in_repo=True) != initial
        link = repo / ".agents/skills/mod-audit"
        link.unlink()
        link.symlink_to(tmp_path)
        with pytest.raises(ValueError, match="unsupported external directory"):
            wbtest._walk_package_dir_signature(repo, {}, in_repo=True)
