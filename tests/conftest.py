"""Opt-in workbench host isolation and a per-session default installation."""

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from _wb_test_helpers import REPO, _env, _host_override, _isolated_paths, _stub


@pytest.fixture
def _isolate_in_process_tools(monkeypatch, tmp_path_factory):
    inproc_home = tmp_path_factory.mktemp("inproc-home")
    relaxed = os.environ.get("WB_CI_RELAXED_PERF")
    sanitized = _env(inproc_home)
    if relaxed is not None:
        sanitized["WB_CI_RELAXED_PERF"] = relaxed
    for key in list(os.environ):
        if key not in sanitized:
            monkeypatch.delenv(key, raising=False)
    for key, value in sanitized.items():
        monkeypatch.setenv(key, value)


@dataclass(frozen=True)
class _Template:
    path: Path
    modes: dict[Path, int]

    def restore_modes(self, home: Path):
        for relative, mode in self.modes.items():
            (home / relative).chmod(mode)


@pytest.fixture(scope="session")
def _installed_home_template(tmp_path_factory):
    home = tmp_path_factory.mktemp("installed-home")
    env = _env(home, {"PYTHONDONTWRITEBYTECODE": "1"})
    # The installer seeds Cargo config based on CLI presence, including rustup
    # outside /usr/bin. Match that choice without running any host tools.
    tools = tmp_path_factory.mktemp("install-tools")
    if shutil.which("cargo", path=env["PATH"]):
        _stub(tools / "cargo", "#!/bin/sh\nexit 0\n")
    env["PATH"] = os.pathsep.join(
        (str(home / ".local/bin"), str(home / ".wb-fast-host-stubs"), str(tools), os.defpath)
    )
    subprocess.run([str(REPO / "install.sh")], env=env, check=True, capture_output=True)

    # Keep the source immutable even when a test accidentally follows a stale path.
    modes = {
        path.relative_to(home): stat.S_IMODE(path.stat().st_mode)
        for path in (home, *home.rglob("*"))
        if not path.is_symlink()
    }
    template = _Template(home, modes)
    try:
        for relative, mode in modes.items():
            (home / relative).chmod(mode & ~0o222)
        yield template
    finally:
        template.restore_modes(home)


def _relocate(home: Path, source: Path):
    share = home / ".local/share/factorio-workbench"

    def relocate_json(value):
        if isinstance(value, dict):
            return {relocate_json(k): relocate_json(v) for k, v in value.items()}
        if isinstance(value, list):
            return [relocate_json(item) for item in value]
        if isinstance(value, str):
            # Hook commands embed paths after an environment assignment.
            return value.replace(str(source), str(home))
        return value

    for path in (
        home / ".gemini/config/hooks.json",
        home / ".codex/hooks.json",
        home / ".config/factorio-workbench/config.json",
        share / "install-state.json",
    ):
        if not path.is_symlink() and path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            relocated = relocate_json(data)
            if relocated != data:
                path.write_text(json.dumps(relocated, indent=2) + "\n", encoding="utf-8")

    # TOML basic strings escape quotes and backslashes; Git config uses `git config --file`
    # so comment delimiters (`#`, `;`) and quotes are serialized cleanly by Git itself.
    def escaped(root):
        return json.dumps(str(root), ensure_ascii=False)[1:-1]

    codex_cfg = home / ".codex/config.toml"
    if not codex_cfg.is_symlink() and codex_cfg.is_file():
        text = codex_cfg.read_text(encoding="utf-8")
        codex_cfg.write_text(text.replace(escaped(source), escaped(home)), encoding="utf-8")

    gitconfig = home / ".gitconfig"
    if not gitconfig.is_symlink() and gitconfig.is_file():
        env_h = _env(home)
        cur_hp = subprocess.run(
            ["git", "config", "--file", str(gitconfig), "--get", "core.hooksPath"],
            env=env_h,
            capture_output=True,
            text=True,
        )
        if cur_hp.returncode == 0 and cur_hp.stdout.rstrip("\n") == str(
            source / ".local/share/factorio-workbench/git-hooks"
        ):
            subprocess.run(
                [
                    "git",
                    "config",
                    "--file",
                    str(gitconfig),
                    "core.hooksPath",
                    str(share / "git-hooks"),
                ],
                env=env_h,
                check=True,
                capture_output=True,
            )

    for path in (share / "git-hooks").glob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        contents = path.read_bytes()
        if path.name == "pre-push":
            binary = ".local/bin/wb-git-pre-push"
            contents = contents.replace(
                shlex.quote(str(source / binary)).encode(),
                shlex.quote(str(home / binary)).encode(),
            )
        path.write_bytes(contents.replace(bytes(source), bytes(home)))

    # wbverify names the global hook lock after the real hooks directory.
    locks = share / "state/git-hooks/dir-locks"

    def lock_for(root):
        directory = (root / ".local/share/factorio-workbench/git-hooks").resolve()
        return locks / (hashlib.sha256(bytes(directory)).hexdigest()[:32] + ".lock")

    lock_for(source).rename(lock_for(home))


@pytest.fixture
def clone_installed_home(_installed_home_template):
    """Populate a blank test HOME. Custom and lifecycle installs use install.sh."""
    template = _installed_home_template

    def clone(dest_home: Path) -> Path:
        if dest_home.is_symlink():
            raise ValueError(f"Refusing to populate a symlinked HOME at {dest_home}")
        dest_home.mkdir(parents=True, exist_ok=True)
        # _env may have prepared the runtime directory and host stubs already.
        for child in template.path.iterdir():
            target = dest_home / child.name
            if target.is_symlink() or (
                target.exists() and child.name not in {".runtime", ".wb-fast-host-stubs"}
            ):
                raise ValueError(f"Refusing to overwrite existing installation at {target}")
        subprocess.run(
            ["cp", "--reflink=auto", "-a", "--", f"{template.path}/.", dest_home],
            check=True,
        )
        template.restore_modes(dest_home)
        _relocate(dest_home, template.path)
        return dest_home

    return clone
