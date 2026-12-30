"""Domain detection and Git-local workbench skill links."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import wbconf

CORE_SKILLS = (
    "brainstorming",
    "cross-review",
    "systematic-debugging",
    "test-driven-development",
    "verification-before-completion",
    "voice-refresh",
    "writing-plans",
)
BUNDLED = {
    "factorio": "factorio-2-1-dev",
    "blender-3d": "blender-lookdev",
    "rust-bevy": "rust-bevy-wesl",
}
LAB_SKILLS = ("factorio-2-1-api", "headless-testing", "mod-audit", "blender-sprites")
DOMAIN_SKILLS = set(BUNDLED.values()).union(LAB_SKILLS)
BEGIN = "# agent-workbench-packs: begin"
END = "# agent-workbench-packs: end"


def lab_dir(cfg):
    default = Path(cfg.get("code_dir") or "~/code") / "factorio-agent-lab"
    return Path(os.getenv("FACTORIO_AGENT_LAB_DIR") or default).expanduser()


def _has_bevy(root):
    for name in ("Cargo.toml", "Cargo.lock"):
        path = root / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            import tomllib

            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, ImportError, RecursionError):
            continue
        if name == "Cargo.lock":
            packages = data.get("package", [])
            if isinstance(packages, list) and any(
                isinstance(pkg, dict) and pkg.get("name") == "bevy" for pkg in packages
            ):
                return True
            continue
        tables = [data, data.get("workspace")]
        targets = data.get("target")
        if isinstance(targets, dict):
            tables.extend(targets.values())
        for table in tables:
            if not isinstance(table, dict):
                continue
            for key in ("dependencies", "dev-dependencies", "build-dependencies"):
                deps = table.get(key)
                if isinstance(deps, dict) and any(
                    (spec.get("package", alias) if isinstance(spec, dict) else alias)
                    == "bevy"
                    for alias, spec in deps.items()
                ):
                    return True
    return False


def detect_repo_packs(repo_root):
    return _detect(Path(repo_root), wbconf.load_repo_config(repo_root))


def _detect(root, hints):
    detected = {"core"}
    info = root / "info.json"
    if (root / "src/factorio_agent_lab").is_dir():
        detected.add("factorio")
    elif info.is_file() and not info.is_symlink():
        try:
            mod = json.loads(info.read_text(encoding="utf-8"))
            if isinstance(mod, dict) and "factorio_version" in mod:
                detected.add("factorio")
        except (OSError, ValueError, RecursionError):
            pass
    if (root / "Cargo.toml").is_file():
        detected.add("rust-bevy" if _has_bevy(root) else "rust")
    if (root / "scripts/blender").is_dir() or "blender-3d" in hints.get("packs", []):
        detected.add("blender-3d")
    else:
        for path in (root / "art").glob("*.py"):
            if (
                path.is_file()
                and not path.is_symlink()
                and re.search(rb"\bbpy\b", path.read_bytes())
            ):
                detected.add("blender-3d")
                break
    return detected


def _git(root, *args):
    result = subprocess.run(
        ["git", "-C", root, *args],
        env=wbconf.scrub_git_context_env(),
        check=False,
        capture_output=True,
        timeout=5,
    )
    if result.returncode:
        raise ValueError(os.fsdecode(result.stderr).strip())
    return os.fsdecode(result.stdout)


def _checkout(repo):
    paths = _git(
        Path(repo).expanduser(),
        "rev-parse",
        "--show-toplevel",
        "--path-format=absolute",
        "--git-dir",
        "--git-common-dir",
    ).splitlines()
    if len(paths) != 3:
        raise ValueError("expected a Git worktree")
    return tuple(Path(path).resolve() for path in paths)


def _read_record(path):
    if path.is_symlink():
        raise ValueError(f"refused symlink {path}")
    if not path.exists():
        return {}
    if not path.is_file():
        raise ValueError(f"expected regular file {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"invalid record {path}")  # noqa: TRY004 - malformed JSON record
    return data


def active_packs(root, common, *, detect=True):
    hints = wbconf.load_repo_config(root)
    saved = _read_record(Path(common) / "wb-packs.json") if common else {}
    names = saved.get("packs", hints.get("packs"))
    if names is None:
        return _detect(Path(root), hints) if detect else {"core"}
    if not isinstance(names, list) or not all(name in wbconf.PACKS for name in names):
        raise ValueError("invalid wb-packs.json")
    return {"core", *names}


def _sources(packs):
    bundled = Path(__file__).resolve().parents[1] / "skills"
    sources = {name: bundled / name for pack, name in BUNDLED.items() if pack in packs}
    if "factorio" in packs:
        lab = lab_dir(wbconf.load()) / "skills"
        sources.update(
            {
                name: lab / name
                for name in LAB_SKILLS
                if (lab / name / "SKILL.md").is_file()
            }
        )
    for path in sources.values():
        if not (path / "SKILL.md").is_file():
            raise ValueError(f"missing skill {path}, reinstall agent-workbench")
    return {name: str(path.absolute()) for name, path in sources.items()}


def is_managed_skill(root, name, target):
    """Match both the local ownership record and the trusted template path."""
    if name not in DOMAIN_SKILLS:
        return False
    gitdir, _ = wbconf.fast_git_dirs(root, allow_subprocess=False)
    if not gitdir:
        return False
    owned = _read_record(Path(gitdir) / "wb-pack-links.json")
    if owned.get(name) != target:
        return False
    if name in LAB_SKILLS:
        source = lab_dir(wbconf.load()) / "skills" / name
    else:
        source = Path(__file__).resolve().parents[1] / "skills" / name
    return str(source.absolute()) == target


def _update_exclude(common, patterns):
    directory = common / "info"
    path = directory / "exclude"
    if (
        directory.is_symlink()
        or path.is_symlink()
        or (path.exists() and not path.is_file())
    ):
        raise ValueError(f"unsafe Git exclude path {path}")
    old = os.fsdecode(path.read_bytes()) if path.exists() else ""
    lines = old.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == BEGIN]
    ends = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == END]
    if starts or ends:
        if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
            raise ValueError(f"malformed managed block in {path}")
        del lines[starts[0] : ends[0] + 1]
    new = "".join(lines)
    if patterns:
        if new and not new.endswith("\n"):
            new += "\n"
        new += "\n".join([BEGIN, *patterns, END, ""])
    if old == new:
        return
    directory.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(os.fsencode(new))
    try:
        if path.exists():
            temp.chmod(path.stat().st_mode & 0o777)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _sync_links(root, gitdir, sources):
    """Only unlink exact targets we created in this checkout."""
    folder = root / ".agents/skills"
    state = gitdir / "wb-pack-links.json"
    previous = _read_record(state)
    if not sources and not previous:
        return
    tracked = set(_git(root, "ls-files", "-z", "--", ".agents/skills").split("\0"))
    owned = {}
    for name in DOMAIN_SKILLS:
        link = folder / name
        if link.relative_to(root).as_posix() in tracked:
            continue
        if link.is_symlink() and os.readlink(link) == previous.get(name):
            if previous[name] == sources.get(name):
                owned[name] = sources[name]
                continue
            link.unlink()
        if name in sources and not os.path.lexists(link):
            folder.mkdir(parents=True, exist_ok=True)
            link.symlink_to(sources[name], target_is_directory=True)
            owned[name] = sources[name]
    if owned:
        wbconf.atomic_write_json(state, owned)
    elif previous:
        state.unlink()
        for parent in (folder, folder.parent):
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()


def _apply(root, gitdir, common, action, names, disable_all):
    # Setup must not parse a large Cargo.lock or scan untrusted art sources.
    # Explicit enable/disable preserves detected packs when no selection was saved yet.
    packs = active_packs(root, common, detect=action in ("sync", "enable", "disable"))
    if action == "enable":
        packs.update(names)
    elif action == "disable":
        packs = {"core"} if disable_all else packs.difference(names) | {"core"}
    sources = _sources(packs)
    trees = [(root, gitdir)]
    if action == "disable":
        # The exclude file is shared. Retire managed links in other checkouts
        # before dropping coverage, or their clean-tree receipts would break.
        for entry in _git(root, "worktree", "list", "--porcelain", "-z").split("\0"):
            if not entry.startswith("worktree "):
                continue
            other = Path(entry[len("worktree ") :])
            if other == root or not (other / ".git").exists():
                continue
            top, local, shared = _checkout(other)
            if shared == common and (local / "wb-pack-links.json").is_file():
                trees.append((top, local))
    for top, local in trees:
        if sources or (local / "wb-pack-links.json").exists():
            for parent in (top / ".agents", top / ".agents/skills"):
                if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                    raise ValueError(f"refused unsafe skills directory {parent}")
    pre_owned = set(sources) & DOMAIN_SKILLS
    link_records_pre = [common / "wb-pack-links.json"]
    wt_admin_pre = common / "worktrees"
    if wt_admin_pre.is_dir():
        link_records_pre.extend(wt_admin_pre.glob("*/wb-pack-links.json"))
    for rec_path in link_records_pre:
        if rec_path.is_file() and not rec_path.is_symlink():
            pre_owned.update(k for k in _read_record(rec_path) if k in DOMAIN_SKILLS)
    _update_exclude(common, [f"/.agents/skills/{name}" for name in sorted(pre_owned)])
    for top, local in trees:
        _sync_links(top, local, sources)
    all_owned = set()
    link_records = [common / "wb-pack-links.json"]
    wt_admin = common / "worktrees"
    if wt_admin.is_dir():
        link_records.extend(wt_admin.glob("*/wb-pack-links.json"))
    for rec_path in link_records:
        if rec_path.is_file() and not rec_path.is_symlink():
            all_owned.update(k for k in _read_record(rec_path) if k in DOMAIN_SKILLS)
    _update_exclude(common, [f"/.agents/skills/{name}" for name in sorted(all_owned)])
    if action in ("enable", "disable"):
        wbconf.atomic_write_json(common / "wb-packs.json", {"packs": sorted(packs)})
    if action == "setup" and wbconf.resolve_wb_mode(root, env={})[1] == "default":
        wbconf.write_wb_mode(root, "prototype")
    return packs


def _archive(root, allow_unique):
    import wbclean

    check = wbclean.inspect_unique_dist_artifacts(root)
    if check["unsafe"] or (not check["ok"] and not allow_unique):
        raise ValueError(
            "archive blocked by unsafe or unique dist/ or release/ artifacts. "
            "Preserve them first or use --allow-unique-dist for unique files. "
            + str(check["unsafe"] or check["unique"][:3])
        )
    viewer = Path(sys.argv[0]).resolve().with_name("wb-viewer")
    return subprocess.run(
        [viewer, "archive", "--repo", root],
        env=wbconf.scrub_git_context_env(),
        check=False,
    ).returncode


def main(hook=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=".")
    if hook == "archive":
        parser.add_argument("--allow-unique-dist", action="store_true")
    elif not hook:
        parser.add_argument(
            "action",
            choices=("list", "status", "enable", "disable", "sync"),
            nargs="?",
            default="status",
        )
        parser.add_argument("packs", nargs="*")
        parser.add_argument("--all", action="store_true")
        parser.add_argument("--json", action="store_true")
    args = parser.parse_intermixed_args()
    action = hook or args.action
    if action == "list":
        packs = wbconf.PACKS
    else:
        names = getattr(args, "packs", [])
        disable_all = getattr(args, "all", False)
        if disable_all and (action != "disable" or names):
            parser.error("--all is only valid with disable and no pack names")
        if bool(names) != (action in ("enable", "disable") and not disable_all):
            parser.error("provide pack names with enable or disable")
        if any(name not in wbconf.PACKS for name in names):
            parser.error("unknown pack, see wb-pack list")
        try:
            root, gitdir, common = _checkout(args.repo)
            if action == "archive":
                return _archive(root, args.allow_unique_dist)
            if action == "status":
                packs = active_packs(root, common)
            else:
                fd = os.open(common, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    packs = _apply(root, gitdir, common, action, names, disable_all)
                finally:
                    os.close(fd)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            parser.error(str(exc))
    if not hook:
        print(
            json.dumps({"packs": sorted(packs)})
            if args.json
            else " ".join(sorted(packs))
        )
    return 0
